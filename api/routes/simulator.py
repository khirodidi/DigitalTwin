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
}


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

    def _argv(self, s: SimSettings) -> list[str]:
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

    def start(self, s: SimSettings) -> dict:
        with self._lock:
            if self.is_running():
                raise HTTPException(409, "Simulator is already running")
            if not SIM_SCRIPT.exists():
                raise HTTPException(500, f"Simulator script not found: {SIM_SCRIPT}")

            self._log.clear()
            self._log.append(
                f"$ {' '.join(self._argv(s)[1:])}")   # drop the interpreter path
            try:
                proc = subprocess.Popen(
                    self._argv(s),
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


def shutdown():
    """Called from the FastAPI lifespan so a child never outlives the backend."""
    if simulator.is_running():
        try:
            simulator.stop()
        except Exception as e:
            logger.warning(f"Simulator shutdown: {e}")


# ─── Endpoints ───────────────────────────────────────────────────────────────

@router.get("/status")
def get_status():
    """Current process state plus the settings it was started with."""
    return simulator.status()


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
    return {"lines": simulator.logs(limit), "running": simulator.is_running()}


@router.post("/start")
def start(body: Optional[SimSettings] = None):
    """
    Start the simulator. A body overrides and persists the stored settings;
    without one the stored settings are used as-is.

    A persistence failure is reported in `settings_saved` but does not block
    the start: the simulator runs with the settings given, they simply will
    not survive a restart.
    """
    saved = True
    if body is not None:
        s = _sanitise(body)
        saved = save_settings(s)
    else:
        s = load_settings()
    return {**simulator.start(s), "settings_saved": saved}


@router.post("/stop")
def stop():
    return simulator.stop()


@router.post("/restart")
def restart(body: Optional[SimSettings] = None):
    if simulator.is_running():
        simulator.stop()
    return start(body)
