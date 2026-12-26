import { useCallback, useEffect, useRef, useState } from "react";
import { api, get } from "../lib/api";
import type {
  AppState,
  ConnectionConfig,
  DeviceLetter,
  GateAc,
  GateRow,
  GateState,
  HardwareFilters,
  LogEntry,
  PulseState,
  PulseWindows,
  Reading,
  SoftwareFilters,
  SourceFunc,
  SweepState,
  SyncMode,
  WireMode,
} from "../lib/types";

const MAX_BUFFER = 4000;
const MAX_LOGS = 1500;
/** Points kept on the plot: a 1 ms readback buries a canvas long before this. */
const MAX_GATE_ROWS = 20000;

/** One websocket gate sample -> plot row (t/drive only on continuous runs). */
const gateRowFrom = (msg: Record<string, any>): GateRow => ({
  index: msg.index ?? 0,
  x: typeof msg.x === "number" ? msg.x : undefined,
  measured: msg.measured ?? 0,
  volts: msg.volts ?? 0,
  amps: msg.amps ?? 0,
  ohms: msg.ohms ?? null,
  t: typeof msg.t === "number" ? msg.t : undefined,
  drive: typeof msg.drive === "number" ? msg.drive : undefined,
});

const emptySweepRows = () => ({ A: [], B: [] }) as SweepState["rows"];
const emptyPulseRows = () => ({ A: [], B: [] }) as PulseState["rows"];

export const initialSweep: SweepState = {
  runId: null,
  source: "VOLT",
  running: false,
  aborted: false,
  rows: emptySweepRows(),
  params: null,
};

export const initialPulse: PulseState = {
  runId: null,
  source: "VOLT",
  running: false,
  aborted: false,
  rows: emptyPulseRows(),
  stats: { A: null, B: null },
  skew_ms: null,
  params: null,
};

export const initialGate: GateState = {
  runId: null,
  gate: null,
  channel: null,
  mode: "pulse",
  measure: "CURR",
  chanSource: "VOLT",
  readMode: "gated",
  running: false,
  aborted: false,
  rows: [],
  stats: null,
  skew_ms: null,
  achieved_ms: null,
  span_ms: null,
  aperture_ms: null,
  drive: [],
  warning: null,
  params: null,
};

type SocketMessage = Record<string, any> & { type: string };

