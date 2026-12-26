#!/usr/bin/env python3
"""selftest.py -- exercise smu_core against mock B2901B instruments.

Covers a single unit, a synchronised pair (BUS trigger), and the automatic
fallback when an instrument refuses BUS triggering.

Run:  python3 selftest.py
Exit code 0 means every check passed.
"""

from __future__ import annotations

import socket
import sys
import threading
import time
import traceback

import smu_core as smu
import mock_b2901b

RESULTS: list[tuple[bool, str, str]] = []

#: port -> the fake behind it, so a check can reach into the instrument it is
#: talking to (flip a self-test result, read what the unit was told).
MOCK_FAKES: dict[int, "mock_b2901b.FakeB2901B"] = {}


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((bool(ok), name, detail))


def close(a: float, b: float, rel: float = 1e-6, abs_: float = 1e-9) -> bool:
    return abs(a - b) <= max(abs_, rel * max(abs(a), abs(b)))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_mock(port: int, load: float = 100.0,
               trigger: bool = True,
               timer: bool = True,
               lead: float = 0.0) -> mock_b2901b.Server:
    server = mock_b2901b.serve(port, load_ohms=load, support_trigger=trigger,
                               support_timer=timer, lead_ohms=lead)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    MOCK_FAKES[port] = server.fake
    return server


def addr(port: int) -> str:
    return smu.build_address("127.0.0.1", port)


# --------------------------------------------------------------------------
# single instrument
# --------------------------------------------------------------------------

