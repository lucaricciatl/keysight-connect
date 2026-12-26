"""Keysight B2901B (B2900B series) precision SMU control over LAN.

Pure-Python SCPI/VISA layer with no GUI dependencies, so it can be imported
from scripts, notebooks or the Tkinter front-end in keysight_gui.py.

Transport: TCP/IP socket (port 5025), VXI-11, or any full VISA resource
string.  pyvisa-py is enough -- no NI-VISA / Keysight IO Libraries required.
"""

from __future__ import annotations

import contextlib
import math
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Iterable, Optional, Sequence

import pyvisa

# --------------------------------------------------------------------------
# constants
# --------------------------------------------------------------------------

DEFAULT_PORT = 5025          # raw SCPI socket on B2900B series
TIMEOUT_MS = 10_000

VOLT_RANGES = (0.2, 2.0, 20.0, 200.0)                       # V
CURR_RANGES = (1e-6, 1e-5, 1e-4, 1e-3, 1e-2, 1e-1, 1.0, 3.0)  # A
MAX_VOLT = 210.0             # B2901B: 210 V
MAX_CURR = 3.03              # B2901B: 3.03 A
#: Shortest pulse this generator produces -- :SOUR:PULS:WIDTh? MIN answers 50 us
#: on firmware 5.0.2029.  It is what caps a square-wave AC read at 10 kHz: half
#: a period of a 50 % wave cannot be narrower than this.
MIN_PULSE_WIDTH_S = 50e-6

WIRE_MODES = ("2W", "4W")    # local (2-wire) or remote/Kelvin (4-wire) sensing


# A B2900 answers this when it has no reading for a requested element: it is
# the "not a number" sentinel, not a measurement.  Dividing it by itself even
# yields a plausible-looking 1 ohm, so it must never reach the UI or the CSV.
SENTINEL = 9.0e37


def sane(value: Optional[float]) -> Optional[float]:
    """Drop the overflow sentinel, NaN and infinity; keep real readings."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or abs(v) >= SENTINEL:
        return None
    return v


# How close to a measurement range's own full scale counts as "sitting on the
# limit" rather than a reading: 100 ppm of the range (200 uV on the 2 V range),
# which is wider than the answer's noise and narrower than anything a real
# measurement reaches.
RANGE_LIMIT_TOL = 1e-4


def pinned_voltage(value: Optional[float],
                   volt_range: Optional[float],
                   level: Optional[float] = None) -> bool:
    """True when ``value`` is the measurement range's own full scale.

    A timer-armed burst measures on a *fixed* range -- the instrument cannot
    re-range between its samples without breaking the timing.  On a card whose
    level is far below that range (0.1 mV on the 2 V range) this firmware then
    answers the range's full scale for every sample: a flat -2.000000 V with the
    range's own noise on it.  That number is the limit, not a measurement, and
    published as one it draws a trace and an R = V/I out of nothing.

    ``level`` is the level the card was programmed to.  When it fills the range
    (2 V on the 2 V range) a reading at the top is just a reading, so nothing is
    called pinned there: only a card whose own output cannot be that big.
    """
    v = sane(value)
    if v is None or volt_range is None:
        return False
    try:
        limit = abs(float(volt_range))
    except (TypeError, ValueError):
        return False
    if not math.isfinite(limit) or limit <= 0:
        return False
    if level is not None:
        try:
            driven = abs(float(level))
        except (TypeError, ValueError):
            driven = None
        if driven is not None and driven >= limit * 0.5:
            return False
    return abs(abs(v) - limit) <= limit * RANGE_LIMIT_TOL


class SmuError(RuntimeError):
    """Anything that went wrong talking to the instrument."""


_NETWORK_HINTS = ("broken pipe", "refused", "timed out", "timeout",
                  "errno 61", "errno 111", "errno 32", "no route",
                  "unreachable", "connection reset")


def _connection_hint(exc: BaseException) -> str:
    text = str(exc).lower()
    if any(key in text for key in _NETWORK_HINTS):
        return ("\n\nThe TCP connection failed: nothing usable is answering at "
                "that address/port. Check the IP, make sure LAN is enabled on "
                "the instrument (I/O > LAN), and that port 5025 is reachable "
                "(try `nc -vz <ip> 5025`).")
    return ""


def _wrap(action: str, exc: BaseException) -> "SmuError":
    if isinstance(exc, SmuError):
        return exc
    return SmuError(f"{action}  ->  {exc}{_connection_hint(exc)}")


def _timed_out(exc: BaseException) -> bool:
    """True for a read timeout (VI_ERROR_TMO / pyvisa TimeoutExpired)."""
    text = str(exc).lower()
    return "vi_error_tmo" in text or "timeout" in text or "timed out" in text


def limit_state(source_func: str, compliance: float,
                volts: Optional[float], amps: Optional[float],
                level: Optional[float] = None) -> Optional[str]:
    """Which quantity the source is pinned on, if any.

    A source sits on its limit when the DUT asks for more than the compliance
    allows: a voltage source then holds the *current* at the limit (the
    voltage sags), a current source holds the *voltage* at the limit (the
    current sags to whatever the DUT draws at that voltage).  Reported so the
    readout can say "1.00 uA limit" instead of leaving the operator to work
    out why the set level is not the number on screen.

    ``level`` (what the card is programmed to) makes the test ask the physical
    question instead of only the numeric one.  An instrument regulating at its
    limit commonly reports a shade under the compliance -- 9.25 uA against a
    10 uA limit is 92 %, not 98 % -- and a source that is a few percent short
    of the limit still cannot pull the terminals to its setpoint.  So: near
    the limit *and* not holding the level is the same story the 98 % rule
    catches, and saying so is what explains a 0 V setting beside a 3.7 V
    reading.
    """
    lim = abs(float(compliance or 0.0))
    if lim <= 0:
        return None
    near = 0.90 * lim
    if str(source_func).strip().upper().startswith("V"):
        i = sane(amps)
        if i is None:
            return None
        if abs(i) >= 0.98 * lim:
            return "current"
        v = sane(volts)
        if v is not None and abs(i) >= near and level is not None:
            # 2 % of the level (or 1 mV, whichever is larger) is the error a
            # source holding its setpoint is allowed to show.
            tol = max(1e-3, 0.02 * abs(float(level)))
            if abs(v - float(level)) > tol:
                return "current"
        return None
    v = sane(volts)
    if v is None:
        return None
    if abs(v) >= 0.98 * lim:
        return "voltage"
    i = sane(amps)
    if i is not None and abs(v) >= near and level is not None:
        tol = max(1e-9, 0.02 * abs(float(level)))
        if abs(i - float(level)) > tol:
            return "voltage"
    return None


# --------------------------------------------------------------------------
# address helpers
# --------------------------------------------------------------------------

def build_address(ip_or_resource: str, port: int = DEFAULT_PORT,
                  transport: str = "socket") -> str:
    """Return a VISA resource string.

    Accepts a bare IPv4 address/hostname, or an already-complete VISA
    resource string which is passed through untouched.
    """
    text = ip_or_resource.strip()
    if not text:
        raise SmuError("Empty address")
    if re.match(r"^(TCPIP|USB|GPIB|ASRL|PXI)", text, re.IGNORECASE):
        return text
    if transport == "socket":
        return f"TCPIP0::{text}::{int(port)}::SOCKET"
    if transport == "vxi11":
        return f"TCPIP0::{text}::inst0::INSTR"
    raise SmuError(f"Unknown transport {transport!r}")


def pick_range(value: float, ranges: Sequence[float]) -> float:
    """Smallest instrument range that covers abs(value)."""
    mag = abs(float(value))
    for r in ranges:
        if mag <= r:
            return r
    return ranges[-1]


def norm_wire(value: object) -> bool:
    """Normalise any 2W/4W spelling into a ``four_wire`` boolean.

    Accepts ``True``/``False``, the ints 2 and 4, and strings such as
    ``"2W"``, ``"4-wire"``, ``"FOURWIRE"``, ``"REMOTE"``, ``"ON"``/``"OFF"``.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if int(value) == 4:
            return True
        if int(value) == 2:
            return False
        raise SmuError(f"Unknown wire mode {value!r} (use 2W or 4W)")
    text = re.sub(r"[^A-Z0-9]", "", str(value).upper())
    if text in ("4W", "4WIRE", "FOURWIRE", "FOUR", "4",
                "KELVIN", "REMOTE", "ON", "TRUE"):
        return True
    if text in ("2W", "2WIRE", "TWOWIRE", "TWO", "2", "LOCAL", "OFF", "FALSE"):
        return False
    raise SmuError(f"Unknown wire mode {value!r} (use 2W or 4W)")


def wire_label(four_wire: bool) -> str:
    """Canonical short label for a sensing mode."""
    return "4W" if four_wire else "2W"


# --------------------------------------------------------------------------
# sweep shape: single (either direction) or double
# --------------------------------------------------------------------------

SWEEP_DIRECTIONS = ("forward", "reverse", "double")

_DIRECTION_ALIASES = {
    "forward": ("FORWARD", "FWD", "DIRECT", "UP", "SINGLE", "STARTSTOP"),
    "reverse": ("REVERSE", "REV", "BACKWARD", "BACK", "DOWN", "STOPSTART"),
    "double": ("DOUBLE", "BOTH", "BIDIRECTIONAL", "BIDIR", "LOOP",
               "ROUNDTRIP", "UPDOWN", "FWDREV"),
}


def norm_direction(value: object) -> str:
    """Normalise any sweep-direction spelling to forward / reverse / double.

    Accepts the UI words (``forward``, ``reverse``, ``double``), common
    synonyms (``direct``, ``up``, ``single``, ``back``, ``both``, ``bidir``)
    and ignores case, spaces and punctuation.
    """
    text = re.sub(r"[^A-Z0-9]", "", str(value if value is not None else "forward").upper())
    for name, aliases in _DIRECTION_ALIASES.items():
        if text in aliases:
            return name
    raise SmuError(f"Unknown sweep direction {value!r} "
                   f"(use one of {', '.join(SWEEP_DIRECTIONS)})")


def sweep_legs(direction: object, start: float,
               stop: float) -> list[tuple[str, float, float]]:
    """Turn a sweep direction into the ramps to run, in order.

    Yields ``(leg, from, to)`` triples where ``leg`` is ``"fwd"`` or
    ``"rev"``:

        forward    [("fwd", start, stop)]
        reverse    [("rev", stop, start)]
        double     [("fwd", start, stop), ("rev", stop, start)]

    Every leg ramps between its endpoints inclusive, so a double sweep
    measures the turnaround point twice: the repeated sample at ``stop`` (and
    at ``start`` when the reverse leg ends) is a free repeatability check.
    """
    mode = norm_direction(direction)
    if mode == "forward":
        return [("fwd", float(start), float(stop))]
    if mode == "reverse":
        return [("rev", float(stop), float(start))]
    return [("fwd", float(start), float(stop)), ("rev", float(stop), float(start))]



def scan_lan(ip_hint: str, port: int = DEFAULT_PORT,
             timeout: float = 0.25,
             workers: int = 48,
             log: Optional[Callable[[str], None]] = None) -> list[dict]:
    """Scan the /24 around *ip_hint* for SCPI instruments on *port*.

    Returns a list of {"ip", "idn"} dicts for hosts that answered *IDN?.
    """
    log = log or (lambda s: None)
    match = re.match(r"^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$", ip_hint.strip())
    if not match:
        raise SmuError("Enter an IPv4 address first (e.g. 192.168.1.42)")
    base = ".".join(match.groups()[:3])

    def probe(host: str) -> Optional[dict]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            if s.connect_ex((host, port)) != 0:
                return None
            s.settimeout(1.5)
            s.sendall(b"*IDN?\n")
            data = s.recv(1024).decode("ascii", "replace").strip()
            return {"ip": host, "idn": data}
        except OSError:
            return None
        finally:
            s.close()

    hosts = [f"{base}.{i}" for i in range(1, 255)]
    found: list[dict] = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for result in pool.map(probe, hosts):
            if result:
                found.append(result)
                log(f"found {result['ip']}: {result['idn']}")
    return found


# --------------------------------------------------------------------------
# connection plumbing shared by every unit
# --------------------------------------------------------------------------

# backend name -> ResourceManager.  Building a manager probes for a system
# VISA install (a failed library load when there is none), and pyvisa-py's
# "@py" manager is a process-wide singleton anyway, so build each once.
_RMS: dict[str, "pyvisa.ResourceManager"] = {}
_RM_LOCK = threading.Lock()


def resource_manager(backend: str = "auto") -> tuple["pyvisa.ResourceManager", str]:
    """Return (manager, backend name), reusing the process-wide instance."""
    with _RM_LOCK:
        if backend in _RMS:
            rm = _RMS[backend]
            return rm, getattr(rm, "_backend_name", backend)
        if backend == "auto":
            try:
                rm = pyvisa.ResourceManager()                # system VISA if any
            except Exception:
                rm = pyvisa.ResourceManager("@py")            # pyvisa-py fallback
        else:
            rm = pyvisa.ResourceManager(backend)
        lib = getattr(rm.visalib, "library_path", "")
        name = "pyvisa-py" if str(lib) == "py" else str(lib or backend)
        rm._backend_name = name                                      # type: ignore[attr-defined]
        _RMS[backend] = rm
        return rm, name


