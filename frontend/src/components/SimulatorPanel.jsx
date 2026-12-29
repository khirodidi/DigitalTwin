// =============================================================================
// frontend/src/components/SimulatorPanel.jsx — Configuration Tab 5
//
// Runs the WSN simulator from the dashboard. The simulator is a child process
// of the backend, so there is nothing to launch in a second terminal: set the
// parameters here, press Start, and watch its output.
//
// Settings persist in factory_config, so they survive a restart like every
// other factory setting.
// =============================================================================

import { useState, useEffect, useRef, useCallback } from "react";

const API = process.env.REACT_APP_API_URL || "http://localhost:8000";

const POLL_RUNNING = 1500;   // ms — while running, keep the log moving
const POLL_IDLE    = 5000;   // ms — when stopped, just notice if it dies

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

// Field definitions drive both the form and the numeric clamping hints.
const FIELDS = [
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
  { k: "cols",      label: "COLUMNS",   min: 1, max: 50 },
  { k: "rows",      label: "ROWS",      min: 1, max: 50 },
  { k: "workers",   label: "WORKERS",   min: 0, max: 200 },
  { k: "forklifts", label: "FORKLIFTS", min: 0, max: 200 },
  { k: "pallets",   label: "PALLETS",   min: 0, max: 200 },
];

