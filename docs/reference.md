# colmi-ring-tools reference

Every command, option, file and allowed byte pattern in detail. Start with the [README](../README.md) for the overview
and the quick start.

In the examples, `crt ...` is short for `.venv\Scripts\crt ...` (see the README's quick start).

## Contents

- [Versions in use](#versions-in-use)
- [Naming a ring](#naming-a-ring)
- [Commands: find and identify](#commands-find-and-identify)
- [Commands: settings, sync, summary](#commands-settings-sync-summary)
- [Live heart rate](#live-heart-rate)
- [Raw sensor stream and on-demand measurements](#raw-sensor-stream-and-on-demand-measurements)
- [Global options](#global-options)
- [Database and captures](#database-and-captures)
- [Full allowlist](#full-allowlist)

## Versions in use

The setup in use is Python 3.14.3 (64-bit, Windows) with bleak 3.1.0, the Python Bluetooth library. bleak runs on its
WinRT backend (Windows' own Bluetooth interface), and the winrt-* 4.2.1 wheels (prebuilt packages) install and import
on 3.14.

## Naming a ring

`RING` is a Bluetooth address (`AA:BB:CC:DD:EE:FF`), a label stored with `crt label` (`A`), or part of the ring's
name (`R09_0605` or `0605`). An address or label connects directly. A name is resolved by scanning, so a ring
that `scan` does not match by name needs its address or a label.

## Commands: find and identify

| &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;Command&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | What it does |
|---|---|
| `crt scan`<br>`[--timeout S]`<br>`[--all]` | List nearby rings: name, model, address, RSSI. Rings are matched by name: `R09_xxxx`, `COLMI Ring ...` (seen on newer R09s; `scan` shows the model as `COLMI`, and `info` tells the model from the hardware string), and for the R12 `COLMI R12_xxxx`, `R12_xxxx`, `R11_xxxx` or `R11C_xxxx`. A ring that runs a named build from colmi-ring-firmware advertises the name you chose and is matched only if that name starts like one of these; otherwise use `--all`, or its address. `--all` lists every BLE device. |
| `crt info RING [RING ...]`<br>or `crt info --all-rings` | Connect to each ring in turn and print hardware and firmware strings, battery and capability flags. Sets the ring clock to local time (the capability flags are the reply to set-time). `--all-rings` connects to every ring in range, a neighbour's included, and sets its clock. |
| `crt battery RING` | Read the battery level. |
| `crt find RING` | Flash the LED so you can tell which physical ring this is. |
| `crt set-time RING` | Set the ring clock to local time and print the capability flags. |
| `crt monitor RING`<br>`[--seconds N]` | Stay connected and print every received packet, decoded. Sends nothing but the handshake. `--seconds 0` runs until Ctrl+C. |

## Commands: settings, sync, summary

| &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;Command&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | What it does |
|---|---|
| `crt label ADDRESS LABEL` | Store a human label (`A`, `B`, `C`) for a ring in the database. No Bluetooth. The label then works as `RING` everywhere. |
| `crt settings RING` | **Read only.** Print the five measurement settings (heart-rate interval, SpO2, stress, HRV, temperature) and the goals. |
| `crt settings RING --enable-all`<br>`[--hr-interval 5]` | **Writes settings.** Heart rate on at the interval (5..60 min in steps of 5, default 5), SpO2 / stress / HRV on, temperature on if the ring has the sensor. Sets the ring clock to local time first (the reply says whether there is a temperature sensor). Prints the exact packets before sending them, the clock packet included, then reads everything back. There is no prompt: the flag is the confirmation. No command switches them off again. |
| `crt sync RING`<br>`[--days N]` | Read all stored history, one request at a time: steps / calories / distance, heart rate, stress, SpO2, sleep, HRV, temperature. `N` is days back, 0..7 (default 7). Sets the ring clock to local time and changes no settings. Prints a table per data type: requests asked and answered, samples decoded, new / changed / unchanged rows, warnings. |
| `crt summary RING`<br>`[--date YYYY-MM-DD]`<br>`[--days N]`<br>or `crt summary --all` | No Bluetooth. Print the daily summary from the database (heart rate range and resting HR, steps, SpO2 range, HRV, stress, skin temperature, sleep) for `N` days ending at the date (default: today, 1 day), then what is stored per metric. |

### How `sync` handles problems

- A request the ring does not answer is reported as "no answer" and the sync moves on. It retries once at most and
  never loops.
- A request the ring refuses (error reply) is reported as "refused by the ring". The same bytes are not sent again, and
  the other days of that data type are not asked for.
- Syncing twice stores nothing twice: rows are keyed by ring, metric and start time.
- If the sync is cut short (the ring disconnects, or you press Ctrl+C), what was stored before that is kept. The table
  is still printed with a `SYNC ABORTED` line, and the run is marked `aborted: ...` in `sync_runs.note`. Run `sync`
  again for the rest.
- A ring that answers nothing at all costs about 2.5 minutes before the sync gives up. It never waits forever.

> [!IMPORTANT]
> Do not start a sync a few minutes before midnight. If the date changes while it runs, stress, SpO2, sleep, HRV and
> temperature are skipped with a warning (the ring dates those by "days ago") and need a second run.

## Live heart rate

| &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;Command&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | What it does |
|---|---|
| `crt live RING`<br>`[--seconds N]`<br>`[--method auto\|1e\|69]`<br>`[--store]` | Start a heart-rate measurement and print one line per reading (seconds since the start, bpm, `...` while the ring has no value yet, and `worn incorrectly` / `temporary error` if it says so). Then print a summary: which method worked, seconds to the first value, count, min / avg / max, any error replies, battery before and after. `N` defaults to 60 (max 3600). Changes no settings and does not set the clock. |

> [!WARNING]
> **The current code has only been run against the fake ring in the tests.** An earlier version ran on a real R09
> (see [Tested on](../README.md#tested-on)).

```powershell
.venv\Scripts\crt live A
.venv\Scripts\crt --session live1 live A --seconds 120 --store
```

### How `live` works

- `--method 1e` is the real-time stream (`1e 01` start, `1e 03` keep-alive after every 30 packets and at least every
  20 s, `1e 02` stop). `--method 69` is the measurement session (`69 01 01`, `69 01 03`, `6a 01 00 00`).
- `--method auto` (default) starts with `1e`. If the ring refuses it (`9e ee`) or sends no `1e` packet at all within
  10 s, it is stopped and `69` is used. `N` is the total time, the 10 s wait included.
- The first value usually takes 10-20 s. Wear the ring snugly, sensor on the palm side, and keep still.
- The stop packet is always sent before the command ends: when the time is up, on Ctrl+C, and on an error. Only a ring
  that has already disconnected gets none (it stops by itself after about 60 s without a keep-alive).
- `--store` saves the readings that have a value as metric `hr_live` (one row per reading, `duration_s` 1, time of
  arrival on this PC). They are kept apart from the ring's own `hr` history and do not change the daily summary.
  `summary` lists them under "Stored data".
- Exit code 1 if no value arrived at all.

## Raw sensor stream and on-demand measurements

| &nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;Command&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp; | What it does |
|---|---|
| `crt raw RING`<br>`[--seconds N]`<br>`[--short-form]`<br>`[--csv PATH]`<br>`[--with-hr]` | Switch the ring's raw mode on (`a1 04 04`), print one line per packet (seconds since the start, kind, decoded fields, raw hex), switch it off again (`a1 05`, `a1 05`, `a1 02`, 200 ms apart), then print a summary. `N` defaults to 30 (max 3600). Always writes a CSV. |
| `crt sensors-off RING` | Connect and send every stop / off packet without response: `a1 05` twice, `a1 02`, `1e 02`, `6a 03 / 08 / 0a 00 00`, and `6a 0b 00 00` only when the hardware string identifies an R09. Then disconnect. Exit code 1 if a write failed. |
| `crt measure RING spo2\|stress\|hrv\|temperature\|all`<br>`[--timeout S]`<br>`[--store]` | Take one on-demand measurement (`all` = each in turn, 2 s apart) and print every reply: seconds, error byte, value, bytes 4..14 as hex, and `ibi_ms` when bytes 6-7 are not zero. Then one final line per measurement. |

> [!WARNING]
> **The current code has only been run against the fake ring in the tests.** An earlier `raw` ran on a real R09 (see
> [Tested on](../README.md#tested-on)). The `a1` raw mode is a factory/debug path (a hidden mode meant for factory
> testing). How it behaves on `RT09CR2_3.00.03` is documented in colmi-ring-firmware,
> [doc 02](https://github.com/danbiocchi/colmi-ring-firmware/blob/main/docs/02-cmd-6e40.md) and
> [doc 05 §6.3](https://github.com/danbiocchi/colmi-ring-firmware/blob/main/docs/05-hr-spo2.md).

**Raw data is ONE sample per second on stock firmware**: one accelerometer, one PPG and one SpO2-channel packet each
second. That shows posture, slow movement and slow trends. It cannot show the shape of a quick finger flick, and it
cannot show heartbeats in the PPG (that needs 25 samples a second or more). The only motion signal in the raw stream is
the 3-axis accelerometer. There is no gyroscope packet.

> [!CAUTION]
> **A disconnect does NOT end raw mode.** If the ring's lights stay on, put it on the charger for a few seconds.

### Examples

```powershell
.venv\Scripts\crt --session raw1 raw A
.venv\Scripts\crt --session raw-hr raw A --seconds 60 --with-hr
.venv\Scripts\crt --session spot1 measure A all --store
.venv\Scripts\crt --session hrv1 measure A hrv --timeout 180
```

### Full reference: `raw`

- Packets: `a1 01` SpO2 / "blood" channel (`raw`, plus bytes `b5`, `b7`, `b9` whose meaning is unverified), `a1 02`
  PPG (`raw`, `max`, `min`, `diff`), `a1 03` accelerometer. Anything else (e.g. `a1 05`) is shown as an unknown
  subtype with its hex.
- The accelerometer packet is decoded **both** ways on every line: the R09-style 12-bit packed form (`x`, `y`, `z` in
  g at 512 counts per g, and `|g|`) and three signed 16-bit big-endian values (highest byte first; counts and `|v|`;
  the scale and which value is which axis are unknown here). For `RT09CR2_3.00.03`, colmi-ring-firmware doc 05 §6.3
  reads it from the code and a capture as three signed 16-bit big-endian values.
- The summary gives packets and observed rate per kind, the mean `|g|` under each decode and which is closer to 1.0 g,
  a low-byte check, PPG raw min / max / mean, and the battery before and after. Keep the ring lying still for the
  accelerometer check.
- The two decodes are close to proportional (a 12-bit packed frame read as 16-bit gives about 16 times the counts,
  which is 1 g at the common 8192 counts per g), so "closer to 1.0 g" alone can be a near tie. The low-byte check is
  the sharper test: the 12-bit packed format never uses the upper half of bytes 3, 5 and 7, and true 16-bit data does.
- CSV (a plain-text table that opens in a spreadsheet): `data\raw\raw-YYYYMMDD-HHMMSS.csv` at the repo root unless
  `--csv PATH` is given. Columns: `t_utc`, `elapsed_s`, `kind`, `hex`, then every decoded field (`raw`, `max`, `min`,
  `diff`, `b5`, `b7`, `b9`, `x12`, `y12`, `z12`, `gx12`, `gy12`, `gz12`, `mag12`, `x16`, `y16`, `z16`, `mag16`, `sub`,
  `bpm`). Each row is written before it is printed, so a run that is cut short keeps its rows.
- `--short-form` switches raw mode on with `a1 04` instead of `a1 04 04`. Try it if the long form gives nothing.
- `--with-hr` is an **experiment**: it starts the live heart-rate stream (`1e 01`) first and then raw mode, to learn
  whether the ring runs both. The summary gives heart-rate packets per second and raw packets per second. Heart-rate
  rows go into the CSV as kind `hr`. Both are stopped at the end (raw off first, then `1e 02`). Without this flag,
  heart rate is never started.
- The ring's LEDs stay on while raw mode runs. The off sequence (`a1 05`, `a1 05`, `a1 02`, 200 ms apart) is always
  sent when the time is up, on Ctrl+C and on an error (one retry if a write fails).
- On `RT09CR2_3.00.03` only `a1 05` really ends `a1 04`. `a1 02` only undoes `a1 01` / `a1 06`, so with `a1 02` alone
  the sensor and its LEDs stay on with no notifications (no packets reach the PC). `a1 02` is still sent last for
  older firmware. The earlier version of this tool stopped raw mode with `a1 02` only: after its real-ring run on
  2026-12-01, the next two connect attempts found no ring (colmi-ring-firmware doc 07).
- After a normal end, colmi-ring-tools listens for 2 s. If raw packets are still arriving, it sends the whole off
  sequence once more, and warns if they still keep coming.
- **A disconnect does NOT end raw mode.** If the ring's lights stay on, put it on the charger for a few seconds.
- Every connect sends one `a1 05` right after the introduction (harmless when raw mode is off), to clear a raw mode
  left on by an older version or a crash. An `a1 ff` reply (charging, or unknown sub-command) is treated as a refusal,
  like `a1 ee`.
- Exit code 1 if no raw packet arrived at all.

### Full reference: `measure`

- Packets: start `69 <type> 01`, keep-alive `69 <type> 03` every 10 s (and after every 10 replies), stop
  `6a <type> 00 00`. Types: `03` SpO2, `08` stress, `0a` HRV, `0b` temperature.
- Temperature is only known on the R09. It is sent only to a ring whose hardware string says R09 (RT09...), refused for
  any other ring (an R12, or one that could not be identified), and left out of `all` for those.
- No keep-alive is sent into the silence after a value (HRV sends one value and stops). After a stop / off packet the
  tool waits 0.3 s before disconnecting so the packet really goes out.
- Replies come about once a second. Value 0 means "still measuring". SpO2 sends about 50 of those first. HRV on an R09
  was seen to send about 114 and then **one** value. Temperature is shown as `value / 10 + 20` degrees C.
- A measurement ends when the same plausible value arrives in 3 packets in a row, when a plausible value is followed by
  5 s of silence (the HRV case), or at the timeout (default 90 s, HRV 150 s). A value seen but never held for 3 packets
  is printed as `NOT CONFIRMED` and is not stored. No reply at all for 20 s ends it early.
- Bytes 4..14 of every reply are printed and are in the capture file, so the one unreplicated report of an inter-beat
  interval in bytes 6-7 (u16 little-endian: an unsigned 16-bit number, lowest byte first) can be checked. The final
  line says whether those bytes were ever non-zero.
- The stop packet is always sent before the command ends (one retry if the write fails), unless the ring has already
  disconnected.
- `--store` saves the final values as metrics `spo2_spot`, `stress_spot`, `hrv_spot` and `skin_temp_spot_c` (one row
  each, `duration_s` 1). They are kept apart from the ring's own history and do not change the daily summary.
- Exit code 1 unless every requested measurement gave a final value.

### One session at a time

Raw mode, live heart rate, a measurement and a history sync never run at the same time: each holds the connection until
its stop packet is out. `raw --with-hr` is the one deliberate exception.

## Global options

These go before the command, e.g. `crt --session day1 sync A`.

| Option | What it does |
|---|---|
| `--capture-dir DIR` | Where capture files go (default: `data\captures`). |
| `--db PATH` | The database file (default: `data\colmi-ring-tools.sqlite`). |
| `--session NAME` | A label added to the capture file name. |
| `-v` or `--verbose` | Show tracebacks (Python's full error report) on failure. |
| `--version` | Print the colmi-ring-tools version. |

Every command that connects prints the path of its capture file at the end. Rings are handled one at a time.

## Database and captures

### Database

`sync` and `settings` write to `data\colmi-ring-tools.sqlite` at the repo root (`--db PATH` or `COLMI_RING_TOOLS_DATA`
to change it). It holds:

- every raw packet of every sync (`raw_packets`, never rewritten);
- the decoded samples and sleep sessions;
- a log of the settings as read.

Times are stored in UTC with the local offset alongside. The ring itself runs on local time.

### Captures

Every packet sent and received is appended to a JSONL file (one JSON object per line) in `data\captures\` at the repo
root: `colmi-ring-tools-YYYYMMDD-HHMMSS[-session].jsonl`, flushed after each line.

Captures are never edited or overwritten. Decoding is a separate step that can be re-run. Set the
`COLMI_RING_TOOLS_DATA` environment variable to write somewhere else.

## Full allowlist

Every byte pattern colmi-ring-tools may send, and the forms it refuses. Two functions decide what may be sent:
`protocol.is_permitted_v1()` for 16-byte commands and `protocol.is_permitted_v2()` for big-data requests (the history
requests that go to the ring's second channel). Nothing else decides. The packet builders and the two write methods in
`ble.py` both call them.

16-byte commands (unused bytes must be zero):

| Bytes | Meaning |
|---|---|
| `01 YY MM DD hh mm ss` | set time |
| `03` | battery |
| `04 02 0a 47 42` | phone name |
| `50 55 aa` | find device |
| `15 <ts LE32>` | heart-rate history |
| `16 01` / `16 02 <01 on, 02 off> <minutes>` | read / write the auto heart-rate setting |
| `21 01` | read goals |
| `2c 01`, `36 01`, `38 01` / `.. 02 <00 or 01>` | read / write the SpO2, stress, HRV setting |
| `3a 03 01` / `3a 03 02 <00 or 01>` | read / write the temperature setting |
| `37` | stress history |
| `39 <daysAgo 0..6>` | HRV history |
| `43 <daysAgo 0..7> 0f 00 5f 01` | activity history |
| `1e 01` / `1e 02` / `1e 03` | live heart-rate stream: start / stop / continue |
| `69 <type> 01` / `69 <type> 03` | measurement session: start / continue, for type `01` heart rate, `03` SpO2, `08` stress, `0a` HRV, `0b` temperature |
| `6a <type> 00 00` | measurement session: stop, same five types |
| `a1 04 04` / `a1 04` | raw sensor stream on (long / short form) |
| `a1 05` | raw sensor stream stop (the off that really ends `a1 04` on `RT09CR2_3.00.03`; every byte after `05` must be zero) |
| `a1 02` | raw sensor stream off (legacy; on `RT09CR2_3.00.03` it only undoes `a1 01` / `a1 06`) |

`ts LE32` is a timestamp written as a 32-bit little-endian number (lowest byte first).

Every other `1e` / `69` / `6a` / `a1` form is refused. That includes:

- `1e 33` (a keep-alive bug in another client);
- `69 <type> 00` and `69 <type> 25` (the vendor app's start forms);
- every other measurement type (`69 02` blood pressure, `04`, `05`, `06`, `07` ECG, `09` blood sugar, anything above
  `0b`);
- `a1 01`, `a1 03`, `a1 06`, `a1 05` with any non-zero byte after it, and every other `a1` sub-byte.

Big-data requests, exactly these three byte strings: `bc 27 01 00 ff 00 ff` (sleep), `bc 2a 01 00 ff 00 ff` (SpO2),
`bc 25 01 00 3e 81 02` (temperature).

### Services and characteristics

A characteristic is one Bluetooth endpoint on the ring that the PC writes to or reads from, and a service is a group
of characteristics. Commands go only to `6e400002`, big-data requests only to `de5bf72a`. A ring that has only the
big-data service is refused at connect: some R09 units are reported to take commands there, but that is unverified,
and the test rings have both services.

`raw` shows the ring's raw sensor stream; it does not send bytes you type. A new command goes on the allowlist only
after it is documented in the protocol notes
([colmi-ring-firmware docs](https://github.com/danbiocchi/colmi-ring-firmware/tree/main/docs)), and never if
they mark it never-send or dangerous.
