"""FastAPI backend for the Keysight B2901B web app.

Wraps smu_core.B2901B / SyncGroup and exposes:

    REST   /api/...        commands, state, session exports
    WS     /ws             live readings, sweep/pulse points, SCPI log

Everything that touches an instrument is serialised on IO_LOCK, because a
single VISA session is not safe to drive from two threads at once.  Endpoints
are plain ``def`` so FastAPI runs them in its worker pool and the event loop
stays free for the websocket.

Run:
    python3 -m server.app --port 8000
    # or
    uvicorn server.app:app --port 8000
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import math
import os
import re
import shlex
import shutil
import sys
import threading
import time
import uuid
import zipfile
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import smu_core as smu
import report as report_pdf

ROOT = Path(__file__).resolve().parent.parent
# The Electron shell sets KEYSIGHT_DATA_DIR so a packaged app writes sessions
# to its user-data folder instead of inside the (read-only) app bundle.
DATA_DIR = Path(os.environ.get("KEYSIGHT_DATA_DIR", ROOT / "data")).expanduser()


def _find_dist() -> Path:
    """Locate the built front-end.

    From a checkout this is `<repo>/web/dist`.  Inside a frozen (PyInstaller)
    build the module path no longer points at the repo, so fall back to the
    layout electron-builder produces: Resources/backend/web/dist two levels
    above the executable, which lives in Resources/backend/keysight-backend/.
    """
    override = os.environ.get("KEYSIGHT_DIST")
    if override:
        return Path(override).expanduser()
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        for candidate in (exe_dir.parent.parent / "web" / "dist",
                          exe_dir / "web" / "dist",
                          exe_dir.parent / "web" / "dist"):
            if candidate.is_dir():
                return candidate
    return ROOT / "web" / "dist"


DIST = _find_dist()

IO_LOCK = threading.RLock()
APP_STARTED = time.time()

# The address this process was started on.  uvicorn is told the host and port
# and never reports them back, and a restart must come back on the same ones.
# It travels in the environment rather than in a module global because
# `python -m server.app` executes this file as __main__ and then
# `uvicorn.run("server.app:app")` imports a *second* copy of it: the launcher
# would set a global nobody serves from.  The environment is inherited by both
# copies (and by a --reload worker), so every instance reads the same answer.
def _launch_from_env() -> dict[str, Any]:
    port = os.environ.get("KEYSIGHT_LAUNCH_PORT", "")
    return {
        "host": os.environ.get("KEYSIGHT_LAUNCH_HOST") or None,
        "port": int(port) if port.isdigit() else None,
    }


LAUNCH: dict[str, Any] = _launch_from_env()


def _watch_parent() -> None:
    """Shut down if the desktop shell that spawned us goes away.

    POSIX reparents orphans, so polling getppid() is enough there.  Windows
    does not, so the shell hands us an open, never-written stdin pipe and we
    watch it for EOF instead.  Only active when KEYSIGHT_PARENT_PID is set, so
    `python3 -m server.app` is unaffected.
    """
    raw = os.environ.get("KEYSIGHT_PARENT_PID")
    if not raw:
        return
    try:
        parent = int(raw)
    except ValueError:
        return

    def shutdown() -> None:
        try:
            add_log(None, "desktop shell exited, shutting down", "info")
        except Exception:                              # noqa: BLE001
            pass
        os._exit(0)

    if os.name == "nt":
        def watch_stdin() -> None:
            try:
                while sys.stdin.buffer.read(1):
                    pass
            except Exception:                          # noqa: BLE001
                pass
            shutdown()

        threading.Thread(target=watch_stdin, daemon=True,
                         name="parent-watch").start()
    else:
        def watch_ppid() -> None:
            while True:
                time.sleep(2.0)
                if os.getppid() != parent:
                    shutdown()

        threading.Thread(target=watch_ppid, daemon=True,
                         name="parent-watch").start()


_watch_parent()


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def iso_from(ts: float) -> str:
    """Format an explicit epoch timestamp the same way as now_iso()."""
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")


# The B2901B measures up to roughly 200 TOhm (2e14).  Anything above this is
# an open circuit, a floating terminal or a division by a noise-floor current,
# not a device property -- reporting it as "resistance" is worse than nothing.
MAX_OHMS = 1e15


def metrics(volts: Optional[float], amps: Optional[float]) -> dict:
    """Derive R and P from a V/I pair, keeping None instead of dividing by 0.

    The overflow sentinel (9.91E+37) is what the instrument answers when it has
    no reading for an element.  Two sentinels divide to a very ordinary-looking
    1 ohm, so they are dropped here rather than trusted downstream.
    """
    v = smu.sane(volts)
    i = smu.sane(amps)
    ohms = None
    if i is not None and i != 0.0 and v is not None:
        r = v / i
        if math.isfinite(r) and abs(r) <= MAX_OHMS:
            ohms = r
    watts = None if (v is None or i is None) else v * i
    return {"volts": v, "amps": i, "ohms": ohms, "watts": watts}


class ReadingFilter:
    """Digital filter applied to the samples the app publishes, per card.

    The B2900B has no measurement averaging of its own -- it accepts the
    conventional ``:SENSe:AVERage`` commands and ignores them, which is why the
    digital filter has to live here.  It runs on the V/I pair *before* R and P
    are derived, so the resistance is the ratio of the filtered quantities
    rather than a filtered ratio (averaging a ratio built on a noisy,
    near-zero current is not the same number).

    Modes: ``none``, ``moving`` (mean of the last N), ``median`` (robust to a
    single spike, which a mean smears over the whole window) and ``ema``
    (exponential, alpha = 2/(N+1)).  The first samples of a run use whatever the
    window holds so far rather than holding the trace back for N samples.
    """

    MODES = ("none", "moving", "median", "ema")
    MAX_WINDOW = 200

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.mode = "none"
        self.window = 5
        self._v: deque = deque(maxlen=self.window)
        self._i: deque = deque(maxlen=self.window)
        self._ema: dict[str, float] = {}

    def configure(self, mode: str, window: int) -> None:
        mode = str(mode).strip().lower()
        if mode not in self.MODES:
            raise ValueError(f"unknown filter mode {mode!r}")
        n = max(1, min(int(window), self.MAX_WINDOW))
        with self.lock:
            if (mode, n) == (self.mode, self.window):
                return
            # A different filter starts from nothing: a moving average's window
            # is not a median's window, and carrying the old samples over would
            # blend two answers for the first N samples of the new setting.
            self.mode = mode
            self.window = n
            self._v = deque(maxlen=n)
            self._i = deque(maxlen=n)
            self._ema.clear()

    def reset(self) -> None:
        """Forget the history: a new run must not be smoothed with the last one."""
        with self.lock:
            self._v.clear()
            self._i.clear()
            self._ema.clear()

    def describe(self) -> dict:
        return {"mode": self.mode, "window": self.window,
                "active": self.mode != "none" and self.window > 1}

    def apply(self, volts: Optional[float],
              amps: Optional[float]) -> tuple[Optional[float], Optional[float]]:
        v = smu.sane(volts)
        i = smu.sane(amps)
        if self.mode == "none" or self.window <= 1:
            return v, i
        with self.lock:
            if v is not None:
                self._v.append(v)
            if i is not None:
                self._i.append(i)
            return (self._combine(self._v, "v"), self._combine(self._i, "i"))

    def _combine(self, buf: deque, key: str) -> Optional[float]:
        if not buf:
            return None
        if self.mode == "moving":
            return sum(buf) / len(buf)
        if self.mode == "median":
            ordered = sorted(buf)
            n = len(ordered)
            if n % 2:
                return ordered[n // 2]
            return 0.5 * (ordered[n // 2 - 1] + ordered[n // 2])
        # exponential moving average
        alpha = 2.0 / (self.window + 1.0)
        prev = self._ema.get(key)
        out = buf[-1] if prev is None else prev + alpha * (buf[-1] - prev)
        self._ema[key] = out
        return out


# The bench-wide filter choices.  "hardware" is what the instrument is told to
# do, "software" is what the app does to the samples it receives; both are
# reported in /api/state so a panel can show what is actually in force.
FILTERS: dict[str, Any] = {
    "hardware": {
        # Integration time in seconds; 0 (or null) leaves it to the instrument,
        # which picks one that suits the range.  Longer = quieter.
        "aperture_s": 0.0,
        # Zero cancel: the B2900's null function (:CALCulate2:NULL).  ACQuire
        # stores the present reading as the offset and STATe ON subtracts it --
        # it is a captured number, not a continuous correction, so the panel has
        # a "capture" button next to the switch.
        "zero_cancel": False,
        # Analogue low-pass on the *output*: it does not touch the reading, it
        # changes what the DUT is driven with.
        "output_filter": False,
        "output_filter_hz": 1000.0,
        # Mains rejection by integration: a window of a whole mains cycle nulls
        # 50/60 Hz and its harmonics, because the pickup integrates to exactly
        # zero over one period.  `mains_cycles` counts those periods (0 = off);
        # when it is on it *is* the aperture, and the manual value above is
        # remembered but not used.
        "mains_hz": 50.0,
        "mains_cycles": 0,
    },
    "software": {"mode": "none", "window": 5},
}


def bench_aperture_s() -> float:
    """The integration time the bench is actually holding, in seconds.

    A mains rejection of k cycles at f Hz *is* an aperture of k/f; anything that
    asks the bench for its integration time has to go through here, or the two
    settings disagree and the run measures with whichever one it happened to
    read.
    """
    hw = FILTERS["hardware"]
    cycles = int(hw.get("mains_cycles") or 0)
    if cycles > 0:
        hz = float(hw.get("mains_hz") or 50.0)
        return min(2.0, max(8e-6, cycles / hz))
    return float(hw.get("aperture_s") or 0.0)
READ_FILTERS: dict[str, ReadingFilter] = {"A": ReadingFilter(), "B": ReadingFilter()}


def hardware_filters() -> dict:
    """The hardware filter keys, as ``smu.filter_cmds`` wants them."""
    hw = FILTERS["hardware"]
    return {
        "aperture_s": bench_aperture_s() or "auto",
        "zero_cancel": bool(hw.get("zero_cancel", False)),
        "output_filter": bool(hw.get("output_filter", False)),
        "output_filter_hz": hw.get("output_filter_hz") or None,
    }


def reset_read_filters() -> None:
    for flt in READ_FILTERS.values():
        flt.reset()
    for dev in DEVICES.values():
        dev.smu.pinned_samples = 0


def note_pinned_samples() -> None:
    """Say, once per run, how many voltage answers were the range limit.

    The blanking happens where a burst is decoded (smu_core._blank_pinned): the
    measurement range is fixed for an armed acquisition, so a card whose level is
    far below that range can be answered with the range's own full scale for
    every sample -- a flat -2.000000 V on the 2 V range, which would otherwise
    draw a trace and an R = V/I out of nothing.
    """
    for letter, dev in sorted(DEVICES.items()):
        count = getattr(dev.smu, "pinned_samples", 0)
        if not count:
            continue
        limit = getattr(dev.smu, "sense_volt_range", None)
        where = f"the {limit:g} V measurement range" if limit else "the measurement range"
        add_log(letter, f"{count} voltage answers sat on {where}'s own limit and "
                        f"are published as no reading -- the current of those "
                        f"samples is unaffected.  Raise the card's level or set "
                        f"its voltage range to the decade above it", "warn")
        dev.smu.pinned_samples = 0


def _window_stats(part: list[dict]) -> dict:
    """n / mean / min / max of the readings in one window."""
    got = [r["measured"] for r in part if r.get("measured") is not None]
    return {"n": len(got),
            "mean": (sum(got) / len(got)) if got else None,
            "min": min(got) if got else None,
            "max": max(got) if got else None}


def pulse_phase_windows(rows: list[dict], delay_s: float, width_s: float,
                        period_s: float, pre_s: float, post_s: float) -> dict:
    """Cut a trace into the three windows around every pulse edge.

    A row's phase is its distance past the nearest rising edge: pulse *k* rises
    at ``k*period + delay``, so ``phase = t - delay - k*period`` is ``[0,
    period)``.  The pulse is ``[0, width)``, the recovery is ``[width, width +
    post)``, and the pre series is the tail of the cycle -- the ``pre`` ms that
    run up to the next edge, ``phase >= period - pre``.  (Reading it that way is
    what lets one rule serve both a window that starts at the trigger and a
    trace that starts mid-cycle.)
    """
    pre_rows: list[dict] = []
    on_rows: list[dict] = []
    post_rows: list[dict] = []
    if period_s > 0:
        for row in rows:
            # A pulse-tab row carries `t_ms`; a 3-gate row carries `t` in
            # seconds next to the gate level it landed in.
            if row.get("t_ms") is not None:
                t_s = row["t_ms"] / 1000.0
            elif row.get("t") is not None:
                t_s = float(row["t"])
            else:
                continue
            k = math.floor((t_s - delay_s) / period_s)
            phase = t_s - delay_s - k * period_s
            if pre_s > 0 and phase >= period_s - pre_s:
                pre_rows.append(row)
            elif phase < width_s:
                on_rows.append(row)
            elif phase < width_s + post_s:
                post_rows.append(row)
    return {"pre": {**_window_stats(pre_rows), "ms": pre_s * 1e3},
            "pulse": {**_window_stats(on_rows), "ms": width_s * 1e3},
            "post": {**_window_stats(post_rows), "ms": post_s * 1e3}}


def apply_read_filter(letter: str,
                      volts: Optional[float],
                      amps: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    flt = READ_FILTERS.get(str(letter).upper())
    if flt is None:
        return volts, amps
    return flt.apply(volts, amps)


def note_raw_files(scope: str) -> None:
    """Say it once per run: what lands on disk is the instrument's raw answer.

    The digital filter is a viewing aid -- it shapes the readout and the curve,
    never a CSV row -- so the numbers on screen and the numbers in the file
    deliberately differ while it is on.  That is worth one console line, since
    nothing else on screen says which of the two a number is.
    """
    mode = str(FILTERS["software"].get("mode") or "none").lower()
    if mode in ("", "none"):
        return
    window = FILTERS["software"].get("window")
    add_log(None, f"{scope}: the digital filter ({mode}"
                  + (f", window {window}" if window else "")
                  + ") shapes the readout and the plot only -- every CSV row "
                    "keeps the instrument's raw answer", "info")


def filters_public() -> dict:
    hw = FILTERS["hardware"]
    return {"hardware": dict(hw),
            # What the mains setting resolves to, so a panel can show the window
            # the instrument is really integrating over.
            "mains": {"hz": float(hw.get("mains_hz") or 50.0),
                      "cycles": int(hw.get("mains_cycles") or 0),
                      "aperture_s": bench_aperture_s(),
                      "on": int(hw.get("mains_cycles") or 0) > 0},
            "software": dict(FILTERS["software"]),
            # what each card's digital filter is actually doing
            "applied": {letter: flt.describe() for letter, flt in READ_FILTERS.items()}}


# -- AC drive -----------------------------------------------------------------
# The B2900B has no AC source and no AC meter.  What its datasheet calls "DC to
# low-frequency AC" is list/AWG waveform generation plus sampling, so an AC
# drive here is the app stepping the source along a sine, one step per sample:
# the sample clock *is* the waveform clock.  That is what ties the usable
# frequency to the sampling interval (the UI shows the points per cycle).
AC: dict[str, dict[str, Any]] = {
    "A": {"enabled": False, "amplitude": 0.0, "frequency": 1.0},
    "B": {"enabled": False, "amplitude": 0.0, "frequency": 1.0},
}
AC_PHASE: dict[str, float] = {"A": 0.0, "B": 0.0}
AC_LAST: dict[str, Optional[float]] = {"A": None, "B": None}
#: The level the sine last commanded on each card.  A sample taken while the
#: sine is stepping is taken at *that* level, not at the DC level it rides on,
#: so the record can say what the source was actually told to hold.
AC_APPLIED: dict[str, Optional[float]] = {"A": None, "B": None}
AC_MAX_HZ = 10_000.0   # the square-wave AC read reaches 10 kHz


def ac_public() -> dict:
    return {letter: dict(settings) for letter, settings in AC.items()}


def reset_ac(letters: Optional["list[str] | tuple[str, ...]"] = None) -> None:
    """Start a card's sine at zero phase (a run begins at the zero crossing)."""
    for letter in (letters or list(AC)):
        AC_PHASE[letter] = 0.0
        AC_LAST[letter] = None
        AC_APPLIED[letter] = None


def ac_enabled(letters: Optional["list[str] | tuple[str, ...]"] = None) -> bool:
    return any(AC[l]["enabled"] and AC[l]["amplitude"] > 0
               for l in (letters or list(AC)))


def ac_step(dev: "Device", offset: Optional[float] = None,
            source: Optional[str] = None) -> Optional[float]:
    """Advance this card one sample along its sine and program that level.

    Caller holds IO_LOCK.  The phase advances by the *elapsed* time since this
    card's previous sample, not by the nominal interval, so a late sample does
    not slow the waveform down.

    ``offset`` is the DC level the sine rides on.  It defaults to the card's own
    bench setting, but a run that programs the card itself (a 3-gate channel at
    ``chan_level``) must pass its own, or the sine would be added to a level the
    instrument is not holding.
    """
    ac = AC.get(dev.letter)
    if not ac or not ac.get("enabled") or not dev.output:
        return None
    amp = float(ac.get("amplitude") or 0.0)
    hz = float(ac.get("frequency") or 0.0)
    if amp <= 0 or hz <= 0:
        return None
    phase = AC_PHASE.get(dev.letter, 0.0)
    base = float(dev.level if offset is None else offset)
    func = source or dev.source or "VOLT"
    level = base + amp * math.sin(phase)
    limit = smu.MAX_VOLT if func == "VOLT" else smu.MAX_CURR
    level = max(-limit, min(limit, level))
    try:
        dev.smu.set_level(level)
    except smu.SmuError as exc:
        add_log(dev.letter, f"AC step not applied: {exc}", "warn")
        return None
    AC_APPLIED[dev.letter] = level
    now = time.perf_counter()
    last = AC_LAST.get(dev.letter)
    dt = 0.0 if last is None else max(0.0, now - last)
    AC_LAST[dev.letter] = now
    AC_PHASE[dev.letter] = (phase + 2.0 * math.pi * hz * dt) % (2.0 * math.pi)
    return level


class Stats:
    """Running statistics for one device, exposed to the UI readouts."""

    KEYS = ("volts", "amps", "ohms", "watts")

    def __init__(self) -> None:
        self.n = 0
        self._lock = threading.Lock()
        self.acc = {k: {"count": 0, "min": None, "max": None,
                        "mean": None, "m2": 0.0} for k in self.KEYS}

    def add(self, m: dict) -> None:
        with self._lock:
            self.n += 1
            for key in self.KEYS:
                acc = self.acc[key]
                value = m.get(key)
                if value is None:
                    continue
                acc["count"] += 1
                acc["min"] = value if acc["min"] is None else min(acc["min"], value)
                acc["max"] = value if acc["max"] is None else max(acc["max"], value)
                if acc["mean"] is None:
                    acc["mean"] = value
                    acc["m2"] = 0.0
                else:
                    delta = value - acc["mean"]
                    acc["mean"] += delta / acc["count"]
                    acc["m2"] += delta * (value - acc["mean"])

    def reset(self) -> None:
        with self._lock:
            self.n = 0
            for acc in self.acc.values():
                acc.update({"count": 0, "min": None, "max": None,
                            "mean": None, "m2": 0.0})

    def snapshot(self) -> dict:
        with self._lock:
            out: dict[str, Any] = {"n": self.n}
            for key in self.KEYS:
                acc = self.acc[key]
                std = None
                if acc["count"] > 1 and acc["mean"] is not None:
                    std = (max(acc["m2"], 0.0) / (acc["count"] - 1)) ** 0.5
                out[key] = {"min": acc["min"], "max": acc["max"],
                            "mean": acc["mean"], "std": std,
                            "count": acc["count"]}
            return out


# ---------------------------------------------------------------------------
# session recorder -- everything the user measures lands on disk
# ---------------------------------------------------------------------------

class Session:
    """One measurement session: a directory of CSV files plus metadata."""

    MEAS_HEADER = ["timestamp", "iso", "device", "volts", "amps", "ohms", "watts",
                   # what the source was told to hold at that instant (see
                   # Device.commanded): the function, the level in force and the
                   # compliance limit on the other quantity.  Without these a
                   # row is only half a record -- the output, with no input.
                   "src_func", "v_set", "i_set"]
    SWEEP_HEADER = ["run_id", "iso", "index", "device", "source_value",
                    "volts", "amps", "ohms", "watts",
                    "src_func", "v_set", "i_set"]
    #: Rows of gates.csv.  The first group identifies the sample, the second
    #: describes the run that produced it: with two units and three drive modes,
    #: a row is meaningless on its own ("3 V, 1 uA" of *what* setup?), and the
    #: run's parameters only lived in events.log, which no spreadsheet opens.
    #: Everything the run was told is repeated on every row, so one file answers
    #: what was driven, by which unit, with which pulse, at what interval.
    GATE_HEADER = [
        "run_id", "iso", "role", "device", "index",
        "source_value", "volts", "amps", "ohms", "watts", "t_s",
        # the input pair in force at this sample, per unit: what each card's
        # source was told to hold (function is chan_source / gate_source below)
        "chan_v_set", "chan_i_set", "gate_v_set", "gate_i_set",
        # per sample
        "gate_level", "pulse_index", "dt_ms", "measured",
        # which unit did what, and how each was armed
        "chan_smu", "gate_smu", "meas_func", "drive_mode", "read_mode",
        "chan_source", "chan_level", "chan_compliance",
        "gate_source", "gate_compliance", "wire",
        "read_interval_ms", "span_ms", "window_ms", "skew_ms",
        # pulse drive (blank unless drive_mode is pulse)
        "pulse_base", "pulse_peak", "pulse_width_ms", "pulse_period_ms",
        "pulse_delay_ms", "pulse_aperture_ms", "pulse_count",
        # sweep drive (blank unless drive_mode is sweep)
        "sweep_start", "sweep_stop", "sweep_points", "sweep_dwell_ms",
    ]
    #: everything after the per-sample columns is run context, filled the same
    #: way on every row
    GATE_EXTRA = GATE_HEADER[GATE_HEADER.index("gate_level"):]
    PULSE_HEADER = ["run_id", "iso", "device", "index", "source_value",
                    "volts", "amps", "ohms", "watts",
                    # per-sample timing: where in the pulse this reading sits,
                    # and which pulse it belongs to (a waveform run logs many
                    # samples per pulse, so the flat index alone cannot say)
                    "t_ms", "pulse", "sample",
                    "src_func", "v_set", "i_set"]

    def __init__(self, name: str = "") -> None:
        stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
        base = DATA_DIR / "sessions"
        self.id = stamp
        self.dir = base / (f"{stamp}_{_slug(name)}" if name else stamp)
        # two sessions inside the same second must not share a directory
        suffix = 1
        while self.dir.exists():
            suffix += 1
            self.id = f"{stamp}-{suffix}"
            self.dir = base / (f"{stamp}-{suffix}_{_slug(name)}" if name
                               else f"{stamp}-{suffix}")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.name = name
        self.lock = threading.Lock()
        # rows waiting for the next CSV append (see queue_measurement)
        self._pending: list[tuple[str, dict, float, str, Optional[tuple]]] = []
        self._pending_since = time.monotonic()
        self._plock = threading.Lock()
        self.counts = {"measurements": 0, "sweep_points": 0, "pulse_points": 0,
                       "gate_points": 0}
        self.created = now_iso()
        # meta.json is rewritten at most once a second: rewriting it per
        # sample cost more than the measurement itself at 10+ Hz.
        self._meta_saved = 0.0
        self.meas_path = self.dir / "measurements.csv"
        self.sweep_path = self.dir / "sweeps.csv"
        self.pulse_path = self.dir / "pulses.csv"
        self.gate_path = self.dir / "gates.csv"
        self.events_path = self.dir / "events.log"
        for path, header in ((self.meas_path, self.MEAS_HEADER),
                             (self.sweep_path, self.SWEEP_HEADER),
                             (self.pulse_path, self.PULSE_HEADER),
                             (self.gate_path, self.GATE_HEADER)):
            if not path.exists():
                with path.open("w", newline="") as fh:
                    csv.writer(fh).writerow(header)
        _touch(self.events_path)
        self.save_meta()

    # -- writers ---------------------------------------------------------
    def _append(self, path: Path, header: list[str], row: list) -> None:
        with self.lock:
            with path.open("a", newline="") as fh:
                csv.writer(fh).writerow(row)

    @staticmethod
    def _row(ts: float, iso: str) -> list:
        return [f"{ts:.6f}", iso]

    # One file open per this many seconds instead of one per sample: on the
    # Pi's SD card an open/write/close cycle costs ~40 ms, which is 40 % of a
    # 100 ms live interval spent on bookkeeping rather than acquisition.
    FLUSH_S = 0.4

    def queue_measurement(self, device: str, m: dict, ts: float, iso: str,
                          inp: Optional[tuple] = None) -> None:
        """Buffer a live row; the CSV is appended in small batches."""
        rows: list[tuple[str, dict, float, str, Optional[tuple]]] = []
        with self._plock:
            self._pending.append((device, m, ts, iso, inp))
            if (time.monotonic() - self._pending_since >= self.FLUSH_S
                    or len(self._pending) >= 50):
                rows = self._pending[:]
                self._pending.clear()
                self._pending_since = time.monotonic()
        if rows:
            self.add_measurements(rows)

    def flush_measurements(self) -> None:
        """Write whatever is buffered (end of a run, shutdown, export)."""
        with self._plock:
            rows = self._pending[:]
            self._pending.clear()
            self._pending_since = time.monotonic()
        if rows:
            self.add_measurements(rows)

    def add_measurement(self, device: str, m: dict, ts: float, iso: str,
                        inp: Optional[tuple] = None) -> None:
        self.queue_measurement(device, m, ts, iso, inp)

    def add_measurements(self,
                         rows: list[tuple[str, dict, float, str, Optional[tuple]]]) -> None:
        """Append many measurement rows with one file open.

        Fast streaming produces hundreds of samples per burst; opening and
        fsyncing the CSV per sample would dominate the acquisition time.
        """
        if not rows:
            return
        with self.lock:
            with self.meas_path.open("a", newline="") as fh:
                writer = csv.writer(fh)
                for device, m, ts, iso, inp in rows:
                    writer.writerow(self._row(ts, iso)
                                    + [device, _f(m["volts"]), _f(m["amps"]),
                                       _f(m["ohms"]), _f(m["watts"])]
                                    + _input_cells(inp))
            self.counts["measurements"] += len(rows)
        self.maybe_save_meta()

    def add_sweep_point(self, run_id: str, index: int, device: str,
                        x: float, m: dict, iso: str,
                        inp: Optional[tuple] = None) -> None:
        self._append(self.sweep_path, self.SWEEP_HEADER,
                     [run_id, iso, index, device, _f(x), _f(m["volts"]),
                      _f(m["amps"]), _f(m["ohms"]), _f(m["watts"])]
                     + _input_cells(inp))
        with self.lock:
            self.counts["sweep_points"] += 1
        self.maybe_save_meta()

    def add_pulse_point(self, run_id: str, device: str, index: int,
                        x: float, m: dict, iso: str,
                        t_ms: Optional[float] = None,
                        pulse: Optional[int] = None,
                        sample: Optional[int] = None,
                        inp: Optional[tuple] = None) -> None:
        self._append(self.pulse_path, self.PULSE_HEADER,
                     [run_id, iso, device, index, _f(x), _f(m["volts"]),
                      _f(m["amps"]), _f(m["ohms"]), _f(m["watts"]),
                      _f(t_ms), "" if pulse is None else pulse,
                      "" if sample is None else sample]
                     + _input_cells(inp))
        with self.lock:
            self.counts["pulse_points"] += 1
        self.maybe_save_meta()

    def add_gate_point(self, run_id: str, role: str, device: str, index: int,
                       x: float, m: dict, iso: str,
                       t: Optional[float] = None,
                       extra: Optional[dict] = None,
                       inputs: Optional[dict] = None) -> None:
        """One channel sample, with the whole run context repeated on the row.

        ``extra`` carries the per-sample columns (gate level in force, pulse
        number, achieved spacing, the measured variable) and the run's setup;
        anything the run did not use is left empty rather than zero, so a
        non-pulse run cannot be read as a 0 V pulse.  ``inputs`` carries both
        cards' commanded pairs at this sample (chan_v_set/chan_i_set and
        gate_v_set/gate_i_set): the gate unit is never read here, so its
        commanded level is all the record can say about it.
        """
        extra = extra or {}
        inputs = inputs or {}
        row = [run_id, iso, role, device, index, _f(x), _f(m["volts"]),
               _f(m["amps"]), _f(m["ohms"]), _f(m["watts"]),
               "" if t is None else f"{t:.6f}"]
        row += [_cell(inputs.get(key)) for key in
                ("chan_v_set", "chan_i_set", "gate_v_set", "gate_i_set")]
        row += [_cell(extra.get(key)) for key in self.GATE_EXTRA]
        self._append(self.gate_path, self.GATE_HEADER, row)
        with self.lock:
            self.counts["gate_points"] += 1
        self.maybe_save_meta()

    def clear(self) -> None:
        """Empty the data files and counters, keeping the session identity."""
        with self.lock:
            for path, header in ((self.meas_path, self.MEAS_HEADER),
                                 (self.sweep_path, self.SWEEP_HEADER),
                                 (self.pulse_path, self.PULSE_HEADER),
                                 (self.gate_path, self.GATE_HEADER)):
                with path.open("w", newline="") as fh:
                    csv.writer(fh).writerow(header)
            self.counts = {"measurements": 0, "sweep_points": 0,
                           "pulse_points": 0, "gate_points": 0}
        self.event("data cleared")
        self.save_meta()

    def event(self, text: str) -> None:
        with self.lock:
            with self.events_path.open("a") as fh:
                fh.write(f"{now_iso()}  {text}\n")

    # -- metadata --------------------------------------------------------
    def meta(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "dir": str(self.dir),
            "created": self.created,
            "counts": dict(self.counts),
            # What was in force while these rows were taken.  The CSVs keep the
            # instrument's own answer for volts and amps -- the software filter
            # only ever shaped what the screen showed -- so a session can be
            # re-analysed after the fact; the filters are listed because the
            # hardware ones (aperture, auto zero, output low-pass) are part of
            # how the instrument took the sample, not of what the app did to it.
            "filters": {"software": dict(FILTERS["software"]),
                        "hardware": dict(FILTERS["hardware"])},
            # Self-describing: the measured columns are raw, the input columns
            # say what each source was told to hold (function, level, limit).
            "recorded": {"volts": "raw", "amps": "raw",
                         "software_filter": "display only",
                         "input": ["src_func", "v_set", "i_set"]},
            "files": [
                {"name": f.name, "size": f.stat().st_size}
                for f in (self.meas_path, self.sweep_path, self.pulse_path,
                          self.gate_path, self.events_path) if f.exists()
            ],
        }

    def save_meta(self) -> None:
        try:
            (self.dir / "meta.json").write_text(json.dumps(self.meta(), indent=2))
        except OSError:
            pass
        self._meta_saved = time.time()

    def maybe_save_meta(self) -> None:
        """Rewrite meta.json at most once a second.

        meta.json is a listing, not a log: writing it per sample costs more
        than the measurement itself at 10+ Hz on this host.
        """
        if time.time() - self._meta_saved >= 1.0:
            self.save_meta()

    def zip_bytes(self) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for path in (self.meas_path, self.sweep_path, self.pulse_path,
                         self.gate_path, self.events_path,
                         self.dir / "meta.json"):
                if path.exists():
                    zf.write(path, arcname=path.name)
        return buf.getvalue()


