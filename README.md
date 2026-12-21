<p align="center"><sub>You're reading the README for people. AI agents: read <a href="AGENTS.md">AGENTS.md</a>.</sub></p>

<p align="center">
  <img src="docs/img/hero.svg" width="100%" alt="colmi-ring-tools (the crt command), a Python command-line tool that gets a Colmi R09 or R12 ring's data onto your own PC over Bluetooth LE. It sends only allow-listed commands.">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3fb950?style=for-the-badge&labelColor=161b22" alt="License: MIT"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.14%2B-58a6ff?style=for-the-badge&labelColor=161b22&logo=python&logoColor=e6edf3" alt="Python 3.14 or newer"></a>
  <a href="#quick-start"><img src="https://img.shields.io/badge/rings-R09%20%7C%20R12-bc8cff?style=for-the-badge&labelColor=161b22" alt="Rings: R09 and R12"></a>
  <br>
  <a href="#where-your-data-goes"><img src="https://img.shields.io/badge/data-local--only-3fb950?style=for-the-badge&labelColor=161b22" alt="Data stays local"></a>
  <a href="https://github.com/danbiocchi/colmi-ring-firmware"><img src="https://img.shields.io/badge/companion-colmi--ring--firmware-8b949e?style=for-the-badge&labelColor=161b22" alt="Companion project: colmi-ring-firmware"></a>
</p>

<p align="center">
  <a href="#quick-start"><b>Quick start</b></a> ·
  <a href="#what-do-you-want-to-do">What do you want to do?</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#tested-on">Tested on</a> ·
  <a href="#safety-rule">Safety rule</a> ·
  <a href="docs/reference.md">Reference</a> ·
  <a href="https://github.com/danbiocchi/colmi-ring-firmware">Firmware</a>
</p>

colmi-ring-tools gets the data off a Colmi R09 or R12 smart ring and onto your own PC, over Bluetooth LE and without
the vendor app. It is a Python command-line tool. The command is `crt`.

It finds rings, reads and sets the measurement settings, syncs stored history into a SQLite database, prints daily
summaries, streams live heart rate and raw sensor data, and logs every packet sent and received.

What `crt summary` prints for one day (made-up data from the fake ring in the tests):

```text
2026-12-19
  Heart rate: 60-64 bpm, avg 62, resting 62 (3 readings)
  Activity:   800 steps, 0.56 km, 20 kcal
  SpO2:       93-97 %
  HRV:        avg 48 ms
  Stress:     avg 38
  Skin temp:  35.5-35.5 C
  Sleep:      23:10 -> 06:40, asleep 7 h 15 min (minutes: awake 15, deep 90, light 300, rem 45)
```

