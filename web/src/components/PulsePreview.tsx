import { si } from "../lib/format";
import type { SourceFunc } from "../lib/types";

/**
 * The pulse the instrument will generate: base, peak, width, period, delay.
 *
 * Drawn from the programmed numbers rather than measured, so it is the shape
 * being asked for — the 3-gate tab shows it next to the channel response so the
 * drive and the reply can be read together.
 */
export default function PulsePreview({
  base,
  peak,
  width,
  period,
  delay,
  source,
  aperture,
  alternate = false,
}: {
  base: number;
  peak: number;
  width: number;
  period: number;
  delay: number;
  source: SourceFunc;
  /** Optional integration window, drawn as a translucent band inside the pulse. */
  aperture?: number;
  /** Biphasic train: the peak alternates sign pulse by pulse. */
  alternate?: boolean;
}) {
  const unit = source === "VOLT" ? "V" : "A";
  // A biphasic train swings below the base as well, so the span has to cover
  // both halves or the negative pulses would be drawn outside the box.
  const span = Math.max(Math.abs(base), Math.abs(peak), 1e-12);
  const x = (t: number) => 8 + Math.min(t / Math.max(period, 1e-9), 1) * 384;
  const y = (v: number) => 54 - (v / span) * 38;
  const pulses = alternate ? 3 : 1;
  const steps: string[] = [`M ${x(0)} ${y(base)}`];
  for (let k = 0; k < pulses; k += 1) {
    // With `alternate` the preview shows the *pattern*, so each pulse uses one
    // period of the x axis and the sign flips with k.
    const t0 = alternate ? (k / pulses) * period : 0;
    const t1 = alternate ? ((k + 1) / pulses) * period : period;
    const rise = t0 + Math.min(delay, t1 - t0);
    const fall = Math.min(rise + width, t1);
    const level = alternate && k % 2 === 1 ? -peak : peak;
    steps.push(`L ${x(rise)} ${y(base)}`, `L ${x(rise)} ${y(level)}`,
               `L ${x(fall)} ${y(level)}`, `L ${x(fall)} ${y(base)}`,
               `L ${x(t1)} ${y(base)}`);
  }
  const path = steps.join(" ");
  return (
    <div className="pulse-preview">
      <svg viewBox="0 0 400 64" preserveAspectRatio="none" role="img" aria-label="pulse shape">
        <line x1="8" y1={y(base)} x2="392" y2={y(base)} className="preview-base" />
        <line x1="8" y1={y(peak)} x2="392" y2={y(peak)} className="preview-peak" />
        {aperture && aperture > 0 && !alternate ? (
          <rect
            x={x(Math.min(delay + Math.max(0, (width - aperture) / 2), period))}
            y={6}
            width={Math.max(1, x(Math.min(aperture, period)) - x(0))}
            height={52}
            className="preview-aperture"
          />
        ) : null}
        <path d={path} className="preview-trace" />
      </svg>
      <div className="pulse-preview-labels">
        <span>
          <em>base</em> {si(base, unit, 3)}
        </span>
        <span>
          <em>peak</em> {si(peak, unit, 3)}
        </span>
        <span>
          <em>width</em> {si(width, "ms", 3)}
        </span>
        <span>
          <em>period</em> {si(period, "ms", 3)}
        </span>
      </div>
    </div>
  );
}
