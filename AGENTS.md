# AGENTS.md: colmi-ring-tools for AI agents

This file is for AI agents. It covers the whole repo in one pass and says where to look next.
The human README is [README.md](README.md); the long command reference is [docs/reference.md](docs/reference.md).
Every path, command and number here was checked against the repo. Where a fact lives in another repo, the file is named.

## Rules for agents (read first)

| # | Rule |
|---|---|
| 1 | Never run `scan` or any command marked "connects" in section 3.2. They use the Bluetooth radio, and every connecting command sends at least the handshake to a real ring. If someone asks for help with their own ring, do section 3.1, then give them the commands from README.md "Quick start" steps 2 to 4 to run themselves. Tell them first what changes the ring: `info`, `set-time` and `sync` set its clock; `settings --enable-all` sets the clock and the heart-rate interval and switches measurements on, and no command here switches them off again. |
| 2 | Safe to run, no radio: pytest; `--help`; `--version`; `summary` and `label` against a throwaway `--db` in a temp folder. |
| 3 | Never write into `data/`. Point `--db`, `--capture-dir` or `COLMI_RING_TOOLS_DATA` at a temp folder. |
| 4 | Never add a write path to a ring (section 4, first row). |
| 5 | Never widen the allow-list unless all three hold: the person you work for asks for that exact command; the colmi-ring-firmware protocol notes document it and do not mark it never-send or dangerous; new tests cover it (section 9). Being documented is not enough: the notes also document commands that wipe or brick a ring. Never add anything from the "Never send" rows in section 4. |

## 1. Purpose, status, safety model

### 1.1 Purpose

| Item | Value |
|---|---|
| What | Python command-line tool that talks to Colmi R09 and R12 smart rings over Bluetooth LE through `bleak` |
| Command | `crt`; `colmi-ring-tools` is the same command (both run `colmi_ring_tools.cli:main`) |
| Package | `colmi_ring_tools`, version 0.1.0, MIT |
| Python | 3.14 (`requires-python >=3.14`) |
| Repo | `https://github.com/danbiocchi/colmi-ring-tools` (git remote `origin`) |
| Does | Scans for rings; reads hardware, firmware, battery and capability flags; reads and writes the five measurement settings; syncs stored history into a local SQLite database; prints daily summaries; streams live heart rate and the raw sensor stream; takes on-demand measurements; logs every packet to a JSONL capture file |
| Network | None. Nothing goes over the network |

### 1.2 Status

Source: README.md "Tested on".

| Area | State |
|---|---|
| `scan`, `info`, `battery`, `find`, `set-time`, `monitor`, `settings`, `sync`, `summary`, `label` | Implemented and tested against the fake ring. Real-ring captures are cited in colmi-ring-firmware docs 01, 02, 08, 13: R09 captures made with an earlier version of this tool (one with the clock and history requests `sync` sends), one R12 capture (doc 08) |
| `live`, `raw`, `measure`, `sensors-off` | Current code run only against the fake ring in `tests/`; an earlier `live` and `raw` ran on a real R09 on 2026-12-01 |
| `raw --with-hr` | Experiment: does the ring run the HR stream and raw mode together |
| Platform | Tested on Windows only (bleak WinRT backend). macOS and Linux untested |
| CI | None in this repo (no `.github/`) |

### 1.3 Safety model

- Bytes reach a ring through exactly two methods in `colmi_ring_tools/ble.py`: `RingSession._write()` and `RingSession._write_bigdata()`.
- Both call the whole-packet allow-list in `colmi_ring_tools/protocol.py` (`is_permitted_v1()`, `is_permitted_v2()`). Anything not on the list is refused before it is written.
- Some unlisted commands are destructive (factory reset, history wipe, Bluetooth address rewrite), so the list is the core of the tool.

## 2. Repo map

