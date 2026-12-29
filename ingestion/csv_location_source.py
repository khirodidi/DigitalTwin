# =============================================================================
# ingestion/csv_location_source.py
#
# Real-time localisation from a CSV written by an external simulator
# (Ptolemy II / VisualSense). The file is followed like `tail -f`: every time
# the writer appends a row it is parsed and published within one poll
# interval, so the dashboard moves as the external simulation runs.
#
# The reader publishes to the same MQTT topic the built-in simulator uses
# (`wsn/location`), so nothing downstream changes: the engine, access control,
# watchdog, rules and WebSocket feed all behave exactly as they do with the
# Python simulator.
#
# WHY POLLING RATHER THAN inotify
#   A CSV written by a simulator on the host and read inside a container
#   crosses a bind mount, and inotify events are unreliable across Docker
#   Desktop's filesystem layers on macOS and Windows. A short poll is slower
#   in theory and far more dependable in practice. At the default 100 ms the
#   added latency is below one publish interval.
#
# ROW FORMATS
#   Two position modes, because VisualSense models nodes in continuous 2D
#   space while this system is zone-based:
#     "sensor"  the row already names the sensor/cell the asset is at
#     "xy"      the row carries coordinates, mapped onto the grid here
# =============================================================================

from __future__ import annotations

import csv
import io
import logging
import math
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

LOG_LINES = 400
DEFAULT_POLL_S = 0.1          # 100 ms — "immediately" for a 2 s publish rate
TAIL_BYTES = 256              # remembered to tell an append from a rewrite
MAX_READ = 4 * 1024 * 1024    # per pass, so a huge file cannot exhaust memory


# ─── Configuration ───────────────────────────────────────────────────────────

@dataclass
class CsvSourceConfig:
    """
    Column names are resolved against the header when the file has one, and
    otherwise interpreted as zero-based indices given as strings ("0", "2").
    """
    path:            str  = ""
    position_mode:   str  = "sensor"      # "sensor" | "xy"
    asset_column:    str  = "asset_id"
    sensor_column:   str  = "sensor_id"   # position_mode == "sensor"
    x_column:        str  = "x"           # position_mode == "xy"
    y_column:        str  = "y"
    timestamp_column: str = ""            # blank: stamp on arrival
    has_header:      bool = True
    delimiter:       str  = ""            # blank: sniff
    from_start:      bool = False         # replay the file, or follow new rows
    poll_interval:   float = DEFAULT_POLL_S

    # Coordinate mapping, used only when position_mode == "xy"
    grid_cols:       int   = 6
    grid_rows:       int   = 5
    origin_x:        float = 0.0          # coordinate of the grid's left edge
    origin_y:        float = 0.0          # coordinate of the grid's top edge
    cell_width:      float = 10.0         # coordinate units per cell
    cell_height:     float = 10.0
    invert_y:        bool  = False        # y axis points up


@dataclass
class CsvStats:
    rows_read:     int = 0
    published:     int = 0
    skipped:       int = 0
    clamped:       int = 0          # x,y outside the floor, moved to the edge
    errors:        int = 0
    last_row_at:   Optional[float] = None
    last_error:    str = ""
    reopens:       int = 0
    assets_seen:   set = field(default_factory=set)


# ─── Helpers ─────────────────────────────────────────────────────────────────

