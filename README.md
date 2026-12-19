# keysight connect

Pure-Python control of one or two **Keysight B2901B** precision SMUs over LAN,
with a **web app** (FastAPI + React), a **Tkinter desktop app**, a
hardware-free **mock instrument**, and two end-to-end self-test suites.

No NI-VISA or Keysight IO Libraries needed — `pyvisa-py` plus a TCP socket is
enough (VXI-11 and full VISA resource strings also work).

## What it does

| Feature | Web app | Tkinter app |
| --- | --- | --- |
| Connect one or two B2901B over LAN (socket / VXI-11 / VISA) | yes | yes |
| Source V or I with compliance limit | yes | yes |
| Source V **and** I at the same time — A and B set up independently | yes | — |
| 2-wire / 4-wire (local / remote Kelvin) sensing | yes | — |
| Live V, I, R, P readouts with min/max/mean/std | yes | yes |
| Continuous streaming, every sample in a session CSV | yes | — |
| Live view keeps running on one SMU while the other runs a sweep/pulse | yes | — |
| Fast sampling down to 1 ms (instrument timer bursts) | yes | — |
| Synchronised I–V sweep across both units | yes | yes |
| Sweep direction: forward, reverse, or double (up + back down) | yes | — |
| Hardware-timed pulse train, on any subset of the connected units | yes | — |
| 3-gate measurement: one unit drives (pulse, DC or sweep), the other sources/measures | yes | — |
| Continuous channel readback in the 3-gate run (time trace, 1 ms and up) | yes | — |
| Gate-drive and resistance plots next to the channel response | yes | — |
| SCPI console with per-command echo | yes | yes |
| CSV / ZIP session export | yes | — |
| PDF report of one measurement (setup, statistics, trace, samples) | yes | — |

Both units can be driven in lockstep with a BUS trigger; if an instrument
refuses BUS triggering the code falls back to parallel triggering and says so
in the log.

## Files

| Path | Purpose |
| --- | --- |
| `smu_core.py` | GUI-free SCPI/VISA layer: connect, source, measure, sweep, pulse, 2W/4W sensing, BUS-triggered sync |
| `server/app.py` | FastAPI backend: REST under `/api/…`, live websocket on `/ws`, serves the built front-end |
| `report.py` | Measurement reports as PDF: session/unit identity, run setup, statistics, trace, samples — no PDF library needed |
| `web/` | React + TypeScript + Vite front-end |
| `desktop/` | Electron shell: owns the backend process, builds a double-clickable `.app` / `.dmg` |
| `server/entrypoint.py` | entry point for the frozen (PyInstaller) desktop backend |
| `keysight_gui.py` | Tkinter front-end: Source/Measure, synchronized I–V sweep, SCPI console |
| `mock_b2901b.py` | Fake B2901B on a TCP port (simulates a resistive load with compliance clipping) |
| `selftest.py` | Exercises `smu_core` against the mocks: single unit, synchronized pair, BUS-trigger fallback |
| `apitest.py` | Boots the backend against two mocks and exercises every REST endpoint the UI uses |
| `gui_smoke.py` | Drives the real Tk app end-to-end against two mock units |

## Requirements

```
pip install pyvisa pyvisa-py fastapi "uvicorn[standard]"
cd web && npm install
```

The web app and the desktop shell need Node 20+; the Tkinter app does not.

Tkinter ships with python.org builds and Homebrew Python; on Debian/Ubuntu
install `python3-tk`.

## Quick start — web app without hardware

```bash
# terminal 1: two fake instruments (100 Ω and 200 Ω loads)
python3 mock_b2901b.py --port 5025 --load 100
python3 mock_b2901b.py --port 5026 --load 200

# terminal 2: the backend + UI
python3 -m server.app --port 8000
```

Open <http://127.0.0.1:8000>, connect A to `127.0.0.1` (port 5025) and B to
`127.0.0.1` (port 5026) in the sidebar, then use the Measure / Sweep / Pulse
tabs.

Front-end development uses Vite with hot reload on <http://127.0.0.1:5173>
(proxying `/api` and `/ws` to port 8000):

```bash
cd web && npm run dev
```

Rebuild the bundle that the backend serves with:

```bash
cd web && npm run build
```

## Desktop app (Electron)

The same UI as a native window — macOS and Windows — with no terminal and no
browser tab. The Electron shell starts the backend itself and points the window
at it, so the front-end is unchanged.