def single_checks(port: int) -> None:
    inst = smu.B2901B()
    try:
        check("build_address socket", addr(port) == f"TCPIP0::127.0.0.1::{port}::SOCKET")
        check("build_address vxi11",
              smu.build_address("10.0.0.5", 5025, "vxi11")
              == "TCPIP0::10.0.0.5::inst0::INSTR")
        check("build_address passthrough",
              smu.build_address("TCPIP0::1.2.3.4::5025::SOCKET")
              == "TCPIP0::1.2.3.4::5025::SOCKET")

        # sweep shape: single either way, or up + down
        check("single sweep is one forward leg",
              smu.sweep_legs("forward", 0.0, 1.0) == [("fwd", 0.0, 1.0)],
              str(smu.sweep_legs("forward", 0.0, 1.0)))
        check("reverse sweep runs stop -> start",
              smu.sweep_legs("reverse", 0.0, 1.0) == [("rev", 1.0, 0.0)],
              str(smu.sweep_legs("reverse", 0.0, 1.0)))
        check("double sweep runs both legs",
              smu.sweep_legs("double", 0.0, 1.0)
              == [("fwd", 0.0, 1.0), ("rev", 1.0, 0.0)],
              str(smu.sweep_legs("double", 0.0, 1.0)))
        check("direction aliases normalise",
              [smu.norm_direction(v) for v in
               ("Direct", "UP", "back", "both", "Bidir", "forward")]
              == ["forward", "forward", "reverse", "double", "double", "forward"])

        # compliance state: a source is pinned on its limit when the DUT takes
        # what the limit allows and the setpoint is not reached.  The rule has
        # to catch an instrument regulating a few percent under the limit
        # (9.25 uA against 10 uA) as well as one sitting exactly on it, because
        # that is the case where a 0 V setting sits beside a 3.7 V reading.
        check("limit: 1 V set, 1 uA drawn of a 1 uA limit -> current limit",
              smu.limit_state("VOLT", 1e-6, 0.1, 1e-6, level=1.0) == "current")
        check("limit: 0 V set, 9.25 uA drawn of a 10 uA limit, 3.7 V at the "
              "terminals -> current limit",
              smu.limit_state("VOLT", 10e-6, 3.7004, 9.25e-6, level=0.0)
              == "current")
        check("limit: 1 V set and held, 0.5 uA of a 1 uA limit -> no limit",
              smu.limit_state("VOLT", 1e-6, 1.0, 0.5e-6, level=1.0) is None)
        check("limit: 1 V set and held, 0.95 uA of a 1 uA limit -> no limit",
              smu.limit_state("VOLT", 1e-6, 1.0, 0.95e-6, level=1.0) is None)
        check("limit: 1 mA set on a current source, 0.95 V of a 1 V limit "
              "-> voltage limit",
              smu.limit_state("CURR", 1.0, 0.95, 0.5e-3, level=1e-3) == "voltage")

        # A pair from a stale buffer has to be rejected even at a 0 V setpoint
        # (the guard used to skip that case): the bench answered :READ? with
        # 4.86 V / 11.4 uA -- above its own 10 uA limit -- while :MEASure:VOLT?
        # read the 10 mV the setting implies.
        probe = smu.B2901B()
        probe.source_func = "VOLT"
        probe.output_on = True
        probe.compliance_level = 10e-6
        probe.source_level = 0.0
        check("pair: 4.9 V under a 0 V setting is not this output",
              probe.pair_is_dead(4.9, 0.19e-6))
        check("pair: 11.4 uA against a 10 uA limit is impossible",
              probe.pair_is_dead(4.864, 11.4e-6))
        check("pair: 10 mV under a 0 V setting is this output",
              not probe.pair_is_dead(0.0098, 0.19e-6))
        probe.source_level = 2.0
        check("pair: 1.02 V for a 2 V source is not this output",
              probe.pair_is_dead(1.02, 1e-6))
        check("pair: 2 V held at 1.9 V is this output",
              not probe.pair_is_dead(1.9, 1e-6))
        probe.compliance_level = 1e-6
        check("pair: 2 V sagging at its 1 uA limit is this output",
              not probe.pair_is_dead(0.1, 1e-6))
        try:
            smu.norm_direction("sideways")
            ok = False
        except smu.SmuError:
            ok = True
        check("unknown direction is rejected", ok)

        idn = inst.open(addr(port), timeout_ms=4000)
        check("open + *IDN?", "B2901B" in idn, idn)
        check("backend detected", bool(inst.backend), inst.backend)

        inst.configure("VOLT", 0.5, 0.01, auto_range=True)
        check("configure clean", inst.errors() == [])
        check("output off initially", inst.output_state() is False)

        inst.output(True)
        check("output ON verified", inst.output_state() is True)
        i_meas = inst.measure("CURR")
        check("I = 0.5 V / 100 ohm = 5 mA", close(i_meas, 0.005), f"{i_meas:.9e}")
        check("V reads back 0.5 V", close(inst.measure("VOLT"), 0.5),
              f"{inst.measure('VOLT'):.9e}")

        v2, i2 = inst.measure_both()
        check(":READ? VOLT,CURR pair", close(v2, 0.5) and close(i2, 0.005),
              f"{v2:.6e}, {i2:.6e}")

        inst.configure("VOLT", 5.0, 0.01, auto_range=True)
        clipped = inst.measure("CURR")
        check("compliance clips at 10 mA", close(clipped, 0.01), f"{clipped:.9e}")

        inst.configure("VOLT", 0.0, 0.02, auto_range=True)
        seen = []
        data = inst.sweep("VOLT", 0.0, 1.0, 6, delay_s=0.005,
                          on_point=lambda i, x, y: seen.append((i, x, y)))
        expected = [0.0, 0.002, 0.004, 0.006, 0.008, 0.01]
        got = [round(y, 9) for _, y in data]
        check("sweep point count", len(data) == 6, str(len(data)))
        check("sweep linear in 100 ohm",
              all(close(g, e) for g, e in zip(got, expected)), str(got))
        check("sweep callback fired per point", len(seen) == 6, str(len(seen)))
        check("sweep x axis",
              [round(x, 6) for x, _ in data] == [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
              str([round(x, 6) for x, _ in data]))

        state = {"stop": False}
        data = inst.sweep(
            "VOLT", 0.0, 1.0, 50, delay_s=0.0,
            on_point=lambda i, x, y: state.__setitem__("stop", i >= 3),
            should_stop=lambda: state["stop"])
        check("sweep abort stops early", 3 < len(data) < 50, str(len(data)))

        # -- fast sampling: hardware-timer burst ---------------------------
        inst.configure("VOLT", 0.5, 0.02, auto_range=True)
        inst.output(True)
        aperture = inst.burst_config("CURR", 1e-3, 200)
        check("burst: aperture fits inside the 1 ms interval",
              aperture <= 1e-3, f"{aperture * 1e3:.3f} ms")
        t0 = time.perf_counter()
        inst.burst_start()
        time.sleep(0.3)
        volts, amps = inst.fetch_arrays()
        elapsed = time.perf_counter() - t0
        check("burst: 200 samples of each element",
              len(amps) == 200 and len(volts) == 200,
              f"{len(amps)} I / {len(volts)} V")
        check("burst: samples sit at the programmed level",
              close(amps[0], 0.005) and close(amps[-1], 0.005),
              f"{amps[0]:.6e} A")
        check("burst: the instrument's timer paced the chunk (>= 199 ms)",
              elapsed >= 0.199, f"{elapsed * 1e3:.0f} ms for 200 x 1 ms")
        inst.burst_cleanup()
        check("burst: clean after cleanup", inst.errors() == [])

        try:
            inst.burst_config("CURR", 1e-3, 10, aperture_s=5e-3)
            too_wide = False
        except smu.SmuError:
            too_wide = True
        check("burst: aperture wider than the interval is refused", too_wide)
        try:
            inst.burst_config("CURR", 0.0, 10)
            bad_interval = False
        except smu.SmuError:
            bad_interval = True
        check("burst: a zero interval is refused", bad_interval)

        inst.configure("CURR", 1e-3, 5.0, auto_range=True)
        check("source current, V measured", close(inst.measure("VOLT"), 0.1),
              f"{inst.measure('VOLT'):.6e}")

        inst.output(False)
        check("output OFF verified", inst.output_state() is False)
        # A spot measurement energises the source on this firmware (:INITiate
        # does it, and :MEASure is an initiate), which is why the backend
        # refuses to sample a card whose output is off.  Assert the behaviour
        # the driver has to defend against rather than a zero reading.
        pair = inst.measure_both()
        check("measure_both does not sample a card with the output off",
              pair == (0.0, 0.0) and inst.output_state() is False,
              f"{pair} output={inst.output_state()}")
        check("no SCPI errors after session", inst.errors() == [])

        # a unit without timer triggering must be detected, not ignored, so
        # the stream worker can fall back to host pacing
        port_nt = free_port()
        start_mock(port_nt, timer=False)
        other = smu.B2901B()
        other.open(addr(port_nt), timeout_ms=4000)
        try:
            other.burst_config("CURR", 1e-3, 10)
            refused = False
            why = "no error"
        except smu.SmuError as exc:
            text = str(exc)
            refused = ("Illegal parameter" in text or "Undefined header" in text)
            why = text.splitlines()[0][:70]
        check("burst: a unit without timer triggering is refused", refused, why)
        other.safe_shutdown()

        try:
            smu.B2901B().open(addr(free_port()), timeout_ms=1200)
        except smu.SmuError as exc:
            text = str(exc)
            check("dead port raises SmuError with hint",
                  ("TCP connection failed" in text or "Cannot open" in text)
                  and "5025" in text, text.splitlines()[-1][:90])
        else:
            check("dead port raises SmuError", False, "no exception")

        found = smu.scan_lan("127.0.0.1", port=port)
        check("scan_lan finds the mock",
              any(f["ip"] == "127.0.0.1" and "B2901B" in f["idn"] for f in found),
              str(found))

        inst.safe_shutdown()
        check("safe_shutdown closes port", not inst.connected)
    finally:
        inst.close()


# --------------------------------------------------------------------------
# synchronised pair
# --------------------------------------------------------------------------

def sync_checks(port_a: int, port_b: int, port_c: int) -> None:
    a = smu.B2901B()
    b = smu.B2901B()
    c = smu.B2901B()
    try:
        a.open(addr(port_a), timeout_ms=4000)      # load 100 ohm
        b.open(addr(port_b), timeout_ms=4000)      # load 200 ohm
        c.open(addr(port_c), timeout_ms=4000)      # load 100 ohm, no BUS trigger

        group = smu.SyncGroup([a, b], mode="trigger")
        group.configure("VOLT", 0.5, 0.02)
        states = group.output(True)
        check("sync: both outputs on", states == [True, True], str(states))
        check("sync: both output states read back True",
              group.output_states() == [True, True])

        values, skew = group.measure_synced("CURR")
        check("sync: triggered I(A)=5 mA, I(B)=2.5 mA",
              close(values[0], 0.005) and close(values[1], 0.0025),
              str(values))
        check("sync: trigger mode kept", group.mode == "trigger", group.mode)
        check("sync: skew measured and small", 0.0 <= skew < 0.2,
              f"{skew * 1e3:.3f} ms")
        check("sync: trigger source restored to TIMer afterwards",
              a.query(":TRIG:SOUR?").strip().upper() in ("TIM", "TIMER"),
              a.query(":TRIG:SOUR?"))

        volts, _ = group.measure_synced("VOLT")
        check("sync: both measure 0.5 V",
              close(volts[0], 0.5) and close(volts[1], 0.5), str(volts))

        pairs, pair_skew = group.measure_both_synced()
        check("sync: paired V/I on A = 0.5 V, 5 mA",
              close(pairs[0][0], 0.5) and close(pairs[0][1], 0.005),
              str(pairs[0]))
        check("sync: paired V/I on B = 0.5 V, 2.5 mA",
              close(pairs[1][0], 0.5) and close(pairs[1][1], 0.0025),
              str(pairs[1]))
        check("sync: paired skew small", 0.0 <= pair_skew < 0.2,
              f"{pair_skew * 1e3:.3f} ms")

        data = group.sweep_synced("VOLT", 0.0, 1.0, 5, delay_s=0.0)
        check("sync: sweep 5 points", len(data) == 5, str(len(data)))
        check("sync: sweep end 10 mA / 5 mA",
              close(data[-1][1][0], 0.01) and close(data[-1][1][1], 0.005),
              str(data[-1]))
        check("sync: sweep x axis",
              [round(r[0], 6) for r in data] == [0.0, 0.25, 0.5, 0.75, 1.0],
              str([round(r[0], 6) for r in data]))
        check("sync: trigger mode still in use after sweep",
              group.mode == "trigger", group.mode)
        check("sync: output still on after sweep", group.output_states()
              == [True, True])

        # ---- fallback when one unit refuses BUS triggering
        group2 = smu.SyncGroup([a, c], mode="trigger")
        group2.configure("VOLT", 0.5, 0.02)
        group2.output(True)
        values, skew = group2.measure_synced("CURR")
        check("sync: fallback engaged when trigger unsupported",
              group2.mode == "parallel" and group2.fell_back, group2.mode)
        check("sync: fallback values still correct",
              close(values[0], 0.005) and close(values[1], 0.005), str(values))
        check("sync: fallback reports zero skew", skew == 0.0, str(skew))

        data = group2.sweep_synced("VOLT", 0.0, 1.0, 3, delay_s=0.0)
        check("sync: fallback sweep works", len(data) == 3
              and close(data[-1][1][0], 0.01), str(data[-1]))

        group2.output(False)
        check("sync: fallback outputs off", group2.output_states()
              == [False, False])

        # ---- sequential mode
        group3 = smu.SyncGroup([a, b], mode="sequential")
        group3.configure("VOLT", 0.5, 0.02)
        group3.output(True)
        values, _ = group3.measure_synced("CURR")
        check("sync: sequential mode values",
              close(values[0], 0.005) and close(values[1], 0.0025), str(values))
        group3.output(False)

        group.output(False)
        check("sync: everything off", group.output_states() == [False, False])
        check("sync: no errors left on A", a.errors() == [])
    finally:
        for unit in (a, b, c):
            try:
                unit.safe_shutdown()
            except Exception:
                pass


# --------------------------------------------------------------------------
# pulsed output
# --------------------------------------------------------------------------

def pulse_checks(port_a: int, port_b: int) -> None:
    a = smu.B2901B()
    b = smu.B2901B()
    try:
        a.open(addr(port_a), timeout_ms=4000)
        b.open(addr(port_b), timeout_ms=4000)

        # ---- single unit pulse train
        a.pulse_config("VOLT", base=0.0, peak=0.5, width_s=1e-3, period_s=5e-3,
                       pulse_delay_s=0.5e-3, aperture_s=1e-4,
                       compliance=0.02, count=10)
        check("pulse: configure accepted", a.errors() == [])
        check("pulse: shape is PULSe",
              a.query(":SOUR:FUNC:SHAP?").strip().upper().startswith("PULS"),
              a.query(":SOUR:FUNC:SHAP?"))

        data = a.pulse_run(10, 5e-3, "CURR")
        check("pulse: 10 results returned", len(data) == 10, str(len(data)))
        check("pulse: every sample is the peak current",
              all(abs(v - 0.005) < 1e-9 for v in data),
              f"first={data[0]:.6e} last={data[-1]:.6e}")

        a.pulse_cleanup()
        check("pulse: output off after cleanup", a.output_state() is False)
        check("pulse: shape restored to DC",
              a.query(":SOUR:FUNC:SHAP?").strip().upper() == "DC")

        # ---- current-source pulses measure voltage
        a.pulse_config("CURR", base=0.0, peak=1e-3, width_s=2e-3, period_s=10e-3,
                       pulse_delay_s=0.5e-3, aperture_s=2e-4,
                       compliance=5.0, count=4)
        volts = a.pulse_run(4, 10e-3, "VOLT")
        check("pulse: current pulses read 0.1 V",
              len(volts) == 4 and all(abs(v - 0.1) < 1e-9 for v in volts),
              str(volts))
        a.pulse_cleanup()

        # ---- parameter validation
        for name, kwargs in (
                ("aperture wider than pulse",
                 dict(width_s=0.5e-3, aperture_s=1e-3)),
                ("delay+width exceeds period",
                 dict(width_s=5e-3, period_s=5e-3, pulse_delay_s=1e-3)),
                ("zero count", dict(count=0)),
        ):
            args = dict(sour_func="VOLT", base=0.0, peak=0.5, width_s=1e-3,
                        period_s=10e-3, pulse_delay_s=0.5e-3,
                        aperture_s=1e-4, compliance=0.02, count=5)
            args.update(kwargs)
            try:
                a.pulse_config(**args)
            except smu.SmuError:
                check(f"pulse: rejects {name}", True)
            else:
                check(f"pulse: rejects {name}", False, "no exception")

        # ---- abort in the middle of a long train
        a.pulse_config("VOLT", base=0.0, peak=0.5, width_s=1e-3, period_s=10e-3,
                       pulse_delay_s=0.5e-3, aperture_s=1e-4,
                       compliance=0.02, count=200)
        t0 = time.monotonic()
        partial = a.pulse_run(200, 10e-3, "CURR",
                              should_stop=lambda: time.monotonic() - t0 > 0.3)
        check("pulse: abort returns partial data",
              0 < len(partial) < 200 and time.monotonic() - t0 < 1.5,
              f"{len(partial)} samples in {time.monotonic() - t0:.2f} s")
        a.pulse_cleanup()

        # ---- synchronised pulse train on two units
        group = smu.SyncGroup([a, b], mode="trigger")
        group.pulse_configure("VOLT", base=0.0, peak=0.5, width_s=1e-3,
                              period_s=5e-3, pulse_delay_s=0.5e-3,
                              aperture_s=1e-4, compliance=0.02, count=7)
        arrays, skew = group.pulse_train(7, 5e-3, "CURR")
        check("pulse: both units returned 7 samples",
              len(arrays[0]) == 7 and len(arrays[1]) == 7,
              str([len(x) for x in arrays]))
        check("pulse: synchronised values 5 mA / 2.5 mA",
              abs(arrays[0][0] - 0.005) < 1e-9
              and abs(arrays[1][0] - 0.0025) < 1e-9,
              f"{arrays[0][0]:.6e}, {arrays[1][0]:.6e}")
        check("pulse: init skew reported", 0.0 <= skew < 0.2,
              f"{skew * 1e3:.3f} ms")
        group.pulse_cleanup()
        check("pulse: both outputs off after sync run",
              [a.output_state(), b.output_state()] == [False, False])
        check("pulse: no errors left", a.errors() == [] and b.errors() == [])

        # ---- alternating polarity ------------------------------------------
        # One programmed peak cannot alternate, so the peak is re-programmed
        # between arms.  The driver must report the level it actually took, or a
        # biphasic train could come out quietly monophasic.
        a.pulse_config("VOLT", 0.0, 0.5, 1e-3, 5e-3, 0.2e-3, 0.1e-3, 0.02, 1)
        a.output(True)
        wrote = []
        read = []
        for k, peak in enumerate([0.5, -0.5, 0.5, -0.5]):
            wrote.append(a.pulse_peak(peak))
            a.pulse_start()
            values = a.pulse_fetch("CURR", wait_s=1.5)
            read.append(values[0] if values else None)
        a.abort()
        check("pulse: the triggered level accepts both polarities",
              wrote == [0.5, -0.5, 0.5, -0.5], str(wrote))
        check("pulse: the response follows the alternating drive",
              all(v is not None for v in read)
              and all(abs(read[i] - (0.005 if i % 2 == 0 else -0.005)) < 1e-9
                      for i in range(len(read))),
              str([None if v is None else round(v, 6) for v in read]))
        a.pulse_cleanup()
    finally:
        for unit in (a, b):
            try:
                unit.pulse_cleanup()
                unit.safe_shutdown()
            except Exception:
                pass


# --------------------------------------------------------------------------
# resistance: what the SMU reads back vs what the UI derives
# --------------------------------------------------------------------------

def resistance_checks(port: int) -> None:
    """R must come from measured V and I, and must reflect the wiring."""
    inst = smu.B2901B()
    try:
        inst.open(addr(port))
        from server.app import metrics

        # 0.05 V into 100 ohm + 0.5 ohm of leads: below the 1 mA limit, so
        # nothing is clipped and the wiring alone decides the answer.
        inst.configure("VOLT", 0.05, 1e-3, wire="2W")
        inst.output(True)
        v, i = inst.measure_both()
        check("2-wire reads the leads too (100.5 ohm)", close(metrics(v, i)["ohms"], 100.5),
              f"{metrics(v, i)['ohms']:.3f} ohm")

        inst.configure("VOLT", 0.05, 1e-3, wire="4W")
        v, i = inst.measure_both()
        check("4-wire cancels the leads (100.0 ohm)", close(metrics(v, i)["ohms"], 100.0),
              f"{metrics(v, i)['ohms']:.3f} ohm")

        # configure() must leave a usable acquisition. Rebuilding the sense
        # list with one multi-parameter command leaves the channel unarmed on
        # the real firmware, so every :READ? answers ~0 V / 0 A while a spot
        # :MEASure still reads the DUT -- which shows up as a blank R.
        before = inst.revives
        inst.configure("VOLT", 0.05, 1e-3, wire="2W")
        v, i = inst.measure_both()
        check("configure() leaves the acquisition armed",
              inst.revives == before and close(metrics(v, i)["ohms"], 100.5, rel=1e-3),
              f"{metrics(v, i)['ohms']:.3f} ohm, revives={inst.revives - before}")

        # ... and if something else does leave it dead, the read re-arms it
        # instead of handing back 0 V / 0 A.
        inst.write(':SENSe:FUNCtion:OFF "VOLT","CURR","RES"')
        inst.write(':SENSe:FUNCtion:ON "VOLT","CURR"')
        before = inst.revives
        v, i = inst.measure_both()
        check("dead :READ? is re-armed, not published",
              inst.revives == before + 1 and close(v, 0.05, rel=1e-3)
              and close(metrics(v, i)["ohms"], 100.5, rel=1e-3),
              f"{v:.4f} V, {metrics(v, i)['ohms']:.2f} ohm, revives=+{inst.revives - before}")

        # A live stream asks for probe=False.  A card already on the spot
        # fallback must not have its acquisition re-armed between samples: the
        # sample taken straight after a re-arm is a transient, which on the
        # bench showed up as a current spike every retry interval.
        inst.spot_mode = True
        calls = {"n": 0}
        original = inst._read_pair_once

        def counting():
            calls["n"] += 1
            return original()

        inst._read_pair_once = counting
        try:
            inst.measure_both(probe=False)
            stream_probes = calls["n"]
            inst._last_pair_try = 0.0
            inst.measure_both(probe=True)
            spot_probes = calls["n"] - stream_probes
            # a healthy card is not probing: its :READ? is the sample
            inst.spot_mode = False
            inst.measure_both(probe=False)
            healthy_stream_probes = calls["n"] - stream_probes - spot_probes
        finally:
            inst._read_pair_once = original
            inst.spot_mode = False
        check("a stream sample leaves a blind acquisition alone",
              stream_probes == 0, f"{stream_probes} :READ? issued")
        check("a spot sample still probes the triggered path",
              spot_probes == 1, f"{spot_probes} :READ? issued")
        check("a healthy card still takes its triggered pair in a stream",
              healthy_stream_probes == 1, f"{healthy_stream_probes} :READ? issued")

        # 1 V into 100 ohm asks for 10 mA against a 1 mA limit: the source is
        # in compliance, so the programmed voltage is not what the DUT sees.
        # Deriving R from the setpoint gives 1005 ohm; the measured pair gives
        # the true 100.5 ohm.
        inst.configure("VOLT", 1.0, 1e-3, wire="2W")
        pairs: list[tuple[float, float]] = []
        inst.sweep("VOLT", 0.2, 1.0, 5, delay_s=0.0,
                   on_pair=lambda i, x, pair: pairs.append(pair))
        derived = [metrics(v, i)["ohms"] for v, i in pairs]
        check("compliance: sweep R uses measured V, not the setpoint",
              len(derived) == 5 and all(close(r, 100.5, rel=1e-3) for r in derived),
              str([round(r, 2) for r in derived]))
        setpoint = [metrics(x, i)["ohms"]
                    for x, (v, i) in zip([0.2, 0.4, 0.6, 0.8, 1.0], pairs)]
        check("compliance: setpoint-based R would have been wrong",
              not all(close(r, 100.5, rel=1e-3) for r in setpoint),
              str([round(r, 1) for r in setpoint]))
        inst.output(False)

        # Non-physical ratios must not be published as a resistance: a
        # noise-floor current, an open circuit, and a dead-short answer.
        check("no resistance from a noise-floor current",
              metrics(1e-4, 1e-300)["ohms"] is None)
        check("no resistance with no current at all",
              metrics(1e-4, 0.0)["ohms"] is None)
        check("no resistance beyond the 1 POhm sanity ceiling",
              metrics(200.0, 1e-13)["ohms"] is None)
        check("a real 200 TOhm reading is still reported",
              close(metrics(200.0, 1e-12)["ohms"], 2e14, rel=1e-9))

        # -- automatic setup ------------------------------------------------
        # The chosen level must leave headroom on the limit: a limit the DUT
        # sits on is exactly what made the original 1 kohm reading useless.
        bare = smu.B2901B()
        for ohms, want in ((0.5, "CURR"), (100.5, "CURR"), (1e3, "CURR"),
                           (1e5, "CURR"), (1e6, "VOLT"), (None, "VOLT")):
            plan = bare.plan_for(ohms)
            ok = plan["source"] == want
            if ok and want == "CURR":
                drop = plan["level"] * ohms
                ok = (plan["compliance"] >= 1.5 * drop
                      and abs(drop - 1.0) <= 1.0 and plan["level"] <= bare.AUTO_MAX_CURR)
            check(f"auto setup picks {want} for {ohms} ohm", ok,
                  f"{plan['source']} {plan['level']:.4g} / {plan['compliance']:.4g}")

        check("auto setup: 1 kohm -> 1 mA with a 2 V limit",
              (bare.plan_for(1e3)["level"], bare.plan_for(1e3)["compliance"]) == (1e-3, 2.0),
              str(bare.plan_for(1e3)))
        check("auto setup: a near short gets the full 10 mA",
              (bare.plan_for(0.5)["level"], bare.plan_for(0.5)["compliance"]) == (10e-3, 0.1),
              str(bare.plan_for(0.5)))

        probe = inst.probe_resistance(settle_s=0.0)
        check("auto setup: probe finds the 100.5 ohm mock",
              close(probe["ohms"], 100.5, rel=1e-3) and len(probe["trace"]) >= 1,
              f"{probe['ohms']:.2f} ohm in {len(probe['trace'])} point(s)")
        plan = inst.plan_for(probe["ohms"])
        inst.configure(plan["source"], plan["level"], plan["compliance"])
        v, i = inst.measure_both()
        check("auto setup: the plan it applies leaves the DUT unsaturated",
              abs(v) < 0.9 * plan["compliance"] and close(v / i, 100.5, rel=1e-2),
              f"{v:.4f} V of a {plan['compliance']:.3g} V limit, {v / i:.2f} ohm")
    finally:
        try:
            inst.safe_shutdown()
        except Exception:                                  # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# maintenance: high capacitance mode, self test, self calibration
# --------------------------------------------------------------------------

def maintenance_checks(port: int, port_legacy: int, port_bare: int) -> None:
    """The three buttons on the Settings section's Instrument card.

    The interesting part is not that a healthy unit passes its own checks; it is
    that the app finds out *which* high capacitance mnemonic a firmware answers
    (and that it does not write to one it has not seen answer), and that a
    failing result code is reported as a failure instead of being swallowed.
    """
    inst = smu.B2901B()
    try:
        inst.open(addr(port))
        first = inst.high_capacitance()
        check("high capacitance mode is read, not assumed",
              first["supported"] is True and first["on"] is False,
              str(first))
        check("the mnemonic the unit answers is named",
              first["command"] == ":SENSe:CURRent:HCAPacitance",
              str(first["command"]))

        on = inst.high_capacitance(True)
        check("high capacitance mode switches on and reads back on",
              on["on"] is True and inst.query(":SENS:CURR:HCAP?").strip() == "1",
              str(on))
        off = inst.high_capacitance(False)
        check("high capacitance mode switches off again", off["on"] is False,
              str(off))
        check("probing and switching leave no SCPI error behind",
              inst.errors() == [])

        # A unit whose firmware answers a different mnemonic: the probe has to
        # find it rather than declare the feature missing.
        legacy = smu.B2901B()
        legacy.open(addr(port_legacy))
        try:
            found = legacy.high_capacitance()
            check("a firmware with another mnemonic is still found",
                  found["supported"] is True
                  and found["command"] == ":SYSTem:HCMode", str(found))
            check("and it switches on that one",
                  legacy.high_capacitance(True)["on"] is True)
            check("the probe restores the configured command timeout",
                  legacy.inst.timeout == legacy.timeout_ms,
                  f"{legacy.inst.timeout} ms of {legacy.timeout_ms}")
        finally:
            legacy.close()

        # A unit that has no such command at all: reported as unsupported, and
        # nothing written to it (an unknown header is queued, never sent).
        bare = smu.B2901B()
        bare.open(addr(port_bare))
        try:
            none = bare.high_capacitance(True)
            check("a firmware without the feature says so instead of writing",
                  none["supported"] is False and none["on"] is None,
                  str(none))
            check("the rejected probes leave no error in the queue",
                  bare.errors() == [])
        finally:
            bare.close()

        # A card that comes back on a different unit must probe again: the
        # mnemonic belongs to the firmware, not to the session object, and a
        # cached "none" would follow the object to the next instrument.
        moved = smu.B2901B()
        try:
            moved.open(addr(port_bare))
            before = moved.high_capacitance()
            moved.open(addr(port))
            after = moved.high_capacitance()
            check("reconnecting to another unit probes the mnemonic again",
                  before["supported"] is False and after["supported"] is True
                  and after["command"] == ":SENSe:CURRent:HCAPacitance",
                  f"{before['supported']} -> {after['supported']}")
        finally:
            moved.close()

        # self test / self calibration: the answer is a code, not a boolean.
        good = inst.self_test()
        check("self test runs and passes on a healthy unit",
              good["pass"] is True and good["code"] == 0, str(good))
        check("the self test is timed, so the panel can show how long it took",
              good["seconds"] >= 0.0 and good["command"] == "*TST?",
              f"{good['seconds']} s")

        fake = MOCK_FAKES[port]
        fake.selftest_code = 4
        try:
            bad = inst.self_test()
        finally:
            fake.selftest_code = 0
        check("a failing self test is a failure, with the code the unit gave",
              bad["pass"] is False and bad["code"] == 4, str(bad))

        cal = inst.self_calibrate()
        check("self calibration runs and passes", cal["pass"] is True,
              str(cal))
        fake.cal_code = 3
        try:
            bad_cal = inst.self_calibrate()
        finally:
            fake.cal_code = 0
        check("a failing calibration keeps the code it failed with",
              bad_cal["pass"] is False and bad_cal["code"] == 3, str(bad_cal))

        check("the checks leave no error in the queue", inst.errors() == [])
    finally:
        try:
            inst.safe_shutdown()
        except Exception:                                  # noqa: BLE001
            pass


def main() -> int:
    ports = {"a": free_port(), "b": free_port(), "c": free_port(),
             "r": free_port(), "legacy": free_port(), "bare": free_port()}
    servers = [
        start_mock(ports["a"], load=100.0, trigger=True),
        start_mock(ports["b"], load=200.0, trigger=True),
        start_mock(ports["c"], load=100.0, trigger=False),
        start_mock(ports["r"], load=100.0, lead=0.5),
        start_mock(ports["legacy"], load=100.0),
        start_mock(ports["bare"], load=100.0),
    ]
    # Two more firmwares for the high capacitance probe: one that answers the
    # :SYSTem spelling, and one that has no such command at all.
    MOCK_FAKES[ports["legacy"]].hcap_style = "syst"
    MOCK_FAKES[ports["bare"]].hcap_style = "none"
    print("mocks: A={a} (100 ohm)  B={b} (200 ohm)  C={c} (no trigger)  "
          "R={r} (100 ohm + 0.5 ohm leads)  "
          "L={legacy} (HCAP as :SYST)  N={bare} (no HCAP)".format(**ports))

    try:
        single_checks(ports["a"])
        sync_checks(ports["a"], ports["b"], ports["c"])
        pulse_checks(ports["a"], ports["b"])
        resistance_checks(ports["r"])
        maintenance_checks(ports["a"], ports["legacy"], ports["bare"])
    except Exception:
        traceback.print_exc()
        check("unhandled exception", False, "see traceback")
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()

    passed = sum(1 for ok, _, _ in RESULTS if ok)
    print()
    for ok, name, detail in RESULTS:
        line = f"{'PASS' if ok else 'FAIL'}  {name}"
        if detail:
            line += f"   ({detail})"
        print(line)
    print(f"\n{passed}/{len(RESULTS)} checks passed")
    return 0 if passed == len(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
