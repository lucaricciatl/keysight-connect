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
import math
import os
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
                 no_read: bool = False,
                 blind: float = 0.0,
                 noise: float = 0.0,
                 offset_v: float = 0.0,
                 mains_amp: float = 0.0,
                 mains_hz: float = 50.0) -> None:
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
        # Answer :READ? with this fraction of the real voltage while a spot
        # :MEASure still reads the DUT -- the "blind to its own output" state
        # firmware 5.0.2029 gets into after a timed run (a 2 V source read back
        # 1.02 V).  Non-zero makes every :READ? pair physically impossible, so
        # the host has to notice and fall back instead of publishing it.
        self.blind = blind
        # A real reading carries noise, and a real front end has a small DC
        # offset.  Both are off by default so every existing check keeps its
        # exact numbers; --noise/--offset turn them on, which is what makes the
        # instrument's own filters (auto zero, output low-pass) and the app's
        # digital filter observable.
        self.noise = max(0.0, float(noise))
        self.offset_v = float(offset_v)
        # Mains pickup: a sine added to the measured voltage and *integrated over
        # the aperture*, which is what makes a whole-cycle window reject it.  A
        # fake without one cannot fail a mains-rejection bug -- the filter would
        # look perfect because there was nothing to reject.
        self.mains_amp = max(0.0, float(mains_amp))
        self.mains_hz = float(mains_hz)
        self.reset()

    def reset(self) -> None:
        self.src_func = "VOLT"
        self.level = 0.0
        self.compliance = 1e-3
        self.output = False
        self.autorange = True
        self.elem = ["VOLT", "CURR"]
        self.sense = ["VOLT", "CURR"]   # enabled measurement functions (a list!)
        # High capacitance mode: off at power-on, and the mnemonic this firmware
        # answers for it.  "sens" is :SENSe:CURRent:HCAPacitance, "syst" is the
        # :SYSTem:HCMode spelling, "none" is firmware that does not have the
        # feature at all -- the three cases the host's probe has to tell apart.
        self.hcap = False
        self.hcap_style = "sens"
        # The instrument's own checks: a healthy fake passes both.  A test flips
        # these to watch the panel report a failure instead of assuming one.
        self.selftest_code = 0
        self.cal_code = 0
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
        self.aper_auto = True
        # First-order settle of the modelled fixture, so a burst read inside a
        # pulse shows an edge and a tail instead of a flat line.
        self.settle_s = 150e-6
        # The instrument's own noise controls: auto zero (offset correction)
        # and the analogue output low-pass.  Both are off by default, matching
        # a fresh instrument, and both are only observable here through the
        # noise/offset options (see values_at).
        self.auto_zero = False
        self.out_filter = False
        self.out_filter_auto = True
        self.out_filter_hz = 31_831.0
        # The B2900's zero cancel (:CALCulate2:NULL): ACQuire stores the present
        # reading as the offset, STATe ON subtracts it afterwards.  Modelled on
        # the voltage element -- that is what a bench zeroing an offset is
        # looking at, and it is what the app's filter tests check.
        self.null_on = False
        self.null_offset = 0.0
        self.four_wire = False
        self._ripple_n = 0
        self.pulse_t0: float | None = None
        self.pulse_frozen: list[tuple[float, float]] | None = None

    # -- physics -----------------------------------------------------------
    def _mains_mean(self, t: float) -> float:
        """Pickup averaged over the integration window ending at ``t``.

        A window of a whole mains cycle averages a sine to zero; anything
        shorter leaves a fraction and the pickup aliases onto a DC offset.
        ``aper`` 0 means the instrument picked one -- 0.1 PLC at 50 Hz, 2 ms.
        """
        if not self.mains_amp:
            return 0.0
        window = self.aper or 0.1 / self.mains_hz
        steps = 64 if window * self.mains_hz < 4 else 256
        total = 0.0
        for k in range(steps):
            total += math.sin(2.0 * math.pi * self.mains_hz
                              * (t - window * (k + 0.5) / steps))
        return self.mains_amp * total / steps

    def values_at(self, level: float, t: float | None = None) -> tuple[float, float]:
        v, i = self._values_raw(level)
        if self.noise:
            # Deterministic scatter rather than a two-level square wave: noise
            # that only ever takes two values makes a median useless (it returns
            # one of the two extremes), which is not what a median filter is for.
            # The cycle below has a mean of 0 and a middle value of 0.
            pattern = (-1.0, 0.4, 1.0, -0.3, 0.7, -0.8, 0.0)
            amp = self.noise * (0.25 if self.out_filter else 1.0)
            sign = pattern[self._ripple_n % len(pattern)]
            self._ripple_n += 1
            v *= 1.0 + sign * amp
            i *= 1.0 - sign * amp
        if self.mains_amp:
            v += self._mains_mean(time.monotonic() if t is None else t)
        if self.offset_v and not self.auto_zero:
            v += self.offset_v
        if self.null_on:
            v -= self.null_offset
        return v, i

    def _values_raw(self, level: float) -> tuple[float, float]:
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

    def filter_report(self) -> dict:
        """The instrument's own filter state, as a test can read it."""
        return {"aperture_s": self.aper, "aperture_auto": self.aper_auto,
                "auto_zero": self.auto_zero,
                "zero_cancel": self.null_on, "zero_offset": self.null_offset,
                "output_filter": self.out_filter,
                "output_filter_hz": self.out_filter_hz,
                "noise": self.noise, "offset_v": self.offset_v}

    def level_at(self, t: float) -> float:
        """Source level ``t`` seconds after a pulse trigger.

        A DC shape holds the programmed level.  A pulse train steps to the peak
        after the pulse delay and back to the base after the width, and the
        fixture settles like a first-order RC: a burst read that resolves those
        edges is the only thing that can see it, which is exactly what makes a
        waveform read different from one integration per pulse.
        """
        if self.shape != "PULS":
            return self.level
        base, peak = self.level, self.peak
        # The train repeats every transient period: a sample taken two periods
        # after the trigger sits in the same place in its cycle as one taken at
        # the start.  Without the wrap only the first pulse existed, which no
        # read mode noticed until a train was sampled *across* its cycles.
        if self.trans_tim and self.trans_tim > 0:
            t = t % self.trans_tim
        rise = self.puls_del
        fall = self.puls_del + self.puls_widt
        if t < rise:
            return base
        if t < fall:
            return peak - (peak - base) * math.exp(-(t - rise) / self.settle_s)
        return base + (peak - base) * math.exp(-(t - fall) / self.settle_s)

    def pulse_pairs(self) -> list[tuple[float, float]]:
        """Samples the instrument would have acquired so far in a timed run.

        The *acquire* count is how many readings the run produces (measured on
        firmware 5.0.2029: a 5-pulse train with transient count 5 and acquire
        count 1 answers a single reading).  Readings sit ``acq_del`` after their
        own event and are spaced by ``acq_tim`` -- the period for a per-pulse
        train (one reading per pulse, inside it), the sample interval for a
        burst.  The transient layer only steps the *source*: one pulse every
        ``trans_tim``, ``trans_coun`` of them.
        """
        if self.pulse_frozen is not None:
            return self.pulse_frozen
        if self.pulse_t0 is None:
            return []
        elapsed = time.monotonic() - self.pulse_t0
        step = max(self.acq_tim, self.aper)
        total = max(1, self.acq_coun)
        got = max(0, min(total, int((elapsed - self.acq_del) / step) + 1))
        # A burst samples faster than the pulse is wide, which is what makes the
        # fixture's settling visible; one long integration per pulse reports the
        # pulse as delivered.  The rule is the *sample spacing against the
        # period*: a train sampled once per period sees the pulse level, a train
        # sampled across its cycle (a waveform read, or a square-wave AC read at
        # half the period) sees the source at the instant it integrates.
        resolve = self.acq_tim < self.trans_tim * 0.999
        out: list[tuple[float, float]] = []
        for j in range(got):
            t = self.acq_del + j * step
            level = (self.level_at(t) if resolve
                     else (self.peak if self.shape == "PULS" else self.level))
            out.append(self.values_at(level))
        return out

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
        # -- the instrument's own checks (the Settings section's buttons)
        #
        # Both answer a result code: 0 is a pass, anything else is a failure the
        # unit reports by bit.  A calibration is not instant, so the fake spends
        # a moment on it -- a host that measures the duration (the panel shows
        # it) needs something to measure.
        if upper == "*TST?":
            return str(self.selftest_code)
        if upper == "*CAL?":
            time.sleep(0.05)
            return str(self.cal_code)

        # High capacitance mode.  Which mnemonic this instrument answers is a
        # property of the firmware, and the host discovers it by asking: an
        # unknown header gets *no answer at all* (the command queues -113 and
        # nothing comes back), which is what makes a probe time out instead of
        # failing fast.
        hcap = re.match(r"^:SENS(E)?:CURR(ENT)?:HCAP(ACITANCE)?(\?|\s+(ON|OFF|1|0))$",
                        upper)
        hcmode = re.match(r"^:SYST(EM)?:HCMODE(\?|\s+(ON|OFF|1|0))$", upper)
        if hcap or hcmode:
            style = "sens" if hcap else "syst"
            if self.hcap_style != style:
                self.errors.append('-113,"Undefined header"')
                return None
            text = (hcap or hcmode).group(0)
            if text.endswith("?"):
                return "1" if self.hcap else "0"
            self.hcap = text.rsplit(None, 1)[-1] in ("ON", "1")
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
            width = float(m.group(4))
            # Measured on firmware 5.0.2029: :SOUR:PULS:WIDTh? MIN answers 50 us,
            # MAX 1e5 s.  A width below the floor is refused with -222, and a
            # mock that accepted it would certify a pulse train the instrument
            # never runs -- at 10 kHz a 50 % duty is exactly at that floor.
            if width < 50e-6 or width > 1e5:
                self.errors.append("-222,\"Data out of range; Pulse width\"")
                return None
            self.puls_widt = width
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

        if re.match(r"^:SENS(E)?:VOLT(AGE)?:RANG(E)?\?$", upper):
            # The measurement range a burst is using: the instrument re-ranges
            # to the decade above whatever it is measuring, and a burst freezes
            # it there.  Modelled the same way, so a reading never sits exactly
            # on its own range's full scale unless the level does.
            span = max(abs(self.level), abs(self.peak or 0.0))
            for rng in (0.2, 2.0, 20.0, 200.0):
                if span < rng * 0.95:
                    return "%+.9E" % rng
            return "%+.9E" % 210.0

        if re.match(r"^:SENS(E)?:CURR(ENT)?:RANG(E)?\?$", upper):
            return "%+.9E" % self.compliance

        m = re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:APER(TURE)?\s+([-+0-9.E]+)$",
                     upper)
        if m:
            self.aper = float(m.group(5))
            self.aper_auto = False
            return None
        # ---- the instrument's own noise controls (SENSe aperture auto, the
        # auto-zero correction, the analogue output low-pass).  The B2900 has
        # no :SENSe:AVERage filter -- that command is accepted and ignored --
        # so these three are what a "filter" on the instrument actually means.
        if re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:APER(TURE)?:AUTO\s+(ON|OFF|1|0)$",
                    upper):
            self.aper_auto = upper.endswith(("ON", "1"))
            return None
        if re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:APER(TURE)?:AUTO\?$", upper):
            return "1" if self.aper_auto else "0"
        if re.match(r"^:SENS(E)?:(VOLT|CURR)(AGE|ENT)?:APER(TURE)?\?$", upper):
            return f"{self.aper:.9g}"
        m = re.match(r"^:SYST(EM)?:AZER(O)?(:(STAT(E)?)?)?\s+(ON|OFF|1|0)$", upper)
        if m:
            self.auto_zero = m.group(6) in ("ON", "1")
            return None
        if re.match(r"^:SYST(EM)?:AZER(O)?(:(STAT(E)?)?)?\?$", upper):
            return "1" if self.auto_zero else "0"
        m = re.match(r"^:OUTP(UT)?:FILT(ER)?(:LPAS(S)?)?(:STAT(E)?)?\s+(ON|OFF|1|0)$",
                     upper)
        if m:
            self.out_filter = m.group(7) in ("ON", "1")
            return None
        if re.match(r"^:OUTP(UT)?:FILT(ER)?(:LPAS(S)?)?(:STAT(E)?)?\?$", upper):
            return "1" if self.out_filter else "0"
        if re.match(r"^:OUTP(UT)?:FILT(ER)?:AUTO\s+(ON|OFF|1|0)$", upper):
            self.out_filter_auto = upper.endswith(("ON", "1"))
            return None
        if re.match(r"^:OUTP(UT)?:FILT(ER)?:AUTO\?$", upper):
            return "1" if self.out_filter_auto else "0"
        m = re.match(r"^:OUTP(UT)?:FILT(ER)?(:LPAS(S)?)?:(FREQ(UENCY)?)\s+([-+0-9.E]+)$",
                     upper)
        if m:
            self.out_filter_hz = float(m.group(7))
            return None
        if re.match(r"^:OUTP(UT)?:FILT(ER)?(:LPAS(S)?)?:(FREQ(UENCY)?)\?$", upper):
            return f"{self.out_filter_hz:.9g}"
        # ---- zero cancel (the B2900's null, not the AZERo of older SMUs)
        m = re.match(r"^:CALC(ULATE)?2?:NULL:ACQ(UIRE)?$", upper)
        if m:
            self.null_offset = self.values()[0]
            return None
        m = re.match(r"^:CALC(ULATE)?2?:NULL:(STAT(E)?)?\s+(ON|OFF|1|0)$", upper)
        if m:
            self.null_on = m.group(4) in ("ON", "1")
            return None
        if re.match(r"^:CALC(ULATE)?2?:NULL:(STAT(E)?)?\?$", upper):
            return "1" if self.null_on else "0"
        m = re.match(r"^:CALC(ULATE)?2?:NULL:OFFS(ET)?\s+([-+0-9.E]+)$", upper)
        if m:
            self.null_offset = float(m.group(3))
            return None
        if re.match(r"^:CALC(ULATE)?2?:NULL:OFFS(ET)?\?$", upper):
            return f"{self.null_offset:.9g}"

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
            if os.environ.get("MOCK_DEBUG"):
                # What the fake believed while it answered -- the state that
                # decides whether a burst sample is a pulse or a zero.
                print(f"[debug] FETC arrays shape={self.shape} out={self.output} "
                      f"level={self.level:+.3g} peak={self.peak:+.3g} "
                      f"prot={self.compliance:.2g} n={len(pairs)} "
                      f"puls={self.puls_del:.3g}/{self.puls_widt:.3g} "
                      f"src={self.src_func} acq_del={self.acq_del:.3g} "
                      f"acq_tim={self.acq_tim:.3g} trans_tim={self.trans_tim:.3g} "
                      f"first={pairs[0] if pairs else None} "
                      f"mid={pairs[len(pairs)//3] if pairs else None} "
                      f"last={pairs[-1] if pairs else None}", flush=True)
            if not pairs:
                # real firmware answers its no-reading sentinel, not nothing
                return "+9.910000E+37"
            which = (m.group(3) or "").upper()
            if which.startswith("CURR"):
                return ",".join(f"{p[1]:+.9E}" for p in pairs)
            if which.startswith("VOLT"):
                return ",".join(f"{p[0]:+.9E}" for p in pairs)
            # No element named: the whole buffer, every sample with every
            # element in :FORMat:ELEMents:SENSe order (VOLTage,CURRent), which is
            # what the real firmware answers and what fetch_arrays() splits.
            return ",".join(f"{v:+.9E}" for pair in pairs for v in pair)

        if upper in (":READ?", ":FETC?", ":FETCH?"):
            if self.no_read:
                # No answer at all: the acquisition never starts, so the host
                # waits out its timeout and then has to fall back.
                return None
            if upper == ":READ?":
                # :READ? initiates as well, so it energises the source too.
                self.output = True
                if self.dead:
                    self.buffer = (3e-6, 0.0)
                else:
                    v, i = self.values()
                    if self.blind:
                        # The triggered read answers a fraction of the output;
                        # :MEASure below keeps reading the real terminals.
                        v = v * self.blind
                    self.buffer = (v, i)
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
          no_read: bool = False,
          blind: float = 0.0,
          noise: float = 0.0,
          offset_v: float = 0.0,
          mains_amp: float = 0.0,
          mains_hz: float = 50.0) -> Server:
    """Start the mock in a background-capable server (call serve_forever)."""
    server = Server(("127.0.0.1", port), Handler)
    server.fake = FakeB2901B(load_ohms, support_trigger, lead_ohms,  # type: ignore[attr-defined]
                             support_timer, idn=idn, no_read=no_read,
                             blind=blind, noise=noise, offset_v=offset_v,
                             mains_amp=mains_amp, mains_hz=mains_hz)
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
    ap.add_argument("--noise", type=float, default=0.0,
                    help="fractional ripple on every reading (0.01 = 1 %%), "
                         "so filters have something to smooth")
    ap.add_argument("--offset", type=float, default=0.0,
                    help="DC offset in volts that auto zero cancels")
    a = ap.parse_args()
    srv = serve(a.port, a.verbose, a.load, not a.no_trigger, a.lead,
                not a.no_timer, idn=a.idn, no_read=a.no_read,
                noise=a.noise, offset_v=a.offset)
    print(f"mock B2901B listening on 127.0.0.1:{a.port}  "
          f"(load {a.load:g} ohm, lead {a.lead:g} ohm, trigger "
          f"{'off' if a.no_trigger else 'on'})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped", file=sys.stderr)