```bash
cd desktop
npm install
npm start          # normal run: backend on a free port
npm run dev        # backend :8000 + Vite :5173, hot reload
npm run dist       # build the host platform's app + installer
```

`npm run dist` runs `desktop/scripts/build-app.mjs`, which bundles the web app,
freezes the backend with PyInstaller, and packs both with electron-builder:

| Host | Artifact |
| --- | --- |
| macOS | `release/mac-arm64/Keysight Connect.app` + `Keysight Connect-<ver>-arm64.dmg` |
| Windows | `release/Keysight Connect Setup <ver>.exe` + portable `.exe` |

The result needs no Python on the target machine; drag it to `/Applications`
or run the installer and double-click.

`.github/workflows/desktop.yml` builds both platforms on every `v*` tag and
attaches them to the release, so a Windows build does not need a Windows
machine. `npm run release` publishes the current platform's build directly.

The bundle is ad-hoc signed, not notarised, so the first launch on another Mac
needs right-click → Open (or `xattr -dr com.apple.quarantine`). Sessions live in
`~/Library/Application Support/Keysight Connect/data/` (File → Open Data Folder).

See `desktop/README.md` for the layout, environment variables and the CDP probe
used to verify a running window.

## Quick start — Tkinter app

```bash
python3 keysight_gui.py --address 127.0.0.1 --address-b 127.0.0.1:5026
```

## 2-wire vs 4-wire sensing

The B2901B can measure either two ways, and the choice changes what the
voltage reading means:

* **2-wire (local sense)** — the same pair of leads carries the current and
  senses the voltage, so the cable and contact resistance (typically a few
  hundred mΩ) is included in the measured voltage. Fine for loads ≫ 1 kΩ.
* **4-wire (remote / Kelvin sense)** — a second pair of sense leads taps the
  voltage directly at the device under test, so lead resistance drops out.
  Required for low-value resistors, contacts, and any measurement where a few
  hundred mΩ matters.

In the web UI the wiring is a **2-wire / 4-wire** selector in the Measure
panel, and each Sweep and Pulse run carries its own selection; the header and
Data tab show what is currently engaged. Selecting 4-wire is refused with a
clear error on the 3 A range, where the instrument does not support remote
sensing.

On the wire the driver sends `:SENSe:REMote ON|OFF` and reads it back, so the
UI reports what the instrument actually accepted rather than what was
requested. Programmatically:

```python
import smu_core
smu = smu_core.B2901B()
smu.open("192.168.1.42")
smu.configure("VOLT", level=0.1, compliance=1e-2, wire="4W")   # or "2W"
print(smu.wire_state())                                       # -> "4W"
```

The mock models the difference too — start it with `--lead 0.5` and a 100 Ω
load reads 100.5 Ω in 2-wire and 100.0 Ω in 4-wire.

## What the resistance readout means

R is V/I from one acquisition, with **both** quantities read back from the
instrument — never the programmed source level. That distinction matters as
soon as the source reaches its compliance limit: forcing 1 V into a 1 mA limit
across 100 Ω leaves the DUT at 0.1 V, and dividing the *programmed* 1 V by the
1 mA that flows would report 1 kΩ.

Two cases publish no resistance at all, because the number would be invented:

* **Output off** — the terminals float, so the voltage is residual charge and
  the current is leakage. Their ratio is TOhm noise that flips sign; the
  readout shows a dash instead.
* **Above 1 PΩ** — beyond what the B2901B can resolve (roughly 200 TΩ at
  200 V / 1 pA), so it is an open circuit or a division by a noise-floor
  current rather than a device property.

R is only as good as the signal it is derived from: with 0.1 mV across the DUT
and 0.1 µA through it, both readings sit in the instrument's offset and noise
floor and the quotient swings by hundreds of percent between samples. Source
enough current (or voltage) to put the measured quantity well above the noise,
and use 4-wire for anything under a few hundred ohms.

## Source and measure per card

The Measure tab gives **each card its own source**: pick volts or amps, a level
and a compliance limit for A, and separately for B. One SMU can hold 0.5 V on a
device while the other forces 2 mA through it, and both are read at the same
time — each reading pair is that card's own V and I.

Apply programmes only the cards it shows, and the form always mirrors what the
instrument was last told (Apply, Auto setup, a reconnect), so a reload never
invents a setting. Wiring (2W/4W) and auto-range stay session-wide: they are
properties of the wiring, not of the source.