| Path | What it is |
|---|---|
| `README.md` | Human README: quick start, command overview, tested-on status, data files, safety rule |
| `AGENTS.md` | This file |
| `LICENSE` | MIT, copyright 2026 danbiocchi |
| `pyproject.toml` | setuptools build; `requires-python >=3.14`; dependency `bleak==3.1.0`; extra `dev` = `pytest==9.2.0`; scripts `crt` and `colmi-ring-tools` both -> `colmi_ring_tools.cli:main`; pytest `testpaths=["tests"]`, `pythonpath=["."]` |
| `.gitignore` | Ignores `.venv/`, `__pycache__/`, `*.egg-info/`, `.pytest_cache/`, `data/`, `*.sqlite`, `*.jsonl`, `*.csv` |
| `docs/reference.md` | Full command reference, sync/live/raw/measure details, global options, database and captures, full allow-list, services and characteristics (material moved out of README.md) |
| `docs/img/hero.svg` | README banner |
| `docs/img/data-flow.svg` | README diagram: ring <-> allow-list <-> capture / SQLite / CSV |
| `colmi_ring_tools/__init__.py` | `__version__ = "0.1.0"` |
| `colmi_ring_tools/__main__.py` | `python -m colmi_ring_tools` -> `cli.main()` |
| `colmi_ring_tools/protocol.py` | Pure packet codec, no IO: UUIDs, opcodes, framing and checksum, the allow-list (`is_permitted_v1/v2`), request builders, reply parsers, big-data assembler, CRC-16/MODBUS, model detection from name and hardware string |
| `colmi_ring_tools/ble.py` | bleak transport: `scan()`, `RingSession` (connect, handshake, the two guarded write methods, request/collect, big-data), `live_heart_rate()`, `raw_stream()`, `measure()`, `sensors_off()`; all timing constants |
| `colmi_ring_tools/sync.py` | `sync_ring()`: one request at a time, in order set time -> activity -> HR -> stress -> SpO2 -> sleep -> HRV -> temperature; retry and skip rules |
| `colmi_ring_tools/history.py` | Decoders for stored history (HR day, stress, HRV, activity, sleep, SpO2, temperature); sleep stage maps; `is_v1()` custom-firmware detection |
| `colmi_ring_tools/store.py` | SQLite `Store`: schema, upserts, sync runs, raw packets, settings log, `coverage()`, `daily_summary()`, resting HR; default data paths |
| `colmi_ring_tools/capture.py` | Append-only JSONL `CaptureLog` and `read_capture()` |
| `colmi_ring_tools/cli.py` | argparse parser (`build_parser()`), `cmd_*` handlers, output formatters, `main()` |
| `tests/conftest.py` | Autouse fixture: sets `ble.STOP_FLUSH_PAUSE = 0` |
| `tests/fakering.py` | Scripted fake ring standing in for `BleakClient`; no Bluetooth |
| `tests/test_protocol.py` | Allow-list shapes, builders, parsers, big-data framing |
| `tests/test_cli.py` | CLI and `RingSession` against a fake client, including the write-guard tests |
| `tests/test_sync.py` | `sync_ring()` against the fake ring |
| `tests/test_history.py` | History decoders on hand-built and public-capture bytes |
| `tests/test_live.py` | `live` and `ble.live_heart_rate()` |
| `tests/test_raw.py` | `raw`, `measure`, `sensors-off`: shapes, parsers, stop sequences, CSV |
| `tests/test_store.py` | SQLite store, UTC/DST handling, idempotency |
| `tests/test_store_v06_columns.py` | A database carrying the phone app's v0.6 columns still opens, summarises and takes rows |
| `tests/test_capture.py` | Capture file naming and format |
| `data/` (not in git) | Runtime output: `colmi-ring-tools.sqlite`, `captures/*.jsonl`, `raw/*.csv` |

## 3. Commands

### 3.1 Setup and tests

PowerShell, run in the repo root (as in README.md, after cloning):

```powershell
py -3.14 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest
.venv\Scripts\crt --help
```

Verified for this file, without a venv and without installing anything:

| Command (repo root) | Result |
|---|---|
| `py -3.14 -m pytest -q -p no:cacheprovider` with `PYTHONDONTWRITEBYTECODE=1` set | 745 passed, 2 skipped, in under a minute |
| `py -3.14 -m colmi_ring_tools --help` | prints the help |
| `py -3.14 -m colmi_ring_tools --version` | prints `colmi-ring-tools 0.1.0` |

- All three run without `bleak`: it is imported lazily, inside `ble._bleak_discover` and `ble._bleak_client`.
- No test needs private files, a ring, or Bluetooth. Every ring test uses `tests/fakering.py` or a fake client.
- The 2 skips are the DST tests in `tests/test_store.py` (about lines 260 and 284); they skip when `zoneinfo` has no tz database (install `tzdata` on Windows to run them).

### 3.2 `crt` commands

Parser: `cli.build_parser()`. Global options go before the command.

| Command | Bluetooth | Writes to the ring |
|---|---|---|
| `scan [--timeout S] [--all]` | scan only | nothing |
| `info RING [RING ...]` / `info --all-rings` | connects | clock (set-time); `--all-rings` does it to every ring found by a scan |
| `battery RING` | connects | nothing (sends the `03` read) |
| `find RING` | connects | `50 55 aa` (LED flash) |
| `set-time RING` | connects | clock |
| `monitor RING [--seconds N]` | connects | handshake only; `--seconds 0` = until Ctrl+C |
| `sync RING [--days 0..7]` | connects | clock; no settings |
| `settings RING` | connects | nothing (read only) |
| `settings RING --enable-all [--hr-interval 5..60]` | connects | clock, then HR, SpO2, stress and HRV on; temperature on only when the capability reply reports the sensor or `RingSession.model` is `R09` (`cli.cmd_settings`); no prompt; no command switches them off again |
| `live RING [--seconds N] [--method auto\|1e\|69] [--store]` | connects | starts and always stops a measurement |
| `raw RING [--seconds N] [--short-form] [--csv PATH] [--with-hr]` | connects | raw mode on, always off |
| `measure RING spo2\|stress\|hrv\|temperature\|all [--timeout S] [--store]` | connects | starts and always stops a measurement |
| `sensors-off RING` | connects | every stop / off packet |
| `summary [RING] [--all] [--date YYYY-MM-DD] [--days N]` | none | none |
| `label ADDRESS LABEL` | none | none |

