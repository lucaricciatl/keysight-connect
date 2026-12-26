import { useCallback, useEffect, useMemo, useRef } from "react";
import NumberField from "./NumberField";
import Plot from "./Plot";
import PulsePreview from "./PulsePreview";
import SavePlotButtons from "./SavePlotButtons";
import { filterLabel } from "./FilterPanel";
import TargetSelect, { targetLabel } from "./TargetSelect";
import { Panel, Segmented, Toggle } from "./ui";
import { downloadCsv, timestampSlug } from "../lib/csv";
import { downloadPlotsPng } from "../lib/plotPng";
import { axisTick, CURRENT_UNITS, measureUnit, si, VOLTAGE_UNITS } from "../lib/format";
import { hasTabStored, useStored } from "../lib/persist";
import type { AppApi } from "../hooks/useApp";
import type { PlotPoint, PlotSeries } from "../lib/plotRender";
import { sequenceColor } from "../lib/plotRender";
import type { PulseRow, PulseRunMode, SourceFunc, WireMode } from "../lib/types";

const MS = [
  { label: "ms", scale: 1 },
  { label: "µs", scale: 1e-3 },
];

const INTERVAL_UNITS = [
  { label: "µs", scale: 1e-3 },
  { label: "ms", scale: 1 },
];

// The acquire timer's floor, measured on this firmware: 10 µs is answered with
// -222 "Data out of range", 20 µs is accepted.
const INTERVAL_FLOOR_MS = 0.02;
const MAX_SAMPLES_PER_PULSE = 100000;   // the reading buffer's clamp on this firmware

// Plot heights.  The waveform is what this panel is for, so it gets the room; a
// drive strip is a square wave and needs no more than it takes to see the
// edges.  The export uses the same numbers, so a saved picture has the same
// proportions as the page it came from.
const H_DRIVE = 170;
const H_WAVEFORM = 430;
const H_TRAIN_DRIVE = 120;
const H_TRAIN_RESPONSE = 300;
const MAX_PULSE_SAMPLES = 200_000;

interface Layout {
  n: number;
  span: number;
  start: number;
}

/**
 * Mirror of the backend's pulse_waveform_layout, so the panel can say what will
 * be captured -- sample count, window, where it starts -- before anything is
 * armed.  Both sides clamp the same way; the server's number is the one that
 * gets programmed.
 *
 * The window covers the whole period by default and always starts at the pulse
 * trigger: on this firmware the acquire layer on its own timer ignores
 * :TRIGger:ACQuire:DELay, so the burst cannot be shifted into the pulse.
 */
function waveformLayout(
  period: number,
  window: number,
  interval: number,
  pre = 0,
  post = 0,
  width = 0,
  delay = 0,
): Layout {
  // Pre and Post measure around the edge; they do not move it, so the capture
  // still runs from the trigger to `post` ms after the falling edge.
  const named = pre > 0 || post > 0;
  const asked = named ? delay + width + post : window > 0 ? window : period;
  const step = Math.max(INTERVAL_FLOOR_MS, interval);
  // the burst must fit inside one period, or it would swallow the next pulse
  const n = Math.max(
    2,
    Math.min(Math.round(asked / step), Math.floor(period / step), MAX_SAMPLES_PER_PULSE),
  );
  return { n, span: n * step, start: 0 };
}