**Apply also takes a sample.** Programming a card is not a measurement, so
without that the readout panel on the right would keep showing the numbers from
the setting that was in force before the change — which reads as "my new level
was ignored". With the output on, one fresh V/I pair per programmed card is
taken and pushed to the panel, so what you see is the setting you just applied.
With the output off there is nothing to measure (the terminals float), so the
card is marked **set, not measured** and its readouts are dimmed until a sample
lands. **Switching the output on takes that sample too** — energising is when a
programmed level starts to mean anything, and it used to be the one moment the
panel did not follow.

**The panel repeats what the card is programmed to do**, under the measured
numbers (`programmed 1 V · limit 1 µA`), and says when the source is sitting on
that limit (`on 1 µA limit`). This is what makes a compliance visible: a limit
is a *ceiling*, not a setpoint. Source 1 V into 100 Ω with a 1 µA limit and the
source cannot deliver 10 mA, so it holds the current at 1 µA and the voltage
sags to 100 µV — I reads 1 µA because the DUT asked for more. A DUT that draws
less than the limit never touches it, and the current is whatever it draws.
Sourcing *amps* mirrors this: force 1 mA into 100 Ω with a 10 mV limit and the
voltage sits at 10 mV while the current falls back. Every reading carries
`at_limit` (`"current"`, `"voltage"` or `null`) so the API says which case it is.

A `:READ?` the instrument never answers (a B2901B whose acquisition refuses to
start with `-221 Settings conflict; Source settings` makes it wait out the whole
command timeout) no longer leaves the readout dead: the pair falls back to two
spot measurements, the panel says so, and the message no longer blames the TCP
link. Power-cycling the SMU restores triggered pairs.

**Switching the output off really switches it off.** On firmware 5.0.2029 every
acquisition energises the source: a bare `:INITiate` switches the output ON, and
`:READ?` / `:MEASure` do it as part of the reading. Sampling a card whose output
was switched off therefore turned it back on — the live readout kept the bench
driving while the panel said "output off". The backend now refuses to sample a
card with its output off (`POST /api/measure` answers 409 rather than energise
anything), the driver returns 0 V / 0 A without touching the instrument in that
state, and an OFF is retried after a fresh `:ABORt` because a measurement in
flight refuses it with `-221`. Only one live-readout worker can exist at a time
(a stop during a slow sample used to leave a second loop sampling for ever, with
the panel already reading "stopped").

The unit beside a field reinterprets the digits you typed: `10` with `mA`
picked means 10 mA. It is applied at the moment you pick the unit, so the label
on screen and the limit programmed into the instrument cannot drift apart.

Over the API, `POST /api/configure` takes a `device` field:

```bash
# A sources 0.5 V with a 20 mA limit
curl -X POST localhost:8000/api/configure -H 'Content-Type: application/json' \
     -d '{"device": "A", "source": "VOLT", "level": 0.5, "compliance": 0.02}'
# B forces 2 mA with a 2 V limit
curl -X POST localhost:8000/api/configure -H 'Content-Type: application/json' \
     -d '{"device": "B", "source": "CURR", "level": 0.002, "compliance": 2.0}'
```

Omitting `device` programmes every selected card at once (the old behaviour).
Each device's own setting is reported in `/api/state` under
`devices.A.source` / `level` / `compliance`.

## Which SMU a tab drives

The Measure, Sweep and Pulse tabs each carry an **SMU** selector (A, B, or
A + B). The choice is session-wide and lives on the server
(`settings.targets`), so the three tabs cannot disagree about which unit is
armed, and a second browser tab sees the same selection. Anything that drives a
unit — Apply, Output, sweeps, pulse trains — goes through it: an unselected unit
is never programmed, and its output is left exactly as it was (switch it off
with its own OUT button or Panic).

A pulse run freezes the selection into the run at start time, so changing the
target while a train is running cannot energise a unit halfway through.

The **live readout is the exception**: it covers every connected unit, because
reading a card is not driving it. Starting a sweep, pulse train or 3-gate run no
longer stops it — the run takes the cards it owns (`job.devices`), the stream
skips those and keeps sampling the rest, and hands them back when the run ends.
A pulse train on A therefore no longer blinds you to B. Two details keep that
safe:

* the stream never energises a unit the operator has not selected — a card it
  is only watching reports what it already reads (a dash for R while its output
  is off), it is never switched on;