Every connecting command also sends the handshake (section 5.2) and prints `Capture: <path>` at the end.

Option defaults and limits (from `cli.build_parser()`):

| Option | Default | Limit |
|---|---|---|
| `scan --timeout` | 10 s | |
| `monitor --seconds` | 60 s | 0 = until Ctrl+C |
| `sync --days` | 7 | 0..7 |
| `settings --hr-interval` | 5 min | 5..60 in steps of 5 |
| `live --seconds` | 60 s | more than 0, max 3600 s (`cli._positive_seconds`) |
| `live --method` | `auto` | `auto`, `1e`, `69` |
| `raw --seconds` | 30 s | more than 0, max 3600 s (`cli._positive_seconds`) |
| `measure --timeout` | 90 s, HRV 150 s | more than 0, max 3600 s (`cli._positive_seconds`) |
| `summary --days` | 1 | |
| `summary --date` | today | `YYYY-MM-DD` |

### 3.3 Arguments, global options, exit codes

- `RING` = Bluetooth address, a stored label, or a name fragment (resolved by scanning). See `cli.resolve_target()` and `cli._resolve()`.
- Global options: `--capture-dir DIR`, `--db PATH`, `--session NAME`, `-v/--verbose`, `--version`.

Exit codes (`cli.main()` and the `cmd_*` handlers):

| Code | When |
|---|---|
| 0 | The command ran to the end. For `info`, `sync` and `settings` this does not mean the ring answered: read the `no reply` lines of `info`, the ANSWERED column (it counts refusals too) and the warnings of `sync`, and the `no answer` / `REFUSED by the ring` lines of `settings`. `find` and `sensors-off` do not check for an answer |
| 1 | Any error (one-line message `crt: ...` on stderr); `scan` finds no ring; an `info` ring fails; `live` or `raw` got nothing; `measure` lacks a final value; a `sensors-off` write failed |
| 2 | Usage error (argparse) |
| 130 | Ctrl+C |

## 4. Invariants and hard rules

| Rule | Source |
|---|---|
| Only two write paths: `RingSession._write()` (16-byte commands, V1 char `6e400002` only) and `RingSession._write_bigdata()` (big-data, V2 char `de5bf72a` only). "Do not add another write path." | `colmi_ring_tools/ble.py` module docstring; enforced by `tests/test_cli.py::test_the_two_guarded_methods_are_the_only_callers_of_write_gatt_char` |
| `is_permitted_v1()` and `is_permitted_v2()` are the single source of truth for what may be sent; `make_packet()` refuses anything `is_permitted_v1()` rejects | `colmi_ring_tools/protocol.py` module docstring |
| The allow-list checks the whole packet: length 16, checksum, opcode and every argument byte; unused bytes must be zero | `protocol.is_permitted_v1()` docstring |
| V2 accepts exactly three byte strings (sleep, SpO2, temperature requests) | `protocol._PERMITTED_V2` |
| A ring with only the big-data service is refused at connect; 16-byte commands are never sent on V2 | `ble.RingSession._setup()`; `tests/test_cli.py::test_v2_only_ring_is_refused_and_nothing_is_written` |
| Never send, 16-byte commands: factory reset (`ff 66 66`, `c6 6c`); `a1 01` (wipes history); `a1 06`, `a1 07` (rewrite the stored sensor and temperature calibration); `9c` (powers off, `9c 9c` also wipes history); `08` (reboot, power off); `81` (rewrites Bluetooth address); `bf`, `c0`, `cd` (memory write and read); `ce` (I2C and GPIO test); `18` (`18 01` overflows the stack, the `18 x2` forms write the name to flash); `fe` (overwrites sleep data with a fake record); `c7` (accelerometer registers); `0c`, `0d`; blood pressure / ECG / blood sugar measurements | `protocol.py` docstring; colmi-ring-firmware doc 02 sections 5.7 and 11 (item 8), doc 05 section 6.3, doc 17 section 2 |
| Never send, big-data channel: firmware update (`01`-`07`), touch-panel update (`30`-`34`), raw flash (`60`-`63`), identity write or clear (`5a 02`, `5a 04`), `5b`, and any frame that declares more than 1284 payload bytes or carries more bytes than it declares (either can overrun the receive buffer on stock firmware) | colmi-ring-firmware doc 03 sections 2.2, 4.8 to 4.12 and 10, doc 17 section 3 |
| Never send raw hex from the user; never fuzz | README.md "Safety rule" |
| A new command joins the allow-list only after it is documented in the colmi-ring-firmware protocol notes, and never if the notes mark it never-send or dangerous | README.md "Safety rule"; rule 5 at the top of this file |
| Stop packets are always sent before `live`, `raw`, `measure` end (time up, Ctrl+C, error), with one retry; only an already-disconnected ring gets none | `ble.py` (`_live_stop`, `_raw_off`, `_write_stop`) |
| Every connect sends one `a1 05` after the introduction to clear a leftover raw mode | `ble.RingSession._clear_leftover_raw_mode()` |
| Temperature measurement (`69 0b`, `6a 0b`) only to a ring identified as an R09. `measure` uses `RingSession.model` (hardware string first, advertised name as fallback); `sensors-off` uses the hardware string only | `cli.cmd_measure`, `ble.RingSession.model`, `ble.sensors_off_packets()` |
| `sync` writes only the clock, never settings; one request at a time; at most one retry, never a loop; a refused request's bytes are never sent again | `colmi_ring_tools/sync.py` module docstring |
| Raw mode, live HR, a measurement and a sync never run at the same time; `raw --with-hr` is the one exception | docs/reference.md "One session at a time" |
| Captures are append-only, flushed per line, never overwritten (`open(..., "x")`) | `colmi_ring_tools/capture.py` |
| `raw_packets` rows are never rewritten; decoded rows are keyed so re-sync stores nothing twice | `colmi_ring_tools/store.py` docstring and schema |
| Packets are logged to the capture before they are parsed | `ble.py` module docstring |
| Live and spot values are stored under their own metrics and never mix into the ring's history | `cli.LIVE_METRIC`, `cli.MEASURE_METRICS` |

