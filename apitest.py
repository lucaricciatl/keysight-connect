#!/usr/bin/env python3
"""apitest.py -- end-to-end test of the web backend against mock instruments.

Starts two fake B2901B units (100 ohm and 200 ohm loads), boots the FastAPI
app on a spare port, and exercises every endpoint the React UI uses:
connect, configure, measure, continuous streaming, IV sweep, pulse train,
4-wire sense, SCPI console, panic and the session exports.

    python3 apitest.py
    exit code 0 == all checks passed
"""

from __future__ import annotations

import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request

import mock_b2901b

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"{mark}  {name}" + (f"   ({detail})" if detail else ""), flush=True)
    if not ok:
        failures.append(name)


def close(a: float | None, b: float, rel: float = 2e-3, abs_: float = 1e-9) -> bool:
    if a is None:
        return False
    return abs(a - b) <= max(abs_, rel * abs(b))


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_mock(port: int, load: float, timer: bool = True,
               serial: str = "MY00000000") -> None:
    srv = mock_b2901b.serve(port, verbose=False, load_ohms=load,
                            idn=f"Keysight Technologies,B2901B,{serial},5.0.2029.1911",
                            support_timer=timer)
    threading.Thread(target=srv.serve_forever, daemon=True).start()


class Api:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None,
             raw: bool = False):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = resp.read()
                return payload if raw else json.loads(payload or b"{}")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            raise RuntimeError(f"{method} {path} -> {exc.code}: {detail}") from exc

    def get(self, path: str, raw: bool = False):
        return self.call("GET", path, raw=raw)

    def post(self, path: str, body: dict | None = None):
        return self.call("POST", path, body if body is not None else {})

    def status_for(self, path: str, body: dict | None = None) -> int:
        """HTTP status of a POST, without raising on 4xx (for negative tests)."""
        try:
            self.post(path, body)
            return 200
        except RuntimeError as exc:
            text = str(exc)
            head = text.split("->", 1)[-1].strip().split(":", 1)[0].strip()
            try:
                return int(head)
            except ValueError:
                return -1