def _slug(text: str) -> str:
    keep = "".join(c if (c.isalnum() or c in "-_") else "-" for c in text)
    return keep.strip("-")[:40] or "session"


def _f(value: Optional[float]) -> str:
    return "" if value is None else f"{value:.12g}"


def _input_cells(inp: Optional[tuple]) -> list[str]:
    """The input columns of a row: function, commanded volts, commanded amps.

    ``inp`` is what ``Device.commanded`` returns.  An empty pair (a card with
    its output off) leaves all three empty rather than writing a level that is
    not applied.
    """
    if not inp:
        return ["", "", ""]
    func, volts, amps = inp
    return [str(func or ""), _f(volts), _f(amps)]


def _cell(value: Any) -> str:
    """CSV cell for a mixed value: numbers formatted, strings as they are.

    ``_f`` assumes a float; these columns also carry 'A'/'B', 'pulse', 'VOLT'
    and '4W', and an empty string has to stay empty rather than become '0'.
    """
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return f"{value:.12g}"
    return str(value)


def _touch(path: Path) -> None:
    if not path.exists():
        path.write_text("")


# ---------------------------------------------------------------------------
# websocket fan-out (thread safe: producer threads -> asyncio queues)
# ---------------------------------------------------------------------------

class Hub:
    def __init__(self) -> None:
        self.queues: set[asyncio.Queue] = set()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    def attach(self) -> None:
        self.loop = asyncio.get_running_loop()

    def register(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=2000)
        self.queues.add(q)
        return q

    def unregister(self, q: asyncio.Queue) -> None:
        self.queues.discard(q)

    def publish(self, msg: dict) -> None:
        if not self.queues or self.loop is None:
            return
        try:
            payload = json.dumps(msg, default=str)
        except (TypeError, ValueError):
            return
        for q in list(self.queues):
            try:
                self.loop.call_soon_threadsafe(self._offer, q, payload)
            except RuntimeError:
                pass

    @staticmethod
    def _offer(q: asyncio.Queue, payload: str) -> None:
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            try:
                q.get_nowait()
                q.put_nowait(payload)
            except Exception:
                pass


hub = Hub()


def emit(kind: str, **fields: Any) -> None:
    hub.publish({"type": kind, "time": now_iso(), **fields})


# ---------------------------------------------------------------------------
# console ring buffer
# ---------------------------------------------------------------------------

LOG_RING: deque = deque(maxlen=1500)

# Console lines are batched before they go out: a live stream echoes every
# command it sends, and one websocket frame per line (two hundred a second with
# two units) made the whole UI re-render for each of them.
LOG_PENDING: list[dict] = []
LOG_LOCK = threading.Lock()
LOG_FLUSH_S = 0.1

# Set on the thread that is sampling in the background: its per-sample SCPI
# chatter is not echoed (it is not interactive traffic).  Thread-local, so a
# manual command on another thread still shows up.
ECHO_QUIET = threading.local()
ECHO_SKIPPED = {"n": 0}
# SMU_ECHO_STREAM=1 keeps the live stream's per-sample SCPI in the console;
# off by default because it is hundreds of lines a second.
ECHO_STREAM_DEBUG = bool(os.environ.get("SMU_ECHO_STREAM"))


def echo_quiet(on: bool) -> None:
    ECHO_QUIET.on = on


def add_log(device: Optional[str], text: str, level: str = "info") -> None:
    entry = {"time": now_iso(), "device": device, "text": text, "level": level}
    LOG_RING.append(entry)
    with LOG_LOCK:
        LOG_PENDING.append(entry)
        ready = len(LOG_PENDING) >= 400
    if ready:
        flush_logs()


def flush_logs() -> None:
    """Send the console lines collected since the last flush as one frame."""
    with LOG_LOCK:
        if not LOG_PENDING:
            return
        batch = list(LOG_PENDING)
        LOG_PENDING.clear()
    emit("log", entries=batch)


def _log_flusher() -> None:
    while True:
        time.sleep(LOG_FLUSH_S)
        try:
            flush_logs()
        except Exception:                                # noqa: BLE001
            pass


def log_from_scpi(device: str) -> Callable[[str], None]:
    """Turn smu_core's '> CMD' / '< ANSWER' trace into console entries."""

    def handler(line: str) -> None:
        if getattr(ECHO_QUIET, "on", False) and not ECHO_STREAM_DEBUG:
            # background sampling: counted, not echoed, or the console would
            # drown the UI (see LOG_PENDING)
            ECHO_SKIPPED["n"] += 1
            return
        text = str(line)
        if text.startswith("> "):
            add_log(device, text[2:], "tx")
        elif text.startswith("< "):
            add_log(device, text[2:], "rx")
        else:
            add_log(device, text, "info")

    return handler


# ---------------------------------------------------------------------------
# devices
# ---------------------------------------------------------------------------

class Device:
    def __init__(self, letter: str) -> None:
        self.letter = letter
        self.smu = smu.B2901B(log=log_from_scpi(letter))
        self.address = ""
        self.transport = "socket"
        self.port = smu.DEFAULT_PORT
        self.timeout_ms = 10_000
        self.idn = ""
        self.output = False
        self.last: Optional[dict] = None
        self.stats = Stats()
        # Set when the instrument answered but the answer cannot describe a
        # driven DUT (see Device.record); cleared by the next good pair.
        self.fault: Optional[str] = None
        # Letter of the other card when both report the same serial, i.e. two
        # sessions to one SMU.  Empty when this device is its own instrument.
        self.twin = ""
        # This card's own sourcing setup.  Kept per card so A can source volts
        # while B sources amps; SETTINGS mirrors the most recent apply for the
        # sweep/pulse defaults.  (DEVICES is built before SETTINGS exists, so
        # these start at the same defaults SETTINGS is declared with.)
        self.source = "VOLT"
        self.level = 0.0
        self.compliance = 1e-3
        self.auto_range = True
        # High capacitance mode as the unit reported it (None until a card has
        # been asked).  The mnemonic it answers is kept too: it is discovered by
        # probing, and the panel names the one this firmware took.
        self.hcap: Optional[bool] = None
        self.hcap_command: Optional[str] = None
        # Results of the last self test / self calibration, so the panel still
        # shows them after a tab switch (the run is not cheap to repeat).
        self.self_test: Optional[dict] = None
        self.self_cal: Optional[dict] = None
        # When this card was last programmed.  A sample older than this was
        # taken under the previous setting, so the readout panel can say so
        # instead of passing old numbers off as the new level.
        self.programmed_at: Optional[str] = None

    @property
    def connected(self) -> bool:
        return self.smu.connected

    def snapshot(self) -> dict:
        return {
            "letter": self.letter,
            "connected": self.connected,
            # what this card is programmed to do, independently of the other
            "source": self.source,
            "level": self.level,
            "compliance": self.compliance,
            "auto_range": self.auto_range,
            "address": self.address,
            "transport": self.transport,
            "port": self.port,
            "timeout_ms": self.timeout_ms,
            "idn": self.idn,
            "output": self.output,
            "four_wire": SETTINGS["four_wire"],
            "wire": smu.wire_label(SETTINGS["four_wire"]),
            "last": self.last,
            "stats": self.stats.snapshot(),
            "fault": self.fault,
            "twin": self.twin,
            "hcap": self.hcap,
            "hcap_command": self.hcap_command,
            "self_test": self.self_test,
            "self_cal": self.self_cal,
            # the moment this card was last programmed, so a stale sample can
            # be told apart from a current one
            "programmed_at": self.programmed_at,
        }

    def commanded(self, level: Optional[float] = None,
                  func: Optional[str] = None,
                  limit: Optional[float] = None
                  ) -> tuple[str, Optional[float], Optional[float]]:
        """The input pair this card's source is holding, for the record.

        A SMU channel's input is the function plus two numbers: the level it
        holds and the compliance limit on the other quantity -- a DUT held at
        1 V with a 10 mA limit is driven by both, and a row that carries only
        the measured pair cannot be asked what was applied.  Returns
        ``(function, volts, amps)``: the sourced quantity carries the level in
        force (``level`` when the caller programmed it -- a sweep point, the
        pulse phase at that sample, the sine's instantaneous offset -- else the
        card's own setting), the other carries the limit.

        A card whose output is off holds nothing: its pair is left empty rather
        than naming a level that is not on the terminals.
        """
        fn = str(func or self.source or "VOLT").upper()
        fn = "VOLT" if fn.startswith("V") else "CURR"
        if not self.output:
            return fn, None, None
        held = float(self.level if level is None else level)
        lim = float(self.compliance if limit is None else limit)
        return (fn, held, lim) if fn == "VOLT" else (fn, lim, held)

    def raw_row(self, volts: float, amps: float, readout: dict,
                level: Optional[float] = None,
                func: Optional[str] = None,
                limit: Optional[float] = None) -> tuple[dict, tuple]:
        """The pair that goes to disk, and the input columns that go with it.

        ``readout`` is the (filtered) dict the screen is showing; it is read
        only for the decisions that are about the measurement itself -- whether
        R may be published at all (no excitation, a dead pair) -- never for the
        numbers, which come from the instrument's own answer.
        """
        raw = metrics(volts, amps)
        if readout.get("ohms") is None:
            raw["ohms"] = None
        return raw, self.commanded(level, func, limit)

    def record(self, volts: float, amps: float, ts: float, iso: str,
               persist: bool = True,
               level: Optional[float] = None,
               func: Optional[str] = None,
               limit: Optional[float] = None) -> dict:
        """One sample: the readout (filtered) and the file row (raw).

        The two differ on purpose.  The digital filter shapes what the readout,
        the stats and the plot show, because a settling current is easier to
        watch through a moving average; the CSV keeps the V/I pair the
        instrument answered, unfiltered, together with the input pair that was
        in force at that instant, so the session can be re-analysed without the
        app in the loop.
        """
        # The digital filter sees the pair, not the derived R: what is *shown*
        # carries filtered numbers and an R computed from them, while the fault
        # checks below still look at what the instrument actually answered.
        fv, fa = apply_read_filter(self.letter, volts, amps)
        m = metrics(fv, fa)
        # what this card was told to hold while this sample was taken
        m["src_func"], m["v_set"], m["i_set"] = self.commanded(level, func, limit)
        # Which quantity the source is holding at its compliance, if any: the
        # readout says "1.00 uA limit" rather than leaving the operator to
        # wonder why the programmed level is not the number on screen.
        m["at_limit"] = (smu.limit_state(self.source, self.compliance,
                                         m["volts"], m["amps"],
                                         level=self.level)
                         if self.output else None)
        no_reading = m["volts"] is None and m["amps"] is None and (
            volts is not None or amps is not None)
        if no_reading:
            self.fault = ("The instrument answered with its no-reading sentinel "
                          "(9.91E+37) instead of a measurement - the reading "
                          "buffer was empty for this sample.")
            self.last = {"time": iso, **m}
            return m
        if not self.output:
            # No excitation: the terminals are floating, so whatever volts and
            # amps come back are residual charge and leakage.  Their ratio is
            # not the DUT resistance (it reads TOhm and flips sign), so do not
            # publish one.
            m["ohms"] = None
            self.fault = None
        elif abs(self.level) <= 0:
            # Output on but 0 V / 0 A programmed: the quotient is the noise
            # floor divided by the noise floor, not a resistance.
            m["ohms"] = None
            self.fault = None
        elif self.smu.pair_is_dead(volts, amps):
            # Output on, source engaged, and yet the pair does not describe
            # what the source is doing: an acquisition that came back empty,
            # or one answering a fraction of the level.  Either way there is
            # no V/I pair to divide.
            m["ohms"] = None
            self.fault = ("The SMU's triggered read does not describe its own "
                          "output (0 V / 0 A, or a fraction of the level): the "
                          "numbers are spot measurements taken instead. Check "
                          "the wiring, then re-apply the settings - a "
                          "power-cycle restores triggered pairs.")
        elif self.smu.last_pair_note:
            # The numbers are real, they just do not come from the triggered
            # pair: say why rather than let the operator wonder why the panel
            # sits on one reading.
            self.fault = self.smu.last_pair_note
        elif self.smu.spot_mode:
            # The numbers are real, they just come from two spot measurements
            # instead of one trigger; say so rather than let the user wonder
            # why V and I are ~20 ms apart.
            self.fault = ("This SMU's triggered read is not answering for its "
                          "own output (it returns a fraction of the level, or "
                          "0 V / 0 A after a timed run): V and I are being taken "
                          "as two spot measurements. Power-cycle the instrument "
                          "to get simultaneous pairs back.")
        else:
            self.fault = None
        self.last = {"time": iso, **m}
        self.stats.add(m)
        if persist and SESSION is not None:
            # The row on disk is the instrument's own answer, never the
            # filtered one: the filter is a viewing aid, and a CSV that has
            # been through it can never be recovered.
            raw, inp = self.raw_row(volts, amps, m, level, func, limit)
            SESSION.add_measurement(self.letter, raw, ts, iso, inp=inp)
        return m


DEVICES: dict[str, Device] = {"A": Device("A"), "B": Device("B")}
SETTINGS: dict[str, Any] = {
    "source": "VOLT",
    "level": 0.0,
    "compliance": 1e-3,
    "auto_range": True,
    "four_wire": False,
    "sync_mode": "trigger",
    # Which cards source/measure this session.  Both by default, so the bench
    # behaves as before until someone narrows it; every target resolution goes
    # through targets(), so selecting one unit is enough to leave the other
    # alone -- unselected units are never programmed, energised or measured.
    "targets": ["A", "B"],
}
SESSION: Optional[Session] = None
# Live-measurement pacing out of the box: 100 ms is ten fresh V/I pairs per
# second, quick enough to watch a value settle while every sample is still a
# full-aperture :READ? (the timer-burst path only starts below 20 ms).
DEFAULT_INTERVAL_MS = 100.0
STREAM = {"running": False, "interval_ms": DEFAULT_INTERVAL_MS, "mode": "host",
          "achieved_ms": None, "aperture_ms": None,
          # cards a running job owns; the live readout skips them until it ends
          "busy": []}

# Below this interval a LAN measurement round trip cannot keep up, so the
# stream worker stops pacing on the host and lets the instrument's own timer
# acquire a chunk of samples at the requested spacing.
FAST_INTERVAL_MS = 20.0
FAST_CHUNK_S = 0.25          # how much data one timer burst covers
MIN_FAST_CHUNK = 50          # below this many samples a burst is not worth it
JOB: dict[str, Any] = {"state": "idle"}
# Result of the last automatic setup (probe -> chosen source/level/limit),
# kept so the panel can explain what it picked after a reload.
AUTO: dict[str, Any] = {}
# Last completed run, cached so the front-end can restore the plot after a
# websocket reconnect or page reload without re-running the sweep/pulse.
LAST_RUN: dict[str, Any] = {"sweep": None, "pulse": None, "gate": None}


def settings_public() -> dict:
    """SETTINGS plus the explicit 2W/4W sensing label the UI selects on."""
    out = dict(SETTINGS)
    out["wire"] = smu.wire_label(SETTINGS["four_wire"])
    out["ac"] = ac_public()
    return out


def resolve_wire(wire: Optional[str], four_wire: Optional[bool]) -> Optional[bool]:
    """Turn a request's ``wire``/``four_wire`` into a bool, or None if unset."""
    if wire:
        try:
            return smu.norm_wire(wire)
        except smu.SmuError as exc:
            raise HTTPException(400, str(exc)) from exc
    return four_wire



def selected_letters() -> list[str]:
    """Card letters the operator has switched on, in A,B order."""
    chosen = [l for l in ("A", "B") if l in (SETTINGS.get("targets") or [])]
    return chosen or ["A", "B"]


def targets() -> list[Device]:
    """Connected cards that are also selected for sourcing/measuring."""
    chosen = set(selected_letters())
    return [d for letter, d in DEVICES.items() if d.connected and letter in chosen]


def live_devices() -> list[Device]:
    """Cards the live readout covers: every connected unit.

    Deliberately wider than ``targets()`` -- the selection says which cards a
    *run* may drive, while reading a card is non-invasive, and watching the
    other channel while one unit pulses is the point of a two-card bench.
    """
    return [d for d in DEVICES.values() if d.connected]


def measurable(devs: "list[Device]") -> list[Device]:
    """Cards a sample may be taken from: connected, and with the output ON.

    On this firmware an acquisition switches the source output ON (:INITiate
    alone does it, :READ? and :MEASure do it as part of the reading), so
    sampling a card whose output the operator switched off would energise it
    again -- the instrument then keeps driving while the panel says "output
    off".  With no excitation there is nothing to measure anyway.
    """
    return [d for d in devs if d.connected and d.output]


def busy_letters() -> list[str]:
    """Cards a running job owns; the live readout must not touch these."""
    if JOB.get("state") != "running":
        return []
    return [str(l) for l in (JOB.get("devices") or [])]


def require_targets() -> list[Device]:
    out = targets()
    if out:
        return out
    connected = [l for l, d in DEVICES.items() if d.connected]
    if connected:
        raise HTTPException(
            409, f"None of the selected units is connected "
                 f"(selected: {', '.join(selected_letters())}; "
                 f"connected: {', '.join(connected)})")
    raise HTTPException(409, "No instrument connected")


def require_job_targets() -> list[Device]:
    """Targets for a job that drives both cards.

    One instrument reported by two cards must not be driven twice, so the
    duplicate-instrument check only guards the jobs, not plain settings.
    """
    out = require_targets()
    twins = [d for d in out if d.twin]
    if twins:
        d = twins[0]
        raise HTTPException(
            409, f"{d.letter} and {d.twin} are the same instrument "
                 f"({d.idn}) -- point the second card at a different SMU "
                 f"before running a two-unit job")
    return out


def require_both_units() -> list[Device]:
    """Both connected cards, ignoring the session's SMU selection.

    The 3-gate measurement names its own two cards (gate + channel), so it must
    not be narrowed by a selection made for source/measure or sweep.
    """
    out = [d for d in DEVICES.values() if d.connected]
    twins = [d for d in out if d.twin]
    if twins:
        d = twins[0]
        raise HTTPException(
            409, f"{d.letter} and {d.twin} are the same instrument ({d.idn}) -- "
                 f"point the second card at a different SMU")
    return out


def group_of(devs: list[Device], mode: Optional[str] = None) -> "smu.SyncGroup":
    return smu.SyncGroup([d.smu for d in devs], mode=mode or SETTINGS["sync_mode"],
                         log=lambda s: add_log(None, s, "info"))


def apply_settings(devs: list[Device]) -> None:
    """Program each card from its own source/level/compliance.

    The two cards are independent: one can source volts while the other sources
    amps.  SETTINGS keeps the last setting used, for the sweep/pulse defaults
    and for a freshly connected card.  The bench's instrument filters ride along
    in the same message, so a card is never programmed without them.
    """
    filters = hardware_filters()
    for dev in devs:
        dev.smu.configure(dev.source, dev.level, dev.compliance,
                          auto_range=dev.auto_range,
                          wire=SETTINGS["four_wire"],
                          filters=filters)
        dev.smu.check()


def apply_hardware_filters(devs: "list[Device] | tuple[Device, ...]",
                           with_aperture: bool = True,
                           aperture_s: Optional[float] = None) -> None:
    """Push the bench's instrument filters onto cards that are already set up.

    Caller holds IO_LOCK.  ``with_aperture=False`` is for runs that own their
    integration time (a pulse train's window): the aperture would change what
    the instrument can catch inside a pulse, so those keep their own, while auto
    zero and the output low-pass still apply.  ``aperture_s`` overrides the
    bench's integration time for one run -- a 3-gate run uses the Filtering
    card's setting, shortened when the run's sample spacing is tighter than it.
    """
    flt = dict(hardware_filters())
    if not with_aperture:
        flt.pop("aperture_s", None)
    elif aperture_s is not None:
        flt["aperture_s"] = float(aperture_s)
    for dev in devs:
        if not dev.connected:
            continue
        try:
            dev.smu.set_filters(**flt)
        except smu.SmuError as exc:
            add_log(dev.letter, f"instrument filter not applied: {exc}", "warn")


def all_outputs(devs: list[Device], on: bool) -> None:
    for dev in devs:
        dev.smu.output(on)
        dev.output = on
        emit("device", device=dev.snapshot())


def outputs_off(reason: str) -> None:
    """Switch every output off, without waiting behind a long-running fetch.

    A job's array fetch can hold IO_LOCK for the rest of its burst (the
    instrument answers :FETCh:ARRay? only when the burst is over), so a panic
    that queued behind it would leave the DUT energised until the run ends.
    When the lock is busy the OFF goes out over a second connection instead,
    which the units accept and which needs no lock.
    """
    held = IO_LOCK.acquire(timeout=0.5)
    try:
        for dev in DEVICES.values():
            if not dev.connected:
                continue
            off = None
            if not held:
                off = dev.smu.emergency_output_off()
            if off is None and held:
                try:
                    dev.smu.output(False, verify=False)
                except smu.SmuError:
                    pass
            dev.output = False
            dev.smu.output_on = False
            emit("device", device=dev.snapshot())
    finally:
        if held:
            IO_LOCK.release()
    add_log(None, f"all outputs OFF ({reason})"
                 + ("" if held else " -- sent on a second connection, the "
                                    "run's fetch was holding the session"),
            "info")


def job_public() -> dict:
    return {k: v for k, v in JOB.items() if not k.startswith("_")}


def server_info() -> dict:
    """What the Settings section reports about this backend process.

    `command` is the line a restart runs, so the panel can say what will come
    back instead of only that something will: from a checkout it is
    `python -m server.app <flags>`, and in the frozen desktop build it is the
    executable itself (a python command would not exist on that machine).
    """
    return {
        "started": APP_STARTED,
        "uptime_s": round(time.time() - APP_STARTED, 1),
        "data_dir": str(DATA_DIR),
        "pid": os.getpid(),
        "version": app.version,
        "python": sys.version.split()[0],
        "host": LAUNCH["host"],
        "port": LAUNCH["port"],
        "command": restart_argv(),
        "frozen": bool(getattr(sys, "frozen", False)),
        "session": SESSION.id if SESSION else None,
    }


def build_state() -> dict:
    return {
        "devices": {k: d.snapshot() for k, d in DEVICES.items()},
        "settings": settings_public(),
        "filters": filters_public(),
        "stream": dict(STREAM),
        "job": job_public(),
        "session": SESSION.meta() if SESSION else None,
        "server": server_info(),
        "last_sweep": LAST_RUN["sweep"],
        "last_pulse": LAST_RUN["pulse"],
        "last_gate": LAST_RUN["gate"],
        "auto": AUTO or None,
    }


# ---------------------------------------------------------------------------
# app + models
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(_app: FastAPI):
    global SESSION
    hub.attach()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if SESSION is None:
        SESSION = Session()
    # Build the VISA resource manager now, in the background: probing for a
    # system VISA install costs ~200 ms, and paying it on the first Connect
    # click is what makes the first connection after a restart feel slow.
    threading.Thread(target=smu.resource_manager, daemon=True,
                     name="visa-warmup").start()
    threading.Thread(target=_log_flusher, daemon=True, name="log-flush").start()
    add_log(None, f"server ready -- session {SESSION.id}", "info")
    yield
    stream_worker.stop_now()
    if job_running():
        JOB["_stop"].set()
    outputs_off("server shutdown")
    if SESSION:
        SESSION.event("server stopped")


app = FastAPI(title="Keysight Connect", version="2.0.0", lifespan=lifespan)



class ConnectRequest(BaseModel):
    address: str = ""
    transport: str = "socket"
    port: int = Field(default=smu.DEFAULT_PORT, ge=1, le=65535)
    timeout_ms: int = Field(default=10_000, ge=100, le=120_000)


class OutputRequest(BaseModel):
    on: bool


class HcapRequest(BaseModel):
    # None reads the mode without touching it: the panel asks what the card is
    # in before it offers to change it.
    on: Optional[bool] = None


class ScpiRequest(BaseModel):
    command: str


class HardwareFilterRequest(BaseModel):
    """The instrument's own noise controls (B2900B: aperture, auto zero, output LP)."""

    # Integration time in seconds.  0 hands the choice to the instrument, which
    # picks one that suits the range; the B2900 clamps to 8 us .. 2 s.
    aperture_s: Optional[float] = Field(default=None, ge=0.0, le=2.0)
    #: Mains rejection: whole mains cycles inside the integration window
    #: (0 = off).  k cycles at f Hz is an aperture of k/f seconds.
    mains_hz: Optional[float] = Field(default=None, ge=40.0, le=70.0)
    mains_cycles: Optional[int] = Field(default=None, ge=0, le=20)
    # The B2900's zero cancel is a captured offset (CALCulate2:NULL), not the
    # continuous auto-zero its older siblings have.
    zero_cancel: Optional[bool] = None
    output_filter: Optional[bool] = None
    output_filter_hz: Optional[float] = Field(default=None, gt=0.0, le=31_831.0)


class SoftwareFilterRequest(BaseModel):
    """The app's digital filter: none, moving average, median or EMA."""

    mode: Optional[str] = None                       # none|moving|median|ema
    window: Optional[int] = Field(default=None, ge=1, le=200)


class FiltersRequest(BaseModel):
    hardware: Optional[HardwareFilterRequest] = None
    software: Optional[SoftwareFilterRequest] = None


class AcRequest(BaseModel):
    """A card's AC drive: a sine added to its DC level, stepped per sample."""

    device: Optional[str] = None                 # omitted = every card
    enabled: Optional[bool] = None
    amplitude: Optional[float] = Field(default=None, ge=0.0)   # peak, card units
    frequency: Optional[float] = Field(default=None, gt=0.0, le=10_000.0)


class ScanRequest(BaseModel):
    ip: str
    port: int = smu.DEFAULT_PORT


class TargetsRequest(BaseModel):
    """Which cards this session drives: ["A"], ["B"] or ["A", "B"]."""
    targets: list[str]


class ConfigureRequest(BaseModel):
    # Which card this applies to.  Omitted = every selected card, which is what
    # the old single-form UI did; a letter configures just that card, so A and B
    # can source different functions at different levels.
    device: Optional[str] = None
    source: str = "VOLT"
    level: float = 0.0
    compliance: float = 1e-3
    auto_range: bool = True
    four_wire: Optional[bool] = None
    wire: Optional[str] = None          # "2W" | "4W" (overrides four_wire)
    sync_mode: Optional[str] = None


