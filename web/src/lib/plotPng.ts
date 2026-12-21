/**
 * PNG export for a measure's plots.
 *
 * One measure can be several stacked charts (a gate run is the gate drive,
 * the channel response and the resistance from the same V/I pair). They belong
 * together, so a download produces one picture with all of them under a single
 * heading rather than three loose files. The drawing comes from `plotRender`,
 * the same code the page uses, so the export is the plot redrawn at 2x rather
 * than a screenshot of whatever DPR the browser had.
 */

import {
  LEGEND_ROW_H,
  PLOT_PAD,
  computeDomain,
  cssVar,
  defaultFormat,
  drawLegend,
  drawPlot,
  legendHeight,
  plotColors,
  type PlotColors,
  type PlotSeries,
} from "./plotRender";

export interface PlotExportSpec {
  /** Heading drawn above this chart inside the picture. */
  caption?: string;
  series: PlotSeries[];
  xLabel: string;
  yLabel: string;
  logY?: boolean;
  xRange?: [number, number];
  xFormat?: (value: number) => string;
  yFormat?: (value: number) => string;
  height?: number;
  empty?: string;
}

export interface PlotBundle {
  /** Picture heading, e.g. "Live measurement". */
  title: string;
  subtitle?: string;
  /** Provenance line drawn at the foot: run id, bench settings. */
  note?: string;
  plots: PlotExportSpec[];
  width?: number;
  scale?: number;
}

const MARGIN = 26;
const HEADER_H = 78;
const FOOTER_H = 40;
const CAPTION_H = 20;
const BOX_GAP = 18;
const INNER_PAD = { ...PLOT_PAD, left: 92, right: 24, top: 24, bottom: 46 };

function stamp(): string {
  const now = new Date();
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())} ${pad(
    now.getHours(),
  )}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
}

function savePng(canvas: HTMLCanvasElement, filename: string): void {
  canvas.toBlob((blob) => {
    if (!blob) return;
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename.endsWith(".png") ? filename : `${filename}.png`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    // Give the browser time to start the save before the blob goes away.
    window.setTimeout(() => URL.revokeObjectURL(url), 4000);
  }, "image/png");
}

/** Compose every plot of one measure into a single PNG and download it. */
export function downloadPlotsPng(filename: string, bundle: PlotBundle): void {
  if (!bundle.plots.length) return;
  const width = bundle.width ?? 1240;
  const scale = bundle.scale ?? 2;
  const plotWidth = width - MARGIN * 2;

  const boxes = bundle.plots.map((plot) => {
    const bodyH = plot.height ?? 300;
    const legendH = legendHeight(plot.series, plotWidth - INNER_PAD.left - INNER_PAD.right);
    return { plot, bodyH, legendH, captionH: plot.caption ? CAPTION_H : 0 };
  });

  const plotsH = boxes.reduce(
    (sum, box) => sum + box.captionH + box.bodyH + Math.max(box.legendH, LEGEND_ROW_H) + BOX_GAP,
    0,
  );
  const height = HEADER_H + plotsH - BOX_GAP + FOOTER_H;

  const canvas = document.createElement("canvas");
  canvas.width = Math.round(width * scale);
  canvas.height = Math.round(height * scale);
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const paper = cssVar("--bg", "#060a0f");
  const card = cssVar("--panel", "#0d151d");
  const line = cssVar("--line", "#1b2836");
  const titleColor = cssVar("--text", "#e7eef6");
  const muted = cssVar("--muted", "#8195a8");
  const muted2 = cssVar("--muted-2", "#5d7185");
  const colors: PlotColors = plotColors();

  ctx.setTransform(scale, 0, 0, scale, 0, 0);
  ctx.fillStyle = paper;
  ctx.fillRect(0, 0, width, height);

  // header
  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  ctx.fillStyle = titleColor;
  ctx.font = "600 17px -apple-system, BlinkMacSystemFont, 'Segoe UI', Inter, Roboto, sans-serif";
  ctx.fillText(bundle.title, MARGIN, 38);

  if (bundle.subtitle) {
    ctx.fillStyle = muted;
    ctx.font = "11px ui-monospace, SFMono-Regular, Menlo, monospace";
    ctx.fillText(bundle.subtitle, MARGIN, 58);
  }

  ctx.textAlign = "right";
  ctx.fillStyle = muted2;
  ctx.font = "10.5px ui-monospace, SFMono-Regular, Menlo, monospace";
  ctx.fillText(stamp(), width - MARGIN, 38);

  ctx.strokeStyle = line;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(MARGIN, HEADER_H - 12.5);
  ctx.lineTo(width - MARGIN, HEADER_H - 12.5);
  ctx.stroke();

  // plots
  let top = HEADER_H;
  for (const box of boxes) {
    if (box.captionH) {
      ctx.textAlign = "left";
      ctx.fillStyle = muted;
      ctx.font = "10.5px ui-monospace, SFMono-Regular, Menlo, monospace";
      ctx.fillText(box.plot.caption!.toUpperCase(), MARGIN, top + 12);
    }
    const boxTop = top + box.captionH;
    const boxH = box.bodyH + Math.max(box.legendH, LEGEND_ROW_H);

    ctx.fillStyle = card;
    ctx.strokeStyle = line;
    ctx.beginPath();
    ctx.roundRect(MARGIN + 0.5, boxTop + 0.5, plotWidth - 1, boxH - 1, 10);
    ctx.fill();
    ctx.stroke();

    ctx.save();
    ctx.translate(MARGIN, boxTop);
    drawPlot(ctx, {
      width: plotWidth,
      height: box.bodyH,
      series: box.plot.series,
      xLabel: box.plot.xLabel,
      yLabel: box.plot.yLabel,
      logY: box.plot.logY,
      empty: box.plot.empty ?? "no data yet",
      xFormat: box.plot.xFormat ?? defaultFormat,
      yFormat: box.plot.yFormat ?? defaultFormat,
      xRange: box.plot.xRange,
      colors,
      pad: INNER_PAD,
      domain: computeDomain(box.plot.series, box.plot.logY ?? false, box.plot.xRange),
    });
    drawLegend(ctx, box.plot.series, {
      width: plotWidth - INNER_PAD.right,
      top: box.bodyH,
      colors,
    });
    ctx.restore();

    top = boxTop + boxH + BOX_GAP;
  }

  // footer
  ctx.strokeStyle = line;
  ctx.beginPath();
  ctx.moveTo(MARGIN, height - FOOTER_H + 4.5);
  ctx.lineTo(width - MARGIN, height - FOOTER_H + 4.5);
  ctx.stroke();

  ctx.textBaseline = "alphabetic";
  ctx.textAlign = "left";
  ctx.fillStyle = muted;
  ctx.font = "10.5px ui-monospace, SFMono-Regular, Menlo, monospace";
  ctx.fillText(bundle.note ?? "keysight-connect", MARGIN, height - 16);

  ctx.textAlign = "right";
  ctx.fillStyle = muted2;
  ctx.fillText(
    bundle.plots.length > 1 ? `${bundle.plots.length} plots · keysight-connect` : "keysight-connect",
    width - MARGIN,
    height - 16,
  );

  savePng(canvas, filename);
}