# Error-queue codes that mean "this message could not be parsed", as opposed
# to a setting the instrument understood and refused.
_PARSE_ERRORS = ("-102", "-109", "-112", "-113", "-114", "-117", "-161")


def tune_socket(inst) -> None:
    """Disable Nagle on a raw TCPIP SOCKET session.

    Without TCP_NODELAY every small write waits for the peer's delayed ACK, so
    a settings/read sequence that is already a round trip each pays up to
    ~40 ms extra per exchange -- the classic "the app talks to the SMU but
    every click takes half a second" latency.  It is worth reaching for the
    socket: pyvisa-py 0.8.1 does not answer ``set_visa_attribute`` for
    TCPIP_NODELAY (pyvisa sends 0x3FFF019A, the backend's table key differs,
    so the call fails with UnknownAttribute and leaves Nagle on).  VXI-11,
    HiSLIP and USBTMC sessions have no such socket and are left alone.
    """
    if "::SOCKET" not in str(getattr(inst, "resource_name", "")):
        return
    try:                                  # pyvisa-py: the socket the session owns
        sock = getattr(inst.visalib.sessions[inst.session], "interface", None)
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return
    except Exception:                     # noqa: BLE001
        pass
    try:                                  # system VISA implements the attribute
        inst.set_visa_attribute(
            pyvisa.constants.ResourceAttribute.tcpip_nodelay, True)  # type: ignore[attr-defined]
    except Exception:                     # noqa: BLE001
        pass


# --------------------------------------------------------------------------
# instrument
# --------------------------------------------------------------------------

def sense_cmds() -> list[str]:
    """Commands that leave exactly VOLT and CURR enabled.

    ``:SENSe:FUNCtion "CURR"`` only *adds* CURR, so anything left enabled by
    an earlier session (a RES function silently puts the source into current
    mode) has to be switched off first, and the list has to be rebuilt one
    function at a time: a multi-parameter ``:SENSe:FUNCtion:OFF
    "VOLT","CURR","RES"`` leaves the acquisition channel unarmed on this
    firmware.  Returned as a list so it can ride along in one batched write.
    """
    return ([f':SENSe:FUNCtion:OFF "{n}"' for n in ("VOLT", "CURR", "RES")]
            + [f':SENSe:FUNCtion:ON "{n}"' for n in ("VOLT", "CURR")])


# The B2900B/BL's own noise controls.  What it has is an integration time (the
# ADC aperture, 8 us to 2 s), an auto-zero correction, and an analogue low-pass
# on the *output* -- not the measurement averaging of older SMUs, whose
# :SENSe:AVERage commands this firmware accepts and ignores.  Aperture is the
# one that changes how much noise a reading carries; the output filter changes
# what the DUT is driven with, so a noisy source is not mistaken for a noisy
# DUT.
APERTURE_MIN_S = 8e-6
APERTURE_MAX_S = 2.0
OUTPUT_FILTER_MIN_HZ = 31.830
OUTPUT_FILTER_MAX_HZ = 31_831.0


def filter_cmds(aperture_s: "float | str | None" = None,
                 zero_cancel: Optional[bool] = None,
                 output_filter: Optional[bool] = None,
                 output_filter_hz: Optional[float] = None) -> list[str]:
    """SCPI lines for the instrument's own filtering, in one batch.

    ``aperture_s`` is the integration time in seconds; the string ``"auto"``
    (or a value <= 0) hands the choice back to the instrument, which picks one
    that suits the range.  ``output_filter_hz`` sets the analogue low-pass
    cutoff; the B2900 ignores it while its own automatic filter mode is on, so
    that is switched off first.

    ``zero_cancel`` is the B2900's null function (:CALCulate2:NULL), *not* the
    ``:SYSTem:AZERo`` of older SMUs: that mnemonic appears only in the B2900B
    reference's "conventional commands -- ignored" list, and a real unit answers
    -113 Undefined header to it, which then poisons the error queue and every
    measurement after it.
    """
    cmds: list[str] = []
    if aperture_s is not None:
        if isinstance(aperture_s, str) or float(aperture_s) <= 0:
            for f in ("VOLTage", "CURRent"):
                cmds.append(f":SENSe:{f}:APERture:AUTO ON")
        else:
            s = min(max(float(aperture_s), APERTURE_MIN_S), APERTURE_MAX_S)
            for f in ("VOLTage", "CURRent"):
                cmds.append(f":SENSe:{f}:APERture:AUTO OFF")
                cmds.append(f":SENSe:{f}:APERture {s:.9g}")
    if output_filter is not None:
        cmds.append(f":OUTPut:FILTer {'ON' if output_filter else 'OFF'}")
        if output_filter and output_filter_hz:
            hz = min(max(float(output_filter_hz), OUTPUT_FILTER_MIN_HZ),
                     OUTPUT_FILTER_MAX_HZ)
            cmds.append(":OUTPut:FILTer:AUTO OFF")
            cmds.append(f":OUTPut:FILTer:FREQuency {hz:.9g}")
    if zero_cancel is not None:
        cmds.append(f":CALCulate2:NULL:STATe {'ON' if zero_cancel else 'OFF'}")
    return cmds



