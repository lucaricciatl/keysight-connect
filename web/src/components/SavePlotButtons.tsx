interface Props {
  onPng: () => void;
  onCsv: () => void;
  disabled?: boolean;
  /** Charts the PNG will hold, so the tooltip can promise the right thing. */
  plots?: number;
}

/**
 * "PNG" / "CSV" pair for a measure's plot panel. A measure is exported as a
 * whole: when it is drawn as several stacked charts, one file carries them
 * all, which is why these sit on the panel rather than on each chart.
 */
export default function SavePlotButtons({ onPng, onCsv, disabled, plots = 1 }: Props) {
  return (
    <>
      <span className="divider" />
      <button
        type="button"
        className="btn subtle"
        onClick={onPng}
        disabled={disabled}
        title={
          plots > 1
            ? `Download all ${plots} plots of this measurement as one PNG`
            : "Download this plot as a PNG"
        }
      >
        PNG
      </button>
      <button
        type="button"
        className="btn subtle"
        onClick={onCsv}
        disabled={disabled}
        title={
          plots > 1
            ? "Download every series of this measurement as one CSV"
            : "Download the plotted data as CSV"
        }
      >
        CSV
      </button>
    </>
  );
}
