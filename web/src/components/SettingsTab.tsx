import { useEffect, useState } from "react";
import type { AppApi } from "../hooks/useApp";
import { useStored } from "../lib/persist";
import { setTheme, useTheme } from "../lib/theme";
import type { Theme } from "../lib/theme";
import NumberField from "./NumberField";
import { Panel, Segmented } from "./ui";

/** Seconds as "2 h 14 min" / "37 s": an uptime is read at a glance, not parsed. */
function elapsed(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "—";
  const total = Math.floor(seconds);
  const s = total % 60;
  const m = Math.floor(total / 60) % 60;
  const h = Math.floor(total / 3600) % 24;
  const d = Math.floor(total / 86400);
  const pad = (n: number) => String(n).padStart(2, "0");
  if (d) return `${d} d ${h} h`;
  if (h) return `${h} h ${pad(m)} min`;
  if (m) return `${m} min ${pad(s)} s`;
  return `${s} s`;
}

/** How many preferences this browser has stored (see lib/persist). */
const PREF_PREFIX = "keysight-connect.ui.";

function storedPreferences(): number {
  try {
    return Object.keys(localStorage).filter((key) => key.startsWith(PREF_PREFIX))
      .length;
  } catch {
    return 0;
  }
}

function Fact({
  label,
  value,
  mono = false,
  title,
}: {
  label: string;
  value: string;
  mono?: boolean;
  title?: string;
}) {
  return (
    <div className="fact">
      <span className="fact-label">{label}</span>
      <span
        className={`fact-value${mono ? " is-mono" : ""}`}
        title={title ?? value}
      >
        {value}
      </span>
    </div>
  );
}