The rules for agents working in this repo are at the top of this file.

## 5. Key facts and constants

### 5.1 GATT

Constants at the top of `protocol.py`.

| Constant | UUID | Use |
|---|---|---|
| `SERVICE_V1` | `6e40fff0-b5a3-f393-e0a9-e50e24dcca9e` | Command service |
| `CHAR_WRITE_V1` | `6e400002-b5a3-f393-e0a9-e50e24dcca9e` | 16-byte commands, PC to ring |
| `CHAR_NOTIFY_V1` | `6e400003-b5a3-f393-e0a9-e50e24dcca9e` | Replies and pushes, ring to PC |
| `SERVICE_V2` | `de5bf728-d711-4e47-af26-65e3012a5dc7` | Big-data service |
| `CHAR_WRITE_V2` | `de5bf72a-d711-4e47-af26-65e3012a5dc7` | Big-data requests, PC to ring |
| `CHAR_NOTIFY_V2` | `de5bf729-d711-4e47-af26-65e3012a5dc7` | Big-data frames, ring to PC |
| `CHAR_HW_REV` | `00002a27-0000-1000-8000-00805f9b34fb` | Device Information: hardware string |
| `CHAR_FW_REV` | `00002a26-0000-1000-8000-00805f9b34fb` | Device Information: firmware string |

### 5.2 Framing and handshake

- 16-byte command: opcode, 14 payload bytes zero-padded, checksum = sum of the first 15 bytes `& 0xFF` (`make_packet`, `verify_packet`). Writes use `response=False`.
- Error reply: `(request opcode | 0x80) ee` (`is_error_reply`). `a1 ee` is ambiguous (goals error and raw refusal); `a1 ff` is also a raw refusal (`RAW_REFUSAL_BYTES`).
- Big-data frame: `bc <type> <len LE16> <crc LE16> <payload>`, CRC-16/MODBUS (init 0xFFFF, poly 0xA001) over the payload; types `25` temperature, `27` sleep, `2a` SpO2 (`0x3e` also recognised); max declared length 8192.
- Handshake after connect: wait `SETTLE_DELAY` 2.0 s, send phone name `04 02 0a 47 42`, then `a1 05`.

### 5.3 Allow-list

Exact list: `protocol.is_permitted_v1()` docstring and docs/reference.md "Full allowlist".

| Bytes | Meaning |
|---|---|
| `01 YY MM DD hh mm ss` (BCD, valid ranges) | set time; reply is the capability bitmap |
| `03` | battery; reply `[1]` percent, `[2]` 1 = charging |
| `04 02 0a 47 42` | phone name (introduction) |
| `50 55 aa` | find device |
| `15 <ts LE32>` with 946684800 < ts < 0xFFFFFFFF | HR history (t = 0 and ffffffff are refused) |
| `16 01` / `16 02 <01 on\|02 off> <5..60 step 5>` | read / write auto-HR |
| `21 01` | read goals |
| `2c`/`36`/`38` `01` or `02 <00\|01>` | read / write SpO2 (`2c`), stress (`36`), HRV (`38`) setting |
| `3a 03 01` / `3a 03 02 <00\|01>` | read / write temperature setting |
| `37` | stress history |
| `39 <0..6>` | HRV history (days ago) |
| `43 <0..7> 0f 00 5f 01` | activity history (days ago) |
| `1e 01` / `1e 02` / `1e 03` | live HR stream start / stop / continue |
| `69 <t> 01` / `69 <t> 03`, `6a <t> 00 00` | measurement start / continue / stop; `t` in `01` HR, `03` SpO2, `08` stress, `0a` HRV, `0b` temperature |
| `a1 04 04` / `a1 04` / `a1 05` / `a1 02` | raw on (long / short) / raw stop / legacy off |
| V2: `bc270100ff00ff`, `bc2a0100ff00ff`, `bc2501003e8102` | sleep, SpO2, temperature history |