def sniff_csv(path: Path, max_lines: int = 20) -> dict:
    """
    Inspect a CSV so the UI can offer column choices instead of making the
    operator guess. Returns delimiter, whether a header was detected, the
    column names (or generated positional names) and a few sample rows.
    """
    if not path.exists():
        raise FileNotFoundError(str(path))
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        raw = fh.read(64_000)
    if not raw.strip():
        return {"delimiter": ",", "has_header": False, "columns": [],
                "sample": [], "note": "File is empty"}

    sample = "\n".join(raw.splitlines()[:max_lines])
    delim = detect_delimiter(sample.splitlines()[0])
    rows = list(csv.reader(io.StringIO(sample), delimiter=delim))
    rows = [r for r in rows if r]
    if not rows:
        return {"delimiter": delim, "has_header": False, "columns": [],
                "sample": [], "note": "No parsable rows"}

    # Data rows always hold a number or a cell name; column titles never do.
    has_header = not any(re.fullmatch(r"[Ss]?[-+]?[\d.]+([eE][-+]?\d+)?", f.strip())
                         for f in rows[0])
    if has_header:
        columns = [c.strip() for c in rows[0]]
        body = rows[1:]
    else:
        columns = [str(i) for i in range(len(rows[0]))]
        body = rows
    return {
        "delimiter": delim,
        "has_header": has_header,
        "columns": columns,
        "sample": body[:5],
        "note": "",
    }


def detect_delimiter(line: str) -> str:
    """The candidate that occurs most often in the line; comma on a tie."""
    return max(",;\t|", key=line.count)


def to_iso_timestamp(raw: str) -> str:
    """
    The engine accepts ISO-8601 only. External simulators usually write
    simulation time ("0.5"), which is not a date and would make the engine
    reject the row, so anything that is not a real date is stamped on arrival.
    """
    raw = (raw or "").strip()
    if "-" in raw[1:]:
        try:
            datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return raw
        except ValueError:
            pass
    return datetime.now(timezone.utc).isoformat()


def _resolve(col: str, header: Optional[list[str]]) -> Optional[int]:
    """Column name against the header, or a positional index when headerless."""
    col = (col or "").strip()
    if not col:
        return None
    if header:
        if col in header:
            return header.index(col)
        lowered = [h.lower().strip() for h in header]
        if col.lower() in lowered:
            return lowered.index(col.lower())
    if col.isdigit():
        return int(col)
    return None


# ─── The tailer ──────────────────────────────────────────────────────────────