class B2901B:
    """Thin, explicit wrapper around the B2900B SCPI command set."""

    def __init__(self, log: Optional[Callable[[str], None]] = None) -> None:
        self.log = log or (lambda s: None)
        # Mnemonics this instrument answered -113 to.  Remembered for the life
        # of the session so a filter line borrowed from another SMU family is
        # reported once instead of failing every measurement afterwards.
        self.bad_commands: set[str] = set()
        self.rm: Optional[pyvisa.ResourceManager] = None
        self.inst = None
        self.address = ""
        self.idn = ""
        self.timeout_ms = TIMEOUT_MS
        self.backend = ""
        # Latest programmed source level and output state, tracked so a dead
        # :READ? answer (both elements at zero) can be told apart from a
        # legitimate measurement of a 0 V / 0 A circuit.
        self.source_level = 0.0
        self.source_func = "VOLT"
        self.compliance_level = 0.0
        self.output_on = False
        self.revives = 0
        #: The source function the last pulse train was programmed with, so
        #: pulse_peak() can address :SOUR:{src}:TRIGgered without guessing.
        self.pulse_src = ""
        # The high capacitance mnemonic this unit answers, once discovered:
        # None = not asked yet, "" = asked and this firmware has none.
        self._hcap_cmd: Optional[str] = None
        self._pair_format = False
        # How long to wait before probing a triggered read that answered
        # nothing / did not answer at all.  Grows when :READ? times out, so a
        # stream does not spend most of its time waiting out the timeout.
        self._pair_retry_s = self.PAIR_RETRY_S
        # Why the last V/I pair came from spot measurements instead of one
        # trigger; the readout panel shows it.  None when the pair was normal.
        self.last_pair_note: Optional[str] = None
        # True while an acquisition is configured for several samples per
        # trigger (pulse train, timer burst); restore_auto_trigger() puts the
        # counts back to one so a later :READ? answers immediately.
        self._multi_count = False
        # The element order an armed burst answers in (:FORMat:ELEMents:SENSe),
        # remembered so fetch_arrays can split one combined answer instead of
        # trusting two element-name fetches.
        self._array_elems: tuple[str, ...] = ("VOLT", "CURR")
        # The voltage *measurement* range the last armed burst used.  A burst
        # cannot re-range, so a reading sitting on this range's own full scale
        # is the limit answering, not a measurement (see pinned_voltage()), and
        # a sample count so the panel can say how many there were.
        self.sense_volt_range: Optional[float] = None
        self.pinned_samples = 0
        # True while several settings may ride in one SCPI message.  Switched
        # off for a unit that rejects compound messages (see write_block).
        self.batching = True

        # True once the triggered acquisition has been found blind and the
        # pair is being taken with two spot measurements instead.
        self.spot_mode = False
        self._last_pair_try = 0.0
        self._last_revive = 0.0

    # -- lifecycle ---------------------------------------------------------

    def open(self, address: str, timeout_ms: int = TIMEOUT_MS,
             backend: str = "auto") -> str:
        """Open the resource, query *IDN? and return it."""
        self.close()

        self.rm, self.backend = resource_manager(backend)

        try:
            inst = self.rm.open_resource(address)
        except Exception as exc:
            self._shutdown_rm()
            raise _wrap(f"Cannot open {address}", exc) from exc

        inst.timeout = int(timeout_ms)
        try:
            inst.write_termination = "\n"
            inst.read_termination = "\n"
        except Exception:
            pass
        tune_socket(inst)

        self.inst = inst
        self.address = address
        self.timeout_ms = int(timeout_ms)

        try:
            idn = self.query("*IDN?").strip()
        except Exception as exc:
            self.close()
            raise SmuError(
                f"Reached {address} but got no answer to *IDN?.\n{exc}"
                + (_connection_hint(exc) or
                   "\n\nThe port opened but the instrument did not reply. If "
                   "the socket is not the SCPI port, try the VXI-11 transport.")
            ) from exc

        self.idn = idn
        # The high capacitance mnemonic belongs to the firmware, not to this
        # object: a session opened on a different unit has to be probed again.
        self._hcap_cmd = None
        if "B290" not in idn.upper():
            self.log(f"warning: unexpected instrument IDN: {idn}")
        self.write("*CLS")
        self.log(f"connected: {address} -> {idn}")
        return idn

    def close(self) -> None:
        if self.inst is not None:
            try:
                self.inst.close()
            except Exception:
                pass
            self.inst = None
        self._shutdown_rm()
        self.idn = ""
        self.address = ""
        self.output_on = False
        self.source_level = 0.0
        self.source_func = "VOLT"
        self.compliance_level = 0.0
        self._pair_format = False
        self.spot_mode = False
        self._last_pair_try = 0.0
        self._last_revive = 0.0
        self._pair_retry_s = self.PAIR_RETRY_S
        self.last_pair_note = None

    def _shutdown_rm(self) -> None:
        if self.rm is None:
            return
        # The manager is process-wide and shared (see resource_manager()): every
        # device on the bench uses the same one, so closing it here would tear
        # down the *other* device's live session -- that is the "connect a
        # second unit and the first one goes unresponsive" bug.  Drop the
        # reference and let the process keep it.
        self.rm = None

    def safe_shutdown(self) -> None:
        """Best effort: output off, front panel back to local, port closed.

        Runs with a short timeout so disconnecting a dead/unresponsive unit
        cannot block the whole backend for the full command timeout twice.
        """
        if self.inst is None:
            return
        old_timeout = None
        try:
            old_timeout = self.inst.timeout
            self.inst.timeout = 500      # 500 ms is plenty for a healthy unit
        except Exception:                # noqa: BLE001
            old_timeout = None
        try:
            for cmd in (":OUTPut OFF", ":SYSTem:LOCal"):
                try:
                    self.inst.write(cmd)
                except Exception:        # noqa: BLE001
                    pass
        finally:
            if old_timeout is not None:
                try:
                    self.inst.timeout = old_timeout
                except Exception:        # noqa: BLE001
                    pass
        self.close()

    def reboot(self, settle_s: float = 0.35, retry_s: float = 6.0) -> dict:
        """Restart this unit's session from a clean slate.

        A B2900B cannot be power-cycled over the link: its command set has no
        restart command (``:SYSTem:REBoot`` is not in the B2900B/BL SCPI
        Command Reference -- the SYSTem subsystem offers BEEPer, COMMunicate,
        DATE, ERRor, LANGuage, PRESet, SET, TIME, VERSion and nothing that
        restarts the unit).  What a socket *can* do is what a tired operator
        does at the bench: switch the output off, ``*RST`` the instrument back
        to its power-on state, drop the session and open a fresh one.  That
        clears the state a stalled run leaves behind -- a trigger model that
        is not idle, a multi-sample acquisition, an element list nobody asked
        for -- without somebody walking over to the mains switch.

        The caller holds the instrument lock and must re-apply its own setup
        afterwards: ``*RST`` leaves the unit at VOLT 0, output off, 2-wire,
        1 mA compliance.
        """
        if self.inst is None:
            raise SmuError("Not connected")
        address, timeout_ms = self.address, self.timeout_ms
        started = time.perf_counter()
        # Best effort: a unit that refuses one of these is still worth
        # reopening, and *RST is the one that matters.
        for cmd in (":ABORt", ":OUTPut OFF", "*RST", "*CLS"):
            try:
                self.write(cmd)
            except SmuError as exc:          # noqa: PERF203 - each is optional
                self.log(f"!! {cmd} during reboot: {exc}")
        self.close()                 # drops the socket and every session flag
        self.log(f"session to {address} closed for a restart")
        deadline = time.monotonic() + retry_s
        while True:
            time.sleep(settle_s)
            try:
                idn = self.open(address, timeout_ms=timeout_ms)
                break
            except SmuError as exc:
                if time.monotonic() >= deadline:
                    raise SmuError(
                        f"{address} did not accept a new session within "
                        f"{retry_s:.0f} s of the reset -- the unit is off, off "
                        f"the LAN, or its SCPI port is already taken. [{exc}]"
                    ) from exc
                self.log(f"!! reopen of {address} failed ({exc}); retrying")
        return {"idn": idn, "address": address,
                "elapsed_ms": (time.perf_counter() - started) * 1e3}

    @property
    def connected(self) -> bool:
        return self.inst is not None

    # -- raw I/O -----------------------------------------------------------

    def write(self, cmd: str) -> None:
        if self.inst is None:
            raise SmuError("Not connected")
        self.log(f"> {cmd}")
        try:
            self.inst.write(cmd)
        except Exception as exc:                      # noqa: BLE001
            raise _wrap(cmd, exc) from exc

    def write_many(self, cmds: "list[str] | tuple[str, ...]",
                   force_single: bool = False) -> None:
        """Send a sequence of settings as one SCPI message.

        Every separate write is a round trip, and a burst of write/read pairs
        pays Nagle's delayed-ACK penalty on top.  A block of settings has no
        reason to be host-paced: the instrument executes the parts in order and
        reports any rejection through the error queue that check() drains
        afterwards, so one datagram replaces N round trips.
        """
        if self.inst is None:
            raise SmuError("Not connected")
        parts = [c for c in cmds if c]
        if not parts:
            return
        if len(parts) == 1 or force_single or not self.batching:
            for c in parts:
                self.write(c)
            return
        line = ";".join(parts)
        for c in parts:
            self.log(f"> {c}")
        try:
            self.inst.write(line)
        except Exception as exc:                      # noqa: BLE001
            raise _wrap(line, exc) from exc

    def write_block(self, cmds: "list[str] | tuple[str, ...]",
                    verify: Callable[[], None]) -> None:
        """Send a settings block in one message, verify, else fall back.

        A compound message is one round trip instead of N, but a firmware that
        caps the message length (or refuses a common command inside a compound
        message) would lose the whole block.  If the verification read-back
        reports an error the block is resent one command per message and
        batching is switched off for this device, so an instrument that cannot
        take compound messages degrades to the old pacing instead of failing.
        """
        parts = [c for c in cmds if c]
        if not parts:
            return
        if self.batching and len(parts) > 1:
            self.write_many(parts)
            try:
                verify()
                return
            except SmuError as exc:
                # Only a message the instrument could not *parse* justifies
                # abandoning compound messages; a settings refusal (-221, a
                # refused 4-wire range, ...) would fail identically one
                # command per message and must reach the caller unchanged.
                if not any(code in str(exc) for code in _PARSE_ERRORS):
                    raise
                self.log(f"settings block rejected ({exc}); "
                         f"retrying one command per message")
                self.batching = False
                self.write("*CLS")     # drop the errors the batch queued
        self.write_many(parts, force_single=True)
        verify()

    def query(self, cmd: str) -> str:
        if self.inst is None:
            raise SmuError("Not connected")
        self.log(f"> {cmd}")
        try:
            answer = self.inst.query(cmd).strip()
        except Exception as exc:                      # noqa: BLE001
            if self.idn:      # only an established session is worth recovering
                self._resync()
            # A timeout on a *query* is the instrument declining to answer this
            # command, not a dead link: the session was established and the
            # next command will answer.  Blaming the TCP connection sends the
            # operator off to check cables while the real cause is a refused
            # acquisition (for example :READ? after -221 "Settings conflict").
            if _timed_out(exc) and self.idn:
                raise SmuError(
                    f"{cmd} was not answered within {self.timeout_ms} ms. The "
                    f"link is up (other commands answer), so this is the "
                    f"instrument refusing this one -- typically an acquisition "
                    f"that will not start.  [{exc}]") from exc
            raise _wrap(cmd, exc) from exc
        self.log(f"< {answer}")
        return answer

    def _resync(self) -> None:
        """Throw away a half-finished exchange after a failed query.

        A query that times out leaves its answer in flight: the instrument
        sends it a moment later and the *next* query reads that stale answer,
        so from then on every reading belongs to the previous command and the
        session looks alive while returning nonsense. On a raw SOCKET session
        the only reliable way to drop it is to reopen the socket -- VISA's
        clear() is not implemented for that transport and pyvisa-py blocks in
        it forever, so it is not used here.
        """
        if self.inst is None or not self.address or self.rm is None:
            return
        old = self.inst
        self.inst = None
        try:
            old.close()
        except Exception:              # noqa: BLE001
            pass
        try:
            inst = self.rm.open_resource(self.address)
            inst.timeout = int(self.timeout_ms)
            try:
                inst.write_termination = "\n"
                inst.read_termination = "\n"
            except Exception:          # noqa: BLE001
                pass
            tune_socket(inst)
            self.inst = inst
            self.log(f"session to {self.address} reopened after a failed query")
        except Exception as exc:       # noqa: BLE001
            self.log(f"!! could not reopen {self.address}: {exc}")

    def read(self) -> str:
        if self.inst is None:
            raise SmuError("Not connected")
        try:
            answer = self.inst.read().strip()
        except Exception as exc:                      # noqa: BLE001
            raise _wrap("read", exc) from exc
        self.log(f"< {answer}")
        return answer

    def errors(self) -> list[str]:
        """Drain and return the SCPI error queue (empty list == clean)."""
        out: list[str] = []
        for _ in range(20):
            try:
                raw = self.query(":SYSTem:ERRor?")
            except SmuError:
                break
            if not raw:
                break
            code = raw.split(",")[0].strip()
            if code in ("0", "+0"):
                break
            out.append(raw)
        return out

    def reset(self) -> None:
        self.write("*RST")
        self.write("*CLS")
        self.check()

    # -- state checks ------------------------------------------------------

    def check(self) -> None:
        """Raise if the instrument reports any SCPI error."""
        errs = self.errors()
        if errs:
            raise SmuError("Instrument error: " + " | ".join(errs))

    def set_level(self, value: float) -> None:
        """Program the source level only, for a host-paced sweep."""
        self.write(f":SOURce:{self.source_func} {float(value):.9g}")
        self.source_level = float(value)

    def output_state(self) -> bool:
        return self.query(":OUTPut?").strip() in ("1", "ON")

    def output(self, on: bool, verify: bool = True) -> bool:
        """Switch the output and return the state the instrument reports.

        A pending acquisition makes the change fail with -221 "Acquire trigger
        is not idle" (or -221 "Settings conflict") and the output stays where
        it was -- the panic button then reports success while the terminals are
        still live.  One :ABORt is not always enough: a measurement that was in
        flight re-arms the trigger model in the same instant, so an OFF is
        retried with a fresh :ABORt before it is believed.
        """
        want = "ON" if on else "OFF"
        for attempt in range(3):
            self.write(":ABORt")
            # The short :OUTPut form and the full :OUTPut:STATe node both work;
            # the short one is kept for the mock and older firmware.
            self.write(f":OUTPut:STATe {want}")
            if not verify:
                self.output_on = on
                return on
            state = self.output_state()
            if state == on:
                self.output_on = state
                return state
            if on:
                break                     # switching ON never needs a retry loop
            time.sleep(0.02 * (attempt + 1))
        if not verify:
            return on
        state = self.output_state()
        if state != on:
            raise SmuError(
                f"Instrument did not switch output {want} (reports {state}). "
                f"Something is still arming an acquisition on this card -- stop "
                f"the live readout or the running job and try again.")
        self.output_on = state
        return state

    # -- maintenance: the checks the front panel offers --------------------

    #: High capacitance mode measures a large capacitive load without the SMU
    #: oscillating into it.  It is a front-panel measurement setting whose SCPI
    #: mnemonic is not settled for B2900B firmware 5.0.2029 (the pages this
    #: project could reach do not spell it out), so it is *probed* rather than
    #: assumed: each candidate is asked for its state, and only a mnemonic that
    #: answers a query is ever written to.  A wrong header costs one -113 and
    #: changes nothing; a write to a header that exists but means something
    #: else could move a setting nobody asked for, which is why the write never
    #: comes first.  The mnemonic that works is named in the panel and the log,
    #: so the first real unit settles the question instead of hiding it.
    HCAP_QUERIES = (
        ":SENSe:CURRent:HCAPacitance?",
        ":SYSTem:HCMode?",
        ":SYSTem:HCAPacitance?",
    )

    #: A probe is one command on a socket that may answer nothing at all, so it
    #: waits two seconds and no more: the whole point is not to lose a minute of
    #: the operator's time to a mnemonic this firmware does not have.
    HCAP_PROBE_MS = 2000

    def _hcap_command(self) -> Optional[str]:
        """The mnemonic this unit answers for high capacitance mode (cached)."""
        if self._hcap_cmd is not None:
            return self._hcap_cmd or None
        try:
            for query in self.HCAP_QUERIES:
                # Shorten the wait *per candidate*: a rejected probe costs a
                # timeout, and a timeout makes query() reopen the socket, whose
                # fresh session carries the configured (long) timeout again.
                try:
                    if self.inst is not None:
                        self.inst.timeout = self.HCAP_PROBE_MS
                except Exception:                          # noqa: BLE001
                    pass
                try:
                    answer = self.query(query).strip()
                except SmuError:
                    continue
                if answer in ("0", "1"):
                    self._hcap_cmd = query[:-1]
                    self.log(f"high capacitance mode answers as {self._hcap_cmd}")
                    # Drain the -113s the rejected candidates queued, or the
                    # next check() reports the probe instead of the work.
                    self.errors()
                    return self._hcap_cmd
        finally:
            # Whatever happened (including a reopened session), the socket goes
            # back to the timeout the operator configured.
            try:
                if self.inst is not None:
                    self.inst.timeout = int(self.timeout_ms)
            except Exception:                              # noqa: BLE001
                pass
        self.errors()                  # drop the -113s the probes queued
        self._hcap_cmd = ""
        return None

    def _hcap_read(self, command: str) -> bool:
        answer = self.query(f"{command}?").strip()
        if answer not in ("0", "1"):
            raise SmuError(f"{command}? answered {answer!r}")
        return answer == "1"

    def high_capacitance(self, on: Optional[bool] = None) -> dict:
        """Read (``on`` None) or set high capacitance mode.

        Returns ``{"supported", "on", "command"}``.  A setting is verified by
        reading the state back: a write the instrument ignored would otherwise
        leave the panel claiming a mode the unit is not in, and that is exactly
        the kind of lie that ruins a measurement of a large capacitor.
        """
        command = self._hcap_command()
        if command is None:
            return {"supported": False, "on": None, "command": None}
        if on is None:
            return {"supported": True, "on": self._hcap_read(command),
                    "command": command}
        self.write(f"{command} {'ON' if on else 'OFF'}")
        self.check()
        state = self._hcap_read(command)
        if state != on:
            raise SmuError(
                f"{command} did not take: asked for {'ON' if on else 'OFF'}, the "
                f"instrument reports {'ON' if state else 'OFF'}")
        return {"supported": True, "on": state, "command": command}

    def self_test(self, wait_s: float = 60.0) -> dict:
        """Run the instrument's own self test (``*TST?``).

        The answer is a result code, not a boolean: 0 is a pass and anything
        else is a failure the instrument reports by bit.  The raw code is kept
        so a service call can quote what the unit said.  The caller switches the
        output off first -- a self test is not run into a driven DUT -- and
        re-applies its setup afterwards.
        """
        return self._run_check("*TST?", wait_s, "self test")

    def self_calibrate(self, wait_s: float = 120.0) -> dict:
        """Run the instrument's self calibration (``*CAL?``).

        Tens of seconds on a B2900, and the unit must not be driving a DUT while
        it runs.  Same result shape as self_test().
        """
        return self._run_check("*CAL?", wait_s, "self calibration")

    def _run_check(self, command: str, wait_s: float, what: str) -> dict:
        """Run one query that may legitimately take minutes, and time it.

        The command timeout is widened for the wait and put back afterwards, so
        a wedged unit still fails fast on the next command.
        """
        started = time.perf_counter()
        with self._patience(wait_s):
            raw = self.query(command)
        seconds = round(time.perf_counter() - started, 2)
        match = re.match(r"^([-+]?\d+)", (raw or "").strip())
        if not match:
            raise SmuError(
                f"the {what} answered {raw!r}, which is not a result code -- this "
                f"unit may not support {command}")
        code = int(match.group(1))
        self.errors()          # a check may leave its own complaints behind
        self.log(f"{what}: {command} answered {code} after {seconds:.1f} s")
        return {"command": command, "pass": code == 0, "code": code,
                "raw": raw, "seconds": seconds}

    # -- source / measure --------------------------------------------------

    @staticmethod
    def _norm_func(func: str) -> str:
        f = func.strip().upper()
        if f.startswith("V"):
            return "VOLT"
        if f.startswith("I") or f.startswith("C"):
            return "CURR"
        raise SmuError(f"Unknown source function {func!r}")

    def configure(self, sour_func: str = "VOLT", level: float = 0.0,
                  compliance: float = 1e-3, auto_range: bool = True,
                  sour_range: Optional[float] = None,
                  wire: Optional[object] = None,
                  filters: Optional[dict] = None) -> None:
        """Set source function, level, compliance limit, ranges and sensing.

        ``wire`` selects the measurement wiring: ``"2W"`` (local sense) or
        ``"4W"`` (remote/Kelvin sense).  Leave it None to keep whatever the
        instrument is already set to.

        ``filters`` carries the instrument's own noise controls
        (``aperture_s``, ``auto_zero``, ``output_filter``,
        ``output_filter_hz`` -- see :func:`filter_cmds`) and rides along in the
        same message, so applying them costs no extra round trip.
        """

        src = self._norm_func(sour_func)
        meas = "CURR" if src == "VOLT" else "VOLT"
        level = float(level)
        compliance = float(compliance)
        self.source_func = src
        self.compliance_level = compliance

        if src == "VOLT":
            if abs(level) > MAX_VOLT:
                raise SmuError(f"Level {level} V exceeds the 210 V rating")
        else:
            if abs(level) > MAX_CURR:
                raise SmuError(f"Level {level} A exceeds the 3.03 A rating")
        if compliance <= 0:
            raise SmuError("Compliance must be greater than zero")

        # The host paces its own samples (and sleeps delay_ms between sweep
        # points), so the instrument must not add a settling wait of its own: a
        # leftover :TRIGger:TRANsient:DELay of 50 ms turns every :READ? into a
        # ~90 ms round trip and silently caps the live rate at 5 samples/s
        # whatever interval the UI asks for.
        #
        # Everything below is a plain setting, so it goes out as ONE message:
        # as separate writes this sequence cost ~18 round trips, which is what
        # makes Connect + each configure feel slow over LAN.
        cmds: list[str] = [
            "*CLS",                     # drop stale errors from earlier commands
            ":ABORt",                   # a pending acquisition refuses changes
            ":TRIGger:TRANsient:DELay 0",
            ":TRIGger:ACQuire:DELay 0",
            ":TRIGger:TRANsient:COUNt 1",
            ":TRIGger:ACQuire:COUNt 1",
            # A timer source left over from a burst run makes every :READ? wait
            # for the timer to fire before it answers; 1 ms is effectively
            # immediate and keeps spot reads at the aperture time.
            ":TRIGger:TRANsient:SOURce TIMer",
            ":TRIGger:TRANsient:TIMer 0.001",
            ":TRIGger:ACQuire:TIMer 0.001",
            f":SOURce:FUNCtion:MODE {src}",
            ":SOURce:FUNCtion:SHAPe DC",
        ]
        cmds += sense_cmds()
        if wire is not None:
            cmds.append(f":SENSe:REMote {'ON' if norm_wire(wire) else 'OFF'}")
        # compliance = protection on the quantity we are measuring
        cmds.append(f":SENSe:{meas}:PROTection {compliance:.9g}")

        if auto_range:
            cmds.append(f":SOURce:{src}:RANGe:AUTO ON")
            cmds.append(f":SENSe:{meas}:RANGe:AUTO ON")
        else:
            rng = sour_range or pick_range(
                level, VOLT_RANGES if src == "VOLT" else CURR_RANGES)
            cmds.append(f":SOURce:{src}:RANGe {rng:.9g}")
            cmds.append(f":SENSe:{meas}:RANGe:AUTO ON")

        cmds.append(f":SOURce:{src} {level:.9g}")
        self._pair_format = False
        self.source_level = level

        # Two read-backs are not redundant: the enabled sense list and the
        # remote-sense state are the two places this firmware silently keeps
        # the old setting instead of refusing the write.
        def verify() -> None:
            self.verify_sense()
            if wire is not None:
                self.verify_wire(norm_wire(wire))
            try:
                self.query("*OPC?")
            except SmuError:
                pass
            self.check()

        self.write_block(cmds, verify)
        # The filters go out *after* the block, one mnemonic at a time, so a
        # command this firmware does not implement is dropped on its own instead
        # of failing the configure (and leaving a -113 that fails every read
        # afterwards).
        if filters:
            self.set_filters(**{k: v for k, v in filters.items()
                                if v is not None})
        self._multi_count = False
        # A configure rebuilds the acquisition (sense list included), which is
        # exactly what the fallback path does to revive a blind channel: give
        # the triggered read another chance instead of keeping spot readings
        # for the rest of the retry interval.
        self.spot_mode = False
        self._pair_retry_s = self.PAIR_RETRY_S
        self.last_pair_note = None
        self._last_pair_try = 0.0

    # -- the instrument's own filters --------------------------------------
    def set_filters(self, aperture_s: "float | str | None" = None,
                    zero_cancel: Optional[bool] = None,
                    output_filter: Optional[bool] = None,
                    output_filter_hz: Optional[float] = None) -> None:
        """Apply the B2900's noise controls without touching the source.

        Used where the run owns its own aperture (a pulse train's integration
        window, a gate run's timing) but the bench-wide choices -- zero cancel
        and the output low-pass -- still have to be in force.
        """
        cmds = filter_cmds(aperture_s=aperture_s, zero_cancel=zero_cancel,
                           output_filter=output_filter,
                           output_filter_hz=output_filter_hz)
        if cmds:
            self.send_tolerant(cmds)

    def capture_zero(self, enable: bool = True) -> None:
        """Take the present reading as the null offset (zero cancel).

        On the B2900 that is the :CALCulate2:NULL function: ``ACQuire`` stores
        the current reading as the offset and ``STATe ON`` subtracts it from
        every later reading.  Meant to be run with the DUT at zero -- output off,
        or a 0 V/0 A level -- so what it captures is the front-end offset and
        not the device.
        """
        cmds = [":CALCulate2:NULL:ACQuire"]
        if enable:
            cmds.append(":CALCulate2:NULL:STATe ON")
        self.send_tolerant(cmds)

    def send_tolerant(self, cmds: "list[str] | tuple[str, ...]") -> list[str]:
        """Send commands, skipping the ones this firmware does not implement.

        A mnemonic an instrument does not know answers -113 ``Undefined header``
        and *leaves that error in the queue*, so the next :READ? fails with a
        message about a command sent minutes ago -- exactly what a filter
        command borrowed from another SMU family does.  Each unsupported line is
        remembered and skipped from then on; the rest of the block still applies.
        Anything else (a rejected *value*, say) is a real error and is raised.
        """
        todo = [c for c in cmds if c and c.split()[0].upper() not in self.bad_commands]
        if not todo:
            return []
        skipped: list[str] = []
        # Fast path: the whole block in one message (filters are usually all
        # supported), then one error-queue read.
        try:
            self.write_many(todo)
            self.check()
            return skipped
        except SmuError:
            # Something in there is not understood.  Find out which, once: the
            # answer is cached, so the next configure takes the fast path again.
            self.errors()                      # eat whatever the block left
        for cmd in todo:
            key = cmd.split()[0].upper()
            try:
                self.write(cmd)
                errs = self.errors()
            except SmuError as exc:
                raise SmuError(f"{cmd} -> {exc}") from exc
            if not errs:
                continue
            joined = " ".join(errs)
            if "-113" in joined or "-100" in joined:   # undefined header / command
                self.bad_commands.add(key)
                skipped.append(cmd)
                self.log(f"{key} is not supported by this firmware; "
                         f"skipping it ({joined})")
                continue
            raise SmuError(f"{cmd} refused by the instrument: {joined}")
        return skipped

    def filter_state(self) -> dict:
        """What the instrument says its own filters are set to.

        Queried rather than assumed: this firmware clamps the aperture and
        ignores the cutoff frequency while its automatic output filter is on,
        so the panel should show what took effect, not what was sent.
        """
        state: dict[str, Any] = {}
        try:
            state["aperture_s"] = float(self.query(":SENSe:VOLTage:APERture?"))
        except (SmuError, ValueError):
            state["aperture_s"] = None
        try:
            auto = self.query(":SENSe:VOLTage:APERture:AUTO?").strip().upper()
            state["aperture_auto"] = auto not in ("0", "OFF", "")
        except SmuError:
            state["aperture_auto"] = None
        try:
            state["zero_cancel"] = self.query(":CALCulate2:NULL:STATe?").strip() not in (
                "0", "OFF", "")
        except SmuError:
            state["zero_cancel"] = None
        try:
            state["zero_offset"] = float(self.query(":CALCulate2:NULL:OFFSet?"))
        except (SmuError, ValueError):
            state["zero_offset"] = None
        try:
            state["output_filter"] = self.query(":OUTPut:FILTer?").strip() not in (
                "0", "OFF", "")
        except SmuError:
            state["output_filter"] = None
        try:
            state["output_filter_hz"] = float(
                self.query(":OUTPut:FILTer:FREQuency?"))
        except (SmuError, ValueError):
            state["output_filter_hz"] = None
        return state

    def select_sense(self, func: str) -> str:
        """Enable both measurement channels, and never anything else.

        Three things about this instrument, all verified on firmware 5.0.2029:

        * ``:SENSe:FUNCtion "CURR"`` only *adds* CURR to the enabled list, so a
          resistance function left on by an earlier session stays on -- and an
          enabled RES silently puts the source into current mode, which makes
          every "source 2 V" measurement read noise.
        * ``:READ?`` needs **both** VOLT and CURR enabled to return a valid
          pair.  With only CURR enabled the voltage element answers the
          overflow sentinel +9.91E+37 instead of a reading.
        * The list has to be rebuilt **one function at a time**.  A single
          ``:SENSe:FUNCtion:OFF "VOLT","CURR","RES"`` leaves the acquisition
          channel unarmed: the read-back still lists VOLT and CURR, but every
          ``:READ?`` then answers ~0 V and 0 A while a spot ``:MEASure`` on the
          same terminals returns the real values.  That is the state that
          makes a perfectly good 1 kohm readout show a dash.
        """
        m = self._norm_func(func)
        self.write_many(sense_cmds())
        self._pair_format = False
        self.verify_sense()
        return m

    def verify_sense(self) -> None:
        """Read back the enabled sense list and refuse anything but VOLT+CURR."""
        raw = self.query(":SENSe:FUNCtion?").strip()
        active = [p.strip().strip('"').upper() for p in raw.split(",") if p.strip()]
        if sorted(active) != ["CURR", "VOLT"]:
            raise SmuError(
                f"Instrument is not measuring both V and I (reports "
                f"{raw or 'nothing'} enabled)")

    def set_wire(self, wire: object = "2W") -> bool:
        """Select 2-wire (local) or 4-wire (remote/Kelvin) sensing.

        Sends ``:SENSe:REMote`` and reads the state back, returning True when
        the instrument reports 4-wire sensing enabled.  A refused 4-wire
        request raises rather than leaving the user believing it took effect.
        """
        four = norm_wire(wire)
        self.write(f":SENSe:REMote {'ON' if four else 'OFF'}")
        on = self.verify_wire(four)
        self.check()
        return on

    def verify_wire(self, four: bool) -> bool:
        """Read back the sensing mode; raise if a 4-wire request was refused."""
        try:
            raw = self.query(":SENSe:REMote?")
        except SmuError:
            return four
        on = raw.strip().upper() in ("1", "ON")
        if four and not on:
            raise SmuError(
                "Instrument refused 4-wire sensing (remote sense is not "
                "available on the 3 A range)")
        return on

    def wire_state(self) -> str:
        """Read back the sensing mode actually in effect: "2W" or "4W"."""
        return wire_label(self.query(":SENSe:REMote?").strip().upper() in ("1", "ON"))

    def measure(self, func: str = "CURR") -> float:
        """Single spot measurement, returns amps or volts."""
        m = self._norm_func(func)
        raw = self.query(f":MEASure:{m}?")
        return parse_first_float(raw)

    def measure_both(self, probe: bool = True) -> tuple[float, float]:
        """Return (volts, amps) via :READ? with explicit format elements.

        ``probe=False`` is what a live stream asks for: it never re-arms the
        acquisition between samples (see :meth:`read_pair`).
        """
        self.set_pair_format()
        return self.read_pair(probe=probe)

    def set_pair_format(self, force: bool = False) -> None:
        """Ask the instrument for both measured quantities in one answer.

        Sets the sense-element list once so a per-point loop can use
        :READ? without re-programming the format every sample -- two extra
        round trips per sample is most of a 50 ms sampling period on a
        point-to-point link.
        """
        if self._pair_format and not force:
            return
        self.write(":FORMat:ELEMents:SENSe VOLTage,CURRent")
        self.write(":FORMat ASCii")
        self._pair_format = True

    def invalidate_format(self) -> None:
        """Forget the cached sense-element list (raw SCPI may have changed it)."""
        self._pair_format = False

    def read_pair(self, probe: bool = True) -> tuple[float, float]:
        """One simultaneous (volts, amps) acquisition, both actually measured.

        A *dead* answer is not handed back.  Two failure modes are handled,
        both seen on a B2901B running firmware 5.0.2029:

        * the acquisition channel is unarmed -- a spot ``:MEASure`` on the same
          terminals returns the real values, and rebuilding the sense list one
          function at a time (:meth:`revive_acquisition`) clears it;
        * the acquisition is blind to the output in a way no SCPI command
          clears: ``:OUTP?`` says 1, ``:READ?`` answers ~0 V / 0 A, while
          ``:MEASure:VOLT?`` still reads the DUT -- only a power cycle has
          been seen to reset that.  Rather than publish zeros, the pair is
          then taken with two spot measurements.

        ``probe=False`` is for a live stream: it keeps taking the fallback
        pair and never re-arms the acquisition between samples.  Re-arming
        costs the better part of a second and disturbs the source enough that
        the sample taken straight after it is a transient -- on an open DUT at
        0.1 V that showed up as current spikes twenty to two hundred times the
        steady value, once every retry interval.  The dead path is re-probed by
        spot measurements (Apply, Measure once), i.e. when no trace is being
        recorded.
        """
        if not self.output_on:
            # Nothing to measure: with the output off the terminals float, and
            # on this firmware *every* acquisition energises the source --
            # ``:INITiate`` alone switches the output ON, and ``:READ?`` /
            # ``:MEASure`` do it as part of the reading.  Sampling a card the
            # operator switched off would therefore switch it back on, which is
            # how "Output off" turned into "the instrument keeps driving".
            return (0.0, 0.0)
        now = time.monotonic()
        volts: Optional[float] = None
        amps: Optional[float] = None

        # While the fallback is active, stop asking the dead path every sample
        # (it costs a round trip and a failed revive); probe it again later, and
        # only when probing is allowed at all.  A card that *is* answering its
        # triggered read is not probing: that :READ? is the sample itself, so a
        # live stream keeps using it.
        try_triggered = (True if not self.spot_mode else (
            probe and now - self._last_pair_try >= self._pair_retry_s))
        if try_triggered:
            self._last_pair_try = now
            triggered = True
            try:
                volts, amps = self._read_pair_once()
            except SmuError as exc:
                volts, amps = self._recover_pair(exc)
                triggered = False
            if not self.pair_is_dead(volts, amps):
                if triggered:
                    # A pair from the triggered path: the acquisition is healthy
                    # again, so forget the fallback and its explanation.
                    if self.spot_mode:
                        self.log("triggered :READ? is answering again")
                    self.spot_mode = False
                    self._pair_retry_s = self.PAIR_RETRY_S
                    self.last_pair_note = None
                return volts, amps
            if self.output_on and now - self._last_revive >= self.PAIR_RETRY_S:
                self._last_revive = now
                if self.revive_acquisition():
                    try:
                        volts, amps = self._read_pair_once()
                    except SmuError as exc:
                        return self._recover_pair(exc, revived=True)
                    if not self.pair_is_dead(volts, amps):
                        self.spot_mode = False
                        return volts, amps

        if self.output_on:
            return self.spot_pair()
        return (volts or 0.0, amps or 0.0)

    def _read_pair_once(self) -> tuple[float, float]:
        """One :READ? (plus one retry after an :ABORt if it answered nothing)."""
        volts, amps = parse_pair(self.query(":READ?"))
        if sane(volts) is None and sane(amps) is None:
            # The model owed us a reading (busy, or holding a stale entry):
            # clear what is pending and ask once more rather than passing a
            # sentinel up as if it were a measurement.
            try:
                self.write(":ABORt")
            except SmuError:
                pass
            volts, amps = parse_pair(self.query(":READ?"))
        return volts, amps

    def _recover_pair(self, exc: SmuError, revived: bool = False) -> tuple[float, float]:
        """Handle a :READ? that raised instead of returning a pair.

        A failed :READ? is *not* a dead link: the instrument answers everything
        else.  On this firmware the usual cause is an acquisition that refuses
        to start -- ``-221 Settings conflict; Source settings`` -- which makes
        :READ? sit until the command timeout, so a single sample costs the full
        timeout and the readout goes dead.  Abort what is pending, ask once
        more, and then fall back to spot measurements, which answer in exactly
        that state.  The retry interval backs off so a stream does not spend
        most of its time waiting out timeouts.
        """
        self.log(f":READ? failed ({exc}); aborting the acquisition and retrying")
        try:
            self.write(":ABORt")
        except SmuError:
            pass
        if not revived:
            try:
                return self._read_pair_once()
            except SmuError as second:
                note = (f":READ? still failed after :ABORt ({second})")
                return self._fallback_pair(note)
        return self._fallback_pair(f":READ? failed ({exc})")

    def _fallback_pair(self, note: str) -> tuple[float, float]:
        if not self.output_on:
            raise SmuError(note)
        self.last_pair_note = (
            "The instrument is not answering its triggered read: no V/I pair "
            "comes back, so V and I are taken as two spot measurements. "
            "Power-cycle the SMU (or send *RST) to get triggered pairs back.")
        self._pair_retry_s = min(max(self._pair_retry_s * 2.0, 10.0), 60.0)
        return self.spot_pair(note)

    def spot_pair(self, reason: str = "") -> tuple[float, float]:
        """(volts, amps) from two spot measurements instead of one trigger.

        ``:MEASure:<X>?`` drives the source for the duration of the
        measurement, so it still sees the DUT on a unit whose triggered
        acquisition has gone blind to its own output.  The two values are
        taken ~20 ms apart rather than simultaneously and the output is
        switched on by the measurement, which is why this is the fallback.
        """
        if not self.spot_mode:
            self.log(reason or
                     "triggered :READ? cannot see the output (0 V and 0 A "
                     "with OUTP on); falling back to spot V/I measurements - "
                     "power-cycle the SMU to clear it")
        self.spot_mode = True
        was_on = self.output_on
        try:
            volts = self.measure("VOLT")
            amps = self.measure("CURR")
        finally:
            # ``:MEASure`` drives the source for the duration of the reading --
            # on this firmware it *switches the output on* and leaves it on.
            # A card the operator switched off must not come back energised
            # just because something asked it for a sample.
            if not was_on:
                try:
                    self.write(":ABORt")
                    self.write(":OUTPut OFF")
                except SmuError:
                    pass
                self.output_on = False
        return volts, amps

    # -- acquisition health -------------------------------------------------

    # How long to keep using the fallback before probing the triggered
    # acquisition again, in seconds.
    PAIR_RETRY_S = 5.0

    #: Samples one acquisition can hold (the reading buffer).  Verified on
    #: firmware 5.0.2029: :TRIGger:ACQuire:COUNt clamps at 100000, higher
    #: values read back as 100000.  A run that needs more must be split, and a
    #: split loses the samples taken while the buffer is re-armed -- the server
    #: reports that rather than pretending the record is complete.
    SAMPLE_LIMIT = 100_000

    # With the source engaged, a live pair has to look like what the source is
    # doing: a voltage source shows its level (or sits on the current limit), a
    # current source drives its setpoint (or sits on the voltage limit).  See
    # pair_is_dead() -- "both near zero" is not enough, because a blind
    # acquisition in voltage mode still returns tens of nanoamps of noise.

    def pair_is_dead(self, volts: float, amps: float,
                     level: Optional[float] = None) -> bool:
        """True when a V/I pair cannot describe a driven DUT.

        The pair has to look like what the source is doing.  A source that is
        not on its limit holds its *setpoint at the terminals*: a voltage
        source shows its level (only the lead drop and its own accuracy in
        between), a current source drives exactly its programmed current.  So
        a pair that misses the setpoint by more than a few percent while the
        other quantity is nowhere near the limit cannot have come from these
        terminals.

        That is not a hypothetical: after a timed run, firmware 5.0.2029
        answers ``:READ?`` with a *fraction* of the output -- 1.02 V for a 2 V
        source, 0.06 V for the same 2 V after a reset -- while ``:MEASure:VOLT?``
        on the same terminals reads the real level.  The old test only rejected
        pairs near zero, so 1.02 V was published as the DUT voltage and the
        panel disagreed with the setting next to it.
        """
        lvl = self.source_level if level is None else float(level)
        if not self.output_on:
            return False
        v = sane(volts)
        i = sane(amps)
        if v is None and i is None:
            return True
        limit = abs(self.compliance_level)
        if self.source_func == "VOLT":
            # Sitting on the current limit is the one honest way for the
            # terminals to be far from the programmed voltage -- but a pair
            # that draws *more* than the limit did not come from this output.
            if limit > 0 and i is not None and abs(i) >= 0.9 * limit:
                return abs(i) > 1.05 * limit
            # A 0 V setpoint is a setpoint like any other: the terminals sit
            # at 0 V (a few mV of offset at most) unless the limit is in
            # force.  Skipping that case let a stale buffer hand back 4.9 V
            # under "programmed 0 V" and nothing said the pair was impossible.
            return v is None or abs(v - lvl) > max(0.1 * abs(lvl), 0.02)
        # current source: the current is the setpoint unless the voltage limit
        # is holding it back
        if limit > 0 and v is not None and abs(v) >= 0.9 * limit:
            return abs(v) > 1.05 * limit
        return i is None or abs(i - lvl) > max(0.1 * abs(lvl), 1e-7)

    def revive_acquisition(self) -> bool:
        """Re-arm the measurement channel after a dead ``:READ?`` pair.

        One function at a time, then both again: the multi-parameter form of
        ``:SENSe:FUNCtion:OFF`` alone leaves the firmware exactly as stuck as
        it already was (verified on 5.0.2029).
        """
        try:
            self.write(":ABORt")
            for func in ("VOLT", "CURR"):
                self.write(f':SENSe:FUNCtion:OFF "{func}"')
            for func in ("VOLT", "CURR"):
                self.write(f':SENSe:FUNCtion:ON "{func}"')
            self._pair_format = False
            self.set_pair_format()
            self.check()
        except SmuError as exc:
            self.log(f"acquisition revive failed: {exc}")
            return False
        self.revives += 1
        return True

    # -- automatic measurement setup ---------------------------------------

    # The probe exists to choose a level, never to stress the DUT: worst case
    # is 2 V x 10 mA = 20 mW, and the final setting is checked against
    # AUTO_MAX_POWER again.
    AUTO_PROBE_VLIM = 2.0
    AUTO_PROBE_CURRENTS = (10e-6, 100e-6, 1e-3, 10e-3)
    AUTO_MAX_CURR = 10e-3
    AUTO_MAX_VOLT = 20.0
    AUTO_MAX_POWER = 20e-3

    @staticmethod
    def nice_value(value: float, tol: float = 1.05) -> float:
        """Round a level or limit to 1-2-5 so the panel shows 1 mA, not 1.006 mA.

        The ``tol`` keeps a requirement of 2.01 from being rounded up to 5.
        """
        if value <= 0 or not math.isfinite(value):
            return value
        base = 10.0 ** math.floor(math.log10(value))
        for step in (1.0, 2.0, 5.0):
            if value <= step * base * tol:
                return step * base
        return 10.0 * base

    def probe_resistance(self, settle_s: float = 0.02) -> dict:
        """Estimate the DUT resistance with a bounded current-source probe.

        Steps a current source up a decade at a time from 10 uA against a 2 V
        compliance until the DUT drops at least 100 mV (enough to be out of the
        offset floor), then divides the *measured* pair.  Stops early when the
        source is in compliance, which means the DUT needs a voltage source.

        Caller is responsible for restoring the output state: the probe leaves
        the output on at the last probe level.
        """
        trace: list[dict] = []
        ohms: Optional[float] = None
        self.configure("CURR", self.AUTO_PROBE_CURRENTS[0], self.AUTO_PROBE_VLIM)
        self.output(True)
        for amps in self.AUTO_PROBE_CURRENTS:
            self.write(f":SOURce:CURR {amps:.9g}")
            self.source_level = amps
            time.sleep(settle_s)
            volts, meas_amps = self.read_pair()
            trace.append({"amps": amps, "volts": volts, "measured_amps": meas_amps})
            if abs(volts) >= 0.9 * self.AUTO_PROBE_VLIM:
                # compliance: the current is not the setpoint, so V/I is not R
                ohms = None
                break
            ohms = volts / meas_amps if meas_amps else None
            if abs(volts) >= 0.1:
                break
        return {"ohms": ohms, "trace": trace}

    def plan_for(self, ohms: Optional[float]) -> dict:
        """Choose source function, level and compliance for a measured DUT.

        Aims for roughly 1 V across the part with a limit at least twice what
        the part needs, because a limit that the DUT sits on (1 V for a 1 kohm
        at 1 mA) turns every reading into a compliance measurement.
        """
        notes: list[str] = []
        if ohms is None or not math.isfinite(ohms) or ohms <= 0:
            level = 2.0
            notes.append("resistance unknown (source in compliance): "
                         "sourcing voltage")
            return {"source": "VOLT", "level": level,
                    "compliance": 10e-6, "ohms": ohms, "note": "; ".join(notes)}

        if ohms >= 200e3:
            level = 2.0
            amps = level / ohms
            limit = min(self.nice_value(max(10 * amps, 1e-9)), self.AUTO_MAX_CURR)
            notes.append(f"{ohms:,.0f} ohm is too high for a current source at "
                         f"this level: sourcing {level:g} V")
            return {"source": "VOLT", "level": level, "compliance": limit,
                    "ohms": ohms, "note": "; ".join(notes)}

        amps = min(1.0 / ohms, self.AUTO_MAX_CURR)
        if amps * amps * ohms > self.AUTO_MAX_POWER:
            amps = math.sqrt(self.AUTO_MAX_POWER / ohms)
            notes.append("level reduced to stay under the power ceiling")
        level = self.nice_value(max(amps, 1e-6))
        volts = level * ohms
        limit = min(self.nice_value(max(2 * volts, 0.1)), self.AUTO_MAX_VOLT)
        return {"source": "CURR", "level": level, "compliance": limit,
                "ohms": ohms, "note": "; ".join(notes)}

    # -- pulsed output (instrument timer, hardware-timed) ------------------

    def pulse_config(self, sour_func: str = "VOLT", base: float = 0.0,
                     peak: float = 1.0, width_s: float = 1e-3,
                     period_s: float = 10e-3, pulse_delay_s: float = 0.5e-3,
                     aperture_s: float = 0.1e-3, compliance: float = 1e-3,
                     count: int = 10,
                     acq_delay_s: Optional[float] = None,
                     wire: Optional[object] = None,
                     samples_per_pulse: int = 1,
                     sample_interval_s: Optional[float] = None,
                     readings_total: Optional[int] = None) -> None:
        """Program a hardware-timed pulse train (B2900 :SOUR:PULS).

        base is output continuously; each trigger produces one peak pulse of
        width_s starting pulse_delay_s after the trigger, repeating every
        period_s, count times.  The measurement is centred in the pulse by
        default (acq_delay_s overrides that).

        ``samples_per_pulse`` > 1 turns each pulse into a hard-timed *burst*:
        the acquire layer takes that many readings spaced by
        ``sample_interval_s`` from ``acq_delay_s``, which is how the waveform of
        one pulse (the edge, the settle, the tail) is captured instead of a
        single integration per pulse.  The instrument clocks it, so nothing in
        the interval depends on how fast the host can poll.  The integration
        window is clamped to the sample interval -- a reading cannot integrate
        over more time than the spacing it must fit in.
        """
        src = self._norm_func(sour_func)
        meas = "CURR" if src == "VOLT" else "VOLT"
        self.pulse_src = src
        base, peak, compliance = float(base), float(peak), float(compliance)
        width_s, period_s = float(width_s), float(period_s)
        pulse_delay_s, aperture_s = float(pulse_delay_s), float(aperture_s)
        count = int(count)
        per_pulse = max(1, int(samples_per_pulse))
        interval = float(sample_interval_s or 0.0)

        if width_s <= 0 or period_s <= 0:
            raise SmuError("Pulse width and period must be positive")
        if width_s > 10:
            raise SmuError("Pulse width above 10 s is not supported")
        if width_s < MIN_PULSE_WIDTH_S - 1e-12:
            # The instrument's own floor (:SOUR:PULS:WIDTh? MIN = 50 us).  Every
            # path checks it here rather than discovering -222 after the output
            # is on: a 50 % square wave therefore tops out at 10 kHz.
            raise SmuError(
                f"Pulse width ({width_s * 1e6:.0f} us) is below this "
                f"generator's {MIN_PULSE_WIDTH_S * 1e6:.0f} us floor: a 50 % "
                f"square wave tops out at {0.5 / MIN_PULSE_WIDTH_S / 1e3:.3g} kHz "
                f"({2 * MIN_PULSE_WIDTH_S * 1e3:.3g} ms period)")
        if per_pulse > 1 or readings_total is not None:
            # The acquire layer's own clock.  Measured floor on this firmware is
            # 20 us: asking for 10 us answers -222 "Data out of range".
            if interval <= 0:
                raise SmuError("A waveform read needs a sample interval")
            if interval < 20e-6:
                raise SmuError(
                    f"Sample interval ({interval * 1e6:.0f} us) is below the "
                    f"20 us floor of the acquire timer")
            # A reading cannot integrate over more time than the spacing it has
            # to fit in; the burst would otherwise overlap its own samples.
            aperture_s = min(aperture_s, interval)
        if readings_total is not None:
            # The whole train's readings come from one arm: the acquire timer
            # then runs free across the pulses instead of restarting inside
            # each one, which is what samples several points of every cycle.
            if int(readings_total) < 1:
                raise SmuError("A train needs at least one reading")
        elif per_pulse > 1:
            if acq_delay_s is None:
                raise SmuError("A waveform read needs the window's start time")
            start = float(acq_delay_s or 0.0)
            burst_end = start + per_pulse * interval
            if start < 0:
                raise SmuError("The capture window cannot start before the pulse")
            if burst_end > period_s + 1e-12:
                raise SmuError(
                    f"The capture window ({start:.6g} s + {per_pulse} x "
                    f"{interval * 1e6:.0f} us = {burst_end:.6g} s) runs past "
                    f"the period ({period_s:.6g} s)")
        elif aperture_s <= 0 or aperture_s > width_s:
            raise SmuError(
                f"Aperture ({aperture_s * 1e6:.0f} us) must be > 0 and "
                f"no wider than the pulse ({width_s * 1e6:.0f} us)")
        if pulse_delay_s + width_s >= period_s:
            raise SmuError(
                f"Pulse delay + width ({pulse_delay_s + width_s:.6g} s) must "
                f"fit inside the period ({period_s:.6g} s)")
        if count < 1:
            raise SmuError("Pulse count must be at least 1")
        if per_pulse > 1:
            start = float(acq_delay_s or 0.0)
            burst_end = start + per_pulse * interval
            if start < 0:
                raise SmuError("The capture window cannot start before the pulse")
            if burst_end > period_s + 1e-12:
                raise SmuError(
                    f"The capture window ({start:.6g} s + {per_pulse} x "
                    f"{interval * 1e6:.0f} us = {burst_end:.6g} s) runs past "
                    f"the period ({period_s:.6g} s)")

        self._multi_count = self._multi_count or count > 1 or per_pulse > 1
        src_range = pick_range(max(abs(base), abs(peak)),
                               VOLT_RANGES if src == "VOLT" else CURR_RANGES)
        meas_range = pick_range(compliance,
                                CURR_RANGES if meas == "CURR" else VOLT_RANGES)
        if acq_delay_s is not None:
            acq = float(acq_delay_s)
        else:
            acq = pulse_delay_s + max(0.0, (width_s - aperture_s) / 2.0)

        burst_interval = interval if per_pulse > 1 else period_s
        # Measured on firmware 5.0.2029: the number of readings a run produces
        # is the *acquire* count.  A 5-pulse train programmed with transient
        # count 5 and acquire count 1 answers a single reading -- the transient
        # layer only steps the source, it does not multiply measurements.  So a
        # per-pulse train asks for `count` acquire points spaced by the period,
        # each landing at the acquire delay inside its own pulse; a waveform
        # read asks for `per_pulse` of them spaced by the sample interval.
        if readings_total is not None:
            # A train sampled *across* its pulses: one arm, `readings_total`
            # readings on the acquire timer, which keeps ticking through every
            # pulse and every gap.  That is what samples a square wave at a
            # known rate instead of once per pulse.
            acq_count = int(readings_total)
            burst_interval = interval
        elif per_pulse > 1:
            acq_count = per_pulse
        else:
            acq_count = count

        cmds: list[str] = [
            "*CLS",
            ":ABORt",
            f":SOURce:FUNCtion:MODE {src}",
            ":SOURce:FUNCtion:SHAPe PULSe",
        ]
        cmds += sense_cmds()
        if wire is not None:
            cmds.append(f":SENSe:REMote {'ON' if norm_wire(wire) else 'OFF'}")
        cmds += [
            f":SOURce:{src}:RANGe:AUTO OFF",
            f":SOURce:{src}:RANGe {src_range:.9g}",
            f":SENSe:{meas}:RANGe:AUTO OFF",
            f":SENSe:{meas}:RANGe {meas_range:.9g}",
            f":SOURce:{src} {base:.9g}",                    # base level
            # The pulse peak is the *triggered* level.  B2900B firmware
            # 5.0.2029 rejects ":SOUR:VOLT:TRIG" -- the form the B2900A
            # programming guide shows -- with -113 "Undefined header"; the node
            # on this firmware is ":SOUR:VOLT:TRIGgered".
            f":SOURce:{src}:TRIGgered {peak:.9g}",          # pulse peak
            f":SOURce:PULSe:DELay {pulse_delay_s:.9g}",
            f":SOURce:PULSe:WIDTh {width_s:.9g}",
            f":SENSe:{meas}:APERture {aperture_s:.9g}",
            f":SENSe:{meas}:PROTection {compliance:.9g}",
            ":TRIGger:TRANsient:DELay 0",
            f":TRIGger:ACQuire:DELay {acq:.9g}",
            # One sample per pulse, `count` pulses -- set on both layers: the
            # short form ":TRIGger:COUNt" also sets the acquire count on this
            # firmware, turning the train into a nested count x count run.
            ":TRIGger:TRANsient:SOURce TIMer",
            f":TRIGger:TRANsient:TIMer {period_s:.9g}",
            f":TRIGger:TRANsient:COUNt {count}",
            f":TRIGger:ACQuire:COUNt {acq_count}",
            ":TRIGger:ACQuire:SOURce TIMer",
            f":TRIGger:ACQuire:TIMer {burst_interval:.9g}",
            # The element order an array fetch answers in, so fetch_arrays()
            # can split one combined answer instead of trusting a fetches-by-
            # name answer.
            ":FORMat:ELEMents:SENSe VOLTage,CURRent",
            ":FORMat:DATA ASCii",
        ]
        self._pair_format = False
        self._array_elems = ("VOLT", "CURR")

        def verify() -> None:
            self.verify_sense()
            if wire is not None:
                self.verify_wire(norm_wire(wire))
            self.check()
            # A write that returned without exception has not been accepted:
            # read the peak back so a firmware that silently ignores the level
            # cannot be mistaken for a pulse train that will fire.
            got = parse_first_float(self.query(f":SOURce:{src}:TRIGgered?"))
            if abs(got - peak) > max(1e-12, abs(peak) * 1e-4):
                raise SmuError(
                    f"Pulse peak did not take: asked {peak:.6g}, instrument "
                    f"reports {got:.6g}")

        self.write_block(cmds, verify)
        self._note_burst_ranges()

    def pulse_peak(self, peak: float, verify: bool = True) -> float:
        """Re-program the triggered (pulse) level of a pulse train.

        An armed train has one peak, so a biphasic train -- +peak, -peak, +peak
        ... -- is armed one pulse at a time with this call in between.  The base
        level is untouched: only the pulse's own level flips.  It is read back for
        the same reason pulse_config() reads the first peak back: a write that
        was silently ignored would leave a train that is quietly all one polarity
        while the plot says otherwise.
        """
        if self.inst is None:
            raise SmuError("Not connected")
        src = self.pulse_src or self.source_func
        value = float(peak)
        self.write(f":SOURce:{src}:TRIGgered {value:.9g}")
        if not verify:
            return value
        got = parse_first_float(self.query(f":SOURce:{src}:TRIGgered?"))
        if abs(got - value) > max(1e-12, abs(value) * 1e-4):
            raise SmuError(
                f"Pulse peak did not take: asked {value:.6g}, instrument "
                f"reports {got:.6g}")
        return value

    def pulse_start(self) -> None:
        """Switch the output on at the base level and arm the pulse train."""
        self.write(":ABORt")
        self.write(":OUTPut ON")
        self.write(":INITiate")

    def emergency_output_off(self, timeout_ms: int = 2000) -> Optional[bool]:
        """Switch the output off over a *fresh* connection, bypassing the lock.

        A long array fetch holds the session socket until the burst it fetches
        is over, so a panic that queued behind it would leave the DUT energised
        for the rest of the run.  Both units accept more than one socket client
        (verified), so an emergency OFF can go out on its own connection and be
        acknowledged while the run's fetch is still waiting.  Returns the
        output state the instrument reports, or None when the transport is not
        a plain socket (nothing to bypass there).
        """
        match = re.search(r"TCPIP\d*::([^:]+)::(\d+)::SOCKET", self.address or "")
        if not match:
            return None
        host, port = match.group(1), int(match.group(2))
        try:
            with socket.create_connection((host, port), timeout=timeout_ms / 1000.0) as sock:
                sock.settimeout(timeout_ms / 1000.0)
                sock.sendall(b":ABORt\n:OUTPut:STATe OFF\n:OUTPut:STATe?\n")
                data = sock.recv(64).decode("ascii", "replace").strip()
        except OSError:
            return None
        on = data.split()[-1] in ("1", "ON") if data else None
        if on is False:
            self.output_on = False
            self.log("emergency output OFF over a second connection")
        return on

    def pulse_fetch(self, func: str = "CURR",
                    wait_s: Optional[float] = None) -> list[float]:
        """Read the array of results acquired so far.

        Like :meth:`fetch_arrays`, this blocks until the armed acquisition is
        done, so ``wait_s`` widens the patience to cover the train.  The column
        is taken from the combined answer rather than asked for by element name:
        see fetch_arrays() for why the name is not trustworthy here.
        """
        m = self._norm_func(func)
        volts, amps = self.fetch_arrays(wait_s=wait_s)
        return amps if m == "CURR" else volts

    def pulse_cleanup(self, output_off: bool = True) -> None:
        """Stop the train, optionally open the output, restore DC shape."""
        self.abort()
        if output_off:
            try:
                self.write(":OUTPut OFF")
            except SmuError:
                pass
        try:
            self.write(":SOURce:FUNCtion:SHAPe DC")
        except SmuError:
            pass

    def pulse_run(self, count: int, period_s: float, func: str = "CURR",
                  should_stop: Optional[Callable[[], bool]] = None,
                  settle_margin: float = 0.3) -> list[float]:
        """Convenience wrapper for a single unit (program first)."""
        self.pulse_start()
        deadline = time.perf_counter() + count * period_s + settle_margin
        while time.perf_counter() < deadline:
            if should_stop and should_stop():
                self.abort()
                break
            time.sleep(0.05)
        return self.pulse_fetch(func)

    # -- BUS-triggered acquisition (for synchronising two units) -----------

    def prepare_trigger(self) -> None:
        """Put the trigger model in BUS mode, one sample per trigger."""
        self.write(":ABORt")
        self.write(":TRIGger:SOURce BUS")
        self.write(":TRIGger:COUNt 1")
        self._multi_count = False
        # No :SAMPle:COUNt here: the B2900B firmware rejects it with
        # -113 "Undefined header" and the default is already one sample per
        # trigger, so sending it only filled the error queue.
        self.write(":FORMat:ELEMents:SENSe VOLTage,CURRent")
        self.write(":FORMat ASCii")

    def _initiate(self) -> None:
        """ABORt + INITiate, retrying while a previous acquisition unwinds.

        The model can be busy for a moment after a timed run; an INITiate then
        answers -221 "Transient trigger is not idle" and leaves it wedged --
        every later command conflicts and :READ? returns stale or sentinel
        values.  A short wait is enough for the pending trigger to complete.
        """
        last: Optional[BaseException] = None
        for attempt in range(3):
            try:
                self.write_block([":ABORt", ":INITiate"], self.check)
                return
            except SmuError as exc:
                last = exc
                time.sleep(0.05 * (attempt + 1))
        if last is not None:
            raise last

    def arm(self) -> None:
        """Arm one acquisition: abort whatever is pending, then initiate.

        An :INITiate while the trigger model is still busy is refused with
        -221 "Settings conflict; Transient trigger is not idle", and the model
        then stays not-idle: every later command conflicts, :READ? answers
        stale buffer entries or the no-reading sentinel, and each measurement
        gets slower.  Aborting first is what keeps it idle.
        """
        self._initiate()

    def trigger(self) -> None:
        self.write("*TRG")

    def abort(self) -> None:
        try:
            self.write(":ABORt")
        except Exception:
            pass

    def restore_auto_trigger(self) -> None:
        """Leave the trigger model able to answer a plain :READ? again.

        Two things have to be undone after a timed run.  The *source* must go
        back to something a :READ? can start, and -- the one that bites later --
        the *counts* must go back to one sample per trigger: a 100-pulse train
        leaves the transient count at 100, so every subsequent :READ? waits for
        100 triggers and a 10 ms timer turns that into one reading a second.
        """
        self.abort()
        try:
            # A pulse/3-gate run sets this to the middle of the pulse so the
            # integration lands inside it.  Left behind, every later :READ?
            # waits it out -- a 4 s pulse leaves 2.025 s here, which is one
            # reading every two seconds and looks like the instrument slowing
            # down.  It is not part of the count block because a single-pulse
            # run sets it too.
            self.write(":TRIGger:ACQuire:DELay 0")
            self.write(":TRIGger:TRANsient:DELay 0")
        except SmuError:
            pass
        if self._multi_count:
            # only when a run actually changed them: this is called per sample
            # on the synchronised path and must stay cheap
            for cmd in (":TRIGger:TRANsient:COUNt 1",
                        ":TRIGger:ACQuire:COUNt 1",
                        ":TRIGger:TRANsient:TIMer 0.001",
                        ":TRIGger:ACQuire:TIMer 0.001"):
                try:
                    self.write(cmd)
                except SmuError:
                    pass
            self._multi_count = False
        # B2900B accepts BUS and TIMer only — AUTO is answered with
        # -224 "Illegal parameter value" on every restore, which overflowed
        # the error queue (-350) during continuous streaming.
        for source in ("TIMer", "BUS"):
            try:
                self.write(f":TRIGger:SOURce {source}")
                return
            except Exception:
                continue

    def fetch_both(self) -> tuple[float, float]:
        """Read the last acquisition as (volts, amps) without triggering."""
        return parse_pair(self.query(":FETCh?"))

    def fetch_pair_or_none(self) -> Optional[tuple[float, float]]:
        try:
            return self.fetch_both()
        except SmuError:
            return None

    # -- hardware-timed acquisition (fast sampling, e.g. 1 ms) -------------

    def burst_config(self, func: str = "CURR", interval_s: float = 1e-3,
                     count: int = 250,
                     aperture_s: Optional[float] = None,
                     acq_delay_s: float = 0.0) -> float:
        """Arm ``count`` timer-triggered samples, one every ``interval_s``.

        The measurement aperture is shortened to fit inside the interval
        (default 80 % of it, at most 1 ms): leaving the 1 PLC default in place
        would cap the instrument at ~20 ms per sample and the timer would be
        overrun, so the samples would come back slower than asked and unevenly
        spaced.  Returns the aperture actually programmed.

        Uses the same trigger nodes as pulse_config(): TIMer source, TIMer
        period and COUNt, all of which this firmware accepts.
        """
        m = self._norm_func(func)
        interval_s = float(interval_s)
        count = int(count)
        if interval_s <= 0:
            raise SmuError("Sample interval must be greater than zero")
        if count < 1:
            raise SmuError("Sample count must be at least 1")
        aperture = (max(20e-6, min(interval_s * 0.8, 1e-3))
                    if aperture_s is None else float(aperture_s))
        if aperture <= 0 or aperture > interval_s:
            raise SmuError(
                f"Aperture ({aperture * 1e6:.0f} us) must be > 0 and no wider "
                f"than the sample interval ({interval_s * 1e6:.0f} us)")

        # The two trigger layers must be set explicitly.  On this firmware the
        # short form ":TRIGger:COUNt N" sets BOTH the transient and the acquire
        # count -- a nested N x N acquisition whose buffer never fills, so
        # every array fetch answers the no-reading sentinel (9.91E+37) instead
        # of a measurement.
        #
        # One transient event, then `count` acquire samples paced by the timer.
        # Remembered so restore_auto_trigger() can put the counts back: leaving
        # them at N makes every later :READ? wait for N triggers.
        self._multi_count = self._multi_count or count > 1
        self.write_block([
            ":ABORt",
            ":SOURce:FUNCtion:SHAPe DC",
            f":SENSe:{m}:APERture {aperture:.9g}",
            ":TRIGger:TRANsient:DELay 0",
            # acq_delay_s places the integration window inside each timer tick,
            # which is how a second SMU measures while another one pulses:
            # gate delay + half the pulse width puts the sample mid-pulse.
            f":TRIGger:ACQuire:DELay {float(acq_delay_s):.9g}",
            ":TRIGger:TRANsient:SOURce TIMer",
            f":TRIGger:TRANsient:TIMer {interval_s:.9g}",
            ":TRIGger:TRANsient:COUNt 1",
            ":TRIGger:ACQuire:SOURce TIMer",
            f":TRIGger:ACQuire:TIMer {interval_s:.9g}",
            f":TRIGger:ACQuire:COUNt {count}",
            ":FORMat:ELEMents:SENSe VOLTage,CURRent",
            ":FORMat ASCii",
        ], self.check)
        self._note_burst_ranges()
        return aperture

    def _note_burst_ranges(self) -> None:
        """Remember the voltage measurement range an armed burst will use.

        A timer-armed burst measures on a fixed range (it cannot re-range
        between its own samples), so ``pinned_voltage()`` needs that range to
        tell a reading from the limit answering.  One query per arm, not per
        fetch: the answer cannot change while the burst is armed.
        """
        try:
            self.sense_volt_range = abs(float(self.query(":SENSe:VOLTage:RANGe?")))
        except (SmuError, TypeError, ValueError):
            self.sense_volt_range = None

    def burst_start(self) -> None:
        """Start the armed burst; returns immediately, the timer paces it.

        Aborts first: a second :INITiate while the previous run is still armed
        is what wedges the trigger model (see arm()).
        """
        self._initiate()

    def fetch_arrays(self, wait_s: Optional[float] = None) -> tuple[list[float], list[float]]:
        """Fetch every sample of the last burst as (volts, amps) arrays.

        ``:FETCh:ARRay?`` does not answer until the armed acquisition has
        finished, so the answer itself takes as long as the burst: with the
        default 10 s command timeout, any armed run longer than 10 s failed
        with VI_ERROR_TMO ("span > 10000 ms does not work").  ``wait_s`` is how
        long the caller knows the burst to be; the patience is widened for the
        fetch instead of shortening the run.

        One combined answer, split by the element list the burst was armed
        with, rather than two element-name fetches: on this firmware a named
        ``:FETCh:ARRay:VOLTage?`` can answer whatever the buffer holds for its
        first element once the sense list has been rebuilt, so a "volts" column
        came back carrying microamps and the pair was nonsense in a way no
        magnitude check could see.  The combined answer is the samples the
        instrument took, in the order ``:FORMat:ELEMents:SENSe`` was set to.
        """
        elems = tuple(self._array_elems or ("VOLT", "CURR"))
        with self._patience(wait_s):
            values = parse_floats(self.query(":FETCh:ARRay?"))
        if values and len(elems) > 1 and len(values) % len(elems) == 0:
            columns = [values[i::len(elems)] for i in range(len(elems))]
            volts = columns[elems.index("VOLT")] if "VOLT" in elems else columns[0]
            amps = columns[elems.index("CURR")] if "CURR" in elems else columns[-1]
            return self._blank_pinned(volts), amps
        # A shy firmware (or a one-element answer): fall back to the two named
        # fetches this method used to rely on.
        with self._patience(wait_s):
            volts = parse_floats(self.query(":FETCh:ARRay:VOLTage?"))
            amps = parse_floats(self.query(":FETCh:ARRay:CURRent?"))
        return self._blank_pinned(volts), amps

    def _blank_pinned(self, volts: list[float]) -> list[float]:
        """Replace voltages that are the measurement range's own full scale.

        Only a burst sample is checked: the range is fixed for the length of the
        armed acquisition (that is why the answer can be the limit at all), while
        a spot reading re-ranges and its voltage is a voltage.  NaN is the
        no-reading value ``sane()`` already drops, so the sample keeps its
        current and loses only a voltage that was never measured.
        """
        if not volts or not self.sense_volt_range:
            return volts
        pinned = 0
        out: list[float] = []
        for v in volts:
            if pinned_voltage(v, self.sense_volt_range, self.source_level):
                out.append(float("nan"))
                pinned += 1
            else:
                out.append(v)
        if pinned:
            self.pinned_samples += pinned
        return out

    def arm_seconds(self, wanted: float = 5.0) -> float:
        """How long one armed acquisition may be, given the command timeout.

        An array fetch waits for the acquisition it fetches, so an armed chunk
        must stay well inside the timeout or the whole run fails.  Half the
        timeout keeps a comfortable margin; never below 0.5 s (a very short
        timeout would otherwise arm a single sample at a time).
        """
        return max(0.5, min(float(wanted), max(0.5, self.timeout_ms / 2000.0)))

    @contextlib.contextmanager
    def _patience(self, wait_s: Optional[float]):
        """Widen the command timeout for one slow query, then put it back.

        Only used for commands the caller knows to be long (an array fetch
        covering an armed burst).  Everything else keeps the configured
        timeout, so a wedged instrument still fails fast.
        """
        if not wait_s or self.inst is None:
            yield
            return
        old = getattr(self.inst, "timeout", None)
        need = int((float(wait_s) + 2.0) * 1000)
        if old is not None and old >= need:
            yield
            return
        try:
            self.inst.timeout = min(max(need, 1000), 300_000)
        except Exception:                              # noqa: BLE001
            yield
            return
        try:
            yield
        finally:
            if old is not None:
                try:
                    self.inst.timeout = old
                except Exception:                      # noqa: BLE001
                    pass

    def burst_cleanup(self, aperture_s: Optional[float] = 0.02) -> None:
        """Leave burst mode: stop, restore the trigger and the aperture.

        The timer is set short as well: a :READ? under a TIMer source waits for
        the timer to fire, so leaving the burst interval (20 ms, or 1 s for a
        slow run) in place makes every later spot reading that much slower.
        """
        self.abort()
        try:
            self.write(":TRIGger:COUNt 1")
            self.write(":TRIGger:ACQuire:DELay 0")
            self.write(":TRIGger:TRANsient:DELay 0")
            self.write(":TRIGger:TRANsient:TIMer 0.001")
            self.write(":TRIGger:ACQuire:TIMer 0.001")
            self.write(":TRIGger:SOURce TIMer")
        except SmuError:
            pass
        self._multi_count = False
        if aperture_s:
            try:
                # back to roughly the 1 PLC default, so a later plain
                # measurement does not silently keep the fast aperture
                self.write(f":SENSe:VOLTage:APERture {float(aperture_s):.9g}")
                self.write(f":SENSe:CURRent:APERture {float(aperture_s):.9g}")
            except SmuError:
                pass

    def sweep(self, sour_func: str, start: float, stop: float, points: int,
              delay_s: float = 0.02,
              on_point: Optional[Callable[[int, float, float], None]] = None,
              should_stop: Optional[Callable[[], bool]] = None,
              on_pair: Optional[Callable[[int, float, tuple], None]] = None
              ) -> list[tuple]:
        """Host-paced linear sweep.  Assumes configure() already ran.

        Returns [(source_value, measured_value), ...].  Stops early (without
        error) when should_stop() returns True.

        Both quantities are read back from the instrument (one :READ? per
        point), so ``on_pair`` receives the measured (volts, amps) even when
        the source is in compliance and the programmed level is not what the
        DUT actually sees.
        """
        src = self._norm_func(sour_func)
        meas = "CURR" if src == "VOLT" else "VOLT"
        n = max(2, int(points))
        step = (stop - start) / (n - 1)
        data: list[tuple] = []
        self.set_pair_format()

        for i in range(n):
            if should_stop and should_stop():
                break
            x = start + step * i
            self.write(f":SOURce:{src} {x:.9g}")
            self.source_level = x
            if delay_s > 0:
                time.sleep(delay_s)
            try:
                v, i_ = self.read_pair()
            except SmuError:
                # this unit cannot answer :READ? in its current trigger state;
                # fall back to the single-quantity measurement plus the
                # programmed level rather than losing the sweep
                y = self.measure(meas)
                v, i_ = (x, y) if meas == "CURR" else (y, x)
            y = i_ if meas == "CURR" else v
            data.append((x, y))
            if on_point:
                on_point(i, x, y)
            if on_pair:
                on_pair(i, x, (v, i_))
        return data