* a timer burst already armed on a card is fetched and cleared before a run
  configures that card, and `stream.busy` names the cards currently held.

The 3-gate tab names both cards itself (the source-measure card and the gate
driver), so it ignores the selection and refuses a run unless both units are
connected.

Over the API:

```bash
curl -X POST localhost:8000/api/targets -d '{"targets": ["B"]}' -H 'Content-Type: application/json'
```

## Fast sampling (1 ms)

The continuous measurement runs in one of two pacing modes, chosen from the
interval alone:

| Interval | Pacing | What happens |
| --- | --- | --- |
| ≥ 20 ms | host paced | one `:READ?` per tick, as always |
| < 20 ms (e.g. 1 ms) | timer bursts | the instrument is armed for 250 samples with `:TRIGger:SOURce TIMer`, `:TRIGger:TIMer <interval>` and `:TRIGger:COUNt`, then the whole array is fetched with `:FETCh:ARRay:VOLTage?` / `:CURRent?` |

A LAN round trip is ~1–3 ms, so polling cannot give 1 ms spacing; letting the
instrument's own timer do it can, and every sample is timestamped from that
timer (not from when the reply arrived). Three consequences worth knowing:

* The timer is armed **once for the whole run** (5 s, or the length of the
  window in a 3-gate run) and fetched incrementally, so the only dead time is
  one `:INITiate` per unit when the reading buffer fills. Arming per 0.25 s
  chunk — one `:FETCh` cycle each — used to drop 10 % of the samples at 10 ms
  and 14 % at 1 ms, visible as periodic holes in the trace.
* Samples the stream cannot take (an error, a timeout) are counted, not
  silently skipped: `stream.missed` accumulates them and the footer shows the
  count when it is not zero.

The B2900B has **two trigger layers** and `:TRIGger:COUNt N` writes *both* of
them (measured on firmware 5.0.2029.1911), which silently turns a timed run into
a nested N × N acquisition: the reading buffer never fills, and every
`:FETCh:ARRay` then answers the instrument's no-reading sentinel `9.91E+37`
instead of a measurement. Two sentinels divide to a very ordinary 1 Ω, so this
is not a failure that looks like one. The driver therefore sets the layers
explicitly — one transient event, `N` acquire samples — and `smu_core.sane()`
drops the sentinel wherever a reading is consumed, so it can never reach the
plot or the CSV.

**The one that looks like the instrument slowing down:** a pulse or 3-gate run
sets `:TRIGger:ACQuire:DELay` to the middle of the pulse so the integration lands
inside it (a 4 s pulse leaves 2.025 s there) and the aperture to the pulse
aperture (200 ms). Neither is cleared by `:ABORt`, and a plain `:READ?` waits the
delay out before it answers — so after one pulse run every live reading costs
2 seconds instead of 90 ms, with no error anywhere. `configure()`,
`restore_auto_trigger()` and `burst_cleanup()` all zero the delay and restore the
aperture, the live view calls `burst_cleanup()` on every card it takes before its
first sample, and a single late sample makes it reset the model and say so in the
console.

The same instrument gets *wedged* if it is told to `:INITiate` while the model
is still busy: it answers `-221 Settings conflict; Transient trigger is not
idle`, and from then on every command conflicts, `:READ?` returns stale buffer
entries or sentinels, and each measurement takes longer and longer. So every arm
path (`arm`, `burst_start`, `pulse_start`) aborts first and retries briefly
while a pending acquisition unwinds; after a timed run the counts go back to one
sample per trigger and the timers back to 1 ms, because a leftover 20 ms or 1 s
timer is waited out by every later `:READ?`. If a live sample ever takes much
longer than the interval, the console says so (`live sample took N ms`) instead
of just drifting.

* The measurement aperture is shortened to 80 % of the interval (0.8 ms at
  1 ms) — the 1 PLC / 20 ms default cannot keep up with a 1 ms timer. It is
  restored to 20 ms when streaming stops.
* The footer reports the interval **achieved** from the elapsed time of the
  last burst, and warns when the instrument falls behind. If the firmware
  refuses the timer nodes the worker falls back to host pacing, logs why, and
  keeps streaming.

## Sweep direction

The Sweep tab has a **Direction** selector with three choices:

| Direction | What runs | Points |
| --- | --- | --- |
| Forward | start → stop (the classic single sweep) | `points` |
| Reverse | stop → start (single, other way) | `points` |
| Double | forward then reverse, back to back | `2 × points` |

