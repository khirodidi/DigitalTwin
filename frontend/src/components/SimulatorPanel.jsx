// =============================================================================
// frontend/src/components/SimulatorPanel.jsx — Configuration Tab 5
//
// Chooses where live data comes from and runs it, without leaving the
// dashboard:
//
//   Script   the built-in Python simulator — environment + positions
//   CSV+Env  positions from a CSV written by an external localisation
//            simulator (Ptolemy II / VisualSense), environment from the script
//   CSV      positions from the CSV only
//
// The CSV is followed live: every row the external simulator appends is
// published within one poll interval (100 ms by default).
// =============================================================================

import { useState, useEffect, useRef, useCallback } from "react";

const API = process.env.REACT_APP_API_URL || "http://localhost:8000";

const POLL_RUNNING = 1500;
const POLL_IDLE    = 5000;

const input = {
  background: "#0d1829", border: "1px solid #334155", borderRadius: 6,
  color: "#e2e8f0", padding: "7px 10px", fontSize: 12,
  fontFamily: "monospace", width: "100%", boxSizing: "border-box",
};
const lbl = {
  fontSize: 10, color: "#64748b", marginBottom: 4,
  display: "block", letterSpacing: 1,
};
const btn = (c = "#6366f1", disabled = false) => ({
  padding: "9px 18px", fontSize: 12, fontWeight: 700,
  border: `1px solid ${disabled ? "#334155" : c}`, borderRadius: 6,
  background: disabled ? "#0d1829" : `${c}22`,
  color: disabled ? "#475569" : c,
  cursor: disabled ? "not-allowed" : "pointer",
  fontFamily: "monospace", whiteSpace: "nowrap",
});
const card = {
  background: "#0d1829", border: "1px solid #1e293b",
  borderRadius: 10, padding: 16, marginBottom: 14,
};

const SOURCES = [
  { id: "script",  title: "Script",
    sub: "Built-in simulator",
    desc: "Positions and environment both generated here." },
  { id: "csv+env", title: "CSV + Environment",
    sub: "External positions",
    desc: "Positions follow your CSV live; the script supplies temperature, humidity and smoke." },
  { id: "csv",     title: "CSV only",
    sub: "Positions only",
    desc: "Nothing publishes environmental readings — sensors will go OFFLINE." },
];

const SCRIPT_FIELDS = [
  { k: "interval",       label: "PUBLISH INTERVAL (s)", step: 0.1, min: 0.1, max: 60,
    help: "Seconds between sensor readings" },
  { k: "violation_rate", label: "VIOLATION RATE",       step: 0.01, min: 0, max: 1,
    help: "Chance an asset strays outside its zone" },
  { k: "waypoints",      label: "WAYPOINTS",            step: 1, min: 2, max: 20,
    help: "Stops per generated trajectory" },
  { k: "fire_delay",     label: "FIRE AFTER (s)",       step: 10, min: 0, max: 86400,
    help: "Delay before a fire ignites" },
];

const FALLBACK_FIELDS = [
  { k: "cols", label: "COLUMNS" }, { k: "rows", label: "ROWS" },
  { k: "workers", label: "WORKERS" }, { k: "forklifts", label: "FORKLIFTS" },
  { k: "pallets", label: "PALLETS" },
];