def parse_first_float(text: str) -> float:
    """Parse '1.234E-03' or '+1.2e-3,2.0' into a float."""
    if text is None:
        raise SmuError("Empty instrument answer")
    parts = [p for p in re.split(r"[,\s]+", str(text).strip()) if p]
    if not parts:
        raise SmuError("Empty instrument answer")
    try:
        return float(parts[0])
    except ValueError as exc:
        raise SmuError(f"Cannot parse instrument answer {text!r}") from exc


def parse_floats(text: str) -> list[float]:
    """Parse ':FETC:ARR?' output (comma separated numbers) into a list."""
    if not text:
        return []
    out: list[float] = []
    for part in re.split(r"[,\s]+", str(text).strip()):
        if not part:
            continue
        try:
            out.append(float(part))
        except ValueError as exc:
            raise SmuError(f"Cannot parse data array {str(text)[:120]!r}") from exc
    return out


def parse_pair(text: str) -> tuple[float, float]:
    """Parse ':READ?' / ':FETCh?' output formatted as VOLT,CURR."""
    if text is None:
        raise SmuError("Empty instrument answer")
    parts = [p for p in re.split(r"[,\s]+", str(text).strip()) if p]
    if len(parts) < 2:
        raise SmuError(f"Unexpected measurement answer {text!r}")
    try:
        return float(parts[0]), float(parts[1])
    except ValueError as exc:
        raise SmuError(f"Cannot parse measurement answer {text!r}") from exc


