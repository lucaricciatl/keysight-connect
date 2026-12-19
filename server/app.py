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

    MEAS_HEADER = ["timestamp", "iso", "device", "volts", "amps", "ohms", "watts"]
    SWEEP_HEADER = ["run_id", "iso", "index", "device", "source_value",
                    "volts", "amps", "ohms", "watts"]
    #: Rows of gates.csv.  The first group identifies the sample, the second
    #: describes the run that produced it: with two units and three drive modes,
    #: a row is meaningless on its own ("3 V, 1 uA" of *what* setup?), and the
    #: run's parameters only lived in events.log, which no spreadsheet opens.
    #: Everything the run was told is repeated on every row, so one file answers
    #: what was driven, by which unit, with which pulse, at what interval.
    GATE_HEADER = [
        "run_id", "iso", "role", "device", "index",
        "source_value", "volts", "amps", "ohms", "watts", "t_s",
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
                    "volts", "amps", "ohms", "watts"]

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
        self._pending: list[tuple[str, dict, float, str]] = []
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

    def queue_measurement(self, device: str, m: dict, ts: float, iso: str) -> None:
        """Buffer a live row; the CSV is appended in small batches."""
        rows: list[tuple[str, dict, float, str]] = []
        with self._plock:
            self._pending.append((device, m, ts, iso))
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

    def add_measurement(self, device: str, m: dict, ts: float, iso: str) -> None:
        self.queue_measurement(device, m, ts, iso)

    def add_measurements(self, rows: list[tuple[str, dict, float, str]]) -> None:
        """Append many measurement rows with one file open.

        Fast streaming produces hundreds of samples per burst; opening and
        fsyncing the CSV per sample would dominate the acquisition time.
        """
        if not rows:
            return
        with self.lock:
            with self.meas_path.open("a", newline="") as fh:
                writer = csv.writer(fh)
                for device, m, ts, iso in rows:
                    writer.writerow(self._row(ts, iso)
                                    + [device, _f(m["volts"]), _f(m["amps"]),
                                       _f(m["ohms"]), _f(m["watts"])])
            self.counts["measurements"] += len(rows)
        self.maybe_save_meta()

    def add_sweep_point(self, run_id: str, index: int, device: str,
                        x: float, m: dict, iso: str) -> None:
        self._append(self.sweep_path, self.SWEEP_HEADER,
                     [run_id, iso, index, device, _f(x), _f(m["volts"]),
                      _f(m["amps"]), _f(m["ohms"]), _f(m["watts"])])
        with self.lock:
            self.counts["sweep_points"] += 1
        self.maybe_save_meta()

    def add_pulse_point(self, run_id: str, device: str, index: int,
                        x: float, m: dict, iso: str) -> None:
        self._append(self.pulse_path, self.PULSE_HEADER,
                     [run_id, iso, device, index, _f(x), _f(m["volts"]),
                      _f(m["amps"]), _f(m["ohms"]), _f(m["watts"])])
        with self.lock:
            self.counts["pulse_points"] += 1
        self.maybe_save_meta()

    def add_gate_point(self, run_id: str, role: str, device: str, index: int,
                       x: float, m: dict, iso: str,
                       t: Optional[float] = None,
                       extra: Optional[dict] = None) -> None:
        """One channel sample, with the whole run context repeated on the row.

        ``extra`` carries the per-sample columns (gate level in force, pulse
        number, achieved spacing, the measured variable) and the run's setup;
        anything the run did not use is left empty rather than zero, so a
        non-pulse run cannot be read as a 0 V pulse.
        """
        extra = extra or {}
        row = [run_id, iso, role, device, index, _f(x), _f(m["volts"]),
               _f(m["amps"]), _f(m["ohms"]), _f(m["watts"]),
               "" if t is None else f"{t:.6f}"]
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
            # the moment this card was last programmed, so a stale sample can
            # be told apart from a current one
            "programmed_at": self.programmed_at,
        }

    def record(self, volts: float, amps: float, ts: float, iso: str,
               persist: bool = True) -> dict:
        m = metrics(volts, amps)
        # Which quantity the source is holding at its compliance, if any: the
        # readout says "1.00 uA limit" rather than leaving the operator to
        # wonder why the programmed level is not the number on screen.
        m["at_limit"] = (smu.limit_state(self.source, self.compliance,
                                         m["volts"], m["amps"])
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
            # Output on, source engaged, and yet nothing at the terminals: the
            # acquisition came back empty, so there is no V/I pair to divide.
            m["ohms"] = None
            self.fault = ("The SMU reported 0 V and 0 A with its output on - "
                          "no measurement, not a 0 ohm DUT. Check the wiring, "
                          "then re-apply the settings.")
        elif self.smu.last_pair_note:
            # The numbers are real, they just do not come from the triggered
            # pair: say why rather than let the operator wonder why the panel
            # sits on one reading.
            self.fault = self.smu.last_pair_note
        elif self.smu.spot_mode:
            # The numbers are real, they just come from two spot measurements
            # instead of one trigger; say so rather than let the user wonder
            # why V and I are ~20 ms apart.
            self.fault = ("This SMU's triggered acquisition is blind to its own "
                          "output (0 V / 0 A with the output on): V and I are "
                          "being taken as two spot measurements. Power-cycle the "
                          "instrument to get simultaneous pairs back.")
        else:
            self.fault = None
        self.last = {"time": iso, **m}
        self.stats.add(m)
        if persist and SESSION is not None:
            SESSION.add_measurement(self.letter, m, ts, iso)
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
    and for a freshly connected card.
    """
    for dev in devs:
        dev.smu.configure(dev.source, dev.level, dev.compliance,
                          auto_range=dev.auto_range,
                          wire=SETTINGS["four_wire"])
        dev.smu.check()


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


def build_state() -> dict:
    return {
        "devices": {k: d.snapshot() for k, d in DEVICES.items()},
        "settings": settings_public(),
        "stream": dict(STREAM),
        "job": job_public(),
        "session": SESSION.meta() if SESSION else None,
        "server": {"started": APP_STARTED, "data_dir": str(DATA_DIR)},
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


class ScpiRequest(BaseModel):
    command: str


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
    aperture_ms: float = Field(default=0.1, gt=0.0, le=10_000)
    compliance: float = 1e-3
    # measuring side
    chan_source: str = "VOLT"
    chan_level: float = 1.0
    chan_compliance: float = 1e-3
    chan_level_mode: str = "level"      # "level" (constant) is the only mode today
    # sweep mode: step the driver's constant level through a range
    start: float = 0.0
    stop: float = 5.0
    points: int = Field(default=11, ge=1, le=10_000)
    dwell_ms: float = Field(default=20.0, ge=0.0, le=60_000)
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
        dev.source = SETTINGS["source"]
        dev.level = SETTINGS["level"]
        dev.compliance = SETTINGS["compliance"]
        dev.auto_range = SETTINGS["auto_range"]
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
        # bring a freshly connected unit onto its own stored setup
        try:
            dev.smu.configure(dev.source, dev.level, dev.compliance,
                              auto_range=dev.auto_range,
                              wire=SETTINGS["four_wire"])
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


def measure_once_dict(devs: list[Device]) -> tuple[list[dict], float]:
    """One V/I pair per device, BUS-synchronised when two are connected."""
    ts = time.time()
    iso = now_iso()
    if len(devs) == 1:
        d = devs[0]
        v, i = d.smu.measure_both()
        return [d.record(v, i, ts, iso)], 0.0
    group = group_of(devs)
    pairs, skew = group.measure_both_synced()
    out = [d.record(v, i, ts, iso) for d, (v, i) in zip(devs, pairs)]
    if group.fell_back:
        SETTINGS["sync_mode"] = group.mode
    return out, skew


def refresh_readings(devs: list[Device]) -> None:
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
            readings, skew = measure_once_dict(live)
        except smu.SmuError as exc:
            add_log(None, f"could not read back the new setting: {exc}", "warn")
            return
    emit("reading",
         readings=[{"device": d.letter, "time": now_iso(),
                    "stats": d.stats.snapshot(), **m}
                   for d, m in zip(live, readings)],
         skew_ms=skew * 1e3)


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
        self.fast = interval_ms < FAST_INTERVAL_MS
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
                                    readings, skew = measure_once_dict(devs)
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
                    pending.append((dev.letter, m, ts, iso))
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
    with IO_LOCK:
        try:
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
        "total": params.get("points") or params.get("count") or 0,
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

    with IO_LOCK:
        for dev in devs:
            dev.smu.configure(src, p["start"], p["compliance"],
                              auto_range=p["auto_range"],
                              wire=p.get("four_wire", SETTINGS["four_wire"]))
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
            m = metrics(v, i_)
            if abs(x) <= 0:
                # nothing drives the DUT at the zero end of a ramp, so the
                # quotient is the noise floor over the noise floor
                m["ohms"] = None
            dev.last = {"time": iso, **m}
            dev.stats.add(m)
            if SESSION:
                SESSION.add_sweep_point(run_id, i, dev.letter, x, m, iso)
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

    with IO_LOCK:
        for dev in devs:
            dev.smu.pulse_config(
                src, p["base"], p["peak"], p["width_ms"] / 1000.0,
                p["period_ms"] / 1000.0, p["delay_ms"] / 1000.0,
                p["aperture_ms"] / 1000.0, p["compliance"], count,
                wire=p.get("four_wire", SETTINGS["four_wire"]))
        all_outputs(devs, True)
        stamps = []
        for dev in devs:
            stamps.append(time.perf_counter())
            dev.smu.pulse_start()
    skew = (max(stamps) - min(stamps)) if len(stamps) > 1 else 0.0

    emit("pulse_start", run_id=run_id, source=src, measure=meas,
         devices=[d.letter for d in devs], params=p, skew_ms=skew * 1e3)

    samples: dict[str, list[float]] = {d.letter: [] for d in devs}

    def drain(dev: Device, values: list[float]) -> None:
        """Log every sample the instrument holds that we have not seen yet."""
        for val in values[len(samples[dev.letter]):]:
            val = smu.sane(val)          # drop the no-reading sentinel
            index = len(samples[dev.letter])
            samples[dev.letter].append(val)
            v, i_ = ((p["peak"], val) if src == "VOLT"
                     else (val, p["peak"]))
            m = metrics(v, i_)
            iso = now_iso()
            if SESSION:
                SESSION.add_pulse_point(run_id, dev.letter, index,
                                        p["peak"], m, iso)
            emit("pulse_point", run_id=run_id, device=dev.letter,
                 index=index, measured=val, **m)
        JOB["progress"] = max(len(v) for v in samples.values())

    deadline = time.perf_counter() + count * period + 0.4
    try:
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
        finite = [v for v in values if v is not None]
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
        rows = []
        for index, val in enumerate(values):
            v, i_ = ((p["peak"], val) if src == "VOLT" else (val, p["peak"]))
            rows.append({"index": index, "measured": val, **metrics(v, i_)})
        series[dev.letter] = {"values": values, "stats": stats, "rows": rows}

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
    if req.aperture_ms > req.width_ms:
        raise HTTPException(400, "Aperture must not be wider than the pulse")
    if req.delay_ms + req.width_ms >= req.period_ms:
        raise HTTPException(400, "Pulse delay + width must fit inside the period")
    wire = resolve_wire(req.wire, req.four_wire)
    if wire is not None:
        SETTINGS["four_wire"] = wire
        emit("settings", settings=settings_public())
    params = req.model_dump()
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
        period_r = max(1e-3, float(p.get("read_interval_ms") or 20.0) / 1000.0)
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
        window = count * period
        stride = max(1, int(math.ceil(count * 4 / MAX_DRIVE_POINTS)))
        drive.append({"x": 0.0, "y": base})
        for k in range(0, count, stride):
            t_on = k * period + delay
            if t_on >= window:
                break
            t_off = min(t_on + width, window)
            drive += [{"x": t_on, "y": base}, {"x": t_on, "y": peak},
                      {"x": t_off, "y": peak}, {"x": t_off, "y": base}]
        drive.append({"x": window, "y": base})
    elif mode == "sweep":
        n_steps = max(1, int(p["points"]))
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

    return {"period_r": period_r, "span_s": span_s, "count": count,
            "levels": levels, "step_s": step_s, "n_steps": len(levels),
            "window": max(window, 1e-3), "drive": drive}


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
    emit("gate_start", run_id=run_id, gate=gate_letter, channel=chan.letter,
         mode=mode, measure=meas, read_mode="continuous" if continuous else "gated",
         span_ms=plan["span_s"] * 1e3,
         drive=plan["drive"],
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
        "chan_source": src_chan, "chan_level": float(p["chan_level"]),
        "chan_compliance": float(p["chan_compliance"]),
        "gate_source": src_gate, "gate_compliance": float(p["compliance"]),
        "wire": "4W" if wire else "2W",
        "read_interval_ms": plan["period_r"] * 1e3,
        "span_ms": plan["span_s"] * 1e3 or None,
        "window_ms": plan["window"] * 1e3,
        "skew_ms": None,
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
                    "sweep_dwell_ms": float(p["dwell_ms"])})

    pulse_delay = float(p.get("delay_ms") or 0.0) / 1000.0
    pulse_width = float(p.get("width_ms") or 0.0) / 1000.0

    def pulse_level_at(t: float) -> float:
        """Gate level the pulse train held at elapsed time ``t``.

        Pulse ``k`` runs from ``k * period + delay`` for ``width``.  The
        free-running readback used to label every sample with the base level,
        which drew a flat gate trace next to a response that plainly had pulses
        in it -- and put the wrong level in the CSV.
        """
        if t < pulse_delay:
            return float(p["base"])
        phase = (t - pulse_delay) % period
        return float(p["peak"]) if phase < pulse_width else float(p["base"])

    values: list[float] = []
    rows: list[dict] = []
    skew = 0.0
    first_t: Optional[float] = None
    last_t: Optional[float] = None
    prev_t: Optional[float] = None

    def add_point(volts: float, amps: float, drive: float,
                  t: Optional[float] = None) -> dict:
        nonlocal prev_t
        index = len(values)
        m = metrics(volts, amps)
        measured = smu.sane(amps if src_chan == "VOLT" else volts)
        values.append(measured)
        # Every point carries both what the gate was doing (drive) and when it
        # happened (t): the plot picks which one is the horizontal axis, so a
        # run can be read as a time trace or as a transfer curve.  x keeps the
        # mode's natural axis for older readers -- time when the channel is
        # free-running, the drive otherwise.
        x = float(t) if (t is not None and continuous) else drive
        row: dict[str, Any] = {"index": index, "x": x, "measured": measured,
                               "drive": drive, **m}
        if t is not None:
            row["t"] = float(t)
        rows.append(row)
        if SESSION:
            dt_ms = ((t - prev_t) * 1e3
                     if (t is not None and prev_t is not None) else None)
            extra = dict(ctx)
            extra.update({"gate_level": drive, "measured": measured,
                          "dt_ms": dt_ms,
                          "skew_ms": skew * 1e3 if skew else None,
                          "pulse_index": (int(t // period)
                                          if (mode == "pulse" and t is not None)
                                          else None)})
            SESSION.add_gate_point(run_id, "channel", chan.letter, index, x,
                                   m, now_iso(), t=t, extra=extra)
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

    # How long the gate's pulse train lasts: a gated read fetches its whole
    # buffer at the end, so the command patience has to cover it.
    train_s = 0.0
    # How many acquisitions the free-running readback needed: more than one
    # means the buffer was too small for the whole window, and the samples
    # taken while it re-armed are missing from the record.
    arms = 1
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
            fast = period_r < FAST_INTERVAL_MS and arm_count >= MIN_FAST_CHUNK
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
                all_outputs([gate, chan], True)
                if fast:
                    chan.smu.burst_config(meas, period_r, arm_count)
                    chan.smu.burst_start()

            t0 = time.perf_counter()
            cur_level = levels[0]
            # Which level was in force at a given instant.  A stepped drive is
            # labelled from this rather than from the level at fetch time, so a
            # sample that landed before a step keeps its own step's level.
            applied: list[tuple[float, float]] = [(0.0, levels[0])]
            arm_offset = 0.0
            consumed = 0
            if mode == "pulse":
                # the train is hardware timed: one INIT runs all `count` pulses
                with IO_LOCK:
                    gate.smu.write(":INITiate")
            next_step = 1
            deadline = t0 + window
            job_tick = 0
            last_fetch = 0.0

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
                    if n < consumed:
                        consumed = 0          # buffer cleared under us
                    batch = []
                    for k in range(consumed, n):
                        t = arm_offset + k * period_r
                        if mode == "pulse":
                            level = pulse_level_at(t)
                        else:
                            level = applied[0][1]
                            for at, value in applied:
                                if at <= t + 1e-9:
                                    level = value
                                else:
                                    break
                        batch.append(add_point(volts[k], amps[k], level, t))
                        if first_t is None:
                            first_t = t
                        last_t = t
                    consumed = n
                    publish(batch)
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
                        with IO_LOCK:
                            chan.smu.burst_config(
                                meas, period_r, arm_count,
                                aperture_s=float(p["aperture_ms"]) / 1000.0)
                            chan.smu.burst_start()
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

            if mode == "sweep":
                gate_level = levels[-1] if levels else gate_level

        elif mode == "pulse":
            with IO_LOCK:
                gate.smu.pulse_config(
                    src_gate, float(p["base"]), float(p["peak"]),
                    p["width_ms"] / 1000.0, period, p["delay_ms"] / 1000.0,
                    p["aperture_ms"] / 1000.0, p["compliance"], count, wire=wire)
                chan.smu.configure(src_chan, float(p["chan_level"]),
                                   float(p["chan_compliance"]), wire=wire)
                chan.smu.burst_config(
                    meas, interval_s=period, count=count,
                    aperture_s=p["aperture_ms"] / 1000.0,
                    acq_delay_s=(p["delay_ms"] / 1000.0
                                 + p["width_ms"] / 2000.0))
                all_outputs([gate, chan], True)
                # Arm the measuring unit first: its timer must be running before
                # the first gate pulse, and the start skew is what limits how
                # narrow a pulse can still be caught.
                marks = [time.perf_counter()]
                chan.smu.write(":INITiate")
                marks.append(time.perf_counter())
                gate.smu.write(":INITiate")
                marks.append(time.perf_counter())
            # Time between the two :INIT commands: the first pulse starts this
            # much later than the measuring unit's sample clock.
            skew = marks[-1] - marks[-2]

            train_s = count * period
            deadline = time.perf_counter() + train_s + 0.5
            while time.perf_counter() < deadline and not stop.is_set():
                with IO_LOCK:
                    volts, amps = chan.smu.fetch_arrays(wait_s=train_s + 2.0)
                drain(list(zip(volts, amps)))
                emit("job", job=job_public())
                time.sleep(0.08)
        elif mode == "dc":
            with IO_LOCK:
                gate.smu.configure(src_gate, float(p["base"]),
                                   float(p["compliance"]), wire=wire)
                chan.smu.configure(src_chan, float(p["chan_level"]),
                                   float(p["chan_compliance"]), wire=wire)
                all_outputs([gate, chan], True)
            step = float(p["interval_ms"]) / 1000.0
            t0 = time.perf_counter()
            for index in range(count):
                if stop.is_set():
                    break
                time.sleep(step)
                with IO_LOCK:
                    volts, amps = chan.smu.measure_both()
                publish([add_point(volts, amps, gate_level,
                                   time.perf_counter() - t0)])
                emit("job", job=job_public())
        else:  # sweep: hold the measuring side, step the driver's level
            x_start, x_stop = float(p["start"]), float(p["stop"])
            n = max(1, int(p["points"]))
            xs = ([x_start] if n == 1 else
                  [x_start + (x_stop - x_start) * i / (n - 1) for i in range(n)])
            dwell = float(p["dwell_ms"]) / 1000.0
            t0 = time.perf_counter()
            with IO_LOCK:
                gate.smu.configure(src_gate, x_start, float(p["compliance"]),
                                   wire=wire)
                chan.smu.configure(src_chan, float(p["chan_level"]),
                                   float(p["chan_compliance"]), wire=wire)
                all_outputs([gate, chan], True)
            for x in xs:
                if stop.is_set():
                    break
                with IO_LOCK:
                    gate.smu.set_level(x)
                # settle outside the lock so the UI keeps polling while a
                # long dwell runs
                if dwell > 0:
                    time.sleep(dwell)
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
            if p.get("output_off", True):
                all_outputs([gate, chan], False)

    finite = [v for v in values if v is not None]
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
    emit("gate_done", run_id=run_id, aborted=stop.is_set(), series=series,
         gate=gate_letter, mode=mode, measure=meas, skew_ms=skew * 1e3,
         read_mode="continuous" if continuous else "gated",
         achieved_ms=achieved_ms, span_ms=plan["span_s"] * 1e3,
         drive=plan["drive"],
         warning=warning, output_off=bool(p.get("output_off", True)))
    LAST_RUN["gate"] = {
        "run_id": run_id, "gate": gate_letter, "channel": chan.letter,
        "mode": mode, "measure": meas, "params": p, "series": series,
        "skew_ms": skew * 1e3, "aborted": stop.is_set(), "warning": warning,
        "read_mode": "continuous" if continuous else "gated",
        "achieved_ms": achieved_ms,
        "span_ms": plan["span_s"] * 1e3,
        "drive": plan["drive"],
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
    if req.mode.lower() == "sweep" and req.points < 1:
        raise HTTPException(400, "a gate sweep needs at least one point")
    if req.mode.lower() == "pulse":
        if req.aperture_ms > req.width_ms:
            raise HTTPException(400, "Aperture must not be wider than the pulse")
        if req.delay_ms + req.width_ms >= req.period_ms:
            raise HTTPException(400, "Pulse delay + width must fit inside the "
                                     "period")
    wire = resolve_wire(req.wire, req.four_wire)
    if wire is not None:
        SETTINGS["four_wire"] = wire
        emit("settings", settings=settings_public())
    params = req.model_dump()
    params["gate"] = gate_letter
    params["chan"] = chan_letter
    params["read_mode"] = read_mode
    params["four_wire"] = SETTINGS["four_wire"]
    if params["mode"].lower() != "sweep":
        # JOB total is points-or-count; a pulse/DC run counts samples
        params.pop("points", None)
    res = start_job("gate", params, run_gate, [gate_letter, chan_letter])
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
    return FileResponse(DIST / "index.html")


def main() -> None:
    parser = argparse.ArgumentParser(description="Keysight Connect web backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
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