Every other `1e` / `69` / `6a` / `a1` form is refused (`protocol.is_permitted_v1()` docstring), among them: `1e 33`; `69 <t> 00` and `69 <t> 25`; measurement types `02` blood pressure, `04`, `05`, `06`, `07` ECG, `09` blood sugar and anything above `0b`; `a1 01`, `a1 03`, `a1 06`, `a1 05` with any non-zero byte after it, and every other `a1` sub-byte.

### 5.4 Replies and pushes

- Capabilities (reply to `01`): `[1]==1` temperature sensor, `[12]&0x20` Realtek MCU, `[14]&0x20` HRV, `[14]&0x10` stress (`parse_set_time_reply`).
- Setting replies: action byte `01` = read answer, `02` = write ack; a write ack does not reliably echo state, so read back (`parse_setting_reply`).
- Goals (`21`): steps, calories, distance as LE24 at `[2..4]`, `[5..7]`, `[8..10]`; sport and sleep minutes LE16 (`parse_goals`).
- Live HR: `1e <bpm>`; `69 01 <err> <bpm>` (err 1 worn incorrectly, 2 temporary). Valid bpm 20..250 (`LIVE_HR_MIN_BPM`, `LIVE_HR_MAX_BPM`).
- Measurement value: byte as is; temperature = `raw / 10 + 20` C. Plausible ranges: SpO2 70..100, stress 1..100, HRV 1..250, temperature 25..45 (`MEASURE_PLAUSIBLE`).
- Raw packets: `a1 01` SpO2 channel, `a1 02` PPG, `a1 03` accelerometer (decoded both as 12-bit packed at 512 counts/g and as signed 16-bit BE). About 1 sample/s per kind on stock firmware.

Pushes `73 <subtype>` (`parse_notification`):

| Subtype | Meaning | Parsed kind | Fields |
|---|---|---|---|
| `01` | new HR | `new_hr_data` | none |
| `03` | new SpO2 | `new_spo2_data` | none |
| `04` | new steps | `new_steps_data` | none |
| `07` | workout saved | `workout_saved` | none |
| `0c` | battery | `battery` | `[2]` percent, `[3]` 1 = charging |
| `12` | live activity | `live_activity` | BE24 steps `[2..4]`, cal `[5..7]` (kcal = cal / 1000), distance m `[8..10]` |
| `27` | temperature stored | `temperature_stored` | `[2]` value |
| `28` | unknown | `unknown_28` | none |
| `29` | gesture | `gesture_tap` | none |
| `2a` | HID state | `hid_state` | `[2]` active |
| `2b` | HRV stored | `hrv_stored` | `[2]` value |
| `2c` | stress stored | `stress_stored` | `[2]` value |
| `2d` | gesture | `gesture_other` | `[2]` arg |
| `30` | gesture | `gesture_tap10` | none |
| any other | unknown | `unknown` | subtype |

### 5.5 Timing

| Constant | File | Value | Meaning |
|---|---|---|---|
| `CONNECT_TIMEOUT` | `ble.py` | 20.0 s | Connect timeout |
| `SETTLE_DELAY` | `ble.py` | 2.0 s | Wait after enabling notifications, before the handshake |
| `LIVE_FIRST_TIMEOUT` | `ble.py` | 10.0 s | No live packet this long after a start: that method is not working |
| `LIVE_KEEPALIVE_PACKETS`, `LIVE_KEEPALIVE_SECONDS` | `ble.py` | 30 packets, 20.0 s | Live keep-alive every 30 packets and at least every 20 s |
| `LIVE_STALL_SECONDS` | `ble.py` | 15.0 s | Live stream stalled this long: restart it |
| `RAW_FIRST_TIMEOUT` | `ble.py` | 10.0 s | No raw packet this long after "on": raw mode is not working |
| `RAW_OFF_GAP` | `ble.py` | 0.2 s | Gap between `a1 05`, `a1 05`, `a1 02` |
| `MEASURE_TIMEOUTS` | `ble.py` | 90.0 s (HRV 150.0 s) | Timeout per measurement |
| `MEASURE_FIRST_TIMEOUT` | `ble.py` | 20.0 s | First reply must arrive within this |
| `MEASURE_KEEPALIVE_SECONDS`, `MEASURE_KEEPALIVE_PACKETS` | `ble.py` | 10.0 s, 10 packets | Measurement keep-alive every 10 s or 10 packets |
| `MEASURE_HOLD`, `MEASURE_SETTLE_SECONDS` | `ble.py` | 3 packets, 5.0 s | Result = the same plausible value 3 times in a row, or a plausible value then 5 s of silence |
| `STOP_FLUSH_PAUSE` | `ble.py` | 0.3 s | Pause before disconnect after a stop (`tests/conftest.py` sets it to 0) |
| `HANDSHAKE_TIMEOUT` | `ble.py` | 1.0 s | Wait for a reply to the introduction (none is documented) |
| `DRAIN_QUIET`, `DRAIN_ROUNDS` | `ble.py` | 0.3 s, 10 rounds | Before a history request and before a live, raw or measure session: wait until nothing has arrived for 0.3 s, at most 10 rounds (`RingSession._quiet()`) |
| `SCAN_ATTEMPTS` | `ble.py` | 3 | An empty scan is tried up to 3 times; each attempt takes the full timeout |
| `LIVE_FALLBACK_PAUSE` | `ble.py` | 0.3 s | Between stopping one live method and starting the other |
| `LIVE_STOP_RETRY_PAUSE`, `STOP_RETRY_PAUSE` | `ble.py` | 0.2 s, 0.2 s | A stop / off packet that could not be written is tried once more after this |
| `RAW_OFF_SETTLE`, `RAW_OFF_CHECK` | `ble.py` | 0.5 s, 1.5 s | After the raw off: wait 0.5 s for packets already on their way, then listen 1.5 s to see whether the ring really stopped |
| `BIGDATA_FIRST_TIMEOUT` | `sync.py` | 10.0 s | Time a big-data reply may take to start |
| `MEASURE_GAP` | `cli.py` | 2.0 s | Gap between kinds in `measure all` |