# --------------------------------------------------------------------------
# two (or more) units driven together
# --------------------------------------------------------------------------

class SyncGroup:
    """Drive several B2901B units as one logical instrument.

    mode="trigger"     BUS-trigger both units, then fetch: the closest thing
                       to simultaneous you can get over LAN (the measured
                       skew between the two *TRG writes is reported).
    mode="parallel"    two threads issue :MEAS? at the same time.
    mode="sequential"  one after the other (slowest, most predictable).

    If BUS triggering is rejected by the firmware, the group falls back to
    parallel automatically and logs why.
    """

    MODES = ("trigger", "parallel", "sequential")

    def __init__(self, units: Sequence["B2901B"],
                 log: Optional[Callable[[str], None]] = None,
                 mode: str = "trigger") -> None:
        self.units = list(units)
        self.log = log or (lambda s: None)
        if not self.units:
            raise SmuError("No instruments in the sync group")
        if mode not in self.MODES:
            raise SmuError(f"Unknown sync mode {mode!r}")
        self.mode = mode
        self.last_skew = 0.0
        self.fell_back = False

    # -- plumbing ----------------------------------------------------------

    def _run(self, fn) -> list:
        """Call fn(unit) on every unit, in parallel when there are 2+."""
        if len(self.units) == 1:
            return [fn(self.units[0])]
        with ThreadPoolExecutor(max_workers=len(self.units)) as pool:
            futures = [pool.submit(fn, unit) for unit in self.units]
            return [f.result() for f in futures]

    def _run_timed(self, fn) -> list[float]:
        """Like _run but returns the perf_counter stamp just before each call."""
        def timed(unit):
            stamp = time.perf_counter()
            fn(unit)
            return stamp
        return self._run(timed)

    def _fallback(self, exc: BaseException) -> None:
        if self.mode != "parallel":
            self.log(f"!! synchronised trigger failed ({exc}); "
                     f"falling back to parallel measurement")
            self.mode = "parallel"
            self.fell_back = True
            for unit in self.units:
                try:
                    unit.restore_auto_trigger()
                except Exception:
                    pass

    # -- operations --------------------------------------------------------

    def configure(self, sour_func: str = "VOLT", level: float = 0.0,
                  compliance: float = 1e-3, auto_range: bool = True,
                  wire: Optional[object] = None) -> None:
        self._run(lambda u: u.configure(sour_func, level, compliance,
                                        auto_range=auto_range, wire=wire))

    def output(self, on: bool) -> list[bool]:
        return self._run(lambda u: u.output(on))

    def output_states(self) -> list[bool]:
        return self._run(lambda u: u.output_state())

    def measure_synced(self, func: str = "CURR") -> tuple[list[float], float]:
        """One measurement per unit.  Returns (values, skew_seconds)."""
        self.last_skew = 0.0
        if self.mode == "trigger" and not self._blind():
            try:
                self._run(lambda u: u.prepare_trigger())
                try:
                    self._run(lambda u: u.arm())
                    stamps = self._run_timed(lambda u: u.trigger())
                    self.last_skew = max(stamps) - min(stamps)
                    self._run(lambda u: u.query("*OPC?"))
                    pairs = self._run(lambda u: u.fetch_both())
                finally:
                    self._run(lambda u: u.restore_auto_trigger())
                idx = 1 if B2901B._norm_func(func) == "CURR" else 0
                return [self._pair_or_spot(u, p)[idx]
                        for u, p in zip(self.units, pairs)], self.last_skew
            except Exception as exc:                       # noqa: BLE001
                self._fallback(exc)

        if self.mode == "parallel" or self._blind():
            return self._run(lambda u: u.measure(func)), 0.0

        values = []
        for unit in self.units:
            values.append(unit.measure(func))
        return values, 0.0

    def measure_both_synced(self, probe: bool = True) -> tuple[list[tuple[float, float]], float]:
        """One (volts, amps) pair per unit.  Returns (pairs, skew_seconds).

        Same trigger machinery as measure_synced(), but keeps both quantities
        so the caller can compute resistance and power without a second
        acquisition.  ``probe=False`` (a live stream) keeps the fallback path
        from re-arming a dead acquisition between samples.
        """
        self.last_skew = 0.0
        if self.mode == "trigger" and not self._blind():
            try:
                self._run(lambda u: u.prepare_trigger())
                try:
                    self._run(lambda u: u.arm())
                    stamps = self._run_timed(lambda u: u.trigger())
                    self.last_skew = max(stamps) - min(stamps)
                    self._run(lambda u: u.query("*OPC?"))
                    pairs = self._run(lambda u: u.fetch_both())
                finally:
                    self._run(lambda u: u.restore_auto_trigger())
                return [self._pair_or_spot(u, p)
                        for u, p in zip(self.units, pairs)], self.last_skew
            except Exception as exc:                       # noqa: BLE001
                self._fallback(exc)

        if self.mode == "parallel" or self._blind():
            return self._run(lambda u: u.measure_both(probe=probe)), 0.0

        pairs = []
        for unit in self.units:
            pairs.append(unit.measure_both(probe=probe))
        return pairs, 0.0

    # -- acquisition health of a group --------------------------------------

    def _blind(self) -> bool:
        """True when a card in this group cannot answer a triggered read.

        Such a card has no business in a synchronised acquisition: the group
        fetches whatever the armed trigger holds, so it bypasses the health
        check the single-unit path does, and the samples of that one card are
        numbers to throw away (firmware 5.0.2029 answers a fraction of the
        output after a timed run).  The group then samples each unit through
        its own read, which falls back to spot measurements where it must.
        """
        return any(getattr(u, "spot_mode", False) for u in self.units)

    @staticmethod
    def _pair_or_spot(unit: "B2901B",
                      pair: tuple[float, float]) -> tuple[float, float]:
        """A synchronised pair that cannot describe its own source is dropped.

        The pair has to look like what that card is driving (see
        :meth:`B2901B.pair_is_dead`).  When it does not, the card is asked for
        two spot measurements -- the one path known to still see the DUT -- and
        it stays out of the trigger group from then on.
        """
        volts, amps = pair
        if unit.pair_is_dead(volts, amps):
            return unit.spot_pair(
                "the synchronised read does not describe one card's output; "
                "that card is sampled with spot measurements until it is "
                "power-cycled")
        return pair

    # -- pulsed output -----------------------------------------------------

    def pulse_configure(self, sour_func: str = "VOLT", base: float = 0.0,
                        peak: float = 1.0, width_s: float = 1e-3,
                        period_s: float = 10e-3, pulse_delay_s: float = 0.5e-3,
                        aperture_s: float = 0.1e-3, compliance: float = 1e-3,
                        count: int = 10, samples_per_pulse: int = 1,
                        sample_interval_s: Optional[float] = None,
                        acq_delay_s: Optional[float] = None) -> None:
        self._run(lambda u: u.pulse_config(
            sour_func, base, peak, width_s, period_s, pulse_delay_s,
            aperture_s, compliance, count, acq_delay_s,
            samples_per_pulse=samples_per_pulse,
            sample_interval_s=sample_interval_s))

    def pulse_train(self, count: int, period_s: float, func: str = "CURR",
                    should_stop: Optional[Callable[[], bool]] = None,
                    on_tick: Optional[Callable[[float], None]] = None
                    ) -> tuple[list[list[float]], float]:
        """Start the train on every unit and read all arrays when done.

        Returns (per-unit result arrays, skew between the two :INIT commands).
        The instruments keep their own crystal-clocked timing after the start,
        so the only synchronisation error is that start skew (sub-ms).
        """
        self._run(lambda u: u.output(True))
        stamps = self._run_timed(lambda u: u.pulse_start())
        skew = max(stamps) - min(stamps)
        self.last_skew = skew

        deadline = time.perf_counter() + count * period_s + 0.5
        aborted = False
        while time.perf_counter() < deadline:
            if should_stop and should_stop():
                aborted = True
                self._run(lambda u: u.abort())
                break
            time.sleep(0.05)
            if on_tick:
                on_tick(max(0.0, deadline - time.perf_counter()))
        if aborted:
            # give the instrument a moment to stop before reading the buffer
            time.sleep(0.15)
        return self._run(lambda u: u.pulse_fetch(func)), skew

    def pulse_cleanup(self, output_off: bool = True) -> None:
        self._run(lambda u: u.pulse_cleanup(output_off))

    def sweep_synced(self, sour_func: str, start: float, stop: float,
                     points: int, delay_s: float = 0.02,
                     on_point: Optional[Callable[[int, float, list[float]],
                                                 None]] = None,
                     should_stop: Optional[Callable[[], bool]] = None,
                     on_pair: Optional[Callable[[int, float, list], None]] = None
                     ) -> list[tuple[float, list[float]]]:
        """Same source ramp applied to all units, measured in lockstep."""
        src = B2901B._norm_func(sour_func)
        meas = "CURR" if src == "VOLT" else "VOLT"
        n = max(2, int(points))
        step = (stop - start) / (n - 1)
        data: list[tuple[float, list[float]]] = []

        if self.mode == "trigger":
            try:
                self._run(lambda u: u.prepare_trigger())
            except Exception as exc:                       # noqa: BLE001
                self._fallback(exc)

        try:
            for i in range(n):
                if should_stop and should_stop():
                    break
                x = start + step * i
                self._run(lambda u: u.write(f":SOURce:{src} {x:.9g}"))
                if delay_s > 0:
                    time.sleep(delay_s)

                pairs: list[tuple[float, float]]
                if self.mode == "trigger":
                    try:
                        self._run(lambda u: u.arm())
                        stamps = self._run_timed(lambda u: u.trigger())
                        self.last_skew = max(stamps) - min(stamps)
                        self._run(lambda u: u.query("*OPC?"))
                        pairs = self._run(lambda u: u.fetch_both())
                    except Exception as exc:               # noqa: BLE001
                        self._fallback(exc)
                        pairs = self._run(lambda u: u.measure_both())
                else:
                    try:
                        pairs = self._run(lambda u: u.measure_both())
                    except Exception:                      # noqa: BLE001
                        # a unit that cannot answer :READ? (e.g. its trigger
                        # model refused BUS) still gets swept with the
                        # single-quantity measurement
                        vals = self._run(lambda u: u.measure(meas))
                        pairs = [((x, v) if meas == "CURR" else (v, x))
                                 for v in vals]

                idx = 1 if meas == "CURR" else 0
                values = [pair[idx] for pair in pairs]
                data.append((x, values))
                if on_point:
                    on_point(i, x, values)
                if on_pair:
                    on_pair(i, x, pairs)
        finally:
            if self.mode == "trigger":
                self._run(lambda u: u.restore_auto_trigger())

        return data

    def safe_shutdown(self) -> None:
        self._run(lambda u: u.safe_shutdown())
