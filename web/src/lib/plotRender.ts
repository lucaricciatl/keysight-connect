/**
 * The plot renderer, shared by the on-screen canvas (`Plot.tsx`) and by the
 * PNG export, so a saved picture is the same drawing code at a higher scale
 * instead of a screenshot of whatever DPR the browser happened to use.
 *
 * Everything here works in CSS pixels: the caller sets the device transform
 * (and, for an export, paints the background first).
 */

export interface PlotPoint {
  x: number;
  y: number;
  /**
   * Optional per-point colour, overriding the series colour for that marker.
   * A pulse train's "all pulses" view uses it to carry the pulse number: a
   * scatter of forty overlaid pulses is a blur, and the sequence is the thing
   * the operator is looking for.
   */
  color?: string;
}

export interface PlotSeries {
  name: string;
  color: string;
  points: PlotPoint[];
  dashed?: boolean;
  /**
   * false = draw the points without connecting them.  A waveform read overlays
   * every pulse on the same time axis, so connecting them would draw a zigzag
   * from the end of one pulse to the start of the next; the markers alone show
   * the shape and its spread.
   */
  line?: boolean;
}

/**
 * Colour for one pulse of a train: a ramp from teal (first pulse) to amber
 * (last), so an overlay of forty pulses reads as a sequence instead of a blur.
 *
 * Lightness is kept in a band that stays visible on both themes, and the hue
 * path is a single sweep rather than a cycle: two neighbouring pulses must be
 * almost the same colour, which is what makes the ordering legible.
 */
export function sequenceColor(
  index: number,
  total: number,
  fromHue = 173,
  toHue = 35,
): string {
  const t = total > 1 ? Math.min(1, Math.max(0, index / (total - 1))) : 0;
  const hue = fromHue + (toHue - fromHue) * t;
  const light = 66 - 10 * t;
  return `hsl(${Math.round(hue)} 78% ${Math.round(light)}%)`;
}

export interface PlotDomain {
  xmin: number;
  xmax: number;
  ymin: number;
  ymax: number;
  lyMin: number;
  lyMax: number;
}

export interface PlotColors {
  text: string;
  grid: string;
  axis: string;
  crosshair: string;
}