| What to know | In short |
|---|---|
| **Your data stays on your PC** | History goes into a SQLite database (one file) and every packet into a capture log, both in this repo's `data` folder. The tool talks to the ring and nothing else. |
| **Only known commands** | On the R09's stock firmware one command wipes the stored history, one can rewrite the Bluetooth address and one is a factory reset. The tool sends only a fixed list of known commands, checks the whole packet and refuses the rest. It cannot install firmware. See [Safety rule](#safety-rule). |
| **Stock or custom firmware** | It works with the firmware the rings ship with, and with the custom firmware from the companion project [colmi-ring-firmware](https://github.com/danbiocchi/colmi-ring-firmware), which also holds the protocol notes. |
| **Stock R09 data is partly made up** | When a measurement fails, the stock R09 firmware stores a random or stand-in number. No stock SpO2 value comes from the sensor signal, and light, deep and REM sleep are drawn at random. `crt` copies what the ring stored and cannot tell which values are real. The R12 has not been audited for this. See [What was found](https://github.com/danbiocchi/colmi-ring-firmware#what-was-found). |
| **Tests need no ring** | The test suite (more than 700 tests) needs no ring and no Bluetooth. A fake ring in software stands in. |
| **Status** | Tested on Windows only. Real-ring captures are on record for an R09 (made with an earlier version of this tool) and an R12. The current `live`, `raw`, `measure` and `sensors-off` have only run against the fake ring. See [Tested on](#tested-on). |

> [!NOTE]
> Not a medical device. Not affiliated with COLMI. Use at your own risk.

## How it works

Every packet the tool wants to send must pass the allow-list check first. Everything the ring sends back is saved on
your PC.

<p align="center">
  <img src="docs/img/data-flow.svg" width="100%" alt="colmi-ring-tools data flow. The ring (R09 or R12) and colmi-ring-tools talk over Bluetooth LE. Every outgoing packet passes an allow-list check of the whole packet; anything else, such as a factory reset, is refused. Every packet goes into a JSONL capture file, history into a SQLite database and raw streams into CSV, by default all in the repo's data folder. Nothing leaves your PC.">
</p>

## Quick start

Four steps. The tests need no ring.

### 1. Install

You need Python 3.14, Git and a PC with Bluetooth. A newer Python may work but is untested: change `3.14` in the
`py -3.14` line below to its number. Tested on Windows only; the commands are for PowerShell.

```powershell
git clone https://github.com/danbiocchi/colmi-ring-tools.git
cd colmi-ring-tools
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
.venv\Scripts\crt --help
```

This makes a virtual environment (a private Python install in `.venv`), installs the tool, bleak (the Bluetooth
library) and pytest into it, runs the tests against a fake ring in software, and prints the tool's help. Exact versions
in use are in the [reference](docs/reference.md#versions-in-use).

> [!TIP]
> Run the tool from this folder. Below, `crt ...` is short for `.venv\Scripts\crt ...`. `colmi-ring-tools` is the same
> command.

### 2. Free the ring

The R09 accepts one Bluetooth connection at a time (unknown for the R12, so treat it the same). If the phone holds the
ring, the tool will not see it.

- Turn off Bluetooth on your phone, so the vendor app (QRing) cannot hold the ring.
- Do not pair the ring in Windows Bluetooth settings; no pairing is needed. If it is paired, remove ("forget") it.

### 3. Find your ring

```powershell
.venv\Scripts\crt scan
.venv\Scripts\crt find 0605
.venv\Scripts\crt --session first-contact info 0605
```

- `scan` lists nearby rings with their names and addresses. A ring with a name you chose (custom firmware) may need
  `scan --all`.
- `find 0605` flashes the LED on the ring whose name contains `0605`, so you can tell which ring it is. Use the digits
  from your own ring's name.
- A stock R09 can show up as `COLMI Ring 2` with model `COLMI`. That name has no digits of its own: the `2` is the same
  on every such ring. It is only the Bluetooth name; the retail Ring 2 is a different ring. Use the address from `scan`
  instead, for example `crt info AA:BB:CC:DD:EE:FF`. `info` then shows the model, read from the hardware string.
- `info` prints the hardware and firmware strings, battery and capability flags (features such as a temperature
  sensor). It also sets the ring clock to local time.
- `--session first-contact` adds `first-contact` to the name of the capture file, the log of every packet.

### 4. Label it, switch measurements on, sync

Use the address that `scan` printed. Here the ring gets the label `A`:

```powershell
.venv\Scripts\crt label AA:BB:CC:DD:EE:FF A
.venv\Scripts\crt settings A
.venv\Scripts\crt settings A --enable-all
# wear the ring for a day and a night, then:
.venv\Scripts\crt --session day1 sync A
.venv\Scripts\crt summary A --days 2
```

- `label` stores a short name for the ring. From then on, `A` works anywhere a ring is asked for.
- `settings A` only reads. Note what it prints before you change anything.
- `settings A --enable-all` **writes**: it sets the clock, sets heart rate to every 5 minutes (`--hr-interval` changes
  that), and switches SpO2, stress and HRV on, and temperature if the ring has the sensor. `crt` has no command to
  switch them off again. On companion firmware 1.x, each measurement switched on shortens battery life (see its
  [Battery life](https://github.com/danbiocchi/colmi-ring-firmware#battery-life) estimates).
- `sync` copies the ring's stored history into the database. Running it again stores nothing twice.
- `summary` prints daily summaries from the database, without Bluetooth.

<details>
<summary><b>What <code>summary A --days 2</code> prints</b> (fake ring from the tests, made-up data)</summary>

On your PC the last line shows the full path of the database.

```text
=== A: COLMI Ring 2 [AA:BB:CC:DD:EE:FF] R09 ===
2026-12-18
  Heart rate: 50-70 bpm, avg 56, resting 51 (4 readings)
  Activity:   801 steps, 0.56 km, 20 kcal
  SpO2:       94-99 %
  HRV:        avg 48 ms
  Stress:     no data
  Skin temp:  35.0-36.3 C
  Sleep:      no data
2026-12-19
  Heart rate: 60-64 bpm, avg 62, resting 62 (3 readings)
  Activity:   800 steps, 0.56 km, 20 kcal
  SpO2:       93-97 %
  HRV:        avg 48 ms
  Stress:     avg 38
  Skin temp:  35.5-35.5 C
  Sleep:      23:10 -> 06:40, asleep 7 h 15 min (minutes: awake 15, deep 90, light 300, rem 45)
Stored data (times in UTC):
  calories          4 rows  2026-12-18T13:00:00Z .. 2026-12-19T14:00:00Z
  distance_m        4 rows  2026-12-18T13:00:00Z .. 2026-12-19T14:00:00Z
  hr                7 rows  2026-12-18T05:00:00Z .. 2026-12-19T13:10:00Z
  hrv               4 rows  2026-12-18T06:00:00Z .. 2026-12-19T10:00:00Z
  skin_temp_c       3 rows  2026-12-18T05:00:00Z .. 2026-12-19T07:00:00Z
  spo2_max          3 rows  2026-12-18T07:00:00Z .. 2026-12-19T06:00:00Z
  spo2_min          3 rows  2026-12-18T07:00:00Z .. 2026-12-19T06:00:00Z
  steps             4 rows  2026-12-18T13:00:00Z .. 2026-12-19T14:00:00Z
  stress            2 rows  2026-12-19T05:00:00Z .. 2026-12-19T15:00:00Z
  sleep             1 rows  2026-12-19T04:10:00Z .. 2026-12-19T04:10:00Z
Database: data\colmi-ring-tools.sqlite
```

</details>

## What do you want to do?

`RING` is a Bluetooth address, a label from `crt label`, or part of the ring's name (`0605`). See
[Naming a ring](docs/reference.md#naming-a-ring).

| I want to... | Run | Good to know |
|---|---|---|
| See which rings are nearby | `crt scan` | |
| Tell which physical ring is which | `crt find RING` | flashes the LED |
| Give a ring a short label | `crt label ADDRESS LABEL` | no Bluetooth |
| See hardware, firmware, battery | `crt info RING` | sets the ring clock |
| Check only the battery | `crt battery RING` | |
| Set the ring clock to local time | `crt set-time RING` | prints the capability flags |
| See the measurement settings | `crt settings RING` | read only |
| Switch all measurements on | `crt settings RING --enable-all` | **writes settings**; no command switches them off again |
| Copy the ring's history to my PC | `crt sync RING` | sets the ring clock |
| Read a daily summary | `crt summary RING` | no Bluetooth |
| Watch every packet the ring sends | `crt monitor RING` | sends only the handshake |
| Watch my heart rate live | `crt live RING` | *fake ring only* |
| Take one SpO2, stress, HRV or temperature reading | `crt measure RING spo2` (or `stress`, `hrv`, `temperature`, `all`) | *fake ring only*; temperature on the R09 only |
| See the raw sensor stream | `crt raw RING` | *fake ring only* |
| Switch the ring's sensors and lights off | `crt sensors-off RING` | *fake ring only*; stops what is running now, does not change the measurement settings |

*Fake ring only* means the current code has only run against the fake ring in the tests. See [Tested on](#tested-on).
Every option of every command is in the [reference](docs/reference.md).

> [!IMPORTANT]
> Do not start a sync a few minutes before midnight. If the date changes while it runs, stress, SpO2, sleep, HRV and
> temperature are skipped with a warning and need a second run.

> [!CAUTION]
> **A disconnect does NOT end raw mode** (`crt raw`). If the ring's lights stay on, put it on the charger for a few
> seconds.

On stock firmware the raw stream gives one accelerometer, one PPG and one SpO2-channel sample per second. That shows
posture and slow trends, not heartbeats or quick movements. There is no gyroscope.

<details>
<summary><b>A few words used here</b> (SpO2, HRV, RSSI, PPG, packet, handshake, keep-alive)</summary>

- **SpO2** is blood oxygen saturation. **HRV** is heart rate variability. **RSSI** is Bluetooth signal strength.
  **BLE** is Bluetooth LE (Bluetooth Low Energy).
- **PPG** is the signal from the ring's optical pulse sensor.
- A **packet** is one message between the PC and the ring. Packets are shown as hex bytes, e.g. `1e 01`.
- The **handshake** is what colmi-ring-tools sends right after every connect: a short introduction (some rings ignore
  everything until they get it), then one `a1 05`.
- A **keep-alive** is a packet that tells the ring to keep a running measurement going.

</details>

## Tested on

The real-ring runs below are recorded in the
[colmi-ring-firmware docs](https://github.com/danbiocchi/colmi-ring-firmware/tree/main/docs). The R09 captures were
made with an earlier version of this tool; the code has changed since.

| Ring | Hardware string | Firmware string | Run on a real ring |
|---|---|---|---|
| R09 | `RT09CR2_V3.0` | `RT09CR2_3.00.03_260929` | `live` and `raw` on 2026-12-01 (firmware docs 02, 05, 06 and 07).<br>Other captures from 2026-11-30 and 2026-12-01, cited in docs 01, 02, 08 and 13. One of them, from 2026-12-01, holds the clock and history requests that `sync` sends. |
| R12 | `RT11CR_V1.0` | `RT11CR_1.00.08_250514` | One capture from 2026-11-30, cited in doc 08. |

- The current `live`, `raw`, `measure` and `sensors-off` have only run against the fake ring in the tests.
- Windows is the only tested platform. macOS and Linux are untested.

## Where your data goes

Everything stays under the `data` folder at the repo root. Nothing is sent anywhere.

| | Database | Captures |
|---|---|---|
| **File** | `data\colmi-ring-tools.sqlite` | `data\captures\colmi-ring-tools-YYYYMMDD-HHMMSS[-session].jsonl` |
| **Written by** | `sync`, `settings` and `label` (and `live` / `measure` with `--store`) | every command that connects |
| **Holds** | history: samples, sleep sessions, raw packets, settings log | every packet sent and received |
| **Rewritten?** | rows keyed by ring, metric and start time, so nothing is stored twice | never edited or overwritten |

`raw` also writes a CSV to `data\raw`. Set `COLMI_RING_TOOLS_DATA` to write somewhere else. Details:
[Database and captures](docs/reference.md#database-and-captures).

## Safety rule

> [!CAUTION]
> 🧱 **Some commands are destructive.** On the R09's stock firmware:
>
> - a command that starts with `81` can rewrite the ring's Bluetooth address;
> - `a1 01` wipes its stored history;
> - `ff 66 66` is a factory reset.
>
> Six Colmi rings are publicly reported bricked (left unusable): five after firmware their owners wrote or changed,
> one after a hardware attempt. colmi-ring-tools refuses every command it does not know.
>
> Sources, all in colmi-ring-firmware:
> [doc 02](https://github.com/danbiocchi/colmi-ring-firmware/blob/main/docs/02-cmd-6e40.md) §5.7 and §11 and
> [doc 07](https://github.com/danbiocchi/colmi-ring-firmware/blob/main/docs/07-ble.md) §3.1 for the commands,
> [doc 18](https://github.com/danbiocchi/colmi-ring-firmware/blob/main/docs/18-prior-work.md) §3 for the bricked rings.

The tool sends only commands on an explicit allow-list, and the check covers the whole packet, not only the first byte.

| Rule | In detail |
|---|---|
| **What may be sent** | Only the 16-byte commands and the three big-data (history) requests on the allow-list, byte for byte. |
| **Where it may go** | Only to the right characteristic (Bluetooth endpoint): `6e400002` for commands, `de5bf72a` for big-data requests. |
| **What is never sent** | Firmware updates: this tool cannot install or change firmware. Memory or raw flash access. Factory reset, power off, display or profile write. Blood-pressure, ECG or blood-sugar measurement. "Send raw hex". Fuzzing (sending random bytes to see what happens). |
| **Where the check runs** | Bytes reach a ring through two methods in `colmi_ring_tools/ble.py`. Both check the packet first, and a test fails if a third write path appears. |
| **How a command gets added** | Only after it is documented in the [protocol notes](https://github.com/danbiocchi/colmi-ring-firmware/tree/main/docs), and never if they mark it never-send or dangerous. |

Every allowed byte pattern, the refused forms and the code that checks them are in the
[reference](docs/reference.md#full-allowlist).

## License and disclaimer

MIT. See [`LICENSE`](LICENSE).

colmi-ring-tools is not a medical device, and this project is not affiliated with COLMI. Use it at your own risk.

---

<p align="center">
  <sub>Part of a set: <a href="https://github.com/danbiocchi/colmi-ring-firmware">colmi-ring-firmware</a> (firmware and protocol notes) · colmi-ring-tools (this repo, the PC tool) · <a href="https://github.com/danbiocchi/colmi-ring-app">colmi-ring-app</a> (the Android app)</sub>
</p>
