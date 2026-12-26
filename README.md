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
| Pulse waveform read: many hard-timed samples inside every pulse, response against time | yes | — |
| Biphasic (alternating-polarity) train: +peak, -peak, … armed one pulse at a time with the peak flipped | yes | — |
| All-pulses view colours every marker by its pulse number, so the train reads as a sequence | yes | — |
| Isolate one pulse of the train (slider + prev/next) and filter a biphasic train to one polarity, so the waveform is a waveform again | yes | — |
| Pulse series: every pulse at its own period under the waveform overlay, so the run reads in the order it fired | yes | — |
| 3-gate measurement: one unit drives (pulse, DC or sweep), the other sources/measures | yes | — |
| Sweep the channel at a fixed gate bias (output curve), or the gate at a fixed channel bias (transfer) | yes | — |
| Continuous channel readback in the 3-gate run (time trace, 1 ms and up) | yes | — |
| Gate-drive and resistance plots next to the channel response | yes | — |
| DC or low-frequency AC drive per card (amplitude and frequency), sampled as a waveform | yes | — |
| Instrument filtering (aperture, auto zero, output low-pass) applied to every measurement | yes | — |
| Digital filtering of every sample — moving average, median or EMA — for the plots and readouts (the CSVs stay raw) | yes | — |
| PNG + CSV download of every plot — a measure with several charts leaves as one file | yes | — |
| SCPI console with per-command echo | yes | yes |
| Reboot a unit from the app: output off, `*RST`, fresh session, its settings re-applied | yes | — |
| Settings section: what the backend is running (version, pid, uptime, command line) and a restart of the backend itself — outputs off, buffered rows written, then it re-execs on the same port | yes | — |
| App preferences in one place: theme, default sample interval, forget every stored form | yes | — |
| Per-card instrument settings: high capacitance mode (read back from the unit), its self test (`*TST?`) and its self calibration (`*CAL?`), both with the output off first | yes | — |
| The B2901B user manual, one click from the Settings section | yes | — |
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
card is marked **waiting for a sample** and every readout on it stands at a
dash until a sample lands — a number measured under the previous setting is
never shown as if it answered the new one. **Switching the output on takes that
sample too** — energising is when a programmed level starts to mean anything,
and it used to be the one moment the panel did not follow.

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

**A live stream never re-arms a blind acquisition.** While the fallback is
active, the driver used to keep probing the dead path every few seconds to see
whether it had recovered. On this firmware that re-arm disturbs the source, and
the sample taken straight after it is a settling transient: at 0.1 V across an
open DUT the current came back 20–200× the steady value (up to 124 nA against
0.5 nA) once every retry interval — a spike in I, R and P that was never in the
circuit. Every one of the samples that followed a >0.2 s gap was such a
transient, against 3 % of the ordinary samples, and the gaps fell every ~4.6 s.
So a live stream now takes the fallback pair without touching the acquisition
(`probe=False`); the dead path is re-probed only by a spot request — Apply,
Measure once — i.e. when no trace is being recorded. A card that *is* answering
its triggered read is unaffected: there the `:READ?` is the sample, not a probe.

**A pair that contradicts the setting is not published either.** The same
firmware, after a timed run, answers `:READ?` with a *fraction* of its own
output — a 2 V source read back 1.02 V (and 0.06 V after a `*RST`) while
`:MEASure:VOLT?` on the same terminals read 2.000 V. That pair is not near zero,
so it used to be published as the DUT voltage and the panel disagreed with the
setting printed next to it. A source that is not on its limit holds its setpoint
at the terminals (lead drop and its own accuracy in between), so a pair that
misses the level by more than 10 % while the other quantity is nowhere near the
limit cannot have come from these terminals: it is rejected, V and I are taken
as two spot measurements, and the card says why. Sitting on the limit is the one
honest way to be far from the level, so that case is left alone — unless the pair
draws *more* than the limit, which no output can do.