export interface PlotPad {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export const PLOT_PAD: PlotPad = { left: 76, right: 18, top: 16, bottom: 44 };

// Smallest y-range the auto-scaler will show, as a fraction of the value:
// below this the panel is just magnifying noise.
const MIN_REL_SPAN = 0.02;

export const PLOT_FONT = '11px ui-monospace, SFMono-Regular, Menlo, monospace';

export function cssVar(name: string, fallback: string): string {
  try {
    const value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return value || fallback;
  } catch {
    return fallback;
  }
}

export function resolveColor(color: string): string {
  // Canvas stroke/fill styles don't resolve CSS custom properties, so turn
  // "var(--x)" into the concrete colour the active theme resolves it to.
  if (color.startsWith("var(")) {
    const name = color.slice(4, -1).trim();
    return cssVar(name, color);
  }
  return color;
}

/** Grid, axis and label colours of the active theme. */
export function plotColors(): PlotColors {
  return {
    text: cssVar("--plot-text", "#7f8f9f"),
    grid: cssVar("--plot-grid", "rgba(255,255,255,0.055)"),
    axis: cssVar("--plot-axis", "rgba(255,255,255,0.18)"),
    crosshair: cssVar("--plot-crosshair", "rgba(255,255,255,0.28)"),
  };
}

function niceTicks(min: number, max: number, count = 5): number[] {
  if (!Number.isFinite(min) || !Number.isFinite(max) || count < 1) return [];
  if (min === max) {
    const pad = Math.abs(min) * 0.1 || 1;
    min -= pad;
    max += pad;
  }
  const span = max - min;
  const rough = span / count;
  const mag = Math.pow(10, Math.floor(Math.log10(rough)));
  const norm = rough / mag;
  const step = (norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 5 ? 5 : 10) * mag;
  const start = Math.ceil(min / step - 1e-9) * step;
  const ticks: number[] = [];
  for (let value = start; value <= max + step * 1e-6; value += step) {
    ticks.push(Number(value.toPrecision(12)));
    if (ticks.length > 24) break;
  }
  return ticks;
}

function logTicks(min: number, max: number): number[] {
  if (!(min > 0) || !(max > 0) || max <= min) return [];
  const decades = Math.log10(max / min);
  if (decades < 1) {
    // A live resistance sits in a narrow band (993.3 ohm +/- 0.1). Decade
    // ticks would label that range with nothing at all, so subdivide it.
    const n = 4;
    return Array.from({ length: n + 1 }, (_, k) =>
      Number((min * Math.pow(max / min, k / n)).toPrecision(6)),
    );
  }
  const lo = Math.floor(Math.log10(min));
  const hi = Math.ceil(Math.log10(max));
  const ticks: number[] = [];
  for (let exp = lo; exp <= hi; exp += 1) {
    ticks.push(Math.pow(10, exp));
    if (hi - lo <= 3) {
      ticks.push(2 * Math.pow(10, exp), 5 * Math.pow(10, exp));
    }
  }
  return ticks;
}

export function defaultFormat(value: number): string {
  if (value === 0) return "0";
  const abs = Math.abs(value);
  if (abs >= 1e5 || abs < 1e-3) return value.toExponential(1).replace("e", "e");
  const digits = abs >= 100 ? 0 : abs >= 10 ? 1 : abs >= 1 ? 2 : 3;
  return value.toFixed(digits);
}

export function computeDomain(
  series: PlotSeries[],
  logY: boolean,
  xRange?: [number, number],
): PlotDomain | null {
  let xmin = Infinity;
  let xmax = -Infinity;
  let ymin = Infinity;
  let ymax = -Infinity;
  for (const line of series) {
    for (const point of line.points) {
      if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) continue;
      if (logY && point.y <= 0) continue;
      xmin = Math.min(xmin, point.x);
      xmax = Math.max(xmax, point.x);
      ymin = Math.min(ymin, point.y);
      ymax = Math.max(ymax, point.y);
    }
  }
  if (!Number.isFinite(xmin) || !Number.isFinite(ymin)) return null;
  if (xRange) {
    [xmin, xmax] = xRange;
  } else if (xmin === xmax) {
    xmin -= 1;
    xmax += 1;
  }
  if (ymin === ymax) {
    const pad = Math.abs(ymin) * 0.1 || 1;
    ymin -= pad;
    ymax += pad;
  } else {
    // Do not zoom into the measurement noise: a trace that varies by 0.01 %
    // would otherwise fill the whole panel and read as wild swings.
    const span = ymax - ymin;
    const floor = MIN_REL_SPAN * Math.max(Math.abs(ymin), Math.abs(ymax));
    if (span < floor) {
      const mid = (ymax + ymin) / 2;
      ymin = mid - floor / 2;
      ymax = mid + floor / 2;
    }
  }
  if (logY) {
    if (ymin <= 0) ymin = Math.max(ymax, Number.MIN_VALUE) * 1e-3;
    return { xmin, xmax, ymin, ymax, lyMin: Math.log10(ymin), lyMax: Math.log10(ymax) };
  }
  const pad = (ymax - ymin) * 0.07;
  return { xmin, xmax, ymin: ymin - pad, ymax: ymax + pad, lyMin: 0, lyMax: 0 };
}

export interface DrawPlotOptions {
  width: number;
  height: number;
  series: PlotSeries[];
  xLabel: string;
  yLabel: string;
  logY?: boolean;
  empty?: string;
  xFormat?: (value: number) => string;
  yFormat?: (value: number) => string;
  xRange?: [number, number];
  hover?: { px: number; py: number } | null;
  colors?: PlotColors;
  pad?: PlotPad;
  /** Pre-computed domain (the component memoises it for its tooltip). */
  domain?: PlotDomain | null;
}