export default function SettingsTab({ app }: { app: AppApi }) {
  const { state, wsUp, busy, actions } = app;
  const server = state?.server;
  const theme = useTheme();
  const [now, setNow] = useState(() => Date.now());

  // The default the Source / Measure tab opens with. It writes the same key the
  // tab stores its own form under, so the tab picks it up the next time it is
  // mounted — the two are never on screen together, so they cannot disagree.
  const [intervalMs, setIntervalMs] = useStored<number>("measure.interval_ms", 100);

  const [armed, setArmed] = useState(false);       // restart: first click
  const [restarting, setRestarting] = useState(false);
  const [dropped, setDropped] = useState(false);   // the socket went away
  const [resetArmed, setResetArmed] = useState(false);
  // Cheap enough to read per render, and then the count on the button follows a
  // reset (and another tab's typing) without any bookkeeping of its own.
  const prefs = storedPreferences();

  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  // A restart answers first and re-execs half a second later, so "done" cannot
  // be the HTTP reply — it is the websocket coming back. Watching for the drop
  // first keeps the state from flipping straight back while the old process is
  // still up and finishing.
  useEffect(() => {
    if (!restarting) return;
    if (!wsUp) {
      setDropped(true);
      return;
    }
    if (dropped) {
      setRestarting(false);
      setDropped(false);
    }
  }, [wsUp, restarting, dropped]);

  // A half-pressed button is not a mode: it forgets itself after a few seconds.
  useEffect(() => {
    if (!armed) return;
    const id = window.setTimeout(() => setArmed(false), 6000);
    return () => window.clearTimeout(id);
  }, [armed]);

  // If the socket never comes back -- an exec that failed, a machine that went
  // down with it -- the button must not stay pressed for ever, and the panel
  // has to say that waiting is not going to end.
  useEffect(() => {
    if (!restarting) return;
    const id = window.setTimeout(() => {
      setRestarting(false);
      setDropped(true);
    }, 25000);
    return () => window.clearTimeout(id);
  }, [restarting]);

  useEffect(() => {
    if (!resetArmed) return;
    const id = window.setTimeout(() => setResetArmed(false), 6000);
    return () => window.clearTimeout(id);
  }, [resetArmed]);

  const uptime = server ? elapsed(now / 1000 - server.started) : "—";
  const address =
    server && server.host
      ? `${server.host}:${server.port ?? "?"}`
      : server
        ? "in-process (no listener of its own)"
        : "—";

  const doRestart = async () => {
    setArmed(false);
    setRestarting(true);
    setDropped(false);
    const answer = await actions.restartServer();
    if (!answer) {
      // The request itself failed, so nothing is going to come back on its own.
      setRestarting(false);
      setDropped(false);
    }
  };

  const resetPreferences = () => {
    setResetArmed(false);
    try {
      for (const key of Object.keys(localStorage)) {
        if (key.startsWith(PREF_PREFIX)) localStorage.removeItem(key);
      }
    } catch {
      /* storage unavailable: nothing was stored in the first place */
    }
    // Every tab reads its own form on mount, so a reload is what makes the
    // cleared values visible; there is no shared store to push into.
    window.location.reload();
  };

  return (
    <div className="settings-tab">
      <Panel
        title="Server"
        subtitle="The backend that drives the instruments — restarting it does not reset the units, and resetting a unit does not restart it"
      >
        <div className="settings-grid">
          <Fact label="Version" value={server?.version ?? "—"} />
          <Fact label="Uptime" value={uptime} />
          <Fact label="Address" value={address} mono />
          <Fact label="Process" value={server?.pid ? `pid ${server.pid}` : "—"} mono />
          <Fact label="Python" value={server?.python ?? "—"} />
          <Fact label="Session" value={server?.session ?? "none"} mono />
          <Fact
            label={server?.frozen ? "Relaunched as" : "Restarts as"}
            value={(server?.command ?? []).join(" ") || "—"}
            mono
            title={(server?.command ?? []).join(" ")}
          />
          <Fact label="Data directory" value={server?.data_dir ?? "—"} mono />
        </div>

        <div className="settings-actions">
          <button
            type="button"
            className={`btn ${armed ? "danger" : "ghost"}`}
            disabled={restarting || Boolean(busy)}
            onClick={() => (armed ? doRestart() : setArmed(true))}
            title="Every output is switched off first, then the backend process replaces itself with the same command line"
          >
            {restarting
              ? dropped
                ? "Restarting — waiting for the server…"
                : "Restarting…"
              : armed
                ? "Click again to restart the server"
                : "Restart server"}
          </button>
          <span className="hint-text">
            Outputs go off, the buffered rows are written, the session is closed, then
            the process re-execs itself on the same port — the uptime above is the
            proof. A restart opens a new session: what was measured before it stays in
            its own folder, whole. The page reconnects by itself, but the app's links to
            the units do not survive it — connect each card again in the sidebar (its
            form is remembered) and press Apply.
          </span>
        </div>
        {dropped && !restarting ? (
          <p className="warn-text">
            the server did not come back — check the console that started it
            (<code> journalctl -f </code>, or its terminal), then reload this page
          </p>
        ) : null}
      </Panel>

      <Panel
        title="Preferences"
        subtitle="Kept in this browser (localStorage), not on the instrument — another browser or machine has its own"
      >
        <div className="settings-row">
          <div className="settings-row-label">
            <label className="field-label">Theme</label>
            <span className="field-hint">the same switch as the one in the header</span>
          </div>
          <Segmented<Theme>
            value={theme}
            onChange={(next) => setTheme(next)}
            options={[
              { value: "dark", label: "Dark" },
              { value: "light", label: "Light" },
            ]}
          />
        </div>

        <div className="settings-row">
          <div className="settings-row-label">
            <label className="field-label">Default sample interval</label>
            <span className="field-hint">
              what Source / Measure opens with; one sample per interval, and one AC
              waveform step per sample
            </span>
          </div>
          <div className="interval-field">
            <NumberField
              value={intervalMs}
              onChange={(value) => setIntervalMs(Math.max(0.1, value))}
              units={[
                { label: "ms", scale: 1 },
                { label: "s", scale: 1000 },
              ]}
            />
          </div>
        </div>

        <div className="settings-actions">
          <button
            type="button"
            className={`btn ${resetArmed ? "danger" : "subtle"}`}
            onClick={() => (resetArmed ? resetPreferences() : setResetArmed(true))}
            title="Forgets every form value this browser has stored for the app"
          >
            {resetArmed ? "Click again to forget them" : `Reset preferences (${prefs})`}
          </button>
          <span className="hint-text">
            clears the stored forms of every tab — levels, compliances, sweep and pulse
            parameters, the plot choices — and reloads the page. Nothing on the
            instruments and nothing in the session is touched.
          </span>
        </div>
      </Panel>
    </div>
  );
}