A double sweep repeats the turnaround point, so the repeated sample at `stop`
(and at `start` when the reverse leg ends) can be compared with the arrival
sample — the difference between them is hysteresis plus drift over one leg's
time. Live progress, the CSV and the plot all count the legs, and every row
carries a `leg` field (`fwd` / `rev`) so the two branches can be analysed
apart. The curve is drawn as one trace per leg — forward solid, reverse
dashed — with the per-leg point count in the summary, so a double sweep is
visibly two passes even on a device that retraces the same line.

Over the API the same thing is the `direction` field of `/api/jobs/sweep`
(`forward`, `reverse`, `double`; synonyms such as `direct`, `both` or `bidir`
are accepted). Programmatically:

```python
import smu_core
smu_core.sweep_legs("double", 0.0, 1.0)   # [('fwd', 0.0, 1.0), ('rev', 1.0, 0.0)]
```

## 3-gate measurement

The 3-Gate tab drives a three-terminal device: one SMU holds the gate (a
hardware-timed pulse train, a constant level, or a stepped sweep) while the
other SMU biases the channel and measures it. Pick the **Source measure** card
— the unit that biases *and* reads the channel — and the other card becomes the
gate driver. (Over the API the same choice is `chan`; `gate` still names the
driver, and `chan` wins when both are sent.)

| Mode | Driver | Source-measure SMU |
| --- | --- | --- |
| Pulse | base level, one pulse per period, `count` pulses | one point per pulse, integrated inside the pulse |
| Constant | a fixed V or I for the whole run | one point every `interval_ms` |
| Sweep | constant drive stepped `start` → `stop` over `points`, `dwell_ms` at each step | one point per gate step |

Pulse mode is instrument-timed on both units — no host round trips in the loop.
The measuring unit arms a timer acquisition on the same period with
`:TRIGger:ACQuire:DELay = gate delay + half the pulse width`, so its integration
window sits in the middle of each gate pulse. The two clocks are independent, so
the tab reports the start skew (time between the two `:INIT` commands, typically
< 0.2 ms) and warns when the skew is a large fraction of the pulse — lengthen the
pulse or the gate delay in that case.

Every point is stored with both measured elements, and `R ≈` in the stats card
is derived from the measured V/I pair (median over the run), never from the
programmed setpoint.

### Channel read: per drive or continuous

**Per drive** (default) is the instrument-timed mode above: one point per pulse
or per gate step, which is what you want for a pulse-by-pulse average or a
transfer curve.

**Continuous** free-runs the source-measure unit instead — back to back at
`read_interval_ms`, host paced down to ~3 ms and in hardware-timer bursts below
20 ms — for as long as the drive lasts. The drive keeps its own schedule while
the channel free-runs: in sweep mode the gate steps on its deadline and a slow
readback only delays a read, never a step. The tab reports the spacing actually
achieved next to the requested interval; a 1 ms request the link cannot carry
shows up as such.

**Span** sets how long to keep looking, in ms or s. Left at 0 the run lasts as
long as the drive; set it and the drive is stretched to fill it — a pulse train
gets more pulses at the same period, a gate sweep a longer dwell per step, a
constant drive simply runs longer. The field shows what that resolves to
("≈ 50 pulses at 10 ms") before you press Run.

A span is not limited by the instrument's command timeout. A `:FETCh:ARRay?`
answer only comes back when the burst it fetches is over, so a continuous run
used to fail with `VI_ERROR_TMO` as soon as its span passed the command timeout
(10 s by default — a span over 10000 ms "did not work"). The free-running
readback now arms **one acquisition for the whole window** and gives that one
fetch the patience to cover it, so nothing is dropped: a 20 s span at 2 ms
delivers 10 000 of 10 000 samples with no gap, and the last one sits at 20.00 s.
The same patience covers the fetch at the end of a gated pulse train.

The one hard limit is the reading buffer: 100 000 samples per acquisition
(`:TRIGger:ACQuire:COUNt` clamps there). A window that needs more is split, and
because the samples taken while the buffer re-arms cannot be recovered, the run
says so — in the log when it starts and in the run's `warning` afterwards.
At 2 ms that is 200 s of continuous readback in one record; at 10 ms, 1000 s.

While such a fetch is in flight the session socket is busy (that is how the
instrument answers), so "Output off", the panic button and a run's stop go out
over a **second connection** when the session is held — the units accept one,
and the OFF is acknowledged in about a second even during a 60 s run.

