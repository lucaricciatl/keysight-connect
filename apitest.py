#!/usr/bin/env python3
"""apitest.py -- end-to-end test of the web backend against mock instruments.

Starts two fake B2901B units (100 ohm and 200 ohm loads), boots the FastAPI
app on a spare port, and exercises every endpoint the React UI uses:
connect, configure, measure, continuous streaming, IV sweep, pulse train,
4-wire sense, SCPI console, panic, the server restart and the session exports.

    python3 apitest.py
    exit code 0 == all checks passed
"""

from __future__ import annotations

import csv
import io
import json
import math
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


def session_csv(api: "Api", kind: str) -> list[dict]:
    """Any session CSV as dicts (measurements / sweeps / pulses / gates)."""
    raw = api.get(f"/api/session/export/{kind}", raw=True).decode()
    return list(csv.DictReader(io.StringIO(raw)))


def pair_ok(level: str, func: str, limit: str,
            volts: str, amps: str) -> bool:
    """What a row's input pair has to say: the level on the sourced quantity,
    the compliance limit on the other one."""
    held, lim = num(level), num(limit)
    v, a = num(volts), num(amps)
    if held is None or lim is None or v is None or a is None:
        return False
    return (close(v, held) and close(a, lim)) if func == "VOLT" \
        else (close(a, held) and close(v, lim))


