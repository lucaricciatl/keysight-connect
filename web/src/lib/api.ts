import type {
  AcSetting,
  AppState,
  ConnectionConfig,
  FiltersState,
  HardwareFilters,
  SoftwareFilters,
  SourceFunc,
  SyncMode,
  WireMode,
} from "./types";

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...init,
  });
  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === "string") detail = body.detail;
      else if (Array.isArray(body?.detail)) detail = JSON.stringify(body.detail);
    } catch {
      /* keep the status text */
    }
    throw new Error(detail);
  }
  return (await response.json()) as T;
}

export const get = <T,>(path: string) => request<T>(path);
export const post = <T,>(path: string, body: unknown = {}) =>
  request<T>(path, { method: "POST", body: JSON.stringify(body) });

/** Fetch a file endpoint and hand the bytes to the browser as a download. */
async function saveFile(path: string, fallback: string): Promise<void> {
  const response = await fetch(path);
  if (!response.ok) {
    let detail = `Download failed: ${response.status}`;
    try {
      const body = await response.json();
      if (typeof body?.detail === "string") detail = body.detail;
    } catch {
      /* keep the status text */
    }
    throw new Error(detail);
  }
  const blob = await response.blob();
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = fallback;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

export const api = {
  state: () => get("/api/state"),
  connect: (letter: string, cfg: ConnectionConfig) =>
    post(`/api/devices/${letter}/connect`, cfg),
  disconnect: (letter: string) => post(`/api/devices/${letter}/disconnect`),
  /** Output off, *RST, fresh session, settings re-applied (B2900B has no
   *  remote power-cycle, so this is the strongest restart the link allows). */
  reboot: (letter: string) => post(`/api/devices/${letter}/reboot`),
  output: (letter: string, on: boolean) =>
    post(`/api/devices/${letter}/output`, { on }),
  outputs: (on: boolean) => post("/api/outputs", { on }),
  panic: () => post("/api/panic"),
  /** Restart the backend process: outputs off, session closed, then re-exec.
   *  Not to be confused with `reboot(letter)`, which resets one instrument. */
  restartServer: () =>
    post<{ restarting: boolean; pid: number; command: string[] }>(
      "/api/server/restart",
    ),
  scpi: (letter: string, command: string) =>
    post<{ response: string; errors: string[] }>(`/api/devices/${letter}/scpi`, {
      command,
    }),
  scan: (ip: string, port: number) => post("/api/scan", { ip, port }),
  configure: (payload: {
    source: SourceFunc;
    level: number;
    compliance: number;
    auto_range: boolean;
    wire: WireMode;
    sync_mode?: SyncMode;
  }) => post("/api/configure", payload),
  targets: (targets: string[]) => post("/api/targets", { targets }),
  autoSetup: () => post<AppState>("/api/auto-setup"),
  measure: () => post("/api/measure"),
  ac: () => get<Record<string, AcSetting>>("/api/ac"),
  setAc: (payload: { device?: string; enabled?: boolean; amplitude?: number;
                     frequency?: number }) =>
    post<Record<string, AcSetting>>("/api/ac", payload),
  filters: () => get<FiltersState>("/api/filters"),
  setFilters: (payload: { hardware?: Partial<HardwareFilters>;
                          software?: Partial<SoftwareFilters> }) =>
    post<FiltersState>("/api/filters", payload),
  resetFilters: () => post<FiltersState>("/api/filters/reset"),
  captureZero: () => post<FiltersState>("/api/filters/zero"),
  streamStart: (interval_ms: number) => post("/api/stream/start", { interval_ms }),
  streamStop: () => post("/api/stream/stop"),
  sweep: (payload: Record<string, unknown>) => post("/api/jobs/sweep", payload),
  pulse: (payload: Record<string, unknown>) => post("/api/jobs/pulse", payload),
  gate: (payload: Record<string, unknown>) => post("/api/jobs/gate", payload),
  stopJob: () => post("/api/jobs/stop"),
  log: (limit = 400) => get<{ entries: unknown[] }>(`/api/log?limit=${limit}`),
  newSession: (name: string) => post(`/api/session/new?name=${encodeURIComponent(name)}`),
  clearSession: () => post("/api/session/clear"),
  discardSession: (name: string) =>
    post(`/api/session/discard?name=${encodeURIComponent(name)}`),
  download: async (kind: string, fallback: string) => {
    await saveFile(`/api/session/export/${kind}`, fallback);
  },
  /**
   * A PDF report for one record kind. `query` narrows it (`run_id`, `device`),
   * so the Data tab can report the run that is actually on screen.
   */
  report: async (kind: string, fallback: string, query = "") => {
    await saveFile(`/api/report/${kind}${query}`, fallback);
  },
};