def wait_ready(api: Api, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            api.get("/api/state")
            return
        except Exception:
            time.sleep(0.15)
    raise RuntimeError("server did not become ready")


def main() -> int:
    port_a, port_b, port_api = free_port(), free_port(), free_port()
    start_mock(port_a, 100.0, serial="MY0000000A")
    start_mock(port_b, 200.0, serial="MY0000000B")

    import server.app as backend
    import uvicorn

    config = uvicorn.Config(backend.app, host="127.0.0.1", port=port_api,
                            log_level="error")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()

    api = Api(f"http://127.0.0.1:{port_api}")
    try:
        wait_ready(api)

        # ---- connect both units -----------------------------------------
        a = api.post("/api/devices/A/connect", {"address": "127.0.0.1",
                                                "port": port_a,
                                                "timeout_ms": 5000})
        b = api.post("/api/devices/B/connect", {"address": "127.0.0.1",
                                                "port": port_b,
                                                "timeout_ms": 5000})
        check("connect A identifies a B2901B", "B2901B" in a["idn"], a["idn"][:40])
        check("connect B identifies a B2901B", "B2901B" in b["idn"], b["idn"][:40])

        # ---- configure + four-wire --------------------------------------
        state = api.post("/api/configure", {"source": "VOLT", "level": 0.5,
                                            "compliance": 0.02,
                                            "auto_range": True,
                                            "four_wire": True})
        check("configure echoes settings", state["settings"]["level"] == 0.5,
              str(state["settings"]))
        remote = api.post("/api/devices/A/scpi",
                          {"command": ":SENS:REM?"})["response"]
        check("4-wire sense programmed", remote.strip() == "1", remote)
        check("state reports 4W", state["settings"]["wire"] == "4W",
              state["settings"]["wire"])
        check("device snapshot reports 4W",
              state["devices"]["A"]["wire"] == "4W"
              and state["devices"]["B"]["wire"] == "4W",
              f"{state['devices']['A']['wire']}/{state['devices']['B']['wire']}")

        # switch back to 2-wire with the explicit selector
        state = api.post("/api/configure", {"source": "VOLT", "level": 0.5,
                                            "compliance": 0.02,
                                            "auto_range": True, "wire": "2W"})
        remote = api.post("/api/devices/A/scpi",
                          {"command": ":SENS:REM?"})["response"]
        check("2-wire selected via wire=2W",
              remote.strip() == "0" and state["settings"]["wire"] == "2W",
              f"{remote.strip()} / {state['settings']['wire']}")
        bad = api.status_for("/api/configure", {"source": "VOLT", "level": 0.5,
                                                "compliance": 0.02,
                                                "wire": "3W"})
        check("rejects an unknown wire mode with 400", bad == 400, str(bad))

        # ---- automatic setup --------------------------------------------
        # Output off when asked: the probe energizes the DUT, so it must put
        # the output back the way it found it.
        api.post("/api/outputs", {"on": False})
        auto = api.post("/api/auto-setup")
        plan = auto.get("auto") or {}
        check("auto setup reports a plan", bool(plan) and plan.get("ohms") is not None,
              str(plan)[:80])
        check("auto setup measures the 100 ohm mock",
              close(plan.get("ohms", 0), 100.5, rel=5e-3), f"{plan.get('ohms')} ohm")
        check("auto setup picks a current source mid-decade",
              auto["settings"]["source"] == "CURR"
              and 1e-3 <= auto["settings"]["level"] <= 10e-3
              and auto["settings"]["compliance"] >= 1.5 * plan["level"] * plan["ohms"],
              f"{auto['settings']['source']} {auto['settings']['level']:.4g}"
              f" / {auto['settings']['compliance']:.4g}")
        check("auto setup leaves the outputs off",
              not auto["devices"]["A"]["output"] and not auto["devices"]["B"]["output"],
              f"A={auto['devices']['A']['output']} B={auto['devices']['B']['output']}")
        check("auto setup logged what it did",
              any("auto setup" in e["text"] for e in api.get("/api/log?limit=200")["entries"]))
        # put a known configuration back for the checks that follow
        api.post("/api/configure", {"source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "auto_range": True,
                                    "wire": "2W"})

        # ---- output + single measurement --------------------------------
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/devices/B/output", {"on": True})
        m = api.post("/api/measure")
        ra, rb = m["readings"]
        check("measure A: 0.5 V, 5 mA", close(ra["volts"], 0.5)
              and close(ra["amps"], 0.005), f"{ra['volts']} V {ra['amps']} A")
        check("measure B: 0.5 V, 2.5 mA", close(rb["volts"], 0.5)
              and close(rb["amps"], 0.0025), f"{rb['volts']} V {rb['amps']} A")
        check("resistance derived (100 / 200 ohm)",
              close(ra["ohms"], 100.0) and close(rb["ohms"], 200.0),
              f"{ra['ohms']:.1f} / {rb['ohms']:.1f}")
        check("power derived (2.5 mW / 1.25 mW)",
              close(ra["watts"], 0.0025) and close(rb["watts"], 0.00125),
              f"{ra['watts']:.3e} / {rb['watts']:.3e}")
        check("BUS trigger sync reported", m["skew_ms"] >= 0.0,
              f"{m['skew_ms']:.3f} ms")

        # ---- continuous streaming --------------------------------------
        before = api.get("/api/session")["counts"]["measurements"]
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(0.6)
        api.post("/api/stream/stop")
        after = api.get("/api/session")["counts"]["measurements"]
        check("streaming logged samples", after - before >= 3,
              f"{after - before} rows")

        # ---- fast streaming: 1 ms samples paced by the instrument -------
        def measure_rows() -> list[str]:
            text = api.get("/api/session/export/measurements", raw=True).decode()
            return [row for row in text.strip().splitlines()[1:] if row]

        before = measure_rows()
        api.post("/api/stream/start", {"interval_ms": 1})
        time.sleep(2.0)
        st = api.get("/api/state")["stream"]
        api.post("/api/stream/stop")
        time.sleep(0.2)
        after = measure_rows()
        check("fast stream reports timer pacing", st.get("mode") == "timer",
              str(st))
        achieved = st.get("achieved_ms") or 0.0
        check("fast stream achieved ~1 ms spacing", 0.5 <= achieved <= 3.0,
              f"{achieved:.3f} ms")
        new_rows = after[len(before):]
        a_rows = [row.split(",") for row in new_rows if row.split(",")[2] == "A"]
        check("fast stream logged ~1 kHz samples", len(a_rows) >= 1200,
              f"{len(a_rows)} rows in 2 s")
        deltas = sorted(float(b[0]) - float(a[0]) for a, b in zip(a_rows, a_rows[1:]))
        median = deltas[len(deltas) // 2] if deltas else 0.0
        check("fast stream median sample spacing is 1 ms",
              0.00095 <= median <= 0.00105, f"{median * 1e3:.3f} ms")

        # a unit that cannot do timer bursts must degrade to host pacing
        port_slow = free_port()
        start_mock(port_slow, 200.0, timer=False)
        api.post("/api/devices/B/connect", {"address": "127.0.0.1",
                                            "port": port_slow,
                                            "timeout_ms": 5000})
        before = measure_rows()
        api.post("/api/stream/start", {"interval_ms": 1})
        time.sleep(1.2)
        st = api.get("/api/state")["stream"]
        api.post("/api/stream/stop")
        time.sleep(0.2)
        after = measure_rows()
        check("timer-refusing unit falls back to host pacing",
              st.get("mode") == "host", str(st))
        check("fallback still streams data", len(after) - len(before) >= 5,
              f"{len(after) - len(before)} rows")
        api.post("/api/devices/B/connect", {"address": "127.0.0.1",
                                            "port": port_b,
                                            "timeout_ms": 5000})

        # ---- IV sweep ---------------------------------------------------
        started = api.post("/api/jobs/sweep", {
            "source": "VOLT", "start": 0.0, "stop": 1.0, "points": 11,
            "delay_ms": 0, "compliance": 0.02, "auto_range": True,
            "output_off": True,
        })
        run_id = started["job"]["id"]
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("sweep job finished", job.get("state") == "done", str(job.get("state")))
        check("sweep progress reached 11", job.get("progress") == 11,
              str(job.get("progress")))

        rows = api.get("/api/session/export/sweeps", raw=True).decode().strip().splitlines()
        data_rows = [r for r in rows[1:] if r]
        check("sweep CSV has 22 rows (11 points x 2 units)",
              len(data_rows) == 22, f"{len(data_rows)} rows")
        last_a = [r for r in data_rows if f",A," in r][-1].split(",")
        check("sweep end point A = 1 V, 10 mA",
              close(float(last_a[5]), 1.0) and close(float(last_a[6]), 0.01),
              f"{last_a[5]} V {last_a[6]} A")
        check("sweep outputs switched off afterwards",
              api.get("/api/state")["devices"]["A"]["output"] is False)

        # -- correctness of the numbers, not just the shape of the run ------
        # The mock is 100 ohm / 200 ohm with 0.5 ohm of leads: every driven
        # point must report that same resistance, and the 0 V point must not
        # report one at all (V/I there is noise over noise).
        series = api.get("/api/state")["last_sweep"]["series"]["A"]
        driven = [r for r in series if r["x"] > 0]
        rs = [r["ohms"] for r in driven]
        check("sweep: every driven point reports R",
              all(v is not None for v in rs), f"{sum(v is not None for v in rs)}/{len(driven)}")
        check("sweep: R is the same at every point (ohmic mock)",
              max(rs) - min(rs) < 0.01 * (sum(rs) / len(rs)),
              f"{min(rs):.2f}..{max(rs):.2f} ohm")
        check("sweep: R comes from the measured pair, not the setpoint",
              close(sum(rs) / len(rs), 100.5, rel=5e-3), f"{sum(rs)/len(rs):.3f} ohm")
        check("sweep: the 0 V point publishes no resistance",
              series[0]["ohms"] is None, f"{series[0]['volts']} V -> {series[0]['ohms']}")
        check("sweep: current tracks V/R",
              close(driven[-1]["amps"], 1.0 / rs[-1], rel=5e-3),
              f"{driven[-1]['amps']:.6f} A at 1 V into {rs[-1]:.2f} ohm")

        def run_sweep(payload: dict) -> dict:
            api.post("/api/jobs/sweep", payload)
            deadline = time.time() + 30
            job = api.get("/api/state")["job"]
            while time.time() < deadline and job.get("state") == "running":
                time.sleep(0.05)
                job = api.get("/api/state")["job"]
            return job

        def last_series(letter: str = "A") -> list[dict]:
            return api.get("/api/state")["last_sweep"]["series"][letter]

        base_sweep = {"source": "VOLT", "start": 0.0, "stop": 1.0,
                      "points": 11, "delay_ms": 0, "compliance": 0.02,
                      "auto_range": True, "output_off": True}

        # ---- single sweep, reverse (stop -> start) -----------------------
        job = run_sweep({**base_sweep, "direction": "reverse"})
        rows = last_series()
        check("reverse: job finished 11/11",
              job.get("state") == "done" and job.get("total") == 11
              and job.get("progress") == 11,
              f"{job.get('state')} {job.get('progress')}/{job.get('total')}")
        check("reverse: starts at stop and ends at start",
              close(rows[0]["x"], 1.0) and close(rows[-1]["x"], 0.0),
              f"{rows[0]['x']} -> {rows[-1]['x']}")
        check("reverse: values decrease monotonically",
              all(rows[i]["x"] > rows[i + 1]["x"] for i in range(len(rows) - 1)))
        check("reverse: every row tagged leg=rev",
              all(r.get("leg") == "rev" for r in rows),
              str({r.get('leg') for r in rows}))

        # ---- double sweep (start -> stop -> start) -----------------------
        job = run_sweep({**base_sweep, "direction": "double"})
        rows = last_series()
        check("double: job finished 22/22 (2 x points)",
              job.get("state") == "done" and job.get("total") == 22
              and job.get("progress") == 22,
              f"{job.get('state')} {job.get('progress')}/{job.get('total')}")
        check("double: 22 rows in the series", len(rows) == 22, str(len(rows)))
        check("double: forward leg 0 -> 1 V",
              close(rows[0]["x"], 0.0) and close(rows[10]["x"], 1.0),
              f"{rows[0]['x']} .. {rows[10]['x']}")
        check("double: reverse leg 1 -> 0 V",
              close(rows[11]["x"], 1.0) and close(rows[21]["x"], 0.0),
              f"{rows[11]['x']} .. {rows[21]['x']}")
        check("double: legs tagged fwd then rev",
              [r.get("leg") for r in rows[:11]] == ["fwd"] * 11
              and [r.get("leg") for r in rows[11:]] == ["rev"] * 11)
        check("double: turnaround sampled twice at 1 V",
              close(rows[10]["x"], 1.0) and close(rows[11]["x"], 1.0)
              and close(rows[10]["amps"], 0.01) and close(rows[11]["amps"], 0.01),
              f"{rows[10]['amps']} / {rows[11]['amps']} A")

        # ---- single unit: the one-SMU code path with two legs ------------
        api.post("/api/devices/B/disconnect")
        job = run_sweep({**base_sweep, "points": 5, "direction": "double"})
        rows = last_series()
        check("single unit: double sweep 10/10 (5 points x 2 legs)",
              job.get("state") == "done" and job.get("total") == 10
              and job.get("progress") == 10,
              f"{job.get('state')} {job.get('progress')}/{job.get('total')}")
        check("single unit: 10 rows 0 -> 1 -> 0",
              len(rows) == 10 and close(rows[0]["x"], 0.0)
              and close(rows[4]["x"], 1.0) and close(rows[9]["x"], 0.0),
              f"{len(rows)} rows, {rows[0]['x']} .. {rows[-1]['x']}")
        api.post("/api/devices/B/connect", {"address": "127.0.0.1", "port": port_b,
                                            "timeout_ms": 5000})

        # ---- bad direction is rejected before anything moves -------------
        check("unknown direction -> HTTP 400",
              api.status_for("/api/jobs/sweep",
                             {**base_sweep, "direction": "sideways"}) == 400)

        # ---- pulse train -------------------------------------------------
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/devices/B/output", {"on": True})
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 1.0, "period_ms": 5.0, "delay_ms": 0.2,
            "aperture_ms": 0.1, "compliance": 0.02, "count": 20,
            "output_off": True,
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("pulse job finished", job.get("state") == "done", str(job.get("state")))
        check("pulse counted 20 samples x 2 units", job.get("progress") == 20,
              str(job.get("progress")))
        prow = api.get("/api/session/export/pulses", raw=True).decode().strip().splitlines()
        pdata = [r for r in prow[1:] if r]
        check("pulse CSV has 40 rows", len(pdata) == 40, f"{len(pdata)} rows")
        pa = [r for r in pdata if r.split(",")[2] == "A"]
        check("pulse samples read 5 mA on A", len(pa) == 20
              and close(float(pa[-1].split(",")[6]), 0.005),
              f"{len(pa)} rows, last {pa[-1].split(',')[6] if pa else '-'}")

        # ---- 3-gate measurement: A drives pulses, B measures --------------
        api.post("/api/jobs/gate", {
            "gate": "A", "mode": "pulse", "source": "VOLT",
            "base": 0.0, "peak": 0.5, "width_ms": 5.0, "period_ms": 10.0,
            "delay_ms": 0.5, "aperture_ms": 0.2, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "count": 10, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("3-gate job finished", job.get("state") == "done", str(job.get("state")))
        check("3-gate produced one point per drive", job.get("progress") == 10,
              str(job.get("progress")))
        gate_run = api.get("/api/state")["last_gate"] or {}
        series = (gate_run.get("series") or {}).get("channel") or {}
        check("3-gate reports the measuring unit", gate_run.get("channel") == "B",
              str(gate_run.get("channel")))
        check("3-gate reports 10 channel points",
              (series.get("stats") or {}).get("n") == 10,
              str((series.get("stats") or {}).get("n")))
        # B sits at 0.5 V across its own 200 ohm mock load
        check("3-gate reads the driven channel",
              (series.get("stats") or {}).get("mean") is not None
              and close((series.get("stats") or {}).get("mean"), 0.5 / 200.0),
              str((series.get("stats") or {}).get("mean")))
        check("3-gate start skew is sub-5 ms",
              (gate_run.get("skew_ms") or 0) < 5.0, str(gate_run.get("skew_ms")))
        grows = api.get("/api/session/export/gates",
                        raw=True).decode().strip().splitlines()
        check("3-gate CSV has 10 rows", len(grows) == 11, f"{len(grows)} lines")

        # constant drive instead of pulses
        api.post("/api/jobs/gate", {
            "gate": "B", "mode": "dc", "source": "VOLT", "base": 1.0,
            "compliance": 0.02, "chan_source": "CURR", "chan_level": 1e-3,
            "chan_compliance": 2.0, "count": 5, "interval_ms": 20.0,
            "output_off": True,
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        dc_run = api.get("/api/state")["last_gate"] or {}
        dc_stats = ((dc_run.get("series") or {}).get("channel") or {}).get("stats") or {}
        check("3-gate constant-drive run collects every sample",
              job.get("state") == "done" and dc_stats.get("n") == 5,
              f"{job.get('state')} n={dc_stats.get('n')}")
        # gate sweep: hold the measuring side, step the driver's level
        api.post("/api/jobs/gate", {
            "gate": "A", "mode": "sweep", "source": "VOLT", "start": 0.0,
            "stop": 1.0, "points": 5, "dwell_ms": 10.0, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "count": 1, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        sweep_run = api.get("/api/state")["last_gate"] or {}
        srows = ((sweep_run.get("series") or {}).get("channel") or {}).get("rows") or []
        check("3-gate sweep finished with one point per step",
              job.get("state") == "done" and job.get("progress") == 5
              and len(srows) == 5,
              f"{job.get('state')} progress={job.get('progress')} rows={len(srows)}")
        check("3-gate sweep walks the gate from start to stop",
              [round(r.get("x", -1), 6) for r in srows] == [0.0, 0.25, 0.5, 0.75, 1.0],
              str([r.get("x") for r in srows]))
        check("3-gate sweep keeps reading the channel",
              all(close(r["measured"], 0.5 / 200.0) for r in srows),
              str([r["measured"] for r in srows]))

        # one unit missing -> refused before anything is driven
        api.post("/api/devices/B/disconnect")
        offline = api.status_for("/api/jobs/gate", {"gate": "A", "mode": "pulse",
                                                    "count": 2})
        check("3-gate refuses with one unit offline", offline == 409, str(offline))
        api.post("/api/devices/B/connect", {"address": "127.0.0.1",
                                            "port": port_b,
                                            "timeout_ms": 5000})

        # ---- SCPI console ------------------------------------------------
        idn = api.post("/api/devices/A/scpi", {"command": "*IDN?"})
        check("SCPI console answers queries", "B2901B" in idn["response"],
              idn["response"][:40])
        api.post("/api/devices/A/scpi", {"command": ":OUTP ON"})
        check("SCPI console reflects output state",
              api.get("/api/state")["devices"]["A"]["output"] is True)

        # ---- panic --------------------------------------------------------
        api.post("/api/panic")
        check("panic switches outputs off",
              api.get("/api/state")["devices"]["A"]["output"] is False)

        # ---- exports -------------------------------------------------------
        meas = api.get("/api/session/export/measurements", raw=True)
        check("measurements CSV downloadable", b"timestamp" in meas[:200]
              and len(meas) > 200, f"{len(meas)} bytes")
        zip_bytes = api.get("/api/session/export/all", raw=True)
        check("session ZIP downloadable", zip_bytes[:2] == b"PK",
              f"{len(zip_bytes)} bytes")

        sess = api.get("/api/session")
        check("session reports every data file",
              len([f for f in sess["files"] if f["name"].endswith(".csv")]) == 4,
              str([f["name"] for f in sess["files"]]))

        # ---- clearing / discarding the session data ----------------------
        before = api.get("/api/session")
        check("session holds data before clearing",
              before["counts"]["measurements"] > 0
              and before["counts"]["sweep_points"] > 0,
              str(before["counts"]))

        cleared = api.post("/api/session/clear")
        counts = api.get("/api/session")["counts"]
        check("clear keeps the session but zeroes the counters",
              cleared["session"]["id"] == before["id"]
              and counts == {"measurements": 0, "sweep_points": 0,
                             "pulse_points": 0, "gate_points": 0},
              str(counts))
        lines = api.get("/api/session/export/measurements",
                        raw=True).decode().strip().splitlines()
        check("clear leaves only the CSV header", len(lines) == 1, str(len(lines)))
        state = api.get("/api/state")
        check("clear forgets the cached runs",
              state["last_sweep"] is None and state["last_pulse"] is None
              and state["last_gate"] is None)
        check("clear resets the device stats",
              state["devices"]["A"]["stats"]["n"] == 0,
              str(state["devices"]["A"]["stats"]["n"]))

        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(0.3)
        busy = api.status_for("/api/session/clear")
        api.post("/api/stream/stop")
        check("clear is refused while streaming", busy == 409, str(busy))

        old_dir = before["dir"]
        fresh = api.post("/api/session/discard", {})
        new = api.get("/api/session")
        check("discard opens a new session", new["id"] != before["id"],
              f"{before['id']} -> {new['id']}")
        check("discard removes the old folder", not os.path.exists(old_dir),
              old_dir)
        check("fresh session starts empty",
              new["counts"] == {"measurements": 0, "sweep_points": 0,
                                "pulse_points": 0, "gate_points": 0},
              str(new["counts"]))
        check("fresh session dir exists", os.path.isdir(fresh["session"]["dir"]),
              fresh["session"]["dir"])

        # ---- disconnect -----------------------------------------------------
        api.post("/api/devices/A/disconnect")
        api.post("/api/devices/B/disconnect")
        state = api.get("/api/state")
        check("disconnect clears both devices",
              not state["devices"]["A"]["connected"]
              and not state["devices"]["B"]["connected"])

    except Exception as exc:                              # noqa: BLE001
        traceback.print_exc()
        failures.append(f"exception: {exc}")
    finally:
        server.should_exit = True
        time.sleep(0.3)

    print()
    if failures:
        print(f"{len(failures)} FAILED: " + ", ".join(failures))
        return 1
    print("all API checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
