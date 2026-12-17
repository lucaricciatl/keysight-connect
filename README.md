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
| 2-wire / 4-wire (local / remote Kelvin) sensing | yes | — |
| Live V, I, R, P readouts with min/max/mean/std | yes | yes |
| Continuous streaming, every sample in a session CSV | yes | — |
| Fast sampling down to 1 ms (instrument timer bursts) | yes | — |
| Synchronised I–V sweep across both units | yes | yes |
| Sweep direction: forward, reverse, or double (up + back down) | yes | — |
| Hardware-timed pulse train | yes | — |
| 3-gate measurement: one unit drives (pulse or DC), the other measures | yes | — |
| SCPI console with per-command echo | yes | yes |
| CSV / ZIP session export | yes | — |

Both units can be driven in lockstep with a BUS trigger; if an instrument
refuses BUS triggering the code falls back to parallel triggering and says so
in the log.

## Files

| Path | Purpose |
| --- | --- |
| `smu_core.py` | GUI-free SCPI/VISA layer: connect, source, measure, sweep, pulse, 2W/4W sensing, BUS-triggered sync |
| `server/app.py` | FastAPI backend: REST under `/api/…`, live websocket on `/ws`, serves the built front-end |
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

## Fast sampling (1 ms)

The continuous measurement runs in one of two pacing modes, chosen from the
interval alone:

| Interval | Pacing | What happens |
| --- | --- | --- |
| ≥ 20 ms | host paced | one `:READ?` per tick, as always |
| < 20 ms (e.g. 1 ms) | timer bursts | the instrument is armed for 250 samples with `:TRIGger:SOURce TIMer`, `:TRIGger:TIMer <interval>` and `:TRIGger:COUNt`, then the whole array is fetched with `:FETCh:ARRay:VOLTage?` / `:CURRent?` |

A LAN round trip is ~1–3 ms, so polling cannot give 1 ms spacing; letting the
instrument's own timer do it can, and every sample is timestamped from that
timer (not from when the reply arrived). Two consequences worth knowing:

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
hardware-timed pulse train, or a constant level) while the other SMU biases the
channel and measures it. Pick which card drives with **Driver**; the other card
is the measuring side.

Two drive modes:

| Mode | Driver | Measuring SMU |
| --- | --- | --- |
| Pulse | base level, one pulse per period, `count` pulses | one point per pulse, integrated inside the pulse |
| Constant | a fixed V or I for the whole run | one point every `interval_ms` |
| Sweep | constant drive stepped `start` → `stop` over `points`, `dwell_ms` at each step | one point per gate step |

Sweep mode is the transfer characteristic: the gate walks a linear range while
the channel sits on its own bias, and the plot is drawn against the gate level
(the CSV carries it as `source_value`, the websocket frame as `x`) rather than
the point index.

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

```jsonc
POST /api/jobs/gate
{
  "gate": "A",            // card that drives: "A" | "B"
  "mode": "pulse",        // "pulse" | "dc"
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

Points stream over the websocket as `gate_point` (role `channel`), the run ends
with `gate_done` carrying per-run stats, and rows land in `gates.csv`
(`run_id, iso, role, device, index, source_value, volts, amps, ohms, watts`).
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

## Tests

```bash
python3 selftest.py      # driver checks against the mocks, exit 0 = pass
python3 apitest.py       # backend checks, boots its own mocks on spare ports
python3 gui_smoke.py     # Tk app end-to-end, needs the two mocks running
```

`apitest.py` covers connect, configure (including the 2W/4W round trip and
rejection of unknown modes), measure, streaming, sweep, pulse, SCPI console,
panic and the session exports.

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
