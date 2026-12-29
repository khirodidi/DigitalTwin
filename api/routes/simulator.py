# =============================================================================
# api/routes/simulator.py
#
# Run the WSN simulator from the Configuration page instead of a second
# terminal. The backend image already contains scripts/simulate_wsn.py and
# paho-mqtt, so the simulator runs as a managed child process of the backend:
# one container, one place to configure it, nothing to launch by hand.
#
# Settings live in factory_config under the `sim_` prefix, so they are runtime
# state like every other factory setting and survive a restart.
#
# Safety: the child is launched with an argument LIST and no shell, the script
# path is fixed, and every parameter is clamped to a validated range before it
# reaches the command line. Nothing the operator types is interpolated into a
# shell string.
# =============================================================================

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from persistence.postgres import get_conn

logger = logging.getLogger(__name__)
router = APIRouter()

# Resolved from this file so it is correct in the container and on a dev box.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
SIM_SCRIPT = PROJECT_ROOT / "scripts" / "simulate_wsn.py"

LOG_LINES = 400          # ring buffer shown in the UI
STOP_GRACE_SECONDS = 5   # SIGTERM, then SIGKILL


# ─── Settings ────────────────────────────────────────────────────────────────

class SimSettings(BaseModel):
    """
    Every field is clamped in `_sanitise()` before use. Defaults match the
    simulator's own argparse defaults, except the hosts, which default to the
    Docker service names when running in compose.
    """
    # Where asset positions come from:
    #   "script"  the built-in Python simulator publishes env + location
    #   "csv"     a CSV written by an external localisation simulator supplies
    #             location; nothing publishes env
    #   "csv+env" CSV supplies location, the script supplies env only
    source:         str   = "script"

    mqtt_host:      str   = os.getenv("MQTT_HOST", "localhost")
    mqtt_port:      int   = int(os.getenv("MQTT_PORT", 1883))
    api_url:        str   = os.getenv("SIM_API_URL", "http://localhost:8000")
    interval:       float = 2.0
    violation_rate: float = 0.02
    waypoints:      int   = 4
    fire_delay:     int   = 300
    # Fallback grid, used only when use_config is false
    use_config:     bool  = True
    cols:           int   = 6
    rows:           int   = 5
    workers:        int   = 5
    forklifts:      int   = 2
    pallets:        int   = 2

    # ── CSV localisation source ─────────────────────────────────────────────
    csv_path:          str   = ""
    csv_position_mode: str   = "sensor"     # "sensor" | "xy"
    csv_asset_column:  str   = "asset_id"
    csv_sensor_column: str   = "sensor_id"
    csv_x_column:      str   = "x"
    csv_y_column:      str   = "y"
    csv_timestamp_column: str = ""
    csv_has_header:    bool  = True
    csv_delimiter:     str   = ""
    csv_from_start:    bool  = False
    csv_poll_ms:       int   = 100
    csv_origin_x:      float = 0.0
    csv_origin_y:      float = 0.0
    csv_cell_width:    float = 10.0
    csv_cell_height:   float = 10.0
    csv_invert_y:      bool  = False


SOURCES = ("script", "csv", "csv+env")