class StreamRequest(BaseModel):
    # down to 1 ms (and below) the worker switches to hardware-timer bursts
    interval_ms: float = Field(default=DEFAULT_INTERVAL_MS, ge=0.1, le=60_000)
    log_csv: bool = True


class SweepRequest(BaseModel):
    source: str = "VOLT"
    start: float = 0.0
    stop: float = 1.0
    points: int = Field(default=41, ge=2, le=10_000)
    delay_ms: float = Field(default=20.0, ge=0.0, le=60_000)
    compliance: float = 1e-3
    auto_range: bool = True
    output_off: bool = True
    # "forward" = start -> stop, "reverse" = stop -> start,
    # "double" = up then straight back down (2 x points)
    direction: str = "forward"
    four_wire: Optional[bool] = None
    wire: Optional[str] = None          # "2W" | "4W", applies to this run
    sync_mode: Optional[str] = None


class GateRequest(BaseModel):
    """3-gate measurement: one SMU drives the gate, the other measures.

    The driver either runs a hardware-timed pulse train or sits at a constant
    level; the source-measure SMU holds its own bias and takes one point per
    pulse, integrated inside the pulse (or paced by ``interval_ms`` when the
    driver is constant).  With ``read_mode = "continuous"`` the measuring side
    free-runs instead: it is read back to back at ``read_interval_ms`` for as
    long as the gate drive lasts, so the channel response is a time trace
    rather than one point per pulse or per gate step.
    """

    gate: str = "A"                     # which card drives the gate: "A" | "B"
    # the source-measure card: biases the channel and reads it.  When given it
    # wins over ``gate`` -- the other card becomes the driver.
    chan: str = ""
    mode: str = "pulse"                 # "pulse" | "dc" | "sweep"
    # channel readback
    read_mode: str = "gated"            # "gated" | "continuous"
    read_interval_ms: float = Field(default=20.0, gt=0.0, le=60_000)
    # continuous readback: how long to keep looking.  0 = as long as the drive
    span_ms: float = Field(default=0.0, ge=0.0, le=3_600_000)
    # driver
    source: str = "VOLT"
    base: float = 0.0
    peak: float = 1.0
    width_ms: float = Field(default=1.0, gt=0.0, le=10_000)
    period_ms: float = Field(default=10.0, gt=0.0, le=60_000)
    delay_ms: float = Field(default=0.5, ge=0.0, le=60_000)
    #: Named measuring windows around each pulse edge, in ms: the baseline the
    #: pulse is compared against, and the recovery after it.  A trace carries
    #: them; one integrated point per pulse cannot, so a gated read that asks for
    #: either is refused with the readback to switch to.
    pre_ms: float = Field(default=0.0, ge=0.0, le=60_000)
    post_ms: float = Field(default=0.0, ge=0.0, le=60_000)
    aperture_ms: float = Field(default=0.1, gt=0.0, le=10_000)
    compliance: float = 1e-3
    # measuring side
    chan_source: str = "VOLT"
    chan_level: float = 1.0
    chan_compliance: float = 1e-3
    # AC drive on the measuring card.  "sine" is a sine stepped once per read
    # (the original shape); "pulse" is a square wave from the card's own pulse
    # generator, sampled once at the centre of each phase -- instrument-clocked,
    # so its frequency does not depend on how fast the host can poll.  A sine
    # needs a constant gate drive read one point at a time; a square wave also
    # rides a swept gate, one train per step.  The gate driver never carries one:
    # it holds the level this run programs, so asking for AC there is refused.
    chan_ac: Optional[bool] = None
    chan_ac_amplitude: Optional[float] = Field(default=None, ge=0.0)
    chan_ac_frequency: Optional[float] = Field(default=None, gt=0.0)
    chan_ac_mode: str = "sine"         # "sine" | "pulse"
    #: Cycles the channel's square wave runs for: per read block in dc mode,
    #: per gate step in a gate sweep.  Two readings per cycle.
    chan_ac_cycles: int = Field(default=20, ge=1, le=100_000)
    # Accepted only so the refusal can name the card instead of silently
    # dropping a setting: a 3-gate run has no sine on the gate driver.
    gate_ac: Optional[bool] = None
    gate_ac_amplitude: Optional[float] = Field(default=None, ge=0.0)
    gate_ac_frequency: Optional[float] = Field(default=None, gt=0.0, le=1000.0)
    chan_level_mode: str = "level"      # "level" (constant) is the only mode today
    # sweep mode: step the driver's constant level through a range
    start: float = 0.0
    stop: float = 5.0
    points: int = Field(default=11, ge=1, le=10_000)
    dwell_ms: float = Field(default=20.0, ge=0.0, le=60_000)
    # What a sweep steps, which decides which curve comes out:
    #   "gate"    -- the driver ramps the gate, the channel stays at its bias
    #                (a transfer curve: channel response against gate level)
    #   "channel" -- the source-measure card ramps its own level while the
    #                driver holds the gate at ``base`` (an output curve, the
    #                same measurement the I-V sweep tab makes, with a gate bias)
    sweep_target: str = "gate"
    # run
    count: int = Field(default=100, ge=1, le=100_000)
    interval_ms: float = Field(default=100.0, gt=0.0, le=60_000)   # dc pacing
    output_off: bool = True
    four_wire: Optional[bool] = None
    wire: Optional[str] = None


class PulseRequest(BaseModel):
    source: str = "VOLT"
    base: float = 0.0
    peak: float = 1.0
    width_ms: float = Field(default=1.0, gt=0.0, le=10_000)
    period_ms: float = Field(default=10.0, gt=0.0, le=60_000)
    delay_ms: float = Field(default=0.5, ge=0.0, le=60_000)
    aperture_ms: float = Field(default=0.1, gt=0.0, le=10_000)
    compliance: float = 1e-3
    count: int = Field(default=100, ge=1, le=100_000)
    output_off: bool = True
    four_wire: Optional[bool] = None
    wire: Optional[str] = None          # "2W" | "4W", applies to this run
    #: "per_pulse" -- one integration per pulse (the old behaviour);
    #: "waveform"  -- a hard-timed burst inside every pulse, so the response is
    #: a time series of the pulse rather than one number per pulse.
    read_mode: str = "per_pulse"
    #: Waveform capture window, centred on the pulse.  0 = 1.5 x width.
    window_ms: float = Field(default=0.0, ge=0.0, le=60_000)
    #: Explicit pre-pulse and post-pulse **measuring time**, in ms.  The burst
    #: starts at the transient trigger, so the pre-pulse series is realised by
    #: delaying the pulse by `pre_ms`; the window then covers pre + width + post.
    #: With either > 0 the operator is naming the three windows rather than a
    #: total, and `delay_ms` is taken as `pre_ms`.
    pre_ms: float = Field(default=0.0, ge=0.0, le=60_000)
    post_ms: float = Field(default=0.0, ge=0.0, le=60_000)
    #: Spacing of the samples inside that window (20 us floor on this firmware).
    interval_ms: float = Field(default=0.02, gt=0.0, le=60_000)
    #: Alternate the drive's polarity pulse by pulse: +peak, -peak, +peak ...
    #: A biphasic train.  The instrument's own pulse shape cannot do this (one
    #: programmed peak), so the train is armed one pulse at a time with the
    #: triggered level flipped between arms -- the same host pacing a waveform
    #: read uses, and it is reported the same way.
    alternate: bool = False


# ---------------------------------------------------------------------------
# websocket endpoint
# ---------------------------------------------------------------------------

@app.websocket("/ws")
async def ws_endpoint(websocket: WebSocket) -> None:
    await websocket.accept()
    queue = hub.register()
    try:
        await websocket.send_text(
            json.dumps({"type": "hello", "state": build_state()}, default=str))
        while True:
            payload = await queue.get()
            await websocket.send_text(payload)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.unregister(queue)


# ---------------------------------------------------------------------------
# state / devices
# ---------------------------------------------------------------------------

@app.get("/api/state")
def get_state() -> dict:
    return build_state()


@app.get("/api/filters")
def get_filters() -> dict:
    """Both filter blocks as they stand, plus what each card's digital filter is doing."""
    return filters_public()


@app.post("/api/filters")
def set_filters(req: FiltersRequest) -> dict:
    """Set the instrument filters and/or the digital filter.

    The instrument side is refused while a run owns the cards: the aperture is
    part of a pulse/gate run's timing, and reprogramming a card mid-sweep would
    change the measurement under the operator's feet.  The digital filter is
    safe at any time -- it only changes what the app does to the samples it is
    already receiving -- and its history is cleared when the mode or the window
    changes so the trace does not carry the old shape for N samples.
    """
    notes: list[str] = []
    if req.hardware is not None:
        if job_running():
            raise HTTPException(409, "a run owns the instruments: stop it before "
                                     "changing the instrument filters")
        hw = FILTERS["hardware"]
        h = req.hardware
        if h.aperture_s is not None:
            hw["aperture_s"] = float(h.aperture_s)
        if h.mains_hz is not None:
            hw["mains_hz"] = float(h.mains_hz)
        if h.mains_cycles is not None:
            hw["mains_cycles"] = int(h.mains_cycles)
        if h.zero_cancel is not None:
            hw["zero_cancel"] = bool(h.zero_cancel)
        if h.output_filter is not None:
            hw["output_filter"] = bool(h.output_filter)
        if h.output_filter_hz is not None:
            hw["output_filter_hz"] = float(h.output_filter_hz)
        with IO_LOCK:
            apply_hardware_filters(list(DEVICES.values()))
        if int(hw.get("mains_cycles") or 0) > 0:
            notes.append(
                f"mains rejection: {int(hw['mains_cycles'])} cycle(s) of "
                f"{hw['mains_hz']:g} Hz -- integration "
                f"{bench_aperture_s() * 1e3:g} ms")
        notes.append(
            "instrument: aperture "
            + (f"{bench_aperture_s() * 1e3:g} ms" if bench_aperture_s() else "auto")
            + f", zero cancel {'on' if hw['zero_cancel'] else 'off'}"
            + f", output filter {'on' if hw['output_filter'] else 'off'}"
            + (f" at {hw['output_filter_hz']:g} Hz" if hw["output_filter"] else ""))

    if req.software is not None:
        sw = FILTERS["software"]
        mode = (req.software.mode or sw["mode"]).strip().lower()
        window = int(req.software.window or sw["window"])
        try:
            for flt in READ_FILTERS.values():
                flt.configure(mode, window)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        sw["mode"] = mode
        sw["window"] = window
        notes.append(f"software: {mode} of {window}" if mode != "none"
                     else "software: off")

    for note in notes:
        add_log(None, f"filter changed -- {note}", "info")
    emit("filters", filters=filters_public())
    emit("settings", settings=settings_public())
    return filters_public()


@app.get("/api/ac")
def get_ac() -> dict:
    """Each card's AC drive setting."""
    return ac_public()


@app.post("/api/ac")
def set_ac(req: AcRequest) -> dict:
    """Set a card's AC drive: amplitude and frequency of the sine it steps.

    The instrument has no AC source, so "AC" here means the app stepping the
    source along a sine, one step per sample.  Nothing is refused while a run
    is in progress -- the setting only takes effect on the next sample the card
    takes -- but the 3-gate run validates up front that its mode can read one
    point at a time (see start_gate).
    """
    letters = [req.device.strip().upper()] if req.device else list(AC)
    for letter in letters:
        if letter not in AC:
            raise HTTPException(400, f"Unknown unit {letter!r}; use A or B")
    # validate the whole request before touching anything, so a bad value on
    # the second card cannot leave the first one changed
    for letter in letters:
        amplitude = (AC[letter]["amplitude"] if req.amplitude is None
                     else float(req.amplitude))
        enabled = AC[letter]["enabled"] if req.enabled is None else bool(req.enabled)
        if enabled and amplitude <= 0:
            raise HTTPException(
                400, f"an AC drive on {letter} needs an amplitude above zero")
    was_on = ac_enabled(letters)
    for letter in letters:
        ac = AC[letter]
        if req.amplitude is not None:
            ac["amplitude"] = float(req.amplitude)
        if req.frequency is not None:
            ac["frequency"] = float(req.frequency)
        if req.enabled is not None:
            ac["enabled"] = bool(req.enabled)
    reset_ac(letters)
    if ac_enabled(letters) != was_on and STREAM["running"]:
        # host pacing and timer bursts are chosen when a stream starts, and
        # only the host-paced path can step a level between samples
        stream_worker.start(STREAM["interval_ms"])
    # A card whose sine just stopped is sitting on the last point it stepped to,
    # not on its DC level: put it back and read it, so the panel's "programmed"
    # number is the one the terminals hold.  (While a stream is still stepping
    # other cards this is one write under the same lock as a sample.)
    idle = [DEVICES[l] for l in letters
            if l in DEVICES and DEVICES[l].connected
            and not (AC[l]["enabled"] and float(AC[l]["amplitude"] or 0.0) > 0.0)]
    if idle:
        with IO_LOCK:
            back = restore_levels(idle)
        if back:
            refresh_readings([d for d in idle if d.letter in back], step_ac=False)
            add_log(None, "AC off -- " + ", ".join(back) +
                    " back on the programmed level", "info")
    for letter in letters:
        ac = AC[letter]
        add_log(letter, "AC drive " + (
            f"on · {ac['amplitude']:g} pk at {ac['frequency']:g} Hz "
            f"(sine stepped once per sample)" if ac["enabled"] else "off"), "info")
    emit("settings", settings=settings_public())
    return ac_public()


@app.post("/api/filters/zero")
def capture_zero() -> dict:
    """Capture the present reading as the instrument's null offset.

    Run it with the DUT at zero (output off, or a 0 V / 0 A level): what is
    captured then is the front-end offset, not the device.  The B2900's null
    subtracts a stored number -- there is no continuous auto-zero on this model.
    """
    devs = [d for d in DEVICES.values() if d.connected]
    if not devs:
        raise HTTPException(409, "No instrument connected")
    if job_running():
        raise HTTPException(409, "a run owns the instruments: stop it first")
    done: list[str] = []
    with IO_LOCK:
        for dev in devs:
            try:
                dev.smu.capture_zero(enable=True)
                done.append(dev.letter)
            except smu.SmuError as exc:
                add_log(dev.letter, f"zero capture failed: {exc}", "err")
    if not done:
        raise HTTPException(400, "the instrument refused the zero capture")
    FILTERS["hardware"]["zero_cancel"] = True
    add_log(None, "zero cancel captured on " + ", ".join(done)
                 + " (the present reading is now the offset)", "info")
    emit("settings", settings=settings_public())
    return filters_public()


@app.post("/api/filters/reset")
def reset_filters() -> dict:
    """Forget the digital filter's history (a new run should not inherit it)."""
    reset_read_filters()
    add_log(None, "digital filter history cleared", "info")
    emit("filters", filters=filters_public())
    return filters_public()


@app.post("/api/devices/{letter}/connect")
def connect_device(letter: str, req: ConnectRequest) -> dict:
    dev = DEVICES.get(letter.upper())
    if dev is None:
        raise HTTPException(404, f"Unknown device {letter}")
    with IO_LOCK:
        try:
            address = smu.build_address(req.address, req.port, req.transport)
            dev.smu.open(address, timeout_ms=req.timeout_ms)
        except smu.SmuError as exc:
            add_log(letter, str(exc), "err")
            raise HTTPException(400, str(exc)) from exc
        dev.address = req.address
        dev.transport = req.transport
        dev.port = req.port
        dev.timeout_ms = req.timeout_ms
        dev.idn = dev.smu.idn
        dev.output = False
        dev.last = None
        dev.stats.reset()
        # The card keeps its own source, level and limit: two cards are two
        # independent sources, so connecting B must not adopt whatever A was
        # last programmed to (SETTINGS holds that "last used" pair only as the
        # default for a new sweep or pulse).  A card that was disconnected and
        # comes back on the same session returns to its own setting.
        # A card arriving on a different instrument breaks whatever pairing
        # existed a moment ago.  Without dropping the back-reference the pair
        # stays "twins" for the rest of the session -- B moves to its own SMU
        # and the 3-gate still refuses to run -- so clear it first and let the
        # serial comparison below decide again.
        for other in DEVICES.values():
            if other is not dev and other.twin == dev.letter:
                other.twin = ""
                emit("device", device=other.snapshot())
        # Two cards pointing at one SMU is the "only one of them is identified"
        # trap: both sessions answer, both report the same serial, and the bench
        # looks half-connected.  Serial numbers are unique per instrument, so a
        # match is proof, not a guess.
        twin = next((other for other in DEVICES.values()
                     if other is not dev and other.connected
                     and other.idn and other.idn == dev.idn), None)
        dev.twin = twin.letter if twin else ""
        if twin is not None:
            twin.twin = dev.letter
            emit("device", device=twin.snapshot())
            add_log(letter, f"{letter} and {twin.letter} are the SAME instrument "
                            f"({dev.idn.rsplit(',', 2)[-2] if ',' in dev.idn else dev.idn}) "
                            f"-- check the address/port on each card", "err")
        # bring a freshly connected unit onto its own stored setup, filters
        # included: a card is never in the app while its filtering is a guess
        try:
            dev.smu.configure(dev.source, dev.level, dev.compliance,
                              auto_range=dev.auto_range,
                              wire=SETTINGS["four_wire"],
                              filters=hardware_filters())
        except smu.SmuError as exc:
            add_log(letter, f"settings not applied: {exc}", "err")
    add_log(letter, f"connected to {dev.idn}", "info")
    if SESSION:
        SESSION.event(f"connect {letter} {dev.idn} @ {dev.address}")
    snap = dev.snapshot()
    emit("device", device=snap)
    return snap


@app.post("/api/devices/{letter}/disconnect")
def disconnect_device(letter: str) -> dict:
    dev = DEVICES.get(letter.upper())
    if dev is None:
        raise HTTPException(404, f"Unknown device {letter}")
    with IO_LOCK:
        dev.smu.safe_shutdown()
        dev.output = False
        dev.idn = ""
        dev.last = None
        dev.twin = ""
        # the other card is no longer a duplicate of anything
        for other in DEVICES.values():
            if other.twin == dev.letter:
                other.twin = ""
                emit("device", device=other.snapshot())
    if SESSION:
        SESSION.event(f"disconnect {letter}")
    snap = dev.snapshot()
    emit("device", device=snap)
    return snap


@app.post("/api/devices/{letter}/output")
def set_output(letter: str, req: OutputRequest) -> dict:
    dev = DEVICES.get(letter.upper())
    if dev is None or not dev.connected:
        raise HTTPException(409, "Device not connected")
    if req.on:
        with IO_LOCK:
            try:
                state = dev.smu.output(True)
            except smu.SmuError as exc:
                raise HTTPException(400, str(exc)) from exc
            dev.output = state
    else:
        # An OFF must never queue behind a run's array fetch, which holds the
        # session socket until its burst is over: try the lock, and fall back to
        # a second connection (the units accept one) so the card goes dead now.
        if IO_LOCK.acquire(timeout=0.5):
            try:
                state = dev.smu.output(False)
            except smu.SmuError as exc:
                raise HTTPException(400, str(exc)) from exc
            finally:
                IO_LOCK.release()
        else:
            state = dev.smu.emergency_output_off()
            if state is None:
                raise HTTPException(
                    409, f"{letter}'s session is busy with a running measurement "
                         f"and it did not accept an OFF on a second connection "
                         f"-- stop the run first")
        dev.output = state
        dev.smu.output_on = state
    add_log(letter, f"output {'ON' if state else 'OFF'}", "info")
    # Energising is the moment the programmed level starts to mean something,
    # so take the pair the panel has been waiting for.  Without this the
    # readouts keep showing the numbers from before Apply until someone presses
    # "Measure once" -- which reads as "my setting was ignored".
    if state:
        refresh_readings([dev])
    snap = dev.snapshot()
    emit("device", device=snap)
    return snap


@app.post("/api/devices/{letter}/reboot")
def reboot_device(letter: str) -> dict:
    """Restart one unit from a clean slate.

    A B2900B cannot be power-cycled over the link: the B2900B/BL command set
    has no restart command (``:SYSTem:REBoot`` belongs to other Keysight
    families; the B2900 SYSTem subsystem stops at PRESet/SET/TIME/VERSion).
    So a "reboot" here is the strongest thing the socket allows, and the one
    the bench actually needs when a unit has wedged: output off, ``*RST`` back
    to the power-on state, the session dropped and opened again, and the card's
    own source/level/compliance/wire/filters re-applied.  It is not a
    power-cycle -- a unit that is truly hung still needs the mains switch.
    """
    dev = DEVICES.get(letter.upper())
    if dev is None:
        raise HTTPException(404, f"Unknown device {letter}")
    if not dev.connected:
        raise HTTPException(409, f"Unit {dev.letter} is not connected")
    if job_running() and dev.letter in busy_letters():
        raise HTTPException(
            409, f"a {JOB.get('kind')} run owns {dev.letter} -- stop it first")
    if STREAM["running"]:
        # The live readout polls this same socket: it has to be down before the
        # session is pulled out from under it.
        stream_worker.stop_now()
        add_log(None, "live stream stopped for the reboot", "info")
    applied = True
    with IO_LOCK:
        try:
            info = dev.smu.reboot()
        except smu.SmuError as exc:
            # The session is gone; say so rather than keep showing the old IDN
            # and an output state that nothing is holding.
            dev.output = False
            dev.idn = ""
            dev.last = None
            dev.fault = str(exc)
            add_log(dev.letter, f"reboot failed: {exc}", "err")
            if SESSION:
                SESSION.event(f"reboot {dev.letter} failed: {exc}")
            emit("device", device=dev.snapshot())
            raise HTTPException(400, str(exc)) from exc
        dev.idn = info["idn"]
        dev.output = False                  # *RST leaves the source off
        dev.smu.output_on = False
        dev.last = None
        dev.fault = None
        # The digital filter's history was measured by the old session; a first
        # sample after a restart must not be smoothed with it.
        READ_FILTERS[dev.letter].reset()
        try:
            dev.smu.configure(dev.source, dev.level, dev.compliance,
                              auto_range=dev.auto_range,
                              wire=SETTINGS["four_wire"],
                              filters=hardware_filters())
            dev.smu.check()
        except smu.SmuError as exc:
            applied = False
            add_log(dev.letter, f"settings not re-applied after the reboot: {exc}",
                    "err")
    dev.programmed_at = now_iso()
    add_log(dev.letter, "rebooted: output off, *RST, fresh session in "
                        f"{info['elapsed_ms']:.0f} ms"
                        + (", settings re-applied" if applied
                           else ", settings NOT re-applied"), "info")
    if SESSION:
        SESSION.event(f"reboot {dev.letter} {dev.idn} @ {dev.address}")
    snap = dev.snapshot()
    emit("device", device=snap)
    return snap


# ---------------------------------------------------------------------------
# instrument settings: high capacitance mode, self test, self calibration
# ---------------------------------------------------------------------------

def _maintenance_guard(letter: str) -> "Device":
    """The preamble the Settings section's instrument buttons all share.

    Not connected is a 409, and so is a run that owns the card.  A live readout
    is stopped instead: these commands take the socket for themselves (a self
    test answers when it is done, minutes later), and the stream polls that same
    socket.  Nothing is switched off here -- each endpoint does that itself, so
    a refused request changes nothing.
    """
    dev = DEVICES.get(letter.upper())
    if dev is None:
        raise HTTPException(404, f"Unknown device {letter}")
    if not dev.connected:
        raise HTTPException(409, f"Unit {dev.letter} is not connected")
    if job_running() and dev.letter in busy_letters():
        raise HTTPException(
            409, f"a {JOB.get('kind')} run owns {dev.letter} -- stop it first")
    if STREAM["running"]:
        stream_worker.stop_now()
        add_log(None, "live stream stopped for an instrument check", "info")
    return dev


def _reapply_settings(dev: "Device") -> bool:
    """Put this card's own setup back after a check that may have reset it.

    The output stays off: re-applying programs the level, it does not energise
    the DUT.  A card that refuses is reported and left alone rather than failing
    the whole request -- the check itself already answered.
    """
    try:
        dev.smu.configure(dev.source, dev.level, dev.compliance,
                          auto_range=dev.auto_range,
                          wire=SETTINGS["four_wire"],
                          filters=hardware_filters())
        dev.smu.check()
        return True
    except smu.SmuError as exc:
        add_log(dev.letter, f"settings not re-applied after the check: {exc}", "err")
        return False


@app.post("/api/devices/{letter}/hcap")
def set_high_capacitance(letter: str, req: HcapRequest) -> dict:
    """Read or set high capacitance mode on one card.

    A *measurement* setting, not a bench one: it lets a large capacitive load be
    measured without the SMU oscillating into it.  Which SCPI mnemonic this
    firmware answers is discovered by probing (smu_core.HCAP_QUERIES) and
    reported back, so a unit without the feature says so instead of the panel
    showing a switch that does nothing.
    """
    dev = _maintenance_guard(letter)
    with IO_LOCK:
        try:
            result = dev.smu.high_capacitance(req.on)
        except smu.SmuError as exc:
            add_log(dev.letter, f"high capacitance mode: {exc}", "err")
            raise HTTPException(400, str(exc)) from exc
    dev.hcap = result["on"]
    dev.hcap_command = result["command"]
    if req.on is not None:
        if not result["supported"]:
            # Set on a unit that does not answer any known mnemonic: say so
            # rather than let the toggle snap back with no explanation.
            raise HTTPException(
                409, "this firmware does not answer a high capacitance command "
                     "(:SENS:CURR:HCAP / :SYST:HCMODE) -- set it on the unit's "
                     "front panel; the mode is a measurement setting, not one "
                     "this app can reach on every B2900B build")
        add_log(dev.letter, "high capacitance mode " +
                ("ON" if req.on else "OFF") + f" ({result['command']})", "info")
        if SESSION:
            SESSION.event(f"high capacitance mode {dev.letter} "
                          f"{'ON' if req.on else 'OFF'}")
    snap = dev.snapshot()
    emit("device", device=snap)
    return {"device": snap, **result}


def _run_instrument_check(dev: "Device", which: str) -> dict:
    """Shared body of the self test and the self calibration.

    Output off first -- a check is not run into a driven DUT -- and left off
    afterwards: an instrument check must never leave the bench energised.  The
    card's own settings are then put back, because a calibration is entitled to
    reset what it likes.
    """
    started = time.perf_counter()
    with IO_LOCK:
        try:
            if dev.output:
                dev.smu.output(False)
                dev.output = False
                dev.smu.output_on = False
                add_log(dev.letter, f"output off for the {which}", "info")
            result = (dev.smu.self_test() if which == "self test"
                      else dev.smu.self_calibrate())
        except smu.SmuError as exc:
            add_log(dev.letter, f"{which} failed to run: {exc}", "err")
            if SESSION:
                SESSION.event(f"{which} {dev.letter} failed: {exc}")
            raise HTTPException(400, str(exc)) from exc
        re_applied = _reapply_settings(dev)
    result["reapplied"] = re_applied
    result["total_s"] = round(time.perf_counter() - started, 2)
    if which == "self test":
        dev.self_test = result
    else:
        dev.self_cal = result
    verdict = "PASS" if result["pass"] else f"FAIL (code {result['code']})"
    add_log(dev.letter, f"{which}: {verdict} in {result['seconds']:.1f} s",
            "info" if result["pass"] else "err")
    if SESSION:
        SESSION.event(f"{which} {dev.letter} {verdict} "
                      f"{result['command']} in {result['seconds']:.1f} s")
    snap = dev.snapshot()
    emit("device", device=snap)
    return {"device": snap, **result}


@app.post("/api/devices/{letter}/self-test")
def run_self_test(letter: str) -> dict:
    """Run the unit's own self test (``*TST?``) and report its result code."""
    return _run_instrument_check(_maintenance_guard(letter), "self test")


@app.post("/api/devices/{letter}/self-cal")
def run_self_cal(letter: str) -> dict:
    """Run the unit's self calibration (``*CAL?``) -- tens of seconds, output off."""
    return _run_instrument_check(_maintenance_guard(letter), "self calibration")


@app.post("/api/outputs")
def set_all_outputs(req: OutputRequest) -> dict:
    devs = require_targets()
    with IO_LOCK:
        all_outputs(devs, req.on)
    add_log(None, f"outputs {'ON' if req.on else 'OFF'}", "info")
    if req.on:
        refresh_readings(devs)
    return build_state()