export default function PulseTab({ app }: { app: AppApi }) {
  const { state, pulse, actions, busy } = app;
  const [source, setSource] = useStored<SourceFunc>("pulse.source", "VOLT");
  const [base, setBase] = useStored<number>("pulse.base", 0);
  const [peak, setPeak] = useStored<number>("pulse.peak", 0.5);
  const [width, setWidth] = useStored<number>("pulse.width_ms", 1);
  const [period, setPeriod] = useStored<number>("pulse.period_ms", 10);
  const [delay, setDelay] = useStored<number>("pulse.delay_ms", 0.5);
  const [aperture, setAperture] = useStored<number>("pulse.aperture_ms", 0.1);
  const [compliance, setCompliance] = useStored<number>("pulse.compliance", 1e-3);
  const [count, setCount] = useStored<number>("pulse.count", 100);
  const [outputOff, setOutputOff] = useStored<boolean>("pulse.output_off", true);
  const [wire, setWire, applyWire] = useStored<WireMode>("pulse.wire", "2W");
  // A waveform read is the point of this tab now: one integration per pulse
  // says what the pulse delivered, not what the response did.
  const [readMode, setReadMode] = useStored<PulseRunMode>("pulse.read_mode", "waveform");
  const [windowMs, setWindowMs] = useStored<number>("pulse.window_ms", 0);
  // Named measuring windows: how long to sample before the rising edge and
  // after the falling one.  The burst starts at the trigger, so the pre-pulse
  // series is realised by delaying the pulse by `pre`.
  const [preMs, setPreMs] = useStored<number>("pulse.pre_ms", 0);
  const [postMs, setPostMs] = useStored<number>("pulse.post_ms", 0);
  const [intervalMs, setIntervalMs] = useStored<number>("pulse.interval_ms", INTERVAL_FLOOR_MS);
  const [meanOnly, setMeanOnly] = useStored<boolean>("pulse.mean", false);
  // Which pulses the trace shows.  Forty overlaid pulses are a haze, and a
  // biphasic train overlays a positive and a negative response on the same
  // axis: isolating one pulse, or one polarity, is what makes the waveform
  // readable instead of a symmetric blur.
  const [solo, setSolo] = useStored<boolean>("pulse.solo", false);
  const [soloIndex, setSoloIndex] = useStored<number>("pulse.solo_index", 0);
  const [polarity, setPolarity] = useStored<"all" | "pos" | "neg">(
    "pulse.polarity",
    "all",
  );
  // Biphasic stimulation: +peak, -peak, +peak ...  The instrument has one peak
  // per armed train, so this is armed one pulse at a time with the peak flipped
  // between them (the server does that and says so in the log).
  const [alternate, setAlternate] = useStored<boolean>("pulse.alternate", false);

  // Keep the stored wiring; follow the bench only when it changes under us,
  // and take the bench value on a first visit.
  const appliedWire = useRef<string | null>(null);
  useEffect(() => {
    if (!state?.settings.wire) return;
    if (state.settings.wire === appliedWire.current) return;
    const firstVisit = appliedWire.current === null;
    appliedWire.current = state.settings.wire;
    if (firstVisit && hasTabStored("pulse.source")) return;
    applyWire(state.settings.wire);
  }, [state?.settings.wire]);

  const devices = useMemo(
    () => (["A", "B"] as const).filter((letter) => pulse.rows[letter].length > 0),
    [pulse.rows],
  );

  // What the last run captured decides how its data reads; before a run the
  // panel follows the controls.
  const mode: PulseRunMode = pulse.runId
    ? (pulse.params?.read_mode ?? "per_pulse")
    : readMode;
  const waveform = mode === "waveform";
  // A square-wave AC read: the pulse train *is* the excitation, sampled once at
  // the centre of each phase, so the frequency is 1/period and the answer is an
  // amplitude and a V/I ratio rather than one number per pulse.
  const acMode = mode === "ac";
  // An AC read already swings between base and peak, so it cannot also be a
  // biphasic train: the backend refuses the pair, and the panel does not offer
  // it in that mode either.
  const biphasic = alternate && !acMode;

  // Parameters the plot should be drawn against: the run's, or the controls'
  // for the preview before anything has been captured.
  const view = useMemo(
    () =>
      pulse.params ?? {
        base,
        peak,
        width_ms: width,
        period_ms: period,
        delay_ms: delay,
        count,
        alternate: biphasic,
      },
    [pulse.params, base, peak, width, period, delay, count, biphasic],
  );
  // What the *controls* would capture: the hints and validation above must
  // describe the settings on screen, not the last run's.
  const layout = useMemo(
    () => waveformLayout(period, windowMs, intervalMs, preMs, postMs, width, delay),
    [period, windowMs, intervalMs, preMs, postMs, width, delay],
  );
  // What the *last run* actually captured, which is what the plot header has to
  // describe -- the controls above may already have been changed, or switched
  // back to Per pulse.
  const runLayout = useMemo(
    () =>
      waveformLayout(
        view.period_ms,
        pulse.params?.window_ms ?? 0,
        pulse.params?.interval_ms ?? intervalMs,
        pulse.params?.pre_ms ?? 0,
        pulse.params?.post_ms ?? 0,
        view.width_ms,
        view.delay_ms,
      ),
    [view, pulse.params, intervalMs],
  );

  // How many pulses the train on screen holds (the run's, or the controls').
  const trainPulses = Math.max(1, pulse.params?.count ?? count);
  // The last pulse that actually produced readings, so "isolate the last one"
  // cannot point at a pulse that does not exist yet.
  const measuredPulses = Math.max(
    1,
    ...(["A", "B"] as const).map((letter) =>
      pulse.rows[letter].reduce((max, row) => Math.max(max, (row.pulse ?? 0) + 1), 0),
    ),
  );
  const soloIdx = Math.max(0, Math.min(Math.round(soloIndex), measuredPulses - 1));
  // The polarity filter only makes sense on a biphasic train: on a monophasic
  // one every in-pulse sample has the same sign, so the switch would be a
  // control that does nothing.
  const runBiphasic = Boolean(pulse.params?.alternate);
  // Which pulses are on screen: all of them, one isolated pulse, or one
  // polarity of a biphasic train.
  const shown = useCallback(
    (row: PulseRow) => {
      if (solo) return (row.pulse ?? 0) === soloIdx;
      if (polarity === "pos") return (row.level ?? 0) > 0;
      if (polarity === "neg") return (row.level ?? 0) < 0;
      return true;
    },
    [solo, soloIdx, polarity],
  );

  const series = useMemo<PlotSeries[]>(() => {
    // flatMap, because a biphasic train is two traces per card and the rest is
    // one: the memo returns whatever each card produced.
    return devices.flatMap((letter): PlotSeries[] => {
      const rows = pulse.rows[letter].filter(shown);
      const color = letter === "A" ? "var(--dev-a)" : "var(--dev-b)";
      if (waveform) {
        if (meanOnly) {
          // Averaged pulse: every position inside the pulse across the train.
          // That is what a scope's averaging shows -- it keeps the edge and the
          // settle while the pulse-to-pulse scatter averages out.  It averages
          // only the pulses still on screen, which is what makes it usable on a
          // biphasic train: mean over +peak and -peak cancels to nothing.
          const buckets = new Map<number, { sum: number; n: number; t: number }>();
          rows.forEach((row, index) => {
            if (!Number.isFinite(row.measured)) return;
            const key = row.sample ?? index;
            const slot = buckets.get(key) ?? { sum: 0, n: 0, t: row.t_ms ?? 0 };
            slot.sum += row.measured;
            slot.n += 1;
            slot.t = row.t_ms ?? slot.t;
            buckets.set(key, slot);
          });
          const points = [...buckets.entries()]
            .sort((a, b) => a[0] - b[0])
            .map(([, slot]) => ({ x: slot.t, y: slot.sum / slot.n }));
          return [{ name: `Device ${letter}`, color, points }];
        }
        // Every sample of every pulse on one axis: the same time inside the
        // pulse, overlaid, so the waveform and its scatter are both visible.
        // Drawn as markers, not a line -- joining the end of one pulse to the
        // start of the next would zigzag across the plot.  The marker colour is
        // the pulse number (first teal, last amber), so the sequence stays
        // readable when the whole train is on screen.
        //
        // A biphasic train is drawn as *two* series, one per polarity: a
        // positive and a negative response overlaid on one axis is a symmetric
        // blur, and no amount of colouring a single cloud fixes that.  The two
        // ramps stay in their own hue families (teal-to-green, violet-to-
        // magenta) so the sign is the family and the shade is still the pulse
        // number.
        if (runBiphasic && !solo && polarity === "all") {
          const up = rows.filter((row) => (row.level ?? 0) > 0);
          const down = rows.filter((row) => (row.level ?? 0) < 0);
          const collect = (subset: typeof rows, from: number, to: number) =>
            subset
              .filter((row) => Number.isFinite(row.measured))
              .map((row, index) => ({
                x: row.t_ms ?? index,
                y: row.measured,
                color: sequenceColor(row.pulse ?? 0, trainPulses, from, to),
              }))
              .sort((a, b) => a.x - b.x);
          const traces: PlotSeries[] = [];
          if (up.length) {
            traces.push({
              name: `Device ${letter} · + pulses`,
              color: "var(--accent)",
              points: collect(up, 173, 110),
              line: false,
            });
          }
          if (down.length) {
            traces.push({
              name: `Device ${letter} · - pulses`,
              color: "var(--violet)",
              points: collect(down, 265, 320),
              line: false,
            });
          }
          return traces;
        }
        const points = rows
          .filter((row) => Number.isFinite(row.measured))
          .map((row, index) => ({
            x: row.t_ms ?? index,
            y: row.measured,
            color: sequenceColor(row.pulse ?? 0, trainPulses),
          }))
          .sort((a, b) => a.x - b.x);
        return [{
          name: solo
            ? `Device ${letter} · pulse ${soloIdx + 1}`
            : polarity === "pos"
              ? `Device ${letter} · + pulses`
              : polarity === "neg"
                ? `Device ${letter} · - pulses`
                : `Device ${letter} · pulses 1-${trainPulses}`,
          color,
          points,
          // A single isolated pulse is a time series again, so it is joined;
          // a scatter of many pulses is not.
          line: solo ? true : false,
        }];
      }
      return [{
        name: `Device ${letter}`,
        color,
        points: rows.map((row) => ({ x: row.t_ms ?? row.index, y: row.measured })),
      }];
    });
  }, [devices, pulse.rows, waveform, meanOnly, trainPulses, solo, soloIdx, polarity, shown]);

  // The drive the response is being compared with.  A waveform run carries the
  // level in force at every sample, so the trace is the real drive; a
  // per-pulse run only knows the train's schedule, so that is drawn instead.
  const driveSeries = useMemo<PlotSeries[]>(() => {
    const points: PlotPoint[] = [];
    // Where the pulse sits in its period.  An AC read centres it, so the two
    // phases the readings land in are equal halves around the middle.
    const pulseOnset = acMode
      ? Math.max(0, (view.period_ms - view.width_ms) / 2)
      : view.delay_ms;
    if (waveform) {
      // The drive follows the same selection as the response: isolating one
      // pulse must not leave the other pulses' levels drawn over it.
      const rows = (pulse.rows.A.length ? pulse.rows.A : pulse.rows.B).filter(shown);
      // A step, not a ramp: a level only changes on the pulse's edges, so the
      // previous level is repeated at the change.
      const stepped = (subset: typeof rows): PlotPoint[] => {
        const out: PlotPoint[] = [];
        const sampled = subset
          .filter((row) => Number.isFinite(row.t_ms) && Number.isFinite(row.level))
          .map((row) => ({ x: row.t_ms as number, y: row.level as number }))
          .sort((a, b) => a.x - b.x);
        sampled.forEach((point, index) => {
          const before = sampled[index - 1];
          if (before && before.y !== point.y) out.push({ x: point.x, y: before.y });
          out.push(point);
        });
        return out;
      };
      if (rows.length) {
        // A biphasic train's drive is two step functions, not one.  Joined into
        // a single trace they zigzag between +peak and -peak at every pulse
        // boundary, drawn across the same time axis, which is the last thing
        // that was still unreadable in this view.
        if (runBiphasic && !solo && polarity === "all") {
          const up = stepped(rows.filter((row) => (row.level ?? 0) > 0));
          const down = stepped(rows.filter((row) => (row.level ?? 0) < 0));
          const traces: PlotSeries[] = [];
          if (up.length) {
            traces.push({ name: `Drive + pulses (${source === "VOLT" ? "V" : "A"})`,
                          color: "var(--accent)", points: up, dashed: true });
          }
          if (down.length) {
            traces.push({ name: `Drive - pulses (${source === "VOLT" ? "V" : "A"})`,
                          color: "var(--violet)", points: down, dashed: true });
          }
          return traces;
        }
        points.push(...stepped(rows));
      } else {
        // No capture yet: draw the programmed pulse inside the same window,
        // which starts at the trigger.
        const on = Math.min(view.delay_ms, layout.span);
        const off = Math.min(view.delay_ms + view.width_ms, layout.span);
        points.push(
          { x: 0, y: view.base },
          { x: on, y: view.base },
          { x: on, y: view.peak },
          { x: off, y: view.peak },
          { x: off, y: view.base },
          { x: layout.span, y: view.base },
        );
      }
    } else {
      const pulses = Math.max(1, view.count);
      const stride = Math.max(1, Math.ceil(pulses / 400));
      // A biphasic train alternates the level it pulses to, so the drive has to
      // alternate too: a drive drawn all one way would make the flipping
      // response look like a fault.
      const flip = Boolean(view.alternate);
      points.push({ x: 0, y: view.base });
      for (let k = 0; k < pulses; k += stride) {
        const on = k * view.period_ms + pulseOnset;
        const off = on + view.width_ms;
        const level = flip && k % 2 === 1 ? -view.peak : view.peak;
        points.push(
          { x: on, y: view.base },
          { x: on, y: level },
          { x: off, y: level },
          { x: off, y: view.base },
        );
      }
      points.push({ x: pulses * view.period_ms, y: view.base });
    }
    if (!points.length) return [];
    return [
      {
        name: `Drive (${source === "VOLT" ? "V" : "A"})`,
        color: "var(--accent)",
        points,
        dashed: true,
      },
    ];
  }, [waveform, acMode, pulse.rows, pulse.params, layout, view, source, shown,
      runBiphasic, solo, polarity]);

  // ---- the train as a series ------------------------------------------------
  // The waveform plots overlay every pulse on one pulse-time axis; that answers
  // "what does a pulse do" and hides "what did the run do".  These two place the
  // same readings where their pulse actually fired -- `at_ms` from the backend,
  // which is the arm time, not the programmed period, because a paced train
  // (waveform read, alternating polarity) is armed pulse by pulse and can fall
  // behind.  Falling back to k x period keeps a hardware-timed train exact.
  const trainPeriod = Math.max(1e-9, view.period_ms);

  /** Rows of one device as train-time points, one segment per pulse. */
  const trainPoints = useCallback((rows: PulseRow[], pick: (row: PulseRow) => number) => {
    const byPulse = new Map<number, { x: number; y: number }[]>();
    for (const row of rows) {
      const y = pick(row);
      if (!Number.isFinite(y) || !Number.isFinite(row.t_ms ?? NaN)) continue;
      const key = row.pulse ?? 0;
      const x = (row.at_ms ?? key * trainPeriod) + (row.t_ms as number);
      const list = byPulse.get(key) ?? [];
      list.push({ x, y });
      byPulse.set(key, list);
    }
    const out: { x: number; y: number }[] = [];
    for (const key of [...byPulse.keys()].sort((a, b) => a - b)) {
      const points = byPulse.get(key)!.sort((a, b) => a.x - b.x);
      if (!points.length) continue;
      // A break between pulses: the renderer lifts the pen on a non-finite
      // point, so the gap between two pulses stays a gap instead of becoming a
      // ramp that was never measured.
      if (out.length) out.push({ x: NaN, y: NaN });
      out.push(...points);
    }
    return out;
  }, [trainPeriod]);

  const trainSpanMs = useMemo(() => {
    let last = 0;
    for (const letter of ["A", "B"] as const) {
      for (const row of pulse.rows[letter]) {
        if (!Number.isFinite(row.t_ms ?? NaN)) continue;
        const x = (row.at_ms ?? (row.pulse ?? 0) * trainPeriod) + (row.t_ms as number);
        if (Number.isFinite(x)) last = Math.max(last, x);
      }
    }
    return last;
  }, [pulse.rows, trainPeriod]);

  const trainSpan: [number, number] = [0, Math.max(trainSpanMs, trainPeriod)];
  // What the train was asked to be, so the header can say when the run did not
  // get it (a paced train stretches, and that is worth seeing on the chart).
  const trainAsked = Math.max(1, measuredPulses) * trainPeriod;
  const trainPaced = trainSpanMs > trainAsked * 1.1;

  const trainDrive = useMemo<PlotSeries[]>(() => {
    if (!waveform) return [];
    const letter = pulse.rows.A.length ? "A" : "B";
    const points = trainPoints(pulse.rows[letter].filter(shown), (row) => row.level ?? NaN);
    if (!points.length) return [];
    return [{
      name: `Drive (${source === "VOLT" ? "V" : "A"})`,
      color: "var(--accent)",
      points,
      dashed: true,
    }];
  }, [waveform, pulse.rows, shown, trainPoints, source]);

  const trainSeries = useMemo<PlotSeries[]>(() => {
    if (!waveform) return [];
    return devices.flatMap((letter): PlotSeries[] => {
      const points = trainPoints(pulse.rows[letter].filter(shown), (row) => row.measured);
      if (!points.length) return [];
      return [{
        name: `Device ${letter}`,
        color: letter === "A" ? "var(--dev-a)" : "var(--dev-b)",
        points,
      }];
    });
  }, [waveform, devices, pulse.rows, shown, trainPoints]);

  if (!state) return null;

  const connectedUnits = (["A", "B"] as const).filter(
    (letter) => state.devices[letter].connected,
  );
  const connected = connectedUnits.length > 0;
  // Only the cards this session has switched on may be pulsed: a pulse train
  // energises a DUT, so the Run button follows the selection, not the wiring.
  const armed = connectedUnits.some((letter) => state.settings.targets.includes(letter));
  const targetText = targetLabel(state.settings.targets, connectedUnits);
  const running = pulse.running && state.job.state === "running";
  const measuredUnit = measureUnit(pulse.runId ? pulse.source : source);
  const activeSource = pulse.runId ? pulse.source : source;
  const sourceUnitText = activeSource === "VOLT" ? "V" : "A";
  const xLabel = waveform
    ? "Time since the pulse trigger (ms)"
    : "Time in the train (ms)";
  // Plain ms on the axis: axisTick's engineering prefixes turn 0.5 ms into
  // "500 mms", which is not a unit anyone writes.
  const xFormat = (value: number) =>
    waveform ? `${Number(value.toPrecision(3))} ms` : `${Math.round(value)} ms`;
  // The train axis spans hundreds of milliseconds, so a whole number is right
  // there (and "1.234e+2 mms" never is).
  const trainFormat = (value: number) => `${Math.round(value)} ms`;

  const askedWindow = windowMs > 0 ? windowMs : period;
  const capNote =
    waveform && count * layout.n > MAX_PULSE_SAMPLES
      ? `${count} pulses x ${layout.n} samples = ${(count * layout.n).toLocaleString()} readings, over the ${MAX_PULSE_SAMPLES.toLocaleString()} cap: read at most ${Math.floor(MAX_PULSE_SAMPLES / layout.n)} pulses, or raise the interval so each pulse holds at most ${Math.floor(MAX_PULSE_SAMPLES / count)} samples`
      : null;
  const namedWindow = preMs > 0 || postMs > 0;
  const askedSpan = namedWindow ? delay + width + postMs : askedWindow;
  const windowError =
    waveform && namedWindow && preMs > delay
      ? `The pulse rises ${delay} ms after the trigger, so there is nothing before it for a ${preMs} ms pre window: set Delay to at least ${preMs} ms, or shorten Pre. Pre is measured backwards from the edge — it does not move the pulse.`
      : waveform && askedSpan > period
      ? "This read takes one pulse at a time: pre + width + post must fit one period. For a baseline before the first pulse and a recovery after the last, use 3-Gate with the Continuous readback."
      : waveform && intervalMs < INTERVAL_FLOOR_MS
        ? `Sample interval must be at least ${INTERVAL_FLOOR_MS * 1e3} µs`
        : null;
  const timingError =
    windowError ?? capNote ??
    (readMode === "ac" && period / 2 < INTERVAL_FLOOR_MS
      ? `At ${(1000 / period).toFixed(3)} Hz a cycle is ${period} ms, so the two phases would have to be read ${(period / 2).toFixed(4)} ms apart — under the ${INTERVAL_FLOOR_MS * 1e3} µs floor of the acquire timer. Read at most ${Math.round(1000 / (2 * INTERVAL_FLOOR_MS))} Hz`
      : !waveform && aperture > width
        ? "Aperture cannot be wider than the pulse"
        : delay + width >= period
          ? "Delay + width must fit inside the period"
          : null);
  const cutNote =
    waveform && layout.span < delay + width
      ? `The capture ends at ${layout.span.toFixed(2)} ms, before the pulse does - widen the window to see the falling edge`
      : null;
  // Not an error: the instrument cannot integrate longer than the spacing it
  // has to fit in, so the window is narrowed for the operator rather than the
  // run being refused.
  // Aperture and interval are a trade, not a free choice: a reading cannot
  // integrate longer than the spacing it has to fit in, and `window / interval`
  // is how many readings the pulse holds.  So the note says what the run will
  // use *and* what to change to get the integration that was typed.
  const clampedAt = waveform && aperture > intervalMs
    ? waveformLayout(period, windowMs, aperture, preMs, postMs, width, delay)
    : null;
  const clampNote = clampedAt
    ? `Integration time narrows to ${si(intervalMs / 1000, "s", 3)}, the sample interval — a reading cannot integrate for longer than the spacing it has to fit in. To integrate for ${si(aperture / 1000, "s", 3)}, set Interval to ${si(aperture / 1000, "s", 3)}: the ${layout.span.toFixed(2)} ms window then holds ${clampedAt.n} readings instead of ${layout.n}.`
    : readMode === "ac" && aperture > Math.min(width, period - width)
      ? `Integration time narrows to ${Math.min(width, period - width).toFixed(4)} ms so each reading sits inside the phase it measures (the shorter of the high and low halves)`
      : null;
  // The firmware cannot be asked for one burst per pulse in a hardware-timed
  // train (the acquire count is the whole acquisition), so the pulses are
  // armed one at a time and the rate is host-paced -- roughly 20 per second.
  const paceNote =
    (waveform || biphasic) && period < 60
      ? biphasic
        ? "Alternating polarity arms one pulse at a time (the peak is flipped between them), so the rate is host-paced — about 20 per second. A short period will stretch; the samples inside each pulse will not"
        : "Pulse rate is host-paced here (about 20 per second): a short period will stretch, the samples inside each pulse will not"
      : null;

  const run = () =>
    actions.runPulse({
      source,
      base,
      peak,
      width_ms: width,
      period_ms: period,
      delay_ms: delay,
      aperture_ms: aperture,
      compliance,
      count,
      output_off: outputOff,
      wire,
      read_mode: readMode,
      window_ms: windowMs,
      interval_ms: intervalMs,
      pre_ms: preMs,
      post_ms: postMs,
      alternate: biphasic,
    });

  const exportRun = () => {
    if (!pulse.runId) return;
    const rows: (string | number | null)[][] = [
      ["device", "index", "pulse", "sample", "t_ms", "level", "volts", "amps", "ohms", "measured"],
    ];
    (["A", "B"] as const).forEach((letter) => {
      pulse.rows[letter].forEach((row) => {
        rows.push([
          letter,
          row.index,
          row.pulse ?? "",
          row.sample ?? "",
          row.t_ms ?? "",
          row.level ?? "",
          row.volts,
          row.amps,
          row.ohms,
          row.measured,
        ]);
      });
    });
    downloadCsv(`pulse-${pulse.runId}-${timestampSlug()}.csv`, rows);
  };

  const plotted = series.some((line) => line.points.some((point) => Number.isFinite(point.y)));

  const shownNote =
    waveform && pulse.runId
      ? solo
        ? ` · pulse ${soloIdx + 1} of ${measuredPulses}`
        : polarity !== "all"
          ? ` · ${polarity === "pos" ? "positive" : "negative"} pulses only`
          : measuredPulses > 1
            ? ` · all ${measuredPulses} pulses`
            : ""
      : "";
  const pulsesMeasured = Math.max(pulse.rows.A.length, pulse.rows.B.length);

  const exportPng = () =>
    downloadPlotsPng(`pulse-${pulse.runId ?? "preview"}-${timestampSlug()}`, {
      title: waveform ? "Pulse waveform" : "Pulse response",
      subtitle: waveform
        ? `Measured ${activeSource === "VOLT" ? "current" : "voltage"} through one pulse · ${runLayout.n} samples every ${si(runLayout.span / Math.max(runLayout.n, 1) / 1000, "s", 3)} · ${targetText}`
        : `Measured ${activeSource === "VOLT" ? "current" : "voltage"} per pulse · ${targetText}`,
      note: `run ${pulse.runId ?? "—"} · ${pulsesMeasured} samples · ${pulse.params ? `${pulse.params.width_ms} ms wide @ ${pulse.params.period_ms} ms` : "train"} · keysight-connect`,
      plots: [
        {
          caption: "drive",
          series: driveSeries,
          xLabel,
          yLabel: `Drive (${sourceUnitText})`,
          height: H_DRIVE,
          xFormat,
          yFormat: (value) => axisTick(value, sourceUnitText),
          empty: "no drive programmed",
        },
        {
          caption: "response",
          series,
          xLabel,
          yLabel: `Measured ${activeSource === "VOLT" ? "current" : "voltage"}`,
          height: H_WAVEFORM,
          xFormat,
          yFormat: (value) => axisTick(value, measuredUnit),
          empty: "no pulse data",
        },
        // The train views join the page's picture: one overlaid, one in order.
        ...(waveform && trainSeries.length
          ? [
              {
                caption: "train drive",
                series: trainDrive,
                xLabel: "Time in the train (ms)",
                yLabel: `Drive (${sourceUnitText})`,
                height: H_TRAIN_DRIVE,
                xFormat: trainFormat,
                yFormat: (value: number) => axisTick(value, sourceUnitText),
                empty: "no drive recorded",
              },
              {
                caption: "train response",
                series: trainSeries,
                xLabel: "Time in the train (ms)",
                yLabel: `Measured ${activeSource === "VOLT" ? "current" : "voltage"}`,
                height: H_TRAIN_RESPONSE,
                xFormat: trainFormat,
                yFormat: (value: number) => axisTick(value, measuredUnit),
                empty: "no pulse data",
              },
            ]
          : []),
      ],
    });

  return (
    <div className="tab-body pulse-tab">
      <Panel
        title="Pulse generator"
        subtitle={`Hardware-timed train on ${
          connectedUnits.length ? targetText : "no unit"
        } — the instrument clocks it, not the browser`}
        className="setup-card"
        actions={
          <div className="row-actions">
            {running ? (
              <button type="button" className="btn danger" onClick={() => actions.stopJob()}>
                Stop
              </button>
            ) : null}
            <button
              type="button"
              className="btn primary"
              disabled={!armed || running || Boolean(windowError ?? capNote) || busy === "pulse"}
              onClick={run}
            >
              {waveform
                ? "Capture pulse waveform"
                : readMode === "ac"
                  ? "Run AC cycles"
                  : "Run pulse train"}
            </button>
          </div>
        }
      >
        <TargetSelect app={app} />

        <div className="segmented">
          <button
            type="button"
            className={source === "VOLT" ? "active" : ""}
            onClick={() => setSource("VOLT")}
          >
            Source V
          </button>
          <button
            type="button"
            className={source === "CURR" ? "active" : ""}
            onClick={() => setSource("CURR")}
          >
            Source I
          </button>
        </div>

        <div className="wire-select">
          <span className="wire-select-label">Read</span>
          <Segmented
            value={readMode}
            onChange={setReadMode}
            options={[
              { value: "waveform" as PulseRunMode, label: "Waveform" },
              { value: "per_pulse" as PulseRunMode, label: "Per pulse" },
              { value: "ac" as PulseRunMode, label: "Both phases (AC)" },
            ]}
          />
        </div>

        {readMode === "ac" ? (
          <p className="hint-text">
            The train is a square wave: <em>base</em> and <em>peak</em> are its two
            phases, the frequency is 1/period ({(1000 / Math.max(period, 1e-9)).toFixed(3)} Hz
            at {period} ms), and the pulse is centred in its period so one reading
            lands at the middle of each phase. The instrument clocks it, so the
            frequency does not depend on how fast the app can poll.
          </p>
        ) : null}

        <div className="form-grid two">
          <NumberField
            label="Base"
            value={base}
            onChange={setBase}
            units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
          />
          <NumberField
            label="Peak"
            value={peak}
            onChange={setPeak}
            units={source === "VOLT" ? VOLTAGE_UNITS : CURRENT_UNITS}
          />
          <NumberField label="Width" value={width} onChange={setWidth} units={MS} />
          <NumberField
            label="Period"
            value={period}
            onChange={setPeriod}
            units={MS}
            hint={
              readMode === "ac"
                ? `the excitation frequency: ${(1000 / Math.max(period, 1e-9)).toFixed(3)} Hz`
                : undefined
            }
          />
          <NumberField
            label="Delay"
            value={delay}
            onChange={setDelay}
            units={MS}
            hint={readMode === "ac" ? "centred in the period, so not used" : undefined}
          />
          <NumberField
            label="Aperture"
            value={aperture}
            onChange={setAperture}
            units={MS}
            hint={
              waveform
                ? `integration time per reading — cannot exceed the sample interval (${si(intervalMs / 1000, "s", 3)})`
                : undefined
            }
          />
          <NumberField
            label="Compliance"
            value={compliance}
            onChange={setCompliance}
            units={source === "VOLT" ? CURRENT_UNITS : VOLTAGE_UNITS}
          />
          <NumberField
            label={readMode === "ac" ? "Cycles" : "Pulses"}
            value={count}
            onChange={setCount}
            units={[{ label: "", scale: 1 }]}
          />
          {waveform ? (
            <>
              <NumberField
                label="Pre"
                value={preMs}
                onChange={setPreMs}
                units={MS}
                hint="series measured backwards from the rising edge — needs Delay ≥ Pre, because the burst cannot start before the trigger"
              />
              <NumberField
                label="Post"
                value={postMs}
                onChange={setPostMs}
                units={MS}
                hint="series measured after the falling edge (recovery)"
              />
              <NumberField
                label="Window"
                value={windowMs}
                onChange={setWindowMs}
                units={MS}
                hint={
                  preMs > 0 || postMs > 0
                    ? `${(delay + width + postMs).toFixed(3)} ms = delay + width + post`
                    : `0 = the whole period (${layout.span.toFixed(3)} ms) - starts at the pulse trigger`
                }
                disabled={preMs > 0 || postMs > 0}
              />
              <NumberField
                label="Interval"
                value={intervalMs}
                onChange={setIntervalMs}
                units={INTERVAL_UNITS}
                hint={`${layout.n} samples per pulse, 0 - ${layout.span.toFixed(3)} ms`}
              />
            </>
          ) : null}
        </div>

        <Toggle checked={outputOff} onChange={setOutputOff} label="Output off when finished" />

        <Toggle
          checked={biphasic}
          disabled={readMode === "ac"}
          onChange={setAlternate}
          label="Alternate polarity (+peak, −peak, …)"
        />
        {alternate && readMode === "ac" ? (
          <p className="hint-text">
            An AC read already swings between base and peak, so it cannot also be
            a biphasic train — turn either one off.
          </p>
        ) : biphasic ? (
          <p className="hint-text">
            Biphasic train: each pulse is armed on its own with the peak flipped, so
            the response inverts with the drive and the plots show the alternation.
            The pulse rate is paced by the host (about 20 per second); the samples
            inside each pulse stay instrument-clocked.
          </p>
        ) : null}

        <div className="wire-select">
          <span className="wire-select-label">Wiring</span>
          <Segmented
            value={wire}
            onChange={setWire}
            options={[
              { value: "2W", label: "2-wire" },
              { value: "4W", label: "4-wire" },
            ]}
          />
        </div>

        <PulsePreview
          base={base}
          peak={peak}
          width={width}
          period={period}
          delay={delay}
          source={source}
          alternate={biphasic}
        />

        {timingError ?? cutNote ?? clampNote ?? paceNote ? (
          <p className="warn-text">{timingError ?? cutNote ?? clampNote ?? paceNote}</p>
        ) : null}

        {pulse.params ? (
          <div className="sweep-summary">
            <span>
              <em>samples</em> {pulse.rows.A.length || pulse.rows.B.length}
            </span>
            <span>
              <em>{waveform ? "per pulse" : acMode ? "cycles" : "pulses"}</em>{" "}
              {waveform ? runLayout.n : pulse.params.count}
            </span>
            {pulse.params.alternate ? (
              <span>
                <em>drive</em> biphasic (±{si(Math.abs(pulse.params.peak), sourceUnitText, 3)})
              </span>
            ) : null}
            <span>
              <em>skew</em> {pulse.skew_ms === null ? "—" : `${pulse.skew_ms.toFixed(3)} ms`}
            </span>
            <span>
              <em>state</em> {running ? "running" : pulse.aborted ? "stopped" : "complete"}
            </span>
          </div>
        ) : null}

        {running ? (
          <div className="progress">
            <div
              className="progress-fill"
              style={{
                width: `${Math.min(100, (state.job.progress / Math.max(state.job.total, 1)) * 100)}%`,
              }}
            />
          </div>
        ) : null}
      </Panel>

      <Panel
        title={waveform ? "Pulse waveform" : acMode ? "AC response" : "Pulse response"}
        subtitle={`${pulse.rows.A.length + pulse.rows.B.length} samples${
          waveform
            ? ` · ${runLayout.n} per pulse every ${si(runLayout.span / Math.max(runLayout.n, 1) / 1000, "s", 3)}`
            : acMode
              ? ` · ${(1000 / Math.max(pulse.params?.period_ms ?? period, 1e-9)).toFixed(3)} Hz, two phases per cycle`
              : ""
        }${shownNote}${filterLabel(state.filters) ? ` · filtered (${filterLabel(state.filters)})` : ""}`}
        className="plot-panel"
        actions={
          <div className="plot-controls">
            {waveform ? (
              <Segmented
                value={meanOnly ? "mean" : solo ? "one" : "all"}
                onChange={(value) => {
                  setMeanOnly(value === "mean");
                  setSolo(value === "one");
                }}
                options={[
                  { value: "all", label: "All pulses" },
                  { value: "one", label: "One pulse" },
                  { value: "mean", label: "Mean" },
                ]}
              />
            ) : null}
            {waveform && runBiphasic && !solo ? (
              <Segmented
                value={polarity}
                onChange={(value) => setPolarity(value)}
                options={[
                  { value: "all" as const, label: "±" },
                  { value: "pos" as const, label: "+" },
                  { value: "neg" as const, label: "−" },
                ]}
              />
            ) : null}
            {waveform && solo ? (
              <div className="pulse-picker">
                <input
                  type="range"
                  min={0}
                  max={Math.max(0, measuredPulses - 1)}
                  step={1}
                  value={soloIdx}
                  onChange={(event) => setSoloIndex(Number(event.target.value))}
                  aria-label="Pulse to show"
                  title="drag to walk through the train, one pulse at a time"
                />
                <span className="pulse-picker-value">
                  {soloIdx + 1} / {measuredPulses}
                </span>
                <button
                  type="button"
                  className="btn subtle"
                  disabled={soloIdx <= 0}
                  onClick={() => setSoloIndex(soloIdx - 1)}
                  aria-label="Previous pulse"
                >
                  ◀
                </button>
                <button
                  type="button"
                  className="btn subtle"
                  disabled={soloIdx >= measuredPulses - 1}
                  onClick={() => setSoloIndex(soloIdx + 1)}
                  aria-label="Next pulse"
                >
                  ▶
                </button>
              </div>
            ) : null}
            <button
              type="button"
              className="btn subtle"
              disabled={!pulse.runId}
              onClick={() => actions.download("pulses", "pulses.csv")}
            >
              Session CSV
            </button>
            <SavePlotButtons onPng={exportPng} onCsv={exportRun} disabled={!plotted} />
            <button type="button" className="btn subtle" onClick={actions.clearPulse}>
              Clear
            </button>
          </div>
        }
      >
        <Plot
          series={driveSeries}
          xLabel={xLabel}
          yLabel={`Drive (${sourceUnitText})`}
          height={H_DRIVE}
          empty="programmed pulse - no reading yet"
          xFormat={xFormat}
          yFormat={(value) => axisTick(value, sourceUnitText)}
        />

        <Plot
          series={series}
          xLabel={xLabel}
          yLabel={`Measured ${activeSource === "VOLT" ? "current" : "voltage"}`}
          height={H_WAVEFORM}
          empty={
            !connected
              ? "no instrument connected"
              : !armed
                ? "select an SMU above"
                : waveform
                  ? "press Capture pulse waveform"
                  : acMode
                    ? "press Run AC cycles"
                    : "configure the train and press Run"
          }
          xFormat={xFormat}
          yFormat={(value) => axisTick(value, measuredUnit)}
        />

        {waveform && !meanOnly && !solo ? (
          <div className="pulse-sequence">
            <span className="pulse-sequence-label">pulse 1</span>
            <span
              className="pulse-sequence-bar"
              style={{
                background: `linear-gradient(90deg, ${sequenceColor(0, trainPulses)}, ${sequenceColor(1, trainPulses)})`,
              }}
              title="marker colour = pulse number"
            />
            <span className="pulse-sequence-label">
              pulse {trainPulses}
            </span>
            <em>
              marker colour is the pulse number, so the train reads as a
              sequence: watch the shape drift from the first pulse to the last
            </em>
          </div>
        ) : null}

        {waveform && trainSeries.length ? (
          // The same readings, at their own period instead of overlaid: the run
          // in the order it fired.  The overlay answers "what does a pulse do";
          // this answers "what did the train do" -- drift, dropouts, and the
          // alternation when there is one, all at their real spacing.
          <section className="pulse-series">
            <header className="pulse-series-head">
              <div>
                <h3>Pulse series</h3>
                <p>
                  every pulse where it actually fired: pulse k sits at k x{" "}
                  {view.period_ms} ms plus its own time axis. The same readings
                  as above, read as a train instead of as one pulse
                </p>
              </div>
              <span className="pulse-series-meta">
                {measuredPulses} pulses over {trainSpanMs.toFixed(0)} ms
                {trainPaced
                  ? ` — host-paced (${view.period_ms} ms asked, ${(trainSpanMs / Math.max(1, measuredPulses)).toFixed(0)} ms achieved)`
                  : ""}
              </span>
            </header>
            <Plot
              series={trainDrive}
              xLabel="Time in the train (ms)"
              yLabel={`Drive (${sourceUnitText})`}
              height={H_TRAIN_DRIVE}
              empty="no drive recorded"
              xFormat={trainFormat}
              yFormat={(value) => axisTick(value, sourceUnitText)}
              xRange={trainSpan}
            />
            <Plot
              series={trainSeries}
              xLabel="Time in the train (ms)"
              yLabel={`Measured ${activeSource === "VOLT" ? "current" : "voltage"}`}
              height={H_TRAIN_RESPONSE}
              empty="no pulse data"
              xFormat={trainFormat}
              yFormat={(value) => axisTick(value, measuredUnit)}
              xRange={trainSpan}
            />
          </section>
        ) : null}

        <div className="pulse-stats">
          {(["A", "B"] as const)
            .filter((letter) => pulse.stats[letter])
            .map((letter) => {
              const stats = pulse.stats[letter]!;
              const unit = measuredUnit;
              const resistance =
                stats.mean !== null && stats.mean !== 0
                  ? Math.abs((pulse.params?.peak ?? 0) / stats.mean)
                  : null;
              return (
                <div className="pulse-stat-card" key={letter}>
                  <header>
                    <span className={`unit-tag dev-${letter.toLowerCase()}`}>{letter}</span>
                    <strong>
                      {stats.n} {waveform ? "in-pulse samples" : acMode ? "readings" : "pulses"}
                    </strong>
                  </header>
                  <div className="kv-grid">
                    <span>
                      <em>mean</em> {si(stats.mean, unit)}
                    </span>
                    <span>
                      <em>min</em> {si(stats.min, unit)}
                    </span>
                    <span>
                      <em>max</em> {si(stats.max, unit)}
                    </span>
                    <span>
                      <em>σ</em> {si(stats.std, unit)}
                    </span>
                    {acMode && pulse.ac?.[letter] ? (
                      <>
                        <span>
                          <em>f</em> {si(pulse.ac[letter]!.frequency, "Hz")}
                        </span>
                        <span>
                          <em>V ac</em> {si(pulse.ac[letter]!.v_ac, "V")}
                        </span>
                        <span>
                          <em>I ac</em> {si(pulse.ac[letter]!.i_ac, "A")}
                        </span>
                        <span>
                          <em>R ac</em> {si(pulse.ac[letter]!.r_ac, "Ω")}
                        </span>
                        <span>
                          <em>cycles</em> {pulse.ac[letter]!.cycles}
                        </span>
                      </>
                    ) : (
                      <>
                        <span>
                          <em>R ≈</em> {si(resistance, "Ω")}
                        </span>
                        <span>
                          <em>duty</em>{" "}
                          {pulse.params
                            ? `${((pulse.params.width_ms / Math.max(pulse.params.period_ms, 1e-9)) * 100).toFixed(1)} %`
                            : "—"}
                        </span>
                      </>
                    )}
                    {pulse.windows?.[letter] ? (
                      <>
                        <span>
                          <em>pre</em>{" "}
                          {si(pulse.windows[letter]!.pre.mean, unit)} over{" "}
                          {pulse.windows[letter]!.pre.ms.toFixed(3)} ms
                        </span>
                        <span>
                          <em>pulse</em>{" "}
                          {si(pulse.windows[letter]!.pulse.mean, unit)} over{" "}
                          {pulse.windows[letter]!.pulse.ms.toFixed(3)} ms
                        </span>
                        <span>
                          <em>post</em>{" "}
                          {si(pulse.windows[letter]!.post.mean, unit)} over{" "}
                          {pulse.windows[letter]!.post.ms.toFixed(3)} ms
                        </span>
                      </>
                    ) : null}
                  </div>
                </div>
              );
            })}
        </div>
      </Panel>
    </div>
  );
}