Default durations (`live` 60 s, `raw` 30 s, `monitor` 60 s, `scan` 10 s) and the 3600 s maximum are in section 3.2.

### 5.6 Models and identifying strings

Sources: `protocol.ring_model_from_name`, `protocol.ring_model_from_hardware`, README.md "Tested on".

| Model | Advertised name prefix | Hardware string | Firmware string seen |
|---|---|---|---|
| R09 | `R09_`, or `COLMI Ring ...` on newer units (`scan` shows model `COLMI`) | `RT09...` or `R09...` (`RT09CR2_V3.0`, `RT09_V3.1`) | `RT09CR2_3.00.03_260929` |
| R12 | `COLMI R12_`, `R12_`, `R11_`, `R11C_` | `RT11CR...` or `R12...` (`RT11CR_V1.0`) | `RT11CR_1.00.08_250514` |
| COLMI Ring 2 (a different product, not an R12) | not in repo | `RT12CR2...` (`RT12CR2_V1.0`); `ring_model_from_hardware` returns `"Ring 2"` | not in repo |
| Custom firmware 1.x (colmi-ring-firmware) | name chosen at build | R09 | contains `RL1.<digit>` at start or after `_`, e.g. `RT09CR2_3.00.03_RL1.00` (`history.is_v1()`); sleep stage `02` then means any asleep minute, still stored as `light` (section 5.10) |

Firmware builds and sha256 values are not published in this repo. See colmi-ring-firmware (`docs/ring-install-record.md`, `docs/20-r09-1.0-changes.md`).

### 5.7 Data files

Defaults from `store.default_data_dir()`, `capture.default_capture_dir()`, `cli.default_raw_csv_path()`.

| File | Default | With `COLMI_RING_TOOLS_DATA=X` |
|---|---|---|
| Database | `<repo>/data/colmi-ring-tools.sqlite` | `X/colmi-ring-tools.sqlite` |
| Captures | `<repo>/data/captures/colmi-ring-tools-YYYYMMDD-HHMMSS[-session][-n].jsonl` | `X/` directly (no `captures/` subfolder) |
| Raw CSV | `<repo>/data/raw/raw-YYYYMMDD-HHMMSS.csv` | `X/raw/...` |

### 5.8 Capture line

One JSON object per line (`colmi_ring_tools/capture.py`).

| Field | Content |
|---|---|
| `t_utc` | ISO UTC with microseconds, `Z` |
| `t_mono_ns` | `time.monotonic_ns()` at write time |
| `dir` | `tx` / `rx` / `event` |
| `address` | Ring Bluetooth address |
| `name` | Advertised name, or null |
| `char` | Characteristic UUID, or null |
| `hex` | Lowercase, no spaces; `""` for events |
| `note` | Free text, or null |

### 5.9 SQLite schema

`store._SCHEMA`, `SCHEMA_VERSION = 1`. Times are ISO-8601 UTC text with the local offset in minutes alongside.

| Table | Key | Other columns and notes |
|---|---|---|
| `schema_version` | none | `version` |
| `devices` | `id` PK; `address` UNIQUE | `name`, `model`, `hardware`, `firmware`, `label`, `first_seen_utc`, `last_seen_utc` |
| `sync_runs` | `id` PK | `device_id`, `started_utc`, `finished_utc`, `tz_offset_min`, `colmi_ring_tools_version`, `note` (aborted runs: `aborted: ...`) |
| `raw_packets` | `id` PK; append-only | `device_id`, `sync_run_id`, `t_utc`, `dir`, `char`, `hex` |
| `samples` | PK `device_id, metric, start_utc` | `duration_s`, `value`, `local_offset_min`, `sync_run_id` |
| `sleep_sessions` | `id` PK; UNIQUE `device_id, start_utc` | `end_utc`, `local_offset_min`, `end_offset_min`, `sync_run_id` |
| `sleep_stages` | PK `session_id, seq` | `stage`, `start_utc`, `minutes`; deleted with their session (`ON DELETE CASCADE`) |
| `settings_log` | none | `device_id`, `t_utc`, `kind`, `enabled`, `interval_minutes`, `raw_hex` |