@app.post("/api/devices/{letter}/scpi")
def send_scpi(letter: str, req: ScpiRequest) -> dict:
    dev = DEVICES.get(letter.upper())
    if dev is None or not dev.connected:
        raise HTTPException(409, "Device not connected")
    cmd = req.command.strip()
    if not cmd:
        raise HTTPException(400, "Empty command")
    with IO_LOCK:
        try:
            answer = dev.smu.query(cmd) if cmd.endswith("?") else (
                dev.smu.write(cmd) or "")
            if not cmd.endswith("?"):
                # anything typed here can reprogram the sense element list
                dev.smu.invalidate_format()
            errors = dev.smu.errors()
        except smu.SmuError as exc:
            raise HTTPException(400, str(exc)) from exc
        if re.search(r"^:?OUTP", cmd, re.IGNORECASE):
            try:
                dev.output = dev.smu.output_state()
                # Keep the driver's own flag in step: it decides whether a
                # sample may be taken at all (an acquisition energises the
                # source on this firmware).
                dev.smu.output_on = dev.output
            except smu.SmuError:
                pass
    return {"response": answer, "errors": errors,
            "device": dev.snapshot()}


@app.post("/api/scan")
def scan(req: ScanRequest) -> dict:
    try:
        found = smu.scan_lan(req.ip, req.port,
                             log=lambda s: add_log(None, s, "info"))
    except smu.SmuError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"found": found}


# ---------------------------------------------------------------------------
# configure / measure / stream
# ---------------------------------------------------------------------------

@app.post("/api/targets")
def set_targets(req: TargetsRequest) -> dict:
    """Narrow (or widen) which SMUs this session sources and measures with.

    Deliberately does not touch the instruments: selecting a unit must not
    reprogram the one being deselected, and a deselected unit's output is left
    exactly as it was -- use its own OUT button (or Panic) to switch that off.
    """
    letters: list[str] = []
    for raw in req.targets:
        letter = str(raw).strip().upper()
        if letter not in DEVICES:
            raise HTTPException(400, f"Unknown unit {raw!r}; use A or B")
        if letter not in letters:
            letters.append(letter)
    if not letters:
        raise HTTPException(400, "Select at least one unit")
    connected = [l for l, d in DEVICES.items() if d.connected]
    if connected and not any(l in connected for l in letters):
        raise HTTPException(
            409, f"None of the selected units is connected "
                 f"(selected: {', '.join(letters)}; connected: {', '.join(connected)})")
    SETTINGS["targets"] = [l for l in ("A", "B") if l in letters]
    add_log(None, f"targets -> {''.join(SETTINGS['targets'])}", "info")
    emit("settings", settings=settings_public())
    return build_state()


@app.post("/api/configure")
def configure(req: ConfigureRequest) -> dict:
    if req.device:
        letter = req.device.strip().upper()
        if letter not in DEVICES:
            raise HTTPException(400, f"Unknown unit {req.device!r}; use A or B")
        dev = DEVICES[letter]
        if not dev.connected:
            raise HTTPException(409, f"Unit {letter} is not connected")
        if letter not in selected_letters():
            raise HTTPException(
                409, f"Unit {letter} is not selected -- switch it on in the SMU "
                     f"selector first (selected: {', '.join(selected_letters())})")
        devs = [dev]
    else:
        devs = require_targets()
    wire = resolve_wire(req.wire, req.four_wire)
    SETTINGS.update({
        "source": req.source, "level": req.level,
        "compliance": req.compliance, "auto_range": req.auto_range,
    })
    for dev in devs:
        dev.source = req.source
        dev.level = req.level
        dev.compliance = req.compliance
        dev.auto_range = req.auto_range
    if wire is not None:
        SETTINGS["four_wire"] = wire
    if req.sync_mode:
        if req.sync_mode not in smu.SyncGroup.MODES:
            raise HTTPException(400, f"Unknown sync mode {req.sync_mode}")
        SETTINGS["sync_mode"] = req.sync_mode
    with IO_LOCK:
        try:
            apply_settings(devs)
        except smu.SmuError as exc:
            # surface the wiring that is actually in effect, not the request
            try:
                SETTINGS["four_wire"] = (devs[0].smu.wire_state() == "4W")
            except smu.SmuError:
                pass
            emit("settings", settings=settings_public())
            raise HTTPException(400, str(exc)) from exc
    add_log(None, "configured " + ", ".join(
        f"{d.letter}: {d.source} {d.level:g} limit {d.compliance:g}" for d in devs)
        + f" ({SETTINGS['four_wire'] and '4-wire' or '2-wire'})", "info")
    for dev in devs:
        dev.programmed_at = now_iso()
    emit("settings", settings=settings_public())
    refresh_readings(devs)
    return build_state()


@app.post("/api/auto-setup")
def auto_setup() -> dict:
    """Probe the DUT and choose the measuring parameters for it.

    The probe is bounded: a current source stepped 10 uA -> 10 mA against a
    2 V compliance, stopping as soon as the DUT drops 100 mV, so the worst
    case on the bench is 20 mW.  The chosen setting aims for ~1 V across the
    part with a limit at least twice that drop -- a limit the DUT sits on is
    what turns every reading into a compliance measurement.  The output state
    is restored, so an idle instrument stays idle.
    """
    devs = require_targets()
    if JOB.get("state") == "running":
        raise HTTPException(409, "A sweep or pulse run is in progress")

    with IO_LOCK:
        try:
            was_on = any(d.output for d in devs)
            if not was_on:
                all_outputs(devs, False)
            probe = devs[0].smu.probe_resistance()
            plan = devs[0].smu.plan_for(probe["ohms"])
            notes = [plan["note"]] if plan.get("note") else []
            if not SETTINGS["four_wire"] and plan.get("ohms") and plan["ohms"] < 100:
                notes.append("under 100 ohm: 4-wire sensing would cancel the leads")
            SETTINGS.update(source=plan["source"], level=plan["level"],
                            compliance=plan["compliance"])
            for dev in devs:
                dev.source = plan["source"]
                dev.level = plan["level"]
                dev.compliance = plan["compliance"]
            apply_settings(devs)
            all_outputs(devs, was_on)
            for dev in devs:
                dev.output = was_on
        except smu.SmuError as exc:
            raise HTTPException(400, str(exc)) from exc

    AUTO.clear()
    AUTO.update({
        "at": now_iso(),
        "ohms": plan.get("ohms"),
        "source": plan["source"],
        "level": plan["level"],
        "compliance": plan["compliance"],
        "note": "; ".join(n for n in notes if n),
        "trace": probe["trace"],
        "output_on": was_on,
    })
    r = plan.get("ohms")
    add_log(None, "auto setup: "
                 + (f"{r:,.3f} ohm -> " if isinstance(r, (int, float)) else "no resistance -> ")
                 + f"source {plan['source']} {plan['level']:g}, "
                   f"limit {plan['compliance']:g}"
                 + (f" ({AUTO['note']})" if AUTO["note"] else ""),
            "info")
    for dev in devs:
        dev.programmed_at = now_iso()
    emit("settings", settings=settings_public())
    refresh_readings(devs)
    return build_state()


def measure_once_dict(devs: list[Device], step_ac: bool = True,
                       probe: bool = True) -> tuple[list[dict], float]:
    """One V/I pair per device, BUS-synchronised when two are connected.

    With an AC drive on, this is also the waveform clock: each card is stepped
    one point along its sine before it is read, so the samples trace the
    waveform at whatever rate the caller samples (the UI's interval).
    ``step_ac=False`` is for reading a card that has just been put back on its
    DC level: stepping there would move the source off the level the read is
    meant to answer.  ``probe=False`` is for a live stream: a card whose
    triggered read has gone blind must not have its acquisition re-armed
    between samples, because the sample that follows a re-arm is a transient
    (see ``read_pair``) and lands in the trace as a spike.
    """
    ts = time.time()
    iso = now_iso()
    # The level the sine just programmed on each card, so the record says what
    # the source was holding for this sample rather than the DC level under it.
    applied: dict[str, Optional[float]] = {}
    if step_ac:
        applied = {d.letter: ac_step(d) for d in devs}
    if len(devs) == 1:
        d = devs[0]
        v, i = d.smu.measure_both(probe=probe)
        return [d.record(v, i, ts, iso, level=applied.get(d.letter))], 0.0
    group = group_of(devs)
    pairs, skew = group.measure_both_synced(probe=probe)
    out = [d.record(v, i, ts, iso, level=applied.get(d.letter))
           for d, (v, i) in zip(devs, pairs)]
    if group.fell_back:
        SETTINGS["sync_mode"] = group.mode
    return out, skew


def refresh_readings(devs: list[Device], step_ac: bool = True) -> None:
    """Take one sample per programmed card, so the readout follows the change.

    Programming a card does not produce a reading: without this the Measure
    tab's readout panel keeps showing the numbers from the setting that was in
    force *before* Apply, with nothing to say they are old.

    Only cards that can answer are sampled: the output must be on (with it off
    the terminals float and there is nothing to measure -- the card is left
    marked as set-but-not-measured), no run may own the card, and a live stream
    is skipped because it is already refreshing the panel every interval.
    """
    if STREAM["running"]:
        return
    busy = set(busy_letters())
    live = [d for d in devs if d.output and d.letter not in busy]
    if not live:
        return
    with IO_LOCK:
        try:
            readings, skew = measure_once_dict(live, step_ac=step_ac)
        except smu.SmuError as exc:
            add_log(None, f"could not read back the new setting: {exc}", "warn")
            return
    emit("reading",
         readings=[{"device": d.letter, "time": now_iso(),
                    "stats": d.stats.snapshot(), **m}
                   for d, m in zip(live, readings)],
         skew_ms=skew * 1e3)


def ac_stepping(dev: "Device") -> bool:
    """True while a sine is actually being stepped onto this card.

    An AC drive exists only while samples are being taken: the app writes one
    point of the sine before each sample.  Between samples -- and after the
    last one -- nothing steps the source, so the level it holds is a leftover.
    """
    ac = AC.get(dev.letter) or {}
    return bool(ac.get("enabled") and float(ac.get("amplitude") or 0.0) > 0.0
                and STREAM["running"] and dev.letter not in busy_letters())


def restore_levels(devs: "list[Device] | tuple[Device, ...]") -> list[str]:
    """Put each card back on the level its Source card says it holds.

    A sine is stepped onto the source, one point per sample, so the level the
    instrument is left holding when the samples stop is whatever phase the last
    one landed on -- not the DC level the card is programmed to.  Left alone it
    reads back as an "effective" voltage that disagrees with the programmed one
    (0 V set, millivolts or volts held), and the next thing anybody does is
    wonder which number is true.

    A card that is not being stepped right now is put back on its own level
    here; the caller re-reads it, so programmed and measured agree again.  A
    card that is being stepped is left alone -- its next sample sets the level.
    Caller holds IO_LOCK.
    """
    back: list[str] = []
    for dev in devs:
        if not dev.connected or ac_stepping(dev):
            continue
        try:
            dev.smu.set_level(dev.level)
        except smu.SmuError as exc:
            add_log(dev.letter, f"could not put the source back on its "
                                f"programmed level: {exc}", "warn")
            continue
        back.append(dev.letter)
    return back


@app.post("/api/measure")
def measure() -> dict:
    busy = set(busy_letters())
    devs = [d for d in require_targets() if d.letter not in busy]
    if not devs:
        raise HTTPException(409, f"The selected unit(s) are busy with a "
                                 f"{JOB.get('kind')} run ({', '.join(busy)})")
    devs = measurable(devs)
    if not devs:
        raise HTTPException(409, "No selected card has its output on -- with "
                                 "the output off there is nothing to measure "
                                 "(and an acquisition would switch it on).")
    with IO_LOCK:
        try:
            readings, skew = measure_once_dict(devs)
        except smu.SmuError as exc:
            raise HTTPException(400, str(exc)) from exc
    payload = {
        "readings": [{"device": d.letter, "time": now_iso(),
                      "stats": d.stats.snapshot(), **m}
                     for d, m in zip(devs, readings)],
        "skew_ms": skew * 1e3,
    }
    emit("reading", **payload)
    return payload


class StreamWorker:
    """Background polling loop for the live readouts.

    Two pacing strategies:

    * ``period >= FAST_INTERVAL_MS`` -- host paced: one ``:READ?`` per tick,
      exactly as before.  Below roughly 20 ms a LAN round trip cannot keep
      up, so the requested interval would be a lie.
    * ``period < FAST_INTERVAL_MS`` -- hardware timer bursts: the instrument
      is armed for a chunk of samples at the requested interval (the same
      :TRIG:TIMer / :TRIG:COUNt nodes the pulse generator uses) and the whole
      array is fetched at once, so 1 ms spacing is real, not "as fast as the
      socket answers".
    """

    def __init__(self) -> None:
        self.thread: Optional[threading.Thread] = None
        # The CURRENT run's stop event.  A worker keeps the event it was
        # started with, so nothing that happens later can revive it: clearing a
        # shared event on the next start() used to do exactly that, and a
        # thread stuck in a slow sample then sampled both units forever while
        # the panel said "stopped".
        self.stop = threading.Event()
        self.run_id = 0
        self.fast = False
        # How long stop_now() waits for a worker that is mid-sample (a :READ?
        # can be waiting out the whole command timeout).
        self.JOIN_S = 2.0
        # Units a job has taken.  The live readout keeps running for the other
        # card instead of dying with the job -- but it must never send SCPI to a
        # unit whose trigger model a run is using.
        self.busy: set[str] = set()
        # The armed timer run (one long run, fetched incrementally).
        self._run: Optional[dict[str, Any]] = None
        self._busy_lock = threading.Lock()

    def hold(self, letters: list[str]) -> None:
        """Hand units to a job: stop arming them, wait out an in-flight burst.

        A burst that is already armed cannot be recalled, so the job waits for
        it (a couple of hundred milliseconds at most) before it configures the
        instrument.  Without this the two would fight over the trigger model.
        """
        with self._busy_lock:
            self.busy = {str(l).upper() for l in letters}
        STREAM["busy"] = sorted(self.busy)
        # A timer run cannot be recalled half way, but it can be aborted: do it
        # now, under the lock, so the job configures an idle instrument.  The
        # worker re-arms the units it still has on its next tick.
        run = self._run
        if run is not None:
            held = [DEVICES[l] for l in run["devices"]
                    if l in DEVICES and l in self.busy]
            if held:
                with IO_LOCK:
                    self._disarm(held)
        emit("stream", stream=dict(STREAM))

    def start(self, interval_ms: float) -> None:
        # One worker at a time.  A worker from a previous run may still be
        # inside a sample that is waiting out a command timeout; it is told to
        # stop and given JOIN_S to finish before a new one takes over, so two
        # loops can never poll the same instruments.
        self._stop_thread()
        self.run_id += 1
        stop = threading.Event()
        self.stop = stop
        run_id = self.run_id
        # Timer-triggered bursts only below 20 ms, where a host round trip
        # cannot keep up.  Above that one :READ? per tick is both fast enough
        # and the known-good path on this firmware; the burst path also falls
        # back to it automatically if the instrument answers no readings.
        # A burst arms the instrument for many samples at once; an AC drive has
        # to change the level between samples, which only the host-paced path
        # can do, so a card on AC keeps the stream on host pacing.
        self.fast = interval_ms < FAST_INTERVAL_MS and not ac_enabled(
            [d.letter for d in live_devices()])
        reset_ac()
        STREAM.update({"running": True, "interval_ms": interval_ms,
                       "mode": "timer" if self.fast else "host",
                       "achieved_ms": None, "aperture_ms": None,
                       # samples this run could not take (an error, a timeout);
                       # counted so a gap is never silent
                       "missed": 0})
        self.thread = threading.Thread(target=self._loop,
                                       args=(interval_ms / 1000.0, stop, run_id),
                                       daemon=True, name="stream")
        self.thread.start()
        how = "hardware timer bursts" if self.fast else "host paced"
        add_log(None, f"continuous measurement started ({interval_ms:g} ms, "
                      f"{how})", "info")
        note_raw_files("continuous measurement")
        emit("stream", stream=dict(STREAM))

    def _stop_thread(self) -> None:
        """Tell the worker to stop and wait (bounded) for it to leave its tick."""
        self.stop.set()
        thread = self.thread
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=self.JOIN_S)
        self.thread = None

    def current(self, run_id: int) -> bool:
        """True while ``run_id`` is the run the panel is showing."""
        return run_id == self.run_id and bool(STREAM.get("running"))

    def _loop(self, period: float, stop: threading.Event, run_id: int) -> None:
        devs = live_devices()
        misses = 0
        last_tick: Optional[float] = None
        last_emit = 0.0
        try:
            while not stop.wait(0):
                # Belt and braces: a run that is no longer the current one (or
                # one the panel has already declared stopped) exits here even if
                # its event was missed, so no worker outlives its run.
                if not self.current(run_id):
                    break
                t0 = time.perf_counter()
                batch: list[dict] = []
                skew = 0.0
                with IO_LOCK:
                    # Re-resolve every tick: a unit can be disconnected or
                    # re-connected, and a job can take or release a card while
                    # the stream runs.  Cards a job owns are skipped and the
                    # rest keep streaming -- that is what lets the live view
                    # stay on while the other SMU runs a pulse train.
                    free = [d for d in live_devices()
                            if d.letter not in self.busy and d.output]
                    STREAM["busy"] = sorted(self.busy)
                    if not free:
                        batch, skew = [], 0.0
                    else:
                        devs = free
                        try:
                            echo_quiet(True)
                            try:
                                if self.fast:
                                    batch, skew = self._fast_tick(devs, period, stop)
                                else:
                                    # probe=False: a live trace never re-arms a
                                    # blind acquisition between samples -- the
                                    # first sample after a re-arm is a
                                    # transient, and it showed up as a current
                                    # spike every retry interval
                                    readings, skew = measure_once_dict(devs, probe=False)
                                    batch = [{"device": d.letter, "time": now_iso(),
                                              "stats": d.stats.snapshot(), **m}
                                             for d, m in zip(devs, readings)]
                                misses = 0
                            finally:
                                echo_quiet(False)
                        except (smu.SmuError, HTTPException) as exc:
                            STREAM["missed"] = (STREAM.get("missed") or 0) + len(devs)
                            if self.fast:
                                # the firmware refused the timer nodes: keep
                                # data flowing with host pacing and say so
                                self.fast = False
                                STREAM["mode"] = "host"
                                STREAM["achieved_ms"] = None
                                for dev in devs:
                                    try:
                                        # leave the trigger model in a sane
                                        # state before polling it again
                                        dev.smu.burst_cleanup()
                                    except Exception:        # noqa: BLE001
                                        pass
                                add_log(None, "timer burst acquisition refused "
                                              f"({exc}); falling back to "
                                              "host-paced sampling", "err")
                                emit("stream", stream=dict(STREAM))
                                misses = 0
                                batch = []
                            else:
                                # a device dropping out is transient (reconnect,
                                # link blip, sweep taking the lock); keep
                                # streaming instead of ending the run on the
                                # first bad sample
                                misses += 1
                                if misses in (1, 10, 40):
                                    add_log(None, "stream error "
                                                  f"({misses} in a row): {exc}", "err")
                                if misses >= 40:
                                    add_log(None, "continuous measurement stopped: "
                                                  f"{misses} consecutive failed "
                                                  "samples "
                                                  f"({STREAM.get('missed')} missed in "
                                                  "this run)", "err")
                                    break
                                batch = []
                if not self.fast:
                    # Host pacing: publish the spacing actually achieved, so a
                    # requested interval the instrument cannot meet shows up in
                    # the UI instead of looking like it was honoured.
                    now = time.perf_counter()
                    if last_tick is not None:
                        STREAM["achieved_ms"] = (now - last_tick) * 1e3
                    last_tick = now
                    if now - last_emit >= 1.0:
                        last_emit = now
                        emit("stream", stream=dict(STREAM))
                if batch:
                    emit("reading", readings=batch, skew_ms=skew * 1e3)
                    if self.fast and STREAM.get("achieved_ms"):
                        # keep the "achieved" spacing in the UI current
                        emit("stream", stream=dict(STREAM))
                # Name the slow part instead of just drifting: a tick that takes
                # several intervals of wall time is the instrument answering
                # late, not the UI.
                tick_s = time.perf_counter() - t0
                if tick_s > max(3 * period, 0.5):
                    STREAM["slow_tick_ms"] = round(tick_s * 1e3)
                    # A sample this late means the unit is holding an
                    # acquisition someone else armed (a run that ended without
                    # resetting the counts, or one that never aborted): a
                    # :READ? then waits for the whole thing.  Put the model back
                    # to one sample per trigger so the next tick is fast again.
                    healed = False
                    if not self.fast:
                        with IO_LOCK:
                            for d in devs:
                                try:
                                    d.smu.burst_cleanup()
                                    healed = True
                                except smu.SmuError:
                                    pass
                    if time.time() - (STREAM.get("last_slow") or 0) > 10:
                        STREAM["last_slow"] = time.time()
                        tail = " -- reset the trigger model" if healed else ""
                        add_log(None, f"live sample took {tick_s * 1e3:.0f} ms "
                                      f"(asked every {period * 1e3:.0f} ms): the "
                                      f"instrument was holding another "
                                      f"acquisition{tail}", "err")
                delay = period - (time.perf_counter() - t0)
                if stop.wait(max(0.0, delay)):
                    break
        finally:
            self._cleanup(devs)
            skipped, ECHO_SKIPPED["n"] = ECHO_SKIPPED["n"], 0
            if skipped:
                add_log(None, f"{skipped} SCPI lines from the live stream were "
                              f"not echoed (only interactive commands are)", "info")
            # Only the run that owns the flag may clear it: a straggler from an
            # earlier run must not announce "stopped" over a live one.
            if run_id == self.run_id:
                STREAM["running"] = False
                STREAM["achieved_ms"] = None
                emit("stream", stream=dict(STREAM))
            add_log(None, "continuous measurement stopped", "info")

    # One timer run is armed for this long, then re-armed.  Re-arming is dead
    # time -- the counter stops and the host needs a handful of round trips --
    # so arming for 0.25 s lost ~10 % of the samples at 10 ms and 14 % at 1 ms.
    # Re-arming only needs the trigger model re-initiated, not reconfigured, so
    # a 5 s run costs one short gap every 5 s instead of one every 0.25 s.
    ARM_SECONDS = 5.0

    def _disarm(self, devs: list[Device]) -> None:
        """Stop the armed run and leave the trigger model usable."""
        for dev in devs:
            try:
                dev.smu.burst_cleanup()
            except Exception:                            # noqa: BLE001
                pass
        self._run = None

    def _arm(self, devs: list[Device], period: float, measured: str,
             configure: bool = True) -> None:
        """Arm one long hardware-timed run per unit.

        The instrument's own timer paces the samples and keeps sampling while
        the host is talking to it, so a fetch costs no dead time.  The run is
        fetched incrementally (see ``_fast_tick``) until it fills its count.
        """
        cap = max(8, min(int(self.ARM_SECONDS / period), 200_000))
        if configure:
            # A full 1 PLC aperture unless the interval cannot fit one: a 100 ms
            # interval gets the same integration a plain :READ? would, so the
            # batched path is no noisier than the old host-paced one.
            aperture = min(0.02, max(20e-6, period * 0.8))
            for dev in devs:
                # Never arm more than the command timeout can fetch: an array
                # fetch returns only when its burst is over, so a chunk longer
                # than the timeout fails outright.  The shortest patience on
                # the bench wins, because the units are fetched one after the
                # other.
                allowed = max(8, int(dev.smu.arm_seconds(cap * period) / period))
                cap = min(cap, allowed)
                aperture = dev.smu.burst_config(measured, period, cap,
                                                aperture_s=aperture)
            STREAM["aperture_ms"] = aperture * 1e3

        t_wall = time.time()
        stamps = []
        for dev in devs:
            dev.smu.burst_start()
            stamps.append(time.perf_counter())
        skew = (max(stamps) - min(stamps)) if len(stamps) > 1 else 0.0
        self._run = {"devices": [d.letter for d in devs], "period": period,
                     "measured": measured, "cap": cap, "wall": t_wall,
                     "consumed": {d.letter: 0 for d in devs}, "skew": skew}

    def _fast_tick(self, devs: list[Device], period: float,
                   stop: Optional[threading.Event] = None) -> tuple[list[dict], float]:
        """One incremental fetch from the armed run; arms or re-arms as needed."""
        measured = "CURR" if SETTINGS["source"] == "VOLT" else "VOLT"
        letters = [d.letter for d in devs]
        run = self._run
        if (run is None or run["devices"] != letters
                or abs(run["period"] - period) > 1e-12
                or run["measured"] != measured):
            if run is not None:
                self._disarm([DEVICES[l] for l in run["devices"] if l in DEVICES])
            self._arm(devs, period, measured)
            run = self._run

        # Fetch often enough that points appear steadily, not so often that a
        # 1 kHz run floods the UI with frames: ~10 samples per fetch, at most
        # four fetches a second.
        deadline = time.perf_counter() + min(FAST_CHUNK_S, max(period * 10, 0.05))
        stop = stop or self.stop
        while not stop.is_set():
            left = deadline - time.perf_counter()
            if left <= 0:
                break
            time.sleep(min(0.01, left))

        batch: list[dict] = []
        pending: list[tuple[str, dict, float, str]] = []
        saturated = False
        for dev in devs:
            volts, amps = dev.smu.fetch_arrays(wait_s=run["cap"] * period + 1.0)
            n = min(len(volts), len(amps))
            done = run["consumed"].get(dev.letter, 0)
            if n < done:
                # the reading buffer was cleared under us (mode change, abort)
                done = 0
            if n >= run["cap"]:
                saturated = True
            for k in range(done, n):
                ts = run["wall"] + k * period
                iso = iso_from(ts)
                m = dev.record(volts[k], amps[k], ts, iso, persist=False)
                batch.append({"device": dev.letter, "time": iso, **m})
                if SESSION is not None:
                    # the file gets the instrument's answer, not what the
                    # filter made of it (record() persisted nothing here)
                    raw, inp = dev.raw_row(volts[k], amps[k], m)
                    pending.append((dev.letter, raw, ts, iso, inp))
            run["consumed"][dev.letter] = n

        if SESSION is not None and pending:
            SESSION.add_measurements(pending)

        # Honest spacing: samples collected over the wall time since the arm,
        # so re-arm gaps and slow fetches show up instead of being hidden.
        elapsed = time.time() - run["wall"]
        n_max = max(run["consumed"].values() or [0])
        if n_max:
            STREAM["achieved_ms"] = elapsed / n_max * 1e3
        if saturated:
            # The reading buffer is full: start a fresh run straight away.  The
            # trigger model is already configured, so this is one :INITiate per
            # unit rather than a full reconfigure -- the shortest gap available.
            self._arm(devs, period, measured, configure=False)

        # one stats snapshot per device, attached to its last sample: a
        # snapshot per 1 kHz sample would dominate the websocket payload
        for dev in devs:
            snapshot = dev.stats.snapshot()
            for row in reversed(batch):
                if row["device"] == dev.letter:
                    row["stats"] = snapshot
                    break
        return batch, run["skew"]

    def _cleanup(self, devs: list[Device]) -> None:
        if SESSION is not None:
            SESSION.flush_measurements()
        """Leave every unit able to answer a plain :READ? again.

        Not gated on ``self.fast``: a fast run that fell back mid-way has still
        left the acquisition configured for N samples, and that is what turns
        later readings into one per second.
        """
        with IO_LOCK:
            self._disarm(list(DEVICES.values()))

    def stop_now(self) -> None:
        self._stop_thread()
        STREAM["running"] = False
        emit("stream", stream=dict(STREAM))


stream_worker = StreamWorker()


@app.post("/api/stream/start")
def stream_start(req: StreamRequest) -> dict:
    """Start the live readout.

    It is not a job: it runs alongside one, covering whichever cards the run
    does not own, so a pulse train on one SMU no longer blinds you to the other.
    """
    busy = set(busy_letters())
    devs = [d for d in live_devices() if d.letter not in busy]
    if not devs:
        connected = [d.letter for d in live_devices()]
        if not connected:
            raise HTTPException(409, "No instrument connected")
        raise HTTPException(
            409, f"Every connected unit is busy with a {JOB.get('kind')} run "
                 f"({', '.join(busy)}) -- stop it first")
    if STREAM["running"]:
        stream_worker.stop_now()
        time.sleep(0.05)
    # Only the units the operator selected get energised; the rest are read as
    # they stand (an output that is off simply reports a dash for R, as in the
    # Measure tab) -- watching must never switch someone's channel on.
    armed = set(selected_letters())
    # A live run starts with a clean digital filter: the first samples of this
    # trace must not be smoothed with the tail of the previous one.
    reset_read_filters()
    with IO_LOCK:
        try:
            apply_hardware_filters(devs)
            for dev in devs:
                # A card can arrive holding a multi-sample acquisition left by
                # an earlier run (502 samples x 20 ms is ten seconds of waiting
                # inside the next :READ?).  One sample per trigger is what the
                # host-paced path needs.
                dev.smu.burst_cleanup()
                if dev.letter in armed and not dev.output:
                    dev.smu.output(True)
                    dev.output = True
                    emit("device", device=dev.snapshot())
        except smu.SmuError as exc:
            raise HTTPException(400, str(exc)) from exc
    stream_worker.start(req.interval_ms)
    return build_state()