# Operator-supplied CSV paths are resolved inside this directory, so a path
# typed into the dashboard cannot read arbitrary files from the server.
DATA_DIR = Path(os.getenv("SIM_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()


# Bounds are generous but finite: they exist to keep a typo from spawning a
# process that floods the broker or never publishes at all.
_LIMITS = {
    "mqtt_port":      (1, 65535),
    "interval":       (0.1, 60.0),
    "violation_rate": (0.0, 1.0),
    "waypoints":      (2, 20),
    "fire_delay":     (0, 86400),
    "cols":           (1, 50),
    "rows":           (1, 50),
    "workers":        (0, 200),
    "forklifts":      (0, 200),
    "pallets":        (0, 200),
    "csv_poll_ms":    (20, 10000),
    "csv_cell_width":  (0.0001, 1e6),
    "csv_cell_height": (0.0001, 1e6),
}


def resolve_csv_path(raw: str) -> Path:
    """
    Resolve an operator-supplied CSV path inside DATA_DIR.

    The path comes from a web form, so it is confined: a bare filename or a
    relative path is taken as relative to the data directory, and anything
    that escapes it — `../`, a symlink out, an absolute path elsewhere — is
    refused. Without this the dashboard would be an arbitrary file reader.
    """
    raw = (raw or "").strip()
    if not raw:
        raise HTTPException(400, "No CSV path given")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    candidate = Path(raw)
    target = (candidate if candidate.is_absolute() else DATA_DIR / candidate)
    try:
        resolved = target.resolve()
    except OSError as e:
        raise HTTPException(400, f"Invalid path: {e}")
    if resolved != DATA_DIR and DATA_DIR not in resolved.parents:
        raise HTTPException(
            400, f"CSV must live inside the data directory ({DATA_DIR}). "
                 f"Put the file there and give its name.")
    return resolved


def _clamp(name: str, value):
    lo, hi = _LIMITS[name]
    return type(value)(max(lo, min(hi, value)))


def _sanitise(s: SimSettings) -> SimSettings:
    """Clamp numerics and reject a host that is not a plain hostname."""
    d = s.model_dump()
    for k in _LIMITS:
        d[k] = _clamp(k, d[k])
    host = (d["mqtt_host"] or "").strip()
    # A hostname, not a URL, a shell fragment or whitespace.
    if not host or any(c in host for c in " \t\n;|&$`'\"\\<>()"):
        raise HTTPException(400, "mqtt_host must be a plain hostname")
    d["mqtt_host"] = host
    api = (d["api_url"] or "").strip()
    if not api.startswith(("http://", "https://")):
        raise HTTPException(400, "api_url must start with http:// or https://")
    d["api_url"] = api
    if d["source"] not in SOURCES:
        raise HTTPException(400, f"source must be one of {', '.join(SOURCES)}")
    if d["csv_position_mode"] not in ("sensor", "xy"):
        raise HTTPException(400, "csv_position_mode must be 'sensor' or 'xy'")
    if len(d["csv_delimiter"]) > 1:
        raise HTTPException(400, "csv_delimiter must be a single character")
    if d["source"] in ("csv", "csv+env"):
        # Validates and confines the path; raises if it escapes DATA_DIR.
        resolve_csv_path(d["csv_path"])
    return SimSettings(**d)


_PREFIX = "sim_"


def load_settings() -> SimSettings:
    """Read persisted settings, falling back to defaults for missing keys."""
    defaults = SimSettings().model_dump()
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM factory_config WHERE key LIKE %s",
                        (_PREFIX + "%",))
            rows = dict(cur.fetchall())
        # End the read. This is polled, and an open transaction would hold a
        # lock that blocks e.g. the TRUNCATE in seed_db.sql.
        conn.commit()
    except Exception as e:
        logger.warning(f"Simulator settings unreadable, using defaults: {e}")
        return SimSettings()

    out = {}
    for k, default in defaults.items():
        raw = rows.get(_PREFIX + k)
        if raw is None:
            out[k] = default
            continue
        try:
            if isinstance(default, bool):   out[k] = raw.lower() == "true"
            elif isinstance(default, int):  out[k] = int(float(raw))
            elif isinstance(default, float): out[k] = float(raw)
            else:                            out[k] = raw
        except (TypeError, ValueError):
            out[k] = default
    return SimSettings(**out)


def save_settings(s: SimSettings) -> bool:
    """
    Persist settings best-effort.

    Persistence is best-effort throughout this project, and that rule applies
    here too: a database that is down must not stop the operator from running
    the simulator. The failure is logged and reported to the caller, which
    surfaces it as a warning rather than refusing to start.
    """
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            for k, v in s.model_dump().items():
                val = "true" if v is True else "false" if v is False else str(v)
                cur.execute(
                    """INSERT INTO factory_config (key, value) VALUES (%s,%s)
                       ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                    (_PREFIX + k, val))
        conn.commit()
        return True
    except Exception as e:
        # Roll back so one failed statement does not poison the next write.
        try:
            get_conn().rollback()
        except Exception:
            pass
        logger.warning(f"Could not persist simulator settings: {e}")
        return False


# ─── Process management ──────────────────────────────────────────────────────

class SimulatorProcess:
    """
    Owns at most one simulator child process.

    Output is drained by a reader thread into a bounded deque. Without a
    drain the child would block once the OS pipe buffer filled, which looks
    exactly like a hung simulator.
    """

    def __init__(self):
        self._proc: Optional[subprocess.Popen] = None
        self._log: deque[str] = deque(maxlen=LOG_LINES)
        self._reader: Optional[threading.Thread] = None
        self._started_at: Optional[float] = None
        self._settings: Optional[SimSettings] = None
        self._lock = threading.Lock()

    # -- state ---------------------------------------------------------------

    def is_running(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def status(self) -> dict:
        running = self.is_running()
        exit_code = None
        if self._proc is not None and not running:
            exit_code = self._proc.returncode
        return {
            "running":     running,
            "pid":         self._proc.pid if running else None,
            "started_at":  (datetime.utcfromtimestamp(self._started_at).isoformat() + "Z"
                            if self._started_at else None),
            "uptime_s":    round(time.time() - self._started_at, 1)
                           if (running and self._started_at) else None,
            "exit_code":   exit_code,
            "settings":    self._settings.model_dump() if self._settings else None,
            "script":      str(SIM_SCRIPT),
            "log_lines":   len(self._log),
        }

    def logs(self, limit: int = 200) -> list[str]:
        return list(self._log)[-max(1, min(limit, LOG_LINES)):]

    # -- lifecycle -----------------------------------------------------------

    def _argv(self, s: SimSettings, env_only: bool = False) -> list[str]:
        argv = [
            sys.executable, "-u", str(SIM_SCRIPT),
            "--api",            s.api_url,
            "--host",           s.mqtt_host,
            "--port",           str(s.mqtt_port),
            "--interval",       str(s.interval),
            "--violation-rate", str(s.violation_rate),
            "--waypoints",      str(s.waypoints),
            "--fire-delay",     str(s.fire_delay),
        ]
        if env_only:
            # Positions come from the CSV source instead.
            argv.append("--no-location")
        if not s.use_config:
            argv += ["--no-config",
                     "--cols",      str(s.cols),
                     "--rows",      str(s.rows),
                     "--workers",   str(s.workers),
                     "--forklifts", str(s.forklifts),
                     "--pallets",   str(s.pallets)]
        return argv

    def _drain(self, proc: subprocess.Popen):
        """Reader thread: copy child output into the ring buffer."""
        try:
            for raw in iter(proc.stdout.readline, ""):
                line = raw.rstrip("\n")
                # The simulator redraws a status line with \r; keep the last
                # segment so the buffer shows the current tick, not a smear.
                if "\r" in line:
                    line = line.split("\r")[-1]
                if line.strip():
                    self._log.append(line)
        except Exception as e:                      # pragma: no cover
            self._log.append(f"[reader stopped: {e}]")
        finally:
            try:
                proc.stdout.close()
            except Exception:
                pass

    def start(self, s: SimSettings, env_only: bool = False) -> dict:
        with self._lock:
            if self.is_running():
                raise HTTPException(409, "Simulator is already running")
            if not SIM_SCRIPT.exists():
                raise HTTPException(500, f"Simulator script not found: {SIM_SCRIPT}")

            argv = self._argv(s, env_only=env_only)
            self._log.clear()
            self._log.append(f"$ {' '.join(argv[1:])}")  # drop interpreter path
            try:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(PROJECT_ROOT),            # so `scripts/...` resolves
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    start_new_session=True,           # own process group, so we
                )                                     # can signal it cleanly
            except Exception as e:
                raise HTTPException(500, f"Could not start simulator: {e}")

            self._proc = proc
            self._settings = s
            self._started_at = time.time()
            self._reader = threading.Thread(
                target=self._drain, args=(proc,), daemon=True)
            self._reader.start()
            logger.info(f"Simulator started (pid {proc.pid})")

        # A bad argument or an unreachable broker usually kills it immediately,
        # so give it a moment and report that rather than a false success.
        time.sleep(0.6)
        if not self.is_running():
            tail = " | ".join(self.logs(8))
            raise HTTPException(
                500, f"Simulator exited immediately (code "
                     f"{self._proc.returncode}). Output: {tail or 'none'}")
        return self.status()

    def stop(self) -> dict:
        with self._lock:
            if not self.is_running():
                return {**self.status(), "message": "Simulator was not running"}
            proc = self._proc
            pid = proc.pid
            try:
                # Signal the whole group: the child may have spawned helpers.
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                proc.terminate()
            try:
                proc.wait(timeout=STOP_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                logger.warning(f"Simulator {pid} ignored SIGTERM, killing")
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    proc.kill()
                proc.wait(timeout=STOP_GRACE_SECONDS)
            self._log.append(f"[stopped, exit code {proc.returncode}]")
            logger.info(f"Simulator stopped (pid {pid})")
            return {**self.status(), "message": "Simulator stopped"}


simulator = SimulatorProcess()


# ─── CSV localisation source ─────────────────────────────────────────────────

class CsvRunner:
    """
    Owns the CSV tailer and the MQTT client it publishes through.

    Kept separate from SimulatorProcess because the two are independent: in
    "csv+env" mode both run, the script supplying environmental readings and
    the CSV supplying positions.
    """

    def __init__(self):
        self._source = None
        self._client = None
        self._lock = threading.Lock()

    @property
    def running(self) -> bool:
        return self._source is not None and self._source.running

    def status(self) -> dict:
        if self._source is None:
            return {"running": False}
        return self._source.status()

    def logs(self, limit: int = 200) -> list[str]:
        return self._source.logs(limit) if self._source else []

    def start(self, s: SimSettings) -> dict:
        from ingestion.csv_location_source import (
            CsvLocationSource, CsvSourceConfig)
        import paho.mqtt.client as mqtt

        with self._lock:
            if self.running:
                raise HTTPException(409, "CSV source is already running")
            path = resolve_csv_path(s.csv_path)

            client = mqtt.Client(client_id=f"dt_csv_source_{os.getpid()}")
            try:
                client.connect(s.mqtt_host, s.mqtt_port, keepalive=60)
                client.loop_start()
            except Exception as e:
                raise HTTPException(
                    502, f"Could not reach the MQTT broker at "
                         f"{s.mqtt_host}:{s.mqtt_port} — {e}")

            def publish(topic: str, payload: list):
                client.publish(topic, json.dumps(payload), qos=1)

            cfg = CsvSourceConfig(
                path=str(path),
                position_mode=s.csv_position_mode,
                asset_column=s.csv_asset_column,
                sensor_column=s.csv_sensor_column,
                x_column=s.csv_x_column,
                y_column=s.csv_y_column,
                timestamp_column=s.csv_timestamp_column,
                has_header=s.csv_has_header,
                delimiter=s.csv_delimiter,
                from_start=s.csv_from_start,
                poll_interval=max(0.02, s.csv_poll_ms / 1000.0),
                grid_cols=s.cols, grid_rows=s.rows,
                origin_x=s.csv_origin_x, origin_y=s.csv_origin_y,
                cell_width=s.csv_cell_width, cell_height=s.csv_cell_height,
                invert_y=s.csv_invert_y,
            )
            source = CsvLocationSource(cfg, publish=publish)
            source.start()
            self._source, self._client = source, client
            logger.info(f"CSV location source following {path}")
            return source.status()

    def stop(self) -> dict:
        with self._lock:
            if self._source is None:
                return {"running": False, "message": "CSV source was not running"}
            self._source.stop()
            st = self._source.status()
            if self._client:
                try:
                    self._client.loop_stop()
                    self._client.disconnect()
                except Exception:
                    pass
                self._client = None
            logger.info("CSV location source stopped")
            return {**st, "message": "CSV source stopped"}


csv_runner = CsvRunner()


def _grid_from_config(s: SimSettings) -> SimSettings:
    """
    The dashboard always draws the configured grid, so CSV positions are
    mapped onto that one. The cols/rows settings are only the script's
    throwaway grid, and serve here just when the database is unavailable.
    """
    try:
        conn = get_conn()
        with conn.cursor() as cur:
            cur.execute("SELECT key, value FROM factory_config "
                        "WHERE key IN ('grid_cols','grid_rows')")
            cfg = dict(cur.fetchall())
        conn.commit()
        cols = int(cfg.get("grid_cols") or s.cols)
        rows = int(cfg.get("grid_rows") or s.rows)
        if cols > 0 and rows > 0:
            return s.model_copy(update={"cols": cols, "rows": rows})
    except Exception as e:
        logger.warning(f"Could not read grid for CSV mapping: {e}")
    return s


def shutdown():
    """Called from the FastAPI lifespan so nothing outlives the backend."""
    for name, stop in (("CSV source", csv_runner.stop),
                       ("simulator", simulator.stop)):
        try:
            stop()
        except Exception as e:
            logger.warning(f"{name} shutdown: {e}")


# ─── Endpoints ───────────────────────────────────────────────────────────────

def _combined_status(settings: Optional[SimSettings] = None) -> dict:
    """One view of both sources, so the UI has a single thing to poll."""
    s = settings or load_settings()
    script = simulator.status()
    csv = csv_runner.status()
    script_up = bool(script.get("running"))
    csv_up = bool(csv.get("running"))
    return {
        "source":  s.source,
        "running": script_up or csv_up,
        "script":  script,
        "csv":     csv,
        "data_dir": str(DATA_DIR),
        # Derived from what is actually running, not from what is persisted:
        # positions are arriving but nothing publishes environmental readings,
        # so the watchdog will mark every sensor OFFLINE after five missed
        # cycles and every asset will read UNKNOWN. Surfaced so the UI warns
        # instead of letting the operator wonder why the board went grey.
        "env_warning": csv_up and not script_up,
    }


@router.get("/status")
def get_status():
    return _combined_status()


@router.get("/settings")
def get_settings():
    """Persisted settings, or defaults when nothing has been saved yet."""
    return load_settings().model_dump()


@router.put("/settings")
def put_settings(body: SimSettings):
    """Persist settings without starting anything."""
    s = _sanitise(body)
    if not save_settings(s):
        raise HTTPException(503, "Settings could not be saved — database unavailable")
    return {"status": "saved", "settings": s.model_dump()}


@router.get("/logs")
def get_logs(limit: int = 200):
    """
    Output of both sources, each line tagged by origin: the script's lines
    first, then the CSV reader's.
    """
    lines = ([f"[script] {l}" for l in simulator.logs(limit)] +
             [f"[csv]    {l}" for l in csv_runner.logs(limit)])
    return {"lines": lines,
            "running": simulator.is_running() or csv_runner.running}


@router.get("/csv/files")
def csv_files():
    """CSV files sitting in the data directory, for the UI to offer."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(DATA_DIR.rglob("*.csv")):
        try:
            st = p.stat()
            out.append({
                "name": str(p.relative_to(DATA_DIR)),
                "size": st.st_size,
                "modified": datetime.utcfromtimestamp(st.st_mtime).isoformat() + "Z",
            })
        except OSError:
            continue
    return {"data_dir": str(DATA_DIR), "files": out}


@router.get("/csv/preview")
def csv_preview(path: str):
    """
    Sniff a CSV so the operator can map columns by picking from the real
    header instead of guessing names.
    """
    from ingestion.csv_location_source import sniff_csv
    target = resolve_csv_path(path)
    try:
        info = sniff_csv(target)
    except FileNotFoundError:
        raise HTTPException(404, f"No such file: {target}")
    except Exception as e:
        raise HTTPException(400, f"Could not read CSV: {e}")
    return {"path": str(target), **info}


@router.post("/start")
def start(body: Optional[SimSettings] = None):
    """
    Start whichever sources the selected mode requires.

      script   the Python simulator (environment + positions)
      csv      the CSV tailer only (positions)
      csv+env  both: CSV positions, simulator environment only

    A persistence failure is reported in `settings_saved` but never blocks a
    start.
    """
    saved = True
    if body is not None:
        s = _sanitise(body)
        saved = save_settings(s)
    else:
        s = load_settings()

    started = []

    if s.source in ("csv", "csv+env"):
        csv_runner.start(_grid_from_config(s))
        started.append("csv")

    if s.source in ("script", "csv+env"):
        try:
            # In csv+env the script must not publish positions, or it would
            # fight the CSV over the same assets.
            simulator.start(s, env_only=(s.source == "csv+env"))
            started.append("script")
        except HTTPException:
            # Leave nothing half-started.
            if "csv" in started:
                csv_runner.stop()
            raise

    return {**_combined_status(s), "started": started, "settings_saved": saved}


@router.post("/stop")
def stop():
    csv_msg = csv_runner.stop()
    script_msg = simulator.stop()
    return {**_combined_status(),
            "message": "; ".join(filter(None, [script_msg.get("message"),
                                               csv_msg.get("message")]))
                       or "Stopped"}


@router.post("/restart")
def restart(body: Optional[SimSettings] = None):
    csv_runner.stop()
    if simulator.is_running():
        simulator.stop()
    return start(body)