export default function SimulatorPanel({ showToast }) {
  const [settings, setSettings] = useState(null);
  const [status,   setStatus]   = useState({ running: false, script: {}, csv: {} });
  const [logs,     setLogs]     = useState([]);
  const [busy,     setBusy]     = useState(false);
  const [files,    setFiles]    = useState([]);
  const [preview,  setPreview]  = useState(null);
  const [dataDir,  setDataDir]  = useState("");
  const [autoScroll, setAutoScroll] = useState(true);
  const logRef = useRef(null);

  // The parent passes a new showToast on every render (the header clock renders
  // once a second). Reading it through a ref keeps `toast` stable; otherwise the
  // effect below would refetch each second and wipe the operator's edits.
  const toastRef = useRef(showToast);
  toastRef.current = showToast;
  const toast = useCallback((m, t) => toastRef.current?.(m, t), []);

  useEffect(() => {
    fetch(`${API}/api/simulator/settings`).then(r => r.json())
      .then(setSettings)
      .catch(() => toast("Could not load simulator settings", "error"));
  }, [toast]);

  const loadFiles = useCallback(() => {
    fetch(`${API}/api/simulator/csv/files`).then(r => r.json())
      .then(d => { setFiles(d.files || []); setDataDir(d.data_dir || ""); })
      .catch(() => {});
  }, []);
  useEffect(() => { loadFiles(); }, [loadFiles]);

  // Poll status + logs; back off when nothing is running.
  useEffect(() => {
    let cancelled = false, timer;
    async function tick() {
      try {
        const [st, lg] = await Promise.all([
          fetch(`${API}/api/simulator/status`).then(r => r.json()),
          fetch(`${API}/api/simulator/logs?limit=300`).then(r => r.json()),
        ]);
        if (cancelled) return;
        setStatus(st);
        setLogs(Array.isArray(lg.lines) ? lg.lines : []);
        timer = setTimeout(tick, st.running ? POLL_RUNNING : POLL_IDLE);
      } catch {
        if (!cancelled) timer = setTimeout(tick, POLL_IDLE);
      }
    }
    tick();
    return () => { cancelled = true; clearTimeout(timer); };
  }, []);

  useEffect(() => {
    if (autoScroll && logRef.current)
      logRef.current.scrollTop = logRef.current.scrollHeight;
  }, [logs, autoScroll]);

  const set = (k, v) => setSettings(p => ({ ...p, [k]: v }));

  async function doPreview(path) {
    if (!path) return;
    try {
      const r = await fetch(
        `${API}/api/simulator/csv/preview?path=${encodeURIComponent(path)}`);
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "preview failed");
      setPreview(d);
      // Adopt what was detected so the operator starts from something correct.
      setSettings(p => ({ ...p,
        csv_has_header: d.has_header,
        csv_delimiter: d.delimiter === "," ? "" : d.delimiter }));
      toast(`Read ${d.columns.length} columns from ${path}`);
    } catch (e) {
      setPreview(null);
      toast(String(e.message).slice(0, 180), "error");
    }
  }

  async function call(path, body) {
    setBusy(true);
    try {
      const r = await fetch(`${API}/api/simulator/${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: body ? JSON.stringify(body) : undefined,
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || `HTTP ${r.status}`);
      setStatus(d);
      return d;
    } catch (e) {
      toast(String(e.message).slice(0, 200), "error");
      return null;
    } finally { setBusy(false); }
  }

  async function start() {
    const d = await call("start", settings);
    if (d) toast(`Started: ${(d.started || []).join(" + ") || "nothing"}`);
  }
  async function stop()    { if (await call("stop"))              toast("Stopped"); }
  async function restart() { if (await call("restart", settings)) toast("Restarted"); }

  async function saveOnly() {
    setBusy(true);
    try {
      const r = await fetch(`${API}/api/simulator/settings`, {
        method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settings),
      });
      if (!r.ok) throw new Error((await r.json()).detail || "save failed");
      toast("Settings saved");
    } catch (e) { toast(String(e.message).slice(0, 200), "error"); }
    finally { setBusy(false); }
  }

  if (!settings) {
    return <div style={{ padding: 40, color: "#334155", fontSize: 13 }}>
      Loading simulator settings…
    </div>;
  }

  const running  = !!status.running;
  const src      = settings.source || "script";
  const usesCsv  = src === "csv" || src === "csv+env";
  const usesScript = src === "script" || src === "csv+env";
  const csvSt    = status.csv || {};
  const scriptSt = status.script || {};
  const columns  = preview?.columns || [];

  // A column picker that falls back to free text when the file has not been
  // previewed, so the operator is never blocked by a missing preview.
  // Called as a plain function, not <ColPicker/>: a component defined during
  // render is a new type each time, so React would remount the input and drop
  // focus on every keystroke.
  const colPicker = ({ field, label, help }) => (
    <div key={field}>
      <span style={lbl}>{label}</span>
      {columns.length > 0 ? (
        <select style={input} value={settings[field]}
                onChange={e => set(field, e.target.value)}>
          <option value="">— none —</option>
          {columns.map(c => <option key={c} value={c}>{c}</option>)}
          {!columns.includes(settings[field]) && settings[field] &&
            <option value={settings[field]}>{settings[field]} (not in file)</option>}
        </select>
      ) : (
        <input style={input} value={settings[field]}
               onChange={e => set(field, e.target.value)} />
      )}
      {help && <Hint>{help}</Hint>}
    </div>
  );

  return (
    <div>
      {/* ── Status ───────────────────────────────────────────────────── */}
      <div style={{ ...card, display: "flex", alignItems: "center", gap: 16,
                    flexWrap: "wrap",
                    borderColor: running ? "#16a34a" : "#1e293b",
                    background: running ? "#052e1622" : "#0d1829" }}>
        <span style={{ display: "inline-flex", alignItems: "center", gap: 8,
                       fontSize: 13, fontWeight: 700,
                       color: running ? "#4ade80" : "#64748b" }}>
          <span style={{ width: 10, height: 10, borderRadius: "50%",
                         background: running ? "#22c55e" : "#475569",
                         boxShadow: running ? "0 0 10px #22c55e" : "none" }} />
          {running ? "RUNNING" : "STOPPED"}
        </span>

        {scriptSt.running && (
          <Pill colour="#a5b4fc">script · pid {scriptSt.pid} · {fmtUptime(scriptSt.uptime_s)}</Pill>
        )}
        {csvSt.running && (
          <Pill colour="#5eead4">
            csv · {csvSt.published ?? 0} published
            {csvSt.errors > 0 && ` · ${csvSt.errors} errors`}
            {csvSt.last_row_age_s != null && ` · last row ${csvSt.last_row_age_s}s ago`}
          </Pill>
        )}
        {!running && scriptSt.exit_code != null && (
          <span style={{ fontSize: 11, fontFamily: "monospace",
                         color: [0, -15].includes(scriptSt.exit_code) ? "#64748b" : "#fca5a5" }}>
            last exit {scriptSt.exit_code}{scriptSt.exit_code === -15 && " (normal)"}
          </span>
        )}

        <div style={{ marginLeft: "auto", display: "flex", gap: 8, flexWrap: "wrap" }}>
          {!running
            ? <button style={btn("#22c55e", busy)} disabled={busy} onClick={start}>▶  Start</button>
            : <>
                <button style={btn("#f59e0b", busy)} disabled={busy} onClick={restart}>⟳  Restart</button>
                <button style={btn("#ef4444", busy)} disabled={busy} onClick={stop}>■  Stop</button>
              </>}
          <button style={btn("#6b7280", busy)} disabled={busy} onClick={saveOnly}>Save settings</button>
        </div>
      </div>

      {status.env_warning && (
        <Banner colour="#f59e0b" bg="#78350f22">
          <b>No environmental data.</b> In CSV-only mode nothing publishes
          temperature, humidity or smoke, so the watchdog marks every sensor
          OFFLINE after about 25 s and all assets read UNKNOWN. Positions will
          still arrive. Choose <b>CSV + Environment</b> to keep the sensors
          alive.
        </Banner>
      )}
      {running && (
        <Banner colour="#64748b" bg="#0d1829">
          Changes below take effect on <b>Restart</b> — a running source keeps
          the settings it started with.
        </Banner>
      )}

      {/* ── 1 · Source ───────────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ ...lbl, color: "#a5b4fc", fontWeight: 700, marginBottom: 10 }}>
          1 · WHERE LOCALISATION COMES FROM
        </div>
        <div style={{ display: "grid",
                      gridTemplateColumns: "repeat(auto-fit,minmax(210px,1fr))",
                      gap: 10 }}>
          {SOURCES.map(o => {
            const on = src === o.id;
            return (
              <button key={o.id} onClick={() => set("source", o.id)}
                style={{ textAlign: "left", padding: "12px 14px", borderRadius: 8,
                         cursor: "pointer", fontFamily: "monospace",
                         border: `1px solid ${on ? "#6366f1" : "#334155"}`,
                         background: on ? "#6366f122" : "#0a1628" }}>
                <div style={{ fontSize: 12, fontWeight: 700,
                              color: on ? "#a5b4fc" : "#94a3b8" }}>
                  {on ? "● " : "○ "}{o.title}
                </div>
                <div style={{ fontSize: 9.5, color: "#475569", margin: "2px 0 5px" }}>
                  {o.sub}
                </div>
                <div style={{ fontSize: 10, color: on ? "#94a3b8" : "#475569",
                              lineHeight: 1.45 }}>
                  {o.desc}
                </div>
              </button>
            );
          })}
        </div>
      </div>

      {/* ── 2 · Connection ───────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ ...lbl, color: "#5eead4", fontWeight: 700, marginBottom: 10 }}>
          2 · CONNECTION
        </div>
        <div style={{ display: "grid", gridTemplateColumns: "2fr 1fr 2fr", gap: 12 }}>
          <div>
            <span style={lbl}>MQTT HOST</span>
            <input style={input} value={settings.mqtt_host}
                   onChange={e => set("mqtt_host", e.target.value)} />
            <Hint>`mosquitto` in Docker, `localhost` otherwise</Hint>
          </div>
          <div>
            <span style={lbl}>MQTT PORT</span>
            <input style={input} type="number" value={settings.mqtt_port}
                   onChange={e => set("mqtt_port", num(e.target.value, 1883))} />
          </div>
          <div>
            <span style={lbl}>BACKEND API</span>
            <input style={input} value={settings.api_url}
                   onChange={e => set("api_url", e.target.value)} />
            <Hint>Where the script reads the factory configuration</Hint>
          </div>
        </div>
      </div>

      {/* ── 3 · CSV source ───────────────────────────────────────────── */}
      {usesCsv && (
        <div style={{ ...card, borderColor: "#0f766e" }}>
          <div style={{ ...lbl, color: "#5eead4", fontWeight: 700, marginBottom: 10 }}>
            3 · CSV LOCALISATION FILE
          </div>

          <div style={{ fontSize: 11, color: "#64748b", marginBottom: 10 }}>
            Have your external simulator write its file in the project's{" "}
            <code style={{ color: "#5eead4" }}>data/</code> folder
            {dataDir && ` (${dataDir} on the server)`}.
            It is followed live — every appended row is published within one
            poll interval, and a restart of the writer (truncate or replace)
            is picked up automatically.
          </div>

          <div style={{ display: "grid", gridTemplateColumns: "2fr auto auto", gap: 10,
                        alignItems: "end", marginBottom: 12 }}>
            <div>
              <span style={lbl}>FILE</span>
              {files.length > 0 ? (
                <select style={input} value={settings.csv_path}
                        onChange={e => { set("csv_path", e.target.value);
                                         doPreview(e.target.value); }}>
                  <option value="">— choose a file —</option>
                  {files.map(f => (
                    <option key={f.name} value={f.name}>
                      {f.name}  ({fmtSize(f.size)})
                    </option>
                  ))}
                </select>
              ) : (
                <input style={input} value={settings.csv_path}
                       placeholder="visualsense.csv"
                       onChange={e => set("csv_path", e.target.value)} />
              )}
            </div>
            <button style={btn("#6b7280")} onClick={loadFiles}>Refresh list</button>
            <button style={btn("#6366f1")} onClick={() => doPreview(settings.csv_path)}>
              Read columns
            </button>
          </div>

          {preview && (
            <div style={{ background: "#050c1a", border: "1px solid #1e293b",
                          borderRadius: 6, padding: 10, marginBottom: 12,
                          fontFamily: "monospace", fontSize: 10,
                          overflowX: "auto" }}>
              <div style={{ color: "#5eead4", marginBottom: 5 }}>
                {preview.has_header ? "Header detected" : "No header — columns are positional"}
                {" · "}delimiter {JSON.stringify(preview.delimiter)}
                {preview.note && ` · ${preview.note}`}
              </div>
              <div style={{ color: "#94a3b8" }}>{preview.columns.join("  |  ")}</div>
              {(preview.sample || []).slice(0, 3).map((r, i) => (
                <div key={i} style={{ color: "#475569" }}>{r.join("  |  ")}</div>
              ))}
            </div>
          )}

          <div style={{ display: "flex", gap: 18, flexWrap: "wrap", marginBottom: 12 }}>
            <Radio name="posmode" value="sensor" cur={settings.csv_position_mode}
                   onPick={v => set("csv_position_mode", v)}
                   label="Rows name a sensor / cell" />
            <Radio name="posmode" value="xy" cur={settings.csv_position_mode}
                   onPick={v => set("csv_position_mode", v)}
                   label="Rows carry x, y coordinates" />
          </div>

          <div style={{ display: "grid",
                        gridTemplateColumns: "repeat(auto-fit,minmax(160px,1fr))",
                        gap: 12 }}>
            {colPicker({ field: "csv_asset_column", label: "ASSET COLUMN", help: "Worker / tag identifier" })}
            {settings.csv_position_mode === "sensor"
              ? colPicker({ field: "csv_sensor_column", label: "SENSOR COLUMN", help: "S07, or a bare cell number" })
              : <>
                  {colPicker({ field: "csv_x_column", label: "X COLUMN" })}
                  {colPicker({ field: "csv_y_column", label: "Y COLUMN" })}
                </>}
            {colPicker({ field: "csv_timestamp_column", label: "TIMESTAMP COLUMN", help: "Optional — stamped on arrival if blank" })}
          </div>

          {settings.csv_position_mode === "xy" && (
            <div style={{ marginTop: 14, paddingTop: 12,
                          borderTop: "1px solid #1e293b" }}>
              <div style={{ ...lbl, color: "#fcd34d" }}>
                COORDINATE → GRID MAPPING
              </div>
              <div style={{ fontSize: 10.5, color: "#64748b", marginBottom: 10 }}>
                cell column = ⌊(x − origin x) ÷ cell width⌋, row likewise.
                Positions outside the floor are clamped to the edge cell rather
                than dropped. The grid itself comes from your factory
                configuration.
              </div>
              <div style={{ display: "grid",
                            gridTemplateColumns: "repeat(auto-fit,minmax(130px,1fr))",
                            gap: 12 }}>
                {[["csv_origin_x", "ORIGIN X"], ["csv_origin_y", "ORIGIN Y"],
                  ["csv_cell_width", "CELL WIDTH"], ["csv_cell_height", "CELL HEIGHT"]]
                  .map(([k, l]) => (
                    <div key={k}>
                      <span style={lbl}>{l}</span>
                      <input style={input} type="number" step="any"
                             value={settings[k]}
                             onChange={e => set(k, num(e.target.value, 0))} />
                    </div>
                  ))}
                <div>
                  <span style={lbl}>Y AXIS</span>
                  <label style={{ display: "flex", alignItems: "center", gap: 8,
                                  cursor: "pointer", paddingTop: 6 }}>
                    <input type="checkbox" checked={settings.csv_invert_y}
                           onChange={e => set("csv_invert_y", e.target.checked)} />
                    <span style={{ fontSize: 11, color: "#e2e8f0" }}>Y points up</span>
                  </label>
                  <Hint>Tick if positions appear upside down</Hint>
                </div>
              </div>
            </div>
          )}

          <div style={{ display: "flex", gap: 18, flexWrap: "wrap", marginTop: 14,
                        paddingTop: 12, borderTop: "1px solid #1e293b",
                        alignItems: "flex-end" }}>
            <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
              <input type="checkbox" checked={settings.csv_from_start}
                     onChange={e => set("csv_from_start", e.target.checked)} />
              <span style={{ fontSize: 11, color: "#e2e8f0" }}>
                Replay the whole file on start
              </span>
            </label>
            <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
              <input type="checkbox" checked={settings.csv_has_header}
                     onChange={e => set("csv_has_header", e.target.checked)} />
              <span style={{ fontSize: 11, color: "#e2e8f0" }}>File has a header row</span>
            </label>
            <div style={{ width: 150 }}>
              <span style={lbl}>POLL (ms)</span>
              <input style={input} type="number" min={20} max={10000}
                     value={settings.csv_poll_ms}
                     onChange={e => set("csv_poll_ms", num(e.target.value, 100))} />
            </div>
          </div>

          {csvSt.running && (
            <div style={{ marginTop: 12, display: "flex", gap: 14, flexWrap: "wrap",
                          fontSize: 10.5, fontFamily: "monospace", color: "#64748b" }}>
              <span>rows {csvSt.rows_read ?? 0}</span>
              <span style={{ color: "#4ade80" }}>published {csvSt.published ?? 0}</span>
              {csvSt.skipped > 0 && <span>skipped {csvSt.skipped}</span>}
              {csvSt.errors > 0 && <span style={{ color: "#fca5a5" }}>errors {csvSt.errors}</span>}
              {csvSt.clamped > 0 && <span style={{ color: "#fcd34d" }}>
                outside the floor {csvSt.clamped} — check origin and cell size</span>}
              {csvSt.reopens > 0 && <span>reopens {csvSt.reopens}</span>}
              {csvSt.assets_seen?.length > 0 &&
                <span>assets {csvSt.assets_seen.slice(0, 8).join(" ")}</span>}
              {csvSt.last_error && <span style={{ color: "#fca5a5" }}>· {csvSt.last_error}</span>}
            </div>
          )}
        </div>
      )}

      {/* ── 4 · Script behaviour ─────────────────────────────────────── */}
      {usesScript && (
        <div style={card}>
          <div style={{ ...lbl, color: "#f59e0b", fontWeight: 700, marginBottom: 10 }}>
            {usesCsv ? "4 · ENVIRONMENT GENERATOR" : "3 · SIMULATOR BEHAVIOUR"}
          </div>
          {usesCsv && (
            <div style={{ fontSize: 11, color: "#64748b", marginBottom: 10 }}>
              The script runs with positions disabled, so it only supplies
              temperature, humidity and smoke. Movement settings below are
              ignored in this mode.
            </div>
          )}
          <div style={{ display: "grid",
                        gridTemplateColumns: "repeat(auto-fit,minmax(170px,1fr))",
                        gap: 12 }}>
            {SCRIPT_FIELDS
              .filter(f => !usesCsv || ["interval", "fire_delay"].includes(f.k))
              .map(f => (
                <div key={f.k}>
                  <span style={lbl}>{f.label}</span>
                  <input style={input} type="number" step={f.step}
                         min={f.min} max={f.max} value={settings[f.k]}
                         onChange={e => set(f.k, num(e.target.value, f.min))} />
                  <Hint>{f.help}</Hint>
                </div>
              ))}
          </div>

          <label style={{ display: "flex", alignItems: "center", gap: 10,
                          cursor: "pointer", marginTop: 14 }}>
            <input type="checkbox" checked={settings.use_config}
                   onChange={e => set("use_config", e.target.checked)} />
            <span style={{ fontSize: 12, color: "#e2e8f0" }}>
              Use the configured factory (grid, zones, sensors, workers,
              authorisations, stations and trajectories)
            </span>
          </label>

          {!settings.use_config && (
            <div style={{ marginTop: 10 }}>
              <div style={{ fontSize: 11, color: "#fcd34d", marginBottom: 8 }}>
                ⚠ Generating a throwaway grid — assets will not match your
                database.
              </div>
              <div style={{ display: "grid",
                            gridTemplateColumns: "repeat(auto-fit,minmax(110px,1fr))",
                            gap: 12 }}>
                {FALLBACK_FIELDS.map(f => (
                  <div key={f.k}>
                    <span style={lbl}>{f.label}</span>
                    <input style={input} type="number" value={settings[f.k]}
                           onChange={e => set(f.k, num(e.target.value, 0))} />
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}

      {/* ── Output ───────────────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ display: "flex", alignItems: "center", marginBottom: 10 }}>
          <span style={{ ...lbl, color: "#94a3b8", fontWeight: 700, margin: 0 }}>
            OUTPUT
          </span>
          <span style={{ marginLeft: "auto", fontSize: 10, color: "#475569" }}>
            {logs.length} line{logs.length === 1 ? "" : "s"}
            {!autoScroll && " · scroll to bottom to follow"}
          </span>
        </div>
        <div ref={logRef}
             onScroll={e => {
               const el = e.currentTarget;
               setAutoScroll(el.scrollHeight - el.scrollTop - el.clientHeight < 30);
             }}
             style={{ background: "#050c1a", border: "1px solid #1e293b",
                      borderRadius: 8, padding: 12, height: 240,
                      overflowY: "auto", minHeight: 0,
                      fontFamily: "monospace", fontSize: 11, lineHeight: 1.65,
                      color: "#94a3b8", whiteSpace: "pre-wrap",
                      wordBreak: "break-word" }}>
          {logs.length === 0
            ? <span style={{ color: "#334155" }}>
                No output yet. Press <b>Start</b> above.
              </span>
            : logs.map((l, i) => (
                <div key={i} style={{ color: lineColour(l) }}>{l}</div>
              ))}
        </div>
      </div>
    </div>
  );
}

// ── small pieces ────────────────────────────────────────────────────────────

function Hint({ children }) {
  return <div style={{ fontSize: 9.5, color: "#475569", marginTop: 3 }}>{children}</div>;
}

function Pill({ colour, children }) {
  return (
    <span style={{ fontSize: 10.5, fontFamily: "monospace", color: colour,
                   border: `1px solid ${colour}44`, background: `${colour}11`,
                   borderRadius: 4, padding: "2px 8px" }}>
      {children}
    </span>
  );
}

function Banner({ colour, bg, children }) {
  return (
    <div style={{ padding: "10px 14px", marginBottom: 14, borderRadius: 8,
                  background: bg, border: `1px solid ${colour}`,
                  fontSize: 11, color: "#e2e8f0", lineHeight: 1.6 }}>
      {children}
    </div>
  );
}

function Radio({ name, value, cur, onPick, label }) {
  return (
    <label style={{ display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
      <input type="radio" name={name} checked={cur === value}
             onChange={() => onPick(value)} />
      <span style={{ fontSize: 11.5, color: cur === value ? "#e2e8f0" : "#64748b" }}>
        {label}
      </span>
    </label>
  );
}

function num(v, fallback) {
  const n = parseFloat(v);
  return Number.isFinite(n) ? n : fallback;
}

function fmtUptime(s) {
  if (s == null) return "—";
  const t = Math.floor(s);
  if (t < 60) return `${t}s`;
  if (t < 3600) return `${Math.floor(t / 60)}m ${t % 60}s`;
  return `${Math.floor(t / 3600)}h ${Math.floor((t % 3600) / 60)}m`;
}

function fmtSize(b) {
  if (b < 1024) return `${b} B`;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(1)} kB`;
  return `${(b / 1024 / 1024).toFixed(1)} MB`;
}

function lineColour(l) {
  const s = l.toLowerCase();
  if (s.includes("error") || s.includes("traceback") || s.includes("exited") || s.includes("⚠"))
    return "#fca5a5";
  if (s.includes("warning") || s.includes("waiting for") || s.includes("truncated") ||
      s.includes("replaced") || s.includes("rewritten"))
    return "#fcd34d";
  if (s.startsWith("[csv]")) return "#5eead4";
  if (s.includes("$ ") || s.includes("mqtt connected")) return "#4ade80";
  if (s.includes("fire ")) return "#fb923c";
  return "#94a3b8";
}