@app.post("/api/stream/stop")
def stream_stop() -> dict:
    stream_worker.stop_now()
    # A sine is stepped onto the source once per sample.  With the samples
    # stopped, the instrument is holding whichever point of the sine came last,
    # so put every AC-driven card back on its programmed level and read it: the
    # panel then shows the voltage it says it programmed.  Cards a job owns are
    # left to that job.
    devs = [d for d in live_devices() if d.letter not in busy_letters()]
    if ac_enabled([d.letter for d in devs]):
        with IO_LOCK:
            back = restore_levels(devs)
        if back:
            refresh_readings([d for d in devs if d.letter in back], step_ac=False)
            add_log(None, "stream stopped -- " + ", ".join(back) +
                    " back on the programmed level", "info")
    note_pinned_samples()
    return build_state()


# ---------------------------------------------------------------------------
# jobs: sweeps and pulse trains
# ---------------------------------------------------------------------------

def job_running() -> bool:
    return JOB.get("state") == "running"


def start_job(kind: str, params: dict, runner: Callable[..., None],
              devices: Optional[list[str]] = None) -> dict:
    if job_running():
        raise HTTPException(409, f"{JOB.get('kind')} already running")
    letters = [str(l).upper() for l in (devices or [])]
    job = {
        "id": uuid.uuid4().hex[:8],
        "kind": kind,
        "state": "running",
        "progress": 0,
        "total": (params.get("points") or params.get("total")
                  or params.get("count") or 0),
        "started": now_iso(),
        "params": params,
        "message": "",
        # Which cards this run owns.  The live readout keeps going on the
        # others instead of being stopped.
        "devices": letters,
    }
    JOB.clear()
    JOB.update(job)
    stop = threading.Event()
    JOB["_stop"] = stop
    # Take the units before the runner touches them: the stream must be off
    # them first, and a burst already in flight has to be fetched and cleared.
    if letters and STREAM["running"]:
        stream_worker.hold(letters)
    elif letters:
        stream_worker.busy = set(letters)
    note_raw_files(kind)

    def wrapper() -> None:
        try:
            runner(stop)
            JOB["state"] = "done"
        except Exception as exc:                       # noqa: BLE001
            JOB["state"] = "error"
            JOB["message"] = str(exc)
            add_log(None, f"{kind} failed: {exc}", "err")
            emit("job", job=job_public())
        finally:
            if JOB.get("state") == "running":
                JOB["state"] = "done"
            # hand the cards back to the live readout
            stream_worker.busy = set()
            STREAM["busy"] = []
            emit("stream", stream=dict(STREAM))
            emit("job", job=job_public())
            if SESSION:
                SESSION.event(f"{kind} {JOB['state']} ({JOB.get('id')})")

    threading.Thread(target=wrapper, daemon=True, name=kind).start()
    emit("job", job=job_public())
    return {"job": job_public()}


@app.post("/api/jobs/stop")
def job_stop() -> dict:
    if not job_running():
        return {"job": None}
    JOB["_stop"].set()
    add_log(None, f"stopping {JOB.get('kind')} ...", "info")
    return {"job": job_public()}


def run_sweep(stop: threading.Event) -> None:
    p = JOB["params"]
    devs = targets()
    if not devs:
        raise RuntimeError("No instrument connected")
    src = "VOLT" if str(p["source"]).upper().startswith("V") else "CURR"
    meas = "CURR" if src == "VOLT" else "VOLT"
    run_id = JOB["id"]
    n = max(2, int(p["points"]))
    # forward (start -> stop), reverse (stop -> start) or double (both legs)
    legs = smu.sweep_legs(p.get("direction"), p["start"], p["stop"])
    p["direction"] = smu.norm_direction(p.get("direction"))
    JOB["total"] = n * len(legs)
    emit("job", job=job_public())

    reset_read_filters()
    if ac_enabled([d.letter for d in devs]):
        add_log(None, "AC drive ignored for this sweep: the sweep owns the source "
                      "level, so no sine is stepped", "warn")
    with IO_LOCK:
        for dev in devs:
            dev.smu.configure(src, p["start"], p["compliance"],
                              auto_range=p["auto_range"],
                              wire=p.get("four_wire", SETTINGS["four_wire"]),
                              filters=hardware_filters())
        all_outputs(devs, True)

    series: dict[str, list[dict]] = {d.letter: [] for d in devs}
    emit("sweep_start", run_id=run_id, source=src, measure=meas,
         direction=p["direction"],
         devices=[d.letter for d in devs], params=p)

    last_x = {"value": float(p["start"])}

    def one_point(i: int, leg: str, x: float,
                  pairs: list[tuple[float, float]]) -> None:
        iso = now_iso()
        rows = []
        for dev, (v, i_) in zip(devs, pairs):
            # Both quantities come back from the instrument, so R stays right
            # when the SMU is in compliance and x is not what the DUT sees.
            # Filtered here rather than at display time, so the point on the
            # curve and the number in the tooltip are the same value; the CSV
            # row, though, is written from the raw pair (see add_sweep_point's
            # caller below).
            fv, fi = apply_read_filter(dev.letter, v, i_)
            m = metrics(fv, fi)
            if abs(x) <= 0:
                # nothing drives the DUT at the zero end of a ramp, so the
                # quotient is the noise floor over the noise floor
                m["ohms"] = None
            dev.last = {"time": iso, **m}
            dev.stats.add(m)
            if SESSION:
                raw, inp = dev.raw_row(v, i_, m, level=x, func=src,
                                       limit=p["compliance"])
                SESSION.add_sweep_point(run_id, i, dev.letter, x, raw, iso,
                                        inp=inp)
            row = {"device": dev.letter, "index": i, "leg": leg, "x": x, **m}
            series[dev.letter].append(row)
            rows.append(row)
        last_x["value"] = x
        JOB["progress"] = i + 1
        JOB["x"] = x
        emit("sweep_point", run_id=run_id, index=i, x=x, leg=leg, rows=rows,
             progress=i + 1, total=JOB["total"])

    try:
        with IO_LOCK:
            group: Optional[smu.SyncGroup] = None
            if len(devs) > 1:
                group = group_of(devs, p.get("sync_mode"))
            index = 0
            for leg, leg_start, leg_stop in legs:
                if stop.is_set():
                    break

                def on_pair(i: int, x: float,
                            pairs: list[tuple[float, float]],
                            leg_: str = leg, base: int = index) -> None:
                    one_point(base + i, leg_, x, pairs)

                if group is None:
                    devs[0].smu.sweep(
                        src, leg_start, leg_stop, n,
                        delay_s=p["delay_ms"] / 1000.0,
                        on_pair=lambda i, x, pair, cb=on_pair: cb(i, x, [pair]),
                        should_stop=stop.is_set)
                else:
                    group.sweep_synced(
                        src, leg_start, leg_stop, n,
                        delay_s=p["delay_ms"] / 1000.0,
                        on_pair=on_pair,
                        should_stop=stop.is_set)
                index += n
            if group is not None and group.fell_back:
                SETTINGS["sync_mode"] = group.mode
                emit("settings", settings=settings_public())
    finally:
        with IO_LOCK:
            if p.get("output_off", True):
                all_outputs(devs, False)
            else:
                try:
                    for dev in devs:
                        # leave the output where the sweep actually ended, so a
                        # reverse run does not secretly jump back to start
                        dev.smu.write(f":SOURce:{src} {last_x['value']:.9g}")
                except smu.SmuError:
                    pass
        emit("sweep_done", run_id=run_id, aborted=stop.is_set(),
             series=series,
             output_off=bool(p.get("output_off", True)))
        LAST_RUN["sweep"] = {
            "run_id": run_id, "source": src, "params": p,
            "series": series, "aborted": stop.is_set(),
        }
        if SESSION:
            SESSION.event(f"sweep {run_id} finished "
                          f"({JOB['progress']}/{JOB['total']})")


@app.post("/api/jobs/sweep")
def start_sweep(req: SweepRequest) -> dict:
    devs = require_job_targets()
    try:
        direction = smu.norm_direction(req.direction)
    except smu.SmuError as exc:
        raise HTTPException(400, str(exc)) from exc
    wire = resolve_wire(req.wire, req.four_wire)
    if wire is not None:
        SETTINGS["four_wire"] = wire
        emit("settings", settings=settings_public())
    params = req.model_dump()
    params["direction"] = direction
    params["four_wire"] = SETTINGS["four_wire"]
    res = start_job("sweep", params, run_sweep, [d.letter for d in devs])
    add_log(None, f"sweep ({direction}) on {', '.join(d.letter for d in devs)} "
                  f"starting in "
                   f"{SETTINGS['four_wire'] and '4-wire' or '2-wire'}", "info")
    if SESSION:
        SESSION.event(f"sweep start {params}")
    return res


def pulse_devices(p: dict) -> list[Device]:
    """The cards this pulse run drives.

    The selection is frozen into the run's params at start time, so a target
    change while the train is running cannot energise (or abandon) a unit
    halfway through; a run started before that field existed falls back to the
    session selection.
    """
    letters = p.get("targets") or [d.letter for d in targets()]
    return [DEVICES[str(letter)] for letter in letters
            if str(letter) in DEVICES and DEVICES[str(letter)].connected]


MAX_SAMPLES_PER_PULSE = 100_000      # the reading buffer's clamp, verified on 5.0.2029
MAX_PULSE_SAMPLES = 200_000         # whole-run cap, both cards counted separately
MIN_SAMPLE_INTERVAL_MS = 0.02       # acquire-timer floor, measured on this firmware


def pulse_waveform_layout(p: dict) -> dict:
    """How a pulse's waveform is captured: start, length, and sample count.

    The window covers the whole period by default -- the pulse, the base level
    either side of it, and the recovery after the falling edge -- which is what
    a pulse train looks like on a scope.

    It always starts at the pulse trigger and cannot start later: measured on
    firmware 5.0.2029, the acquire layer on its own timer begins its burst at
    the transient trigger and ignores :TRIGger:ACQuire:DELay (a single ACQuire
    count honours it, a multi-point timer burst does not).  The window is
    clamped to one period: a burst that ran past the next trigger would swallow
    it, and the acquire timer would then read out of step.
    """
    width = float(p["width_ms"]) / 1000.0
    period = float(p["period_ms"]) / 1000.0
    delay = float(p.get("delay_ms") or 0.0) / 1000.0
    interval = max(MIN_SAMPLE_INTERVAL_MS, float(p.get("interval_ms") or
                                                 MIN_SAMPLE_INTERVAL_MS)) / 1000.0
    window = float(p.get("window_ms") or 0.0) / 1000.0
    pre = float(p.get("pre_ms") or 0.0) / 1000.0
    post = float(p.get("post_ms") or 0.0) / 1000.0
    if pre > 0 or post > 0:
        # The three windows are named: the burst still starts at the trigger and
        # the edge stays where the Delay field puts it, so the capture has to run
        # from the trigger to `post` ms past the falling edge.  Pre and Post
        # measure *around* the edge; they do not move it.
        window = delay + width + post
    if window <= 0:
        window = period
    window = min(max(window, 2 * interval), period)
    # never programme a burst that outruns the period, whatever the rounding did
    room = max(2, int(period / interval))
    n = max(2, min(int(round(window / interval)), room, MAX_SAMPLES_PER_PULSE))
    return {"start_s": 0.0, "window_s": n * interval, "n": n,
            "interval_s": interval}


def pulse_ac_layout(p: dict) -> dict:
    """A square-wave AC drive: pulses centred in their period, sampled twice a cycle.

    The B2900B has no AC source, so a low-frequency AC measurement is a square
    wave built from the pulse generator and sampled.  The trick that makes it
    work in one instrument-timed arm is where the samples land:

    * the pulse is *centred* in its period (its own delay is derived from the
      width, not taken from the operator's Delay field), so the high phase
      spans ``[(T-W)/2, (T+W)/2]`` and the low phase the rest;
    * the acquire timer runs at half the period, so reading ``j`` lands
      ``(j+1) T/2`` after the trigger -- the centre of the high phase for even
      ``j`` and the centre of the low phase for odd ``j``, for *any* duty.

    That needs no acquire delay (which this firmware ignores in timer mode
    anyway) and no host pacing: the whole train is one arm, ``2 x count``
    readings, and the frequency is the pulse period.
    """
    period = float(p["period_ms"]) / 1000.0
    width = float(p["width_ms"]) / 1000.0
    interval = period / 2.0
    asked = float(p.get("aperture_ms") or 0.0) / 1000.0
    # A reading has to sit inside the phase it measures: half a period either
    # way, and no wider than the shorter of the two phases.
    fit = min(width, period - width)
    return {"period_s": period, "width_s": width,
            "delay_s": (period - width) / 2.0,
            "interval_s": interval, "n": 2 * int(p["count"]),
            "aperture_s": max(0.0, min(asked, fit, interval)),
            "aperture_clamped": asked > min(fit, interval)}


def pulse_ac_summary(rows: list[dict], p: dict) -> dict:
    """The square wave read back as an AC result: the two phases, averaged.

    The phase of a sample is its parity (the samples alternate by
    construction), and every figure here is invariant to which parity is the
    high one -- amplitude and the V/I ratio both change sign together -- so the
    summary does not depend on the instrument's timestamp convention.
    """
    def mean(values: list[Optional[float]]) -> Optional[float]:
        finite = [v for v in values if v is not None and abs(v) < 9e37]
        return sum(finite) / len(finite) if finite else None

    hi = [r for r in rows if r.get("sample") == 0]
    lo = [r for r in rows if r.get("sample") == 1]
    v_hi, v_lo = mean([r.get("volts") for r in hi]), mean([r.get("volts") for r in lo])
    i_hi, i_lo = mean([r.get("amps") for r in hi]), mean([r.get("amps") for r in lo])
    out: dict = {"frequency": 1.0 / float(p["period_ms"]) * 1000.0,
                 "cycles": len(hi), "v_peak": v_hi, "v_trough": v_lo,
                 "i_peak": i_hi, "i_trough": i_lo,
                 "v_ac": None, "i_ac": None, "r_ac": None}
    # Amplitudes are magnitudes: which parity landed on the high phase depends
    # on the instrument's timestamp convention, and a magnitude does not care.
    if v_hi is not None and v_lo is not None:
        out["v_ac"] = abs(v_hi - v_lo) / 2.0
    if i_hi is not None and i_lo is not None:
        out["i_ac"] = abs(i_hi - i_lo) / 2.0
    if out["v_ac"] and out["i_ac"]:
        out["r_ac"] = out["v_ac"] / out["i_ac"]
    return out


def run_pulse(stop: threading.Event) -> None:
    p = JOB["params"]
    devs = pulse_devices(p)
    if not devs:
        raise RuntimeError("No instrument connected")
    src = "VOLT" if str(p["source"]).upper().startswith("V") else "CURR"
    meas = "CURR" if src == "VOLT" else "VOLT"
    run_id = JOB["id"]
    count = int(p["count"])
    period = p["period_ms"] / 1000.0
    width = float(p["width_ms"]) / 1000.0
    delay = float(p.get("delay_ms") or 0.0) / 1000.0
    pre = float(p.get("pre_ms") or 0.0) / 1000.0
    post = float(p.get("post_ms") or 0.0) / 1000.0
    aperture = float(p.get("aperture_ms") or 0.0) / 1000.0
    # Two ways to read a pulse.  "per_pulse" integrates once per pulse and says
    # what the pulse delivered; "waveform" arms a burst inside every pulse and
    # says what the response *did* -- the edge, the settle, the tail.
    waveform = str(p.get("read_mode") or "per_pulse").lower() == "waveform"
    ac_mode = str(p.get("read_mode") or "").lower() == "ac"
    # Biphasic train: +peak, -peak, +peak ...  A single programmed pulse shape
    # cannot alternate, so the run arms one pulse per :INITiate and flips the
    # triggered level between them.  The instrument still clocks the samples
    # inside each pulse; only the pulse *rate* becomes host-paced.
    alternate = bool(p.get("alternate")) and not ac_mode
    layout = pulse_waveform_layout(p) if waveform else None
    # A square-wave AC read is one instrument-timed arm across the whole train,
    # two readings per cycle (one at each phase), which is what makes the
    # excitation frequency independent of how fast the host can poll.
    aclayout = pulse_ac_layout(p) if ac_mode else None
    per_pulse = layout["n"] if layout else (2 if aclayout else 1)
    total = count * per_pulse
    # One arm per pulse, for two different reasons: a waveform read cannot burst
    # every pulse of one armed train, and an alternating train has to change its
    # peak between pulses.  Either way the rate is paced here.
    paced = layout is not None or alternate

    reset_read_filters()
    if ac_enabled([d.letter for d in devs]):
        add_log(None, "AC drive ignored for this pulse train: the train owns the "
                      "source level, so no sine is stepped", "warn")
    if layout:
        add_log(None, f"waveform read: {layout['n']} samples per pulse every "
                      f"{layout['interval_s'] * 1e6:.0f} us from the trigger "
                      f"({layout['window_s'] * 1e3:.3f} ms window; the acquire "
                      f"delay is ignored by this firmware in timer mode, so the "
                      f"window cannot be shifted into the pulse)", "info")
    if aclayout:
        add_log(None, f"AC read: {p['count']} cycles at "
                      f"{aclayout['period_s'] * 1e3:g} ms period "
                      f"({1.0 / aclayout['period_s']:g} Hz), sampled twice a "
                      f"cycle every {aclayout['interval_s'] * 1e3:g} ms; the "
                      f"pulse is centred in its period, so the Delay field is "
                      f"not used", "info")
        if aclayout["aperture_clamped"]:
            add_log(None, f"AC read: integration time narrows to "
                          f"{aclayout['aperture_s'] * 1e3:g} ms so it fits "
                          f"inside the phase it measures", "warn")
    with IO_LOCK:
        for dev in devs:
            if aclayout:
                dev.smu.pulse_config(
                    src, p["base"], p["peak"], aclayout["width_s"],
                    aclayout["period_s"], aclayout["delay_s"],
                    aclayout["aperture_s"], p["compliance"], count,
                    acq_delay_s=0.0,
                    wire=p.get("four_wire", SETTINGS["four_wire"]),
                    samples_per_pulse=1,
                    sample_interval_s=aclayout["interval_s"],
                    readings_total=aclayout["n"])
                continue
            dev.smu.pulse_config(
                src, p["base"], p["peak"], width, period, delay,
                p["aperture_ms"] / 1000.0, p["compliance"],
                # A waveform read arms one pulse per :INITiate (the acquire
                # count is the whole acquisition on this firmware), so the train
                # count is one here and the pulses are paced in the loop below.
                1 if layout else count,
                acq_delay_s=(layout["start_s"] if layout else None),
                wire=p.get("four_wire", SETTINGS["four_wire"]),
                samples_per_pulse=per_pulse,
                sample_interval_s=(layout["interval_s"] if layout else None))
        # Auto zero and the output low-pass still apply; the aperture does not,
        # because each pulse's integration window is set by the train itself.
        apply_hardware_filters(devs, with_aperture=False)
        all_outputs(devs, True)
        stamps = []
        for dev in devs:
            stamps.append(time.perf_counter())
            if not alternate:
                # An alternating train is armed only by the loop below: arming
                # here as well fires one pulse before the loop's first :ABORt can
                # cancel it, and that stray pulse shifts every later level by
                # one -- the response then flips sign one pulse late.
                dev.smu.pulse_start()
    skew = (max(stamps) - min(stamps)) if len(stamps) > 1 else 0.0

    emit("pulse_start", run_id=run_id, source=src, measure=meas,
         devices=[d.letter for d in devs], params=p, skew_ms=skew * 1e3,
         read_mode="waveform" if layout else ("ac" if aclayout else "per_pulse"),
         samples_per_pulse=per_pulse, total=total,
         window_ms=(layout["window_s"] * 1e3) if layout else None,
         interval_ms=(layout["interval_s"] * 1e3) if layout else (
             aclayout["interval_s"] * 1e3 if aclayout else None),
         start_ms=(layout["start_s"] * 1e3) if layout else None,
         alternate=alternate)

    if alternate:
        add_log(None, "alternating polarity: each pulse is armed on its own with "
                      "the triggered level flipped (+peak, -peak, ...), so the "
                      "pulse rate is paced by the host -- about 20 per second",
                "info")

    # The peak in force for the pulse being drained: +peak for a normal train,
    # alternating for a biphasic one.  sample_row() reads it, because a waveform's
    # drive trace and a per-pulse row both have to say which polarity that pulse
    # was -- a response that flips sign with no drive to explain it is a plot
    # nobody can read.
    peak_now = float(p["peak"])

    samples: dict[str, list[float]] = {d.letter: [] for d in devs}
    logged: dict[str, list[dict]] = {d.letter: [] for d in devs}

    def sample_row(letter: str, flat: int,
                   value: Optional[float]) -> tuple[dict, dict, dict]:
        """One reading: where it sits in the train, and what it implies.

        A per-pulse read is stamped with the middle of its integration window
        (that is what it measures); a waveform read with its own place inside
        the pulse, so every pulse of the train lands on one time axis and the
        traces overlay into the shape of the response.  Returns the plot row,
        the (filtered) readout and the raw pair for the CSV.
        """
        if layout:
            k, j = divmod(flat, layout["n"])
            # The acquire timer ticks first and samples after it, so reading j
            # lands (j + 1) intervals after the trigger -- that is what the
            # instrument's own TIME element reports (0.99 ms, 1.99 ms, ... at a
            # 1 ms interval).
            t = (j + 1) * layout["interval_s"]
            level = (peak_now if delay <= t < delay + width else float(p["base"]))
        elif aclayout:
            # Two readings per cycle: even flat index on the high phase, odd on
            # the low one, each stamped at the middle of what it integrated.
            k, j = divmod(flat, 2)
            t = (flat + 1) * aclayout["interval_s"]
            level = (float(p["peak"]) if j == 0 else float(p["base"]))
        else:
            k, j = flat, 0
            # One integration per pulse, centred: its window starts half the
            # slack after the rising edge, which is the acquire delay the driver
            # programs (the instrument timestamps the same instant within half
            # an aperture).
            t = delay + max(0.0, (width - aperture) / 2.0) + k * period
            level = peak_now
        v, i_ = ((level, value) if src == "VOLT" else (value, level))
        fv, fi = apply_read_filter(letter, v, i_)
        m = metrics(fv, fi)
        # The displayed sample is the filtered one, so the point on the plot
        # and the number in the tooltip come from the same value.
        measured = smu.sane(fi if src == "VOLT" else fv)
        # What the file gets: the pair exactly as the instrument answered it,
        # and the measured element taken from that pair rather than from the
        # filtered one (see Device.record for why).
        raw = metrics(v, i_)
        return ({"index": flat, "pulse": k, "sample": j, "t_ms": t * 1e3,
                 # When this pulse fired, from the run's first arm: the train
                 # plot places pulses with it, so a host-paced run shows its real
                 # spacing instead of the period that was asked for.
                 "at_ms": pulse_starts.get(k, k * period * 1e3),
                 "level": level, "measured": measured}, m, raw)

    def drain(dev: Device, values: list[float], base: int = 0) -> None:
        """Log the readings in `values`, which start at flat index ``base``.

        A per-pulse train fetches its whole buffer on every poll, so it starts
        at 0 and the readings already logged are skipped.  A waveform read gets
        one pulse's burst per arm, so its readings start at that pulse's offset
        in the run -- the flat index is what identifies the pulse and the
        sample inside it.
        """
        have = len(samples[dev.letter])
        for offset, val in enumerate(values):
            flat = base + offset
            if flat < have:
                continue
            if layout and offset >= per_pulse:
                break
            val = smu.sane(val)          # drop the no-reading sentinel
            samples[dev.letter].append(val)
            row, m, raw = sample_row(dev.letter, flat, val)
            logged[dev.letter].append({**row, **m})
            iso = now_iso()
            if SESSION:
                SESSION.add_pulse_point(run_id, dev.letter, flat, row["level"],
                                        raw, iso, t_ms=row["t_ms"],
                                        pulse=row["pulse"], sample=row["sample"],
                                        inp=dev.commanded(
                                            level=row["level"], func=src,
                                            limit=p["compliance"]))
            emit("pulse_point", run_id=run_id, device=dev.letter, **row, **m)
        JOB["progress"] = max(len(v) for v in samples.values())
        JOB["total"] = total

    # When each pulse's arm actually happened, in ms from the first one.  A paced
    # train (waveform read, alternating polarity) is not fired on the programmed
    # period -- the host arms it pulse by pulse and can fall behind -- so this is
    # the only honest x axis for a train plot.  The CSV keeps absolute
    # timestamps, so it does not need the column.
    t_start = time.perf_counter()
    pulse_starts: dict[int, float] = {}

    deadline = time.perf_counter() + count * period + 0.4
    try:
        if not paced:
            while time.perf_counter() < deadline and not stop.is_set():
                for dev in devs:
                    try:
                        with IO_LOCK:
                            values = dev.smu.pulse_fetch(
                                meas, wait_s=count * period + 2.0)
                    except smu.SmuError:
                        values = []
                    drain(dev, values)
                    emit("job", job=job_public())
                time.sleep(0.08)
        if paced:
            # ---- one arm per pulse ------------------------------------------
            # Measured on this firmware: the acquire layer's count is the whole
            # acquisition, not points per trigger -- one :INITiate yields one
            # pulse's burst, after which the transient count stops mattering.
            # So the pulse *rate* is paced here (one arm per pulse) while the
            # samples inside each pulse stay hard-timed by the instrument's own
            # acquire timer, which is what the waveform actually needs.  An
            # alternating train rides the same loop for a different reason: its
            # triggered level has to change between pulses and an armed train has
            # one peak.
            next_start = time.perf_counter()
            stretched = 0
            wait_s = (layout["window_s"] if layout else width + aperture) + 2.0
            for k in range(count):
                if stop.is_set():
                    break
                peak_now = (float(p["peak"]) if (not alternate or k % 2 == 0)
                            else -float(p["peak"]))
                pulse_starts[k] = (time.perf_counter() - t_start) * 1e3
                with IO_LOCK:
                    for dev in devs:
                        if alternate:
                            # The pulse peak is the triggered level; it is
                            # written before each arm and read back, so a
                            # firmware that ignored the flip cannot produce a
                            # train that is quietly all one polarity.
                            dev.smu.pulse_peak(peak_now)
                        dev.smu.pulse_start()
                target = (k + 1) * per_pulse
                # One fetch is enough: the instrument holds the answer until the
                # burst is complete, so this returns the whole pulse.  Polling
                # FETCh in a tight loop instead left the trigger model unable to
                # fire the next pulse (measured: every later arm read back the
                # first pulse's buffer).
                for dev in devs:
                    for attempt in range(2):
                        try:
                            with IO_LOCK:
                                values = dev.smu.pulse_fetch(meas, wait_s=wait_s)
                        except smu.SmuError:
                            values = []
                        if not layout:
                            # One arm is one pulse.  The answer can hold more
                            # than one reading -- the :ABORt that cancelled the
                            # previous arm leaves its pair in the buffer -- and
                            # the newest is the one this arm produced.  Logging
                            # both shifted every later pulse by one, which showed
                            # up as an alternating train whose levels were right
                            # and whose numbering was not.
                            values = values[-1:]
                        drain(dev, values, base=k * per_pulse)
                        if len(samples[dev.letter]) >= target:
                            break
                        if attempt == 0:
                            stop.wait(0.02)
                emit("job", job=job_public())
                next_start += period
                now = time.perf_counter()
                if now < next_start:
                    stop.wait(next_start - now)
                else:
                    stretched += 1
                    next_start = now
            if stretched:
                what = "alternating train" if alternate else "waveform read"
                add_log(None, f"{what}: the host could not keep the "
                              f"{p['period_ms']:g} ms period for {stretched} of "
                              f"{count} pulses (the fetch took longer); the "
                              f"pulse spacing is stretched, the samples inside "
                              f"each pulse are not", "warn")
    finally:
        with IO_LOCK:
            for dev in devs:
                try:
                    dev.smu.abort()
                except smu.SmuError:
                    pass
            for dev in devs:
                try:
                    values = dev.smu.pulse_fetch(meas)
                except smu.SmuError:
                    values = []
                # the final fetch can hold samples the last poll missed: log
                # them too, so the CSV and the plot agree with the instrument
                # (a paced run logs each pulse as it lands, so nothing to do)
                if not paced:
                    drain(dev, values)
            for dev in devs:
                try:
                    dev.smu.write(":SOURce:FUNCtion:SHAPe DC")
                    dev.smu.restore_auto_trigger()
                except smu.SmuError:
                    pass
            if p.get("output_off", True):
                all_outputs(devs, False)

    series = {}
    for dev in devs:
        values = samples[dev.letter]
        rows = logged[dev.letter]
        # A waveform run's numbers describe the pulse itself: the samples taken
        # at the base level between pulses would drag the mean down and make
        # sigma describe the train, not the response.  So only in-pulse samples
        # are scored, and `n` counts those.
        scored = ([r for r in rows
                   if delay * 1e3 <= r["t_ms"] < (delay + width) * 1e3]
                  if layout else rows)
        finite = [r["measured"] for r in scored if r["measured"] is not None]
        stats = {
            "n": len(finite),
            "mean": (sum(finite) / len(finite)) if finite else None,
            "min": min(finite) if finite else None,
            "max": max(finite) if finite else None,
        }
        if len(finite) > 1 and stats["mean"] is not None:
            var = sum((v - stats["mean"]) ** 2 for v in finite) / (len(finite) - 1)
            stats["std"] = var ** 0.5
        else:
            stats["std"] = None
        entry: dict = {"values": values, "stats": stats, "rows": rows}
        if layout:
            def window_stats(part: list[dict]) -> dict:
                got = [r["measured"] for r in part if r["measured"] is not None]
                return {"n": len(got),
                        "mean": (sum(got) / len(got)) if got else None,
                        "min": min(got) if got else None,
                        "max": max(got) if got else None}

            # The three windows the run was asked for, each with the measuring
            # time it covered: what the pulse did *before* the edge, inside it,
            # and after it.  Pre is the pulse delay (the burst starts at the
            # trigger), the pulse is its width, the post tail what is left.
            entry["windows"] = {
                "pre": {**window_stats([r for r in rows
                                        if (delay - pre) * 1e3 <= r["t_ms"]
                                        < delay * 1e3]),
                        "ms": pre * 1e3},
                "pulse": {**window_stats([r for r in rows
                                          if delay * 1e3 <= r["t_ms"]
                                          < (delay + width) * 1e3]),
                          "ms": width * 1e3},
                "post": {**window_stats([r for r in rows
                                         if r["t_ms"] >= (delay + width) * 1e3]),
                         "ms": (layout["window_s"] - delay - width) * 1e3},
            }
        if aclayout:
            # The AC result the run exists for: the two phases averaged, so the
            # answer is an amplitude and a V/I ratio at the excitation
            # frequency rather than a train mean.
            entry["ac"] = pulse_ac_summary(rows, p)
        series[dev.letter] = entry

    if aclayout:
        for letter, entry in series.items():
            ac = entry["ac"]

            def _v(value: Optional[float], unit: str) -> str:
                return "—" if value is None else f"{value:.6g} {unit}"

            add_log(letter, f"AC read {ac['frequency']:g} Hz: "
                            f"{_v(ac['v_ac'], 'V')} / "
                            f"{_v(ac['i_ac'], 'A')} -> "
                            f"{_v(ac['r_ac'], 'Ω')} over "
                            f"{ac['cycles']} cycles", "info")

    emit("pulse_done", run_id=run_id, aborted=stop.is_set(), series=series,
         skew_ms=skew * 1e3, output_off=bool(p.get("output_off", True)))
    LAST_RUN["pulse"] = {
        "run_id": run_id, "source": src, "params": p,
        "series": series, "skew_ms": skew * 1e3, "aborted": stop.is_set(),
    }
    if SESSION:
        SESSION.event(f"pulse {run_id} finished ({len(samples[devs[0].letter])} samples)")