### Reading the run: response over time

The response is plotted **over time in every mode**. Every point carries the
instant it belongs to — the sample time when the channel free-runs, the centre
of the integration window (`k × period + delay + width / 2`) for a pulse run,
the moment of the read for a constant or stepped drive — so a per-pulse run is
a trace along the pulse train instead of every point stacked on one gate level.

Three plots share that axis, so a feature in one can be matched to the others:

| Plot | What it shows |
| --- | --- |
| Gate drive | the waveform in force (violet): one edge pair per pulse, or the stepped gate level |
| Channel response | the measured quantity the source-measure unit reads |
| Resistance | R from each point's *measured* V/I pair, linear or log |

Pulses keep their programmed shape (the instrument clocks the train, so the
nominal period is the truth); a stepped drive is drawn from the achieved sample
times, because a dwell plus a read never lands on the nominal schedule.

A gate sweep also offers **Plot against: Time | Gate level**. Time is the
default (what happened, when); Gate level is the transfer characteristic, the
channel response as a function of the gate drive.

```jsonc
POST /api/jobs/gate
{
  "gate": "A",            // card that drives: "A" | "B"
  "chan": "",             // source-measure card; when set it wins and the
                          // other card drives
  "mode": "pulse",        // "pulse" | "dc" | "sweep"
  "read_mode": "gated",   // "gated" | "continuous"
  "read_interval_ms": 20, // continuous readback pacing
  "span_ms": 0,           // 0 = as long as the drive; else how long to look
  "source": "VOLT", "base": 0.0, "peak": 2.0,
  "width_ms": 1, "period_ms": 10, "delay_ms": 0.5, "aperture_ms": 0.1,
  "compliance": 1e-3,     // driver compliance
  "chan_source": "VOLT", "chan_level": 1.0, "chan_compliance": 1e-3,
  "count": 100, "output_off": true, "wire": "2W"
}
```

For a gate sweep use `"mode": "sweep"` and the range fields:

```jsonc
{ "gate": "A", "mode": "sweep", "source": "VOLT",
  "start": 0.0, "stop": 2.0, "points": 21, "dwell_ms": 50,
  "chan_source": "VOLT", "chan_level": 1.0, "chan_compliance": 1e-3 }
```

Points stream over the websocket as `gate_point` (role `channel`) — batched as
`gate_points` when continuous readback outpaces the UI — the run ends with
`gate_done` carrying per-run stats, and rows land in `gates.csv`.
`last_gate.drive` holds the gate waveform as `{x: seconds, y: level}` points,
and `last_gate.span_ms` / `achieved_ms` say how long the run was asked to last
and how fast the readback actually came back.

### What a gates.csv row says

A 3-gate row is only meaningful with the setup that produced it, so every row
carries both the sample and the run's parameters — one file, no side lookup, no
reading `events.log` to find out which unit was measuring:

| Group | Columns |
| --- | --- |
| sample | `run_id, iso, role, device, index, source_value, volts, amps, ohms, watts, t_s` |
| per sample | `gate_level` (what the gate actually held at that instant), `pulse_index`, `dt_ms` (spacing to the previous sample), `measured` (the response variable — amps when sourcing volts) |
| roles | `chan_smu` (source + measure), `gate_smu` (drive), `meas_func` (`CURR`/`VOLT`), `drive_mode` (`pulse`/`dc`/`sweep`), `read_mode` (`gated`/`continuous`) |
| channel setup | `chan_source, chan_level, chan_compliance` |
| gate setup | `gate_source, gate_compliance, wire` (`2W`/`4W`) |
| timing | `read_interval_ms` (asked for), `span_ms` (asked for, empty when none), `window_ms` (the stretch actually covered), `skew_ms` (start skew, gated pulse only) |
| pulse drive | `pulse_base, pulse_peak, pulse_width_ms, pulse_period_ms, pulse_delay_ms, pulse_aperture_ms, pulse_count` |
| sweep drive | `sweep_start, sweep_stop, sweep_points, sweep_dwell_ms` |

Columns a mode does not use are left empty rather than `0`, so a DC run cannot be
read as a 0 V pulse, and the run's mean spacing is the mean of `dt_ms` (the same
number `achieved_ms` reports over the websocket). `source_value` keeps the
mode's natural axis — elapsed seconds when the channel free-runs, the drive
level otherwise — while `t_s` and `gate_level` are the two columns a time trace
needs.