### 5.10 Metrics, sleep stages, resting HR

| Item | Values | Source |
|---|---|---|
| History metrics | `hr`, `steps`, `calories`, `distance_m`, `stress`, `hrv`, `spo2_min`, `spo2_max`, `skin_temp_c` | `history.METRICS` |
| Live metric | `hr_live` | `live --store` (`cli.LIVE_METRIC`) |
| Spot metrics | `spo2_spot`, `stress_spot`, `hrv_spot`, `skin_temp_spot_c` | `measure --store` (`cli.MEASURE_METRICS`) |
| Sleep stages | `00` gap, `02` light, `03` deep, `04` rem, `05` awake. On custom firmware 1.x (`history.is_v1()`), `02` means any asleep minute, but `sync` still stores it as `light`, `summary` prints `light`, and `sync` adds a warning that says so. `asleep` (`SLEEP_STAGES_V1`) is used only when `decode_sleep()` gets `v1_at`, which no command passes | `history.SLEEP_STAGES`, `history.SLEEP_STAGES_V1`, `sync.py` |
| Resting HR | Lowest mean over a 30-minute window with at least 3 samples | `store.RESTING_WINDOW`, `store.RESTING_MIN_SAMPLES` |

### 5.11 Sync rules

Source: `colmi_ring_tools/sync.py` (module docstring and constants).

| Item | Rule |
|---|---|
| Order | set time -> activity -> HR -> stress -> SpO2 -> sleep -> HRV -> temperature, strictly one request at a time |
| Writes | Only the clock. No setting is written |
| Day range | `--days` 0..7 (`MAX_ACTIVITY_DAYS_AGO = 7`); HRV at most 6 days ago (`MAX_HRV_DAYS_AGO = 6`) |
| Temperature | Requested only when the capability reply reports the sensor or `RingSession.model` is `R09`; 3 frames are collected (`TEMPERATURE_FRAMES = 3`: 2, 1 and 0 days ago) |
| No answer | Recorded as "no answer". At most one retry, and only when the ring sent nothing at all. A request that directly follows a silent one of the same type is not retried. After 2 silent requests in a row (`SILENT_REQUESTS_BEFORE_SKIP = 2`) the remaining days of that type are skipped |
| Big-data requests | Wait `BIGDATA_FIRST_TIMEOUT` for a reply to start. Once one stayed silent through its retry, the following big-data requests are not retried |
| Refused (error reply) | Reported as "refused by the ring". The same bytes are never sent again and the remaining days of that type are not asked for |
| Date change mid-sync | Requests not yet sent for stress, HRV, SpO2, sleep and temperature are skipped with a warning (the ring dates those by "days ago") |
| Cut short | Run stamped `aborted: ...` in `sync_runs.note`; the exception carries the partial report as `.sync_report`; what was stored before is kept |
| Raw packets | Every tx and rx packet of a sync is mirrored into `raw_packets` through `RingSession.on_raw` |

## 6. Doc index

In this repo:

| File | Answers |
|---|---|
| `README.md` | What the tool is, quick start, which command for which job, safety rule in short |
| `docs/reference.md` | Every option and edge case of each command, database and capture layout, full allow-list, services and characteristics |
| `AGENTS.md` | This map |