The 0 V case is a setpoint like any other. It used to be skipped ("nothing to
compare against"), and that is exactly where a stale buffer showed up: a card
programmed to 0 V / 10 µA under a running AC drive published 4.9 V while
`:MEASure:VOLT?` on the same terminals read the 10 mV the setting implies — and
9.25–11.4 µA, at or above a limit the output cannot exceed. A voltage source at
0 V holds 0 V at its terminals (tens of mV of offset at most) unless the limit is
in force, so a pair 20 mV or more away from a 0 V setting is treated like any
other contradiction: spot measurements are taken instead and the card says why.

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

**A timer-armed burst measures on one fixed range** (it cannot re-range between
its own samples), and when the level is far below that range the answer for the
voltage element can be the range's own full scale instead of the terminal
voltage: a flat `-2.000000 V` on the 2 V range for a card sourcing 0.1 mV. That
is the limit answering, not a measurement, and published as one it draws a trace
and an R = V/I out of nothing. `smu_core.pinned_voltage()` recognises it (within
100 ppm of the range the burst reported via `:SENSe:VOLTage:RANGe?`, and only
when the card's own level is well below that range, so a 2 V reading on a 2 V
range is still a reading) and the voltage of such a sample becomes a missing
reading — the current of the same sample is real and is kept — with one console
line per run saying how many.
A burst's two elements are also read from **one combined `:FETCh:ARRay?`** and
split in `:FORMat:ELEMents:SENSe` order: fetched by element *name*, this
firmware can answer the buffer's first element for either name, which put
microamps in the volts column.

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
* **Mains pickup is an integration-window problem, not a sample-interval one.**
  Measured on a bench whose channel read 1.2 µA of 50 Hz at a 5 ms interval:
  the same wiring and bias with a **20 ms** aperture and a 25 ms interval read
  0.00 µA of 50 Hz (2.68 µA → 0.07 µA peak-to-peak). Slowing the interval alone
  does not help — at 100 ms the 50 Hz is simply aliased onto a DC offset and the
  wave disappears from the plot while the error stays in the numbers. A whole
  mains cycle (20 ms at 50 Hz, 16.7 ms at 60 Hz) is what cancels it, so a fast
  1–5 ms trace cannot reject mains at all: set the Filtering card's integration
  time to a mains cycle and keep the interval at 25 ms or more, or average many
  pulses with a period that is *not* a multiple of 20 ms (103 ms, not 100 ms),
  which is what stops every pulse from seeing the same phase of the mains.
* The footer reports the interval **achieved** from the elapsed time of the
  last burst, and warns when the instrument falls behind. If the firmware
  refuses the timer nodes the worker falls back to host pacing, logs why, and
  keeps streaming.

## Filtering

Two filters, because a B2900B has two very different kinds of noise control and
only one of them is built in. The **Filtering** card holds both; it sits in the
Source/Measure tab and in the 3-Gate tab (a gate run is filtered like every
other measurement), and everything it sets is in force for every measurement,
not just the one on screen.

### Instrument filter

What the SMU itself can do:

| Setting | SCPI | What it does |
| --- | --- | --- |
| Integration time (aperture) | `:SENSe:VOLTage|CURRent:APERture` (+ `:AUTO`) | how long the ADC integrates: 8 µs to 2 s. Longer = quieter reading, slower sample. `0` hands the choice to the instrument, which picks one that suits the range. |
| Zero cancel (null) | `:CALCulate2:NULL:ACQuire` + `:CALCulate2:NULL:STATe` | **Capture zero** stores the present reading as the offset and the switch subtracts it from later readings, so a fixed DC error (cable thermal EMF, front-end offset) disappears. Capture with the DUT at zero — output off, or a 0 V/0 A level. It is a stored number, not a continuous correction. |
| Output low-pass | `:OUTPut:FILTer` (+ `:FREQuency`, `:AUTO`) | analogue filter on the *source output*, 31.83 Hz to 31.83 kHz. It does not touch the reading — it changes what the DUT is driven with. |

### Mains rejection (50 / 60 Hz)

The bench's biggest noise source is usually not the instrument but the room: 50 Hz
(or 60) pickup from the mains, which a short integration merely aliases onto a DC
offset instead of removing. **Mains** in the Filtering card is a shortcut for the
one thing that actually nulls it: an integration window of a **whole mains cycle**.

| Control | What it does |
| --- | --- |
| 50 Hz / 60 Hz | the frequency the window is built for |
| Off / 1 / 2 / 4 cycles | how many whole cycles the window spans; **k cycles at f Hz is an aperture of k/f** |

One cycle at 50 Hz is 20 ms, so the setting *is* the integration time: the field
above goes read-only and shows `20.000 ms (1 × 1/50 Hz)`, and the aperture sent to
the instrument is that number (visible on the card: `:SENS:CURR:APER?` answers
`0.02`). The cost is the sample rate — 20 ms per reading — which is why the live
stream's interval has to be at least that long for the setting to mean anything,
and why a pulse drive, whose window must fit inside the pulse, still owns its own.

Two cycles reject the same frequencies and every harmonic of them; a window of
*half* a cycle rejects none of it (11.97 mV p-p of pickup survives a 10 ms window
where a 20 ms one leaves 0.00). The whole-cycle rule is arithmetic, not a filter
design: a sine integrates to zero over exactly one period.

There is deliberately no "averaging" entry: the B2900B accepts the conventional
`:SENSe:AVERage:STATe|COUNt|TCONtrol` commands and **ignores** them (its SCPI
reference lists them as "Ignored. Causes no action or response"). Digital
averaging therefore cannot be done in the instrument, which is what the second
block is for.

Nor is there an auto zero: `:SYSTem:AZERo` belongs to older SMUs. The B2900B
reference lists it only under "conventional commands — ignored", and a real unit
answers **-113 Undefined header** to it. That error sits in the queue and every
`:READ?` afterwards fails with a message about a command sent minutes earlier,
so the app sends filter lines **one at a time, after** the settings block, and
drops — permanently, with one log line — any mnemonic the instrument does not
implement. A filter this firmware lacks costs one warning, not the session.

The instrument side is refused with HTTP 409 while a run owns the cards — the
aperture is part of a pulse train's timing. A **pulse** run (2- or 3-gate) keeps
its own integration window, the one that has to fit inside the pulse, and takes
only auto zero and the output filter from here. A 3-gate run whose drive is
constant or swept takes all three: it measures with the integration time set
above, shortened to 80 % of the run's sample spacing (with a log line saying so)
when the spacing is tighter than that. Every other path gets all three, riding
along in the same message the settings go out in.

### Software filter

Applied by the backend to every sample it publishes, per card, on the V/I pair
*before* R and P are derived — averaging a ratio built on a near-zero current is
not the same number as taking the ratio of the averaged V and I.

| Mode | What it is | Suits |
| --- | --- | --- |
| Off | every sample passes through | raw data, fastest response |
| Moving | mean of the last N samples | white noise; the textbook smoother |
| Median | middle value of the last N | a trace with occasional spikes (contact bounce, a single glitch) that a mean would smear over N samples |
| EMA | exponential, newest sample weighted 2/(N+1) | a live readout that should move quickly but not twitch |

The window is 1–200 samples. A new mode or window starts from an empty history,
and every run (stream, sweep, pulse, gate) clears the filter on its way in, so a
trace is never smoothed with the tail of the previous one.

Where it applies: spot measurements, the live stream (host paced and timer
bursts), sweeps, pulse trains and 3-gate runs. The filtered numbers are the ones
published on the websocket, so the plots, the readouts and the statistics carry
them, and the panel subtitle says `· filtered (moving 5)` while a filter is on.

What it never touches is the record. Every CSV row — `measurements.csv`,
`sweeps.csv`, `pulses.csv`, `gates.csv` — carries the V/I pair the instrument
answered, unfiltered, plus the input pair that was in force at that instant, so
a session can be re-analysed long after the app is gone; the console says so once
per run while a filter is on, because the number on screen and the number in the
file deliberately differ then. `meta.json` records both the filter that was in
force and the rule itself (`"recorded": {"volts": "raw", "amps": "raw",
"software_filter": "display only", "input": [...]}`).

```bash
# what is in force, and what each card's digital filter is doing
curl http://localhost:8000/api/filters

# take the present reading as the instrument's null offset (DUT at zero!)
curl -X POST http://localhost:8000/api/filters/zero

# both blocks; either side may be omitted
curl -X POST http://localhost:8000/api/filters -H 'Content-Type: application/json' -d '{
  "hardware": {"aperture_s": 0.02, "auto_zero": true,
               "output_filter": true, "output_filter_hz": 500},
  "software": {"mode": "moving", "window": 5}
}'

# forget the samples the digital filter is holding
curl -X POST http://localhost:8000/api/filters/reset
```

`mode` is `none`, `moving`, `median` or `ema`; an unknown one is refused with
HTTP 400. `mock_b2901b.py --noise 0.05 --offset 0.002` gives a mock with a
ripple and a DC offset, which is how the filter checks in `apitest.py` can see
both blocks working.

## AC drive (low frequency)

The B2900B has **no AC source and no AC meter**: there is no `:SOURce:AC` and no
AC measurement subsystem in its command set. What its datasheet calls "DC to
low-frequency AC" is its list/AWG waveform generation plus sampling — you build
a waveform and read the response back point by point.

So **AC** here is the app stepping the source along a sine, one step per sample:
the sample clock *is* the waveform clock. That is honest about what is
happening (the instrument sees ordinary DC level changes) and it is what makes
a low-frequency AC measurement possible at all on this hardware.

| Control | Meaning |
| --- | --- |
| Drive: DC / AC | per card, in the Source/Measure tab and on the 3-gate channel card |
| Amplitude (peak) | added to the DC level: the source swings ± this, in the card's units (V or A) |
| Frequency | Hz (or mHz). The panel shows the **points per cycle** this works out to at the current sample interval |

The DC level field becomes the **offset** while AC is on. Each sample is taken
at the next phase, so the plots show the waveform directly (device A and B can
run at different frequencies), and R = V/I stays the ratio of that instant's V
and I.

**The source goes back to the DC level when the stepping stops.** The sine is
written onto the source, one point per sample, so the level left on the
instrument after the last sample is whatever phase came last — a fraction of a
volt (or amp) that has nothing to do with the level on the Source card. Stopping
the live stream, or switching AC off, puts every card that is no longer being
stepped back on **its own** programmed level and takes one fresh sample, so the
card's "programmed 0.5 V" and the voltage the terminals hold are the same number
again. A card still being stepped is left alone: its next sample sets the level.

**What the frequency can be.** One step per sample means the ceiling is set by
the sampling interval, not by the instrument: at 100 ms you get 5 points per
cycle at 2 Hz, at 50 ms you get 20 points per cycle at 1 Hz. Below four points
per cycle the panel warns — the trace aliases and the "sine" is a rumble.

**Above a couple of hertz, drive it as a square wave instead** (Pulses tab →
Read **Both phases (AC)**). The pulse generator is clocked by the instrument, so
the excitation frequency is `1 / period` and does not depend on how fast the app
can poll: a 10 ms period is 100 Hz, a 1 ms period is 1 kHz, a 0.1 ms period is
10 kHz — which is the ceiling, because half of it is the generator's 50 µs
minimum pulse width. Base and peak are the two phases, the pulse is centred in
its period, and the acquire timer reads at half the period, so one reading lands
at the middle of each phase — `2 × cycles` readings, one arm, no host pacing. The
run reports the amplitudes (`V ac`, `I ac`) and their ratio `R ac`, which is what
the DUT presents at that frequency. See "Pulse waveform read" for the timing and
its limits.

### The same wave inside a 3-gate run

The 3-gate tab's measuring card can carry the square wave too — **AC on the
measuring card → Wave: Pulse (square)**. Two shapes come out of it:

| Gate drive | What the run does | What you get |
| --- | --- | --- |
| Constant (`mode: dc`) | one instrument-timed block of `count` cycles on the channel card, gate held at `base` | one `V ac` / `I ac` / `R ac` for that gate bias, two readings per cycle in the trace |
| Sweep of the gate (`sweep_target: gate`) | one block of `chan_ac_cycles` cycles per gate step, the train programmed once and re-armed | one AC block per step: `R ac` against gate bias — the AC transfer curve |
| Gate pulse train (`mode: pulse`) | one channel wave running across the whole train, `train / period_ac` cycles; every reading labelled with the gate level it landed in | two blocks — `R ac` inside the gate pulse and `R ac` between pulses — from one run |
| Continuous (`read_mode: continuous`) | the wave's own train *is* the acquisition: the app reads it out at `read_interval_ms`, so the trace is the wave, sampled 4–∞ points per cycle | the time-domain picture of the AC measurement: drive and response as they actually happen, each sample stamped with the half of the wave it integrated over |

The pulse-train case has one condition, and it is arithmetic: **at least five AC
cycles must fit inside the shorter gate phase**. A cycle that straddles a gate
edge integrates across two gate levels and reports neither, so a request with too
few cycles is refused with the frequency that would work (`at 10 Hz gate phase =
50 ms, the wave needs ≥ 100 Hz`). The gate phase is `min(width, period − width)`.

The trace needs its interval to resolve the cycle: a 10 ms wave at a 100 ms
interval is a tenth of a point per cycle, so the run is refused with the interval
that would work (at most `1 / (4 f)`). And the channel's compliance has to cover
the peak of the wave — a ±0.2 V wave into 200 Ω wants 6 mA, so a 1 mA limit pins
the trace flat at 1 mA with the voltage collapsed, which is the limit doing its
job rather than a broken trace.

The sine, by contrast, is stepped once per sample by the app and can only follow a
constant gate read one point at a time — so the Wave selector comes first and the
DC/AC toggle unlocks only for a shape that can ride the drive on screen.

Over the API: `chan_ac: true`, `chan_ac_mode: "pulse"`,
`chan_ac_amplitude`, `chan_ac_frequency`, and `chan_ac_cycles` (per step, for a
sweep). The gate card is never touched by it — it already holds the level the
run programmed — and the run's `finally` hands both cards back on their own
source/measure settings, as every 3-gate run does.

Two limits are the same as the standalone read: the excitation frequency is
`1 / period` up to **10 kHz** (half a period cannot be narrower than the
generator's 50 µs), and the integration time is the Filtering card's, clamped to
the shorter of the two phases. The combinations that cannot carry it are refused
by name: a gate pulse train (both cards would own an instrument-timed drive and
the gate level would move under every cycle), a channel sweep (the channel's own
level is the swept variable) and a free-running readback.

**Where AC applies.** Spot measurements and the live stream (which falls back to
host pacing when a card is on AC — a timer burst cannot change the level between
samples). In the 3-gate tab it applies to the **measuring card only**. A *sine*
needs the drive constant and the channel read one point at a time (Constant +
Per drive); a **square wave** (Wave: Pulse, below) is clocked by the instrument,
so it rides a constant gate (one block of cycles) **or a gate sweep** — one block
per step, which gives R at the excitation frequency against gate bias, the AC
version of the transfer curve. Neither belongs on a gate pulse train (two
instrument-timed drives, with the gate moving under every cycle) or on a channel
sweep (the channel's own level is the swept variable); the API refuses those
with HTTP 400 and names the card. The gate driver never carries a sine:
its level is what the run programs (the constant level, the sweep, the pulse
train), so a request for AC on that card is refused by name rather than dropped
— a gate run measures the DUT, not the generator it is driving it with. The tab
greys the AC option out in the setups that cannot step it, says why under the
selector, and puts the fix ("Switch to Constant + Per drive") one click away;
DC stays clickable, so a sine left on from another tab can be turned off without
changing the drive.

```bash
# per card: on, 0.2 V peak, 1 Hz
curl -X POST http://localhost:8000/api/ac -H 'Content-Type: application/json' \
  -d '{"device": "A", "enabled": true, "amplitude": 0.2, "frequency": 1.0}'

curl http://localhost:8000/api/ac        # what each card is set to
```

The 3-gate run carries the channel's AC setting with it
(`chan_ac`, `chan_ac_amplitude`, `chan_ac_frequency`), so the panel state is the
one the run uses; afterwards it stays as that card's bench setting.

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

## Pulse waveform read (time domain)

The Pulses tab reads a pulse train in one of three ways. The choice is the **Read**
selector at the top of the Pulse generator panel; over the API it is
`read_mode: "waveform" | "per_pulse" | "ac"`.

| Read | What the instrument does | What you get |
| --- | --- | --- |
| Per pulse | `count` acquire points spaced by the period, each landing at `delay + (width − aperture)/2` inside its own pulse, while the transient layer steps the source | one number per pulse: what the pulse delivered |
| Waveform (default) | one pulse per `:INITiate`, each with a hard-timed burst (`:TRIGger:ACQuire:COUNt N`, `:SOURce TIMer`, `:TIMer <interval>`, `:DELay <window start>`) | `N` readings per pulse, each stamped with where in the pulse it sits: the edge, the settle, the tail |
| Both phases (AC) | one arm for the whole train: `2 × count` acquire points at half the period, the pulse centred in its period (`:SOURce:PULSe:DELay = (T − W)/2`) | one reading at the middle of the high phase and one at the middle of the low phase per cycle, plus the amplitudes and `R ac` |

### Pre-pulse and post-pulse series (measuring time)

A waveform read can name its three measuring windows rather than one total: **Pre**
and **Post**, in ms. Both measure *around* the edge and neither moves it — the
pulse stays where **Delay** puts it:

- `pre` is the `Pre` ms that **end** at the rising edge: `[delay − pre, delay)`
- `pulse` is `[delay, delay + width)`
- `post` is the `Post` ms that **start** at the falling edge: `[delay + width, delay + width + post)`

The capture still begins at the transient trigger, so the edge has to sit at
least `Pre` into it (`Delay ≥ Pre`) — otherwise there are no samples before the
edge and the API says so rather than shrinking the window. The **Window** field
shows the total the capture resolves to (`delay + width + post`) and is disabled
while either window is set; `pre + width + post` has to fit inside the period.

The run reports a mean and the measuring time for each window, per card:

| window | what it measured | in the CSV |
| --- | --- | --- |
| `pre` | the base level before the edge — the baseline a pulse is compared against | rows with `delay − pre ≤ t_ms < delay` |
| `pulse` | inside the pulse, the settle included | rows in `[pre, pre + width]` |
| `post` | the recovery after the falling edge | rows after that, for `Post` ms |

Over the API: `pre_ms` and `post_ms` next to `read_mode: "waveform"`; the reply
carries `series.<card>.windows` with `pre`/`pulse`/`post`, each `{n, mean, min,
max, ms}`. The old single-total behaviour is unchanged when both are 0 (the window
is then the whole period, starting at the trigger).

### The same three windows in 3-Gate

The 3-Gate card takes **Pre series** and **Post series** (ms) next to the pulse
fields, measured **outside the train**: `pre` of baseline before the *first*
pulse, `post` of recovery after the *last* one. The run is exactly

```
pre  +  count × period  +  post
```

and the gate train is held back by `pre` while the channel is already sampling,
so the opening `pre` ms really are baseline rather than a guess. A gated read is
one integrated point per pulse and cannot hold three windows, so filling either
field switches the channel readback to **Continuous**.

| window | what it covers | rows |
| --- | --- | --- |
| `pre` | baseline before the train starts | `t < pre` |
| `pulse` | the high phases of the whole train | inside `[pre, pre + count·period)`, gate at peak |
| `post` | recovery after the train ends | `t ≥ pre + count·period` |

For a 100 ms pulse, a 1000 ms period, 4 pulses, Pre 200 ms and Post 300 ms the
run is 4.5 s: 900 samples at 5 ms, of which 40 are baseline, 78 are in the
pulses and 60 are recovery — all 100 base rows labelled base, none of the
train's pulses bleeding into them. The pre window may be longer than the period;
it is baseline, not a window inside a cycle.

Refused, with the numbers: windows without the Continuous readback, a read
interval that leaves fewer than two samples in the shortest window, and windows
on a drive with no pulse edge (constant or swept gate). The read interval goes
down to 20 µs, the timer floor.

`series.channel.windows` holds `{n, mean, min, max, ms}` for each, and the summary
card shows all three beneath the mean.

**Both phases is the square-wave AC read**, and it exists because the host-paced
sine cannot go above a couple of hertz. The pulse is centred so that reading `j`
lands `(j+1) · T/2` after the trigger — the centre of the high phase for even `j`
and of the low phase for odd `j`, for *any* duty cycle — so the frequency is the
pulse period and the whole train is one instrument-timed acquisition. Two
consequences worth knowing:

- **The pulse width floor is what caps it: 50 µs, measured on firmware 5.0.2029**
  (`:SOUR:PULS:WIDTh? MIN`). Half a period of a 50 % wave cannot be narrower, so
  **10 kHz is the top of this mode** — 50 µs wide, 100 µs period — and the
  acquire timer's own 20 µs floor (25 kHz at two readings a period) never binds.
  Both are refused at the boundary with the number named.
- The integration time must fit inside the phase it measures (the shorter of
  the high and low halves). A wider one is clamped — a reading that integrated
  across both phases would report their average, not the amplitude. At 10 kHz
  that means an aperture of 50 µs at most, and 20–25 µs is the useful choice:
  it leaves settle time either side of the window and still averages the phase.

The run's rows carry `pulse` (cycle), `sample` (0 = one phase, 1 = the other) and
the level in force, so the CSV holds the whole square wave. The summary
(`V ac`, `I ac`, `R ac`) is the mean of each phase and the ratio of the two
differences; amplitudes are magnitudes, since which parity lands on the high
phase depends on the instrument's timestamp convention and a magnitude does not
care.

The *acquire* count is what decides how many readings a run produces — measured
on firmware 5.0.2029, a 5-pulse train programmed with `:TRIGger:TRANsient:COUNt
5` and `:TRIGger:ACQuire:COUNt 1` answers **one** reading, not five: the
transient layer steps the source, it does not multiply measurements. So a
per-pulse train asks for `count` acquire points at `:TRIGger:ACQuire:TIMer =
period`.

The burst is instrument-clocked (20 µs floor), but the *pulse rate* is paced by
the host, not by the instrument's timer. Measured on firmware 5.0.2029: the
acquire layer's count is the whole acquisition, not points per trigger — one
`:INITiate` yields exactly one pulse's burst and the transient count is then
ignored, so `:TRIGger:TRANsient:COUNt > 1` with a multi-point acquire stops after
the first pulse. Arming one pulse at a time is the only way to get N samples out
of *every* pulse, and the firmware's arm+fetch takes ~50 ms, so a waveform read
runs at roughly 20 pulses per second. A period shorter than that is stretched
(the run logs how many pulses were affected); the timing *inside* each pulse is
unaffected, which is what the waveform plot is made of.

The window covers the whole period by default — the pulse, the base level either
side of it and the recovery after the falling edge, which is what a pulse train
looks like on a scope. It always starts at the pulse trigger and cannot start
later: measured on firmware 5.0.2029, the acquire layer on its own timer begins
its burst at the transient trigger and ignores `:TRIGger:ACQuire:DELay` (a single
acquire count honours it, a multi-point timer burst does not). Set **Window** to
a shorter value to zoom into the pulse itself; it is clamped to one period, since
a burst that ran past the next trigger would swallow it. Reading `j` lands
`(j + 1)` intervals after the trigger, because the acquire timer ticks first and
samples after it — the same thing the instrument's own `TIME` element reports
(0.99 ms, 1.99 ms, … at a 1 ms interval).

**Interval** has a floor of 20 µs on this firmware (10 µs is answered with
`-222 Data out of range`), and the integration time is narrowed to the interval,
since a reading cannot integrate longer than the spacing it has to fit in.

Every reading carries `t_ms` (time since the pulse's trigger), `pulse` and
`sample`, so all pulses of the train land on one time axis: the traces overlay
into the shape of the response rather than one point per pulse. **All pulses**
draws every reading, **Mean** averages each position inside the pulse across the
train (the shape with the pulse-to-pulse scatter averaged out). The stats card
scores in-pulse samples only — the samples taken at the base level between
pulses would otherwise drag the mean down and make σ describe the train instead
of the response.

In **All pulses** the marker colour is the **pulse number**: the first pulse is
teal, the last amber, and the ramp is shown under the plot. Forty overlaid
pulses are otherwise a blur, and the two questions worth asking of a train —
does the shape drift from the first pulse to the last, and which pulse does that
stray point belong to — are both questions about the sequence. The colour
survives the PNG export, because the export is the same renderer at 2x.

The view selector has three positions, and the third one exists because a
train is also a *series of individual pulses*:

| View | What it draws |
| --- | --- |
| **All pulses** | every reading, markers coloured by pulse number (the scatter) |
| **One pulse** | a slider and prev/next buttons walk the train; the selected pulse is drawn as a joined line, because a single pulse is a time series again |
| **Mean** | each position inside the pulse averaged over the pulses still selected |

Below them is the **Pulse series**: the same readings with every pulse at the
place it actually fired — pulse *k* drawn at *k* × period plus its own time axis,
so the run reads left to right in the order it went out, drive above response.
That is the other half of the picture: the overlay answers *what does a pulse
do*, the series answers *what did the train do* (drift, dropouts, and the
alternation when there is one), and both come from the same rows. The series
plots join their points, because time only increases once the pulses stop being
overlaid on top of each other.

On a **biphasic** train the panel also offers **± / + / −**: overlaying a positive
and a negative response on one axis gives a symmetric blur in which neither
transition is readable, and the *Mean* of +peak and -peak pulses averages to
zero by construction. Filtering to one polarity fixes both, and the selection is
repeated in the panel subtitle (`· pulse 4 of 10`, `· negative pulses only`) so a
screenshot says what it is showing. The drive trace follows the same selection —
isolating one pulse must not leave the other pulses' levels drawn over it.

`pulses.csv` carries the same three columns (`t_ms`, `pulse`, `sample`), so a
waveform capture is one row per reading, not one row per pulse.

Over the API:

```bash
curl -X POST http://localhost:8000/api/jobs/pulse -H 'Content-Type: application/json' -d '{
  "source": "VOLT", "base": 0, "peak": 0.5,
  "width_ms": 1, "period_ms": 10, "delay_ms": 0.5,
  "aperture_ms": 0.1, "compliance": 0.01, "count": 100,
  "read_mode": "waveform", "window_ms": 2, "interval_ms": 0.05
}'
```

`interval_ms` is in milliseconds (0.05 = 50 µs). The caps are 5000 readings per
pulse and 200 000 per run; a window longer than the period or an interval under
20 µs is refused with HTTP 400 before anything is armed.

### Alternating polarity (biphasic stimulation)

**Alternate polarity** turns the train into +peak, -peak, +peak … — one pulse of
each sign. The B2900's pulse shape has a single programmed peak, so a biphasic
train cannot be one armed run: each pulse is armed on its own and
`:SOUR:{func}:TRIGgered` is rewritten (and read back) between arms. That is the
same host-paced loop a waveform read uses, so the pulse *rate* becomes
host-paced (about 20 per second) while the samples inside each pulse stay
instrument-clocked. A period shorter than that pacing is reported as stretched,
as it is for a waveform read.

Everything follows the flip: the drive trace is drawn alternating, each row
carries the level in force (`level` = ±peak for that pulse), and the response
inverts with the drive, which is what makes a biphasic capture readable instead
of looking like a fault. An AC read already swings between base and peak, so
the pair is refused with HTTP 400 rather than one of them being ignored.

```bash
curl -X POST http://localhost:8000/api/jobs/pulse -H 'Content-Type: application/json' -d '{
  "source": "VOLT", "base": 0, "peak": 0.5, "width_ms": 1,
  "period_ms": 5, "delay_ms": 0.2, "aperture_ms": 0.1,
  "compliance": 0.02, "count": 20, "alternate": true
}'
```

One detail worth knowing if the mock is ever changed: an arm's answer can hold
more than one reading (the `:ABORt` that cancels the previous arm leaves its
pair in the buffer). A paced run takes the *newest* one per arm; keeping both
shifted every later pulse by one, which showed up as a biphasic train whose
levels were right and whose numbering was not.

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
| Sweep · Gate (transfer) | constant drive stepped `start` → `stop` over `points`, `dwell_ms` at each step | one point per gate step, held at its own level |
| Sweep · Channel (output) | holds a fixed bias (`base`) for the whole run | ramps its own level `start` → `stop` over `points`, `dwell_ms` at each step, reading at every step |

The two sweeps answer different questions from the same wiring. **Gate ·
transfer** is the classic `I_d–V_g` — the channel sits at a bias and the gate
walks. **Channel · output** is the I–V sweep tab's measurement with a gate bias
on the DUT: the source-measure card ramps its own level and the gate stays put,
which is the `I_d–V_d` family (one curve per gate bias). It plots like the I–V
sweep — response against the swept level, with the resistance from the same V/I
pair underneath — and reads one point per step, so its read mode is `gated` by
construction (a continuous readback is refused over the API, and the tab hides
the choice).

Over the API the mode is `mode: "sweep"` plus `sweep_target: "gate" | "channel"`;
`start`/`stop`/`points`/`dwell_ms` are in the swept card's units, and a channel
sweep takes the gate bias from `base`.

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

### Reading the run: over time, or against the swept level

Pulse and constant runs are plotted **over time**: every point carries the
instant it belongs to — the centre of the integration window
(`k × period + delay + width / 2`) for a pulse run, the moment of the read for a
constant drive — so a per-pulse run is a trace along the pulse train instead of
every point stacked on one gate level. Continuous readback is a time trace for
the same reason.

A sweep opens as a **curve against the swept level** — the way the I–V sweep tab
reads — with **Plot against: Time | Level** to flip back:

| Run | x of the curve | Curve |
| --- | --- | --- |
| Sweep · Gate (transfer) | the gate level the step applied | channel response vs gate level (`I_d–V_g`) |
| Sweep · Channel (output) | the channel level the step applied | channel response vs channel level (`I_d–V_d` at a fixed gate bias) |

Three plots, so a feature in one can be matched to the others:

| Plot | What it shows |
| --- | --- |
| Gate drive | the waveform in force (violet): one edge pair per pulse, or the stepped gate level |
| Channel response | the measured quantity the source-measure unit reads |
| Resistance | R from each point's *measured* V/I pair, linear or log |

Pulses keep their programmed shape (the instrument clocks the train, so the
nominal period is the truth); a stepped gate drive is drawn from the achieved
sample times, because a dwell plus a read never lands on the nominal schedule.
A channel sweep holds the gate flat, so its drive trace is a straight line at
the bias — drawn only in the time view, where "when" is the question.

### The run borrows the cards, it does not keep them

Both cards carry their own source/measure setting — the function, level, limit
and range the **Source / Measure** tab applied to them. A 3-gate run programs
them for its own purpose (the channel at `chan_source` / `chan_level` /
`chan_compliance`, the driver with the gate waveform), and when it ends it
re-applies that own setting to both cards before it returns. Without that, the
run would leave the source-measure card sourcing the gate tab's channel level
with the gate tab's limit: the Measure panel would still read "0.5 V, 20 mA
limit" while the instrument sat at 1 mA / 2 V, and the next **Measure** would
answer under the gate's setting — one measurement type overriding another. The
sensing mode (2W/4W) stays as the run set it, because the wiring is one bench
fact the tabs follow, not a per-measurement choice.

The hand-back is logged (`3-gate: handed back to source/measure (…)`), and the
run still honours `output_off`: with it on, both outputs are switched off after
the cards have been restored; with it off, the DUT stays driven — now at the
level the Source / Measure tab shows.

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
| inputs | `chan_v_set, chan_i_set, gate_v_set, gate_i_set` — what each card's source was told to hold at this sample (the function is `chan_source` / `gate_source` below) |
| per sample | `gate_level` (what the gate actually held at that instant), `pulse_index`, `dt_ms` (spacing to the previous sample), `measured` (the response variable — amps when sourcing volts) |
| roles | `chan_smu` (source + measure), `gate_smu` (drive), `meas_func` (`CURR`/`VOLT`), `drive_mode` (`pulse`/`dc`/`sweep`), `read_mode` (`gated`/`continuous`) |
| channel setup | `chan_source, chan_level, chan_compliance` |
| gate setup | `gate_source, gate_compliance, wire` (`2W`/`4W`) |
| timing | `read_interval_ms` (asked for), `span_ms` (asked for, empty when none), `window_ms` (the stretch actually covered), `skew_ms` (start skew, gated pulse only), `aperture_ms` (the integration time the run measured with — empty when the instrument picked one) |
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

## Settings: what the server is, and restarting it

The Settings tab reports the backend process the page is talking to — version,
pid, uptime, the address it was started on, the data directory, the session it
is writing and the command line a restart would run — and carries the two
app-side settings that belong to the browser rather than the bench: the theme
and the sample interval Source / Measure opens with.

**Restart server** is the server's reboot, not the instrument's (that is the
per-unit Reboot on the Connection card, which is an `*RST`). It switches every
output off, stops a running job, writes the rows still buffered for the CSV,
closes the session, and then `execv`s itself with the same command line, so the
port and the address come back unchanged:

```bash
curl -X POST http://localhost:8000/api/server/restart
# {"restarting": true, "pid": 145217, "command": [".../python", "-m", "server.app", ...]}
```

The answer is sent *before* the process is replaced (the re-exec waits 0.5 s on
its own thread), so the page gets a reply instead of a dropped request and then
watches the websocket come back. Two things do not survive it, and the panel
says so: the app's links to the units (connect each card again — the sidebar
remembers the addresses and Apply re-programs the settings) and the session id
(a restart opens a new one; what was measured before it stays in its own
folder, complete). The uptime resetting is the proof it really happened: an
exec keeps the pid, so the pid alone would look unchanged.

A server started with `--reload` is refused with HTTP 409 — in that mode the
process serving the app is uvicorn's worker, not the one that owns the command
line, so the app cannot restart it safely and will not guess.

## Instrument checks: high capacitance mode, self test, self calibration

The Settings section's Instrument card drives the card's own settings, one unit
at a time (each card keeps its own mode and its own result — they are
instruments, not channels of one).

**High capacitance mode** measures a large capacitive load without the SMU
oscillating into it. It is a *measurement* setting: it slows the current
measurement down, so it is off unless a big capacitor is what is on the bench.
The app asks the card for the mode before offering the switch, and names the
mnemonic that answered underneath it.

That mnemonic is *discovered, not assumed*: B2900B firmware does not spell the
same command out everywhere, so `smu_core` asks each known candidate for its
state (`:SENS:CURR:HCAP?`, `:SYST:HCMODE?`, `:SYST:HCAP?`) and only ever writes
to one that answered. An unknown header costs one `-113` and changes nothing;
a write to a header that exists but means something else could move a setting
nobody asked for, which is why the write never comes first. The probe waits two
seconds per candidate and is cached per session (and re-run when the app is
pointed at a different unit, because the mnemonic belongs to the firmware). A
unit that answers none says so, and the panel says to set it on the front
panel — it does not show a switch that does nothing.

**Self test** (`*TST?`) and **self calibration** (`*CAL?`) answer a *result
code*, not a boolean: 0 is a pass, anything else is a failure the unit reports
by bit. Both are shown with the code, the command and how long the instrument
took; a failing code is a result, not an API error, so the panel reports it
instead of an "action failed" toast. Before either runs, every output on that
card is switched off — a check is never run into a driven DUT — and it is left
off afterwards, with the card's own source/level/compliance/wire re-applied
because a calibration is entitled to reset what it likes:

```bash
curl -X POST http://localhost:8000/api/devices/A/hcap     -d '{"on": true}' \
     -H 'Content-Type: application/json'   # {} reads it without touching it
curl -X POST http://localhost:8000/api/devices/A/self-test
curl -X POST http://localhost:8000/api/devices/A/self-cal
# {"pass": true, "code": 0, "command": "*CAL?", "seconds": 41.2, "reapplied": true, ...}
```

The card's `hcap`, `hcap_command`, `self_test` and `self_cal` all appear in
`/api/state`, so the panel still shows the last verdict after a tab switch (a
calibration is not cheap to repeat).

The **User manual (PDF)** button opens the B2901B manual from RS Components at
<https://docs.rs-online.com/b25d/A700000008123780.pdf>.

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

## Saving a plot (PNG + CSV)

Every measurement panel — live, I–V sweep, pulses, 3-gate — carries a **PNG**
and a **CSV** button next to its plot controls. They export the measurement the
panel is showing, and a measurement that is drawn as several charts leaves as
one file, not one per chart:

| Measure | PNG | CSV |
| --- | --- | --- |
| Live | every buffered trace (device A and B) over elapsed time | one row per sample per card: time, elapsed, V, I, R, P, at_limit |
| I–V sweep | both cards, forward and reverse legs as separate traces | one row per point per card per leg |
| Pulses | measured value per pulse, both cards | one row per pulse per card |
| 3-gate | gate drive, channel response and resistance stacked in one picture | one row per point: index, t, gate level, V, I, R, measured |

The 3-gate picture is the reason the export works this way: the drive that
caused a bump, the response itself and the R from the same V/I pair are one
measurement on one time axis, so they are saved as one PNG with a caption per
chart and one CSV with a column set that covers all of them. The drive chart is
left out when the tab is plotting against the gate level instead of time,
because there it would be a vertical line.

The PNG is not a screenshot: `web/src/lib/plotRender.ts` draws both the page and
the export, and the export re-renders the same series at 2x on a fixed 1240 px
canvas with a heading, the run's provenance (run id, cards, interval, points)
and a legend per chart. It follows the active theme, so a light-mode export is
readable on paper. Files are named after the measure and the moment —
`live-ohms-20261221-103312.png`, `gate-17a676c9-20261221-103344.png` — so two
downloads never overwrite each other.

Two limits worth knowing. The live PNG and CSV hold what the plot holds: the
newest 1500 samples per card of the in-memory buffer, which is what the chart on
screen is showing. The complete history is in the session CSV and the Data tab
(`live-buffer-*.csv`, `measurements.csv`). And the export happens in the
browser, with no server round-trip, so it works the same in the desktop build.

## Tests

```bash
python3 selftest.py      # driver checks against the mocks, exit 0 = pass
python3 apitest.py       # backend checks, boots its own mocks on spare ports
python3 gui_smoke.py     # Tk app end-to-end, needs the two mocks running
```

`apitest.py` covers connect, configure (including the 2W/4W round trip and
rejection of unknown modes), measure, streaming, sweep, pulse, the channel
sweep, SCPI console, panic and the session exports, plus the PDF reports (media
type, run scoping, the `device` filter and the refusals). The AC checks drive a
1 Hz sine through a card and require the samples to reach both extremes and
cross the offset twice (a full cycle), the 3-gate channel to follow the same
drive, and the pulse/sweep combinations to be refused. The filter checks run
the digital filter directly (moving / median / EMA arithmetic, reset, off) and
then against a mock started with `--noise`/`--offset`: the raw scatter has to be
visible, the moving average has to tighten it, auto zero has to remove the
offset, and the aperture / auto zero / output filter have to arrive on the
instrument.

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

### Every row is an input/output pair, and always raw

Two rules hold for all four CSVs, whatever is on screen:

* **The measured columns are the instrument's own answer.** `volts` and `amps`
  are what the SMU replied, `ohms`/`watts` are derived from that pair. The
  software filter (moving average, median, EMA) is a viewing aid: it shapes the
  readout and the curve, never a row, so a session can be re-analysed without
  the app in the loop. `meta.json` says so in its `recorded` block, and the
  console repeats it once per run while a filter is on. The hardware filters
  (aperture, auto zero, output low-pass) are a different thing: they are how the
  instrument took the sample, and are part of the measurement.
* **The input columns say what was applied.** `src_func` is `VOLT` or `CURR`;
  `v_set`/`i_set` are the pair the source was told to hold — the level in force
  on the sourced quantity, and the compliance limit on the other. A DUT held at
  1 V with a 10 mA limit is driven by both numbers, so both are recorded. While
  the AC drive is stepping the source, `v_set` (or `i_set`) carries the
  instantaneous level the sine wrote for that sample, not the DC level it rides
  on. A card whose output is off writes empty input cells: nothing is applied
  then.

| File | Columns (after the new ones) |
| --- | --- |
| `measurements.csv` | `timestamp, iso, device, volts, amps, ohms, watts, src_func, v_set, i_set` |
| `sweeps.csv` | `run_id, iso, index, device, source_value, volts, amps, ohms, watts, src_func, v_set, i_set` |
| `pulses.csv` | `run_id, iso, device, index, source_value, volts, amps, ohms, watts, t_ms, pulse, sample, src_func, v_set, i_set` |
| `gates.csv` | as the table above, plus `chan_v_set, chan_i_set, gate_v_set, gate_i_set` |

In a sweep or a pulse train `v_set` repeats `source_value` (the level the run
programmed) and the other column carries the run's compliance; a waveform read
records the level in force *at that sample* — `pulse_peak` inside the pulse,
`pulse_base` between pulses — which is what makes the input trace as dense as
the response. A gated 3-gate run never reads the driving unit, so
`gate_v_set`/`gate_i_set` are the only record of what drove the DUT.

The live stream's rows carry exactly the same three columns, so
`measurements.csv`, the live-buffer export and the live PNG's CSV all describe
the same measurement the same way.