@app.post("/api/jobs/pulse")
def start_pulse(req: PulseRequest) -> dict:
    devs = require_job_targets()
    waveform = str(req.read_mode or "per_pulse").lower() == "waveform"
    ac_mode = str(req.read_mode or "").lower() == "ac"
    # The generator's own floor, measured on this firmware: :SOUR:PULS:WIDTh? MIN
    # answers 50 us.  It binds before the acquire timer does and it is what caps
    # a 50 % square wave at 10 kHz, so it is refused here rather than surfacing
    # as -222 from a run that has already armed the output.
    if req.width_ms * 1e-3 < smu.MIN_PULSE_WIDTH_S - 1e-12:
        raise HTTPException(
            400, f"A {req.width_ms:g} ms pulse is shorter than this generator's "
                 f"{smu.MIN_PULSE_WIDTH_S * 1e6:.0f} us floor: the highest 50 % "
                 f"square wave is "
                 f"{0.5 / smu.MIN_PULSE_WIDTH_S:g} Hz "
                 f"({smu.MIN_PULSE_WIDTH_S * 1e6:g} us wide, "
                 f"{2 * smu.MIN_PULSE_WIDTH_S * 1e6:g} us period)")
    if ac_mode:
        ac_plan = pulse_ac_layout(req.model_dump())
        fastest = 1000.0 / (2.0 * MIN_SAMPLE_INTERVAL_MS)
        if ac_plan["interval_s"] * 1e3 < MIN_SAMPLE_INTERVAL_MS:
            raise HTTPException(
                400, f"{1000.0 / req.period_ms:g} Hz needs a reading every "
                     f"{ac_plan['interval_s'] * 1e6:.4g} us, faster than the "
                     f"{MIN_SAMPLE_INTERVAL_MS * 1e3:g} us floor of the acquire "
                     f"timer: the most this reads is {fastest:g} Hz")
        if req.period_ms <= 0 or req.width_ms <= 0 or req.width_ms >= req.period_ms:
            raise HTTPException(
                400, "The width must be more than 0 and less than the period: "
                     "a square wave needs both phases")
        if req.aperture_ms <= 0:
            raise HTTPException(
                400, "An AC read needs an integration time above zero -- it is "
                     "what averages each phase of the wave")
        if req.count * 2 > MAX_PULSE_SAMPLES:
            raise HTTPException(
                400, f"{req.count} cycles x 2 readings = {req.count * 2}, over "
                     f"the {MAX_PULSE_SAMPLES} cap: read at most "
                     f"{MAX_PULSE_SAMPLES // 2} cycles")
    if waveform:
        if req.pre_ms > 0 or req.post_ms > 0:
            span = req.pre_ms + req.width_ms + req.post_ms
            if span > req.period_ms:
                # This read captures one pulse at a time, each burst starting at
                # its own trigger, so a window cannot run from the first pulse to
                # the last.  The 3-gate card's trace can, and says so in its own
                # words; here the honest thing is to name the limit.
                raise HTTPException(
                    400, f"A single-pulse capture cannot hold pre + width + post "
                         f"= {span:g} ms inside a {req.period_ms:g} ms period: "
                         f"this read takes one pulse at a time, each burst "
                         f"starting at its own trigger. For a baseline before "
                         f"the first pulse and a recovery after the last one, use "
                         f"the 3-Gate card's Continuous readback")
            if req.pre_ms > req.delay_ms:
                # The capture cannot start before the trigger, so the samples
                # that make up the pre window have to be inside the capture.
                raise HTTPException(
                    400, f"The pulse rises {req.delay_ms:g} ms after the trigger, "
                         f"so there is nothing before it for a {req.pre_ms:g} ms "
                         f"pre window. Set Delay to at least {req.pre_ms:g} ms or "
                         f"shorten Pre: the window is measured backwards from the "
                         f"edge, it does not move the pulse")
            if req.delay_ms + req.width_ms + req.post_ms > req.period_ms:
                raise HTTPException(
                    400, f"Delay + width + post = "
                         f"{req.delay_ms + req.width_ms + req.post_ms:g} ms does "
                         f"not fit inside the {req.period_ms:g} ms period")
        if req.interval_ms < MIN_SAMPLE_INTERVAL_MS:
            raise HTTPException(
                400, f"Sample interval must be at least "
                     f"{MIN_SAMPLE_INTERVAL_MS * 1e3:g} ms "
                     f"({MIN_SAMPLE_INTERVAL_MS * 1e6:.0f} us): the acquire "
                     f"timer will not go faster")
        window = req.window_ms or req.width_ms * 1.5
        if window > req.period_ms:
            raise HTTPException(
                400, f"The capture window ({window:g} ms) is longer than the "
                     f"period ({req.period_ms:g} ms); the burst would swallow "
                     f"the next trigger")
        if req.count * pulse_waveform_layout(req.model_dump())["n"] > MAX_PULSE_SAMPLES:
            per_pulse_n = pulse_waveform_layout(req.model_dump())["n"]
            raise HTTPException(
                400, f"{req.count} pulses x {per_pulse_n} samples = "
                     f"{req.count * per_pulse_n} readings, over the "
                     f"{MAX_PULSE_SAMPLES} cap: read at most "
                     f"{max(1, MAX_PULSE_SAMPLES // per_pulse_n)} pulses, or "
                     f"raise the interval so each pulse holds at most "
                     f"{max(1, MAX_PULSE_SAMPLES // req.count)} samples")
    elif not ac_mode and req.aperture_ms > req.width_ms:
        raise HTTPException(400, "Aperture must not be wider than the pulse")
    if req.alternate and ac_mode:
        # Two different excitations, and the AC read already swings between base
        # and peak: refusing is clearer than silently picking one of them.
        raise HTTPException(
            400, "An alternating train and an AC read are two different "
                 "excitations -- the AC read already swings between base and "
                 "peak. Turn Alternate off, or read the train per pulse or as a "
                 "waveform")
    if req.delay_ms + req.width_ms >= req.period_ms:
        raise HTTPException(400, "Pulse delay + width must fit inside the period")
    wire = resolve_wire(req.wire, req.four_wire)
    if wire is not None:
        SETTINGS["four_wire"] = wire
        emit("settings", settings=settings_public())
    params = req.model_dump()
    params["read_mode"] = ("waveform" if waveform
                           else ("ac" if ac_mode else "per_pulse"))
    if waveform:
        # The progress bar counts readings, and a waveform run reads many per
        # pulse: the run is over when every one of them has been logged.
        params["total"] = req.count * pulse_waveform_layout(params)["n"]
    elif ac_mode:
        # Two readings per cycle: one at each phase of the square wave.
        params["total"] = req.count * 2
        params["ac_delay_ms"] = pulse_ac_layout(params)["delay_s"] * 1e3
        params["ac_aperture_ms"] = pulse_ac_layout(params)["aperture_s"] * 1e3
        if abs(req.delay_ms - params["ac_delay_ms"]) > 1e-9:
            add_log(None, f"AC read: the pulse sits at the centre of its "
                          f"period ({params['ac_delay_ms']:.4g} ms), so the "
                          f"{req.delay_ms:g} ms Delay field is not used",
                    "info")
    # Freeze the selection into the run: changing the SMU target mid-run must
    # not silently start pulsing a unit the operator had not armed.
    params["targets"] = [d.letter for d in devs]
    params["four_wire"] = SETTINGS["four_wire"]
    res = start_job("pulse", params, run_pulse, params["targets"])
    add_log(None, f"pulse train on {', '.join(params['targets'])} starting in "
                  f"{SETTINGS['four_wire'] and '4-wire' or '2-wire'}", "info")
    if SESSION:
        SESSION.event(f"pulse start {params}")
    return res


# ---------------------------------------------------------------------------
# 3-gate measurement: one unit drives, the other measures
# ---------------------------------------------------------------------------

MAX_DRIVE_POINTS = 6000       # cap on the emitted gate waveform


def gate_plan(p: dict, continuous: bool = True) -> dict:
    """Resolve the drive schedule and waveform of a 3-gate run.

    Decides three things up front, so the UI can draw the gate drive before the
    first sample lands and the run is not left open-ended:

    * ``window`` -- how long the channel keeps free-running.  By default the
      drive itself bounds it (the pulse train's length, ``count`` reads of a
      constant drive, the sweep's last step); ``span_ms``, when set, is the
      operator asking for a specific stretch of time, and the drive is
      stretched to fill it (more pulses at the same period, or a longer dwell
      per gate step).
    * ``count`` / ``levels`` / ``step_s`` -- the drive schedule those resolve to.
    * ``drive`` -- the programmed gate waveform as (time, level) points, drawn
      above the channel response so a bump can be matched to the pulse that
      caused it.
    """
    mode = str(p["mode"]).lower()
    if continuous:
        # 20 us is the timer floor on this firmware, and a pre/post window a
        # couple of ms long is only measurable well below 1 ms.  The 1 ms floor
        # this used to carry left a 2 ms pulse with two samples in it.
        period_r = max(MIN_SAMPLE_INTERVAL_MS / 1000.0,
                       float(p.get("read_interval_ms") or 20.0) / 1000.0)
        span_s = float(p.get("span_ms") or 0.0) / 1000.0
    else:
        # gated runs are paced by their own interval and always last as long as
        # the drive; the plan is built for the drive waveform only
        period_r = max(1e-3, float(p.get("interval_ms") or 100.0) / 1000.0)
        span_s = 0.0
    count = int(p["count"])
    base = float(p["base"])
    peak = float(p["peak"])
    period = max(1e-9, float(p["period_ms"]) / 1000.0)
    delay = float(p.get("delay_ms") or 0.0) / 1000.0
    width = float(p.get("width_ms") or 0.0) / 1000.0
    levels: list[float] = []
    step_s = 0.0
    drive: list[dict] = []

    if mode == "pulse":
        if span_s > 0:
            # a longer look means a longer train: same period, more pulses
            count = max(1, int(round(span_s / period)))
        levels = [base]
        # Pre and Post are measured *outside* the train: `pre` of baseline before
        # the first pulse, `post` of recovery after the last one.  So the run is
        # pre + the whole train + post, and the gate starts `pre` in.
        pre_s = max(0.0, float(p.get("pre_ms") or 0.0) / 1000.0)
        post_s = max(0.0, float(p.get("post_ms") or 0.0) / 1000.0)
        window = pre_s + count * period + post_s
        plan_pre, plan_post = pre_s, post_s
        stride = max(1, int(math.ceil(count * 4 / MAX_DRIVE_POINTS)))
        drive.append({"x": 0.0, "y": base})
        for k in range(0, count, stride):
            t_on = pre_s + k * period + delay
            if t_on >= window:
                break
            t_off = min(t_on + width, window)
            drive += [{"x": t_on, "y": base}, {"x": t_on, "y": peak},
                      {"x": t_off, "y": peak}, {"x": t_off, "y": base}]
        drive.append({"x": window, "y": base})
    elif mode == "sweep":
        n_steps = max(1, int(p["points"]))
        if str(p.get("sweep_target") or "gate").lower() == "channel":
            # The gate is a bias here, not a ramp: the levels the sweep walks
            # belong to the source-measure card and are stepped in run_gate, so
            # the drive waveform is a flat line at the bias for the whole run.
            levels = [base]
            step_s = max(float(p.get("dwell_ms") or 0.0) / 1000.0, 1e-3)
            window = n_steps * step_s
            drive = [{"x": 0.0, "y": base}, {"x": window, "y": base}]
            return {"period_r": period_r, "span_s": span_s, "count": count,
                    "levels": levels, "step_s": step_s, "n_steps": len(levels),
                    "window": max(window, 1e-3), "drive": drive,
                    "pre_s": 0.0, "post_s": 0.0, "train_s": 0.0}
        levels = ([float(p["start"])] if n_steps == 1 else
                  [float(p["start"])
                   + (float(p["stop"]) - float(p["start"])) * i / (n_steps - 1)
                   for i in range(n_steps)])
        dwell = float(p.get("dwell_ms") or 0.0) / 1000.0
        # Gated: the dwell is exactly what the loop sleeps.  Continuous: the
        # span decides it, and a step must be long enough to fit a read.
        if continuous:
            step_s = ((span_s / n_steps) if (span_s > 0 and n_steps > 1)
                      else max(dwell, period_r))
        else:
            step_s = dwell
        window = n_steps * step_s
        stride = max(1, int(math.ceil(n_steps * 3 / MAX_DRIVE_POINTS)))
        drive.append({"x": 0.0, "y": levels[0]})
        for i in range(0, n_steps, stride):
            t = i * step_s
            drive.append({"x": t, "y": levels[i]})
            drive.append({"x": (i + 1) * step_s, "y": levels[i]})
        drive.append({"x": window, "y": levels[-1]})
    else:                                   # constant drive
        levels = [base]
        window = span_s if span_s > 0 else count * period_r
        drive = [{"x": 0.0, "y": base}, {"x": window, "y": base}]

    if mode != "pulse":
        pre_s, post_s = 0.0, 0.0
    return {"period_r": period_r, "span_s": span_s, "count": count,
            "levels": levels, "step_s": step_s, "n_steps": len(levels),
            "window": max(window, 1e-3), "drive": drive,
            "pre_s": pre_s, "post_s": post_s, "train_s": count * period}