Protocol notes live in [colmi-ring-firmware/docs](https://github.com/danbiocchi/colmi-ring-firmware/tree/main/docs). The ones that matter here:

| Doc | Answers |
|---|---|
| `02-cmd-6e40.md` | Every opcode on the command channel; destructive commands (sections 5.7, 11); capability reply (5.1); notifications (6) |
| `03-bulk-de5b.md` | Big-data channel and history formats (activity 4.2, sleep 4.4, SpO2 4.5) |
| `05-hr-spo2.md` | HR, SpO2, HRV, stress, temperature subsystem; raw accelerometer format (6.3) |
| `04-storage.md` | Erase, reset and wipe paths, `ff 66 66` factory reset (10) |
| `07-ble.md` | BLE subsystem; `81` Bluetooth address rewrite (3.1); raw-mode trap and the run that left a ring silent (4.4) |
| `01-boot-os.md`, `06-accel.md`, `08-power.md`, `13-verification.md` | Cited for the R09 / R12 real-ring runs and captures in README.md "Tested on" |
| `17-hardening.md` | Commands the hardened firmware refuses (2); receive overflow and other unsafe commands (3) |
| `18-prior-work.md` | Prior work; publicly reported bricked rings (section 3) |
| `19-r12-audit.md` | R12 offline audit; R12 capability reply (5.6) |
| `20-r09-1.0-changes.md` | Custom R09 firmware 1.0 changes; every asleep minute is stage `02` (3.1); `RL1.` version marker (5) |

## 7. Glossary

| Term | Meaning |
|---|---|
| V1 / command channel | Service `6e40fff0`, 16-byte commands |
| V2 / big-data channel | Service `de5bf728`, framed history replies (sleep, SpO2, temperature) |
| Allow-list | `is_permitted_v1()` / `is_permitted_v2()`: the only byte strings that may be sent |
| Handshake / introduction | Phone-name packet `04 02 0a 47 42` after connect, then `a1 05` |
| Keep-alive / continue | `1e 03` or `69 <t> 03`, keeps a running measurement going |
| Raw mode | `a1 04 [04]` factory/debug sensor stream; ended only by `a1 05` on `RT09CR2_3.00.03` |
| Spot measurement | One on-demand value from `measure` (`*_spot` metrics) |
| Capture | Append-only JSONL log of every packet of one command run |
| Label | Short name (`A`) stored in `devices.label`, usable as `RING` |
| Session (`--session`) | Text added to the capture file name only |
| Days ago | How the ring dates stress, HRV, SpO2, sleep, temperature history; a date change mid-sync skips the rest |
| DIS | Device Information Service strings (hardware 2A27, firmware 2A26) |
| Stock firmware | Vendor firmware; custom firmware 1.x comes from colmi-ring-firmware |
| Fake ring | `tests/fakering.py`, a scripted stand-in for `BleakClient` |

## 8. Known limits and open questions

- Stock R09 data is partly made up. When a measurement fails, the stock firmware stores a random or stand-in number; no stock SpO2 value comes from the sensor signal; skin temperature is remapped to a body value; light, deep and REM sleep are drawn at random. `crt` stores what the ring sends and cannot tell which values are real. Say so whenever you show or explain stock R09 data, and never present its SpO2 values or its light, deep and REM split as measured. The R12 has not been audited for this. Source: colmi-ring-firmware README.md "What was found".
- `live`, `raw`, `measure`, `sensors-off` in their current form have not run on a real ring (README.md "Tested on").
- Windows only so far. The R12's one-connection limit is unknown; treat it like the R09.
- Raw data is about 1 sample per second per kind on stock firmware: no heartbeat shape in PPG, no gyroscope.
- Accelerometer scale and axis order under the 16-bit decode are unknown here; the meaning of `a1 01` bytes `b5`, `b7`, `b9` is unverified.
- Inter-beat interval in `69` reply bytes 6-7 is one unreplicated report; `measure` prints those bytes to check it.
- A disconnect does not end raw mode; a ring with lights stuck on needs the charger for a few seconds.
- Sync started near midnight skips "days ago" types after the date changes.
- DST: an ambiguous repeated hour is read as the first occurrence; a skipped-hour sample can collide with the next hour and is counted in `UpsertStats.collided` (`store.py` docstring).
- Some R09 units reportedly take commands on V2; unverified, and refused here.
- Some code comments point to files from the original monorepo that are not in this repo: `PLAN.md`, `docs/02-ble-protocol.md`, "docs section N", "spec 08", `docs/firmware/NN`, the Kotlin `Protocol.kt` / `Schema.kt` / `FirmwareRules`. Read `docs/firmware/NN` as colmi-ring-firmware `docs/NN-*.md`; the Kotlin files belong to the companion phone app (colmi-ring-app).

## 9. Changing things safely

Run the full suite before and after any change: `python -m pytest` (from the venv). Focus areas:

| Area you touch | Tests that must pass | Also |
|---|---|---|
| `protocol.py` allow-list or builders | `tests/test_protocol.py`, `tests/test_cli.py` (write-guard tests), `tests/test_raw.py`, `tests/test_live.py` | Add a test for every new accepted shape and for the nearby shapes that must stay refused; rule 5 at the top of this file applies: asked for, documented in colmi-ring-firmware first, not marked never-send or dangerous there; update docs/reference.md "Full allowlist" |
| `ble.py` write paths or connect | `tests/test_cli.py` (`test_the_two_guarded_methods_are_the_only_callers_of_write_gatt_char`, `test_v2_only_ring_is_refused_and_nothing_is_written`) | Never add a third `write_gatt_char` caller |
| `ble.py` live / raw / measure | `tests/test_live.py`, `tests/test_raw.py` | Keep the always-send-stop behaviour |
| `sync.py`, `history.py` | `tests/test_sync.py`, `tests/test_history.py` | No retry loops; settings stay untouched |
| `store.py` | `tests/test_store.py`, `tests/test_store_v06_columns.py` | A database that also carries the phone app's v0.6 tables and columns must still open, summarise and take rows |
| `capture.py` | `tests/test_capture.py` | Never overwrite or edit a capture |
| `cli.py` | `tests/test_cli.py` | Keep README.md and docs/reference.md in step with option changes |

New tests use `tests/fakering.py` or a fake client, `tmp_path` for every file, and no real Bluetooth.
