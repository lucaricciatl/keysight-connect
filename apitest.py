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

import csv
import io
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


def gate_csv(api: "Api") -> list[dict]:
    """gates.csv as dicts, so a check can read the run context off a row."""
    raw = api.get("/api/session/export/gates", raw=True).decode()
    return list(csv.DictReader(io.StringIO(raw)))


def num(cell: str) -> float | None:
    try:
        return float(cell)
    except (TypeError, ValueError):
        return None


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_mock(port: int, load: float, timer: bool = True,
               serial: str = "MY00000000",
               no_read: bool = False) -> "mock_b2901b.FakeB2901B":
    """Run a fake instrument; the fake itself is returned so a check can look
    at what the *instrument* is doing (output state, command count)."""
    srv = mock_b2901b.serve(port, verbose=False, load_ohms=load,
                            idn=f"Keysight Technologies,B2901B,{serial},5.0.2029.1911",
                            support_timer=timer, no_read=no_read)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv.fake


class Api:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        # The fakes behind each card, so a check can ask the instrument itself
        # what it is doing (output state, how many commands it received).
        self.mocks: dict[str, "mock_b2901b.FakeB2901B"] = {}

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

    def fetch(self, path: str) -> tuple[bytes, dict]:
        """Raw body plus response headers, keys lower-cased for matching."""
        req = urllib.request.Request(self.base + path, method="GET")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read(), {k.lower(): v for k, v in resp.headers.items()}

    def status_get(self, path: str) -> int:
        """HTTP status of a GET, without raising on 4xx (for negative tests)."""
        try:
            with urllib.request.urlopen(self.base + path, timeout=30):
                return 200
        except urllib.error.HTTPError as exc:
            return exc.code
        except urllib.error.URLError:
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
    fake_a = start_mock(port_a, 100.0, serial="MY0000000A")
    fake_b = start_mock(port_b, 200.0, serial="MY0000000B")

    import server.app as backend
    import uvicorn

    config = uvicorn.Config(backend.app, host="127.0.0.1", port=port_api,
                            log_level="error")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()

    api = Api(f"http://127.0.0.1:{port_api}")
    api.mocks.update(A=fake_a, B=fake_b)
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

        # ---- A and B source independently ---------------------------------
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "wire": "2W"})
        state = api.post("/api/configure", {"device": "B", "source": "CURR",
                                            "level": 0.002, "compliance": 2.0})
        dev_a, dev_b = state["devices"]["A"], state["devices"]["B"]
        check("per-card configure leaves A on volts and B on amps",
              dev_a["source"] == "VOLT" and close(dev_a["level"], 0.5)
              and dev_b["source"] == "CURR" and close(dev_b["level"], 0.002),
              f"A {dev_a['source']} {dev_a['level']} / B {dev_b['source']} {dev_b['level']}")
        api.post("/api/outputs", {"on": True})
        m = api.post("/api/measure")
        va = next(r for r in m["readings"] if r["device"] == "A")
        vb = next(r for r in m["readings"] if r["device"] == "B")
        check("A sources 0.5 V into its 100 ohm load",
              close(va["volts"], 0.5) and close(va["amps"], 0.005),
              f"{va['volts']} V / {va['amps']} A")
        check("B forces 2 mA into its 200 ohm load",
              close(vb["amps"], 0.002) and close(vb["volts"], 0.4),
              f"{vb['amps']} A / {vb['volts']} V")
        refused = api.status_for("/api/configure", {"device": "C", "source": "VOLT",
                                                    "level": 0.5, "compliance": 0.02})
        check("an unknown card is refused", refused == 400, str(refused))
        # back to volts on both for the rest of the run
        api.post("/api/configure", {"device": "B", "source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "wire": "2W"})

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

        # ---- "output off" really is off -----------------------------------
        # A stop joins the worker for a couple of seconds, which a slow sample
        # can outlast; the next start then handed the *same* stop event to a
        # second worker, so the first one never saw a stop and kept sampling
        # both units for ever (invisible: the panel said "stopped").  Every
        # sample of a card whose triggered read is blind goes through
        # :MEASure, which switches the SMU's output back ON -- so the operator
        # pressed "Output off" and the instruments kept sending.
        fake_a = api.mocks["A"]
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(0.4)
        api.post("/api/devices/A/output", {"on": False})
        time.sleep(0.8)
        check("switching the output off is not undone by the live stream",
              api.get("/api/state")["devices"]["A"]["output"] is False
              and fake_a.output is False,
              f"app={api.get('/api/state')['devices']['A']['output']} "
              f"instrument={fake_a.output}")
        api.post("/api/stream/stop")

        # and nothing may keep talking to the instrument once it is stopped
        api.post("/api/stream/stop")
        time.sleep(0.2)
        quiet_a = fake_a.commands
        time.sleep(0.6)
        quiet_b = api.mocks["B"].commands
        check("a stopped stream sends nothing to the instruments",
              fake_a.commands - quiet_a == 0,
              f"{fake_a.commands - quiet_a} commands")

        # a stop followed immediately by a start must leave exactly one worker
        api.post("/api/stream/start", {"interval_ms": 100})
        api.post("/api/stream/stop")
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(0.5)
        api.post("/api/stream/stop")
        time.sleep(0.3)
        one = fake_a.commands
        time.sleep(0.5)
        check("a start/stop race leaves no sampling behind",
              fake_a.commands - one == 0,
              f"{fake_a.commands - one} commands after the last stop")

        # ... and however many starts land, only one loop may be polling: two
        # workers are what made a "stopped" stream keep driving the bench.
        api.post("/api/stream/start", {"interval_ms": 100})
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(0.3)
        workers = [t for t in threading.enumerate()
                   if t.name == "stream" and t.is_alive()]
        check("two starts leave exactly one live worker", len(workers) == 1,
              f"{len(workers)} worker(s)")
        api.post("/api/stream/stop")
        time.sleep(0.3)
        leftovers = [t for t in threading.enumerate()
                     if t.name == "stream" and t.is_alive()]
        check("stopping the stream leaves no worker behind", not leftovers,
              f"{len(leftovers)} left")
        del quiet_b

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

        # ---- a unit with an empty reading buffer answers 9.91E+37 --------
        # The sentinel must never reach the CSV or the UI: two sentinels divide
        # to a very ordinary 1 ohm, so it has to be caught at the source.
        import smu_core as _smu
        check("the no-reading sentinel is recognised as no measurement",
              _smu.sane(9.91e37) is None and _smu.sane(0.5) == 0.5
              and _smu.sane(-1.2e-6) == -1.2e-6)
        api.post("/api/targets", {"targets": ["A"]})
        api.post("/api/configure", {"source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "wire": "2W"})
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/stream/start", {"interval_ms": 1})
        time.sleep(1.0)
        api.post("/api/stream/stop")
        time.sleep(0.2)
        rows_txt = api.get("/api/session/export/measurements", raw=True).decode()
        bad = [ln for ln in rows_txt.splitlines()[1:]
               if "9.91E+37" in ln.upper() or "E+37" in ln.upper()]
        check("no sentinel ever reaches measurements.csv", not bad, str(bad[:1]))
        api.post("/api/devices/A/output", {"on": False})
        api.post("/api/targets", {"targets": ["A", "B"]})

        # ---- the live view survives a run: pulse A, keep reading B --------
        api.post("/api/targets", {"targets": ["A"]})
        # B is the card being watched, so it has to be energised: a sample
        # switches the source on, and the backend refuses to sample a card
        # whose output is off.
        api.post("/api/devices/B/output", {"on": True})

        def count_rows(letter: str) -> int:
            # per-device sample counter, so the check does not depend on
            # downloading a CSV that is being appended to
            return api.get("/api/state")["devices"][letter]["stats"]["n"]

        api.post("/api/stream/start", {"interval_ms": 50})
        time.sleep(0.6)
        b_before = count_rows("B")
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
            "period_ms": 5.0, "delay_ms": 0.2, "aperture_ms": 0.1,
            "compliance": 0.02, "count": 60, "output_off": True,
        })
        time.sleep(0.3)
        mid = api.get("/api/state")
        a_mid = count_rows("A")
        check("a running job reports which cards it owns",
              mid["job"].get("devices") == ["A"], str(mid["job"].get("devices")))
        check("live view reports the busy card",
              mid["stream"].get("busy") == ["A"], str(mid["stream"].get("busy")))
        deadline_ = time.time() + 15
        while time.time() < deadline_ and \
                api.get("/api/state")["job"].get("state") == "running":
            time.sleep(0.05)
        b_after = count_rows("B")
        a_after = count_rows("A")
        check("live view kept sampling the other SMU during the pulse train",
              b_after - b_before >= 8, f"{b_after - b_before} rows on B")
        check("live view did not touch the pulsing SMU",
              a_after - a_mid <= 1, f"{a_after - a_mid} rows on A while pulsing")
        state_after = api.get("/api/state")
        check("stream is still running after the job",
              state_after["stream"]["running"] and state_after["stream"]["busy"] == [])
        # A sample energises the card on this firmware (:INITiate switches the
        # output ON), so the live view must leave a card whose output is off
        # alone -- sampling it is what switched "output off" straight back on.
        api.post("/api/devices/B/output", {"on": False})
        b_off = count_rows("B")
        time.sleep(0.6)
        check("a card with its output off is not sampled (nor energised)",
              count_rows("B") == b_off
              and api.get("/api/state")["devices"]["B"]["output"] is False,
              f"{count_rows('B') - b_off} samples, output="
              f"{api.get('/api/state')['devices']['B']['output']}")
        api.post("/api/stream/stop")
        api.post("/api/targets", {"targets": ["A", "B"]})

        # ---- SMU selection: a pulse train drives only the selected card ----
        api.post("/api/targets", {"targets": ["A"]})
        st = api.get("/api/state")
        check("targets selection is published in settings",
              st["settings"]["targets"] == ["A"], str(st["settings"]["targets"]))
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 1.0, "period_ms": 5.0, "delay_ms": 0.2,
            "aperture_ms": 0.1, "compliance": 0.02, "count": 6,
            "output_off": True,
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        lp = api.get("/api/state")["last_pulse"] or {}
        letters = sorted((lp.get("series") or {}).keys())
        check("pulse run drives only the selected SMU", letters == ["A"], str(letters))
        check("pulse progress counts one unit", job.get("progress") == 6,
              str(job.get("progress")))
        check("deselected unit is never programmed",
              not api.get("/api/state")["devices"]["B"]["output"],
              str(api.get("/api/state")["devices"]["B"]["output"]))
        api.post("/api/targets", {"targets": ["A", "B"]})
        check("targets restore to both units",
              api.get("/api/state")["settings"]["targets"] == ["A", "B"])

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
        grows_p = series.get("rows") or []
        t_first = grows_p[0].get("t") if grows_p else None
        deltas = [round(b["t"] - a["t"], 4) for a, b in zip(grows_p, grows_p[1:])]
        check("gated points carry the pulse time, not just the drive level",
              t_first is not None and close(t_first, 0.003, rel=0.05)
              and deltas and all(abs(d - 0.010) < 1e-3 for d in deltas),
              f"t0={t_first} deltas={deltas[:3]}")
        check("gated pulse drive waveform spans the train",
              len(gate_run.get("drive") or []) >= 2 * 10,
              str(len(gate_run.get("drive") or [])))
        grows = api.get("/api/session/export/gates",
                        raw=True).decode().strip().splitlines()
        check("3-gate CSV has 10 rows", len(grows) == 11, f"{len(grows)} lines")

        # ---- a span longer than the command timeout ------------------------
        # A :FETCh:ARRay? answer takes as long as the burst it fetches, so a
        # continuous run armed for its whole window died with VI_ERROR_TMO as
        # soon as the span passed the 10 s command timeout ("a span over
        # 10000 ms does not work").  The buffer is armed in chunks instead, and
        # each chunk is sized to what is left of the window so the run does not
        # overrun its span.
        api.post("/api/jobs/gate", {
            "gate": "A", "mode": "pulse", "read_mode": "continuous",
            "read_interval_ms": 2.0, "span_ms": 12000.0, "source": "VOLT",
            "base": 0.0, "peak": 0.5, "width_ms": 5.0, "period_ms": 500.0,
            "delay_ms": 0.0, "aperture_ms": 0.5, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "count": 10, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 40
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.1)
        long_run = api.get("/api/state")["last_gate"] or {}
        rows_long = ((long_run.get("series") or {}).get("channel") or {}).get("rows") or []
        xs = [row["x"] for row in rows_long if row.get("x") is not None]
        check("a 12 s continuous span finishes instead of timing out",
              job.get("state") == "done", f"{job.get('state')}: {job.get('message')}")
        check("a 12 s span keeps sampling to the end",
              len(rows_long) >= 5800 and (job.get("progress") or 0) >= 0.98 * (job.get("total") or 1),
              f"{len(rows_long)} points of {job.get('total')}")
        check("a 12 s span does not overrun its window",
              xs and 11.5 <= max(xs) <= 12.6, f"last x = {max(xs) if xs else None}")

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

        # ---- source-measure card: naming it also decides the driver ------
        api.post("/api/jobs/gate", {
            "chan": "A", "mode": "dc", "source": "VOLT", "base": 1.0,
            "compliance": 0.02, "chan_source": "VOLT", "chan_level": 0.5,
            "chan_compliance": 0.02, "count": 4, "interval_ms": 20.0,
            "output_off": True,
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        sm_run = api.get("/api/state")["last_gate"] or {}
        sm_stats = ((sm_run.get("series") or {}).get("channel") or {}).get("stats") or {}
        check("chan names the source-measure card, the partner drives",
              sm_run.get("channel") == "A" and sm_run.get("gate") == "B",
              f"chan={sm_run.get('channel')} gate={sm_run.get('gate')}")
        check("source-measure card biases and reads its own load",
              job.get("state") == "done" and close(sm_stats.get("mean"), 0.5 / 100.0),
              str(sm_stats.get("mean")))

        # ---- continuous readback: the channel free-runs in time ----------
        api.post("/api/jobs/gate", {
            "chan": "B", "mode": "pulse", "read_mode": "continuous",
            "read_interval_ms": 5.0, "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 2.0, "period_ms": 10.0, "delay_ms": 0.5,
            "aperture_ms": 0.2, "compliance": 0.02, "chan_source": "VOLT",
            "chan_level": 0.5, "chan_compliance": 0.02, "count": 20,
            "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        cont = api.get("/api/state")["last_gate"] or {}
        crows = ((cont.get("series") or {}).get("channel") or {}).get("rows") or []
        check("continuous readback finished clean",
              job.get("state") == "done" and cont.get("read_mode") == "continuous",
              f"{job.get('state')} {cont.get('read_mode')}")
        check("continuous readback takes many samples per pulse",
              len(crows) >= 20, f"{len(crows)} rows for 20 pulses")
        check("continuous rows are stamped with elapsed time",
              all(isinstance(r.get("t"), (int, float)) for r in crows)
              and [r["t"] for r in crows] == sorted(r["t"] for r in crows)
              and crows[-1]["t"] > 0.1,
              f"t {crows[0].get('t') if crows else '-'} .. "
              f"{crows[-1].get('t') if crows else '-'} s")
        check("continuous rows plot against time, not the drive",
              all(close(r["x"], r["t"]) for r in crows),
              str([r["x"] for r in crows[:3]]))
        achieved = cont.get("achieved_ms")
        check("continuous readback reports the spacing it achieved",
              achieved is not None and 2.0 <= achieved <= 12.0,
              f"{achieved} ms")
        check("continuous readback still reads the channel bias",
              all(close(r["measured"], 0.5 / 200.0) for r in crows),
              str([r["measured"] for r in crows[:3]]))
        # fast continuous readback: 1 ms is timer-burst territory
        api.post("/api/jobs/gate", {
            "chan": "B", "mode": "pulse", "read_mode": "continuous",
            "read_interval_ms": 1.0, "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 2.0, "period_ms": 10.0, "delay_ms": 0.5,
            "aperture_ms": 0.2, "compliance": 0.02, "chan_source": "VOLT",
            "chan_level": 0.5, "chan_compliance": 0.02, "count": 100,
            "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        fast_run = api.get("/api/state")["last_gate"] or {}
        frows = ((fast_run.get("series") or {}).get("channel") or {}).get("rows") or []
        check("1 ms continuous readback uses timer bursts",
              job.get("state") == "done" and len(frows) >= 150,
              f"{job.get('state')} {len(frows)} rows")
        check("1 ms continuous readback reports ~1 ms spacing",
              fast_run.get("achieved_ms") is not None
              and 0.5 <= fast_run["achieved_ms"] <= 15.0,
              f"{fast_run.get('achieved_ms')} ms")
        # ---- what a gates.csv row says: the sample and the run behind it ----
        raw = api.get("/api/session/export/gates", raw=True).decode()
        hdr = next(csv.reader(io.StringIO(raw)))
        check("gates.csv carries the elapsed-time column", "t_s" in hdr, raw[:80])
        check("gates.csv keeps the sample columns first",
              hdr[:11] == ["run_id", "iso", "role", "device", "index",
                           "source_value", "volts", "amps", "ohms", "watts", "t_s"],
              str(hdr[:11]))
        ctx_cols = ["gate_level", "pulse_index", "dt_ms", "measured",
                    "chan_smu", "gate_smu", "meas_func", "drive_mode", "read_mode",
                    "chan_source", "chan_level", "chan_compliance", "gate_source",
                    "gate_compliance", "wire", "read_interval_ms", "span_ms",
                    "window_ms", "skew_ms", "pulse_base", "pulse_peak",
                    "pulse_width_ms", "pulse_period_ms", "pulse_delay_ms",
                    "pulse_aperture_ms", "pulse_count", "sweep_start",
                    "sweep_stop", "sweep_points", "sweep_dwell_ms"]
        missing = [c for c in ctx_cols if c not in hdr]
        check("gates.csv describes the run, not just the sample", not missing,
              str(missing))
        rows = gate_csv(api)
        fast_rows = [r for r in rows if r["run_id"] == fast_run.get("run_id")]
        check("gates.csv rows are traceable to their run",
              len(fast_rows) > 0 and len(fast_rows) == len(frows),
              f"{len(fast_rows)} rows vs {len(frows)} points")
        if fast_rows:
            r0 = fast_rows[0]
            check("gates.csv names both units and what each was doing",
                  r0["chan_smu"] == "B" and r0["gate_smu"] == "A"
                  and r0["meas_func"] == "CURR" and r0["drive_mode"] == "pulse"
                  and r0["read_mode"] == "continuous",
                  f"{r0['chan_smu']}/{r0['gate_smu']} {r0['meas_func']} "
                  f"{r0['drive_mode']} {r0['read_mode']}")
            pulse_cells = {k: r0[k] for k in ("pulse_base", "pulse_peak",
                                              "pulse_width_ms", "pulse_period_ms",
                                              "pulse_delay_ms",
                                              "pulse_aperture_ms", "pulse_count")}
            check("gates.csv carries the pulse parameters",
                  close(num(r0["pulse_base"]), 0.0)
                  and close(num(r0["pulse_peak"]), 0.5)
                  and close(num(r0["pulse_width_ms"]), 2.0)
                  and close(num(r0["pulse_period_ms"]), 10.0)
                  and close(num(r0["pulse_delay_ms"]), 0.5)
                  and close(num(r0["pulse_aperture_ms"]), 0.2)
                  and (num(r0["pulse_count"]) or 0) > 0,
                  str(pulse_cells))
            levels = [num(r["gate_level"]) for r in fast_rows]
            check("gates.csv records the gate level each sample actually saw",
                  None not in levels and close(min(levels), 0.0)
                  and close(max(levels), 0.5),
                  f"levels {min(levels)}..{max(levels)}"
                  if None not in levels else str(levels[:5]))
            dts = [num(r["dt_ms"]) for r in fast_rows[1:]]
            check("gates.csv stamps the spacing each sample achieved",
                  dts and None not in dts and all(0.2 <= d <= 30.0 for d in dts),
                  f"dt {dts[:3]}" if dts else "none")
            check("gates.csv measures the channel, not the gate unit",
                  all(close(num(r["measured"]), 0.5 / 200.0) for r in fast_rows[:5]),
                  str([r["measured"] for r in fast_rows[:3]]))
        dc_rows = [r for r in rows if r["drive_mode"] == "dc"]
        if dc_rows:
            blank = [k for k in ("pulse_peak", "pulse_width_ms", "sweep_points")
                     if dc_rows[0][k] != ""]
            check("gates.csv leaves unused drive columns empty on a DC run",
                  not blank, str(blank))
            check("gates.csv records the DC drive level",
                  close(num(dc_rows[0]["gate_level"]), 1.0), dc_rows[0]["gate_level"])
        sweep_rows = [r for r in rows if r["drive_mode"] == "sweep"]
        if sweep_rows:
            check("gates.csv carries the sweep parameters",
                  close(num(sweep_rows[0]["sweep_start"]), 0.0)
                  and close(num(sweep_rows[0]["sweep_stop"]), 1.0)
                  and (num(sweep_rows[0]["sweep_points"]) or 0) == 5
                  and sweep_rows[0]["pulse_peak"] == "",
                  str({k: sweep_rows[0][k] for k in ("sweep_start", "sweep_stop",
                                                     "sweep_points", "pulse_peak")}))
        check("unknown read_mode -> HTTP 400",
              api.status_for("/api/jobs/gate", {"chan": "B", "mode": "dc",
                                                "read_mode": "sideways"}) == 400)

        # ---- span: ask for a stretch of time, the drive is stretched to fit --
        api.post("/api/jobs/gate", {
            "chan": "B", "mode": "pulse", "read_mode": "continuous",
            "read_interval_ms": 5.0, "span_ms": 500.0, "count": 1,
            "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 2.0,
            "period_ms": 10.0, "delay_ms": 0.5, "aperture_ms": 0.2,
            "compliance": 0.02, "chan_source": "VOLT", "chan_level": 0.5,
            "chan_compliance": 0.02, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        span_run = api.get("/api/state")["last_gate"] or {}
        srows2 = ((span_run.get("series") or {}).get("channel") or {}).get("rows") or []
        drive = span_run.get("drive") or []
        check("span run finished over the requested window",
              job.get("state") == "done" and srows2 and srows2[-1]["t"] >= 0.45,
              f"{job.get('state')} last t={srows2[-1]['t'] if srows2 else '-'} s")
        check("span stretched the pulse train to fill it",
              span_run.get("span_ms") == 500.0
              and len([p for p in drive if close(p["y"], 0.5)]) >= 60,
              f"span={span_run.get('span_ms')} peak points="
              f"{len([p for p in drive if close(p['y'], 0.5)])}")
        check("span run keeps reading across the whole window",
              len(srows2) >= 60, f"{len(srows2)} rows")
        check("drive waveform spans the same window",
              drive and drive[0]["x"] == 0.0 and close(drive[-1]["x"], 0.5),
              f"{drive[0]['x'] if drive else '-'} .. {drive[-1]['x'] if drive else '-'}")

        # ---- resistance per point is published for the plot ------------------
        check("every point carries the resistance of its V/I pair",
              all(r.get("ohms") is not None and close(r["ohms"], 200.0)
                  for r in srows2),
              str([r.get("ohms") for r in srows2[:3]]))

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

        # ---- Apply refreshes the readout ----------------------------------
        # The Measure tab's right-hand panel renders device.last.  Programming
        # a card without taking a sample leaves the previous setting's numbers
        # on screen, which reads as "my new level was ignored".
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.4,
                                    "compliance": 0.01, "auto_range": True})
        a = api.get("/api/state")["devices"]["A"]
        check("apply takes a fresh sample of the setting it just programmed",
              close(a["last"]["volts"], 0.4, rel=5e-3), str(a["last"]))
        check("the fresh sample is not older than the setting",
              a["last"]["time"] >= a["programmed_at"],
              f"{a['last']['time']} vs {a['programmed_at']}")

        api.post("/api/devices/A/output", {"on": False})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.8,
                                    "compliance": 0.01})
        a = api.get("/api/state")["devices"]["A"]
        check("a setting made with the output off is marked, not measured",
              a["programmed_at"] > a["last"]["time"],
              f"{a['programmed_at']} vs {a['last']['time']}")

        # ---- switching the output on takes the sample ---------------------
        # Energising is when a programmed level starts to mean something.  The
        # readout used to sit on the previous setting until "Measure once" was
        # pressed, so a fresh Apply + OUT ON showed nothing new.
        api.post("/api/devices/A/output", {"on": True})
        a = api.get("/api/state")["devices"]["A"]
        check("switching the output on takes a sample of the new setting",
              a["last"]["time"] >= a["programmed_at"]
              and close(a["last"]["volts"], 0.8, rel=5e-3),
              f"{a['last']}")

        # ---- the compliance the operator set is visible -------------------
        # Source 1 V into 100 ohm with a 1 uA limit: the DUT wants 10 mA, so
        # the source holds the current at the limit and the voltage sags to
        # 100 uV.  The panel has to be able to say "on 1 uA limit" -- that is
        # the "I set 1 uA, so show me 1 uA" case.
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 1.0,
                                    "compliance": 1e-6, "auto_range": True,
                                    "wire": "2W"})
        a = api.get("/api/state")["devices"]["A"]
        check("a 1 uA current limit holds the reading at 1 uA",
              close(a["last"]["amps"], 1e-6, rel=2e-2),
              f"{a['last']}")
        check("the readout knows it is on the current limit",
              a["last"].get("at_limit") == "current", str(a["last"].get("at_limit")))
        check("the voltage sags to limit x R", close(a["last"]["volts"], 1e-4, rel=2e-2),
              f"{a['last']['volts']}")

        # Sourcing current with a voltage limit is the mirror case: the source
        # cannot push 1 mA through 100 ohm below 0.1 V, so it sits on the
        # voltage limit and the current falls back.
        api.post("/api/configure", {"device": "A", "source": "CURR", "level": 1e-3,
                                    "compliance": 0.01, "auto_range": True})
        a = api.get("/api/state")["devices"]["A"]
        check("a 10 mV voltage limit holds the reading at 10 mV",
              close(a["last"]["volts"], 0.01, rel=2e-2), f"{a['last']}")
        check("the readout knows it is on the voltage limit",
              a["last"].get("at_limit") == "voltage", str(a["last"].get("at_limit")))
        check("no limit badge when the source is not pinned",
              (api.post("/api/configure", {"device": "A", "source": "CURR",
                                           "level": 1e-4, "compliance": 1.0})
               ["devices"]["A"]["last"].get("at_limit") is None))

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

        # ---- PDF reports ---------------------------------------------------
        # The report writer is hand-rolled, so the checks are byte-level: a
        # valid header/trailer, the right media type, and the identity of what
        # was reported inside the page content.  The layout itself is reviewed
        # by rendering a page (see report.py's own sample).
        body, headers = api.fetch("/api/report/measurements")
        check("measurement report downloads as a PDF",
              body.startswith(b"%PDF-1.4") and body.rstrip().endswith(b"%%EOF"),
              f"{len(body)} bytes")
        check("measurement report is served as application/pdf",
              headers.get("content-type", "").startswith("application/pdf"),
              headers.get("content-type", ""))
        check("measurement report is an attachment named after the session",
              sess["id"] in headers.get("content-disposition", ""),
              headers.get("content-disposition", ""))
        check("measurement report names the session and the units it covers",
              sess["id"].encode() in body and b"SMU A" in body and b"SMU B" in body,
              f"{len(body)} bytes")

        sweep_id = api.get("/api/state")["last_sweep"]["run_id"]
        body, _ = api.fetch(f"/api/report/sweeps?run_id={sweep_id}")
        check("sweep report covers the run it was asked for",
              sweep_id.encode() in body and b"I-V sweep report" in body,
              f"{len(body)} bytes")
        code = api.status_get("/api/report/sweeps?run_id=no-such-run")
        check("report for an unknown run -> HTTP 404", code == 404, str(code))
        code = api.status_get("/api/report/telemetry")
        check("unknown report kind -> HTTP 404", code == 404, str(code))
        body, _ = api.fetch("/api/report/sweeps?device=A")
        check("report narrowed to one card drops the other",
              b"SMU A" in body and b"SMU B" not in body,
              f"{len(body)} bytes")
        body, _ = api.fetch("/api/report/pulses")
        check("pulse report covers the latest pulse train",
              b"Pulse train report" in body and b"/Type /Page" in body,
              f"{len(body)} bytes")
        body, _ = api.fetch("/api/report/gates")
        check("3-gate report covers the latest gate run",
              b"3-gate run report" in body, f"{len(body)} bytes")

        # the whole active session, in one document
        body, headers = api.fetch("/api/report/session")
        check("session report downloads as a PDF",
              body.startswith(b"%PDF-1.4") and body.rstrip().endswith(b"%%EOF"),
              f"{len(body)} bytes")
        check("session report names the session and lists its runs",
              sess["id"].encode() in body and b"session report" in body.lower()
              and b"runs in this session" in body.lower(), f"{len(body)} bytes")
        check("session report is named after the session",
              "session-report" in headers.get("content-disposition", ""),
              headers.get("content-disposition", ""))
        check("report lands in the session's run history",
              any("report" in line for line in
                  api.get("/api/session/export/events", raw=True)
                  .decode("utf-8", "replace").splitlines()),
              "events.log")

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

        # ---- a readout that refuses to answer -----------------------------
        # A B2901B that will not start its acquisition answers everything else
        # but never :READ?, so the host spends a full command timeout on every
        # sample and the readout goes dead -- the "I set 1 uA and nothing
        # appears" case.  The pair has to still arrive (spot measurements) and
        # the panel has to say why, instead of reporting a dead TCP link.
        api.post("/api/devices/B/disconnect")
        port_c = free_port()
        fake_c = start_mock(port_c, 100.0, serial="MY0000000C", no_read=True)
        api.mocks["B"] = fake_c
        api.post("/api/devices/B/connect", {"address": "127.0.0.1", "port": port_c,
                                            "timeout_ms": 2500})
        api.post("/api/targets", {"targets": ["B"]})
        api.post("/api/configure", {"device": "B", "source": "VOLT", "level": 0.5,
                                    "compliance": 0.01, "wire": "2W"})
        api.post("/api/devices/B/output", {"on": True})
        b = api.get("/api/state")["devices"]["B"]
        check("a card that never answers :READ? still yields a reading",
              b["last"] is not None and close(b["last"]["volts"], 0.5, rel=2e-2),
              f"{b['last']}")
        check("the panel is told the pair came from spot measurements",
              "spot" in (b["fault"] or "").lower(), str(b["fault"])[:90])

        # ---- a stop during a slow sample must not leave a worker behind ----
        # Every sample here waits out a 2.5 s timeout (twice), so a tick
        # outlasts the 2 s a stop waits for it.  On the old code the next
        # start() cleared the *shared* stop event, which revived the first
        # worker: two loops sampled both units for ever while the panel said
        # "stopped", and their :MEASure calls switched the sources back ON --
        # exactly "I set output off and the instruments keep sending".
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(1.0)
        api.post("/api/stream/stop")
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(6.5)                 # the first worker's slow tick is over
        live = [t for t in threading.enumerate()
                if t.name == "stream" and t.is_alive()]
        check("a stop during a slow sample leaves exactly one worker",
              len(live) == 1, f"{len(live)} live worker(s)")
        api.post("/api/stream/stop")
        time.sleep(0.5)
        quiet = fake_c.commands
        time.sleep(1.2)
        check("that stop really stops the sampling",
              fake_c.commands - quiet == 0,
              f"{fake_c.commands - quiet} commands after the stop")
        check("and the output the operator switched off is still off",
              (api.post("/api/devices/B/output", {"on": False})
               .get("output") is False)
              and fake_c.output is False,
              f"instrument={fake_c.output}")

        # put the bench back the way the rest of the suite expects it
        api.post("/api/outputs", {"on": False})
        api.post("/api/devices/B/disconnect")
        api.post("/api/devices/B/connect", {"address": "127.0.0.1", "port": port_b,
                                            "timeout_ms": 5000})
        api.post("/api/targets", {"targets": ["A", "B"]})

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
