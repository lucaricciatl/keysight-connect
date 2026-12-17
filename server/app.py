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
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import smu_core as smu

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
    """Derive R and P from a V/I pair, keeping None instead of dividing by 0."""
    v = volts
    i = amps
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
    GATE_HEADER = ["run_id", "iso", "role", "device", "index", "source_value",
                   "volts", "amps", "ohms", "watts"]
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

    def add_measurement(self, device: str, m: dict, ts: float, iso: str) -> None:
        self.add_measurements([(device, m, ts, iso)])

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
                       x: float, m: dict, iso: str) -> None:
        self._append(self.gate_path, self.GATE_HEADER,
                     [run_id, iso, role, device, index, _f(x), _f(m["volts"]),
                      _f(m["amps"]), _f(m["ohms"]), _f(m["watts"])])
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


def add_log(device: Optional[str], text: str, level: str = "info") -> None:
    entry = {"time": now_iso(), "device": device, "text": text, "level": level}
    LOG_RING.append(entry)
    emit("log", entry=entry)


def log_from_scpi(device: str) -> Callable[[str], None]:
    """Turn smu_core's '> CMD' / '< ANSWER' trace into console entries."""

    def handler(line: str) -> None:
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

    @property
    def connected(self) -> bool:
        return self.smu.connected

    def snapshot(self) -> dict:
        return {
            "letter": self.letter,
            "connected": self.connected,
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
        }

    def record(self, volts: float, amps: float, ts: float, iso: str,
               persist: bool = True) -> dict:
        m = metrics(volts, amps)
        if not self.output:
            # No excitation: the terminals are floating, so whatever volts and
            # amps come back are residual charge and leakage.  Their ratio is
            # not the DUT resistance (it reads TOhm and flips sign), so do not
            # publish one.
            m["ohms"] = None
            self.fault = None
        elif abs(SETTINGS["level"]) <= 0:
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
}
SESSION: Optional[Session] = None
# Live-measurement pacing out of the box: 100 ms is ten fresh V/I pairs per
# second, quick enough to watch a value settle while every sample is still a
# full-aperture :READ? (the timer-burst path only starts below 20 ms).
DEFAULT_INTERVAL_MS = 100.0
STREAM = {"running": False, "interval_ms": DEFAULT_INTERVAL_MS, "mode": "host",
          "achieved_ms": None, "aperture_ms": None}

# Below this interval a LAN measurement round trip cannot keep up, so the
# stream worker stops pacing on the host and lets the instrument's own timer
# acquire a chunk of samples at the requested spacing.
FAST_INTERVAL_MS = 20.0
FAST_CHUNK_S = 0.25          # how much data one timer burst covers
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



def targets() -> list[Device]:
    return [d for d in DEVICES.values() if d.connected]


def require_targets() -> list[Device]:
    out = targets()
    if not out:
        raise HTTPException(409, "No instrument connected")
    return out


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


def group_of(devs: list[Device], mode: Optional[str] = None) -> "smu.SyncGroup":
    return smu.SyncGroup([d.smu for d in devs], mode=mode or SETTINGS["sync_mode"],
                         log=lambda s: add_log(None, s, "info"))


def apply_settings(devs: list[Device]) -> None:
    """Program source function, level, compliance, ranges and 2W/4W sensing."""
    for dev in devs:
        dev.smu.configure(SETTINGS["source"], SETTINGS["level"],
                          SETTINGS["compliance"],
                          auto_range=SETTINGS["auto_range"],
                          wire=SETTINGS["four_wire"])
        dev.smu.check()


def all_outputs(devs: list[Device], on: bool) -> None:
    for dev in devs:
        dev.smu.output(on)
        dev.output = on
        emit("device", device=dev.snapshot())


def outputs_off(reason: str) -> None:
    for dev in DEVICES.values():
        if dev.connected:
            try:
                dev.smu.output(False, verify=False)
            except smu.SmuError:
                pass
            dev.output = False
            emit("device", device=dev.snapshot())
    add_log(None, f"all outputs OFF ({reason})", "info")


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