def run_gate(stop: threading.Event) -> None:
    """Drive the gate with one SMU while the other measures the channel.

    Gated readback (the default) is instrument-timed on both units: the driver
    owns its pulse train, the source-measure unit arms a timer acquisition with
    the same period and an acquire delay that centres each integration window
    inside the pulse, so every point is taken *during* the gate pulse without
    host round trips in the loop.  DC mode simply paces spot readings while the
    driver sits at a constant level.

    Continuous readback free-runs the source-measure unit instead: it is read
    back to back (host paced, or in hardware-timer bursts below 20 ms) while the
    gate drive runs on its own schedule, and every sample is stamped with its
    elapsed time.  That is the time-domain view of the channel response -- the
    pulses show up as periodic bumps -- as opposed to one point per pulse.
    """
    p = JOB["params"]
    gate_letter = str(p["gate"]).upper()
    chan_letter = str(p.get("chan") or ("B" if gate_letter == "A" else "A")).upper()
    gate = DEVICES.get(gate_letter)
    chan = DEVICES.get(chan_letter)
    if gate is None or chan is None:
        raise RuntimeError("Unknown device")
    if not (gate.connected and chan.connected):
        raise RuntimeError("The 3-gate measurement needs BOTH units connected "
                           f"(gate {gate_letter}: "
                           f"{'ok' if gate.connected else 'not connected'}, "
                           f"source-measure {chan.letter}: "
                           f"{'ok' if chan.connected else 'not connected'})")
    if gate.idn and gate.idn == chan.idn:
        raise RuntimeError(f"Cards {gate_letter} and {chan.letter} are the same "
                           f"instrument ({gate.idn})")

    mode = str(p["mode"]).lower()
    sweep_target = str(p.get("sweep_target") or "gate").lower()
    # Output curve: the source-measure card walks its own level while the driver
    # parks the gate at `base`.  Everything else here is the transfer/gate-side
    # machinery, so the two flavours of "sweep" only meet at the row they write.
    chan_sweep = mode == "sweep" and sweep_target == "channel"
    continuous = str(p.get("read_mode") or "gated").lower() == "continuous"
    run_id = JOB["id"]
    count = int(p["count"])
    src_gate = "VOLT" if str(p["source"]).upper().startswith("V") else "CURR"
    src_chan = "VOLT" if str(p["chan_source"]).upper().startswith("V") else "CURR"
    meas = "CURR" if src_chan == "VOLT" else "VOLT"
    period = p["period_ms"] / 1000.0
    wire = p.get("four_wire", SETTINGS["four_wire"])
    gate_level = float(p["peak"]) if mode == "pulse" else float(p["base"])
    fast = False
    # Centre of the measuring unit's integration window inside a gate pulse.
    acq_delay = (float(p["delay_ms"]) + float(p["width_ms"]) / 2.0) / 1000.0
    gated_pulse = (not continuous) and mode == "pulse"

    plan = gate_plan(p, continuous)
    # The integration time this run measures with.  A pulse train owns it -- the
    # window has to fit inside the pulse, which is why the tab carries its own
    # Aperture field for that mode -- but a constant or swept drive has no pulse
    # to fit, so the bench's Filtering card decides there, exactly as it does on
    # every other path.  Ignoring it is what made the integration time set in
    # the Filtering card look like it did nothing in a 3-gate run.
    pulse_drive = mode == "pulse"
    if pulse_drive:
        aperture_s = float(p["aperture_ms"]) / 1000.0
        # gated: pulse_config() owns the window and refuses an aperture wider
        # than the pulse.  Continuous: the readback interval is the ceiling.
        spacing = plan["period_r"] if continuous else 0.0
    else:
        aperture_s = bench_aperture_s()
        spacing = (plan["period_r"] if continuous
                   else float(p["interval_ms"]) / 1000.0 if mode == "dc"
                   else float(p.get("dwell_ms") or 0.0) / 1000.0)
    if aperture_s > 0 and spacing > 0 and aperture_s > spacing * 0.9:
        fitted = spacing * 0.8
        add_log(None, f"3-gate: integration time {aperture_s * 1e3:g} ms does not "
                      f"fit the {spacing * 1e3:g} ms sample spacing -- measuring "
                      f"with {fitted * 1e3:g} ms; widen the spacing for a quieter "
                      f"sample", "warn")
        aperture_s = fitted

    def push_filters() -> None:
        """Both cards onto the bench filters, with this run's integration time.

        The pulse train keeps its own aperture (programmed by pulse_config and
        burst_config below); everything else takes the Filtering card's.
        """
        if pulse_drive:
            apply_hardware_filters((gate, chan), with_aperture=False)
        else:
            apply_hardware_filters((gate, chan), aperture_s=aperture_s or None)

    reset_read_filters()
    reset_ac([chan.letter, gate.letter])
    emit("gate_start", run_id=run_id, gate=gate_letter, channel=chan.letter,
         mode=mode, measure=meas, read_mode="continuous" if continuous else "gated",
         span_ms=plan["span_s"] * 1e3,
         drive=plan["drive"], sweep_target=sweep_target,
         aperture_ms=(aperture_s * 1e3) if aperture_s > 0 else None,
         params=p)

    # Everything this run was told, repeated on every gates.csv row.  The row
    # identifies one sample; without this block the file cannot say what was
    # driven, by which unit, with which pulse -- that context only ever landed
    # in events.log, which no spreadsheet opens.  Fields the mode does not use
    # stay empty rather than 0, so a DC run cannot be mistaken for a 0 V pulse.
    ctx: dict[str, Any] = {
        "chan_smu": chan.letter, "gate_smu": gate_letter,
        "meas_func": meas, "drive_mode": mode,
        "read_mode": "continuous" if continuous else "gated",
        "chan_source": src_chan,
        # A channel sweep has no constant channel level to record -- the level
        # per point is the row's x, and the range is in sweep_start/stop -- so
        # the column stays empty instead of repeating a stale number.
        "chan_level": (None if chan_sweep else float(p["chan_level"])),
        "chan_compliance": float(p["chan_compliance"]),
        "gate_source": src_gate, "gate_compliance": float(p["compliance"]),
        "wire": "4W" if wire else "2W",
        "read_interval_ms": plan["period_r"] * 1e3,
        "span_ms": plan["span_s"] * 1e3 or None,
        "window_ms": plan["window"] * 1e3,
        "skew_ms": None,
        # What this run actually integrated over: the Filtering card's setting,
        # or the pulse's own window, or auto (None) -- a filtered CSV cannot be
        # read back without it.
        "aperture_ms": (aperture_s * 1e3) if aperture_s > 0 else None,
    }
    if mode == "pulse":
        ctx.update({"pulse_base": float(p["base"]), "pulse_peak": float(p["peak"]),
                    "pulse_width_ms": float(p["width_ms"]),
                    "pulse_period_ms": float(p["period_ms"]),
                    "pulse_delay_ms": float(p.get("delay_ms") or 0.0),
                    "pulse_aperture_ms": float(p["aperture_ms"]),
                    "pulse_count": count})
    elif mode == "sweep":
        ctx.update({"sweep_start": float(p["start"]),
                    "sweep_stop": float(p["stop"]),
                    "sweep_points": int(p["points"]),
                    "sweep_dwell_ms": float(p["dwell_ms"]),
                    "sweep_target": sweep_target,
                    "gate_bias": float(p["base"]) if chan_sweep else None})

    pulse_delay = float(p.get("delay_ms") or 0.0) / 1000.0
    pulse_width = float(p.get("width_ms") or 0.0) / 1000.0

    def pulse_level_at(t: float) -> float:
        """Gate level the pulse train held at elapsed time ``t``.

        Pulse ``k`` runs from ``pre + k * period + delay`` for ``width``: the
        train is held back by the pre-pulse baseline, so a label computed from
        the delay alone would be out by the whole pre window.  The free-running
        readback used to label every sample with the base level, which drew a
        flat gate trace next to a response that plainly had pulses in it.
        """
        if t < train_start or t >= train_end:
            # before the first pulse (the pre-pulse baseline) or after the last
            # one (the recovery): the train is over, and the modulo would
            # otherwise put the next pulse back at phase 0 forever.
            return float(p["base"])
        phase = (t - train_start - pulse_delay) % period
        return float(p["peak"]) if phase < pulse_width else float(p["base"])

    values: list[float] = []
    rows: list[dict] = []
    skew = 0.0
    first_t: Optional[float] = None
    last_t: Optional[float] = None
    prev_t: Optional[float] = None

    def add_point(volts: float, amps: float, drive: float,
                  t: Optional[float] = None, axis: Optional[float] = None,
                  chan_level: Optional[float] = None) -> dict:
        nonlocal prev_t
        index = len(values)
        # One filter pass per point: what the readout, the measured trace and
        # R show all come from the same filtered V/I pair.  The CSV row is
        # written from the raw pair (see the SESSION block below).
        fv, fi = apply_read_filter(chan.letter, volts, amps)
        m = metrics(fv, fi)
        measured = smu.sane(fi if src_chan == "VOLT" else fv)
        values.append(measured)
        # Every point carries both what the gate was doing (drive) and when it
        # happened (t): the plot picks which one is the horizontal axis, so a
        # run can be read as a time trace or as a transfer curve.  x keeps the
        # mode's natural axis for older readers -- time when the channel is
        # free-running, the driven level otherwise.  A channel sweep passes its
        # own axis: the level the source-measure card was at, which is the x of
        # the output curve it is drawing.
        x = (float(axis) if axis is not None
             else float(t) if (t is not None and continuous) else drive)
        row: dict[str, Any] = {"index": index, "x": x, "measured": measured,
                               "drive": drive, **m}
        if t is not None:
            row["t"] = float(t)
        rows.append(row)
        if SESSION:
            dt_ms = ((t - prev_t) * 1e3
                     if (t is not None and prev_t is not None) else None)
            # The raw pair, and the measured element taken from it: the file
            # must not depend on the display filter.
            raw = metrics(volts, amps)
            raw_measured = smu.sane(raw["amps"] if src_chan == "VOLT"
                                    else raw["volts"])
            extra = dict(ctx)
            extra.update({"gate_level": drive, "measured": raw_measured,
                          "dt_ms": dt_ms,
                          "skew_ms": skew * 1e3 if skew else None,
                          "pulse_index": (int(t // period)
                                          if (mode == "pulse" and t is not None)
                                          else None)})
            # Both cards' commanded pairs at this instant.  The gate unit is
            # never read in a 3-gate run, so its level is the only record of
            # what drove the DUT.
            chan_in = chan.commanded(
                level=(float(p["chan_level"]) if chan_level is None
                       else float(chan_level)),
                func=src_chan, limit=float(p["chan_compliance"]))
            gate_in = gate.commanded(level=drive, func=src_gate,
                                     limit=float(p["compliance"]))
            SESSION.add_gate_point(run_id, "channel", chan.letter, index, x,
                                   raw, now_iso(), t=t, extra=extra,
                                   inputs={"chan_v_set": chan_in[1],
                                           "chan_i_set": chan_in[2],
                                           "gate_v_set": gate_in[1],
                                           "gate_i_set": gate_in[2]})
        if t is not None:
            prev_t = t
        payload: dict[str, Any] = {"run_id": run_id, "role": "channel",
                                   "device": chan.letter, "index": index,
                                   "x": x, "measured": measured,
                                   "drive": drive, **m}
        if t is not None:
            payload["t"] = float(t)
        JOB["progress"] = len(values)
        return payload

    def publish(batch: list[dict]) -> None:
        """One frame per point when they arrive slowly, one batch when fast.

        A 1 ms readback would otherwise push a thousand websocket frames a
        second, each of which re-renders the plot.
        """
        if not batch:
            return
        if len(batch) == 1:
            emit("gate_point", **batch[0])
        else:
            emit("gate_points", run_id=run_id, points=batch)

    def drain(pairs: list[tuple[float, float]], drive: float = gate_level) -> None:
        """Log every sample the instrument holds that we have not seen yet.

        A gated pulse run takes one sample per pulse, so the sample's time is
        the middle of its integration window: pulse ``k`` sits at
        ``k * period + delay + width / 2`` after the measuring unit was armed.
        That is what puts the response on a time axis instead of stacking every
        point at the same gate level.
        """
        start = len(values)
        batch = []
        for offset, (volts, amps) in enumerate(pairs[start:]):
            index = start + offset
            t = (index * period + acq_delay) if gated_pulse else None
            batch.append(add_point(volts, amps, drive, t))
        publish(batch)

    # ---- the measuring card's own square wave -------------------------------
    # A 3-gate run normally only programs the channel's DC level.  With AC in
    # "pulse" mode the card generates its own square wave instead: base/peak are
    # chan_level -/+ the amplitude, the pulse is centred in its period and the
    # acquire timer reads at half the period, so one reading lands at the middle
    # of each phase (see pulse_ac_layout).  The gate card is never touched by it
    # -- it already holds the level this run programmed -- which is what makes
    # the channel's amplitude measurable against a known gate bias.
    chan_ac = (str(p.get("chan_ac_mode") or "sine").lower() == "pulse"
               and ac_enabled([chan.letter]))
    ac_steps: list[dict] = []
    # When the gate's train begins, measured from the run's t0: the pre-pulse
    # baseline is sampled first, so the first pulse rises `pre + delay` in.
    train_start = max(0.0, float(p.get("pre_ms") or 0.0) / 1000.0)
    train_end = train_start + int(p["count"]) * max(1e-9, float(p["period_ms"]) / 1000.0)

    def ac_plan(cycles: int) -> dict:
        """Geometry of one square-wave train on the measuring card."""
        f_hz = float(AC[chan.letter]["frequency"])
        bench = bench_aperture_s()
        width_ms = 500.0 / f_hz                     # 50 % duty
        # The Filtering card owns the integration time, as it does on every path
        # that is not a gate pulse; with it left on auto, half a phase is a
        # sensible window and still leaves the edges out of the reading.
        asked = (bench * 1e3) if bench > 0 else width_ms / 2.0
        return pulse_ac_layout({"period_ms": 1000.0 / f_hz,
                                "width_ms": width_ms,
                                "count": cycles,
                                "aperture_ms": asked})

    def channel_square(cycles: int, drive: float, t_start: float,
                       axis: Optional[float] = None,
                       configure: bool = True,
                       gate_fn: Optional[Any] = None,
                       on_armed: Optional[Any] = None) -> list[dict]:
        """One square-wave train on the measuring card; both phases logged.

        Returns one AC summary per gate level the run held (a constant drive
        gives exactly one).  ``gate_fn(t)`` labels each reading with the gate
        level in force at that instant -- that is what lets a square wave ride a
        gate pulse train: the cycles that fall inside a pulse and the ones that
        fall between pulses become two separate amplitude measurements instead of
        one smeared over both levels.  ``on_armed`` runs right after the channel
        is armed, which is where the gate's train has to be started.
        """
        plan_ac = ac_plan(cycles)
        level = float(p["chan_level"])
        amp = float(AC[chan.letter]["amplitude"])
        if configure:
            with IO_LOCK:
                chan.smu.pulse_config(
                    src_chan, level - amp, level + amp,
                    plan_ac["width_s"], plan_ac["period_s"],
                    plan_ac["delay_s"], plan_ac["aperture_s"],
                    float(p["chan_compliance"]), cycles,
                    acq_delay_s=0.0, wire=wire, samples_per_pulse=1,
                    sample_interval_s=plan_ac["interval_s"],
                    readings_total=plan_ac["n"])
        with IO_LOCK:
            chan.smu.pulse_start()
        if on_armed is not None:
            on_armed()
        want = plan_ac["n"]
        pairs: list[tuple[float, float]] = []
        deadline = time.perf_counter() + cycles * plan_ac["period_s"] + 0.5
        while time.perf_counter() < deadline and not stop.is_set():
            with IO_LOCK:
                volts, amps = chan.smu.fetch_arrays(
                    wait_s=cycles * plan_ac["period_s"] + 2.0)
            n = min(len(volts), len(amps))
            if n > len(pairs):
                pairs = list(zip(volts[:n], amps[:n]))
            if len(pairs) >= want:
                break
            stop.wait(0.02)
        groups: dict[float, list[dict]] = {}
        batch = []
        for j, (volts, amps) in enumerate(pairs[:want]):
            # Reading j lands (j+1) intervals after the trigger: the centre of
            # the high phase for even j and of the low phase for odd j.
            t = (j + 1) * plan_ac["interval_s"]
            phase = level + amp if j % 2 == 0 else level - amp
            gate_at = float(drive) if gate_fn is None else float(gate_fn(t))
            groups.setdefault(round(gate_at, 9), []).append(
                {"sample": j % 2, "volts": volts, "amps": amps})
            batch.append(add_point(volts, amps, gate_at, t_start + t,
                                   axis=(axis if axis is not None
                                         else t_start + t),
                                   chan_level=phase))
        publish(batch)
        out: list[dict] = []
        for gate_at, rows_g in groups.items():
            summary = pulse_ac_summary(rows_g,
                                       {"period_ms": plan_ac["period_s"] * 1e3})
            summary["gate"] = gate_at
            summary["cycles"] = len(rows_g) // 2
            out.append(summary)
        return out

    # How long the gate's pulse train lasts: a gated read fetches its whole
    # buffer at the end, so the command patience has to cover it.
    train_s = 0.0
    # How many acquisitions the free-running readback needed: more than one
    # means the buffer was too small for the whole window, and the samples
    # taken while it re-armed are missing from the record.
    arms = 1
    # What each card carried *before* this run borrowed it -- its own
    # source/measure setting, the one the Source/Measure tab applied.  A gate
    # run programs both cards (the channel with the gate's chan_source/level/
    # limit, the driver with the gate waveform), and without this the card is
    # simply left there: the Measure tab keeps showing "0.5 V, 20 mA limit"
    # while the instrument sits at 1 mA / 2 V, and the next Measure reads the
    # gate's channel setting instead of its own.  Every measurement type owns
    # its own setting, so the run hands the cards back on the way out.
    own: dict[str, dict[str, Any]] = {
        dev.letter: {"source": dev.source, "level": dev.level,
                     "compliance": dev.compliance, "auto_range": dev.auto_range}
        for dev in (gate, chan)
    }
    try:
        if continuous:
            period_r = plan["period_r"]
            span_s = plan["span_s"]
            count = plan["count"]
            levels = plan["levels"]
            step_s = plan["step_s"]
            window = plan["window"]
            # a span stretches the train, so the programmed pulse count is the
            # plan's, not the number in the form
            if mode == "pulse":
                ctx["pulse_count"] = count

            # ONE acquisition for the whole window whenever the reading buffer
            # can hold it: :FETCh:ARRay? only answers when the burst it fetches
            # is over (measured), so a split means a re-arm, and the samples
            # taken while the buffer is re-armed are never measured.  The
            # buffer holds 100 000 samples (verified: :TRIG:ACQ:COUNt clamps
            # there), which at 2 ms is a 200 s window in one go.
            #
            # The fetch is given the patience to cover the whole burst
            # (fetch_arrays(wait_s=...)), which is what makes a long span work
            # at all: before that, any span longer than the command timeout
            # died with VI_ERROR_TMO -- exactly "over 10000 ms does not work".
            want = int(window / period_r) + 2
            arms = max(1, int(math.ceil(want / chan.smu.SAMPLE_LIMIT)))
            arm_count = max(MIN_FAST_CHUNK,
                            min(want, chan.smu.SAMPLE_LIMIT, 200_000))
            # A square wave on the measuring card owns that card's trigger model:
            # its pulse train *is* the acquisition, so the readback is clocked by
            # the instrument at the requested interval instead of being paced by
            # the host.  That is the trace of the wave -- many points per cycle
            # rather than the two the gated read takes.
            wave = (ac_plan(max(1, int(window * float(AC[chan.letter]["frequency"]))))
                    if chan_ac else None)
            wave_level = float(p["chan_level"])
            wave_amp = float(AC[chan.letter]["amplitude"]) if chan_ac else 0.0
            if wave:
                fast = True
            else:
                fast = (period_r < FAST_INTERVAL_MS
                        and arm_count >= MIN_FAST_CHUNK)
            if fast and arms > 1:
                # Only a run that cannot fit one record is split; say so,
                # because the gap at each re-arm is a real hole in the data.
                gap_ms = plan["period_r"] * 1e3 * 60
                add_log(None, f"3-gate: {int(window / period_r)} samples do not "
                              f"fit the {chan.smu.SAMPLE_LIMIT} sample reading "
                              f"buffer -- re-arming every chunk, expect a gap "
                              f"of roughly {gap_ms:.0f} ms of samples per "
                              f"boundary", "warn")
                ctx["window_ms"] = plan["window"] * 1e3
            JOB["total"] = (count if (mode == "dc" and span_s <= 0)
                            else max(1, int(window / period_r)))
            emit("job", job=job_public())
            add_log(None, f"3-gate: channel on {chan.letter} read continuously "
                          f"every {period_r * 1e3:g} ms "
                          f"({'timer bursts' if fast else 'host paced'})", "info")
            if mode == "pulse" and count != int(p["count"]):
                # A span stretches the train, so the number of pulses on the form
                # is not the number that runs.  Say which one won.
                add_log(None, f"3-gate: the {plan['span_s'] * 1e3:g} ms span makes "
                              f"{count} gate pulses at {period * 1e3:g} ms -- the "
                              f"{int(p['count'])} in the form is replaced, the "
                              f"period is not", "warn")

            def arm_channel(count: int) -> None:
                """(Re)arm the channel: the wave's train, or the readback burst."""
                with IO_LOCK:
                    if wave:
                        chan.smu.pulse_config(
                            src_chan, wave_level - wave_amp, wave_level + wave_amp,
                            wave["width_s"], wave["period_s"], wave["delay_s"],
                            wave["aperture_s"], float(p["chan_compliance"]),
                            max(1, int(window * float(AC[chan.letter]["frequency"]))),
                            acq_delay_s=0.0, wire=wire, samples_per_pulse=1,
                            sample_interval_s=period_r, readings_total=count)
                        chan.smu.pulse_start()
                    else:
                        chan.smu.burst_config(meas, period_r, count,
                                              aperture_s=aperture_s or None)
                        chan.smu.burst_start()

            with IO_LOCK:
                chan.smu.configure(src_chan, float(p["chan_level"]),
                                   float(p["chan_compliance"]), wire=wire)
                if mode == "pulse":
                    gate.smu.pulse_config(
                        src_gate, float(p["base"]), float(p["peak"]),
                        p["width_ms"] / 1000.0, period, p["delay_ms"] / 1000.0,
                        p["aperture_ms"] / 1000.0, float(p["compliance"]), count,
                        wire=wire)
                else:
                    gate.smu.configure(src_gate, levels[0],
                                       float(p["compliance"]), wire=wire)
                if wave:
                    apply_hardware_filters((gate, chan), with_aperture=False)
                else:
                    push_filters()
                all_outputs([gate, chan], True)
            if fast:
                arm_channel(arm_count)

            t0 = time.perf_counter()
            cur_level = levels[0]
            # Which level was in force at a given instant.  A stepped drive is
            # labelled from this rather than from the level at fetch time, so a
            # sample that landed before a step keeps its own step's level.
            applied: list[tuple[float, float]] = [(0.0, levels[0])]
            arm_offset = 0.0
            consumed = 0
            if mode == "pulse":
                # The train is hardware timed: one INIT runs all `count` pulses.
                # Pre is the baseline *before* the first pulse, so the train is
                # held back by `pre` while the channel is already sampling.
                if plan.get("pre_s"):
                    stop.wait(plan["pre_s"])
                with IO_LOCK:
                    gate.smu.write(":INITiate")
            next_step = 1
            deadline = t0 + window
            job_tick = 0
            last_fetch = 0.0

            def sample_step(t: float) -> float:
                """Which gate level a stepped drive held at elapsed time ``t``."""
                level = applied[0][1]
                for at, value in applied:
                    if at <= t + 1e-9:
                        level = value
                    else:
                        break
                return level

            def drain_arrays(volts: list[float], amps: list[float]) -> None:
                """Label and publish every array sample not yet published.

                ``consumed`` is how much of the armed buffer has been taken; a
                fetch returns the whole buffer every time, so the new samples are
                the tail.  The drive label comes from the schedule, not from the
                level in force at fetch time, so a sample that landed before a
                gate step keeps its own step's level.
                """
                nonlocal consumed, first_t, last_t
                n = min(len(volts), len(amps))
                if n < consumed:
                    consumed = 0          # buffer cleared under us
                batch = []
                for k in range(consumed, n):
                    t = arm_offset + k * period_r
                    if t >= window - 1e-12:
                        # The arm carries a sample or two past the window (it is
                        # sized `window / interval + 2`); the trace has to end
                        # where the drive does, not one sample past it.
                        break
                    level = pulse_level_at(t) if mode == "pulse" else sample_step(t)
                    sample_wave = None
                    if wave:
                        phase = (t - wave["delay_s"]) % wave["period_s"]
                        sample_wave = (wave_level + wave_amp
                                       if phase < wave["width_s"]
                                       else wave_level - wave_amp)
                    batch.append(add_point(volts[k], amps[k], level, t,
                                           chan_level=sample_wave))
                    if first_t is None:
                        first_t = t
                    last_t = t
                consumed = n
                publish(batch)

            while not stop.is_set():
                now = time.perf_counter()
                if mode == "sweep":
                    # gate steps are on their own schedule; a slow readback
                    # delays a read, never the step
                    while (next_step < len(levels)
                           and now - t0 >= next_step * step_s):
                        with IO_LOCK:
                            gate.smu.set_level(levels[next_step])
                        cur_level = levels[next_step]
                        applied.append((now - t0, cur_level))
                        gate_level = cur_level
                        next_step += 1
                    if next_step >= len(levels) and now >= deadline:
                        break
                elif mode == "dc" and span_s <= 0:
                    if len(values) >= count:
                        break
                elif now - t0 >= window:
                    break

                if fast:
                    if now - last_fetch < 0.02:
                        time.sleep(0.002)
                        continue
                    last_fetch = now
                    with IO_LOCK:
                        echo_quiet(True)
                        try:
                            # patience covers the arm currently in flight
                            volts, amps = chan.smu.fetch_arrays(
                                wait_s=arm_count * period_r + 2.0)
                        finally:
                            echo_quiet(False)
                    n = min(len(volts), len(amps))
                    if n and all(smu.sane(v) is None and smu.sane(a) is None
                                 for v, a in zip(volts[:n], amps[:n])):
                        # The array fetch answered the no-reading sentinel for
                        # everything: this firmware is not filling its buffer
                        # for this trigger model.  Fall back to one :READ? per
                        # sample instead of publishing nonsense.
                        raise smu.SmuError(
                            "the instrument returned no readings for the timer "
                            "acquisition (buffer empty)")
                    drain_arrays(volts, amps)
                    if n >= arm_count:
                        # Buffer full: re-arm for what is left of the window,
                        # not for a whole chunk -- a fixed count overran the
                        # span (a 9 s run published 10 s of samples) because
                        # the fetch waits for the burst it fetches.
                        left = window - (time.perf_counter() - t0)
                        if left < period_r * MIN_FAST_CHUNK:
                            break
                        arm_count = max(MIN_FAST_CHUNK,
                                        min(int(left / period_r) + 1, arm_count))
                        arm_channel(arm_count)
                        arm_offset = time.perf_counter() - t0
                        consumed = 0
                else:
                    with IO_LOCK:
                        volts, amps = chan.smu.measure_both()
                    t = time.perf_counter() - t0
                    level = (pulse_level_at(t) if mode == "pulse"
                             else applied[-1][1])
                    publish([add_point(volts, amps, level, t)])
                    if first_t is None:
                        first_t = t
                    last_t = t
                    delay = period_r - (time.perf_counter() - now)
                    if stop.wait(max(0.0, delay)):
                        break

                job_tick += 1
                if job_tick % 10 == 0:
                    emit("job", job=job_public())

            # One last fetch.  The loop leaves when the window is up, and the
            # samples acquired since its last fetch are still in the buffer --
            # a 50 ms window at 1 ms published 43 points, so the response trace
            # stopped short while the drive strip kept drawing pulses to 50 ms.
            # What is taken has to stay inside the window: the arm covers it.
            if fast and not stop.is_set():
                with IO_LOCK:
                    echo_quiet(True)
                    try:
                        volts, amps = chan.smu.fetch_arrays(wait_s=0.5)
                    except smu.SmuError:
                        volts, amps = [], []
                    finally:
                        echo_quiet(False)
                drain_arrays(volts, amps)
                emit("job", job=job_public())

            if mode == "sweep":
                gate_level = levels[-1] if levels else gate_level

        elif mode == "pulse":
            # How long the gate's train lasts.  A square wave on the measuring
            # card runs across the same wall time, so its cycles are grouped by
            # the gate level in force when each one was integrated.
            train_s = count * period
            ac_cycles = 0
            if chan_ac:
                ac_hz = float(AC[chan.letter]["frequency"])
                ac_cycles = max(1, int(train_s * ac_hz))
                plan_ac = ac_plan(ac_cycles)
                JOB["total"] = max(1, plan_ac["n"])
                add_log(None, f"3-gate: {chan.letter} drives a {ac_hz:g} Hz square "
                              f"wave (+/-{float(AC[chan.letter]['amplitude']):g}) "
                              f"across {count} gate pulses "
                              f"({ac_cycles} cycles); its readings are split by "
                              f"the gate level they landed in", "info")
            with IO_LOCK:
                gate.smu.pulse_config(
                    src_gate, float(p["base"]), float(p["peak"]),
                    p["width_ms"] / 1000.0, period, p["delay_ms"] / 1000.0,
                    p["aperture_ms"] / 1000.0, p["compliance"], count, wire=wire)
                if chan_ac:
                    apply_hardware_filters((gate, chan), with_aperture=False)
                    all_outputs([gate, chan], True)
                    gate_armed: list[float] = []

                    def arm_gate() -> None:
                        """Start the gate train right after the channel's clock."""
                        with IO_LOCK:
                            at = time.perf_counter()
                            gate.smu.write(":INITiate")
                            at2 = time.perf_counter()
                        gate_armed.extend([at, at2])

                    ac_steps.extend(channel_square(
                        ac_cycles, 0.0, 0.0, axis=None, configure=True,
                        gate_fn=pulse_level_at, on_armed=arm_gate))
                    # The gate starts this much later than the channel's clock;
                    # that offset is what the labels cannot correct for.
                    if len(gate_armed) == 2:
                        skew = gate_armed[1] - gate_armed[0]
                    emit("job", job=job_public())
                else:
                    chan.smu.configure(src_chan, float(p["chan_level"]),
                                       float(p["chan_compliance"]), wire=wire)
                    chan.smu.burst_config(
                        meas, interval_s=period, count=count,
                        aperture_s=aperture_s or None,
                        acq_delay_s=(p["delay_ms"] / 1000.0
                                     + p["width_ms"] / 2000.0))
                    push_filters()
                    all_outputs([gate, chan], True)
                    # Arm the measuring unit first: its timer must be running
                    # before the first gate pulse, and the start skew is what
                    # limits how narrow a pulse can still be caught.
                    marks = [time.perf_counter()]
                    chan.smu.write(":INITiate")
                    marks.append(time.perf_counter())
                    gate.smu.write(":INITiate")
                    marks.append(time.perf_counter())
                    # Time between the two :INIT commands: the first pulse starts
                    # this much later than the measuring unit's sample clock.
                    skew = marks[-1] - marks[-2]

                    deadline = time.perf_counter() + train_s + 0.5
                    while time.perf_counter() < deadline and not stop.is_set():
                        with IO_LOCK:
                            volts, amps = chan.smu.fetch_arrays(
                                wait_s=train_s + 2.0)
                        drain(list(zip(volts, amps)))
                        emit("job", job=job_public())
                        time.sleep(0.08)
        elif mode == "dc":
            with IO_LOCK:
                gate.smu.configure(src_gate, float(p["base"]),
                                   float(p["compliance"]), wire=wire)
                chan.smu.configure(src_chan, float(p["chan_level"]),
                                   float(p["chan_compliance"]), wire=wire)
                # A square wave on the measuring card owns its own integration
                # time, as a gate pulse does; the gate card still takes the
                # bench filters.
                if chan_ac:
                    apply_hardware_filters((gate, chan), with_aperture=False)
                else:
                    push_filters()
                all_outputs([gate, chan], True)
            step = float(p["interval_ms"]) / 1000.0
            t0 = time.perf_counter()
            if chan_ac:
                # The gate holds one bias for the whole block, so the channel's
                # amplitude is measured against a known gate level.  `count`
                # counts *cycles* here (two readings each), and the whole block
                # is one instrument-timed acquisition.
                JOB["total"] = max(1, count * 2)
                emit("job", job=job_public())
                add_log(None, f"3-gate: {chan.letter} drives a "
                              f"{float(AC[chan.letter]['frequency']):g} Hz square "
                              f"wave (+/-{float(AC[chan.letter]['amplitude']):g}) "
                              f"around {float(p['chan_level']):g} over "
                              f"{count} cycles while {gate_letter} holds the gate "
                              f"at {float(p['base']):g}", "info")
                ac_steps.extend(channel_square(count, gate_level, 0.0,
                                               axis=None))
            else:
                for index in range(count):
                    if stop.is_set():
                        break
                    time.sleep(step)
                    with IO_LOCK:
                        # One point further along the measuring card's sine,
                        # riding on the level this run programmed for it -- not
                        # on whatever the Source/Measure tab left behind.  The
                        # gate driver is never stepped: its level is the run's,
                        # and it stays there.
                        sine = ac_step(chan, offset=float(p["chan_level"]),
                                       source=src_chan)
                        volts, amps = chan.smu.measure_both()
                    publish([add_point(volts, amps,
                                       gate_level,
                                       time.perf_counter() - t0,
                                       chan_level=sine)])
                    emit("job", job=job_public())
        else:  # sweep: hold the measuring side, step the driver's level
            x_start, x_stop = float(p["start"]), float(p["stop"])
            n = max(1, int(p["points"]))
            xs = ([x_start] if n == 1 else
                  [x_start + (x_stop - x_start) * i / (n - 1) for i in range(n)])
            dwell = float(p["dwell_ms"]) / 1000.0
            t0 = time.perf_counter()
            if chan_sweep:
                # Output curve (Id-Vd at a fixed gate bias): the driver parks
                # the gate at `base` and the source-measure card walks its own
                # level, reading the channel at every step -- the I-V sweep tab's
                # measurement with a gate bias on the DUT.
                bias = float(p["base"])
                with IO_LOCK:
                    gate.smu.configure(src_gate, bias, float(p["compliance"]),
                                       wire=wire)
                    chan.smu.configure(src_chan, xs[0],
                                       float(p["chan_compliance"]), wire=wire)
                    push_filters()
                    all_outputs([gate, chan], True)
                for x in xs:
                    if stop.is_set():
                        break
                    with IO_LOCK:
                        chan.smu.set_level(x)
                    # settle outside the lock so the UI keeps polling while a
                    # long dwell runs
                    if dwell > 0:
                        time.sleep(dwell)
                    with IO_LOCK:
                        volts, amps = chan.smu.measure_both()
                    publish([add_point(volts, amps, bias,
                                       time.perf_counter() - t0, axis=x,
                                       chan_level=x)])
                    emit("job", job=job_public())
                gate_level = bias
            else:
                with IO_LOCK:
                    gate.smu.configure(src_gate, x_start, float(p["compliance"]),
                                       wire=wire)
                    chan.smu.configure(src_chan, float(p["chan_level"]),
                                       float(p["chan_compliance"]), wire=wire)
                    if chan_ac:
                        apply_hardware_filters((gate, chan), with_aperture=False)
                    else:
                        push_filters()
                    all_outputs([gate, chan], True)
                if chan_ac:
                    # One square-wave block per gate step: the response at the
                    # excitation frequency for every gate bias, which is the AC
                    # version of the transfer curve.  The train is programmed
                    # once and re-armed for each step.
                    cycles = int(p.get("chan_ac_cycles") or 20)
                    JOB["total"] = max(1, len(xs) * cycles * 2)
                    emit("job", job=job_public())
                    add_log(None, f"3-gate: {chan.letter} drives a "
                                  f"{float(AC[chan.letter]['frequency']):g} Hz "
                                  f"square wave (+/-"
                                  f"{float(AC[chan.letter]['amplitude']):g}) around "
                                  f"{float(p['chan_level']):g}, {cycles} cycles per "
                                  f"gate step over {len(xs)} points", "info")
                first_step = True
                for x in xs:
                    if stop.is_set():
                        break
                    with IO_LOCK:
                        gate.smu.set_level(x)
                    # settle outside the lock so the UI keeps polling while a
                    # long dwell runs
                    if dwell > 0:
                        time.sleep(dwell)
                    if chan_ac:
                        ac_steps.extend(channel_square(
                            int(p.get("chan_ac_cycles") or 20), x,
                            time.perf_counter() - t0, axis=x,
                            configure=first_step))
                        first_step = False
                        emit("job", job=job_public())
                        continue
                    with IO_LOCK:
                        volts, amps = chan.smu.measure_both()
                    publish([add_point(volts, amps, x, time.perf_counter() - t0)])
                    emit("job", job=job_public())
                gate_level = xs[-1] if xs else gate_level
    finally:
        with IO_LOCK:
            for dev in (chan, gate):
                try:
                    dev.smu.abort()
                except smu.SmuError:
                    pass
            if continuous and fast:
                try:
                    chan.smu.burst_cleanup()
                except smu.SmuError:
                    pass
            if mode == "pulse" and not continuous:
                try:
                    volts, amps = chan.smu.fetch_arrays(wait_s=train_s + 2.0)
                    drain(list(zip(volts, amps)))
                except smu.SmuError:
                    pass
            for dev in (chan, gate):
                try:
                    dev.smu.write(":SOURce:FUNCtion:SHAPe DC")
                    dev.smu.restore_auto_trigger()
                except smu.SmuError:
                    pass
            # Give the cards back: each one returns to the source/measure
            # setting it carried before the run, so the Measure tab and the
            # instrument agree again and the next single measurement is taken
            # under its own function, level and limit.  The sensing mode is
            # left alone -- 2W/4W is a bench setting the tabs follow, not a
            # per-measurement one (the run has already published its choice).
            back: list[str] = []
            for dev in (gate, chan):
                setting = own.get(dev.letter)
                if not setting:
                    continue
                try:
                    dev.smu.configure(setting["source"], setting["level"],
                                      setting["compliance"],
                                      auto_range=setting["auto_range"],
                                      filters=hardware_filters())
                    dev.smu.check()
                    back.append(f"{dev.letter}: {setting['source']} "
                                f"{setting['level']:g}, limit "
                                f"{setting['compliance']:g}")
                except smu.SmuError as exc:
                    add_log(None, f"3-gate: {dev.letter} could not be handed "
                                  f"back to its source/measure setting: {exc}",
                            "warn")
            if back:
                add_log(None, "3-gate: handed back to source/measure ("
                              + "; ".join(back) + ")", "info")
            if p.get("output_off", True):
                all_outputs([gate, chan], False)

    finite = [v for v in values if v is not None]
    note_pinned_samples()
    stats = {
        "n": len(values),
        "mean": (sum(finite) / len(finite)) if finite else None,
        "min": min(finite) if finite else None,
        "max": max(finite) if finite else None,
    }
    if len(finite) > 1 and stats["mean"] is not None:
        var = sum((v - stats["mean"]) ** 2 for v in finite) / (len(finite) - 1)
        stats["std"] = var ** 0.5
    else:
        stats["std"] = None

    # Spacing the free-running readback actually achieved -- a requested 1 ms
    # that the link cannot carry should show up as such.
    achieved_ms = None
    if continuous and first_t is not None and last_t is not None and len(values) > 1:
        achieved_ms = (last_t - first_t) / (len(values) - 1) * 1e3

    # The two clocks are independent, so the integration window can only be
    # trusted to sit inside the pulse while the start skew is a small fraction
    # of the width.  Say so instead of publishing points that may be base-level.
    warning = ""
    if continuous and arms > 1:
        warning = (f"the buffer was re-armed {arms - 1} time(s): the samples "
                   f"taken while it re-armed are not in this record (the "
                   f"instrument holds {chan.smu.SAMPLE_LIMIT} samples per "
                   f"acquisition)")
    if not values:
        warning = ("no samples came back: check the trigger model on the "
                   "measuring unit" if not continuous else
                   "no samples came back: check the source-measure unit")
    elif mode == "pulse" and not continuous and \
            skew * 1e3 > max(p["width_ms"] / 2.0, 0.05):
        warning = (f"start skew {skew * 1e3:.2f} ms is wider than half the "
                   f"pulse ({p['width_ms']:.2f} ms): the integration window may "
                   f"miss the pulse -- lengthen the pulse or the gate delay")
    elif mode == "pulse" and not continuous and stats["max"] is not None \
            and stats["min"] is not None \
            and abs(stats["max"] - stats["min"]) < 1e-12 * max(1.0, abs(stats["max"])):
        warning = ("every point reads the same value: either the DUT does not "
                   "respond to the gate, or the window is sampling the base "
                   "level -- check the wiring and the gate delay")

    series = {"channel": {"device": chan.letter, "values": values,
                          "stats": stats, "rows": rows}}
    if (continuous and mode == "pulse"
            and (float(p.get("pre_ms") or 0) > 0
                 or float(p.get("post_ms") or 0) > 0)):
        # Pre is the baseline before the first pulse and Post the recovery after
        # the last one: the run is pre + the whole train + post, so the windows
        # are cut at the train's ends, not around every edge.
        pre_s = float(p.get("pre_ms") or 0.0) / 1000.0
        post_s = float(p.get("post_ms") or 0.0) / 1000.0
        train_s = plan["train_s"]
        peak_level = float(p["peak"])
        base_level = float(p["base"])
        head = [r for r in rows if (r.get("t") or 0.0) < pre_s]
        tail = [r for r in rows if (r.get("t") or 0.0) >= pre_s + train_s]
        body = [r for r in rows if pre_s <= (r.get("t") or 0.0) < pre_s + train_s]
        high = [r for r in body if abs(r.get("drive", 0.0) - peak_level)
                < abs(base_level - peak_level) / 2.0]
        series["channel"]["windows"] = {
            "pre": {**_window_stats(head), "ms": pre_s * 1e3},
            "pulse": {**_window_stats(high), "ms": plan["count"] * p["width_ms"]},
            "post": {**_window_stats(tail), "ms": post_s * 1e3},
        }
    if ac_steps:
        # The square-wave blocks this run measured: one summarised block for a
        # constant gate, one per step for a gate sweep.  The rows already hold
        # every phase; this is the answer the run exists for.
        series["channel"]["ac"] = ac_steps[0] if len(ac_steps) == 1 else {
            "frequency": ac_steps[0]["frequency"], "cycles": ac_steps[0]["cycles"],
            "blocks": ac_steps}
        for step in ac_steps:
            where = (f"at gate {step['gate']:g} " if len(ac_steps) > 1 else "")
            add_log(chan.letter,
                    f"AC {where}{step['frequency']:g} Hz: "
                    f"{step['v_ac'] if step['v_ac'] is None else round(step['v_ac'], 9)} V / "
                    f"{step['i_ac'] if step['i_ac'] is None else round(step['i_ac'], 12)} A -> "
                    f"{step['r_ac'] if step['r_ac'] is None else round(step['r_ac'], 6)} ohm "
                    f"over {step['cycles']} cycles", "info")
    emit("gate_done", run_id=run_id, aborted=stop.is_set(), series=series,
         gate=gate_letter, mode=mode, measure=meas, skew_ms=skew * 1e3,
         read_mode="continuous" if continuous else "gated",
         achieved_ms=achieved_ms, span_ms=plan["span_s"] * 1e3,
         drive=plan["drive"], sweep_target=sweep_target,
         aperture_ms=(aperture_s * 1e3) if aperture_s > 0 else None,
         chan_ac_mode=(str(p.get("chan_ac_mode") or "sine").lower()
                       if ac_steps else None),
         warning=warning, output_off=bool(p.get("output_off", True)))
    LAST_RUN["gate"] = {
        "run_id": run_id, "gate": gate_letter, "channel": chan.letter,
        "mode": mode, "measure": meas, "params": p, "series": series,
        "skew_ms": skew * 1e3, "aborted": stop.is_set(), "warning": warning,
        "read_mode": "continuous" if continuous else "gated",
        "achieved_ms": achieved_ms,
        "span_ms": plan["span_s"] * 1e3,
        "aperture_ms": (aperture_s * 1e3) if aperture_s > 0 else None,
        "drive": plan["drive"],
        "sweep_target": sweep_target,
        "chan_ac": (ac_steps[0] if len(ac_steps) == 1 else
                    ({"blocks": ac_steps} if ac_steps else None)),
        "chan_ac_mode": str(p.get("chan_ac_mode") or "sine").lower(),
    }
    if SESSION:
        SESSION.event(f"gate {run_id} finished ({len(values)} points, "
                      f"{gate_letter} drove)")


@app.post("/api/jobs/gate")
def start_gate(req: GateRequest) -> dict:
    devs = require_both_units()
    if len(devs) < 2:
        raise HTTPException(409, "The 3-gate measurement needs both units "
                                 "connected")
    gate_letter = req.gate.strip().upper()
    if gate_letter not in ("A", "B"):
        raise HTTPException(400, "gate must be A or B")
    # The source-measure card decides the driver: naming it explicitly is the
    # clearer of the two, so it wins over the defaulted `gate` field.
    chan_letter = req.chan.strip().upper()
    if chan_letter:
        if chan_letter not in ("A", "B"):
            raise HTTPException(400, "chan must be A or B")
        gate_letter = "B" if chan_letter == "A" else "A"
    else:
        chan_letter = "B" if gate_letter == "A" else "A"
    if req.mode.lower() not in ("pulse", "dc", "sweep"):
        raise HTTPException(400, "mode must be pulse, dc or sweep")
    read_mode = (req.read_mode or "gated").strip().lower()
    if read_mode not in ("gated", "continuous"):
        raise HTTPException(400, "read_mode must be gated or continuous")
    sweep_target = (req.sweep_target or "gate").strip().lower()
    if sweep_target not in ("gate", "channel"):
        raise HTTPException(400, "sweep_target must be gate or channel")
    if req.mode.lower() != "sweep":
        sweep_target = "gate"
    elif sweep_target == "channel" and read_mode == "continuous":
        # An output curve is one point per step by construction: free-running
        # the card while it is also walking its own level would mix two clocks
        # and two axes into one trace.
        raise HTTPException(400, "a channel sweep reads one point per step: "
                                 "use read_mode gated")
    if req.mode.lower() == "sweep" and req.points < 1:
        raise HTTPException(400, "a gate sweep needs at least one point")
    # AC belongs to the measuring card only.  The gate driver's level is what
    # this run programs -- constant, stepped, or a pulse train -- so a sine on
    # top of it would measure the generator, not the DUT.  Refuse the request
    # rather than silently drop it (the panel no longer offers it there).
    # A request that merely echoes the field back off sends nothing to refuse.
    if bool(req.gate_ac) or (req.gate_ac_amplitude or 0.0) > 0.0:
        raise HTTPException(
            400, f"AC is available on the measuring card ({chan_letter}) only: "
                 f"the gate driver ({gate_letter}) carries the level this run "
                 f"programs, so there is nothing there for a sine to ride on")
    # The run carries its own AC setting for the measuring card (the panel sends
    # what is on screen), and it becomes that card's bench setting.
    if (req.chan_ac is not None or req.chan_ac_amplitude is not None
            or req.chan_ac_frequency is not None):
        ac = AC[chan_letter]
        if req.chan_ac_amplitude is not None:
            ac["amplitude"] = float(req.chan_ac_amplitude)
        if req.chan_ac_frequency is not None:
            ac["frequency"] = float(req.chan_ac_frequency)
        if req.chan_ac is not None:
            ac["enabled"] = bool(req.chan_ac)
        reset_ac([chan_letter])
        emit("settings", settings=settings_public())
    # An AC drive is only possible where the run sets the measuring card's level.
    # A *sine* is stepped one point at a time, so it needs a constant gate drive;
    # a *square wave* comes from the card's own pulse generator and is clocked by
    # the instrument, so it can also ride a gate sweep -- one train per step.
    # Neither belongs on a pulse train (two instrument-timed drives, and the gate
    # moves underneath the channel's cycle) or on a channel sweep (the channel's
    # level is the swept variable).
    chan_ac_mode = str(req.chan_ac_mode or "sine").strip().lower()
    if chan_ac_mode not in ("sine", "pulse"):
        raise HTTPException(400, "chan_ac_mode must be sine or pulse")
    one_point_at_a_time = (req.mode.lower() == "dc" and read_mode == "gated")
    gate_swept = (req.mode.lower() == "sweep" and sweep_target == "gate"
                  and read_mode == "gated")
    if ac_enabled([chan_letter]):
        if AC[chan_letter]["amplitude"] <= 0:
            raise HTTPException(400, f"AC on the measuring card ({chan_letter}) "
                                     f"needs an amplitude above zero")
        if chan_ac_mode == "pulse":
            f_hz = float(AC[chan_letter]["frequency"])
            if f_hz <= 0:
                raise HTTPException(400, "A square wave needs a frequency above "
                                         "zero")
            # Two readings per cycle at the centre of each phase; the generator's
            # 50 us width floor is what caps the frequency at 10 kHz.
            if 0.5 / f_hz < smu.MIN_PULSE_WIDTH_S - 1e-12:
                raise HTTPException(
                    400, f"{f_hz:g} Hz needs a {500.0 / f_hz:.4g} us wide pulse, "
                         f"under this generator's "
                         f"{smu.MIN_PULSE_WIDTH_S * 1e6:.0f} us floor: the most a "
                         f"50 % square wave reaches is "
                         f"{0.5 / smu.MIN_PULSE_WIDTH_S:g} Hz")
            if sweep_target == "channel" and req.mode.lower() == "sweep":
                raise HTTPException(
                    400, f"A square wave on the measuring card ({chan_letter}) "
                         f"cannot ride a channel sweep: the channel's own level "
                         f"is the swept variable, so there is no constant level "
                         f"for the wave to sit on -- sweep the gate instead")
            if read_mode == "continuous":
                # Continuous + the wave is the *trace* of the wave: the card's own
                # train is the acquisition and the app reads it out at
                # read_interval_ms, so the request is the sample spacing, not a
                # free-running readback.  It only means anything if that spacing
                # resolves the cycle -- below four points per cycle the trace
                # aliases and a square wave turns into a rumble.
                interval_s = req.read_interval_ms / 1000.0
                per_cycle = (1.0 / f_hz) / interval_s if interval_s > 0 else 0.0
                if per_cycle < 4.0:
                    raise HTTPException(
                        400, f"A {req.read_interval_ms:g} ms read interval puts "
                             f"only {per_cycle:.2f} points in a "
                             f"{1000.0 / f_hz:g} ms cycle: the trace would alias. "
                             f"Use at most {1000.0 / (4.0 * f_hz):.4g} ms, or "
                             f"lower the frequency to "
                             f"{0.25 / interval_s:g} Hz or less")
            elif req.mode.lower() == "pulse":
                # It can ride a gate train, but only if many of its cycles fit
                # inside each gate phase: one cycle that straddles an edge
                # integrates across two gate levels and reports neither.  Five
                # cycles per phase is the point where the straddling cycles are
                # a tenth of the block and the grouping still means something.
                shortest = (min(req.width_ms, req.period_ms - req.width_ms)
                            / 1000.0)
                if shortest <= 0:
                    raise HTTPException(400, "The gate pulse needs a width "
                                             "smaller than its period")
                if shortest * f_hz < 5.0:
                    raise HTTPException(
                        400, f"{f_hz:g} Hz puts only {shortest * f_hz:.2f} "
                             f"cycles inside the shorter gate phase "
                             f"({shortest * 1e3:g} ms): the wave would straddle "
                             f"the gate edges. Raise it to at least "
                             f"{5.0 / shortest:.4g} Hz, or lengthen the gate "
                             f"period; or use Constant / a gate sweep, where the "
                             f"gate level is one number for the whole block")
            elif not (one_point_at_a_time or gate_swept):
                raise HTTPException(
                    400, f"A square wave on the measuring card ({chan_letter}) "
                         f"needs a constant gate drive (mode dc, read_mode "
                         f"gated) or a gate sweep (mode sweep, sweep_target "
                         f"gate, read_mode gated)")
        elif not one_point_at_a_time:
            raise HTTPException(
                400, f"A sine on the measuring card ({chan_letter}) needs a "
                     f"constant gate drive read one point at a time (mode dc, "
                     f"read_mode gated): the source is stepped once per sample. "
                     f"For a swept or pulsed gate, switch the channel's AC drive "
                     f"to Pulse -- the square wave is clocked by the instrument.")
    if req.mode.lower() != "pulse" and (req.pre_ms > 0 or req.post_ms > 0):
        # A window is cut at a pulse edge; a constant or swept drive has none.
        raise HTTPException(
            400, f"A pre or post window is cut at a pulse edge, and this run is "
                 f"a {req.mode.lower()} drive with no pulse train. Clear the "
                 f"windows or switch the gate drive to Pulse")
    if req.mode.lower() == "pulse":
        if (read_mode == "continuous" and 0 < req.span_ms < req.period_ms):
            # The plan resolves a span into "as many pulses of this period as fit",
            # so a span under one period rounds to a single pulse and the run
            # quietly throws the configured train away -- the pulse is squashed,
            # not stretched.  Refuse it and name both numbers.
            raise HTTPException(
                400, f"The span ({req.span_ms:g} ms) is shorter than one gate "
                     f"period ({req.period_ms:g} ms): the run would come out as a "
                     f"single pulse whatever the pulse count says. Clear the span "
                     f"to run the train you configured, or make it at least one "
                     f"period")
        if req.aperture_ms > req.width_ms:
            raise HTTPException(400, "Aperture must not be wider than the pulse")
        if req.delay_ms + req.width_ms >= req.period_ms:
            raise HTTPException(400, "Pulse delay + width must fit inside the "
                                     "period")
        if req.pre_ms > 0 or req.post_ms > 0:
            # Three windows need a trace: one integrated point per pulse is a
            # single number and cannot say what happened either side of the edge.
            if read_mode != "continuous":
                raise HTTPException(
                    400, "A pre or post window needs the channel's trace "
                         "readback (read_mode \"continuous\"), which keeps the "
                         "samples around every edge: one integrated point per "
                         "pulse cannot hold three windows. Switch the readback to "
                         "Continuous, or clear the windows")

            shortest = min(w for w in (req.width_ms, req.pre_ms, req.post_ms) if w > 0)
            if req.read_interval_ms > shortest / 2.0:
                # A trace sampled coarser than half the window reports an empty
                # window, which reads as "no measurement" rather than "sampled
                # too slowly".
                raise HTTPException(
                    400, f"A {req.read_interval_ms:g} ms read interval leaves "
                         f"fewer than two samples in the {shortest:g} ms window: "
                         f"the trace cannot resolve it. Sample every "
                         f"{shortest / 2.0:g} ms or less, or widen the window")
    wire = resolve_wire(req.wire, req.four_wire)
    if wire is not None:
        SETTINGS["four_wire"] = wire
        emit("settings", settings=settings_public())
    params = req.model_dump()
    params["gate"] = gate_letter
    params["chan"] = chan_letter
    params["read_mode"] = read_mode
    params["four_wire"] = SETTINGS["four_wire"]
    params["sweep_target"] = sweep_target
    if params["mode"].lower() != "sweep":
        # JOB total is points-or-count; a pulse/DC run counts samples
        params.pop("points", None)
    res = start_job("gate", params, run_gate, [gate_letter, chan_letter])
    if params["mode"].lower() == "sweep" and sweep_target == "channel":
        # The output curve: the same measurement the I-V sweep tab makes, with
        # the gate parked at a bias instead of the other card ramping with it.
        add_log(None, f"3-gate: {chan_letter} sweeps its own "
                      f"{req.chan_source.lower()} {req.start:g} -> {req.stop:g} "
                      f"({req.points} points, {req.dwell_ms:g} ms dwell) while "
                      f"{gate_letter} holds the gate at {req.base:g}", "info")
    else:
        drive = {"pulse": "pulse", "dc": "DC", "sweep": "gate sweep"}[
            params["mode"].lower()]
        reads = ("channel read continuously every "
                 f"{req.read_interval_ms:g} ms" if read_mode == "continuous"
                 else "one point per drive")
        add_log(None, f"3-gate: {gate_letter} drives ({drive}), "
                      f"{chan_letter} sources+measures ({reads})", "info")
    if SESSION:
        SESSION.event(f"gate start {params}")
    return res


# ---------------------------------------------------------------------------
# console log
# ---------------------------------------------------------------------------

@app.get("/api/log")
def get_log(limit: int = 400) -> dict:
    return {"entries": list(LOG_RING)[-limit:]}


@app.post("/api/panic")
def panic() -> dict:
    stream_worker.stop_now()
    if job_running():
        JOB["_stop"].set()
    outputs_off("panic / outputs off")
    if SESSION:
        SESSION.event("PANIC: outputs off")
    return build_state()


# ---------------------------------------------------------------------------
# server control: restart the backend from the Settings section
# ---------------------------------------------------------------------------

def restart_argv() -> list[str]:
    """The command line that starts this process again, exactly as it was.

    `python -m server.app` puts the module's *file* in argv[0] and leaves the
    flags in argv[1:], so the module form has to be rebuilt (__package__ is
    set only on the -m path).  A frozen build -- the desktop backend -- re-runs
    its own executable, and `python server/app.py` keeps argv untouched.
    """
    if getattr(sys, "frozen", False):
        return [sys.executable, *sys.argv[1:]]
    if __package__:
        return [sys.executable, "-m", "server.app", *sys.argv[1:]]
    return [sys.executable, *sys.argv]


def _restart_now() -> None:
    """Replace this process with a fresh one.

    Called from its own thread so the HTTP answer is on the wire first; execv
    closes the listening socket on the way out (PEP 446 marks it close-on-exec)
    and the new process binds the same address, which the UI sees as the
    websocket dropping and coming back a second later.  It is a separate
    function so a test can stand in for the exec and still check everything the
    endpoint does before it (outputs off, session closed, answer returned).
    """
    time.sleep(0.5)
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:                                    # noqa: BLE001
        pass
    argv = restart_argv()
    os.execv(argv[0], argv)


@app.post("/api/server/restart")
def restart_server() -> dict:
    """Restart the backend process -- the server's reboot, not the unit's.

    A restart must never leave the bench driving: every output goes off, a
    running job is stopped, the buffered session rows are written (they live in
    memory for up to FLUSH_S) and the session records the restart, all before
    the process is replaced.  The answer goes out first and the re-exec waits
    0.5 s in a thread, so the UI gets a reply and then watches the socket
    return rather than a dropped request.
    """
    if os.environ.get("KEYSIGHT_LAUNCH_RELOAD"):
        # Refused before anything is touched: a restart that cannot happen must
        # not switch the bench off on its way to saying no.
        raise HTTPException(
            409, "started with --reload: the app is not the process that owns "
                 "this server, so restart it from its own terminal")
    stream_worker.stop_now()
    if job_running():
        JOB["_stop"].set()
    outputs_off("server restart")
    if SESSION:
        SESSION.flush_measurements()
        SESSION.event("server restart requested from the UI")
    add_log(None, "restarting the server: " + shlex.join(restart_argv()), "warn")
    flush_logs()                       # the ring dies with this process
    threading.Thread(target=_restart_now, name="restart", daemon=True).start()
    return {"restarting": True, "pid": os.getpid(), "command": restart_argv()}


# ---------------------------------------------------------------------------
# session / exports
# ---------------------------------------------------------------------------

@app.get("/api/session")
def session_info() -> dict:
    if SESSION is None:
        raise HTTPException(404, "No session")
    return SESSION.meta()


def reset_collected_data() -> None:
    """Forget everything measured so far, on both sides of the websocket."""
    LAST_RUN["sweep"] = None
    LAST_RUN["pulse"] = None
    LAST_RUN["gate"] = None
    JOB.clear()
    JOB.update({"state": "idle", "progress": 0, "total": 0})
    with IO_LOCK:
        for dev in DEVICES.values():
            dev.stats.reset()
            dev.last = None
    emit("job", job=job_public())


def _require_idle_for_session_change() -> None:
    if job_running() or STREAM["running"]:
        raise HTTPException(409, "Stop the stream, sweep or pulse first")


@app.post("/api/session/new")
def session_new(name: str = "") -> dict:
    global SESSION
    if SESSION:
        SESSION.save_meta()
        SESSION.event("session closed")
    SESSION = Session(name)
    add_log(None, f"new session {SESSION.id}", "info")
    emit("session", session=SESSION.meta())
    return SESSION.meta()


@app.post("/api/session/clear")
def session_clear() -> dict:
    """Empty the current session's data files and counters."""
    if SESSION is None:
        raise HTTPException(404, "No session")
    _require_idle_for_session_change()
    SESSION.clear()
    reset_collected_data()
    add_log(None, f"session {SESSION.id}: data cleared", "info")
    emit("session", session=SESSION.meta())
    return {"session": SESSION.meta(), "job": job_public()}


@app.post("/api/session/discard")
def session_discard(name: str = "") -> dict:
    """Delete the current session folder and open an empty replacement."""
    global SESSION
    _require_idle_for_session_change()
    old = SESSION
    SESSION = Session(name)
    if old is not None:
        old.event("session discarded")
        shutil.rmtree(old.dir, ignore_errors=True)
    reset_collected_data()
    add_log(None, "discarded "
                  f"{old.id if old else 'no session'} and started {SESSION.id}", "info")
    emit("session", session=SESSION.meta())
    return {"session": SESSION.meta(), "job": job_public()}


@app.get("/api/session/export/{kind}")
def session_export(kind: str) -> Response:
    if SESSION is None:
        raise HTTPException(404, "No session")
    paths = {"measurements": SESSION.meas_path, "sweeps": SESSION.sweep_path,
             "pulses": SESSION.pulse_path, "gates": SESSION.gate_path,
             "events": SESSION.events_path,
             "meta": SESSION.dir / "meta.json"}
    if kind in ("measurements", "all") and SESSION is not None:
        # rows still waiting in the batch buffer belong in the file the user
        # just asked for
        SESSION.flush_measurements()
    if kind == "all":
        data = SESSION.zip_bytes()
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{SESSION.id}.zip"'})
    path = paths.get(kind)
    if path is None or not path.exists():
        raise HTTPException(404, f"Unknown export {kind}")
    media = "application/json" if path.suffix == ".json" else "text/csv"
    # A session CSV grows while it is being written, so a Content-Length taken
    # from stat() is wrong the moment a sample lands: stream it instead and let
    # the transfer end at end-of-file.
    return StreamingResponse(
        _tail_file(path), media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{path.name}"'})


def _tail_file(path: Path):
    """Yield a file's bytes, tolerating it growing underneath us."""
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            yield chunk


# ---------------------------------------------------------------------------
# measurement reports (PDF)
# ---------------------------------------------------------------------------

#: one report per record kind, and the cached run it can describe (None when the
#: kind has no cached run: a live measurement is a session, not a run)
REPORT_KINDS = {"measurements": None, "sweeps": "sweep",
                "pulses": "pulse", "gates": "gate"}
#: the whole active session, built from all four CSVs at once
SESSION_REPORTS = ("session", "all")


def report_rows(path: Path) -> list[dict]:
    """A session CSV as dicts, tolerating a row that is still being written."""
    if not path.exists():
        return []
    with path.open(newline="", errors="replace") as fh:
        return [row for row in csv.DictReader(fh)
                if row.get("device") or row.get("run_id")]


def report_params(kind: str, run_id: str) -> dict:
    """The run's own parameters, when the run this report covers is still known.

    They come from the live model rather than the CSV: a sweep's direction and
    dwell are setup, not sample data, and inventing them from the file would be
    a guess.  A report for an older run simply carries no parameters section.
    """
    last = LAST_RUN.get(REPORT_KINDS[kind]) if REPORT_KINDS[kind] else None
    if not last or (run_id and last.get("run_id") != run_id):
        return {}
    params = dict(last.get("params") or {})
    if kind == "gates":
        params.update({
            "gate card": last.get("gate"),
            "source-measure card": last.get("channel"),
            "mode": last.get("mode"),
            "read mode": last.get("read_mode"),
            "start skew [ms]": round(float(last.get("skew_ms") or 0.0), 4),
        })
    return params


def _pdf_response(pdf: bytes, name: str) -> Response:
    """Hand a generated PDF to the browser as a download."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", name)
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Content-Length": str(len(pdf)),
    })


def _session_report_pdf(max_rows: int = 40) -> Response:
    """The whole active session as one PDF.

    Refused when the session holds nothing: a report of an empty session is a
    document that answers nothing, and the button that asks for it is disabled
    for the same reason.
    """
    SESSION.flush_measurements()
    data = {"measurements": report_rows(SESSION.meas_path),
            "sweeps": report_rows(SESSION.sweep_path),
            "pulses": report_rows(SESSION.pulse_path),
            "gates": report_rows(SESSION.gate_path)}
    total = sum(len(rows) for rows in data.values())
    if not total:
        raise HTTPException(404, f"Session {SESSION.id} has nothing recorded yet")
    pdf = report_pdf.build_session_report(
        SESSION.meta(), [d.snapshot() for d in DEVICES.values()],
        SESSION.counts, data, max_rows=max_rows)
    add_log(None, f"report session {SESSION.id} ({total} rows, {len(pdf)} bytes)",
            "info")
    SESSION.event(f"report session ({total} rows)")
    return _pdf_response(pdf, f"{SESSION.id}-session-report.pdf")


@app.get("/api/report/{kind}")
def session_report(kind: str, run_id: str = "", device: str = "",
                   rows: int = 60) -> Response:
    """One measurement report as a PDF (built by report.py).

    ``kind`` is measurements | sweeps | pulses | gates for one record, or
    session for the whole active session (a trailing ``.pdf`` is accepted so the
    URL can be pasted into a browser).  Without ``run_id`` the latest run of
    that kind in the session is reported; ``device`` narrows to one card ("A",
    "B" or "A,B"); ``rows`` caps the sample table.
    """
    if SESSION is None:
        raise HTTPException(404, "No session")
    kind = kind.lower()
    if kind.endswith(".pdf"):
        kind = kind[:-4]
    if kind in SESSION_REPORTS:
        return _session_report_pdf(max_rows=max(10, min(int(rows), 400)))
    if kind not in REPORT_KINDS:
        raise HTTPException(404, f"No such report {kind!r}: "
                                 f"use {', '.join(REPORT_KINDS)}, session")
    if kind == "measurements":
        # rows still in the batch buffer belong in the report the user asked for
        SESSION.flush_measurements()
    path = {"measurements": SESSION.meas_path, "sweeps": SESSION.sweep_path,
            "pulses": SESSION.pulse_path, "gates": SESSION.gate_path}[kind]
    data = report_rows(path)

    letters = [d.strip().upper() for d in device.split(",") if d.strip()]
    if letters:
        data = [r for r in data if str(r.get("device", "")).upper() in letters]
    if kind != "measurements":
        if not run_id and data:
            run_id = str(data[-1].get("run_id") or "")
        if run_id:
            data = [r for r in data if str(r.get("run_id", "")) == run_id]
    if not data:
        raise HTTPException(404, f"No {kind} rows recorded for this selection "
                                 f"in session {SESSION.id}")

    pdf = report_pdf.build_report(
        kind, SESSION.meta(), [d.snapshot() for d in DEVICES.values()], data,
        run_id=run_id, params=report_params(kind, run_id),
        max_rows=max(10, min(int(rows), 400)))
    add_log(None, f"report {kind}{(' ' + run_id) if run_id else ''} "
                  f"({len(data)} rows, {len(pdf)} bytes)", "info")
    SESSION.event(f"report {kind} {run_id} ({len(data)} rows)")
    return _pdf_response(
        pdf, f"{SESSION.id}-{kind}{('-' + run_id) if run_id else ''}.pdf")


# ---------------------------------------------------------------------------
# static front-end (built by `npm run build`)
# ---------------------------------------------------------------------------

if (DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=DIST / "assets"), name="assets")


@app.get("/{path:path}", include_in_schema=False)
def spa(path: str) -> Response:
    if not DIST.exists():
        return Response(
            "<h1>Keysight Connect</h1><p>Front-end not built yet. Run "
            "<code>cd web &amp;&amp; npm install &amp;&amp; npm run build</code>, "
            "or use the Vite dev server on port 5173.</p>",
            media_type="text/html")
    candidate = (DIST / path).resolve()
    if path and candidate.is_file() and str(candidate).startswith(str(DIST)):
        return FileResponse(candidate)
    # The shell must never be served from a browser cache: it names the hashed
    # bundle, so a cached index.html keeps the tab on the previous build after a
    # rebuild-and-restart, and the panel then behaves like the code it was
    # compiled from (a control that is "missing" is simply not in that bundle).
    # The assets keep their long cache -- their names change when they change.
    return FileResponse(DIST / "index.html",
                        headers={"Cache-Control": "no-cache"})


def main() -> None:
    parser = argparse.ArgumentParser(description="Keysight Connect web backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    os.environ["KEYSIGHT_LAUNCH_HOST"] = args.host
    os.environ["KEYSIGHT_LAUNCH_PORT"] = str(args.port)
    if args.reload:
        # --reload hands the app to a worker process with uvicorn's own argv, so
        # neither the command line below nor the process being served is the one
        # to re-exec; restart_server() refuses instead of guessing.
        os.environ["KEYSIGHT_LAUNCH_RELOAD"] = "1"
    import uvicorn
    # The web UI keeps a websocket open for live readings, and uvicorn's
    # graceful shutdown waits for every connection to close -- with
    # timeout_graceful_shutdown unset that never happens, so SIGTERM frees the
    # port and leaves the process behind holding its instrument session.
    uvicorn.run("server.app:app", host=args.host, port=args.port,
                reload=args.reload, timeout_graceful_shutdown=5)
    # uvicorn returns on SIGTERM, but a third-party non-daemon thread (the
    # pyvisa-py socket backend) can keep the interpreter alive afterwards.
    os._exit(0)


if __name__ == "__main__":
    main()

