import { useEffect, useMemo, useRef, useState } from "react";
import { useTheme } from "../lib/theme";
import {
  PLOT_PAD,
  computeDomain,
  defaultFormat,
  drawPlot,
  plotColors,
  type PlotPoint,
  type PlotSeries,
} from "../lib/plotRender";

export type { PlotPoint, PlotSeries };

interface Props {
  series: PlotSeries[];
  xLabel: string;
  yLabel: string;
  logY?: boolean;
  height?: number;
  empty?: string;
  xFormat?: (value: number) => string;
  yFormat?: (value: number) => string;
  /** Pin the x-axis, so stacked plots of one run share a time axis. */
  xRange?: [number, number];
}

export default function Plot({
  series,
  xLabel,
  yLabel,
  logY = false,
  height = 300,
  empty = "no data yet",
  xFormat = defaultFormat,
  yFormat = defaultFormat,
  xRange,
}: Props) {
  const wrapRef = useRef<HTMLDivElement | null>(null);
  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const [width, setWidth] = useState(0);
  const [hover, setHover] = useState<{ px: number; py: number } | null>(null);
  const theme = useTheme();

  useEffect(() => {
    const el = wrapRef.current;
    if (!el) return;
    const observer = new ResizeObserver((entries) => {
      const box = entries[0]?.contentRect;
      if (box) setWidth(box.width);
    });
    observer.observe(el);
    setWidth(el.clientWidth);
    return () => observer.disconnect();
  }, []);

  const hasData = series.some((s) => s.points.some((p) => Number.isFinite(p.y)));

  const domain = useMemo(() => computeDomain(series, logY, xRange), [series, logY, xRange]);

  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(width, 120);
    const h = height;
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    canvas.style.width = `${w}px`;
    canvas.style.height = `${h}px`;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    drawPlot(ctx, {
      width: w,
      height: h,
      series,
      xLabel,
      yLabel,
      logY,
      empty,
      xFormat,
      yFormat,
      xRange,
      hover,
      colors: plotColors(),
      domain,
    });
  }, [domain, hover, width, height, series, logY, xLabel, yLabel, xFormat, yFormat, empty, xRange, theme]);

  const tooltip = useMemo(() => {
    if (!hover || !domain || !hasData) return null;
    const left = PLOT_PAD.left;
    const right = PLOT_PAD.right;
    const plotW = Math.max(width - left - right, 10);
    const ratio = (hover.px - left) / plotW;
    if (ratio < 0 || ratio > 1) return null;
    const targetX = domain.xmin + ratio * (domain.xmax - domain.xmin);
    const rows: { name: string; color: string; y: number; x: number }[] = [];
    for (const line of series) {
      let best: PlotPoint | null = null;
      for (const point of line.points) {
        if (!Number.isFinite(point.x) || !Number.isFinite(point.y)) continue;
        if (!best || Math.abs(point.x - targetX) < Math.abs(best.x - targetX)) best = point;
      }
      if (best) rows.push({ name: line.name, color: line.color, y: best.y, x: best.x });
    }
    if (!rows.length) return null;
    return { x: rows[0].x, rows, left: hover.px, top: hover.py };
  }, [hover, domain, series, width, hasData]);

  return (
    <div className="plot" ref={wrapRef}>
      <canvas
        ref={canvasRef}
        onMouseMove={(event) => {
          const rect = event.currentTarget.getBoundingClientRect();
          setHover({ px: event.clientX - rect.left, py: event.clientY - rect.top });
        }}
        onMouseLeave={() => setHover(null)}
      />
      {tooltip ? (
        <div
          className="plot-tooltip"
          style={{
            left: Math.min(Math.max(tooltip.left + 14, 8), Math.max(width - 190, 8)),
            top: Math.min(Math.max(tooltip.top - 10, 8), height - 70),
          }}
        >
          <div className="plot-tooltip-x">{xFormat(tooltip.x)}</div>
          {tooltip.rows.map((row) => (
            <div className="plot-tooltip-row" key={row.name}>
              <span className="swatch" style={{ background: row.color }} />
              <span>{row.name}</span>
              <strong>{yFormat(row.y)}</strong>
            </div>
          ))}
        </div>
      ) : null}
      <div className="plot-legend">
        {series.map((line) => (
          <span className="legend-item" key={line.name}>
            <span className="swatch" style={{ background: line.color }} />
            {line.name}
          </span>
        ))}
      </div>
    </div>
  );
}