class ConfigureRequest(BaseModel):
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
    level; the measuring SMU holds its own bias and takes one point per pulse,
    integrated inside the pulse (or paced by ``interval_ms`` when the driver is
    constant).
    """

    gate: str = "A"                     # which card drives the gate: "A" | "B"
    mode: str = "pulse"                 # "pulse" | "dc"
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
        # bring a freshly connected unit onto the bench's source/limit/wiring
        try:
            dev.smu.configure(SETTINGS["source"], SETTINGS["level"],
                              SETTINGS["compliance"],
                              auto_range=SETTINGS["auto_range"],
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
    with IO_LOCK:
        try:
            state = dev.smu.output(req.on)
        except smu.SmuError as exc:
            raise HTTPException(400, str(exc)) from exc
        dev.output = state
    add_log(letter, f"output {'ON' if state else 'OFF'}", "info")
    snap = dev.snapshot()
    emit("device", device=snap)
    return snap


@app.post("/api/outputs")
def set_all_outputs(req: OutputRequest) -> dict:
    with IO_LOCK:
        all_outputs(require_targets(), req.on)
    add_log(None, f"outputs {'ON' if req.on else 'OFF'}", "info")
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

@app.post("/api/configure")
def configure(req: ConfigureRequest) -> dict:
    devs = require_targets()
    wire = resolve_wire(req.wire, req.four_wire)
    SETTINGS.update({
        "source": req.source, "level": req.level,
        "compliance": req.compliance, "auto_range": req.auto_range,
    })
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
    add_log(None, f"configured {req.source} {req.level:g} "
                 f"limit {req.compliance:g} {SETTINGS['four_wire'] and '4-wire' or '2-wire'} "
                 f"on {''.join(d.letter for d in devs)}",
            "info")
    emit("settings", settings=settings_public())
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
    emit("settings", settings=settings_public())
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


@app.post("/api/measure")
def measure() -> dict:
    devs = require_targets()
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
        self.stop = threading.Event()
        self.fast = False

    def start(self, interval_ms: float) -> None:
        self.stop.clear()
        self.fast = interval_ms < FAST_INTERVAL_MS
        STREAM.update({"running": True, "interval_ms": interval_ms,
                       "mode": "timer" if self.fast else "host",
                       "achieved_ms": None, "aperture_ms": None})
        self.thread = threading.Thread(target=self._loop,
                                       args=(interval_ms / 1000.0,),
                                       daemon=True, name="stream")
        self.thread.start()
        how = "hardware timer bursts" if self.fast else "host paced"
        add_log(None, f"continuous measurement started ({interval_ms:g} ms, "
                      f"{how})", "info")
        emit("stream", stream=dict(STREAM))

    def _loop(self, period: float) -> None:
        devs = targets()
        misses = 0
        last_tick: Optional[float] = None
        last_emit = 0.0
        try:
            while not self.stop.wait(0):
                t0 = time.perf_counter()
                batch: list[dict] = []
                skew = 0.0
                with IO_LOCK:
                    if JOB.get("state") == "running":
                        pass
                    else:
                        try:
                            # a unit can be disconnected and re-connected while
                            # the stream runs, so re-resolve targets every tick
                            devs = targets() or devs
                            if self.fast:
                                batch, skew = self._burst(devs, period)
                            else:
                                readings, skew = measure_once_dict(devs)
                                batch = [{"device": d.letter, "time": now_iso(),
                                          "stats": d.stats.snapshot(), **m}
                                         for d, m in zip(devs, readings)]
                            misses = 0
                        except (smu.SmuError, HTTPException) as exc:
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
                                                  "samples", "err")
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
                delay = period - (time.perf_counter() - t0)
                if self.stop.wait(max(0.0, delay)):
                    break
        finally:
            self._cleanup(devs)
            STREAM["running"] = False
            STREAM["achieved_ms"] = None
            emit("stream", stream=dict(STREAM))
            add_log(None, "continuous measurement stopped", "info")

    def _burst(self, devs: list[Device], period: float) -> tuple[list[dict], float]:
        """One hardware-timed chunk of readings; returns (rows, init skew)."""
        chunk = max(2, int(round(FAST_CHUNK_S / period)))
        measured = "CURR" if SETTINGS["source"] == "VOLT" else "VOLT"
        aperture = period
        for dev in devs:
            aperture = dev.smu.burst_config(measured, period, chunk)
        STREAM["aperture_ms"] = aperture * 1e3

        stamps = []
        t_wall = time.time()
        for dev in devs:
            dev.smu.burst_start()
            stamps.append(time.perf_counter())
        skew = max(stamps) - min(stamps)
        t_start = min(stamps)

        # let the instrument's own timer finish the chunk, but stay responsive
        # to Stop in the meantime
        deadline = t_start + chunk * period + max(0.005, 2 * period)
        while not self.stop.is_set():
            left = deadline - time.perf_counter()
            if left <= 0:
                break
            time.sleep(min(0.01, left))

        arrays = [dev.smu.fetch_arrays() for dev in devs]
        elapsed = time.perf_counter() - t_start
        # keep only the newest chunk: some firmware appends INIT..COUNt runs to
        # the same reading buffer instead of clearing it
        clipped = []
        for volts, amps in arrays:
            take = min(len(volts), len(amps), chunk)
            clipped.append((volts[-take:], amps[-take:]))
        arrays = clipped
        n = min([len(volts) for volts, _ in arrays] or [0])
        STREAM["achieved_ms"] = (elapsed / n * 1e3) if n else period * 1e3

        batch: list[dict] = []
        pending: list[tuple[str, dict, float, str]] = []
        for dev, (volts, amps) in zip(devs, arrays):
            for k in range(n):
                ts = t_wall + k * period
                iso = iso_from(ts)
                m = dev.record(volts[k], amps[k], ts, iso, persist=False)
                batch.append({"device": dev.letter, "time": iso, **m})
                if SESSION is not None:
                    pending.append((dev.letter, m, ts, iso))
        if SESSION is not None and pending:
            SESSION.add_measurements(pending)

        # one stats snapshot per device, attached to its last sample: a
        # snapshot per 1 kHz sample would dominate the websocket payload
        for dev in devs:
            snapshot = dev.stats.snapshot()
            for row in reversed(batch):
                if row["device"] == dev.letter:
                    row["stats"] = snapshot
                    break
        return batch, skew

    def _cleanup(self, devs: list[Device]) -> None:
        if not self.fast:
            return
        with IO_LOCK:
            for dev in devs:
                try:
                    dev.smu.burst_cleanup()
                except Exception:                        # noqa: BLE001
                    pass

    def stop_now(self) -> None:
        self.stop.set()
        STREAM["running"] = False
        emit("stream", stream=dict(STREAM))


stream_worker = StreamWorker()


@app.post("/api/stream/start")
def stream_start(req: StreamRequest) -> dict:
    devs = require_targets()
    if JOB.get("state") == "running":
        raise HTTPException(409, "A sweep or pulse run is in progress")
    if STREAM["running"]:
        stream_worker.stop_now()
        time.sleep(0.05)
    with IO_LOCK:
        try:
            for dev in devs:
                if not dev.output:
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


def start_job(kind: str, params: dict, runner: Callable[..., None]) -> dict:
    if job_running():
        raise HTTPException(409, f"{JOB.get('kind')} already running")
    if STREAM["running"]:
        stream_worker.stop_now()
        time.sleep(0.05)
    job = {
        "id": uuid.uuid4().hex[:8],
        "kind": kind,
        "state": "running",
        "progress": 0,
        "total": params.get("points") or params.get("count") or 0,
        "started": now_iso(),
        "params": params,
        "message": "",
    }
    JOB.clear()
    JOB.update(job)
    stop = threading.Event()
    JOB["_stop"] = stop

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
    require_job_targets()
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
    res = start_job("sweep", params, run_sweep)
    add_log(None, f"sweep ({direction}) starting in "
                   f"{SETTINGS['four_wire'] and '4-wire' or '2-wire'}", "info")
    if SESSION:
        SESSION.event(f"sweep start {params}")
    return res


def run_pulse(stop: threading.Event) -> None:
    p = JOB["params"]
    devs = targets()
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
                        values = dev.smu.pulse_fetch(meas)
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
    require_job_targets()
    if req.aperture_ms > req.width_ms:
        raise HTTPException(400, "Aperture must not be wider than the pulse")
    if req.delay_ms + req.width_ms >= req.period_ms:
        raise HTTPException(400, "Pulse delay + width must fit inside the period")
    wire = resolve_wire(req.wire, req.four_wire)
    if wire is not None:
        SETTINGS["four_wire"] = wire
        emit("settings", settings=settings_public())
    params = req.model_dump()
    params["four_wire"] = SETTINGS["four_wire"]
    res = start_job("pulse", params, run_pulse)
    add_log(None, f"pulse train starting in "
                  f"{SETTINGS['four_wire'] and '4-wire' or '2-wire'}", "info")
    if SESSION:
        SESSION.event(f"pulse start {params}")
    return res


# ---------------------------------------------------------------------------
# 3-gate measurement: one unit drives, the other measures
# ---------------------------------------------------------------------------

def run_gate(stop: threading.Event) -> None:
    """Drive the gate with one SMU while the other measures the channel.

    Pulse mode is instrument-timed on both units: the driver owns its pulse
    train, the measuring unit arms a timer acquisition with the same period and
    an acquire delay that centres each integration window inside the pulse, so
    every point is taken *during* the gate pulse without host round trips in
    the loop.  DC mode simply paces spot readings while the driver sits at a
    constant level.
    """
    p = JOB["params"]
    gate_letter = str(p["gate"]).upper()
    gate = DEVICES.get(gate_letter)
    chan = DEVICES.get("B" if gate_letter == "A" else "A")
    if gate is None or chan is None:
        raise RuntimeError("Unknown device")
    if not (gate.connected and chan.connected):
        raise RuntimeError("The 3-gate measurement needs BOTH units connected "
                           f"(gate {gate_letter}: "
                           f"{'ok' if gate.connected else 'not connected'}, "
                           f"channel {chan.letter}: "
                           f"{'ok' if chan.connected else 'not connected'})")
    if gate.idn and gate.idn == chan.idn:
        raise RuntimeError(f"Cards {gate_letter} and {chan.letter} are the same "
                           f"instrument ({gate.idn})")

    mode = str(p["mode"]).lower()
    run_id = JOB["id"]
    count = int(p["count"])
    src_gate = "VOLT" if str(p["source"]).upper().startswith("V") else "CURR"
    src_chan = "VOLT" if str(p["chan_source"]).upper().startswith("V") else "CURR"
    meas = "CURR" if src_chan == "VOLT" else "VOLT"
    period = p["period_ms"] / 1000.0
    wire = p.get("four_wire", SETTINGS["four_wire"])
    gate_level = float(p["peak"]) if mode == "pulse" else float(p["base"])

    emit("gate_start", run_id=run_id, gate=gate_letter, channel=chan.letter,
         mode=mode, measure=meas, params=p)

    values: list[float] = []
    rows: list[dict] = []
    skew = 0.0

    def add_point(volts: float, amps: float, drive: float) -> None:
        index = len(values)
        m = metrics(volts, amps)
        measured = amps if src_chan == "VOLT" else volts
        values.append(measured)
        rows.append({"index": index, "x": drive, "measured": measured, **m})
        if SESSION:
            SESSION.add_gate_point(run_id, "channel", chan.letter, index,
                                   drive, m, now_iso())
        emit("gate_point", run_id=run_id, role="channel",
             device=chan.letter, index=index, x=drive, measured=measured, **m)
        JOB["progress"] = len(values)

    def drain(pairs: list[tuple[float, float]], drive: float = gate_level) -> None:
        """Log every sample the instrument holds that we have not seen yet."""
        for volts, amps in pairs[len(values):]:
            add_point(volts, amps, drive)

    try:
        if mode == "pulse":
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

            deadline = time.perf_counter() + count * period + 0.5
            while time.perf_counter() < deadline and not stop.is_set():
                with IO_LOCK:
                    volts, amps = chan.smu.fetch_arrays()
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
            for index in range(count):
                if stop.is_set():
                    break
                time.sleep(step)
                with IO_LOCK:
                    volts, amps = chan.smu.measure_both()
                add_point(volts, amps, gate_level)
                emit("job", job=job_public())
        else:  # sweep: hold the measuring side, step the driver's level
            x_start, x_stop = float(p["start"]), float(p["stop"])
            n = max(1, int(p["points"]))
            xs = ([x_start] if n == 1 else
                  [x_start + (x_stop - x_start) * i / (n - 1) for i in range(n)])
            dwell = float(p["dwell_ms"]) / 1000.0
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
                add_point(volts, amps, x)
                emit("job", job=job_public())
            gate_level = xs[-1] if xs else gate_level
    finally:
        with IO_LOCK:
            for dev in (chan, gate):
                try:
                    dev.smu.abort()
                except smu.SmuError:
                    pass
            if mode == "pulse":
                try:
                    volts, amps = chan.smu.fetch_arrays()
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

    # The two clocks are independent, so the integration window can only be
    # trusted to sit inside the pulse while the start skew is a small fraction
    # of the width.  Say so instead of publishing points that may be base-level.
    warning = ""
    if mode == "pulse" and not values:
        warning = ("no samples came back: check the trigger model on the "
                   "measuring unit")
    elif mode == "pulse" and skew * 1e3 > max(p["width_ms"] / 2.0, 0.05):
        warning = (f"start skew {skew * 1e3:.2f} ms is wider than half the "
                   f"pulse ({p['width_ms']:.2f} ms): the integration window may "
                   f"miss the pulse -- lengthen the pulse or the gate delay")
    elif mode == "pulse" and values and stats["max"] is not None \
            and stats["min"] is not None \
            and abs(stats["max"] - stats["min"]) < 1e-12 * max(1.0, abs(stats["max"])):
        warning = ("every point reads the same value: either the DUT does not "
                   "respond to the gate, or the window is sampling the base "
                   "level -- check the wiring and the gate delay")

    series = {"channel": {"device": chan.letter, "values": values,
                          "stats": stats, "rows": rows}}
    emit("gate_done", run_id=run_id, aborted=stop.is_set(), series=series,
         gate=gate_letter, mode=mode, measure=meas, skew_ms=skew * 1e3,
         warning=warning, output_off=bool(p.get("output_off", True)))
    LAST_RUN["gate"] = {
        "run_id": run_id, "gate": gate_letter, "channel": chan.letter,
        "mode": mode, "measure": meas, "params": p, "series": series,
        "skew_ms": skew * 1e3, "aborted": stop.is_set(), "warning": warning,
    }
    if SESSION:
        SESSION.event(f"gate {run_id} finished ({len(values)} points, "
                      f"{gate_letter} drove)")


@app.post("/api/jobs/gate")
def start_gate(req: GateRequest) -> dict:
    devs = require_job_targets()
    if len(devs) < 2:
        raise HTTPException(409, "The 3-gate measurement needs both units "
                                 "connected")
    gate_letter = req.gate.upper()
    if gate_letter not in ("A", "B"):
        raise HTTPException(400, "gate must be A or B")
    if req.mode.lower() not in ("pulse", "dc", "sweep"):
        raise HTTPException(400, "mode must be pulse, dc or sweep")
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
    params["four_wire"] = SETTINGS["four_wire"]
    if params["mode"].lower() != "sweep":
        # JOB total is points-or-count; a pulse/DC run counts samples
        params.pop("points", None)
    res = start_job("gate", params, run_gate)
    drive = {"pulse": "pulse", "dc": "DC", "sweep": "gate sweep"}[
        params["mode"].lower()]
    add_log(None, f"3-gate: {gate_letter} drives ({drive}), "
                  f"{'A' if gate_letter == 'B' else 'B'} measures", "info")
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
    if kind == "all":
        data = SESSION.zip_bytes()
        return Response(data, media_type="application/zip", headers={
            "Content-Disposition": f'attachment; filename="{SESSION.id}.zip"'})
    path = paths.get(kind)
    if path is None or not path.exists():
        raise HTTPException(404, f"Unknown export {kind}")
    media = "application/json" if path.suffix == ".json" else "text/csv"
    return FileResponse(path, media_type=media, filename=path.name)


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