class CsvLocationSource:
    """
    Follows one CSV and publishes `wsn/location` messages.

    `publish` is injected so the class can be driven by a real MQTT client in
    production and by a collector in tests.
    """

    def __init__(self, cfg: CsvSourceConfig,
                 publish: Callable[[str, list], None]):
        self._cfg = cfg
        self._publish = publish
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._log: deque[str] = deque(maxlen=LOG_LINES)
        self.stats = CsvStats()
        self._header: Optional[list[str]] = None
        self._delim = cfg.delimiter
        self._at_top = True           # next line is the first of the file
        self._started_at: Optional[float] = None

    # -- logging -------------------------------------------------------------

    def _say(self, msg: str):
        stamp = datetime.now().strftime("%H:%M:%S")
        self._log.append(f"{stamp}  {msg}")

    def logs(self, limit: int = 200) -> list[str]:
        return list(self._log)[-max(1, min(limit, LOG_LINES)):]

    # -- state ---------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> dict:
        s = self.stats
        return {
            "running":     self.running,
            "path":        self._cfg.path,
            "mode":        self._cfg.position_mode,
            "started_at":  (datetime.utcfromtimestamp(self._started_at).isoformat() + "Z"
                            if self._started_at else None),
            "uptime_s":    round(time.time() - self._started_at, 1)
                           if (self.running and self._started_at) else None,
            "rows_read":   s.rows_read,
            "published":   s.published,
            "skipped":     s.skipped,
            "clamped":     s.clamped,
            "errors":      s.errors,
            "reopens":     s.reopens,
            "assets_seen": sorted(s.assets_seen)[:50],
            "last_row_age_s": (round(time.time() - s.last_row_at, 1)
                               if s.last_row_at else None),
            "last_error":  s.last_error,
        }

    # -- parsing -------------------------------------------------------------

    def _cell_from_xy(self, x: float, y: float) -> str:
        c = self._cfg
        col = math.floor((x - c.origin_x) / c.cell_width) if c.cell_width else 0
        row = math.floor((y - c.origin_y) / c.cell_height) if c.cell_height else 0
        if c.invert_y:
            row = (c.grid_rows - 1) - row
        # Clamp rather than drop: an asset a little outside the modelled floor
        # is better reported at the edge cell than silently lost.
        # Counted, because many clamps mean the origin or cell size is wrong.
        if not (0 <= col < c.grid_cols and 0 <= row < c.grid_rows):
            self.stats.clamped += 1
        col = max(0, min(c.grid_cols - 1, col))
        row = max(0, min(c.grid_rows - 1, row))
        return f"S{row * c.grid_cols + col + 1:02d}"

    def _parse(self, fields: list[str]) -> Optional[tuple[str, str, str]]:
        """Return (asset_id, sensor_id, iso_timestamp) or None to skip."""
        c = self._cfg
        h = self._header

        ai = _resolve(c.asset_column, h)
        if ai is None or ai >= len(fields):
            raise ValueError(f"asset column '{c.asset_column}' not in row")
        asset = fields[ai].strip()
        if not asset:
            return None

        if c.position_mode == "xy":
            xi, yi = _resolve(c.x_column, h), _resolve(c.y_column, h)
            if xi is None or yi is None or xi >= len(fields) or yi >= len(fields):
                raise ValueError("x/y columns not in row")
            sensor = self._cell_from_xy(float(fields[xi]), float(fields[yi]))
        else:
            si = _resolve(c.sensor_column, h)
            if si is None or si >= len(fields):
                raise ValueError(f"sensor column '{c.sensor_column}' not in row")
            sensor = fields[si].strip()
            if not sensor:
                return None
            # S07, S7 and 7 all name the same cell. Anything off the grid is
            # rejected: the engine auto-registers unknown sensors, so a typo
            # would otherwise create a phantom one.
            m = re.fullmatch(r"[Ss]?0*(\d+)(?:\.0+)?", sensor)
            n = int(m.group(1)) if m else 0
            if not 1 <= n <= c.grid_cols * c.grid_rows:
                raise ValueError(f"'{sensor}' is not a sensor on the "
                                 f"{c.grid_cols}x{c.grid_rows} grid")
            sensor = f"S{n:02d}"

        ti = _resolve(c.timestamp_column, h)
        raw_ts = fields[ti] if ti is not None and ti < len(fields) else ""
        return asset, sensor, to_iso_timestamp(raw_ts)

    def _split(self, line: str) -> list[str]:
        return [f.strip() for f in
                next(csv.reader([line], delimiter=self._delim or ","))]

    def _first_line(self, line: str) -> bool:
        """
        Look at the first line of the file. Settles the delimiter, and returns
        True when the line is a header rather than data.

        A row is a header when it contains the configured asset column's name.
        With a positional column ("0") there is no name to look for, so the
        operator's `has_header` setting decides.
        """
        c = self._cfg
        self._delim = c.delimiter or detect_delimiter(line)
        fields = self._split(line)
        named = not c.asset_column.strip().isdigit()
        is_header = (_resolve(c.asset_column, fields) is not None if named
                     else c.has_header)
        if is_header:
            self._header = fields
            self._say(f"header: {', '.join(fields)}")
        return is_header

    def _handle_line(self, line: str):
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            return
        try:
            if self._at_top:
                self._at_top = False
                if self._first_line(line):
                    return
            fields = self._split(line)
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = f"unparsable row: {e}"
            return

        self.stats.rows_read += 1
        try:
            parsed = self._parse(fields)
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = str(e)
            if self.stats.errors <= 5:
                self._say(f"⚠ {e} — row: {line[:80]}")
            return
        if parsed is None:
            self.stats.skipped += 1
            return

        asset, sensor, ts = parsed
        try:
            self._publish("wsn/location", [asset, sensor, ts])
            self.stats.published += 1
            self.stats.last_row_at = time.time()
            self.stats.assets_seen.add(asset)
        except Exception as e:
            self.stats.errors += 1
            self.stats.last_error = f"publish failed: {e}"

    # -- the follow loop -----------------------------------------------------

    def _run(self):
        """
        Poll the file and hand over whatever was appended.

        Nothing is inferred from modification times: comparing them races with
        a writer that is appending at that moment. Instead the last bytes
        already consumed are remembered. If they are still in place the file
        only grew, so reading continues; if not, the writer started over.
        That also makes a save-by-replace (new file, same beginning) continue
        where it left off rather than publish every row again.
        """
        c = self._cfg
        path = Path(c.path)
        self._say(f"following {path} (mode={c.position_mode}, "
                  f"{'existing rows included' if c.from_start else 'new rows only'})")
        pos, tail, pending = 0, b"", b""
        skip_existing = not c.from_start
        last_seen = None
        problem = ""

        while not self._stop.is_set():
            try:
                st = path.stat()
                seen = (st.st_ino, st.st_size, st.st_mtime_ns)
                if seen == last_seen:
                    self._stop.wait(c.poll_interval)
                    continue
                with open(path, "rb") as fh:
                    if skip_existing:
                        first = fh.readline()
                        if first.endswith(b"\n"):
                            self._at_top = False
                            self._first_line(
                                first.decode("utf-8", "replace").strip()
                                .lstrip("\ufeff"))
                            # Resume after the last COMPLETE row.
                            fh.seek(0)
                            pos = _last_newline(fh)
                            fh.seek(max(0, pos - TAIL_BYTES))
                            tail = fh.read(pos - fh.tell())
                    elif pos:
                        fh.seek(pos - len(tail))
                        if fh.read(len(tail)) != tail:
                            self.stats.reopens += 1
                            self._say("file was rewritten — reading from the start")
                            pos, tail, pending = 0, b"", b""
                            self._header, self._at_top = None, True
                    skip_existing = False
                    fh.seek(pos)
                    chunk = fh.read(MAX_READ)
                # A full read may have left more behind, so look again at once.
                last_seen = None if len(chunk) == MAX_READ else seen
                problem = ""
            except FileNotFoundError:
                if problem != "missing":
                    self._say(f"waiting for {path} to appear…")
                    problem = "missing"
                # Whatever it contains when it appears is new.
                skip_existing, last_seen = False, None
                self._stop.wait(c.poll_interval)
                continue
            except OSError as e:              # e.g. locked by the writer
                if problem != str(e):
                    self._say(f"⚠ cannot read the file: {e} — retrying")
                    problem = str(e)
                last_seen = None
                self._stop.wait(max(c.poll_interval, 0.5))
                continue

            pos += len(chunk)
            tail = (tail + chunk)[-TAIL_BYTES:]
            # Keep the trailing fragment: the writer may be mid-line.
            *complete, pending = (pending + chunk).split(b"\n")
            for raw in complete:
                self._handle_line(raw.decode("utf-8", "replace"))

        self._say(f"stopped — {self.stats.published} published, "
                  f"{self.stats.errors} errors")

    # -- lifecycle -----------------------------------------------------------

    def start(self):
        if self.running:
            raise RuntimeError("CSV source already running")
        self._stop.clear()
        self.stats = CsvStats()
        self._header = None
        self._delim = self._cfg.delimiter
        self._at_top = True
        self._log.clear()
        self._started_at = time.time()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="csv-location-source")
        self._thread.start()

    def stop(self, timeout: float = 3.0):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)
        self._thread = None


def _last_newline(fh) -> int:
    """Offset just past the final newline (0 when there is none)."""
    end = fh.seek(0, 2)
    while end > 0:
        start = max(0, end - 65536)
        fh.seek(start)
        i = fh.read(end - start).rfind(b"\n")
        if i >= 0:
            return start + i + 1
        end = start
    return 0
