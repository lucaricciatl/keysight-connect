#!/usr/bin/env python3
"""mock_b2901b.py -- fake B2901B SCPI instrument on a TCP socket.

Lets you exercise keysight_gui.py (and any script using smu_core) without
hardware.  It speaks a useful subset of the B2900B SCPI command set and
simulates a 100 ohm load with compliance clipping.

    python3 mock_b2901b.py --port 5025 --verbose
    python3 keysight_gui.py --address 127.0.0.1
"""

from __future__ import annotations

import argparse
import re
import socketserver
import sys
import time

LOAD_OHMS = 100.0
LEAD_OHMS = 0.0          # cable + contact resistance seen by 2-wire sensing
                         # (set --lead 0.5 to make 2-wire read high)
IDN = "Keysight Technologies,B2901B,B2901B-MY00000000,3.2.0.0"


class FakeB2901B:
    """State + behaviour of one simulated B2901B.

    ``idn`` lets two mocks on one host report distinct serials: with the same
    IDN on both ports the app looks like it identified a single instrument
    twice, which is exactly the confusion a two-unit bench does not need.
    """

    def __init__(self, load_ohms: float = LOAD_OHMS,
                 support_trigger: bool = True,
                 lead_ohms: float = LEAD_OHMS,
                 support_timer: bool = True,
                 idn: str = IDN,
                 no_read: bool = False) -> None:
        self.idn = idn
        self.load_ohms = load_ohms
        self.lead_ohms = lead_ohms
        self.support_trigger = support_trigger
        self.support_timer = support_timer
        # Refuse to answer :READ? at all -- no reply, like a B2901B whose
        # acquisition will not start (-221 "Settings conflict; Source
        # settings").  The host then waits out its command timeout, which is
        # what makes the readout go dead on a real unit.
        self.no_read = no_read
        self.reset()

    def reset(self) -> None:
        self.src_func = "VOLT"
        self.level = 0.0
        self.compliance = 1e-3
        self.output = False
        self.autorange = True
        self.elem = ["VOLT", "CURR"]
        self.sense = ["VOLT", "CURR"]   # enabled measurement functions (a list!)
        # Real firmware quirk: rebuilding the list with one multi-parameter
        # command leaves the acquisition channel unarmed, and every :READ?
        # then answers ~0 V / 0 A while a spot :MEASure still reads the DUT.
        # Only a one-function-at-a-time rebuild clears it.
        self.dead = False
        self.errors: list[str] = []
        # Every command line this instrument has executed, so a test can prove
        # that nothing is still talking to it after a run/stream is stopped.
        self.commands = 0
        self.trig_source = "AUTO"
        self.armed = False
        self.buffer: tuple[float, float] | None = None
        # pulse mode
        self.shape = "DC"
        self.peak = 0.0
        self.puls_del = 0.5e-3
        self.puls_widt = 1e-3
        self.trig_tim = 10e-3
        self.trig_coun = 1
        # The B2900B has two trigger layers.  ":TRIGger:COUNt N" writes BOTH
        # counts (measured on firmware 5.0.2029.1911), which turns a timed run
        # into a nested N x N acquisition: the buffer fills far slower than the
        # timer, and an array fetch of an empty buffer answers the no-reading
        # sentinel instead of a measurement.
        self.trans_coun = 1
        self.acq_coun = 1
        self.trans_tim = 10e-3
        self.acq_tim = 1e-3
        self.acq_del = 0.0
        self.aper = 1e-4
        self.four_wire = False
        self.pulse_t0: float | None = None
        self.pulse_frozen: list[tuple[float, float]] | None = None

    # -- physics -----------------------------------------------------------
    def values_at(self, level: float) -> tuple[float, float]:
        if not self.output:
            return 0.0, 0.0
        # 2-wire sensing measures at the terminals, so the leads' resistance
        # adds to the load; 4-wire senses at the DUT and cancels it.
        r_total = self.load_ohms + (0.0 if self.four_wire else self.lead_ohms)
        if self.src_func == "VOLT":
            i = level / r_total
            if abs(i) > self.compliance:
                # current-limited: the voltage sags to I_limit * R_total
                i = self.compliance if i > 0 else -self.compliance
                v = i * r_total
            else:
                # the regulator holds the voltage where it senses: at the
                # terminals in 2-wire (leads included), at the DUT in 4-wire
                v = level
            return v, i
        i = level
        v = i * r_total                    # terminal volts in 2-wire
        if abs(v) > self.compliance:
            # voltage-limited: the current falls back to V_limit / R_total
            v = self.compliance if v > 0 else -self.compliance
            i = v / r_total
        return v, i

    def values(self) -> tuple[float, float]:
        return self.values_at(self.level)

    def pulse_pairs(self) -> list[tuple[float, float]]:
        """Samples the instrument would have acquired so far in a timed run.

        Both trigger layers are modelled: transient events arrive every
        ``trans_tim`` and each event collects ``acq_coun`` samples spaced by
        ``acq_tim``.  Setting both counts to N -- what the short form does --
        therefore yields N x N samples spread over N event slots instead of N.
        """
        if self.pulse_frozen is not None:
            return self.pulse_frozen
        if self.pulse_t0 is None:
            return []
        elapsed = time.monotonic() - self.pulse_t0
        # neither layer can run faster than the integration aperture
        event_step = max(self.trans_tim, self.aper)
        sample_step = max(self.acq_tim, self.aper)
        per_event = max(1, self.acq_coun)
        started = min(self.trans_coun, int(elapsed / event_step) + 1)
        n = 0
        for i in range(max(0, started)):
            since = elapsed - i * event_step
            n += max(0, min(per_event, int(since / sample_step) + 1))
        n = min(n, self.trans_coun * per_event)
        # DC shape holds the programmed level; a pulse train sits at the peak
        level = self.peak if self.shape == "PULS" else self.level
        return [self.values_at(level)] * max(0, n)

    def formatted(self, values: tuple[float, float]) -> str:
        v, i = values
        out = []
        for elem in self.elem:
            if elem.startswith("VOLT"):
                # real firmware answers the overflow sentinel when the voltage
                # channel is not enabled in :SENS:FUNC
                out.append(f"{v:+.9E}" if "VOLT" in self.sense else "+9.910000E+37")
            elif elem.startswith("CURR"):
                out.append(f"{i:+.9E}" if "CURR" in self.sense else "+9.910000E+37")
            elif elem.startswith("TIME"):
                out.append("+0.000000E+00")
            elif elem.startswith("STAT"):
                out.append("+0")
            elif elem.startswith("SOUR"):
                out.append(f"{self.level:+.9E}")
        return ",".join(out) if out else f"{v:+.9E},{i:+.9E}"

    # -- command handling --------------------------------------------------
    def handle(self, line: str) -> str | None:
        cmd = line.strip()
        if not cmd:
            return None
        # Counted here so a compound message counts once per part (the loop
        # below recurses per part).
        self.commands += 1
        # A compound message ("cmd1;cmd2;...") is one line to the transport but
        # several commands to the instrument, executed in order; only the last
        # part may answer a query.  The host batches settings this way to save
        # round trips, so the mock has to split them or every batch reads as an
        # undefined header.
        if ";" in cmd:
            reply = None
            for part in cmd.split(";"):
                part = part.strip()
                if not part:
                    continue
                reply = self.handle(part)
            return reply
        upper = cmd.upper()

        if upper == "*IDN?":
            return self.idn
        if upper == "*RST":
            self.reset()
            return None
        if upper == "*CLS":
            self.errors.clear()
            return None
        if upper == "*OPC?":
            return "1"
        if upper == "*OPC":
            return None

        if upper.startswith(":SYST:ERR") or upper.startswith(":SYSTEM:ERR"):
            if self.errors:
                err = self.errors.pop(0)
                code = err.split(",")[0]
                return f"{code},\"{err.split(',', 1)[1]}\""
            return '0,"No error"'

        if upper in (":OUTP?", ":OUTPUT?", ":OUTP:STAT?", ":OUTPUT:STAT?"):
            return "1" if self.output else "0"
        if re.match(r"^:OUTP(UT)?(:(STAT(E)?)?)?\s+(ON|OFF|1|0)$", upper):
            value = upper.rsplit(None, 1)[1]
            self.output = value in ("ON", "1")
            return None

        m = re.match(r"^:SOUR(CE)?:FUNC(TION)?(:SHAP(E)?)?\s+(PULS(E)?|DC)$", upper)
        if m:
            self.shape = "PULS" if m.group(5).startswith("PULS") else "DC"
            return None

        if re.match(r"^:SOUR(CE)?:FUNC(TION)?:SHAP(E)?\?$", upper):
            return self.shape

        m = re.match(r"^:SOUR(CE)?:FUNC(TION)?(:MODE)?\s+(\"?)(VOLT|CURR|VOLTAGE|CURRENT)\4$",
                     upper)
        if m:
            word = m.group(5)
            self.src_func = "VOLT" if word.startswith("VOLT") else "CURR"
            return None

        m = re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?(:LEV(EL)?)?"
                     r"(:IMM(EDIATE)?)?(:AMPL(ITUDE)?)?\s+([-+0-9.E]+)$", upper)
        if m:
            word = m.group(2)
            value = float(m.group(10))
            if word.startswith("VOLT"):
                self.level = value
                self.src_func = "VOLT"
            else:
                self.level = value
                self.src_func = "CURR"
            return None

        # ---- pulse mode setup
        # The peak of a pulse is the *triggered* level.  B2900B firmware
        # rejects the ":SOUR:VOLT:TRIG" form the B2900A guide documents with
        # -113, so the mock must refuse it too -- otherwise a permissive
        # simulator certifies a header the hardware will not take.
        if re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?:TRIG(GER)?\s+", upper):
            self.errors.append('-113,"Undefined header"')
            return None
        m = re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?:TRIG(GERED)?\s+([-+0-9.E]+)$",
                     upper)
        if m:
            self.peak = float(m.group(5))
            self.src_func = "VOLT" if m.group(2).startswith("VOLT") else "CURR"
            return None

        m = re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?:TRIG(GERED)?\?$", upper)
        if m:
            return f"{self.peak:+.9E}"

        if re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?\?$", upper):
            return f"{self.level:+.9E}"

        m = re.match(r"^:SOUR(CE)?:PULS(E)?:DEL(AY)?\s+([-+0-9.E]+)$", upper)
        if m:
            self.puls_del = float(m.group(4))
            return None

        m = re.match(r"^:SOUR(CE)?:PULS(E)?:WIDT(H)?\s+([-+0-9.E]+)$", upper)
        if m:
            self.puls_widt = float(m.group(4))
            return None

        m = re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?:RANG(E)?:AUTO\s+(ON|OFF|1|0)$",
                     upper)
        if m:
            self.autorange = m.group(5) in ("ON", "1")
            return None
        if re.match(r"^:SOUR(CE)?:(VOLT|CURR)(AGE|ENT)?:RANG(E)?\s+[-+0-9.E]+$", upper):
            return None

        m = re.match(r"^:SENS(E)?:FUNC(TION)?:?(OFF|ON)\s+(.+)$", upper)
        if m:
            names = [p.strip().strip('"').upper()
                     for p in re.split(r"[,\s]+", m.group(4)) if p.strip()]
            if len(names) > 1:
                self.dead = True
            elif m.group(3) == "ON":
                self.dead = False
            if m.group(3) == "ON":
                if self.armed:
                    # real firmware refuses this while a trigger is pending
                    self.errors.append("-221,\"Settings conflict; Acquire "
                                       "trigger is not idle; Channel1\"")
                    return None
                for n in names:
                    if n not in self.sense:
                        self.sense.append(n)
            else:
                self.sense = [s for s in self.sense if s not in names]
            return None

        if re.match(r"^:SENS(E)?:FUNC(TION)?\?$", upper):
            return ",".join(f'"{s}"' for s in self.sense)

        m = re.match(r"^:SENS(E)?:FUNC(TION)?\s+\"?(VOLT|CURR)(AGE|ENT)?\"?$", upper)
        if m:
            # like the real instrument: this adds a function, it does not
            # replace the list -- that is what let RES leak into a session
            name = "VOLT" if m.group(3).startswith("VOLT") else "CURR"
            if name not in self.sense:
                self.sense.append(name)
            return None

        m = re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:PROT(ECTION)?\s+([-+0-9.E]+)$",
                     upper)
        if m:
            self.compliance = abs(float(m.group(5)))
            return None
        if re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:RANG(E)?:AUTO\s+(ON|OFF|1|0)$",
                    upper):
            return None

        if re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:RANG(E)?\s+[-+0-9.E]+$", upper):
            return None

        m = re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:APER(TURE)?\s+([-+0-9.E]+)$",
                     upper)
        if m:
            self.aper = float(m.group(5))
            return None

        # ---- 4-wire (remote sense)
        m = re.match(r"^:SENS(E)?:REM(OTE)?\s+(ON|OFF|1|0)$", upper)
        if m:
            self.four_wire = m.group(3) in ("ON", "1")
            return None
        if re.match(r"^:SENS(E)?:REM(OTE)?\?$", upper):
            return "1" if self.four_wire else "0"

        m = re.match(r"^:FORM(AT)?:ELEM(ENTS)?:SENS(E)?\s+(.+)$", upper)
        if m:
            self.elem = [e for e in re.split(r"[,\s]+", m.group(4)) if e]
            return None
        if re.match(r"^:FORM(AT)?(:DATA)?\s+(ASC|ASCII|REAL)$", upper):
            return None

        if re.match(r"^:MEAS(URE)?:(VOLT|CURR)(AGE|ENT)?\?$", upper):
            # Real firmware drives the source for the duration of a spot
            # measurement: :MEASure switches the output ON and leaves it on.
            # Emulated, because that is what turns a stray sample into a
            # source the operator thinks is off.
            self.output = True
            v, i = self.values()
            return f"{v if 'VOLT' in upper else i:+.9E}"

        # ---- trigger model (used by SyncGroup)
        if upper == "*TRG":
            if not self.support_trigger:
                self.errors.append("-113,Undefined header")
            elif self.armed:
                self.buffer = self.values()
                self.armed = False
            else:
                self.errors.append("-211,Trigger ignored")
            return None

        if re.match(r"^:INIT(IATE)?(:IMM(EDIATE)?)?(\s+\(@[0-9,:]+\))?$", upper):
            # This firmware energises the source for an acquisition: a bare
            # :INIT switches the output ON (verified on 5.0.2029).  Emulated,
            # because it is what turns a stray sample into a live source.
            self.output = True
            if self.trig_source in ("TIM", "TIMER"):
                self.pulse_t0 = time.monotonic()
                self.pulse_frozen = None
                self.buffer = None
            elif self.trig_source == "BUS":
                if self.support_trigger:
                    self.armed = True
                else:
                    self.errors.append("-113,Undefined header")
            else:
                self.buffer = self.values()
            return None

        if re.match(r"^:ABOR(T)?$", upper):
            self.pulse_frozen = self.pulse_pairs()
            self.pulse_t0 = None
            self.armed = False
            self.buffer = None
            return None

        m = re.match(r"^:TRIG(GER)?:TRAN(SIENT)?:DEL(AY)?\s+[-+0-9.E]+$", upper)
        if m:
            return None

        m = re.match(r"^:TRIG(GER)?:ACQ(UIRE)?:DEL(AY)?\s+([-+0-9.E]+)$", upper)
        if m:
            self.acq_del = float(m.group(4))
            return None

        m = re.match(r"^:TRIG(GER)?:(TRAN(SIENT)?|ACQ(UIRE)?):TIM(ER)?\s+([-+0-9.E]+)$", upper)
        if m:
            if not self.support_timer:
                self.errors.append("-113,Undefined header")
                return None
            value = float(m.group(6))
            if m.group(2).startswith("TRAN"):
                self.trans_tim = value
            else:
                self.acq_tim = value
            return None

        m = re.match(r"^:TRIG(GER)?:TIM(ER)?\s+([-+0-9.E]+)$", upper)
        if m:
            if not self.support_timer:
                # a unit without timer triggering answers like real firmware
                self.errors.append("-113,Undefined header")
                return None
            self.trig_tim = float(m.group(3))
            self.trans_tim = self.trig_tim
            self.acq_tim = self.trig_tim
            return None

        m = re.match(r"^:TRIG(GER)?:(TRAN(SIENT)?|ACQ(UIRE)?):COUN(T)?\s+(\d+)$", upper)
        if m:
            count = int(m.group(6))
            if m.group(2).startswith("TRAN"):
                self.trans_coun = count
            else:
                self.acq_coun = count
            self.trig_coun = max(self.trans_coun, self.acq_coun)
            return None

        m = re.match(r"^:TRIG(GER)?:COUN(T)?\s+(\d+)$", upper)
        if m:
            # the short form writes both layers on this firmware
            self.trig_coun = int(m.group(3))
            self.trans_coun = int(m.group(3))
            self.acq_coun = int(m.group(3))
            return None

        if re.match(r"^:TRIG(GER)?:(TRAN(SIENT)?|ACQ(UIRE)?):COUN(T)?\?$", upper):
            return str(self.trig_coun)

        m = re.match(r"^:TRIG(GER)?:(TRAN(SIENT)?|ACQ(UIRE)?):SOUR(CE)?\s+(\S+)$", upper)
        if m:
            value = m.group(6)
            # B2900B firmware accepts BUS and TIMer only — AUTO (and friends)
            # is answered with -224, so the mock does the same.
            if value in ("BUS", "TIM", "TIMER"):
                if value in ("TIM", "TIMER") and not self.support_timer:
                    self.errors.append("-224,Illegal parameter value")
                    return None
                self.trig_source = value
            else:
                self.errors.append("-224,Illegal parameter value")
            return None

        m = re.match(r"^:TRIG(GER)?:SOUR(CE)?\s+(\S+)$", upper)
        if m:
            value = m.group(3)
            if value in ("BUS", "TIM", "TIMER"):
                if value in ("TIM", "TIMER") and not self.support_timer:
                    self.errors.append("-224,Illegal parameter value")
                    return None
                self.trig_source = value
            else:
                self.errors.append("-224,Illegal parameter value")
            return None

        if re.match(r"^:TRIG(GER)?:SOUR(CE)?\?$", upper):
            return self.trig_source

        if re.match(r"^:SAMP(LE)?:TIM(ER)?\s+.+$", upper):
            return None

        if re.match(r"^:SAMP(LE)?:COUN(T)?\s+.+$", upper):
            # B2900B firmware has no :SAMPle:COUNt node (-113)
            self.errors.append("-113,Undefined header")
            return None

        m = re.match(r"^:FETC(H)?:ARR(AY)?(?::(VOLT|CURR)(AGE|ENT)?)?\?"
                     r"(\s+\(@[0-9,:]+\))?$", upper)
        if m:
            pairs = self.pulse_pairs()
            if not pairs:
                # real firmware answers its no-reading sentinel, not nothing
                return "+9.910000E+37"
            idx = 1 if (m.group(3) or "").startswith("CURR") else 0
            return ",".join(f"{p[idx]:+.9E}" for p in pairs)

        if upper in (":READ?", ":FETC?", ":FETCH?"):
            if self.no_read:
                # No answer at all: the acquisition never starts, so the host
                # waits out its timeout and then has to fall back.
                return None
            if upper == ":READ?":
                # :READ? initiates as well, so it energises the source too.
                self.output = True
                self.buffer = (3e-6, 0.0) if self.dead else self.values()
            if self.buffer is None or not self.support_trigger:
                return ""
            return self.formatted(self.buffer)

        if upper.startswith(":TRIG"):
            return None
        if upper.startswith(":SYST:LOC") or upper.startswith(":SYST:REM"):
            return None

        self.errors.append("-113,Undefined header")
        return None