export function useApp() {
  const [state, setState] = useState<AppState | null>(null);
  const [buffer, setBuffer] = useState<Record<DeviceLetter, Reading[]>>({
    A: [],
    B: [],
  });
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [sweep, setSweep] = useState<SweepState>(initialSweep);
  const [pulse, setPulse] = useState<PulseState>(initialPulse);
  const [gate, setGate] = useState<GateState>(initialGate);
  const [wsUp, setWsUp] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const mounted = useRef(true);

  const refreshLog = useCallback(async () => {
    try {
      const data = await api.log(300);
      setLogs(data.entries as LogEntry[]);
    } catch {
      /* the websocket will fill it in */
    }
  }, []);

  // Rebuild the sweep/pulse plots from the server's cached last run, so a
  // missed websocket `*_done` frame (drop, reconnect, background tab) does not
  // leave the curve permanently empty.
  const restoreRuns = useCallback((next: AppState) => {
    if (next.job?.state === "running") return;   // never clobber a live run
    const ls = next.last_sweep;
    if (ls) {
      setSweep({
        runId: ls.run_id,
        source: ls.source,
        running: false,
        aborted: Boolean(ls.aborted),
        rows: { A: ls.series.A ?? [], B: ls.series.B ?? [] },
        params: {
          start: ls.params.start,
          stop: ls.params.stop,
          points: ls.params.points,
          delay_ms: ls.params.delay_ms,
          compliance: ls.params.compliance,
          direction: ls.params.direction ?? "forward",
        },
      });
    }
    const lp = next.last_pulse;
    if (lp) {
      setPulse({
        runId: lp.run_id,
        source: lp.source,
        running: false,
        aborted: Boolean(lp.aborted),
        rows: { A: lp.series.A?.rows ?? [], B: lp.series.B?.rows ?? [] },
        stats: { A: lp.series.A?.stats ?? null, B: lp.series.B?.stats ?? null },
        skew_ms: lp.skew_ms ?? null,
        params: {
          peak: lp.params.peak,
          base: lp.params.base,
          width_ms: lp.params.width_ms,
          period_ms: lp.params.period_ms,
          count: lp.params.count,
          delay_ms: lp.params.delay_ms ?? 0,
          read_mode: lp.params.read_mode === "waveform" ? "waveform" : "per_pulse",
          window_ms: lp.params.window_ms,
          interval_ms: lp.params.interval_ms,
        },
      });
    }
    const lg = (next as any).last_gate;
    if (lg) {
      const series = lg.series?.channel;
      setGate({
        runId: lg.run_id,
        gate: lg.gate ?? null,
        channel: lg.channel ?? null,
        mode: lg.mode === "sweep" ? "sweep" : lg.mode === "dc" ? "dc" : "pulse",
        measure: lg.measure === "VOLT" ? "VOLT" : "CURR",
        chanSource: lg.params?.chan_source === "CURR" ? "CURR" : "VOLT",
        readMode: lg.read_mode === "continuous" ? "continuous" : "gated",
        sweepTarget: lg.sweep_target === "channel" ? "channel" : "gate",
        running: false,
        aborted: Boolean(lg.aborted),
        rows: series?.rows ?? [],
        stats: series?.stats ?? null,
        skew_ms: lg.skew_ms ?? null,
        achieved_ms: lg.achieved_ms ?? null,
        span_ms: lg.span_ms ?? null,
        aperture_ms: lg.aperture_ms ?? null,
        drive: Array.isArray(lg.drive) ? lg.drive : [],
        warning: lg.warning || null,
        params: lg.params ?? null,
      });
    }
  }, []);

  const refreshState = useCallback(async () => {
    try {
      const next = (await get("/api/state")) as AppState;
      setState(next);
      restoreRuns(next);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [restoreRuns]);

  useEffect(() => {
    mounted.current = true;
    refreshState();
    refreshLog();
    return () => {
      mounted.current = false;
    };
  }, [refreshState, refreshLog]);

  useEffect(() => {
    let socket: WebSocket | null = null;
    let retry: number | undefined;
    let closed = false;

    // Continuous readback can land thousands of points a second; append them
    // in one state update and keep only the newest window on the plot (the
    // session CSV keeps every row).
    const appendGateRows = (added: GateRow[]) =>
      setGate((prev) => ({
        ...prev,
        running: true,
        rows: [...prev.rows, ...added].slice(-MAX_GATE_ROWS),
      }));

    const handle = (msg: SocketMessage) => {
      switch (msg.type) {
        case "hello":
          if (msg.state) setState(msg.state);
          break;
        case "device":
          if (msg.device) {
            const device = msg.device;
            setState((prev) =>
              prev
                ? {
                    ...prev,
                    devices: { ...prev.devices, [device.letter]: device },
                  }
                : prev,
            );
          }
          break;
        case "settings":
          setState((prev) =>
            prev && msg.settings ? { ...prev, settings: msg.settings } : prev,
          );
          break;
        case "stream":
          setState((prev) =>
            prev && msg.stream ? { ...prev, stream: msg.stream } : prev,
          );
          break;
        case "job":
          setState((prev) => (prev && msg.job ? { ...prev, job: msg.job } : prev));
          break;
        case "session":
          setState((prev) =>
            prev && msg.session ? { ...prev, session: msg.session } : prev,
          );
          break;
        case "reading": {
          if (!msg.readings) break;
          setBuffer((prev) => {
            const next = { ...prev };
            for (const reading of msg.readings ?? []) {
              const letter = reading.device as DeviceLetter;
              const list = [...(next[letter] ?? []), reading];
              next[letter] = list.slice(-MAX_BUFFER);
            }
            return next;
          });
          setState((prev) => {
            if (!prev) return prev;
            const devices = { ...prev.devices };
            for (const reading of msg.readings ?? []) {
              const letter = reading.device as DeviceLetter;
              devices[letter] = {
                ...devices[letter],
                last: reading,
                stats: reading.stats ?? devices[letter].stats,
              };
            }
            return { ...prev, devices };
          });
          break;
        }
        case "sweep_start":
          setSweep({
            runId: msg.run_id ?? null,
            source: msg.source ?? "VOLT",
            running: true,
            aborted: false,
            rows: { A: [], B: [] },
            params: {
              start: msg.params?.start ?? 0,
              stop: msg.params?.stop ?? 1,
              points: msg.params?.points ?? 0,
              delay_ms: msg.params?.delay_ms ?? 0,
              compliance: msg.params?.compliance ?? 0,
              direction: msg.direction ?? msg.params?.direction ?? "forward",
            },
          });
          break;
        case "sweep_point":
          // the job frame only fires at start and end, so track live progress
          // from the point frames (a double sweep is 2 x points)
          if (typeof msg.progress === "number") {
            setState((prev) =>
              prev
                ? {
                    ...prev,
                    job: {
                      ...prev.job,
                      progress: msg.progress,
                      total: msg.total ?? prev.job.total,
                    },
                  }
                : prev,
            );
          }
          if (msg.rows?.[0]) {
            setSweep((prev) => {
              const rows = { ...prev.rows };
              for (const row of msg.rows ?? []) {
                const letter = row.device as DeviceLetter;
                rows[letter] = [...(rows[letter] ?? []), row];
              }
              return { ...prev, rows, running: true };
            });
          }
          break;
        case "sweep_done":
          setSweep((prev) => ({
            ...prev,
            running: false,
            aborted: Boolean(msg.aborted),
            rows: msg.series
              ? { A: msg.series.A ?? [], B: msg.series.B ?? [] }
              : prev.rows,
          }));
          break;
        case "pulse_start":
          setPulse({
            runId: msg.run_id ?? null,
            source: msg.source ?? "VOLT",
            running: true,
            aborted: false,
            rows: { A: [], B: [] },
            stats: { A: null, B: null },
            skew_ms: msg.skew_ms ?? null,
            params: {
              peak: msg.params?.peak ?? 0,
              base: msg.params?.base ?? 0,
              width_ms: msg.params?.width_ms ?? 1,
              period_ms: msg.params?.period_ms ?? 10,
              count: msg.params?.count ?? 0,
              delay_ms: msg.params?.delay_ms ?? 0,
              read_mode:
                msg.read_mode === "waveform"
                  ? "waveform"
                  : msg.read_mode === "ac"
                    ? "ac"
                    : "per_pulse",
              window_ms: msg.window_ms,
              interval_ms: msg.interval_ms,
            },
          });
          break;
        case "pulse_point":
          if (msg.device) {
            const letter = msg.device as DeviceLetter;
            setPulse((prev) => ({
              ...prev,
              running: true,
              rows: {
                ...prev.rows,
                [letter]: [
                  ...(prev.rows[letter] ?? []),
                  {
                    index: msg.index ?? 0,
                    measured: msg.measured ?? 0,
                    volts: msg.volts ?? 0,
                    amps: msg.amps ?? 0,
                    ohms: msg.ohms ?? null,
                    t_ms: msg.t_ms,
                    pulse: msg.pulse,
                    sample: msg.sample,
                    level: msg.level,
                  },
                ],
              },
            }));
          }
          break;
        case "pulse_done": {
          const series = msg.series ?? {};
          setPulse((prev) => ({
            ...prev,
            running: false,
            aborted: Boolean(msg.aborted),
            skew_ms: msg.skew_ms ?? prev.skew_ms,
            rows: {
              A: series.A?.rows ?? prev.rows.A,
              B: series.B?.rows ?? prev.rows.B,
            },
            stats: {
              A: series.A?.stats ?? prev.stats.A,
              B: series.B?.stats ?? prev.stats.B,
            },
            ac: {
              A: series.A?.ac ?? null,
              B: series.B?.ac ?? null,
            },
            windows: {
              A: series.A?.windows ?? null,
              B: series.B?.windows ?? null,
            },
          }));
          break;
        }
        case "gate_start":
          setGate({
            runId: msg.run_id ?? null,
            gate: msg.gate ?? null,
            channel: msg.channel ?? null,
            mode: msg.mode === "sweep" ? "sweep" : msg.mode === "dc" ? "dc" : "pulse",
            measure: msg.measure === "VOLT" ? "VOLT" : "CURR",
            chanSource: msg.params?.chan_source === "CURR" ? "CURR" : "VOLT",
            readMode: msg.read_mode === "continuous" ? "continuous" : "gated",
            sweepTarget: msg.sweep_target === "channel" ? "channel" : "gate",
            running: true,
            aborted: false,
            rows: [],
            stats: null,
            skew_ms: msg.skew_ms ?? null,
            achieved_ms: null,
            span_ms: typeof msg.span_ms === "number" ? msg.span_ms : null,
            aperture_ms: typeof msg.aperture_ms === "number" ? msg.aperture_ms : null,
            drive: Array.isArray(msg.drive) ? (msg.drive as { x: number; y: number }[]) : [],
            warning: null,
            params: msg.params ?? null,
          });
          break;
        case "gate_point":
          if (msg.role === "channel") {
            appendGateRows([gateRowFrom(msg)]);
          }
          break;
        case "gate_points":
          if (Array.isArray(msg.points) && msg.points.length) {
            appendGateRows(msg.points.map(gateRowFrom));
          }
          break;
        case "gate_done": {
          const series = msg.series?.channel;
          setGate((prev) => ({
            ...prev,
            running: false,
            aborted: Boolean(msg.aborted),
            rows: series?.rows ? series.rows.slice(-MAX_GATE_ROWS) : prev.rows,
            stats: series?.stats ?? prev.stats,
            skew_ms: msg.skew_ms ?? prev.skew_ms,
            achieved_ms: msg.achieved_ms ?? prev.achieved_ms ?? null,
            span_ms: typeof msg.span_ms === "number" ? msg.span_ms : prev.span_ms ?? null,
            aperture_ms:
              typeof msg.aperture_ms === "number" ? msg.aperture_ms : prev.aperture_ms ?? null,
            drive: Array.isArray(msg.drive) ? (msg.drive as { x: number; y: number }[]) : prev.drive,
            readMode: msg.read_mode === "continuous" ? "continuous" : prev.readMode,
            warning: msg.warning ? String(msg.warning) : null,
            ac: (series as { ac?: GateAc | null } | undefined)?.ac ?? prev.ac ?? null,
            windows: (series as { windows?: PulseWindows | null } | undefined)?.windows
              ?? null,
          }));
          break;
        }
        case "log": {
          // The server batches console lines (~100 ms) so a live stream does
          // not force one render per SCPI command.
          const incoming: LogEntry[] = Array.isArray(msg.entries)
            ? (msg.entries as LogEntry[])
            : msg.entry
              ? [msg.entry as LogEntry]
              : [];
          if (incoming.length) {
            setLogs((prev) => [...prev, ...incoming].slice(-MAX_LOGS));
          }
          break;
        }
        case "filters":
          if (msg.filters) {
            setState((prev) => (prev ? { ...prev, filters: msg.filters } : prev));
          }
          break;
        default:
          break;
      }
    };

    const connect = () => {
      const proto = window.location.protocol === "https:" ? "wss" : "ws";
      socket = new WebSocket(`${proto}://${window.location.host}/ws`);
      socket.onopen = () => {
        setWsUp(true);
        refreshState();
      };
      socket.onmessage = (event) => {
        try {
          handle(JSON.parse(event.data) as SocketMessage);
        } catch {
          /* ignore malformed frames */
        }
      };
      socket.onclose = () => {
        setWsUp(false);
        if (!closed) retry = window.setTimeout(connect, 1500);
      };
      socket.onerror = () => socket?.close();
    };

    connect();
    return () => {
      closed = true;
      window.clearTimeout(retry);
      socket?.close();
    };
  }, [refreshState]);

  const act = useCallback(
    async <T,>(label: string, fn: () => Promise<T>): Promise<T | undefined> => {
      setBusy(label);
      setError(null);
      try {
        const result = await fn();
        await refreshState();
        return result;
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return undefined;
      } finally {
        if (mounted.current) setBusy(null);
      }
    },
    [refreshState],
  );

  const actions = {
    refreshState,
    connect: (letter: DeviceLetter, cfg: ConnectionConfig) =>
      act(`connect ${letter}`, () => api.connect(letter, cfg)),
    disconnect: (letter: DeviceLetter) =>
      act(`disconnect ${letter}`, () => api.disconnect(letter)),
    reboot: (letter: DeviceLetter) =>
      act(`reboot ${letter}`, () => api.reboot(letter)),
    // The instrument's own settings: a mode read back from the card, and its two
    // self checks.  A failing result code is a *result*, so it arrives as a 200
    // and the panel has to show it; only an unreachable unit is an error.
    setHcap: (letter: DeviceLetter, on: boolean | null) =>
      act("configure", () => api.hcap(letter, on)),
    selfTest: (letter: DeviceLetter) =>
      act("self test", () => api.selfTest(letter)),
    selfCalibrate: (letter: DeviceLetter) =>
      act("calibrating", () => api.selfCal(letter)),
    setOutput: (letter: DeviceLetter, on: boolean) =>
      act("output", () => api.output(letter, on)),
    setAllOutputs: (on: boolean) => act("outputs", () => api.outputs(on)),
    panic: () => act("panic", () => api.panic()),
    // Deliberately not `act()`: that refreshes /api/state afterwards, and the
    // server is going down right now, so the refresh would fail and paint an
    // "action failed" toast over a restart that worked.  The websocket
    // reconnects on its own and its `hello` frame restores the page.
    restartServer: async () => {
      setError(null);
      setBusy("restart");
      try {
        return await api.restartServer();
      } catch (err) {
        setError(err instanceof Error ? err.message : String(err));
        return undefined;
      } finally {
        if (mounted.current) setBusy(null);
      }
    },
    configure: (payload: {
      /** Card to program; omitted means every selected card. */
      device?: DeviceLetter;
      source: SourceFunc;
      level: number;
      compliance: number;
      auto_range: boolean;
      wire: WireMode;
      sync_mode?: SyncMode;
    }) => act("configure", () => api.configure(payload)),
    setTargets: (targets: DeviceLetter[]) =>
      act("targets", () => api.targets(targets)),
    autoSetup: () => act("configure", () => api.autoSetup()),
    measureOnce: () =>
      act("measure", async () => {
        const res = (await api.measure()) as {
          readings?: (Reading & { device?: DeviceLetter })[];
        };
        // Feed the one-shot into the live buffer too, so the plot shows it even
        // if the matching websocket `reading` frame was missed.
        const readings = res?.readings;
        if (Array.isArray(readings)) {
          setBuffer((prev) => {
            const next = { ...prev };
            for (const r of readings) {
              const letter = r.device;
              if (!letter) continue;
              const list = next[letter] ?? [];
              const tail = list[list.length - 1];
              if (tail && tail.time === r.time) continue; // already via ws
              next[letter] = [...list, r].slice(-MAX_BUFFER);
            }
            return next;
          });
        }
        return res;
      }),
    setAc: (payload: {
      device?: DeviceLetter;
      enabled?: boolean;
      amplitude?: number;
      frequency?: number;
    }) => act("configure", () => api.setAc(payload)),
    setFilters: (payload: {
      hardware?: Partial<HardwareFilters>;
      software?: Partial<SoftwareFilters>;
    }) => act("configure", () => api.setFilters(payload)),
    resetFilterHistory: () => act("filters", () => api.resetFilters()),
    captureZero: () => act("filters", () => api.captureZero()),
    streamStart: (interval_ms: number) =>
      act("stream", () => api.streamStart(interval_ms)),
    streamStop: () => act("stream", () => api.streamStop()),
    runSweep: (payload: Record<string, unknown>) =>
      act("sweep", () => api.sweep(payload)),
    runPulse: (payload: Record<string, unknown>) =>
      act("pulse", () => api.pulse(payload)),
    stopJob: () => act("stop", () => api.stopJob()),
    scpi: (letter: DeviceLetter, command: string) =>
      api.scpi(letter, command),
    scan: (ip: string, port: number) =>
      act("scan", () => api.scan(ip, port)),
    newSession: (name: string) =>
      act("session", async () => {
        await api.newSession(name);
        setBuffer({ A: [], B: [] });
      }),
    clearData: () =>
      act("clear", async () => {
        await api.clearSession();
        setBuffer({ A: [], B: [] });
        setSweep(initialSweep);
        setPulse(initialPulse);
      }),
    discardSession: (name: string) =>
      act("clear", async () => {
        await api.discardSession(name);
        setBuffer({ A: [], B: [] });
        setSweep(initialSweep);
        setPulse(initialPulse);
        setGate(initialGate);
      }),
    download: (kind: string, fallback: string) =>
      act("download", () => api.download(kind, fallback)),
    downloadReport: (kind: string, fallback: string, query = "") =>
      act("report", () => api.report(kind, fallback, query)),
    clearBuffer: () => setBuffer({ A: [], B: [] }),
    clearSweep: () => setSweep(initialSweep),
    clearPulse: () => setPulse(initialPulse),
    runGate: (payload: Record<string, unknown>) =>
      act("gate", () => api.gate(payload)),
    clearGate: () => setGate(initialGate),
    clearLogs: () => setLogs([]),
    dismissError: () => setError(null),
  };

  return {
    state,
    buffer,
    logs,
    sweep,
    pulse,
    gate,
    wsUp,
    busy,
    error,
    actions,
  };
}

export type AppApi = ReturnType<typeof useApp>;