def limit_ok(func: str, limit: str, volts: str, amps: str) -> bool:
    """The unsourced quantity carries the compliance limit (the level may be
    a sweep point or a pulse phase, so it is checked where it is known)."""
    lim = num(limit)
    other = num(amps if func == "VOLT" else volts)
    if lim is None or other is None:
        return False
    return close(other, lim)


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
               no_read: bool = False,
               blind: float = 0.0) -> "mock_b2901b.FakeB2901B":
    """Run a fake instrument; the fake itself is returned so a check can look
    at what the *instrument* is doing (output state, command count)."""
    srv = mock_b2901b.serve(port, verbose=False, load_ohms=load,
                            idn=f"Keysight Technologies,B2901B,{serial},5.0.2029.1911",
                            support_timer=timer, no_read=no_read, blind=blind)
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

        # ---- reboot one unit (output off, *RST, fresh session) -----------
        # The B2900B has no remote power-cycle, so the reboot endpoint does what
        # the link allows: output off, *RST, a new session, and the card's own
        # settings re-applied.  The live stream must be stopped first -- it
        # polls the same socket -- and the other card must not notice.
        api.post("/api/stream/start", {"interval_ms": 100})
        time.sleep(0.3)
        rb = api.post("/api/devices/A/reboot")
        check("reboot reopens a session to the same unit",
              rb["connected"] and "MY0000000A" in rb["idn"],
              rb["idn"][:40])
        check("reboot leaves the output off",
              rb["output"] is False and api.mocks["A"].output is False,
              f"app={rb['output']} instrument={api.mocks['A'].output}")
        check("reboot stops the live stream that was polling the socket",
              backend.STREAM["running"] is False,
              str(backend.STREAM["running"]))
        check("reboot re-applies the card's own settings",
              rb["source"] == "VOLT" and close(rb["level"], 0.5)
              and api.mocks["A"].src_func == "VOLT"
              and close(api.mocks["A"].level, 0.5),
              f"{api.mocks['A'].src_func} {api.mocks['A'].level}")
        check("reboot sends *RST to the instrument",
              any(e["text"].strip().endswith("*RST")
                  for e in api.get("/api/log?limit=400")["entries"]),
              "no *RST in the console log")
        state = api.get("/api/state")
        check("reboot leaves the other unit running",
              state["devices"]["B"]["connected"] is True
              and state["devices"]["B"]["output"] is True)
        check("reboot is in the console log",
              any("rebooted" in e["text"]
                  for e in api.get("/api/log?limit=200")["entries"]))
        api.post("/api/devices/A/output", {"on": True})
        m = api.post("/api/measure")
        ra = next(r for r in m["readings"] if r["device"] == "A")
        check("a rebooted unit measures again",
              close(ra["volts"], 0.5) and close(ra["amps"], 0.005),
              f"{ra['volts']} V {ra['amps']} A")
        check("reboot of an unknown card is refused",
              api.status_for("/api/devices/Z/reboot") == 404)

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

        # The count that matters is the *acquire* count: a train programmed with
        # transient count 20 and acquire count 1 answers one reading on this
        # firmware, not 20.  One reading per pulse, each inside its own pulse.
        lp_pp = (api.get("/api/state")["last_pulse"] or {})
        pp_rows = ((lp_pp.get("series") or {}).get("A") or {}).get("rows") or []
        pp_t = sorted(r["t_ms"] for r in pp_rows)
        pp_del = 0.2 + (1.0 - 0.1) / 2.0          # delay + half the slack
        check("a per-pulse train reads one point per pulse",
              len(pp_rows) == 20 and len({r["pulse"] for r in pp_rows}) == 20,
              f"{len(pp_rows)} rows, {len({r['pulse'] for r in pp_rows})} pulses")
        check("per-pulse points are spaced by the period",
              close(pp_t[1] - pp_t[0], 5.0, rel=0.02),
              f"spacing {pp_t[1] - pp_t[0]} ms for a 5 ms period")
        check("a per-pulse point sits inside its pulse",
              close(pp_t[0], pp_del, rel=0.02) and pp_t[0] < 0.2 + 1.0,
              f"first at {pp_t[0]} ms, integration starts at {pp_del} ms")
        check("per-pulse points carry the pulse level",
              all(abs(r["level"] - 0.5) < 1e-9 for r in pp_rows),
              str(sorted({r["level"] for r in pp_rows})))

        # ---- alternating (biphasic) train ---------------------------------
        # One programmed peak cannot alternate, so the train is armed one pulse
        # at a time with the triggered level flipped between arms.  What has to
        # hold: the levels alternate +peak / -peak, the response follows the
        # drive, and nothing is quietly all one polarity.
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 1.0, "period_ms": 5.0, "delay_ms": 0.2,
            "aperture_ms": 0.1, "compliance": 0.02, "count": 4,
            "output_off": True, "read_mode": "per_pulse",
            "alternate": True,
        })
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("alternating train finished", job.get("state") == "done",
              str(job.get("state")))
        alt_rows = (((api.get("/api/state")["last_pulse"] or {}).get("series")
                     or {}).get("A") or {}).get("rows") or []
        check("alternating train read one point per pulse",
              len(alt_rows) == 4, f"{len(alt_rows)} rows")
        alt_levels = [r["level"] for r in sorted(alt_rows, key=lambda r: r["pulse"])]
        check("the drive alternates polarity pulse by pulse",
              [round(v, 6) for v in alt_levels] == [0.5, -0.5, 0.5, -0.5],
              str([round(v, 6) for v in alt_levels]))
        alt_measured = [r["measured"] for r in sorted(alt_rows,
                                                      key=lambda r: r["pulse"])]
        check("the response flips sign with the drive",
              all(alt_measured[i] * alt_measured[i + 1] < 0
                  for i in range(len(alt_measured) - 1)),
              str([round(v, 6) for v in alt_measured]))
        check("an alternating train is logged as one (console)",
              any("alternating polarity" in entry.get("text", "")
                  for entry in api.get("/api/log?limit=300")["entries"]))
        check("alternating + AC read is refused, not silently ignored",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5,
                  "width_ms": 1.0, "period_ms": 5.0, "delay_ms": 0.2,
                  "aperture_ms": 0.1, "compliance": 0.02, "count": 4,
                  "read_mode": "ac", "alternate": True,
              }) == 400)

        # ---- waveform read: one pulse as a time series --------------------
        # The point of the mode: many hard-timed readings inside every pulse,
        # each stamped with where in the pulse it sits, so the response can be
        # plotted against time instead of one number per pulse.
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 1.0, "period_ms": 5.0, "delay_ms": 0.5,
            "aperture_ms": 0.1, "compliance": 0.02, "count": 10,
            "output_off": True, "read_mode": "waveform",
            "window_ms": 2.0, "interval_ms": 0.05,
        })
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("waveform run finished", job.get("state") == "done", str(job.get("state")))
        check("waveform run counts 40 readings per pulse",
              job.get("progress") == 400, f"{job.get('progress')} of {job.get('total')}")
        lpw = (api.get("/api/state")["last_pulse"] or {})
        wrows = ((lpw.get("series") or {}).get("A") or {}).get("rows") or []
        check("waveform run logs every reading", len(wrows) == 400, f"{len(wrows)} rows")
        ts = sorted({round(r["t_ms"], 4) for r in wrows})
        check("waveform readings are stamped inside the pulse window",
              len(ts) == 40 and ts[0] >= 0.0 and ts[-1] < 5.0,
              f"{len(ts)} distinct times, {ts[0]} .. {ts[-1]} ms")
        check("waveform readings step by the sample interval",
              close(ts[1] - ts[0], 0.05, rel=0.05), f"step {ts[1] - ts[0]} ms")
        check("waveform readings carry the pulse number they belong to",
              {r["pulse"] for r in wrows} == set(range(10)),
              str(sorted({r["pulse"] for r in wrows})[:5]))
        check("waveform rows carry the V/I pair, not just the measured value",
              all({"volts", "amps", "ohms", "watts"} <= set(r) for r in wrows[:50]),
              str(sorted(wrows[0])))
        inside = [r for r in wrows
                  if 0.5 <= r["t_ms"] < 1.5 and r["measured"] is not None]
        outside = [r for r in wrows if r["t_ms"] < 0.45]
        check("the response rises inside the pulse and sits at base outside it",
              inside and max(r["measured"] for r in inside) > 0.9 * 0.005
              and all(abs(r["measured"]) < 1e-4 for r in outside),
              f"peak {max(r['measured'] for r in inside):.6g} A inside, "
              f"max {max(abs(r['measured']) for r in outside):.3g} A at base")
        check("the drive level in force is recorded per reading",
              len({round(r["level"], 6) for r in wrows}) == 2
              and max(r["level"] for r in wrows) == 0.5,
              str(sorted({round(r["level"], 6) for r in wrows})))
        wcsv = list(csv.DictReader(io.StringIO(
            api.get("/api/session/export/pulses", raw=True).decode())))
        wlast = [row for row in wcsv if row["run_id"] == lpw.get("run_id")]
        check("pulses.csv carries the sample's place in the pulse",
              wlast and all(k in wlast[0] for k in ("t_ms", "pulse", "sample"))
              and len(wlast) == 400 * len(job.get("devices") or ["A"]),
              f"{len(wlast)} rows for {len(job.get('devices') or [])} cards, "
              f"columns {sorted(wlast[0])[-4:] if wlast else []}")
        # ---- pre / pulse / post measuring windows ---------------------------
        # The burst starts at the trigger, so a *pre-pulse series* is realised by
        # delaying the pulse: the samples run from the trigger to pre, the pulse
        # occupies [pre, pre+width], and the tail runs on for `post`.
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 1.0, "period_ms": 10.0, "delay_ms": 2.5,
            "aperture_ms": 0.1, "compliance": 0.02, "count": 4,
            "output_off": True, "read_mode": "waveform",
            "pre_ms": 2.0, "post_ms": 4.0, "interval_ms": 0.05,
        })
        deadline = time.time() + 30
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        lpw2 = (api.get("/api/state")["last_pulse"] or {})
        sers = (lpw2.get("series") or {}).get("A") or {}
        wins = sers.get("windows") or {}
        wrows = sers.get("rows") or []
        # 2 ms at 50 us across 4 pulses is 160; taking everything from the
        # trigger would be the 2.5 ms delay's 200.
        check("the pre window ends at the edge, not at the trigger",
              wins["pre"]["n"] == 160,
              f"{wins['pre']['n']} readings of a 2 ms window at 50 us, 4 pulses")

        check("Pre does not move the pulse: the delay stays the one typed",
              close(float((lpw2.get("params") or {}).get("delay_ms") or 0), 2.5,
                    rel=1e-9),
              str((lpw2.get("params") or {}).get("delay_ms")))

        check("a waveform run reports its pre, pulse and post windows",
              set(wins) == {"pre", "pulse", "post"},
              str(sorted(wins)))
        check("each window reports the measuring time it covered",
              close(wins["pre"]["ms"], 2.0, rel=1e-3)
              and close(wins["pulse"]["ms"], 1.0, rel=1e-3)
              and close(wins["post"]["ms"], 4.0, rel=1e-3),
              str({k: round(v["ms"], 3) for k, v in wins.items()}))
        check("the pre series sits at the base level and the pulse at the peak",
              close(wins["pre"]["mean"], 0.0, abs_=1e-6)
              and wins["pulse"]["mean"] is not None
              and wins["pulse"]["mean"] > 0.003,
              f"pre {wins['pre']['mean']}, pulse {wins['pulse']['mean']}")
        check("all three windows hold readings, not just the pulse",
              wins["pre"]["n"] > 10 and wins["pulse"]["n"] > 10
              and wins["post"]["n"] > 10,
              f"{wins['pre']['n']}/{wins['pulse']['n']}/{wins['post']['n']}")
        check("the drive label follows the delayed edge",
              any(r["level"] == 0.0 for r in wrows) and
              any(r["level"] == 0.5 for r in wrows),
              str(sorted({r["level"] for r in wrows})))
        check("pre + width + post longer than the period is refused",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
                  "period_ms": 10.0, "delay_ms": 0.5, "aperture_ms": 0.1,
                  "compliance": 0.02, "count": 2, "read_mode": "waveform",
                  "pre_ms": 6.0, "post_ms": 6.0, "interval_ms": 0.05}) == 400)
        check("a pre window the trigger cannot reach is refused, not resized",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
                  "period_ms": 10.0, "delay_ms": 0.5, "aperture_ms": 0.1,
                  "compliance": 0.02, "count": 2, "read_mode": "waveform",
                  "pre_ms": 2.0, "post_ms": 0.0, "interval_ms": 0.05}) == 400)

        check("a sample interval under 20 us is refused",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
                  "period_ms": 5.0, "delay_ms": 0.5, "aperture_ms": 0.1,
                  "compliance": 0.02, "count": 5, "read_mode": "waveform",
                  "window_ms": 2.0, "interval_ms": 0.01}) == 400)
        check("a capture window longer than the period is refused",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
                  "period_ms": 5.0, "delay_ms": 0.5, "aperture_ms": 0.1,
                  "compliance": 0.02, "count": 5, "read_mode": "waveform",
                  "window_ms": 8.0, "interval_ms": 0.05}) == 400)

        # ---- AC read: a square wave at a frequency, two readings a cycle --
        # The instrument has no AC source, so the excitation is the pulse
        # generator's own train and the response is sampled at the centre of
        # each phase.  Nothing here may depend on how fast the host polls: the
        # whole train is one arm, 2 x cycles readings, clocked by the acquire
        # timer at half the period.
        api.post("/api/targets", {"targets": ["A"]})
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 5.0, "period_ms": 10.0, "delay_ms": 0.5,
            "aperture_ms": 1.0, "compliance": 0.02, "count": 20,
            "output_off": True, "read_mode": "ac",
        })
        deadline = time.time() + 30
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("AC run finished", job.get("state") == "done", str(job.get("state")))
        check("AC run counts two readings per cycle",
              job.get("progress") == 40 and job.get("total") == 40,
              f"{job.get('progress')} of {job.get('total')}")
        lac = (api.get("/api/state")["last_pulse"] or {})
        acrows = ((lac.get("series") or {}).get("A") or {}).get("rows") or []
        acsum = ((lac.get("series") or {}).get("A") or {}).get("ac") or {}
        check("AC run logs both phases of every cycle", len(acrows) == 40,
              f"{len(acrows)} rows")
        check("AC readings alternate between the two phases",
              {r["sample"] for r in acrows} == {0, 1}
              and len({r["pulse"] for r in acrows}) == 20,
              f"{len({r['pulse'] for r in acrows})} cycles, "
              f"{sorted({r['sample'] for r in acrows})}")
        actimes = [r["t_ms"] for r in acrows[:6]]
        check("AC readings are half a period apart",
              actimes and close(actimes[1] - actimes[0], 5.0, rel=0.02),
              f"first gaps {[round(t, 3) for t in actimes[:3]]}")
        check("AC summary reports the excitation frequency",
              close(acsum.get("frequency"), 100.0, rel=1e-3),
              str(acsum.get("frequency")))
        check("AC summary reads the drive amplitude", close(acsum.get("v_ac"), 0.25,
                                                           rel=0.02),
              str(acsum.get("v_ac")))
        check("AC summary reads the current amplitude", close(acsum.get("i_ac"),
                                                             2.5e-3, rel=0.02),
              str(acsum.get("i_ac")))
        check("AC summary reports the 100 ohm load at that frequency",
              close(acsum.get("r_ac"), 100.0, rel=0.02), str(acsum.get("r_ac")))
        # The integration time cannot be longer than the phase it measures, and
        # the run narrows it rather than refusing: a 20 ms aperture on a 5 ms
        # phase would straddle both phases and read their average.
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 5.0, "period_ms": 10.0, "delay_ms": 0.5,
            "aperture_ms": 20.0, "compliance": 0.02, "count": 5,
            "output_off": True, "read_mode": "ac",
        })
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        lac2 = (api.get("/api/state")["last_pulse"] or {})
        check("an over-wide aperture is clamped to the phase it measures",
              close((lac2.get("params") or {}).get("ac_aperture_ms"), 5.0,
                    rel=1e-6),
              str((lac2.get("params") or {}).get("ac_aperture_ms")))
        # The acquire timer's floor is 20 us, and an AC read needs two readings
        # per cycle: asking for more frequency than that is refused before
        # anything is armed, not stretched afterwards.
        check("an AC frequency past the acquire timer's floor is refused",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 0.005,
                  "period_ms": 0.01, "delay_ms": 0.005, "aperture_ms": 0.001,
                  "compliance": 0.02, "count": 5, "read_mode": "ac"}) == 400)
        # ...and the *width* floor binds first: :SOUR:PULS:WIDTh? MIN answers 50 us
        # on this firmware, so half a period of a 50 % wave caps the mode at
        # 10 kHz.  Refused at the boundary, not discovered as -222 mid-run.
        check("a square wave past the 50 us width floor is refused",
              api.status_for("/api/jobs/pulse", {
                  "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 0.025,
                  "period_ms": 0.05, "delay_ms": 0.0125, "aperture_ms": 0.01,
                  "compliance": 0.02, "count": 5, "read_mode": "ac"}) == 400)
        # 10 kHz itself is exactly at the floor and must run: 50 us wide, 100 us
        # period, the pulse centred at 25 us, sampled every 50 us.
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5,
            "width_ms": 0.05, "period_ms": 0.1, "delay_ms": 0.025,
            "aperture_ms": 0.025, "compliance": 0.02, "count": 50,
            "output_off": True, "read_mode": "ac",
        })
        deadline = time.time() + 30
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        lk = (api.get("/api/state")["last_pulse"] or {})
        ksum = ((lk.get("series") or {}).get("A") or {}).get("ac") or {}
        krows = ((lk.get("series") or {}).get("A") or {}).get("rows") or []
        # The fake fixture settles with a 150 us time constant, and a 10 kHz
        # phase is 50 us long, so the wave is only 15 % settled at the middle of
        # it: the run reports an *attenuated* amplitude and an apparent R well
        # above the 100 ohm the same card gives at 100 Hz.  That is the physical
        # limit of the mode, not a decode error -- at this frequency the fixture
        # has to settle inside ~25 us or the amplitude is the settling curve.
        check("a 10 kHz square wave runs at the generator's floor",
              job.get("state") == "done" and len(krows) == 100
              and close(ksum.get("frequency"), 10_000.0, rel=1e-3)
              and ksum.get("v_ac") is not None
              and (ksum.get("r_ac") or 0) > 100.0,
              f"{job.get('state')} @ {ksum.get('frequency')} Hz, "
              f"{ksum.get('r_ac')} ohm apparent ({len(krows)} readings)")
        check("a 10 kHz run still samples both phases of every cycle",
              {r["sample"] for r in krows} == {0, 1}
              and len({r["pulse"] for r in krows}) == 50,
              f"{len({r['pulse'] for r in krows})} cycles")
        # ... and the run leaves the trigger model readable again: a leftover
        # acquire count turns every later :READ? into a wait for the whole train.
        check("the AC run leaves the trigger model at one sample per trigger",
              fake_a.acq_coun == 1 and fake_a.trans_coun == 1,
              f"acquire {fake_a.acq_coun}, transient {fake_a.trans_coun}")

        # ---- a unit with an empty reading buffer answers 9.91E+37 --------
        # The sentinel must never reach the CSV or the UI: two sentinels divide
        # to a very ordinary 1 ohm, so it has to be caught at the source.
        import smu_core as _smu
        check("the no-reading sentinel is recognised as no measurement",
              _smu.sane(9.91e37) is None and _smu.sane(0.5) == 0.5
              and _smu.sane(-1.2e-6) == -1.2e-6)
        # A timer-armed burst measures on a fixed range; a level far below it
        # can be answered with the range's own full scale instead of the
        # terminal voltage (a flat -2.000000 V on the 2 V range).  That is the
        # limit answering, not a measurement, and it must not reach a trace.
        check("a range-limit voltage is not mistaken for a reading",
              _smu.pinned_voltage(-2.00003, 2.0, level=1e-4)
              and _smu.pinned_voltage(0.199998, 0.2, level=1e-4)
              and not _smu.pinned_voltage(0.0002, 2.0, level=1e-4)
              and not _smu.pinned_voltage(-0.46, 2.0, level=0.5)
              and not _smu.pinned_voltage(1.9, 2.0, level=1.9)
              and not _smu.pinned_voltage(-2.0, 2.0, level=2.0)
              and not _smu.pinned_voltage(-2.0, None),
              "|V| == the range, and the card's own level cannot be that big")
        # ... and the burst decode does it, so a sample that sat on the limit
        # loses its voltage and keeps the current that was actually measured.
        bare = _smu.B2901B()
        bare.sense_volt_range = 2.0
        bare.source_level = 1e-4
        blanked = bare._blank_pinned([-2.00003, 0.00021, -1.9999])
        check("a burst's range-limit voltage is blanked, its current kept",
              blanked[0] != blanked[0] and blanked[1] == 0.00021
              and blanked[2] != blanked[2] and bare.pinned_samples == 2,
              str(blanked))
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

        # channel sweep: the gate is a bias, the measuring card walks its own
        # level -- the I-V sweep tab's output curve with a gate bias on the DUT
        api.post("/api/jobs/gate", {
            "gate": "A", "chan": "B", "mode": "sweep", "sweep_target": "channel",
            "source": "VOLT", "base": 1.0, "start": 0.0, "stop": 1.0,
            "points": 5, "dwell_ms": 5.0, "compliance": 0.05,
            "chan_source": "VOLT", "chan_level": 0.0, "chan_compliance": 0.05,
            "count": 1, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        chan_run = api.get("/api/state")["last_gate"] or {}
        crows = ((chan_run.get("series") or {}).get("channel") or {}).get("rows") or []
        check("channel sweep finishes with one point per step",
              job.get("state") == "done" and len(crows) == 5,
              f"{job.get('state')} rows={len(crows)}")
        check("channel sweep walks the measuring card, not the gate",
              [round(r.get("x", -1), 6) for r in crows] == [0.0, 0.25, 0.5, 0.75, 1.0]
              and all(close(r.get("drive"), 1.0) for r in crows),
              f"x={[r.get('x') for r in crows]} "
              f"gate={[r.get('drive') for r in crows]}")
        check("channel sweep reads the channel at each level it applied",
              all(close(r.get("measured"), r.get("x", -1) / 200.0) for r in crows),
              str([r.get("measured") for r in crows]))
        check("channel sweep is reported as such to the UI",
              chan_run.get("sweep_target") == "channel"
              and (chan_run.get("params") or {}).get("sweep_target") == "channel",
              str(chan_run.get("sweep_target")))
        check("a channel sweep refuses a continuous readback",
              api.status_for("/api/jobs/gate", {
                  "gate": "A", "chan": "B", "mode": "sweep",
                  "sweep_target": "channel", "read_mode": "continuous",
                  "source": "VOLT", "base": 1.0, "start": 0.0, "stop": 1.0,
                  "points": 5, "chan_source": "VOLT", "chan_level": 0.0,
                  "count": 1, "output_off": True, "wire": "2W",
              }) == 400, "expected 400")
        check("an unknown sweep target is refused",
              api.status_for("/api/jobs/gate", {
                  "gate": "A", "chan": "B", "mode": "sweep",
                  "sweep_target": "drain", "source": "VOLT", "base": 1.0,
                  "start": 0.0, "stop": 1.0, "points": 5,
                  "chan_source": "VOLT", "chan_level": 0.0,
                  "count": 1, "output_off": True, "wire": "2W",
              }) == 400, "expected 400")

        # ---- a gate run hands the source/measure card back -----------------
        # The run borrows both cards and programs them with its own channel
        # setting.  When it ends they must be back on the setting the
        # Source/Measure tab applied, or the next single measurement reads the
        # gate tab's function, level and limit while the panel still shows its
        # own -- one measurement type overriding another.
        api.post("/api/configure", {"device": "B", "source": "CURR",
                                    "level": 0.5e-3, "compliance": 2.0,
                                    "auto_range": True})
        api.post("/api/configure", {"device": "A", "source": "VOLT",
                                    "level": 0.3, "compliance": 0.02,
                                    "auto_range": True})
        api.post("/api/jobs/gate", {
            "gate": "A", "chan": "B", "mode": "pulse", "source": "VOLT",
            "base": 0.0, "peak": 1.0, "width_ms": 2.0, "period_ms": 10.0,
            "delay_ms": 0.5, "aperture_ms": 0.2, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.9, "chan_compliance": 0.02,
            "count": 3, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 15
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        check("gate run hands the channel card back to source/measure",
              job.get("state") == "done"
              and api.mocks["B"].src_func == "CURR"
              and close(api.mocks["B"].level, 0.5e-3)
              and close(api.mocks["B"].compliance, 2.0),
              f"{api.mocks['B'].src_func} {api.mocks['B'].level} "
              f"limit {api.mocks['B'].compliance}")
        check("gate run hands the gate card back to source/measure",
              api.mocks["A"].src_func == "VOLT"
              and close(api.mocks["A"].level, 0.3)
              and close(api.mocks["A"].compliance, 0.02),
              f"{api.mocks['A'].src_func} {api.mocks['A'].level} "
              f"limit {api.mocks['A'].compliance}")
        api.post("/api/devices/B/output", {"on": True})
        own_b = api.post("/api/measure")["readings"][0]
        check("the next single measurement uses its own source, not the gate's",
              close(own_b["amps"], 0.5e-3) and close(own_b["volts"], 0.1, rel=5e-3),
              f"{own_b['volts']} V / {own_b['amps']} A")
        api.post("/api/devices/B/output", {"on": False})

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
        # The two elements have to come out of one answer the right way round:
        # volts is the level the card is holding, amps is the current it draws,
        # so R is the load.  Fetched by element name, this firmware can hand
        # back the first element for either name, and a current read as a
        # voltage is a pair no magnitude check can catch.
        check("continuous rows split volts from amps",
              all(close(r.get("volts"), 0.5, abs_=0.1) for r in crows)
              and all(close(r.get("ohms"), 200.0, abs_=40.0) for r in crows),
              f"V {[r.get('volts') for r in crows[:3]]} "
              f"R {[r.get('ohms') for r in crows[:3]]}")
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

        # ---- a square-wave AC drive on the measuring card ------------------
        # The channel runs its own instrument-clocked square wave while the gate
        # holds one bias, so the answer is an amplitude and a V/I ratio at the
        # excitation frequency *at a known gate level* -- the reason the sine
        # could not do it: stepping a sine needs the host, and a couple of hertz
        # is its ceiling.
        ac_dc = {
            "chan": "A", "gate": "B", "mode": "dc", "read_mode": "gated",
            "source": "VOLT", "base": 1.0, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "chan_ac": True, "chan_ac_amplitude": 0.2,
            "chan_ac_frequency": 100.0, "chan_ac_mode": "pulse",
            "count": 10, "output_off": True,
        }
        api.post("/api/jobs/gate", dict(ac_dc))
        deadline = time.time() + 30
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        gac = api.get("/api/state")["last_gate"] or {}
        acsum = ((gac.get("series") or {}).get("channel") or {}).get("ac") or {}
        acrows = ((gac.get("series") or {}).get("channel") or {}).get("rows") or []
        check("3-gate AC: the run finishes at the gate bias",
              job.get("state") == "done" and job.get("progress") == 20,
              f"{job.get('state')} {job.get('progress')}/{job.get('total')}")
        check("3-gate AC: two readings per cycle on the measuring card",
              len(acrows) == 20, f"{len(acrows)} rows")
        check("3-gate AC: the gate held its bias while the channel pulsed",
              all(close(r["drive"], 1.0) for r in acrows)
              and all(close(r["x"], r["t"]) for r in acrows),
              f"drive {acrows[0]['drive'] if acrows else '-'}, "
              f"x {acrows[0]['x'] if acrows else '-'}")
        check("3-gate AC: amplitude and R at the excitation frequency",
              close(acsum.get("frequency"), 100.0, rel=1e-3)
              and close(acsum.get("v_ac"), 0.2, rel=0.02)
              and close(acsum.get("i_ac"), 2e-3, rel=0.02)
              and close(acsum.get("r_ac"), 100.0, rel=0.02),
              f"{acsum.get('frequency')} Hz, V {acsum.get('v_ac')}, "
              f"I {acsum.get('i_ac')}, R {acsum.get('r_ac')}")
        # ... and the same wave per gate step: R at the excitation frequency as a
        # function of gate bias, which is the AC version of the transfer curve.
        api.post("/api/jobs/gate", {
            **ac_dc, "mode": "sweep", "sweep_target": "gate",
            "start": 0.0, "stop": 2.0, "points": 3, "dwell_ms": 5.0,
            "chan_ac_frequency": 50.0, "chan_ac_cycles": 5, "count": 3,
        })
        deadline = time.time() + 40
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        gsw = api.get("/api/state")["last_gate"] or {}
        blocks = (((gsw.get("series") or {}).get("channel") or {})
                  .get("ac") or {}).get("blocks") or []
        swrows = ((gsw.get("series") or {}).get("channel") or {}).get("rows") or []
        check("3-gate AC: a gate sweep takes one block per step",
              job.get("state") == "done" and len(blocks) == 3
              and [round(b.get("gate") or 0, 3) for b in blocks] == [0.0, 1.0, 2.0],
              str([b.get("gate") for b in blocks]))
        check("3-gate AC: every gate step reports its own R at that frequency",
              all(close(b.get("r_ac"), 100.0, rel=0.02) for b in blocks)
              and len(swrows) == 30,
              f"{[round(b.get('r_ac') or 0, 2) for b in blocks]}, {len(swrows)} rows")
        # A continuous pulse run has to publish the whole window, not the part
        # that happened to be fetched before the loop's deadline: the response
        # trace stopped short of the drive strip (43 points of a 50 ms window),
        # which reads as the pulse being squashed against a drive that keeps
        # going.  One final fetch after the loop, clamped to the window.
        api.post("/api/jobs/gate", {
            "gate": "B", "chan": "A", "mode": "pulse", "read_mode": "continuous",
            "read_interval_ms": 1.0, "span_ms": 50.0,
            "source": "VOLT", "base": 0.0, "peak": 1.0, "width_ms": 2.0,
            "period_ms": 10.0, "delay_ms": 0.5, "aperture_ms": 0.2,
            "compliance": 0.02, "chan_source": "VOLT", "chan_level": 0.5,
            "chan_compliance": 0.02, "count": 5, "output_off": True,
            # the AC tests earlier in the suite leave a drive on card A
            "chan_ac": False,
        })
        deadline = time.time() + 30
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        gtail = api.get("/api/state")["last_gate"] or {}
        trows = ((gtail.get("series") or {}).get("channel") or {}).get("rows") or []
        check("a continuous pulse run publishes the whole window",
              job.get("state") == "done" and len(trows) == 50,
              f"{len(trows)} rows of a 50 ms window at 1 ms")
        check("the trace ends where the drive does, not one sample past it",
              trows and trows[-1].get("t") is not None
              and 0.048 <= trows[-1]["t"] < 0.050,
              f"last t {trows[-1].get('t') if trows else '-'} s")

        # A span shorter than one gate period used to round to a single pulse --
        # the configured train was silently replaced, which reads as the pulse
        # being rescaled.  It is refused by name now.
        check("a span shorter than one gate period is refused",
              api.status_for("/api/jobs/gate", {
                  "gate": "B", "chan": "A", "mode": "pulse",
                  "read_mode": "continuous", "read_interval_ms": 1.0,
                  "span_ms": 1.0, "source": "VOLT", "base": 0.0, "peak": 1.0,
                  "width_ms": 2.0, "period_ms": 10.0, "delay_ms": 0.5,
                  "aperture_ms": 0.2, "compliance": 0.02,
                  "chan_source": "VOLT", "chan_level": 0.5,
                  "chan_compliance": 0.02, "count": 50, "output_off": True,
                  "chan_ac": False}) == 400)

        # ---- pre / pulse / post windows on the 3-gate trace ----------------
        # Three windows need a trace; the gated read is one integrated point per
        # pulse.  With Continuous the app cuts the trace at the pulse phase, so
        # each cycle reports its baseline, its response and its recovery.
        api.post("/api/jobs/gate", {
            "gate": "B", "chan": "A", "mode": "pulse", "read_mode": "continuous",
            "read_interval_ms": 0.05, "span_ms": 0.0,
            "source": "VOLT", "base": 0.0, "peak": 1.0,
            "width_ms": 2.0, "period_ms": 10.0, "delay_ms": 3.0,
            "aperture_ms": 0.2, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "count": 3, "pre_ms": 2.0, "post_ms": 4.0, "output_off": True,
            "chan_ac": False,
        })
        deadline = time.time() + 40
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        gw = (((api.get("/api/state")["last_gate"] or {}).get("series") or {})
              .get("channel") or {})
        win = gw.get("windows") or {}
        grow = gw.get("rows") or []
        check("Pre does not move the pulse in 3-gate either",
              close(float(((api.get("/api/state")["last_gate"] or {})
                           .get("params") or {}).get("delay_ms") or 0), 3.0,
                    rel=1e-9),
              str(((api.get("/api/state")["last_gate"] or {})
                   .get("params") or {}).get("delay_ms")))

        check("a 3-gate trace is cut into pre, pulse and post windows",
              set(win) == {"pre", "pulse", "post"} and bool(grow),
              f"{sorted(win)} over {len(grow)} rows")
        # 2 / 2 / 4 ms at a 50 us read interval across 3 pulses
        # pre and post are measured once, outside the train: 2 ms of baseline
        # before the first pulse, 4 ms of recovery after the last one, and the
        # three pulses' high phases in between -- not per cycle.
        check("the windows hold the samples the train's ends say they should",
              win["pre"]["n"] == 40 and win["pulse"]["n"] == 120
              and win["post"]["n"] == 80,
              f"{win['pre']['n']}/{win['pulse']['n']}/{win['post']['n']}")
        check("each 3-gate window reports its measuring time",
              close(win["pre"]["ms"], 2.0) and close(win["pulse"]["ms"], 6.0)
              and close(win["post"]["ms"], 4.0),
              str({k: round(v["ms"], 3) for k, v in win.items()}))
        check("the run is pre + the whole train + post",
              close(max(r["t"] for r in grow), 0.002 + 0.030 + 0.004, abs_=2e-3),
              f"last sample at {max(r['t'] for r in grow):.4f} s of 36 ms")

        head = [r for r in grow if r["t"] < 0.002]
        tail = [r for r in grow if r["t"] >= 0.002 + 0.030]
        check("the pre window is before the first pulse, at base level",
              head and all(r["drive"] == 0.0 for r in head),
              f"{sum(1 for r in head if r['drive'] == 0.0)}/{len(head)} at base")
        check("the post window is after the last pulse, at base level",
              tail and all(r["drive"] == 0.0 for r in tail),
              f"{sum(1 for r in tail if r['drive'] == 0.0)}/{len(tail)} at base")

        # Refusals: the shape of the request is what decides, not a guess.
        base_gate = {"gate": "B", "chan": "A", "mode": "pulse",
                     "source": "VOLT", "base": 0.0, "peak": 1.0,
                     "width_ms": 2.0, "period_ms": 10.0, "delay_ms": 3.0,
                     "aperture_ms": 0.2, "compliance": 0.02,
                     "chan_source": "VOLT", "chan_level": 0.5,
                     "chan_compliance": 0.02, "count": 3, "output_off": True,
                     "chan_ac": False, "pre_ms": 2.0, "post_ms": 4.0}
        check("windows on a gated read are refused, naming the trace",
              api.status_for("/api/jobs/gate", dict(base_gate, read_mode="gated",
                                                   read_interval_ms=0.05)) == 400)
        check("a pre window longer than the period is accepted -- it is baseline",
              api.status_for("/api/jobs/gate", dict(base_gate, read_mode="continuous",
                                                   read_interval_ms=0.05,
                                                   pre_ms=9.5)) == 200)
        deadline = time.time() + 30
        while time.time() < deadline:
            if api.get("/api/state")["job"].get("state") != "running":
                break
            time.sleep(0.05)
        check("a read interval too coarse for the window is refused",
              api.status_for("/api/jobs/gate", dict(base_gate, read_mode="continuous",
                                                   read_interval_ms=2.0)) == 400)
        check("a window on a run with no pulse edge is refused",
              api.status_for("/api/jobs/gate", dict(base_gate, mode="dc",
                                                   read_mode="gated",
                                                   read_interval_ms=20.0)) == 400)

        # A gate *pulse train* can carry the square wave -- when enough of its
        # cycles fit inside each gate phase.  Then the readings split by the gate
        # level they landed in, which is R at the excitation frequency during the
        # pulse and between pulses, from one run.
        api.post("/api/jobs/gate", {
            **ac_dc, "mode": "pulse", "base": 0.0, "peak": 1.0,
            "period_ms": 100.0, "width_ms": 50.0, "delay_ms": 5.0,
            "aperture_ms": 2.0, "count": 4, "chan_ac_frequency": 200.0,
        })
        deadline = time.time() + 60
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        gpt = api.get("/api/state")["last_gate"] or {}
        ptsum = (((gpt.get("series") or {}).get("channel") or {})
                 .get("ac") or {})
        ptrows = ((gpt.get("series") or {}).get("channel") or {}).get("rows") or []
        check("3-gate AC: a gate pulse train carries the wave too",
              job.get("state") == "done" and len(ptrows) > 100,
              f"{job.get('state')} {job.get('progress')}/{job.get('total')}")
        check("3-gate AC: readings are split by the gate level they landed in",
              sorted(round(b.get("gate") or 0, 3) for b in ptsum.get("blocks") or [])
              == [0.0, 1.0]
              and sorted({round(r["drive"], 3) for r in ptrows}) == [0.0, 1.0],
              str([b.get("gate") for b in ptsum.get("blocks") or []]))
        check("3-gate AC: each gate phase gets its own amplitude and R",
              all(close(b.get("r_ac"), 100.0, rel=0.02)
                  for b in ptsum.get("blocks") or []),
              str([round(b.get("r_ac") or 0, 2) for b in ptsum.get("blocks") or []]))
        # ... and a frequency too low for the gate phase is refused with the
        # number that would work, because a cycle straddling an edge measures two
        # gate levels at once.
        check("3-gate AC: too few cycles per gate phase is refused",
              api.status_for("/api/jobs/gate", {
                  **ac_dc, "mode": "pulse", "base": 0.0, "peak": 1.0,
                  "period_ms": 100.0, "width_ms": 50.0,
                  "count": 2, "chan_ac_frequency": 10.0}) == 400)
        for name, patch_ in (
            ("a channel sweep", {"mode": "sweep", "sweep_target": "channel",
                                 "start": 0.0, "stop": 1.0, "points": 2}),
            ("a frequency past the width floor", {"chan_ac_frequency": 20000.0}),
        ):
            check(f"3-gate AC: {name} is refused",
                  api.status_for("/api/jobs/gate", {**ac_dc, **patch_}) == 400,
                  name)
        # Continuous readback + the wave is the *trace* of the wave: the channel
        # card's own train is the acquisition, read out at the read interval, so
        # it is many points per cycle instead of the two a gated read takes.
        api.post("/api/jobs/gate", {
            **ac_dc, "mode": "dc", "read_mode": "continuous",
            "read_interval_ms": 1.0, "span_ms": 100.0, "chan_ac_frequency": 100.0,
        })
        deadline = time.time() + 40
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        gtr = api.get("/api/state")["last_gate"] or {}
        trrows = ((gtr.get("series") or {}).get("channel") or {}).get("rows") or []
        check("3-gate AC: continuous readback traces the wave",
              job.get("state") == "done" and len(trrows) > 50,
              f"{job.get('state')} {len(trrows)} rows")
        gaps = [round(trrows[i + 1]["t"] - trrows[i]["t"], 6)
                for i in range(min(8, len(trrows) - 1))]
        check("3-gate AC: the trace is sampled at the read interval",
              gaps and all(close(g, 0.001, rel=0.05) for g in gaps), str(gaps))
        levels = sorted({round(r["measured"], 5) for r in trrows})
        check("3-gate AC: the trace carries both halves of the wave",
              any(v > 0.006 for v in levels) and any(v < 0.004 for v in levels),
              str(levels[:6]))
        check("3-gate AC: a trace interval that cannot resolve the cycle is refused",
              api.status_for("/api/jobs/gate", {
                  **ac_dc, "mode": "dc", "read_mode": "continuous",
                  "read_interval_ms": 100.0, "span_ms": 100.0}) == 400)
        # The sine keeps its own rule: one point at a time, constant gate.
        check("3-gate AC: a sine on a swept gate is still refused",
              api.status_for("/api/jobs/gate", {
                  **ac_dc, "mode": "sweep", "sweep_target": "gate",
                  "start": 0.0, "stop": 1.0, "points": 2,
                  "chan_ac_mode": "sine"}) == 400)
        # A run makes its AC setting the card's bench setting, so put it back:
        # every later run that does not name chan_ac would otherwise inherit a
        # sine on the measuring card and be refused (or step it under a stream).
        api.post("/api/ac", {"device": "A", "enabled": False, "amplitude": 0.0})
        check("3-gate AC: the bench AC setting is off again afterwards",
              not (api.get("/api/state")["settings"]["ac"]["A"]["enabled"]),
              str(api.get("/api/state")["settings"]["ac"]["A"]))

        # ---- the record says what was applied, not just what came back ----
        # Each path programs the source itself, so each file has to carry the
        # function, the level in force and the compliance limit: the level on
        # the sourced quantity, the limit on the other one.
        before_s = len(session_csv(api, "sweeps"))
        run_sweep({**base_sweep, "start": 0.2, "stop": 0.6, "points": 3})
        sw = session_csv(api, "sweeps")[before_s:]
        check("sweeps.csv carries the input pair on every point",
              bool(sw) and all(pair_ok(r["source_value"], r["src_func"], 0.02,
                                       r["v_set"], r["i_set"]) for r in sw),
              str({k: sw[0][k] for k in ("source_value", "src_func", "v_set",
                                         "i_set")}) if sw else "no rows")

        before_p = len(session_csv(api, "pulses"))
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
            "period_ms": 5.0, "delay_ms": 0.2, "aperture_ms": 0.1,
            "compliance": 0.02, "count": 4, "output_off": True,
        })
        deadline = time.time() + 20
        while (time.time() < deadline
               and api.get("/api/state")["job"].get("state") == "running"):
            time.sleep(0.05)
        pl = session_csv(api, "pulses")[before_p:]
        check("pulses.csv carries the input pair on every sample",
              bool(pl) and all(pair_ok(r["source_value"], r["src_func"], 0.02,
                                       r["v_set"], r["i_set"]) for r in pl),
              str({k: pl[0][k] for k in ("source_value", "src_func", "v_set",
                                         "i_set")}) if pl else "no rows")

        # A waveform read is where the input really is a time series: the level
        # in force moves inside one measurement, so the row has to carry the
        # level of the phase it landed in -- peak inside the pulse, base after it.
        before_w = len(session_csv(api, "pulses"))
        api.post("/api/jobs/pulse", {
            "source": "VOLT", "base": 0.0, "peak": 0.5, "width_ms": 1.0,
            "period_ms": 5.0, "delay_ms": 0.2, "aperture_ms": 0.05,
            "compliance": 0.02, "count": 2, "read_mode": "waveform",
            "interval_ms": 0.5, "window_ms": 2.0, "output_off": True,
        })
        deadline = time.time() + 20
        while (time.time() < deadline
               and api.get("/api/state")["job"].get("state") == "running"):
            time.sleep(0.05)
        pw = session_csv(api, "pulses")[before_w:]
        wlev = {round(num(r["source_value"]), 6) for r in pw}
        check("a waveform read records the level in force at each sample",
              wlev == {0.0, 0.5} and all(
                  pair_ok(r["source_value"], r["src_func"], 0.02,
                          r["v_set"], r["i_set"]) for r in pw),
              f"levels {sorted(wlev)} over {len(pw)} rows")

        gate_rows = [r for r in gate_csv(api) if r.get("chan_v_set") not in (None, "")]

        def chan_ok(r: dict) -> bool:
            """The measuring card's pair: a level in force, its limit alongside.

            The level itself is the sweep point or the constant bias, so it is
            only required to be there; the limit column is the checkable half.
            """
            func = r["chan_source"]
            level_col = "chan_v_set" if func == "VOLT" else "chan_i_set"
            return (num(r[level_col]) is not None
                    and limit_ok(func, r["chan_compliance"],
                                 r["chan_v_set"], r["chan_i_set"]))

        check("gates.csv carries both cards' input pairs",
              bool(gate_rows) and all(
                  pair_ok(r["gate_level"], r["gate_source"],
                          r["gate_compliance"], r["gate_v_set"], r["gate_i_set"])
                  and chan_ok(r)
                  for r in gate_rows),
              str({k: gate_rows[0][k] for k in ("chan_v_set", "chan_i_set",
                                                "gate_v_set", "gate_i_set")})
              if gate_rows else "no rows")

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

        # ---- filtering: the instrument's controls, and the app's --------------
        # The digital filter is pure arithmetic, so it is checked directly first
        # (a noisy mock is the only other way to see it, and that is checked
        # below).
        flt = backend.ReadingFilter()
        flt.configure("moving", 3)
        moving = [flt.apply(v, None)[0] for v in (1.0, 2.0, 3.0, 4.0)]
        check("moving average averages the last N samples",
              [round(v, 6) for v in moving] == [1.0, 1.5, 2.0, 3.0], str(moving))
        flt.configure("median", 3)
        median = [flt.apply(v, None)[0] for v in (1.0, 10.0, 2.0, 2.1)]
        check("median throws a single spike away",
              [round(v, 6) for v in median] == [1.0, 5.5, 2.0, 2.1], str(median))
        flt.configure("ema", 3)
        ema = [flt.apply(v, None)[0] for v in (0.0, 10.0, 10.0)]
        # alpha = 2/(3+1) = 0.5: 0 -> 5 -> 7.5
        check("ema weights the newest sample by 2/(N+1)",
              [round(v, 6) for v in ema] == [0.0, 5.0, 7.5], str(ema))
        flt.reset()
        check("clearing the filter forgets its history",
              flt.apply(3.0, None)[0] == 3.0, str(flt.apply(3.0, None)))
        flt.configure("none", 5)
        check("filter off passes every sample through untouched",
              flt.apply(0.1234567, 0.00012) == (0.1234567, 0.00012))

        got = api.get("/api/filters")
        check("filter settings are reported to the UI",
              got["hardware"]["aperture_s"] == 0.0
              and got["hardware"]["zero_cancel"] is False
              and got["software"]["mode"] == "none"
              and set(got["applied"]) == {"A", "B"}, str(got)[:140])
        bad_mode = api.status_for("/api/filters", {"software": {"mode": "fourier"}})
        check("an unknown filter mode is refused", bad_mode == 400, str(bad_mode))

        # A noisy bench: the mock can carry a deterministic ripple and a DC
        # offset, which is what the two filter blocks exist to deal with.
        port_noisy = free_port()
        noisy = mock_b2901b.serve(port_noisy, verbose=False, load_ohms=100.0,
                                  idn="Keysight Technologies,B2901B,MYNOISY00,5.0.2029.1911",
                                  noise=0.05, offset_v=0.002)
        threading.Thread(target=noisy.serve_forever, daemon=True).start()
        api.mocks["A"] = noisy.fake  # type: ignore[assignment]
        api.post("/api/devices/A/connect", {"address": "127.0.0.1",
                                            "port": port_noisy,
                                            "timeout_ms": 5000})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.1,
                                    "compliance": 0.01, "auto_range": True})
        api.post("/api/devices/A/output", {"on": True})

        def spot_volts(times: int = 6) -> list[float]:
            out = []
            for _ in range(times):
                m = api.post("/api/measure")
                row = next(r for r in m["readings"] if r["device"] == "A")
                out.append(row["volts"])
            return out

        api.post("/api/filters", {"software": {"mode": "none"}, "hardware": {}})
        raw_volts = spot_volts()
        check("with no filter the raw scatter is visible",
              max(raw_volts) - min(raw_volts) > 0.002, str(raw_volts))
        check("auto zero off leaves the front-end offset in the reading",
              abs(sum(raw_volts) / len(raw_volts) - 0.102) < 0.004,
              f"mean {sum(raw_volts) / len(raw_volts):.5f} V")

        # ---- mains rejection: the window is the filter ----------------------
        # The fake carries a 50 Hz pickup and integrates it over the aperture,
        # which is exactly what makes a whole-cycle window reject it -- a fake
        # without one certifies a mains filter that does nothing.
        port_mains = free_port()
        mains_fake = mock_b2901b.serve(
            port_mains, verbose=False, load_ohms=100.0,
            idn="Keysight Technologies,B2901B,MYMAINS00,5.0.2029.1911",
            mains_amp=0.01, mains_hz=50.0)
        threading.Thread(target=mains_fake.serve_forever, daemon=True).start()
        api.mocks["A"] = mains_fake.fake  # type: ignore[assignment]
        api.post("/api/devices/A/connect", {"address": "127.0.0.1",
                                            "port": port_mains,
                                            "timeout_ms": 5000})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.1,
                                    "compliance": 0.01, "auto_range": True})
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/filters", {"software": {"mode": "none"},
                                 "hardware": {"aperture_s": 0.0,
                                              "mains_cycles": 0,
                                              "zero_cancel": False}})
        pickup = spot_volts(8)
        api.post("/api/filters", {"hardware": {"mains_hz": 50, "mains_cycles": 1}})
        quiet = spot_volts(8)
        state_m = api.get("/api/state")
        check("mains rejection reports the window it resolves to",
              state_m["filters"]["mains"]["on"]
              and close(state_m["filters"]["mains"]["aperture_s"], 0.02),
              str(state_m["filters"]["mains"]))
        check("the instrument is integrating over one 50 Hz cycle",
              close(num(api.post("/api/devices/A/scpi",
                                 {"command": ":SENS:CURR:APER?"})["response"]),
                    0.02, rel=1e-3),
              api.post("/api/devices/A/scpi",
                       {"command": ":SENS:CURR:APER?"})["response"])
        check("a whole mains cycle takes the 50 Hz pickup out of the reading",
              (max(quiet) - min(quiet)) < (max(pickup) - min(pickup)) / 5.0,
              f"{max(pickup) - min(pickup):.5f} -> "
              f"{max(quiet) - min(quiet):.5f} V p-p")
        # Two cycles also nulls it (every harmonic of the line does), and half a
        # cycle does not -- the window has to be a whole period.
        api.post("/api/filters", {"hardware": {"mains_cycles": 2}})
        two = spot_volts(6)
        check("two mains cycles reject it as well",
              (max(two) - min(two)) < (max(pickup) - min(pickup)) / 5.0,
              f"{max(two) - min(two):.5f} V p-p")
        api.post("/api/filters", {"hardware": {"aperture_s": 0.01,
                                               "mains_cycles": 0}})
        half = spot_volts(6)
        check("half a cycle leaves most of the pickup behind",
              (max(half) - min(half)) > (max(pickup) - min(pickup)) / 4.0,
              f"{max(half) - min(half):.5f} V p-p")
        api.post("/api/filters", {"hardware": {"mains_hz": 60, "mains_cycles": 1}})
        sixty = api.get("/api/state")["filters"]["mains"]
        check("the 60 Hz position sets a 16.67 ms window",
              close(sixty["aperture_s"], 1.0 / 60.0, rel=1e-3),
              str(sixty))
        api.post("/api/filters", {"hardware": {"aperture_s": 0.0,
                                               "mains_hz": 50,
                                               "mains_cycles": 0}})
        # Hand card A back to the noisy unit the rest of this section measures on.
        api.post("/api/devices/A/connect", {"address": "127.0.0.1",
                                            "port": port_noisy,
                                            "timeout_ms": 5000})
        api.mocks["A"] = noisy.fake  # type: ignore[assignment]
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.1,
                                    "compliance": 0.01, "auto_range": True})
        api.post("/api/devices/A/output", {"on": True})

        api.post("/api/filters", {"software": {"mode": "moving", "window": 5}})
        smooth = spot_volts()
        check("the digital moving average tightens the scatter",
              max(smooth) - min(smooth) < (max(raw_volts) - min(raw_volts)),
              f"raw {max(raw_volts) - min(raw_volts):.5f} -> "
              f"filtered {max(smooth) - min(smooth):.5f} V")

        # The file keeps what the instrument answered, while the screen shows
        # what the filter made of it: rebuild the published numbers from the
        # logged raw ones and they have to be the same moving average.  This is
        # the whole point of writing raw -- a session re-analysed without the app
        # must not come out different from the session that recorded it.
        api.post("/api/filters/reset")
        api.get("/api/session/export/measurements", raw=True)   # flush the queue
        before = len(session_csv(api, "measurements"))
        shown: list[float] = []
        for _ in range(6):
            m = api.post("/api/measure")
            shown.append(next(r for r in m["readings"] if r["device"] == "A")["volts"])
        api.get("/api/session/export/measurements", raw=True)   # flush these too
        new_rows = [r for r in session_csv(api, "measurements")[before:]
                    if r["device"] == "A"]
        logged = [num(r["volts"]) for r in new_rows]
        check("measurements.csv keeps one row per sample while a filter is on",
              len(logged) == len(shown), f"{len(logged)} rows vs {len(shown)} samples")
        pairs = [(r, s) for r, s in zip(logged, shown)
                 if r is not None and s is not None]
        check("the CSV keeps the instrument's raw answer, not the filtered one",
              pairs and any(abs(r - s) > 1e-9 for r, s in pairs),
              f"raw {[round(r, 5) for r in logged[:3]]} vs "
              f"shown {[round(s, 5) for s in shown[:3]]}")
        expected = [sum(v for v in logged[max(0, i - 4):i + 1])
                    / len(logged[max(0, i - 4):i + 1])
                    for i in range(len(logged)) if logged[i] is not None]
        check("what was published is the moving average of the logged raw rows",
              len(expected) == len(pairs)
              and all(abs(e - s) <= 1e-9 * max(1.0, abs(s))
                      for e, (_, s) in zip(expected, pairs)),
              f"{[round(e, 6) for e in expected[:4]]} vs "
              f"{[round(s, 6) for _, s in pairs[:4]]}")
        check("every measurements.csv row carries the input pair it was taken under",
              new_rows and all(r.get("src_func") == "VOLT"
                               and close(num(r.get("v_set")), 0.1)
                               and close(num(r.get("i_set")), 0.01)
                               for r in new_rows),
              str({k: new_rows[0].get(k) for k in ("src_func", "v_set", "i_set")})
              if new_rows else "no rows")
        check("the hardware filter reached the instrument",
              noisy.fake.aper is not None and noisy.fake.out_filter is False,
              str(noisy.fake.filter_report()))

        api.post("/api/filters", {"hardware": {"aperture_s": 20e-3,
                                               "output_filter": True,
                                               "output_filter_hz": 500.0}})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.1,
                                    "compliance": 0.01})
        # Zero cancel is a *captured* offset on this model (CALCulate2:NULL), not
        # a continuous auto-zero: the app must never send :SYSTem:AZERo, which a
        # B2900 answers with -113 and which then fails every later measurement.
        # (The digital filter off first: a moving average would carry the
        # pre-capture values into the check and blur what is being measured.)
        api.post("/api/filters", {"software": {"mode": "none"}})
        api.post("/api/filters/zero")
        zeroed = spot_volts()
        check("capture zero takes the offset out of the readings",
              abs(sum(zeroed) / len(zeroed)) < 0.004,
              f"mean {sum(zeroed) / len(zeroed):.5f} V after the capture")
        check("zero cancel reaches the instrument as the null function",
              noisy.fake.null_on and close(noisy.fake.null_offset, 0.102, rel=0.05),
              str(noisy.fake.filter_report()))
        check("aperture and output filter are on the instrument",
              close(noisy.fake.aper, 20e-3)
              and noisy.fake.out_filter
              and close(noisy.fake.out_filter_hz, 500.0),
              str(noisy.fake.filter_report()))
        check("no -113 is left in the queue for the next measurement",
              not noisy.fake.errors, str(noisy.fake.errors))

        # A 3-gate run is not a special case for the digital filter: its channel
        # samples go through the same per-card filter before R and the CSV row
        # are derived.  Checked on the noisy card as the measuring side, so the
        # only difference between the two runs is the filter setting -- and each
        # run clears the history on its way in, so the second run's trace is not
        # carried over from the first.
        def run_gate_job(params: dict) -> dict:
            """Start a 3-gate job and wait for it, returning the finished run."""
            api.post("/api/jobs/gate", params)
            until = time.time() + 25
            while time.time() < until:
                if api.get("/api/state")["job"].get("state") != "running":
                    break
                time.sleep(0.05)
            return api.get("/api/state")["last_gate"] or {}

        def gate_channel_volts() -> list[float]:
            run = run_gate_job({
                "gate": "B", "chan": "A", "mode": "dc", "source": "VOLT",
                "base": 0.5, "compliance": 0.02,
                "chan_source": "VOLT", "chan_level": 0.1, "chan_compliance": 0.01,
                "count": 8, "interval_ms": 20.0, "output_off": True, "wire": "2W",
            })
            rows = ((run.get("series") or {}).get("channel") or {}).get("rows") or []
            return [r["volts"] for r in rows if r.get("volts") is not None]

        api.post("/api/filters", {"software": {"mode": "none"}})
        gate_raw = gate_channel_volts()
        api.post("/api/filters", {"software": {"mode": "moving", "window": 5}})
        gate_smooth = gate_channel_volts()
        spread = lambda xs: (max(xs) - min(xs)) if len(xs) > 1 else 0.0
        check("a 3-gate run's samples are filtered like every other path",
              len(gate_raw) >= 6 and len(gate_smooth) >= 6
              and spread(gate_smooth) < spread(gate_raw),
              f"raw {spread(gate_raw):.5f} -> filtered {spread(gate_smooth):.5f} V "
              f"({len(gate_raw)}/{len(gate_smooth)} points)")

        # The instrument's integration time is not a special case either.  A
        # constant or swept drive measures with the Filtering card's aperture;
        # only a pulse train owns its own window, because that window has to fit
        # inside the pulse.  A 20 ms aperture over a 20 ms read interval cannot
        # fit, so the run shortens it to 80 % of the spacing instead of letting
        # the instrument refuse the block.
        api.post("/api/filters", {"hardware": {"aperture_s": 20e-3}})
        const_run = run_gate_job({
            "gate": "B", "chan": "A", "mode": "dc", "source": "VOLT",
            "base": 0.5, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.1, "chan_compliance": 0.01,
            "count": 6, "interval_ms": 20.0, "output_off": True, "wire": "2W",
        })
        check("a 3-gate constant drive takes the Filtering card's integration time",
              close(const_run.get("aperture_ms"), 16.0, rel=0.02),
              str(const_run.get("aperture_ms")))
        logged = api.get("/api/log?limit=800")["entries"]
        matched = next((e["text"] for e in logged if "APERture 0.016" in e["text"]), "-")
        check("that integration time was sent to the measuring card",
              matched != "-", matched)
        check("a 3-gate integration time too wide for the spacing says so",
              any("does not fit" in e["text"] for e in logged),
              next((e["text"] for e in logged if "does not fit" in e["text"]), "-"))

        pulse_run = run_gate_job({
            "gate": "B", "chan": "A", "mode": "pulse", "source": "VOLT",
            "base": 0.0, "peak": 0.5, "width_ms": 5.0, "period_ms": 10.0,
            "delay_ms": 0.5, "aperture_ms": 0.2, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.1, "chan_compliance": 0.01,
            "count": 4, "output_off": True, "wire": "2W",
        })
        check("a 3-gate pulse drive keeps its own aperture, not the bench's",
              close(pulse_run.get("aperture_ms"), 0.2, rel=0.02),
              str(pulse_run.get("aperture_ms")))

        # ... and a 20 ms aperture under a 1 ms read interval is cut to fit
        # rather than handed to burst_config(), which refuses it outright.
        fast_run = run_gate_job({
            "gate": "B", "chan": "A", "mode": "dc", "read_mode": "continuous",
            "read_interval_ms": 1.0, "span_ms": 200.0, "source": "VOLT",
            "base": 0.5, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.1, "chan_compliance": 0.01,
            "count": 4, "output_off": True, "wire": "2W",
        })
        check("a continuous gate run cuts the integration time to its read interval",
              close(fast_run.get("aperture_ms"), 0.8, rel=0.03)
              and ((fast_run.get("series") or {}).get("channel") or {}).get("stats", {}).get("n", 0) > 20,
              f"{fast_run.get('aperture_ms')} ms, "
              f"{((fast_run.get('series') or {}).get('channel') or {}).get('stats', {}).get('n')} points")

        api.post("/api/filters/reset")
        api.post("/api/filters", {"software": {"mode": "none"},
                                  "hardware": {"zero_cancel": False,
                                               "aperture_s": 0.0,
                                               "output_filter": False}})
        api.post("/api/devices/A/disconnect")
        noisy.shutdown()
        api.mocks["A"] = fake_a  # type: ignore[assignment]
        api.post("/api/devices/A/connect", {"address": "127.0.0.1",
                                            "port": port_a,
                                            "timeout_ms": 5000})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "wire": "2W"})

        # ---- AC drive ------------------------------------------------------
        # The B2900 has no AC source: "AC" is the app stepping the level along a
        # sine, one step per sample.  What has to be true is that the source
        # really swings, at the requested amplitude, and that the runs which
        # cannot step a level per sample refuse it.
        check("AC starts off",
              api.get("/api/ac")["A"]["enabled"] is False,
              str(api.get("/api/ac")["A"]))
        check("an AC drive without an amplitude is refused",
              api.status_for("/api/ac", {"device": "A", "enabled": True,
                                         "amplitude": 0.0}) == 400)
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "wire": "2W"})
        api.post("/api/devices/A/output", {"on": True})
        state = api.post("/api/ac", {"device": "A", "enabled": True,
                                     "amplitude": 0.2, "frequency": 1.0})
        check("the AC setting is echoed back",
              state["A"]["enabled"] and close(state["A"]["amplitude"], 0.2)
              and close(state["A"]["frequency"], 1.0), str(state["A"]))

        ac_samples: list[float] = []
        for _ in range(26):
            m = api.post("/api/measure")
            row = next(r for r in m["readings"] if r["device"] == "A")
            ac_samples.append(row["volts"])
            time.sleep(0.05)
        check("the AC drive swings the source by the amplitude asked for",
              min(ac_samples) < 0.34 and max(ac_samples) > 0.66,
              f"{min(ac_samples):.3f} .. {max(ac_samples):.3f} V "
              f"around the 0.5 V offset")
        crossings = sum(1 for a, b in zip(ac_samples, ac_samples[1:])
                        if (a - 0.5) * (b - 0.5) < 0)
        check("the samples trace at least one full cycle of the sine",
              crossings >= 2, f"{crossings} zero crossings in "
                              f"{len(ac_samples)} samples")

        # The input side of an AC measurement is a time series too: the row has
        # to carry the level the sine wrote for that sample, not the DC level it
        # rides on -- otherwise the file says "held 0.5 V" for a source that was
        # at 0.31 V when the sample was taken.
        api.get("/api/session/export/measurements", raw=True)      # flush the queue
        ac_in = [num(r["v_set"]) for r in session_csv(api, "measurements")
                 if r["device"] == "A"][-len(ac_samples):]
        check("measurements.csv records the sine level in force, sample by sample",
              None not in ac_in and len(ac_in) == len(ac_samples)
              and min(ac_in) < 0.36 and max(ac_in) > 0.64,
              f"{min(ac_in) if ac_in else '-'} .. {max(ac_in) if ac_in else '-'} V "
              f"of input over {len(ac_in)} rows")

        # The sine is written onto the source, one point per sample, so the
        # level the instrument holds when the stepping ends is whatever phase
        # came last -- not the DC level the card is programmed to.  Both ways a
        # drive can end have to put the source back and read it, or the panel
        # shows "programmed 0.5 V" beside an effective voltage that is not.
        api.post("/api/measure")
        stepped = api.get("/api/state")["devices"]["A"]["last"]["volts"]
        api.post("/api/ac", {"device": "A", "enabled": False})
        held = float(api.post("/api/devices/A/scpi",
                              {"command": ":SOUR:VOLT?"})["response"])
        dev_a = api.get("/api/state")["devices"]["A"]
        check("switching AC off puts the source back on its programmed level",
              close(held, 0.5, abs_=1e-3)
              and dev_a["last"] and close(dev_a["last"]["volts"], 0.5, abs_=1e-3),
              f"was stepping through {stepped:.3f} V, now holding {held:g} V, "
              f"reading {dev_a['last']['volts'] if dev_a['last'] else '-'} V")

        api.post("/api/ac", {"device": "A", "enabled": True,
                             "amplitude": 0.2, "frequency": 2.0})
        api.post("/api/stream/start", {"interval_ms": 50})
        time.sleep(0.4)
        streaming = api.get("/api/state")["devices"]["A"]["last"]["volts"]
        api.post("/api/stream/stop")
        dev_a = api.get("/api/state")["devices"]["A"]
        held = float(api.post("/api/devices/A/scpi",
                              {"command": ":SOUR:VOLT?"})["response"])
        check("stopping the stream puts the AC card back on its programmed level",
              close(held, 0.5, abs_=1e-3)
              and dev_a["last"] and close(dev_a["last"]["volts"], 0.5, abs_=1e-3)
              and close(dev_a["level"], 0.5),
              f"last sample of the run {streaming:.3f} V, now holding {held:g} V, "
              f"reading {dev_a['last']['volts'] if dev_a['last'] else '-'} V")

        # the 3-gate channel card can carry the same drive, one point per read
        api.post("/api/ac", {"device": "B", "enabled": True, "amplitude": 0.2,
                             "frequency": 2.0})
        api.post("/api/jobs/gate", {
            "gate": "A", "chan": "B", "mode": "dc", "read_mode": "gated",
            "source": "VOLT", "base": 1.0, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "chan_ac": True, "chan_ac_amplitude": 0.2, "chan_ac_frequency": 2.0,
            "count": 14, "interval_ms": 50.0, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        ac_run = api.get("/api/state")["last_gate"] or {}
        ac_rows = ((ac_run.get("series") or {}).get("channel") or {}).get("rows") or []
        volts_ac = [r["volts"] for r in ac_rows if r.get("volts") is not None]
        check("the 3-gate channel follows the AC drive",
              job.get("state") == "done" and volts_ac
              and min(volts_ac) < 0.36 and max(volts_ac) > 0.64,
              f"{min(volts_ac) if volts_ac else '-'} .. "
              f"{max(volts_ac) if volts_ac else '-'} V")
        check("the run records the AC setting it used",
              (ac_run.get("params") or {}).get("chan_ac") is True
              and close(float((ac_run.get("params") or {}).get("chan_ac_amplitude", 0)), 0.2),
              str({k: v for k, v in (ac_run.get("params") or {}).items()
                   if k.startswith("chan_ac")}))
        ac_chan_in = [num(r["chan_v_set"]) for r in session_csv(api, "gates")
                      if r["run_id"] == (ac_run.get("run_id") or "-")]
        check("gates.csv records the AC level the channel held, not its offset",
              len(ac_chan_in) >= 6 and None not in ac_chan_in
              and min(ac_chan_in) < 0.36 and max(ac_chan_in) > 0.64,
              f"{min(ac_chan_in) if ac_chan_in else '-'} .. "
              f"{max(ac_chan_in) if ac_chan_in else '-'} V over "
              f"{len(ac_chan_in)} rows")

        # AC is the measuring card's alone: the driver carries the level the run
        # programs, so a request for a sine there is refused by name, and a
        # driver left on AC at the bench does not carry one into a 3-gate run.
        api.post("/api/ac", {"device": "B", "enabled": False})
        gate_ac_status = api.status_for("/api/jobs/gate", {
            "gate": "A", "chan": "B", "mode": "dc", "read_mode": "gated",
            "source": "VOLT", "base": 1.0, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "chan_ac": False,
            "gate_ac": True, "gate_ac_amplitude": 0.2, "gate_ac_frequency": 2.0,
            "count": 6, "interval_ms": 20.0, "output_off": True, "wire": "2W",
        })
        check("AC on the gate driver is refused, naming the measuring card",
              gate_ac_status == 400, f"HTTP {gate_ac_status}")

        api.post("/api/ac", {"device": "A", "enabled": True, "amplitude": 0.2,
                             "frequency": 2.0})
        api.post("/api/jobs/gate", {
            "gate": "A", "chan": "B", "mode": "dc", "read_mode": "gated",
            "source": "VOLT", "base": 1.0, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "chan_ac": False,
            "count": 10, "interval_ms": 20.0, "output_off": True, "wire": "2W",
        })
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        flat_run = api.get("/api/state")["last_gate"] or {}
        frows = ((flat_run.get("series") or {}).get("channel") or {}).get("rows") or []
        drives = [r["drive"] for r in frows if r.get("drive") is not None]
        check("a driver on AC at the bench still holds the run's gate level",
              job.get("state") == "done" and drives
              and all(close(d, 1.0, abs_=1e-9) for d in drives),
              f"gate {min(drives) if drives else '-'} .. "
              f"{max(drives) if drives else '-'} V against a 1.0 V base")
        api.post("/api/ac", {"device": "A", "enabled": False})
        check("a pulse train refuses an AC channel",
              api.status_for("/api/jobs/gate", {
                  "gate": "A", "chan": "B", "mode": "pulse", "source": "VOLT",
                  "base": 0.0, "peak": 1.0, "width_ms": 1.0, "period_ms": 10.0,
                  "delay_ms": 0.5, "aperture_ms": 0.1, "compliance": 0.02,
                  "chan_source": "VOLT", "chan_level": 0.5,
                  "chan_compliance": 0.02, "count": 4, "output_off": True,
                  "chan_ac": True, "chan_ac_amplitude": 0.2, "chan_ac_frequency": 1.0,
                  "wire": "2W"}) == 400)
        check("a sweep refuses an AC channel",
              api.status_for("/api/jobs/gate", {
                  "gate": "A", "chan": "B", "mode": "sweep",
                  "sweep_target": "channel", "source": "VOLT", "base": 1.0,
                  "start": 0.0, "stop": 1.0, "points": 4,
                  "chan_source": "VOLT", "chan_level": 0.0,
                  "chan_compliance": 0.02, "count": 1, "output_off": True,
                  "chan_ac": True, "chan_ac_amplitude": 0.2, "chan_ac_frequency": 1.0,
                  "wire": "2W"}) == 400)
        check("a pulse train refuses an AC gate drive too",
              api.status_for("/api/jobs/gate", {
                  "gate": "A", "chan": "B", "mode": "pulse", "source": "VOLT",
                  "base": 0.0, "peak": 1.0, "width_ms": 1.0, "period_ms": 10.0,
                  "delay_ms": 0.5, "aperture_ms": 0.1, "compliance": 0.02,
                  "chan_source": "VOLT", "chan_level": 0.5,
                  "chan_compliance": 0.02, "count": 4, "output_off": True,
                  "chan_ac": False, "gate_ac": True, "gate_ac_amplitude": 0.2,
                  "gate_ac_frequency": 1.0, "wire": "2W"}) == 400)
        # a client that only echoes the field back off sends nothing to refuse
        api.post("/api/ac", {"device": "A", "enabled": True, "amplitude": 0.2,
                             "frequency": 1.0})
        gate_off = api.status_for("/api/jobs/gate", {
            "gate": "A", "chan": "B", "mode": "dc", "read_mode": "gated",
            "source": "VOLT", "base": 0.5, "compliance": 0.02,
            "chan_source": "VOLT", "chan_level": 0.5, "chan_compliance": 0.02,
            "chan_ac": False, "count": 2, "interval_ms": 20.0,
            "output_off": True, "wire": "2W",
            "gate_ac": False, "gate_ac_amplitude": 0.0, "gate_ac_frequency": 1.0,
        })
        check("an AC gate drive switched off in the request runs", gate_off == 200,
              f"HTTP {gate_off}")
        deadline = time.time() + 20
        while time.time() < deadline:
            job = api.get("/api/state")["job"]
            if job.get("state") != "running":
                break
            time.sleep(0.05)
        # a refused request changed nothing that matters, but the payloads above
        # asked for AC, so put the bench back on DC for the checks that follow
        api.post("/api/ac", {"device": "A", "enabled": False})
        api.post("/api/ac", {"device": "B", "enabled": False})

        # put the bench back on DC for the checks that follow
        api.post("/api/ac", {"device": "A", "enabled": False})
        api.post("/api/ac", {"device": "B", "enabled": False})
        api.post("/api/configure", {"device": "A", "source": "VOLT", "level": 0.5,
                                    "compliance": 0.02, "wire": "2W"})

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

        # ---- Settings: what the server says about itself -------------------
        # The section that carries the restart button has to be able to say
        # what is running: version, process, uptime, and the command line a
        # restart would come back as.
        srv = api.get("/api/state")["server"]
        check("state describes the backend process, not only its data dir",
              srv["pid"] == os.getpid() and srv["version"] == backend.app.version,
              f"pid {srv['pid']} v{srv['version']}")
        check("state says what a restart would run",
              srv["command"][:1] == [sys.executable]
              and srv["command"][1:3] == ["-m", "server.app"],
              " ".join(srv["command"]))
        check("state reports the uptime and the data directory",
              srv["uptime_s"] >= 0 and srv["data_dir"] == str(backend.DATA_DIR),
              f"{srv['uptime_s']} s in {srv['data_dir']}")
        check("state reports the session the restart would close",
              srv["session"] == (backend.SESSION.id if backend.SESSION else None),
              str(srv["session"]))

        # ---- Settings: restarting the server ------------------------------
        # The endpoint re-execs this very process, which inside a test would
        # replace the test runner itself, so the exec is stood in for.  Every
        # thing the endpoint promises to do *before* the exec is still real:
        # outputs off, buffered rows written, answer sent.
        api.post("/api/devices/A/output", {"on": True})
        api.post("/api/measure")
        buffered = len(backend.SESSION._pending) if backend.SESSION else 0
        real_restart = backend._restart_now
        backend._restart_now = lambda: None
        try:
            answer = api.post("/api/server/restart")
            state_after = api.get("/api/state")
        finally:
            backend._restart_now = real_restart
        check("restart answers before the process is replaced",
              answer.get("restarting") is True and answer.get("pid") == os.getpid(),
              " ".join(answer.get("command") or []))
        check("restart switches every output off first",
              state_after["devices"]["A"]["output"] is False)
        check("restart writes the rows that were still buffered",
              buffered > 0 and not backend.SESSION._pending,
              f"buffered before {buffered}, after {len(backend.SESSION._pending)}")

        # A restart replaces the process, so the app is not the thing that owns
        # a --reload server (uvicorn's worker is): the button must say no, and
        # it must say no without switching the bench off on the way.
        api.post("/api/devices/A/output", {"on": True})
        os.environ["KEYSIGHT_LAUNCH_RELOAD"] = "1"
        try:
            refused = api.status_for("/api/server/restart")
        finally:
            os.environ.pop("KEYSIGHT_LAUNCH_RELOAD", None)
        check("restart is refused when the server was started with --reload",
              refused == 409, str(refused))
        check("a refused restart leaves the outputs alone",
              api.get("/api/state")["devices"]["A"]["output"] is True)
        api.post("/api/outputs", {"on": False})

        # ---- Settings: high capacitance mode, self test, self calibration ---
        # The Instrument card.  The card is asked what mode it is in before the
        # switch is offered, so a firmware that cannot reach the setting says so
        # instead of showing a control that does nothing.
        hcap = api.post("/api/devices/A/hcap", {})
        check("high capacitance mode is read from the unit",
              hcap["supported"] is True and hcap["on"] is False,
              str(hcap.get("command")))
        check("the mode's mnemonic is reported to the panel",
              hcap["command"] == ":SENSe:CURRent:HCAPacitance",
              str(hcap["command"]))

        on = api.post("/api/devices/A/hcap", {"on": True})
        check("high capacitance mode switches on",
              on["on"] is True and fake_a.hcap is True, str(on["on"]))
        check("the state carries the mode to the page",
              api.get("/api/state")["devices"]["A"]["hcap"] is True)
        off = api.post("/api/devices/A/hcap", {"on": False})
        check("high capacitance mode switches off",
              off["on"] is False and fake_a.hcap is False)
        check("switching the mode leaves the card faultless",
              api.get("/api/state")["devices"]["A"]["fault"] is None)

        test = api.post("/api/devices/A/self-test")
        check("self test runs from the button and reports a pass",
              test["pass"] is True and test["code"] == 0, str(test.get("command")))
        check("the self test is timed", test["seconds"] >= 0.0,
              f"{test['seconds']} s")
        check("the result is kept for the panel after a tab switch",
              api.get("/api/state")["devices"]["A"]["self_test"]["pass"] is True)

        fake_a.selftest_code = 4
        try:
            failed = api.post("/api/devices/A/self-test")
        finally:
            fake_a.selftest_code = 0
        check("a failing self test is reported as a failure, not an API error",
              failed["pass"] is False and failed["code"] == 4, str(failed.get("code")))

        # A calibration must not run into a driven DUT, and must not leave one
        # driven afterwards either.
        api.post("/api/devices/A/output", {"on": True})
        cal = api.post("/api/devices/A/self-cal")
        check("self calibration runs and passes", cal["pass"] is True,
              f"{cal['seconds']} s")
        after = api.get("/api/state")["devices"]["A"]
        check("the output is off for the calibration and stays off",
              after["output"] is False and fake_a.output is False)
        check("the calibration's settings were re-applied, output still off",
              cal["reapplied"] is True and after["output"] is False,
              f"level {after['level']}")
        check("the calibration is in the console log",
              any("self calibration" in entry.get("text", "")
                  for entry in api.get("/api/log?limit=50")["entries"]))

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

        # ---- a readout that answers, but with a fraction of the output -----
        # The state firmware 5.0.2029 gets into after a timed run: :READ?
        # answers 1.02 V for a 2 V source (0.06 V after a reset) while a spot
        # :MEASure on the same terminals reads 2.000 V.  That pair is nowhere
        # near zero, so the old "dead pair" test let it through and the panel
        # showed a voltage the setting next to it contradicted.
        api.post("/api/devices/B/disconnect")
        port_d = free_port()
        fake_d = start_mock(port_d, 100.0, serial="MY0000000D", blind=0.5)
        api.mocks["B"] = fake_d
        api.post("/api/devices/B/connect", {"address": "127.0.0.1", "port": port_d,
                                            "timeout_ms": 5000})
        api.post("/api/targets", {"targets": ["B"]})
        api.post("/api/configure", {"device": "B", "source": "VOLT", "level": 2.0,
                                    "compliance": 0.05, "wire": "2W"})
        api.post("/api/devices/B/output", {"on": True})
        api.post("/api/measure")
        b = api.get("/api/state")["devices"]["B"]
        check("a pair that contradicts the setting is not published",
              b["last"] is not None and close(b["last"]["volts"], 2.0, rel=2e-2),
              f"{b['last']}")
        check("the panel says that pair came from spot measurements",
              "spot" in (b["fault"] or "").lower(), str(b["fault"])[:90])
        # The live readout on a two-unit bench goes through the synchronised
        # group, which fetches what the armed trigger holds and so skipped the
        # single-unit health check: the blind card's fraction was published
        # there too.  Both cards now, the healthy one alongside it.
        api.post("/api/targets", {"targets": ["A", "B"]})
        api.post("/api/measure")
        state = api.get("/api/state")
        pair_b = state["devices"]["B"]["last"]
        check("a synchronised read does not publish the blind card's pair",
              pair_b is not None and close(pair_b["volts"], 2.0, rel=2e-2),
              f"{pair_b}")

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
        # A tick that is already inside a 2.5 s command timeout cannot be
        # interrupted -- it finishes and then the worker leaves.  Wait for it
        # (bounded) instead of assuming where the tick boundary fell, then the
        # card must hear nothing at all: the old failure was a second worker
        # that never stopped, and it never leaves this loop.
        deadline = time.time() + 10
        while time.time() < deadline and any(
                t.name == "stream" and t.is_alive() for t in threading.enumerate()):
            time.sleep(0.1)
        alive = [t for t in threading.enumerate()
                 if t.name == "stream" and t.is_alive()]
        check("the stop ends the worker even inside a slow sample", not alive,
              f"{len(alive)} worker(s) still alive")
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