export default function SimulatorPanel({ showToast }) {
  const [settings, setSettings] = useState(null);
  const [status,   setStatus]   = useState({ running: false });
  const [logs,     setLogs]     = useState([]);
  const [busy,     setBusy]     = useState(false);
  const [autoScroll, setAutoScroll] = useState(true);
  const logRef = useRef(null);

  const toast = useCallback((m, t) => {
    if (showToast) showToast(m, t);
  }, [showToast]);

  // ── Load persisted settings once ─────────────────────────────────────────
  useEffect(() => {
    fetch(`${API}/api/simulator/settings`)
      .then(r => r.json())
      .then(setSettings)
      .catch(() => toast("Could not load simulator settings", "error"));
  }, [toast]);

  // ── Poll status + logs. Interval depends on whether it is running, so a
  //    stopped simulator does not generate constant traffic. ───────────────
  useEffect(() => {
    let cancelled = false;
    let timer;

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

  // Keep the log pinned to the bottom unless the operator scrolled up.
  useEffect(() => {
    if (autoScroll && logRef.current) {
      logRef.current.scrollTop = logRef.current.scrollHeight;
    }
  }, [logs, autoScroll]);

  function onLogScroll(e) {
    const el = e.currentTarget;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 30;
    setAutoScroll(atBottom);
  }

  const set = (k, v) => setSettings(p => ({ ...p, [k]: v }));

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
      // The backend reports an immediate exit with the child's own output,
      // which is almost always the actual cause (bad broker host, etc.).
      toast(String(e.message).slice(0, 200), "error");
      return null;
    } finally {
      setBusy(false);
    }
  }

  async function start()   { if (await call("start", settings)) toast("Simulator started"); }
  async function stop()    { if (await call("stop"))            toast("Simulator stopped"); }
  async function restart() { if (await call("restart", settings)) toast("Simulator restarted"); }

  async function saveOnly() {
    setBusy(true);
    try {
      const r = await fetch(`${API}/api/simulator/settings`, {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(settings),
      });
      if (!r.ok) throw new Error((await r.json()).detail || "save failed");
      toast("Settings saved");
    } catch (e) {
      toast(String(e.message).slice(0, 200), "error");
    } finally {
      setBusy(false);
    }
  }

  if (!settings) {
    return <div style={{ padding: 40, color: "#334155", fontSize: 13 }}>
      Loading simulator settings…
    </div>;
  }

  const running = !!status.running;

  return (
    <div>
      {/* ── Status strip ─────────────────────────────────────────────── */}
      <div style={{
        ...card, display: "flex", alignItems: "center", gap: 16, flexWrap: "wrap",
        borderColor: running ? "#16a34a" : "#1e293b",
        background: running ? "#052e1622" : "#0d1829",
      }}>
        <span style={{
          display: "inline-flex", alignItems: "center", gap: 8,
          fontSize: 13, fontWeight: 700,
          color: running ? "#4ade80" : "#64748b",
        }}>
          <span style={{
            width: 10, height: 10, borderRadius: "50%",
            background: running ? "#22c55e" : "#475569",
            boxShadow: running ? "0 0 10px #22c55e" : "none",
          }} />
          {running ? "RUNNING" : "STOPPED"}
        </span>

        {running && (
          <span style={{ fontSize: 11, color: "#64748b", fontFamily: "monospace" }}>
            pid {status.pid} · up {fmtUptime(status.uptime_s)}
          </span>
        )}
        {!running && status.exit_code != null && (
          <span style={{ fontSize: 11, fontFamily: "monospace",
                         color: status.exit_code === 0 || status.exit_code === -15
                                ? "#64748b" : "#fca5a5" }}>
            last exit code {status.exit_code}
            {status.exit_code === -15 && " (stopped normally)"}
          </span>
        )}

        <div style={{ marginLeft: "auto", display: "flex", gap: 8, flexWrap: "wrap" }}>
          {!running && (
            <button style={btn("#22c55e", busy)} disabled={busy} onClick={start}>
              ▶  Start simulator
            </button>
          )}
          {running && (
            <>
              <button style={btn("#f59e0b", busy)} disabled={busy} onClick={restart}>
                ⟳  Restart
              </button>
              <button style={btn("#ef4444", busy)} disabled={busy} onClick={stop}>
                ■  Stop
              </button>
            </>
          )}
          <button style={btn("#6b7280", busy)} disabled={busy} onClick={saveOnly}>
            Save settings
          </button>
        </div>
      </div>

      {running && (
        <div style={{
          ...card, padding: "9px 14px", fontSize: 11, color: "#94a3b8",
          borderColor: "#1e3a5f",
        }}>
          Changes below are applied on <b>Restart</b> — the running process keeps
          the settings it was started with.
        </div>
      )}

      {/* ── Connection ───────────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ ...lbl, color: "#a5b4fc", fontWeight: 700, marginBottom: 10 }}>
          1 · CONNECTION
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
            <input style={input} type="number" min={1} max={65535}
                   value={settings.mqtt_port}
                   onChange={e => set("mqtt_port", num(e.target.value, 1883))} />
          </div>
          <div>
            <span style={lbl}>BACKEND API</span>
            <input style={input} value={settings.api_url}
                   onChange={e => set("api_url", e.target.value)} />
            <Hint>Where the simulator reads the factory configuration</Hint>
          </div>
        </div>
      </div>

      {/* ── Behaviour ────────────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ ...lbl, color: "#5eead4", fontWeight: 700, marginBottom: 10 }}>
          2 · BEHAVIOUR
        </div>
        <div style={{ display: "grid",
                      gridTemplateColumns: "repeat(auto-fit,minmax(170px,1fr))",
                      gap: 12 }}>
          {FIELDS.map(f => (
            <div key={f.k}>
              <span style={lbl}>{f.label}</span>
              <input style={input} type="number"
                     step={f.step} min={f.min} max={f.max}
                     value={settings[f.k]}
                     onChange={e => set(f.k, num(e.target.value, f.min))} />
              <Hint>{f.help}</Hint>
            </div>
          ))}
        </div>
      </div>

      {/* ── Factory source ───────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ ...lbl, color: "#f59e0b", fontWeight: 700, marginBottom: 10 }}>
          3 · FACTORY SOURCE
        </div>

        <label style={{ display: "flex", alignItems: "center", gap: 10,
                        cursor: "pointer", marginBottom: 10 }}>
          <input type="checkbox" checked={settings.use_config}
                 onChange={e => set("use_config", e.target.checked)} />
          <span style={{ fontSize: 12, color: "#e2e8f0" }}>
            Use the configured factory (grid, zones, sensors, workers,
            authorisations, stations and trajectories)
          </span>
        </label>

        {settings.use_config ? (
          <div style={{ fontSize: 11, color: "#4ade80" }}>
            ✓ The simulator reads the live configuration, so assets respect
            their authorisations, avoid impassable cells and dwell on their
            working stations.
          </div>
        ) : (
          <>
            <div style={{ fontSize: 11, color: "#fcd34d", marginBottom: 10 }}>
              ⚠ Ignoring the configured factory. The simulator generates a
              throwaway grid — useful for a smoke test, but the assets will not
              match the ones in your database.
            </div>
            <div style={{ display: "grid",
                          gridTemplateColumns: "repeat(auto-fit,minmax(110px,1fr))",
                          gap: 12 }}>
              {FALLBACK_FIELDS.map(f => (
                <div key={f.k}>
                  <span style={lbl}>{f.label}</span>
                  <input style={input} type="number" min={f.min} max={f.max}
                         value={settings[f.k]}
                         onChange={e => set(f.k, num(e.target.value, f.min))} />
                </div>
              ))}
            </div>
          </>
        )}
      </div>

      {/* ── Output ───────────────────────────────────────────────────── */}
      <div style={card}>
        <div style={{ display: "flex", alignItems: "center", marginBottom: 10 }}>
          <span style={{ ...lbl, color: "#94a3b8", fontWeight: 700, margin: 0 }}>
            4 · SIMULATOR OUTPUT
          </span>
          <span style={{ marginLeft: "auto", fontSize: 10, color: "#475569" }}>
            {logs.length} line{logs.length === 1 ? "" : "s"}
            {!autoScroll && " · scroll to bottom to follow"}
          </span>
        </div>

        <div ref={logRef} onScroll={onLogScroll} style={{
          background: "#050c1a", border: "1px solid #1e293b", borderRadius: 8,
          padding: 12, height: 260, overflowY: "auto", minHeight: 0,
          fontFamily: "monospace", fontSize: 11, lineHeight: 1.65,
          color: "#94a3b8", whiteSpace: "pre-wrap", wordBreak: "break-word",
        }}>
          {logs.length === 0
            ? <span style={{ color: "#334155" }}>
                No output yet. Press <b>Start simulator</b> above.
              </span>
            : logs.map((l, i) => (
                <div key={i} style={{ color: lineColour(l) }}>{l}</div>
              ))}
        </div>
      </div>
    </div>
  );
}

// ── helpers ─────────────────────────────────────────────────────────────────

function Hint({ children }) {
  return <div style={{ fontSize: 9.5, color: "#475569", marginTop: 3 }}>{children}</div>;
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

function lineColour(l) {
  const s = l.toLowerCase();
  if (s.includes("error") || s.includes("traceback") || s.includes("exited"))
    return "#fca5a5";
  if (s.includes("⚠") || s.includes("warning") || s.includes("blocked"))
    return "#fcd34d";
  if (s.startsWith("$ ") || s.includes("mqtt connected")) return "#4ade80";
  if (s.includes("fire ")) return "#fb923c";
  return "#94a3b8";
}