class Handler(socketserver.StreamRequestHandler):
    verbose = False

    def handle(self) -> None:
        fake: FakeB2901B = self.server.fake       # type: ignore[attr-defined]
        for raw in self.rfile:
            line = raw.decode("ascii", "replace")
            reply = fake.handle(line)
            if self.verbose:
                print(f"  <- {line.strip()!r}  ->  {reply!r}", flush=True)
            if reply is not None:
                self.wfile.write((reply + "\n").encode("ascii"))
                self.wfile.flush()


class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def serve(port: int = 5025, verbose: bool = False,
          load_ohms: float = LOAD_OHMS,
          support_trigger: bool = True,
          lead_ohms: float = LEAD_OHMS,
          support_timer: bool = True,
          idn: str = IDN,
          no_read: bool = False) -> Server:
    """Start the mock in a background-capable server (call serve_forever)."""
    server = Server(("127.0.0.1", port), Handler)
    server.fake = FakeB2901B(load_ohms, support_trigger, lead_ohms,  # type: ignore[attr-defined]
                             support_timer, idn=idn, no_read=no_read)
    Handler.verbose = verbose
    return server


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=5025)
    ap.add_argument("--load", type=float, default=LOAD_OHMS,
                    help="simulated load resistance in ohms")
    ap.add_argument("--lead", type=float, default=LEAD_OHMS,
                    help="lead resistance added by 2-wire sensing, in ohms")
    ap.add_argument("--no-trigger", action="store_true",
                    help="reject BUS triggering (tests the fallback path)")
    ap.add_argument("--no-timer", action="store_true",
                    help="reject timer triggering (tests the fast-path fallback)")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--idn", default=IDN,
                    help="*IDN? this mock reports (give the two units distinct serials)")
    ap.add_argument("--no-read", action="store_true",
                    help="never answer :READ? (an acquisition that refuses to start)")
    a = ap.parse_args()
    srv = serve(a.port, a.verbose, a.load, not a.no_trigger, a.lead,
                not a.no_timer, idn=a.idn, no_read=a.no_read)
    print(f"mock B2901B listening on 127.0.0.1:{a.port}  "
          f"(load {a.load:g} ohm, lead {a.lead:g} ohm, trigger "
          f"{'off' if a.no_trigger else 'on'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
