"""report.py -- a measurement report as a PDF, written without a PDF library.

The report is built from the rows the session already keeps on disk
(``measurements.csv``, ``sweeps.csv``, ``pulses.csv``, ``gates.csv``) and
answers one question: *what did this measurement actually record?*  Session and
instrument identity, the setup it ran under, the statistics of the measured
quantities, the trace, and a table of the samples themselves.

Why hand-rolled: the backend ships into a frozen (PyInstaller) desktop build and
the whole point of this project is not to drag in heavy dependencies for a
one-purpose job.  Text, rules, a polyline trace and a table are a few hundred
lines of PDF operators; ``reportlab`` would add tens of megabytes to every
build for the same output.  Everything the writer emits is a base-14 font plus
vector geometry, so any viewer opens it and no font has to be embedded.

Every number in the report comes from a row that was written when the
measurement happened -- the statistics are computed from the same rows the
table shows, never from the live in-memory model, so a report and its CSV
cannot disagree.

Usage:

    import report
    pdf = report.build_report(kind="sweeps", session=session.meta(),
                              devices=[...], rows=[...], run_id="...")

    python3 report.py out.pdf          # render a synthetic sample for review
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Any, Iterable, Optional, Sequence

# A4 portrait in points.  Fixed on purpose: a report is printed or mailed, and
# a page size that depends on the locale makes two reports incomparable.
PAGE_W = 595.28
PAGE_H = 841.89
MARGIN = 40.0
CONTENT_W = PAGE_W - 2 * MARGIN
BOTTOM = PAGE_H - MARGIN - 26.0      # keep clear of the footer

#: base-14 fonts, so nothing is embedded and the file stays a few kilobytes
FONTS = (("F1", "Helvetica"), ("F2", "Helvetica-Bold"),
         ("F3", "Courier"), ("F4", "Courier-Bold"))

# Advance widths (1/1000 em) for ASCII 32..126.  Used only to place and clip
# text: an overestimate shortens a cell by a hair, an underestimate would push
# it into its neighbour, so wide glyphs lean high here.
_HELV = [
    278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
    1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
    333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
    556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584,
]
_HELV_B = [
    278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
    556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
    975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
    667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
    333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
    611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584,
]

#: trace colours per card; the CSV carries a letter, not a colour
_TRACE = {"A": (0.13, 0.36, 0.75), "B": (0.85, 0.33, 0.13)}
_TRACE_FALLBACK = [(0.13, 0.36, 0.75), (0.85, 0.33, 0.13), (0.20, 0.55, 0.30),
                   (0.55, 0.25, 0.65), (0.45, 0.45, 0.45)]


# ---------------------------------------------------------------------------
# text metrics + number formatting
# ---------------------------------------------------------------------------

def _width(text: str, size: float, bold: bool = False, mono: bool = False) -> float:
    """Text width in points; Courier is monospaced, so its width is exact."""
    if mono:
        return len(text) * 0.6 * size
    table = _HELV_B if bold else _HELV
    total = 0
    for ch in text:
        code = ord(ch)
        total += table[code - 32] if 32 <= code <= 126 else 556
    return total * size / 1000.0


def _escape(text: str) -> str:
    """A PDF string literal: latin-1, with the three specials escaped."""
    safe = "".join(ch if 32 <= ord(ch) <= 126 or 160 <= ord(ch) <= 255 else "?"
                   for ch in text)
    return safe.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)")


def num(value: Any) -> Optional[float]:
    """A CSV cell as a float, or None when the cell is empty or not a number."""
    if value is None or value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def si(value: Optional[float], unit: str = "", digits: int = 4) -> str:
    """1.2345e-06 -> '1.234 u' (unit appended).  None -> '-'."""
    if value is None:
        return "-"
    if value == 0:
        return f"0 {unit}".strip()
    for scale, prefix in ((1e12, "T"), (1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""),
                          (1e-3, "m"), (1e-6, "u"), (1e-9, "n"), (1e-12, "p")):
        if abs(value) >= scale:
            return f"{value / scale:.{digits}g} {prefix}{unit}".strip()
    return f"{value / 1e-15:.{digits}g} f{unit}".strip()


def _plain(value: Optional[float], digits: int = 6) -> str:
    """Engineering-less rendering for the sample table (keeps the exponent)."""
    if value is None:
        return "-"
    return f"{value:.{digits}g}"


def _time(value: float) -> str:
    """Seconds with no SI prefix: '0', '0.501', '12.5'."""
    if value == 0:
        return "0"
    return f"{value:.4g}"


def _clip(text: str, width: float, size: float, bold: bool = False,
          mono: bool = False) -> str:
    """Shorten text with '..' until it fits a cell."""
    if _width(text, size, bold, mono) <= width:
        return text
    out = text
    while out and _width(out + "..", size, bold, mono) > width:
        out = out[:-1]
    return out + ".."


def _wrap(text: str, width: float, size: float) -> list[str]:
    words, lines, line = text.split(), [], ""
    for word in words:
        probe = f"{line} {word}".strip()
        if _width(probe, size) <= width or not line:
            line = probe
        else:
            lines.append(line)
            line = word
    if line:
        lines.append(line)
    return lines


# ---------------------------------------------------------------------------
# low-level page writer
# ---------------------------------------------------------------------------

class Pdf:
    """A PDF document of A4 pages, with a top-left pixel-style coordinate system.

    ``y`` is measured downwards from the top of the page (the way the layout
    below reads); the writer flips it once, here, so no caller has to.
    """

    def __init__(self, title: str = "", author: str = "Keysight Connect") -> None:
        self.title = title
        self.author = author
        self.pages: list[list[str]] = []
        self.footers: list[str] = []
        self._ops: list[str] = []

    # -- pages ---------------------------------------------------------
    def new_page(self, footer: str = "") -> None:
        self.flush_page()
        self._ops = []
        self.footers.append(footer)

    def flush_page(self) -> None:
        if self._ops:
            self.pages.append(self._ops)
            self._ops = []

    def close(self) -> bytes:
        self.flush_page()
        if not self.pages:                    # a report always has one page
            self.pages.append([])
            self.footers = [""]
        return self._assemble()

    # -- primitives ----------------------------------------------------
    def text(self, x: float, y_top: float, text: str, size: float = 9.0,
             bold: bool = False, mono: bool = False, gray: float = 0.0,
             align: str = "left", color: Optional[Sequence[float]] = None) -> None:
        if not text:
            return
        text = _escape(text)
        font = "F4" if (mono and bold) else "F3" if mono else "F2" if bold else "F1"
        if align != "left":
            w = _width(text, size, bold, mono)
            x = x - w if align == "right" else x - w / 2.0
        baseline = PAGE_H - y_top - size * 0.78
        if color is not None:
            self._ops.append("%.3f %.3f %.3f rg" % tuple(color))
        else:
            self._ops.append("%.3f g" % max(0.0, min(1.0, gray)))
        self._ops.append(f"BT /{font} {size:.2f} Tf {x:.2f} {baseline:.2f} Td "
                         f"({text}) Tj ET")

    def line(self, x1: float, y1: float, x2: float, y2: float,
             width: float = 0.5, gray: float = 0.0,
             color: Optional[Sequence[float]] = None) -> None:
        if color is not None:
            self._ops.append("%.3f %.3f %.3f RG" % tuple(color))
        else:
            self._ops.append("%.3f G" % max(0.0, min(1.0, gray)))
        self._ops.append(f"{width:.2f} w {x1:.2f} {_flip(y1):.2f} m "
                         f"{x2:.2f} {_flip(y2):.2f} l S")

    def rect(self, x: float, y_top: float, w: float, h: float,
             fill: Optional[float] = None, stroke: Optional[float] = None,
             width: float = 0.5) -> None:
        """Axis-aligned rectangle; ``y_top`` is its top edge."""
        op = f"{x:.2f} {_flip(y_top + h):.2f} {w:.2f} {h:.2f} re"
        if fill is not None:
            self._ops.append(f"{fill:.3f} g {op} f")
        if stroke is not None:
            self._ops.append(f"{stroke:.3f} G {width:.2f} w {op} S")

    def polyline(self, points: Sequence[tuple[float, float]], width: float = 1.0,
                 color: Sequence[float] = (0.0, 0.0, 0.0)) -> None:
        if len(points) < 2:
            return
        self._ops.append("1 J 1 j %.3f %.3f %.3f %.3f RG" % (width, *color))
        head = f"{points[0][0]:.2f} {_flip(points[0][1]):.2f} m"
        rest = " ".join(f"{x:.2f} {_flip(y):.2f} l" for x, y in points[1:])
        self._ops.append(f"{head} {rest} S")

    def dot(self, x: float, y: float, r: float = 1.2,
            color: Sequence[float] = (0.0, 0.0, 0.0)) -> None:
        k = 0.5523 * r
        cy = _flip(y)
        self._ops.append("%.3f %.3f %.3f rg" % tuple(color))
        self._ops.append(
            f"{x + r:.2f} {cy:.2f} m "
            f"{x + r:.2f} {cy + k:.2f} {x + k:.2f} {cy + r:.2f} {x:.2f} {cy + r:.2f} c "
            f"{x - k:.2f} {cy + r:.2f} {x - r:.2f} {cy + k:.2f} {x - r:.2f} {cy:.2f} c "
            f"{x - r:.2f} {cy - k:.2f} {x - k:.2f} {cy - r:.2f} {x:.2f} {cy - r:.2f} c "
            f"{x + k:.2f} {cy - r:.2f} {x + r:.2f} {cy - k:.2f} {x + r:.2f} {cy:.2f} c f")

    # -- assembly ------------------------------------------------------
    def _assemble(self) -> bytes:
        n = len(self.pages)
        font_ids = {name: 3 + i for i, (name, _) in enumerate(FONTS)}
        page_ids, content_ids = [], []
        nxt = 3 + len(FONTS)
        for _ in range(n):
            page_ids.append(nxt)
            content_ids.append(nxt + 1)
            nxt += 2

        # footers last, because "page 1 of N" needs N
        for i, ops in enumerate(self.pages):
            foot = self.footers[i] if i < len(self.footers) else ""
            if foot:
                ops.append("0.45 g")
                ops.append(f"BT /F1 7.5 Tf {MARGIN:.2f} {MARGIN - 8:.2f} Td "
                           f"({_escape(foot)}  --  page {i + 1} of {n}) Tj ET")

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = [0] * (nxt + 1)          # +1 for the Info dictionary below

        def put(obj_id: int, body: bytes) -> None:
            offsets[obj_id] = len(out)
            out.extend(b"%d 0 obj\n" % obj_id)
            out.extend(body)
            out.extend(b"\nendobj\n")

        put(1, b"<< /Type /Catalog /Pages 2 0 R >>")
        kids = " ".join(f"{p} 0 R" for p in page_ids)
        put(2, (f"<< /Type /Pages /Count {n} /Kids [{kids}] >>").encode())
        for name, base in FONTS:
            put(font_ids[name],
                (f"<< /Type /Font /Subtype /Type1 /BaseFont /{base} "
                 f"/Encoding /WinAnsiEncoding >>").encode())

        font_res = " ".join(f"/{name} {font_ids[name]} 0 R" for name, _ in FONTS)
        for i, ops in enumerate(self.pages):
            data = ("\n".join(ops) + "\n").encode("latin-1", "replace")
            body = (f"<< /Length {len(data)} >>\nstream\n").encode() + data
            put(content_ids[i], body + b"endstream")
            put(page_ids[i], (
                f"<< /Type /Page /Parent 2 0 R "
                f"/MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                f"/Resources << /Font << {font_res} >> >> "
                f"/Contents {content_ids[i]} 0 R >>").encode())

        info_id = nxt
        nxt += 1
        stamp = datetime.now().astimezone().strftime("D:%Y%m%d%H%M%S%z")
        put(info_id, (f"<< /Title ({_escape(self.title)}) "
                      f"/Author ({_escape(self.author)}) "
                      f"/Creator (Keysight Connect report.py) "
                      f"/CreationDate ({stamp}) >>").encode())

        xref = len(out)
        out.extend(b"xref\n")
        out.extend(b"0 %d\n" % nxt)
        out.extend(b"0000000000 65535 f \n")
        for obj_id in range(1, nxt):
            out.extend(b"%010d 00000 n \n" % offsets[obj_id])
        out.extend(f"trailer\n<< /Size {nxt} /Root 1 0 R /Info {info_id} 0 R >>\n"
                   .encode())
        out.extend(b"startxref\n%d\n%%%%EOF\n" % xref)
        return bytes(out)


def _flip(y_top: float) -> float:
    return PAGE_H - y_top


# ---------------------------------------------------------------------------
# flow layout -- headings, key/value blocks, tables, one trace
# ---------------------------------------------------------------------------

class Report:
    """Layout on top of :class:`Pdf`: a cursor that moves down the page."""

    def __init__(self, title: str, footer: str, running: str = "") -> None:
        self.pdf = Pdf(title=title)
        self.y = MARGIN
        self.footer = footer
        self.running = running
        self.pdf.new_page(footer)

    # -- page flow -----------------------------------------------------
    def _break(self) -> None:
        """Start a new page; continuation pages say what they continue."""
        self.pdf.new_page(self.footer)
        self.y = MARGIN
        if self.running:
            self.pdf.text(MARGIN, self.y, self.running, size=7.5, gray=0.4)
            self.y += 10
            self.pdf.line(MARGIN, self.y, PAGE_W - MARGIN, self.y, width=0.4,
                          gray=0.72)
            self.y += 12

    def ensure(self, height: float) -> None:
        if self.y + height > BOTTOM:
            self._break()

    def space(self, height: float) -> None:
        self.y += height

    # -- blocks --------------------------------------------------------
    def title(self, text: str, sub: str = "") -> None:
        self.pdf.text(MARGIN, self.y + 2, text, size=19, bold=True)
        self.y += 26
        if sub:
            self.pdf.text(MARGIN, self.y, sub, size=9.5, gray=0.35)
            self.y += 15
        self.pdf.line(MARGIN, self.y, PAGE_W - MARGIN, self.y, width=1.1, gray=0.25)
        self.y += 14

    def section(self, text: str) -> None:
        # room for the header *and* a couple of rows: a heading alone at the
        # foot of a page is a heading for nothing
        self.ensure(84)
        self.space(4)
        self.pdf.text(MARGIN, self.y, text.upper(), size=8.5, bold=True, gray=0.25)
        self.y += 12
        self.pdf.line(MARGIN, self.y, PAGE_W - MARGIN, self.y, width=0.4, gray=0.72)
        self.y += 11

    def note(self, text: str, size: float = 8.0) -> None:
        for line in _wrap(text, CONTENT_W, size):
            self.ensure(11)
            self.pdf.text(MARGIN, self.y, line, size=size, gray=0.3)
            self.y += 10.5
        self.y += 2

    def kv(self, pairs: Sequence[tuple[str, str]], columns: int = 2,
           size: float = 8.5) -> None:
        """Key/value cells, ``columns`` per row.

        The value is placed where its key ends (up to half the cell), not at a
        fixed offset: 'A link' and 'B compliance' are different widths, and a
        fixed column either wastes the cell or collides with the value.
        """
        col_w = CONTENT_W / columns
        for start in range(0, len(pairs), columns):
            chunk = pairs[start:start + columns]
            self.ensure(13)
            for i, (key, value) in enumerate(chunk):
                x = MARGIN + i * col_w
                self.pdf.text(x, self.y, key, size=size, gray=0.45)
                kx = x + min(_width(key, size) + 8, col_w * 0.5)
                room = x + col_w - 6 - kx
                self.pdf.text(kx, self.y, _clip(value, room, size, mono=True),
                              size=size, mono=True)
            self.y += 12.5

    def table(self, headers: Sequence[str], rows: Sequence[Sequence[str]],
              widths: Sequence[float], align: Sequence[str] | str = "left",
              footer: str = "", size: float = 8.0) -> None:
        aligns = [align] * len(headers) if isinstance(align, str) else list(align)

        def draw_row(cells: Sequence[str], head: bool = False) -> None:
            x = MARGIN
            for cell, w, a in zip(cells, widths, aligns):
                value = _clip(str(cell), w - 4, size, head)
                if a == "right":
                    self.pdf.text(x + w - 3, self.y, value, size=size, bold=head,
                                  align="right")
                else:
                    self.pdf.text(x + 1, self.y, value, size=size, bold=head)
                x += w

        self.ensure(30)
        # a table repeated across a page break gets its header again
        draw_row(headers, head=True)
        self.y += 5
        self.pdf.line(MARGIN, self.y, PAGE_W - MARGIN, self.y, width=0.4, gray=0.55)
        self.y += 9
        for row in rows:
            if self.y > BOTTOM:
                self._break()
                draw_row(headers, head=True)
                self.y += 5
                self.pdf.line(MARGIN, self.y, PAGE_W - MARGIN, self.y,
                              width=0.4, gray=0.55)
                self.y += 9
            draw_row(row)
            self.y += 10.5
        if footer:
            self.y += 1
            self.pdf.line(MARGIN, self.y, PAGE_W - MARGIN, self.y, width=0.4, gray=0.75)
            self.y += 9
            self.pdf.text(MARGIN, self.y, footer, size=7.5, gray=0.4)
            self.y += 11

    def trace(self, series: dict[str, list[tuple[float, float]]],
              x_label: str, y_label: str, height: float = 168.0) -> None:
        """One autoscaled line plot; ``series`` maps a card letter to points."""
        box_h = height
        left, right = MARGIN + 46, PAGE_W - MARGIN - 8
        plot_w = right - left
        self.ensure(box_h + 34)
        top = self.y + 8
        bottom = top + box_h

        pts = [p for s in series.values() for p in s]
        if not pts:
            self.pdf.rect(left, top, plot_w, box_h, fill=None, stroke=0.8)
            self.pdf.text(left + plot_w / 2, top + box_h / 2, "no samples",
                          size=9, gray=0.5, align="center")
            self.y = bottom + 26
            return

        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        x0, x1 = min(xs), max(xs)
        y0, y1 = min(ys), max(ys)
        if x1 - x0 <= 0:
            x0, x1 = x0 - 0.5, x1 + 0.5
        pad = (y1 - y0) * 0.08 or max(abs(y1) * 0.05, 1e-12)
        y0, y1 = y0 - pad, y1 + pad
        if y1 - y0 <= 0:
            y0, y1 = y0 - 1.0, y1 + 1.0
        # seconds do not want SI prefixes: '501 m' is a current, not a time
        time_axis = "time" in x_label

        def px(v: float) -> float:
            return left + (v - x0) / (x1 - x0) * plot_w

        def py(v: float) -> float:
            return bottom - (v - y0) / (y1 - y0) * box_h

        self.pdf.rect(left, top, plot_w, box_h, fill=None, stroke=0.82)
        for i in range(5):                        # horizontal grid + y ticks
            v = y0 + (y1 - y0) * i / 4.0
            y = py(v)
            self.pdf.line(left, y, right, y, width=0.3, gray=0.88)
            self.pdf.text(left - 5, y - 2.6, si(v, digits=3), size=6.8,
                          gray=0.4, align="right")
        for i in range(5):                        # vertical grid + x ticks
            v = x0 + (x1 - x0) * i / 4.0
            x = px(v)
            self.pdf.line(x, top, x, bottom, width=0.3, gray=0.92)
            self.pdf.text(x, bottom + 3, _time(v) if time_axis else si(v, digits=3),
                          size=6.8, gray=0.45, align="center")

        for i, (letter, points) in enumerate(series.items()):
            color = _TRACE.get(letter, _TRACE_FALLBACK[i % len(_TRACE_FALLBACK)])
            for segment in _segments(points):
                self.pdf.polyline([(px(x), py(y)) for x, y in _thin(segment)],
                                  width=1.1, color=color)
            if len(points) <= 120:                # markers only while readable
                for x, y in points:
                    self.pdf.dot(px(x), py(y), r=1.15, color=color)

        self.pdf.text(right, top - 11, y_label, size=7.5, gray=0.3, align="right")
        self.pdf.text(left + plot_w / 2, bottom + 14, x_label, size=7.5,
                      gray=0.3, align="center")

        legend_y = top + 8                        # legend inside, top-left
        self.pdf.rect(left + 5, top + 2, 24 + 62 * len(series), 12, fill=1.0)
        for i, letter in enumerate(series):
            color = _TRACE.get(letter, _TRACE_FALLBACK[i % len(_TRACE_FALLBACK)])
            lx = left + 10 + i * 62
            self.pdf.line(lx, legend_y, lx + 16, legend_y, width=1.6, color=color)
            self.pdf.text(lx + 20, legend_y - 3.2, f"SMU {letter}", size=7.5,
                          gray=0.25)
        self.y = bottom + 26


# ---------------------------------------------------------------------------
# the report itself
# ---------------------------------------------------------------------------

_QUANTITIES = (("volts", "V"), ("amps", "A"), ("ohms", "ohm"), ("watts", "W"))

_KIND_TITLE = {
    "measurements": "Live measurement report",
    "sweeps": "I-V sweep report",
    "pulses": "Pulse train report",
    "gates": "3-gate run report",
    "session": "Session report",
}


def _stats_table_rows(rows: Sequence[dict], letters: Sequence[str]) -> list[list[str]]:
    """Statistics rows (card, quantity, n, min, max, mean, std) over these rows."""
    out: list[list[str]] = []
    for letter in letters:
        for key, unit in _QUANTITIES:
            st = _stats(rows, letter, key)
            if not st["n"]:
                continue
            out.append([letter, f"{key} [{unit}]", str(st["n"]), si(st["min"], unit),
                        si(st["max"], unit), si(st["mean"], unit), si(st["std"], unit)])
    return out


def _response_series(kind: str, rows: Sequence[dict], by_letter: dict,
                     t0: Optional[float]) -> dict[str, list[tuple[float, float]]]:
    """The measured response per card, as (x, y) points for the trace."""
    series: dict[str, list[tuple[float, float]]] = {}
    for row in rows:
        letter = str(row.get("device", "")).upper()
        if not letter:
            continue
        x = _x_value(kind, row, t0)
        y = num(row.get(_response_key(kind, row, by_letter.get(letter))))
        if x is None or y is None:
            continue
        series.setdefault(letter, []).append((x, y))
    return series


def _sample_table(kind: str, rows: Sequence[dict], t0: Optional[float],
                  max_rows: int) -> tuple[list[list[str]], str]:
    """The sample rows, capped to the first and last ``max_rows / 2``."""
    indexed = list(enumerate(rows, start=1))
    if len(indexed) <= max_rows:
        shown = indexed
    else:
        head, tail = max_rows // 2, max_rows - max_rows // 2
        shown = indexed[:head] + indexed[-tail:]
    table_rows: list[list[str]] = []
    for number, row in shown:
        x = _x_value(kind, row, t0)
        iso = str(row.get("iso", "-"))
        table_rows.append([
            str(number),
            str(row.get("device", "-")),
            iso.split("T")[-1] if "T" in iso else iso,
            _plain(x, 4),
            _plain(num(row.get("volts")), 5),
            _plain(num(row.get("amps")), 5),
            _plain(num(row.get("ohms")), 5),
            _plain(num(row.get("watts")), 5),
        ])
    footer_note = ("" if len(indexed) <= max_rows else
                   f"rows {shown[0][0]}-{shown[len(shown) // 2 - 1][0]} and "
                   f"{shown[len(shown) // 2][0]}-{shown[-1][0]} of {len(indexed)} "
                   f"shown -- the whole set is in this session's CSV.")
    return table_rows, footer_note


def _setup_pairs(letter: str, dev: dict) -> list[tuple[str, str]]:
    """Address line, source setup and wiring for one card."""
    address = str(dev.get("address") or "-")
    port = dev.get("port")
    where = f"{address}:{port}" if port else address
    source = str(dev.get("source") or "VOLT").upper()
    unit = "A" if source.startswith("CURR") else "V"
    return [
        (f"{letter} link", f"{where} ({dev.get('transport', 'socket')})"),
        (f"{letter} source", f"{source} {si(dev.get('level'), unit, 4)}, "
                             f"limit {si(dev.get('compliance'), unit, 3)}"),
        (f"{letter} sense", "4-wire" if dev.get("wire") == "4W" else "2-wire"),
    ]


def _thin(points: Sequence[tuple[float, float]], limit: int = 1500
          ) -> list[tuple[float, float]]:
    """Decimate a dense series to at most ``limit`` points.

    A 10 Hz stream for ten minutes is 6000 samples inside a 515-point-wide box:
    drawing every one of them costs file size and renderer time and shows
    nothing new.  The first and last sample are always kept so the trace still
    ends where the run ended.
    """
    n = len(points)
    if n <= limit:
        return list(points)
    step = (n - 1) / (limit - 1)
    return [points[round(i * step)] for i in range(limit)]


def _segments(points: Sequence[tuple[float, float]],
              ratio: float = 12.0) -> list[list[tuple[float, float]]]:
    """Split a series where it stops being continuous.

    A session can hold several runs of the same kind (stream stopped and
    restarted, a sweep rerun after an abort).  Joining them with one line draws
    a straight edge across a gap that was never measured, which reads as data.
    A gap much wider than the run's own sample spacing therefore starts a new
    segment, and the trace shows a break instead.
    """
    if len(points) < 3:
        return [list(points)]
    steps = sorted(points[i + 1][0] - points[i][0] for i in range(len(points) - 1))
    median = steps[len(steps) // 2]
    if median <= 0:
        return [list(points)]
    limit = median * ratio
    out: list[list[tuple[float, float]]] = [[points[0]]]
    for previous, point in zip(points, points[1:]):
        if point[0] - previous[0] > limit:
            out.append([])
        out[-1].append(point)
    return [segment for segment in out if segment]


def _stats(rows: Iterable[dict], letter: str, key: str) -> dict[str, Optional[float]]:
    values = [num(r.get(key)) for r in rows
              if str(r.get("device", "")).upper() == letter]
    values = [v for v in values if v is not None]
    n = len(values)
    if not n:
        return {"n": 0, "min": None, "max": None, "mean": None, "std": None}
    mean = sum(values) / n
    std = None
    if n > 1:
        std = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1))
    return {"n": n, "min": min(values), "max": max(values), "mean": mean, "std": std}


def _x_value(kind: str, row: dict, t0: Optional[float]) -> Optional[float]:
    """What the trace puts on its x axis for one row."""
    if kind == "measurements":
        t = num(row.get("timestamp"))
        return None if (t is None or t0 is None) else t - t0
    if kind == "gates":
        t = num(row.get("t_s"))
        if t is not None:
            return t
    return num(row.get("source_value"))


def _response_key(kind: str, row: dict, device: Optional[dict]) -> str:
    """Which measured quantity is the response this run was looking for."""
    if kind == "gates":
        measured = str(row.get("measured") or "").upper()
        return "amps" if measured.startswith("CURR") else "volts"
    source = str((device or {}).get("source") or "VOLT").upper()
    return "amps" if source.startswith("VOLT") else "volts"


def build_report(kind: str, session: dict, devices: Sequence[dict],
                 rows: Sequence[dict], run_id: str = "",
                 params: Optional[dict] = None,
                 generated: Optional[str] = None,
                 max_rows: int = 60) -> bytes:
    """Render one measurement report as PDF bytes.

    ``rows`` are the CSV rows of that kind (dicts keyed by the CSV header);
    ``devices`` are the backend's device snapshots, used for identity and the
    source setup.  Nothing is fetched and nothing is written here -- the caller
    reads the files, this turns them into a document.
    """
    kind = (kind or "measurements").lower()
    if kind not in _KIND_TITLE:
        raise ValueError(f"unknown report kind {kind!r}")
    generated = generated or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    params = dict(params or {})
    rows = [r for r in rows]
    if run_id:
        rows = [r for r in rows if str(r.get("run_id", "")) == run_id]

    letters = sorted({str(r.get("device", "")).upper() for r in rows if r.get("device")})
    if kind == "gates":
        # a gate row only carries the channel sample; the unit that drove the
        # gate is in the run context, and it is part of what this run *was*
        letters = sorted(set(letters) |
                         {str(r.get("gate_smu", "")).upper() for r in rows
                          if r.get("gate_smu")})
    if not params.get("wire") and kind == "gates" and rows:
        params = dict(params or {})
        params["wire"] = rows[0].get("wire") or ""
    by_letter = {str(d.get("letter", "")).upper(): d for d in devices}

    # x axis origin for a live-session report (timestamps, not a source value)
    stamps = [num(r.get("timestamp")) for r in rows] if kind == "measurements" else []
    stamps = [s for s in stamps if s is not None]
    t0 = min(stamps) if stamps else None
    span = (max(stamps) - t0) if (t0 is not None and len(stamps) > 1) else None

    title = _KIND_TITLE[kind]
    sess_id = str(session.get("id") or "no session")
    footer = f"Keysight Connect -- {sess_id} -- {title}"
    rep = Report(title=f"{title} -- {sess_id}", footer=footer,
                 running=f"{sess_id} -- {title} (continued)")

    rep.title(title, f"session {sess_id}"
                     + (f" ({session['name']})" if session.get("name") else "")
                     + f"  --  generated {generated}")

    # -- what this report covers ---------------------------------------
    summary = [
        ("record", kind),
        ("run id", run_id or "all runs in this session"),
        ("samples", f"{len(rows)} rows"),
        ("cards", ", ".join(letters) or "-"),
    ]
    if span is not None:
        summary.append(("duration", si(span, "s", 3)))
    if rows:
        summary.append(("first sample", str(rows[0].get("iso", "-"))))
        summary.append(("last sample", str(rows[-1].get("iso", "-"))))
    rep.section("Record")
    rep.kv(summary, columns=2)

    rep.section("Instruments and setup")
    setup: list[tuple[str, str]] = []
    for letter in (letters or sorted(by_letter)):
        dev = by_letter.get(letter, {})
        # the identity of the unit is the long line, the rest fits three ways
        rep.kv([(f"SMU {letter}", str(dev.get("idn") or "not connected"))], columns=1)
        setup.extend(_setup_pairs(letter, dev))
    if not setup:
        rep.note("No rows recorded for this report, so no unit is named.")
    else:
        rep.kv(setup, columns=2)

    if params:
        pairs = [(k, _param(v)) for k, v in sorted(params.items())
                 if not isinstance(v, (dict, list)) and v is not None]
        if pairs:
            rep.section("Run parameters")
            rep.kv(pairs, columns=3)

    # -- statistics over exactly these rows ----------------------------
    rep.section("Statistics (from the rows below)")
    stats_rows = _stats_table_rows(rows, letters)
    if stats_rows:
        rep.table(["card", "quantity", "n", "min", "max", "mean", "std dev"],
                  stats_rows, widths=[34, 78, 38, 96, 96, 96, 77],
                  align=["left", "left", "right", "right", "right", "right", "right"],
                  size=8.0)
    else:
        rep.note("No numeric samples in this selection.")

    # -- the trace -----------------------------------------------------
    series = _response_series(kind, rows, by_letter, t0)
    if series:
        resp_key = _response_key(kind, rows[0], by_letter.get(letters[0]) if letters else None)
        resp_unit = "A" if resp_key == "amps" else "V"
        x_label = {"measurements": "elapsed time [s]",
                   "gates": "time [s]"}.get(kind, "source level")
        rep.section("Trace")
        rep.trace(series, x_label, f"measured {'current' if resp_key == 'amps' else 'voltage'} "
                                   f"[{resp_unit}]")
        rep.note("The plotted quantity is the measured response "
                 f"({'current' if resp_key == 'amps' else 'voltage'} for this run); "
                 "every point is one CSV row, not the programmed setpoint.")

    # -- the samples ---------------------------------------------------
    rep.section("Samples")
    table_rows, footer_note = _sample_table(kind, rows, t0, max_rows)
    rep.table(["#", "card", "time", "x", "volts", "amps", "ohm", "watts"],
              table_rows, widths=[22, 30, 86, 58, 82, 82, 80, 75],
              align=["right", "left", "left", "right", "right", "right", "right",
                     "right"], footer=footer_note, size=7.6)

    rep.section("Notes")
    rep.note("Resistance is V/I from one acquisition with both quantities read "
             "back from the instrument, so a run that hits its compliance limit "
             "reports the DUT's resistance, not the programmed ratio. A dash "
             "means the quotient was not published (output off, open circuit, "
             "or above 1 Pohm).")
    rep.note("Readings are recorded with the instrument's own reply; the "
             "session the rows come from is on disk at "
             f"{session.get('dir', 'the session folder')}.")
    return rep.pdf.close()


def build_session_report(session: dict, devices: Sequence[dict], counts: dict,
                         rows_by_kind: dict[str, Sequence[dict]],
                         generated: Optional[str] = None,
                         max_rows: int = 40) -> bytes:
    """One PDF for the whole active session: what it holds, and what it measured.

    A per-run report answers "what did this run record?"; this answers "what is
    in this session?" -- the counts of each kind, the runs it contains, the live
    measurement statistics and trace, and a sample of the rows.  Runs are listed
    from their CSVs, so the document is honest about runs whose parameters are
    no longer in memory.
    """
    generated = generated or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    rows_by_kind = {kind: [r for r in rows] for kind, rows in rows_by_kind.items()}
    meas = rows_by_kind.get("measurements", [])
    every = [r for rows in rows_by_kind.values() for r in rows]

    letters = sorted({str(r.get("device", "")).upper() for r in every if r.get("device")})
    by_letter = {str(d.get("letter", "")).upper(): d for d in devices}

    stamps = [t for t in (num(r.get("timestamp")) for r in meas) if t is not None]
    t0 = min(stamps) if stamps else None
    span = (max(stamps) - t0) if (t0 is not None and len(stamps) > 1) else None

    sess_id = str(session.get("id") or "no session")
    title = _KIND_TITLE["session"]
    footer = f"Keysight Connect -- {sess_id} -- {title}"
    rep = Report(title=f"{title} -- {sess_id}", footer=footer,
                 running=f"{sess_id} -- {title} (continued)")

    rep.title(title, f"session {sess_id}"
                     + (f" ({session['name']})" if session.get("name") else "")
                     + f"  --  generated {generated}")

    # -- what the session holds -----------------------------------------
    summary = [
        ("opened", str(session.get("created") or "-")),
        ("measurements", f"{counts.get('measurements', len(meas))} rows"),
        ("sweep points", f"{counts.get('sweep_points', 0)} rows"),
        ("pulse samples", f"{counts.get('pulse_points', 0)} rows"),
        ("gate points", f"{counts.get('gate_points', 0)} rows"),
        ("cards", ", ".join(letters) or "-"),
    ]
    if span is not None:
        summary.append(("live span", si(span, "s", 3)))
    if every:
        summary.append(("first sample", str(every[0].get("iso", "-"))))
        summary.append(("last sample", str(every[-1].get("iso", "-"))))
    rep.section("Contents")
    rep.kv(summary, columns=2)

    # -- the bench --------------------------------------------------------
    rep.section("Instruments and setup")
    setup: list[tuple[str, str]] = []
    for letter in letters:                     # only cards this session used
        dev = by_letter.get(letter, {})
        rep.kv([(f"SMU {letter}", str(dev.get("idn") or "not connected"))], columns=1)
        if dev.get("connected"):
            setup.extend(_setup_pairs(letter, dev))
    if setup:
        rep.kv(setup, columns=2)
    elif not letters:
        rep.note("No unit recorded a row in this session.")

    # -- the runs it contains --------------------------------------------
    runs: dict[tuple[str, str], dict[str, Any]] = {}
    for kind in ("sweeps", "pulses", "gates"):
        for row in rows_by_kind.get(kind, []):
            run_id = str(row.get("run_id") or "-")
            entry = runs.setdefault((kind, run_id), {"n": 0, "cards": set(),
                                                     "first": str(row.get("iso", "")),
                                                     "last": str(row.get("iso", ""))})
            entry["n"] += 1
            if row.get("device"):
                entry["cards"].add(str(row["device"]).upper())
            if kind == "gates" and row.get("gate_smu"):
                entry["cards"].add(str(row["gate_smu"]).upper())
            entry["last"] = str(row.get("iso", entry["last"]))
    if runs:
        table = [[kind[:-1], run_id, str(e["n"]), ",".join(sorted(e["cards"])),
                  e["first"].split("T")[-1][:8], e["last"].split("T")[-1][:8]]
                 for (kind, run_id), e in sorted(runs.items(),
                                                 key=lambda kv: kv[1]["first"])]
        rep.section("Runs in this session")
        rep.table(["kind", "run id", "rows", "cards", "from", "to"], table,
                  widths=[46, 150, 44, 60, 105, 110],
                  align=["left", "left", "right", "left", "left", "left"], size=8.0)
        rep.note("Each run's own parameters are in the report for that run "
                 "(Data tab, Reports); they are not repeated here because a "
                 "session can hold more runs than it holds parameters.")

    # -- the live measurements -------------------------------------------
    if meas:
        rep.section("Statistics -- live measurements")
        stats_rows = _stats_table_rows(meas, letters)
        if stats_rows:
            rep.table(["card", "quantity", "n", "min", "max", "mean", "std dev"],
                      stats_rows, widths=[34, 78, 38, 96, 96, 96, 77],
                      align=["left", "left", "right", "right", "right", "right",
                             "right"], size=8.0)

        series = _response_series("measurements", meas, by_letter, t0)
        if series:
            rep.section("Trace -- live measurements")
            resp_key = _response_key("measurements", meas[0],
                                     by_letter.get(letters[0]) if letters else None)
            rep.trace(series, "elapsed time [s]",
                      f"measured {'current' if resp_key == 'amps' else 'voltage'} "
                      f"[{'A' if resp_key == 'amps' else 'V'}]")
            rep.note("Every point is one CSV row of this session; a break in the "
                     "line is a stretch where nothing was sampled.")

        rep.section("Samples -- live measurements")
        table_rows, footer_note = _sample_table("measurements", meas, t0, max_rows)
        rep.table(["#", "card", "time", "x", "volts", "amps", "ohm", "watts"],
                  table_rows, widths=[22, 30, 86, 58, 82, 82, 80, 75],
                  align=["right", "left", "left", "right", "right", "right", "right",
                         "right"], footer=footer_note, size=7.6)
    else:
        rep.section("Live measurements")
        rep.note("No live measurement was streamed in this session: the runs "
                 "above are the whole record.")

    rep.section("Notes")
    rep.note("Resistance is V/I from one acquisition with both quantities read "
             "back from the instrument; a dash means the quotient was not "
             "published (output off, open circuit, or above 1 Pohm).")
    rep.note("The CSVs this report was built from are in "
             f"{session.get('dir', 'the session folder')}.")
    return rep.pdf.close()


def _param(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.6g}"
    if value is None:
        return "-"
    return str(value)


# ---------------------------------------------------------------------------
# a synthetic report, for eyeballing the layout without an instrument
# ---------------------------------------------------------------------------

def _sample() -> bytes:
    t = time.time()
    rows = []
    for i in range(41):
        v = 0.0 + i * 0.025
        i_a = v / 100.0
        rows.append({"run_id": "demo-1", "iso": f"2026-12-18T21:0{i % 60:02d}:00",
                     "index": str(i), "device": "A", "source_value": f"{v:.6f}",
                     "volts": f"{v:.6f}", "amps": f"{i_a:.9f}",
                     "ohms": "100", "watts": f"{v * i_a:.9f}"})
    devices = [{"letter": "A", "idn": "Keysight Technologies,B2901B,MY61390311,5.0.2029.1911",
                "address": "169.254.5.3", "port": 5025, "transport": "socket",
                "source": "VOLT", "level": 1.0, "compliance": 1e-2, "wire": "2W"}]
    return build_report("sweeps", {"id": "2026-12-18_212819", "name": "demo",
                                   "dir": "data/sessions/2026-12-18_212819"},
                        devices, rows, run_id="demo-1",
                        params={"source": "VOLT", "start": 0.0, "stop": 1.0,
                                "points": 41, "delay_ms": 20.0, "compliance": 0.01,
                                "wire": "2W", "output_off": True})


if __name__ == "__main__":
    import sys

    target = sys.argv[1] if len(sys.argv) > 1 else "sample-report.pdf"
    with open(target, "wb") as fh:
        fh.write(_sample())
    print(f"wrote {target}")