A run needs both units connected and refuses when the two cards report the same
instrument.

## Sessions: clearing and starting fresh

The Data tab's Session card carries three distinct actions:

| Action | What it does |
| --- | --- |
| New session | Opens a new folder of empty CSVs; the old folder and its files stay on disk |
| Clear data | Empties this session's `measurements.csv`, `sweeps.csv`, `pulses.csv` and resets its counters, keeping the same folder and id |
| Discard & start fresh | Deletes the session folder (files gone) and immediately opens a new, empty session |

Clear and discard both reset the device statistics, the cached last sweep/pulse
and the live plots, so the app starts collecting from zero; both ask for
confirmation and are refused with HTTP 409 while a stream, sweep or pulse is
running. Over the API: `POST /api/session/clear` and
`POST /api/session/discard?name=...`.

## Reports (PDF)

Every measurement can leave a document behind, not just a CSV. The Data tab's
**Reports** card has one button per record kind — live measurements, the last
sweep, the last pulse train, the last 3-gate run — and each one downloads a PDF
of that measurement:

**Export report (.pdf)** sits in the Session card of the Data tab and reports the
whole active session in one document: what it holds (rows of every kind, live
span, first and last sample), the bench, the runs inside it with their row
counts, the live-measurement statistics and trace, and a sample of the rows.
The per-kind buttons in the Reports card below it are for a single measurement.

| Section | What it holds |
| --- | --- |
| Contents | counts of every record kind, cards used, live span, first/last sample |
| Instruments and setup | each card's `*IDN?`, address, source level and compliance, 2W/4W |
| Runs in this session | every sweep, pulse and gate run: id, rows, cards, first/last sample |
| Statistics | per card and per quantity over the live measurements: n, min, max, mean, std |
| Trace | the live measurement response per card against elapsed time |
| Samples | the live rows themselves (first and last 20 when the session is longer) |

The numbers are computed from the same rows the table shows — never from the
live in-memory model — so a report and its CSV cannot disagree, and a report can
be produced after a run has finished, without touching the instruments.

Over the API:

```bash
# the whole active session, one PDF
curl -OJ http://localhost:8000/api/report/session

# the live session's measurements, one PDF
curl -OJ http://localhost:8000/api/report/measurements

# a specific sweep run, one card only
curl -OJ "http://localhost:8000/api/report/sweeps?run_id=8f2c1a44&device=A"

# the latest pulse train, with a shorter sample table
curl -OJ "http://localhost:8000/api/report/pulses?rows=20"
```

`kind` is `session`, `measurements`, `sweeps`, `pulses` or `gates`. Without
`run_id` the latest run of that kind in the session is reported; `device`
narrows to one card (`A`, `B`, or `A,B`); `rows` caps the sample table
(10–400). A report for a selection with no rows is refused with HTTP 404 rather
than producing an empty document — including an empty session. Each download is
written to `events.log` and the console.

The PDF is written by `report.py` itself — base-14 fonts, vector geometry, an
xref table — so neither the server nor the frozen desktop build gains a PDF
dependency. The layout is reviewed by rendering `python3 report.py out.pdf`,
which builds a synthetic sweep report from no instrument at all.

## Tests

```bash
python3 selftest.py      # driver checks against the mocks, exit 0 = pass
python3 apitest.py       # backend checks, boots its own mocks on spare ports
python3 gui_smoke.py     # Tk app end-to-end, needs the two mocks running
```

`apitest.py` covers connect, configure (including the 2W/4W round trip and
rejection of unknown modes), measure, streaming, sweep, pulse, SCPI console,
panic and the session exports, plus the PDF reports (media type, run scoping,
the `device` filter and the refusals).

## Real hardware

Give each instrument's LAN address (socket port 5025 is assumed):

```bash
python3 -m server.app --port 8000
python3 keysight_gui.py --address 192.168.1.42 --address-b 192.168.1.43
```

Every command sent to the instruments is echoed in the SCPI Console / console
log, and the backend serialises all instrument traffic on one lock so the UI
never blocks or interleaves commands mid-sweep.

## Session data

Each server start creates `data/sessions/<timestamp>/` containing
`measurements.csv`, `sweeps.csv`, `pulses.csv`, `events.log` and `meta.json`.
Download them individually or as a ZIP from the Data tab, or straight from
`/api/session/export/{measurements|sweeps|pulses|zip}`.