/** Draw one plot into `ctx`, in CSS pixels. Does not clear the target. */
export function drawPlot(ctx: CanvasRenderingContext2D, options: DrawPlotOptions): void {
  const {
    width,
    height,
    series,
    xLabel,
    yLabel,
    logY = false,
    empty = "no data yet",
    xFormat = defaultFormat,
    yFormat = defaultFormat,
    xRange,
    hover = null,
    colors = plotColors(),
    pad = PLOT_PAD,
  } = options;

  const domain = options.domain === undefined ? computeDomain(series, logY, xRange) : options.domain;
  const hasData = series.some((line) => line.points.some((p) => Number.isFinite(p.y)));

  const plotW = Math.max(width - pad.left - pad.right, 10);
  const plotH = Math.max(height - pad.top - pad.bottom, 10);

  const { text: TEXT, grid: GRID, axis: AXIS, crosshair: CROSSHAIR } = colors;

  if (!domain) {
    ctx.fillStyle = TEXT;
    ctx.font = "12px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "alphabetic";
    ctx.fillText(empty, pad.left + plotW / 2, pad.top + plotH / 2);
    return;
  }

  const toX = (value: number) => pad.left + ((value - domain.xmin) / (domain.xmax - domain.xmin)) * plotW;
  const toY = (value: number) => {
    if (logY) {
      const ly = Math.log10(Math.max(value, Number.MIN_VALUE));
      return pad.top + plotH - ((ly - domain.lyMin) / (domain.lyMax - domain.lyMin)) * plotH;
    }
    return pad.top + plotH - ((value - domain.ymin) / (domain.ymax - domain.ymin)) * plotH;
  };

  // grid + ticks
  ctx.font = PLOT_FONT;
  ctx.fillStyle = TEXT;
  ctx.strokeStyle = GRID;
  ctx.lineWidth = 1;

  const xTicks = niceTicks(domain.xmin, domain.xmax, 6);
  ctx.textAlign = "center";
  ctx.textBaseline = "top";
  for (const tick of xTicks) {
    const px = Math.round(toX(tick)) + 0.5;
    ctx.beginPath();
    ctx.moveTo(px, pad.top);
    ctx.lineTo(px, pad.top + plotH);
    ctx.stroke();
    ctx.fillText(xFormat(tick), px, pad.top + plotH + 8);
  }

  const yTicks = logY
    ? logTicks(Math.pow(10, domain.lyMin), Math.pow(10, domain.lyMax))
    : niceTicks(domain.ymin, domain.ymax, 5);
  ctx.textAlign = "right";
  ctx.textBaseline = "middle";
  for (const tick of yTicks) {
    if (logY && tick <= 0) continue;
    const py = toY(tick);
    if (py < pad.top - 2 || py > pad.top + plotH + 2) continue;
    const y = Math.round(py) + 0.5;
    ctx.beginPath();
    ctx.moveTo(pad.left, y);
    ctx.lineTo(pad.left + plotW, y);
    ctx.stroke();
    ctx.fillText(yFormat(tick), pad.left - 10, y);
  }

  // axes
  ctx.strokeStyle = AXIS;
  ctx.beginPath();
  ctx.moveTo(pad.left + 0.5, pad.top);
  ctx.lineTo(pad.left + 0.5, pad.top + plotH + 0.5);
  ctx.lineTo(pad.left + plotW, pad.top + plotH + 0.5);
  ctx.stroke();

  // series
  for (const line of series) {
    const points = line.points.filter(
      (p) => Number.isFinite(p.x) && Number.isFinite(p.y) && (!logY || p.y > 0),
    );
    if (!points.length) continue;
    ctx.save();
    ctx.strokeStyle = resolveColor(line.color);
    ctx.lineWidth = 2;
    ctx.lineJoin = "round";
    ctx.lineCap = "round";
    if (line.dashed) ctx.setLineDash([5, 4]);
    if (line.line !== false) {
      // Walk the *unfiltered* list so a non-finite point lifts the pen: a train
      // drawn pulse by pulse needs its gaps to stay gaps.  Filtered first, the
      // line would join the end of one pulse to the start of the next and draw a
      // ramp where nothing was measured.
      ctx.beginPath();
      let pen = false;
      for (const point of line.points) {
        if (!Number.isFinite(point.x) || !Number.isFinite(point.y)
            || (logY && point.y <= 0)) {
          pen = false;
          continue;
        }
        const px = toX(point.x);
        const py = toY(point.y);
        if (pen) ctx.lineTo(px, py);
        else {
          ctx.moveTo(px, py);
          pen = true;
        }
      }
      ctx.stroke();
    }
    ctx.restore();

    if (line.line === false) {
      // Marker-only series can hold a whole train's worth of readings, so thin
      // them evenly instead of skipping the draw once they pass the cap -- an
      // empty panel is worse than a sampled scatter.
      const stride = Math.max(1, Math.ceil(points.length / 20000));
      const base = resolveColor(line.color);
      for (let index = 0; index < points.length; index += stride) {
        const point = points[index];
        // A per-point colour carries extra information (a pulse train's
        // sequence); everything else keeps the series colour.
        ctx.fillStyle = point.color ? resolveColor(point.color) : base;
        ctx.beginPath();
        ctx.arc(toX(point.x), toY(point.y), 1.6, 0, Math.PI * 2);
        ctx.fill();
      }
    } else if (points.length <= 220) {
      ctx.fillStyle = resolveColor(line.color);
      for (const point of points) {
        ctx.fillStyle = point.color ? resolveColor(point.color) : resolveColor(line.color);
        ctx.beginPath();
        ctx.arc(toX(point.x), toY(point.y), 2.2, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }

  // axis titles
  ctx.fillStyle = TEXT;
  ctx.textAlign = "center";
  ctx.textBaseline = "bottom";
  ctx.font = "10px ui-monospace, SFMono-Regular, Menlo, monospace";
  ctx.fillText(xLabel.toUpperCase(), pad.left + plotW / 2, height - 6);
  ctx.save();
  ctx.translate(14, pad.top + plotH / 2);
  ctx.rotate(-Math.PI / 2);
  ctx.textBaseline = "top";
  ctx.fillText(yLabel.toUpperCase(), 0, 0);
  ctx.restore();

  // hover crosshair
  if (hover && hasData) {
    let nearest: { x: number; series: PlotSeries; point: PlotPoint } | null = null;
    for (const line of series) {
      for (const point of line.points) {
        if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) continue;
        if (logY && point.y <= 0) continue;
        const dx = Math.abs(toX(point.x) - hover.px);
        if (!nearest || dx < Math.abs(toX(nearest.point.x) - hover.px)) {
          nearest = { x: point.x, series: line, point };
        }
      }
    }
    if (nearest) {
      const px = Math.round(toX(nearest.point.x)) + 0.5;
      ctx.strokeStyle = CROSSHAIR;
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(px, pad.top);
      ctx.lineTo(px, pad.top + plotH);
      ctx.stroke();
      ctx.setLineDash([]);
      for (const line of series) {
        const point = line.points.find((p) => Math.abs(p.x - nearest!.point.x) < 1e-12);
        if (!point || !Number.isFinite(point.y)) continue;
        ctx.fillStyle = resolveColor(line.color);
        ctx.beginPath();
        ctx.arc(toX(point.x), toY(point.y), 3.4, 0, Math.PI * 2);
        ctx.fill();
      }
    }
  }
}

export const LEGEND_FONT = "10px ui-monospace, SFMono-Regular, Menlo, monospace";
export const LEGEND_ROW_H = 16;
const LEGEND_SWATCH = 8;
const LEGEND_GAP = 14;

interface LegendItem {
  name: string;
  color: string;
  width: number;
}

/**
 * Wrap the series names into rows that fit `width`. Exported so the PNG
 * composer can reserve exactly the room `drawLegend` will use.
 */
export function legendLayout(
  measure: (text: string) => number,
  series: PlotSeries[],
  width: number,
): LegendItem[][] {
  const items: LegendItem[] = series.map((line) => ({
    name: line.name,
    color: resolveColor(line.color),
    width: LEGEND_SWATCH + 6 + measure(line.name),
  }));
  const rows: LegendItem[][] = [];
  let row: LegendItem[] = [];
  let used = 0;
  for (const item of items) {
    const next = used === 0 ? item.width : used + LEGEND_GAP + item.width;
    if (used > 0 && next > width) {
      rows.push(row);
      row = [item];
      used = item.width;
    } else {
      row.push(item);
      used = next;
    }
  }
  if (row.length) rows.push(row);
  return rows;
}

/** Height `drawLegend` needs for these series at this width. */
export function legendHeight(series: PlotSeries[], width: number): number {
  if (!series.length) return 0;
  const off = document.createElement("canvas");
  const ctx = off.getContext("2d");
  if (!ctx) return LEGEND_ROW_H;
  ctx.font = LEGEND_FONT;
  return legendLayout((text) => ctx.measureText(text).width, series, width).length * LEGEND_ROW_H;
}

/**
 * Swatch + name per series, right-aligned like the on-screen legend. Returns
 * the height it used, so a caller can reserve the room first.
 */
export function drawLegend(
  ctx: CanvasRenderingContext2D,
  series: PlotSeries[],
  options: { width: number; top: number; colors?: PlotColors; font?: string },
): number {
  const { width, top } = options;
  const text = (options.colors ?? plotColors()).text;
  if (!series.length) return 0;

  ctx.save();
  ctx.font = options.font ?? LEGEND_FONT;
  ctx.textBaseline = "middle";
  ctx.textAlign = "left";

  const rows = legendLayout((value) => ctx.measureText(value).width, series, width);

  rows.forEach((entry, index) => {
    const y = top + index * LEGEND_ROW_H + LEGEND_ROW_H / 2;
    let x = width - entry.reduce((sum, item, i) => sum + item.width + (i ? LEGEND_GAP : 0), 0);
    for (const item of entry) {
      ctx.fillStyle = item.color;
      ctx.fillRect(x, y - LEGEND_SWATCH / 2, LEGEND_SWATCH, LEGEND_SWATCH);
      ctx.fillStyle = text;
      ctx.fillText(item.name, x + LEGEND_SWATCH + 6, y + 0.5);
      x += item.width + LEGEND_GAP;
    }
  });

  ctx.restore();
  return rows.length * LEGEND_ROW_H;
}
