"""colmi-ring-tools command line. Run `python -m colmi_ring_tools --help`.

One ring at a time, sequentially. Every command that connects writes a capture
file and prints its path at the end. `summary` and `label` only read / write the
database and never use Bluetooth.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import datetime
import pathlib
import re
import sys
import traceback
from types import SimpleNamespace
from typing import Sequence

from . import __version__, ble, protocol
from .ble import FoundRing, RingError, RingSession
from .capture import CaptureLog, default_capture_dir
from .store import Store, default_data_dir, default_db_path
from .sync import sync_ring

_ADDRESS_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


# --- Pure helpers (tested without Bluetooth) --------------------------------


def looks_like_address(text: str) -> bool:
    return bool(_ADDRESS_RE.match(text))


def resolve_target(fragment: str, rings: Sequence[FoundRing]) -> FoundRing:
    """Pick the one scanned ring whose name contains the fragment (case-insensitive)."""
    wanted = fragment.lower()
    matches = [r for r in rings if r.name and wanted in r.name.lower()]
    if not matches:
        seen = ", ".join(r.name or r.address for r in rings) or "no rings at all"
        raise RingError(
            f'No ring with "{fragment}" in its name was found (saw: {seen}). '
            "Is the QRing app or a phone still connected to it? Is it on the charger / awake?"
        )
    if len(matches) > 1:
        names = ", ".join(f"{r.name} [{r.address}]" for r in matches)
        raise RingError(f'"{fragment}" matches more than one ring: {names}. Be more specific.')
    return matches[0]


def capability_flags(caps: protocol.Capabilities | None) -> str:
    if caps is None:
        return "no reply"
    flags = [
        label
        for label, on in (
            ("temperature", caps.supports_temperature),
            ("realtek", caps.realtek_mcu),
            ("hrv", caps.supports_hrv),
            ("stress", caps.supports_stress),
        )
        if on
    ]
    return ", ".join(flags) or "none"


def format_markdown_row(info: dict, label: str = "") -> str:
    """One Markdown table row describing a ring, for the user's own notes.

    Columns: Label | Model | Bluetooth name | Address | Hardware string | Firmware | Size | Capability flags
    Label and Size are left for the user to fill in.
    """
    caps = info.get("capabilities")
    flags = capability_flags(caps)
    if caps is not None:
        flags += f" (`{caps.raw_hex}`)"
    cells = [
        label,
        info.get("model") or "?",
        info.get("name") or "",
        info.get("address") or "",
        info.get("hardware") or "?",
        info.get("firmware") or "?",
        "",
        flags,
    ]
    return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"


def format_info(info: dict) -> str:
    battery = info.get("battery")
    caps = info.get("capabilities")
    lines = [
        f"Name:         {info.get('name') or '(unknown)'}",
        f"Model:        {info.get('model') or '(unknown)'}",
        f"Address:      {info.get('address')}",
        f"Hardware:     {info.get('hardware') or '(not readable)'}",
        f"Firmware:     {info.get('firmware') or '(not readable)'}",
        f"Battery:      {str(battery.percent) + '%' if battery else 'no reply'}",
        f"Charging:     {('yes' if battery.charging else 'no') if battery else 'no reply'}",
        f"Capabilities: {capability_flags(caps)}",
    ]
    if caps is not None:
        lines.append(f"  raw reply:  {caps.raw_hex}")
    return "\n".join(lines)


def format_scan(rings: Sequence[FoundRing]) -> str:
    lines = [f"{'NAME':<24} {'MODEL':<6} {'ADDRESS':<18} RSSI"]
    for r in rings:
        rssi = "?" if r.rssi is None else str(r.rssi)
        lines.append(f"{(r.name or '(no name)'):<24} {(r.model or '-'):<6} {r.address:<18} {rssi}")
    return "\n".join(lines)


SETTING_LABELS = {
    "hr": "Heart rate",
    "spo2": "SpO2",
    "stress": "Stress",
    "hrv": "HRV",
    "temperature": "Temperature",
}


def format_setting(kind: str, state: protocol.SettingState | None) -> str:
    label = f"{SETTING_LABELS[kind] + ':':<13}"
    if state is None:
        return f"{label}no answer"
    text = "on" if state.enabled else "off"
    if state.interval_minutes is not None:
        text += f", every {state.interval_minutes} min"
    if state.action != "read":
        text += f" [reply was a {state.action} acknowledgement, not a read answer]"
    return f"{label}{text}   (raw {state.raw_hex})"


def format_goals(goals: protocol.Goals | None) -> str:
    if goals is None:
        return "Goals:       no answer"
    return (
        f"Goals:       {goals.steps} steps, {goals.calories} calories, {goals.distance_m} m, "
        f"{goals.sport_minutes} min sport, {goals.sleep_minutes} min sleep   (raw {goals.raw_hex})"
    )


def enable_all_plan(hr_interval: int, temperature: bool) -> list[tuple[str, bytes]]:
    """The exact packets `settings --enable-all` sends, in order."""
    plan = [("hr", protocol.setting_write_request("hr", True, hr_interval))]
    for kind in ("spo2", "stress", "hrv"):
        plan.append((kind, protocol.setting_write_request(kind, True)))
    if temperature:
        plan.append(("temperature", protocol.setting_write_request("temperature", True)))
    return plan


def _num(value: float | None, digits: int = 0) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def _hm(iso: str) -> str:
    return iso[11:16]


def format_summary(summary: dict) -> str:
    """A few lines for one day, from Store.daily_summary()."""
    s = summary
    lines = [s["date"]]
    if s["hr_count"]:
        lines.append(
            f"  Heart rate: {_num(s['hr_min'])}-{_num(s['hr_max'])} bpm, avg {_num(s['hr_avg'])}, "
            f"resting {_num(s['resting_hr'])} ({s['hr_count']} readings)"
        )
    else:
        lines.append("  Heart rate: no data")
    if s["steps"] is None and s["calories"] is None and s["distance_m"] is None:
        lines.append("  Activity:   no data")
    else:
        km = "-" if s["distance_m"] is None else f"{s['distance_m'] / 1000:.2f}"
        lines.append(
            f"  Activity:   {_num(s['steps'])} steps, {km} km, {_num(s['calories'])} kcal"
        )
    lines.append(
        "  SpO2:       no data"
        if s["spo2_min"] is None
        else f"  SpO2:       {_num(s['spo2_min'])}-{_num(s['spo2_max'])} %"
    )
    lines.append(
        "  HRV:        no data" if s["hrv_avg"] is None else f"  HRV:        avg {_num(s['hrv_avg'])} ms"
    )
    lines.append(
        "  Stress:     no data" if s["stress_avg"] is None else f"  Stress:     avg {_num(s['stress_avg'])}"
    )
    lines.append(
        "  Skin temp:  no data"
        if s["skin_temp_min"] is None
        else f"  Skin temp:  {_num(s['skin_temp_min'], 1)}-{_num(s['skin_temp_max'], 1)} C"
    )
    sleep = s["sleep"]
    if sleep is None:
        lines.append("  Sleep:      no data")
    else:
        asleep = sleep["minutes_asleep"]
        stages = ", ".join(f"{name} {minutes}" for name, minutes in sorted(sleep["minutes_by_stage"].items()))
        lines.append(
            f"  Sleep:      {_hm(sleep['start'])} -> {_hm(sleep['end'])}, "
            f"asleep {asleep // 60} h {asleep % 60:02d} min"
            + (f" (minutes: {stages})" if stages else "")
        )
    return "\n".join(lines)


def format_coverage(coverage: dict) -> str:
    if not coverage:
        return "Stored data: none"
    lines = ["Stored data (times in UTC):"]
    for metric, c in coverage.items():
        lines.append(f"  {metric:<12} {c['count']:>6} rows  {c['first']} .. {c['last']}")
    return "\n".join(lines)


def device_title(device: dict) -> str:
    label = f"{device['label']}: " if device.get("label") else ""
    return f"{label}{device.get('name') or '(no name)'} [{device['address']}] {device.get('model') or ''}".rstrip()


def find_stored_devices(devices: Sequence[dict], target: str) -> list[dict]:
    """Stored rings matching an address, a label (exact) or a name fragment."""
    wanted = target.lower()
    if looks_like_address(target):
        return [d for d in devices if d["address"] == normalize_address(target)]
    by_label = [d for d in devices if (d.get("label") or "").lower() == wanted]
    if by_label:
        return by_label
    return [d for d in devices if d.get("name") and wanted in d["name"].lower()]


LIVE_METRIC = "hr_live"  # metric name of stored live heart-rate readings (duration_s 1)
LIVE_METHOD_NAMES = {"1e": "1e (real-time stream)", "69": "69 (measurement session)"}


def format_live_line(sample: ble.LiveSample) -> str:
    """One line per live packet: elapsed seconds, bpm ("..." while there is none), error text."""
    error = protocol.live_hr_error_text(sample.hr.error)
    value = f"{sample.hr.bpm:>3} bpm" if sample.hr.bpm else "..."
    if sample.hr.bpm and not error and not sample.hr.valid:
        error = "not a heart rate, ignored"
    return f"{sample.elapsed:6.1f} s  {value}" + (f"  ({error})" if error else "")


def format_live_summary(
    samples: Sequence[ble.LiveSample], error_replies: Sequence[str] = (), ended: str = "completed"
) -> str:
    """Summary of a live session, from the packets that arrived (works for a cut-short one too)."""
    valid = [s for s in samples if s.hr.valid]
    method = samples[-1].hr.method if samples else None
    lines = ["Live heart rate summary:"]
    lines.append(f"  Method that worked:  {LIVE_METHOD_NAMES[method] if method else 'none'}")
    if valid:
        bpm = [s.hr.bpm for s in valid]
        lines.append(f"  First value after:   {valid[0].elapsed:.1f} s")
        lines.append(f"  Readings:            {len(valid)} with a value, {len(samples) - len(valid)} without")
        lines.append(f"  Min / avg / max:     {min(bpm)} / {sum(bpm) / len(bpm):.1f} / {max(bpm)} bpm")
    else:
        lines.append(f"  Readings:            none with a value ({len(samples)} packets without one)")
    worn = sum(1 for s in samples if s.hr.error)
    if worn:
        lines.append(f"  Packets with an error flag (worn incorrectly / temporary): {worn}")
    if error_replies:
        lines.append("  Error replies:       " + ", ".join(error_replies))
    else:
        lines.append("  Error replies:       none")
    if ended == "disconnected":
        lines.append("  The ring disconnected before the time was up.")
    elif ended == "interrupted":
        lines.append("  Ended before the time was up.")
    return "\n".join(lines)


# --- Raw sensor stream: lines, CSV rows, summary -------------------------------

RAW_CSV_FIELDS = (
    "raw", "max", "min", "diff", "b5", "b7", "b9",
    "x12", "y12", "z12", "gx12", "gy12", "gz12", "mag12",
    "x16", "y16", "z16", "mag16",
    "sub", "bpm",
)  # fmt: skip
RAW_CSV_COLUMNS = ("t_utc", "elapsed_s", "kind", "hex", *RAW_CSV_FIELDS)
# Counts per g a 16-bit accelerometer usually has (+-2, 4, 8, 16, 32 g full scale).
ACCEL_16BIT_SCALES = (16384, 8192, 4096, 2048, 1024)
RAW_KIND_ORDER = ("spo2", "ppg", "accel", "unknown")


def default_raw_csv_path(now: datetime.datetime | None = None) -> pathlib.Path:
    """<repo root>/data/raw/raw-YYYYMMDD-HHMMSS.csv (or under $COLMI_RING_TOOLS_DATA)."""
    now = now or datetime.datetime.now()
    return default_data_dir() / "raw" / f"raw-{now:%Y%m%d-%H%M%S}.csv"


def _utc_stamp() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def raw_csv_row(t_utc: str, elapsed: float, kind: str, hex_text: str, fields: dict) -> list:
    """One CSV row in RAW_CSV_COLUMNS order; a field this kind does not have stays empty."""
    row: list = [t_utc, f"{elapsed:.3f}", kind, hex_text]
    for name in RAW_CSV_FIELDS:
        value = fields.get(name, "")
        row.append(f"{value:.6f}" if isinstance(value, float) else value)
    return row


def format_raw_line(event: ble.RawEvent) -> str:
    """One line per raw packet. The accelerometer line shows BOTH decodes and both magnitudes."""
    sample, f = event.sample, event.sample.fields
    head = f"{event.elapsed:6.1f} s  "
    if sample.kind == "accel":
        body = (
            f"accel  12-bit x={f['gx12']:+.3f} y={f['gy12']:+.3f} z={f['gz12']:+.3f} |g|={f['mag12']:.3f}"
            f"  16-bit {f['x16']:+6d} {f['y16']:+6d} {f['z16']:+6d} |v|={f['mag16']:.0f}"
        )
    elif sample.kind == "unknown":
        body = f"a1 {f['sub']:02x}  (unknown subtype)"
    else:
        body = f"{sample.kind:<5}  " + " ".join(f"{name}={value}" for name, value in f.items())
    return f"{head}{body}  {sample.hex}"


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values)


def _sd(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = _mean(values)
    return (sum((v - m) ** 2 for v in values) / (len(values) - 1)) ** 0.5


def accel_summary(samples: Sequence[protocol.RawSample]) -> dict | None:
    """Numbers for telling the two accelerometer decodes apart, from the accel packets.

    mean12 / sd12: |g| under the 12-bit packed decode. mean16 / sd16: vector
    length in counts under the 16-bit decode; scale16 is the usual counts-per-g
    value that brings it closest to 1 g and g16 the result. closer: which of
    the two is nearer to 1.0 g. high_nibble: packets in which the low byte of
    an axis ([3], [5] or [7]) has a non-zero upper nibble. The 12-bit packed
    format never does that; true 16-bit data does it most of the time.
    """
    accel = [s for s in samples if s.kind == "accel"]
    if not accel:
        return None
    mag12 = [s.fields["mag12"] for s in accel]
    mag16 = [s.fields["mag16"] for s in accel]
    mean16 = _mean(mag16)
    scale16 = min(ACCEL_16BIT_SCALES, key=lambda scale: abs(mean16 / scale - 1))
    high_nibble = 0
    for s in accel:
        data = bytes.fromhex(s.hex)
        if any(data[i] & 0xF0 for i in (3, 5, 7)):
            high_nibble += 1
    mean12 = _mean(mag12)
    g16 = mean16 / scale16
    return {
        "count": len(accel),
        "mean12": mean12,
        "sd12": _sd(mag12),
        "mean16": mean16,
        "sd16": _sd(mag16),
        "scale16": scale16,
        "g16": g16,
        "closer": "12-bit" if abs(mean12 - 1) <= abs(g16 - 1) else "16-bit",
        "high_nibble": high_nibble,
    }


def _hz(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.2f} Hz"


def format_raw_summary(
    events: Sequence[ble.RawEvent],
    hr: Sequence[ble.LiveSample] = (),
    ended: str = "completed",
    still_streaming: bool | None = None,
    with_hr: bool = False,
    off_resent: bool = False,
) -> str:
    """Summary of a raw session, from the packets that arrived (works for a cut-short one too)."""
    counts, rates = ble.raw_counts(events), ble.raw_rates(events)
    lines = ["Raw stream summary:"]
    kinds = [k for k in RAW_KIND_ORDER if k in counts] + sorted(set(counts) - set(RAW_KIND_ORDER))
    if kinds:
        lines.append(
            "  Packets / rate:   " + ", ".join(f"{k} {counts[k]} ({_hz(rates[k])})" for k in kinds)
        )
    else:
        lines.append("  Packets / rate:   no raw packets arrived")
    unknown = sorted({e.sample.fields["sub"] for e in events if e.sample.kind == "unknown"})
    if unknown:
        lines.append("  Unknown subtypes: " + ", ".join(f"a1 {sub:02x}" for sub in unknown))
    accel = accel_summary([e.sample for e in events])
    if accel is not None:
        lines.append(f"  Accel 12-bit:     mean |g| = {accel['mean12']:.3f} (sd {accel['sd12']:.3f})")
        lines.append(
            f"  Accel 16-bit:     mean |v| = {accel['mean16']:.0f} counts (sd {accel['sd16']:.0f})"
            f" = {accel['g16']:.3f} g if the scale is {accel['scale16']} counts/g (the closest usual scale)"
        )
        lines.append(
            f"  Closer to 1.0 g:  {accel['closer']} decode (12-bit is off by {abs(accel['mean12'] - 1):.3f} g,"
            f" 16-bit by {abs(accel['g16'] - 1):.3f} g). Only meaningful if the ring was lying still."
        )
        lines.append(
            f"  Low-byte check:   upper nibble of bytes 3/5/7 non-zero in {accel['high_nibble']} of"
            f" {accel['count']} packets (never = 12-bit packed, often = true 16-bit)"
        )
        lines.append(
            "                    A 12-bit packed frame read as 16-bit gives about 16 x the counts, so both"
            " decodes can land near 1 g; the low-byte check is the sharper test."
        )
    ppg = [e.sample.fields["raw"] for e in events if e.sample.kind == "ppg"]
    if ppg:
        lines.append(f"  PPG raw:          min {min(ppg)}, max {max(ppg)}, mean {_mean(ppg):.1f}")
    if with_hr:
        valid = sum(1 for s in hr if s.hr.valid)
        hr_rate = ble.packet_rate(s.t for s in hr)
        raw_rate = ble.packet_rate(e.t for e in events)
        lines.append(
            f"  Heart rate (1e):  {len(hr)} packets ({_hz(hr_rate).replace(' Hz', ' /s')}), {valid} with a value"
        )
        lines.append(f"  Raw, all kinds:   {len(events)} packets ({_hz(raw_rate).replace(' Hz', ' /s')})")
        if hr and events:
            verdict = "both streams ran together"
        elif events:
            verdict = "raw data arrived, heart rate did NOT while raw mode was on"
        elif hr:
            verdict = "heart rate arrived, raw data did NOT"
        else:
            verdict = "neither stream delivered anything"
        lines.append(f"  Experiment:       {verdict}")
    if ended == "disconnected":
        lines.append("  The ring disconnected before the time was up.")
    elif ended == "interrupted":
        lines.append("  Ended before the time was up.")
    elif ended == "refused":
        lines.append("  The ring answered raw-on with an error reply.")
    elif ended == "no data":
        lines.append("  The ring sent no raw packet after raw-on.")
    if still_streaming:
        lines.append(
            "  WARNING: raw packets kept arriving after the off sequence (a1 05, a1 05, a1 02), even after it"
            " was sent a second time. If the ring's lights stay on, put it on the charger for a few seconds."
        )
    elif still_streaming is False:
        again = " (sent a second time)" if off_resent else ""
        lines.append(f"  Off:              the stream stopped after the off sequence a1 05, a1 05, a1 02{again}")
    return "\n".join(lines)


# --- On-demand measurements: lines and results ----------------------------------

MEASURE_LABELS = {"spo2": "SpO2", "stress": "Stress", "hrv": "HRV", "temperature": "Temperature"}
# metric names of stored spot measurements (duration_s 1), kept apart from the ring's own history
MEASURE_METRICS = {
    "spo2": "spo2_spot",
    "stress": "stress_spot",
    "hrv": "hrv_spot",
    "temperature": "skin_temp_spot_c",
}
MEASURE_GAP = 2.0  # seconds between two measurements of `measure RING all`


def format_measure_line(sample: ble.MeasureSample) -> str:
    """One line per measurement reply: elapsed, error byte, value byte, bytes 4..14, bytes 6-7 if set."""
    m = sample.measure
    if m.value:
        meaning = protocol.format_measure_value(m.kind, m.value)
        if not m.error and not m.plausible:
            meaning += ", not plausible, ignored"
    else:
        meaning = "measuring"
    text = f"{sample.elapsed:6.1f} s  err={m.error} value={m.value:<3} ({meaning})  tail {m.tail_hex}"
    if m.ibi_ms:
        text += f"  ibi_ms={m.ibi_ms}"
    error = protocol.live_hr_error_text(m.error)
    return text + (f"  [{error}]" if error else "")


def format_measure_result(result: ble.MeasureResult) -> str:
    """The final line(s) for one measurement."""
    label = MEASURE_LABELS[result.kind]
    packets = len(result.samples)
    flagged = sum(1 for s in result.samples if s.measure.error)
    detail = f"{packets} packets, {result.zero_frames} zero frames"
    if flagged:
        detail += f", {flagged} with an error flag"
    value = None if result.raw is None else protocol.format_measure_value(result.kind, result.raw)
    if result.ended == "value":
        text = f"{value} (held for {ble.MEASURE_HOLD} packets, first seen after {result.first_value_s:.1f} s; {detail})"
    elif result.ended == "single value":
        text = f"{value} (the ring sent it and then went quiet, after {result.first_value_s:.1f} s; {detail})"
    elif result.ended == "refused":
        text = "refused by the ring (" + ", ".join(result.error_replies) + ")"
    elif result.ended == "no data":
        text = "no reply at all"
    else:
        why = "the ring disconnected" if result.ended == "disconnected" else "timed out"
        if value is None:
            text = f"no value ({why}; {detail})"
        else:
            text = f"{value} NOT CONFIRMED ({why} before it was held for {ble.MEASURE_HOLD} packets; {detail})"
    lines = [f"{label + ':':<13}{text}"]
    ibi = result.ibi_values
    if ibi:
        lines.append(
            f"             bytes 6-7 non-zero in {len(ibi)} of {packets} packets"
            f" (u16 LE {min(ibi)}..{max(ibi)}): possible inter-beat interval, see the capture"
        )
    elif packets:
        lines.append(f"             bytes 6-7 were 0 in all {packets} packets (no inter-beat interval there)")
    return "\n".join(lines)


def _battery_text(battery: protocol.BatteryInfo | None) -> str:
    if battery is None:
        return "no reply"
    return f"{battery.percent}%" + (" (charging)" if battery.charging else "")


def _positive_seconds(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not 0 < value <= 3600:
        raise argparse.ArgumentTypeError("must be more than 0 and at most 3600")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crt",
        description="Talk to Colmi R09 / R12 rings over Bluetooth LE. "
        "Only allowlisted commands can be sent: set time, battery, phone name, find device, "
        "history requests, the five measurement settings, live heart rate, the raw sensor stream "
        "and the SpO2 / stress / HRV / temperature measurements.",
    )
    parser.add_argument("--version", action="version", version=f"colmi-ring-tools {__version__}")
    parser.add_argument("--capture-dir", help="where capture files go (default: data/captures)")
    parser.add_argument("--db", metavar="PATH", help="SQLite database file (default: data/colmi-ring-tools.sqlite)")
    parser.add_argument("--session", metavar="NAME", help="label added to the capture file name")
    parser.add_argument("-v", "--verbose", action="store_true", help="show tracebacks on failure")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("scan", help="list nearby rings: name, model, address, RSSI")
    p.add_argument("--timeout", type=float, default=10.0, metavar="S", help="seconds per scan (default 10)")
    p.add_argument("--all", action="store_true", dest="all_devices", help="list every BLE device, not only rings")

    p = sub.add_parser(
        "info",
        help="connect to each ring in turn and print hardware, firmware, battery, capabilities "
        "(sets the ring clock to local time)",
    )
    p.add_argument("targets", nargs="*", metavar="RING", help='address or name fragment, e.g. "R09_0605" or "0605"')
    p.add_argument("--all-rings", action="store_true", help="every ring found by a scan")

    ring_help = "address, name fragment, or a label stored with `label`"
    p = sub.add_parser("battery", help="read the battery level")
    p.add_argument("target", metavar="RING", help=ring_help)

    p = sub.add_parser("find", help="flash the LED so you can tell which physical ring this is")
    p.add_argument("target", metavar="RING", help=ring_help)

    p = sub.add_parser("set-time", help="set the ring clock to local time and print its capabilities")
    p.add_argument("target", metavar="RING", help=ring_help)

    p = sub.add_parser(
        "monitor", help="stay connected and print every received packet (sends only the handshake)"
    )
    p.add_argument("target", metavar="RING", help=ring_help)
    p.add_argument("--seconds", type=float, default=60.0, metavar="N", help="how long to listen (default 60, 0 = until Ctrl+C)")

    p = sub.add_parser(
        "sync",
        help="read all stored history (steps, HR, stress, SpO2, sleep, HRV, temperature) into the "
        "database (sets the ring clock to local time; changes no settings)",
    )
    p.add_argument("target", metavar="RING", help=ring_help)
    p.add_argument("--days", type=int, default=7, choices=range(0, 8), metavar="N", help="days back, 0..7 (default 7)")

    p = sub.add_parser(
        "settings",
        help="read the measurement settings and goals; with --enable-all, switch all measurements on "
        "(--enable-all also sets the ring clock to local time; plain `settings` writes nothing)",
    )
    p.add_argument("target", metavar="RING", help=ring_help)
    p.add_argument(
        "--enable-all",
        action="store_true",
        help="WRITE: heart rate on at --hr-interval, SpO2 / stress / HRV on, temperature on if supported. "
        "Sets the ring clock first (the reply says whether there is a temperature sensor)",
    )
    p.add_argument(
        "--hr-interval",
        type=int,
        default=5,
        choices=protocol.HR_INTERVALS,
        metavar="MIN",
        help="heart-rate interval for --enable-all: 5..60 in steps of 5 (default 5)",
    )

    p = sub.add_parser(
        "live",
        help="show live heart rate, one line per reading, then a summary "
        "(starts a measurement on the ring and always stops it again; changes no settings)",
    )
    p.add_argument("target", metavar="RING", help=ring_help)
    p.add_argument("--seconds", type=_positive_seconds, default=60.0, metavar="N", help="how long to measure (default 60)")
    p.add_argument(
        "--method",
        choices=("auto", *protocol.LIVE_HR_METHODS),
        default="auto",
        help="1e = real-time stream, 69 = measurement session, auto = 1e and fall back to 69 (default auto)",
    )
    p.add_argument("--store", action="store_true", help=f'save the readings in the database as metric "{LIVE_METRIC}"')

    p = sub.add_parser(
        "raw",
        help="show the raw sensor stream (accelerometer, PPG, SpO2 channel; ONE sample per second "
        "each on stock firmware), one line per packet, then a summary; always writes a CSV "
        "(switches raw mode on and always off again; changes no settings)",
    )
    p.add_argument("target", metavar="RING", help=ring_help)
    p.add_argument("--seconds", type=_positive_seconds, default=30.0, metavar="N", help="how long to stream (default 30)")
    p.add_argument("--short-form", action="store_true", help="switch raw mode on with a1 04 instead of a1 04 04")
    p.add_argument("--csv", metavar="PATH", help="CSV file to write (default: data/raw/raw-YYYYMMDD-HHMMSS.csv)")
    p.add_argument(
        "--with-hr",
        action="store_true",
        help="EXPERIMENT: start the live heart-rate stream (1e) first, then raw mode, to learn "
        "whether both run together; both are stopped at the end",
    )

    p = sub.add_parser(
        "measure",
        help="take one on-demand measurement (SpO2, stress, HRV, temperature) and print every reply "
        "(starts a measurement on the ring and always stops it again; changes no settings)",
    )
    p.add_argument("target", metavar="RING", help=ring_help)
    p.add_argument("kind", metavar="KIND", choices=(*protocol.MEASURE_KINDS, "all"), help="spo2, stress, hrv, temperature (R09 only) or all (each in turn)")
    p.add_argument("--timeout", type=_positive_seconds, default=None, metavar="S", help="give up after S seconds per measurement (default 90, HRV 150)")
    p.add_argument("--store", action="store_true", help="save the final values in the database (spo2_spot, stress_spot, hrv_spot, skin_temp_spot_c)")

    p = sub.add_parser(
        "sensors-off",
        help="switch every sensor session off: sends a1 05 twice, a1 02, 1e 02 and 6a 03 / 08 / 0a 00 00 "
        "(and 6a 0b 00 00 on a ring identified as an R09), then disconnects. Use it when a ring's "
        "lights stay on; if they still do, put the ring on the charger for a few seconds",
    )
    p.add_argument("target", metavar="RING", help=ring_help)

    p = sub.add_parser("summary", help="print daily summaries from the database (no Bluetooth)")
    p.add_argument("target", nargs="?", metavar="RING", help="address, label or name fragment of a stored ring")
    p.add_argument("--all", action="store_true", dest="all_rings", help="every ring in the database")
    p.add_argument("--date", metavar="YYYY-MM-DD", help="last day to print (default: today)")
    p.add_argument("--days", type=int, default=1, metavar="N", help="how many days, ending at --date (default 1)")

    p = sub.add_parser("label", help="store a human label (A, B, C) for a ring in the database (no Bluetooth)")
    p.add_argument("address", metavar="ADDRESS", help="Bluetooth address of the ring")
    p.add_argument("label", metavar="LABEL", help='the label, e.g. "A"')
    return parser


# --- Commands ---------------------------------------------------------------


def normalize_address(address: str) -> str:
    """AA-BB-.. (as Windows shows it) -> AA:BB:.. (the only form bleak matches)."""
    return address.replace("-", ":").upper()


def _scan_retry(attempt: int, total: int) -> None:
    print(f"Nothing found yet, scanning again ({attempt}/{total}) ...", flush=True)


def _db_path(db: str | None) -> pathlib.Path:
    return pathlib.Path(db) if db else default_db_path()


def _ring_by_label(target: str, db: str | None) -> FoundRing | None:
    """The stored ring with exactly this label, if a database exists. Never creates one."""
    path = _db_path(db)
    if not path.exists():
        return None
    with Store(path) as store:
        matches = [d for d in store.devices() if (d.get("label") or "").lower() == target.lower()]
    if len(matches) != 1:
        return None
    return FoundRing(matches[0]["address"], matches[0]["name"], None, matches[0]["model"])


async def _resolve(
    target: str, scanned: list[FoundRing] | None = None, db: str | None = None
) -> FoundRing:
    if looks_like_address(target):
        return FoundRing(normalize_address(target), None, None, None)
    labelled = _ring_by_label(target, db)
    if labelled is not None:
        return labelled
    if scanned is None:
        print(f'Scanning for a ring matching "{target}" (up to {ble.SCAN_ATTEMPTS} x 10 s) ...')
        scanned = await ble.scan(on_retry=_scan_retry)
    return resolve_target(target, scanned)


async def cmd_scan(args: argparse.Namespace) -> int:
    print(f"Scanning for {args.timeout:g} s (up to {ble.SCAN_ATTEMPTS} tries if nothing is found) ...")
    rings = await ble.scan(
        timeout=args.timeout, all_devices=args.all_devices, on_retry=_scan_retry
    )
    if not rings:
        print(
            "No rings found. Is the QRing app or a phone still connected to them? "
            "Are they on the charger / awake?"
        )
        return 1
    print(format_scan(rings))
    return 0


async def cmd_info(args: argparse.Namespace, capture: CaptureLog) -> int:
    if not args.targets and not args.all_rings:
        raise RingError("Give a ring address, a name fragment, or --all-rings.")
    scanned: list[FoundRing] | None = None
    if args.all_rings or not all(
        looks_like_address(t) or _ring_by_label(t, args.db) for t in args.targets
    ):
        print(f"Scanning (up to {ble.SCAN_ATTEMPTS} x 10 s) ...")
        scanned = await ble.scan(on_retry=_scan_retry)
    if args.all_rings:
        rings = [r for r in scanned or [] if r.model]
        if not rings:
            raise RingError(
                "No rings found. Is the QRing app or a phone still connected to them? "
                "Are they on the charger / awake?"
            )
    else:
        rings = [await _resolve(t, scanned, args.db) for t in args.targets]

    rows: list[str] = []
    failures = 0
    for ring in rings:
        print(f"\n--- {ring.name or ring.address} ---")
        try:
            async with RingSession(ring.address, capture, ring.name) as session:
                info = await session.info()
        except RingError as exc:
            failures += 1
            print(f"FAILED: {exc}")
            continue
        print(format_info(info))
        rows.append(format_markdown_row(info))
    if rows:
        print(
            "\nMarkdown table rows (Label | Model | Bluetooth name | Address | Hardware string | Firmware | "
            "Size | Capability flags; fill in Label and Size):"
        )
        print("\n".join(rows))
    return 1 if failures else 0


async def cmd_battery(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    async with RingSession(ring.address, capture, ring.name) as session:
        battery = await session.battery()
    if battery is None:
        raise RingError("The ring did not answer the battery request.")
    print(f"Battery: {battery.percent}%" + (" (charging)" if battery.charging else ""))
    return 0


async def cmd_find(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    async with RingSession(ring.address, capture, ring.name) as session:
        await session.find()
        print(f"Find-device sent to {session.name or ring.address}. Look inside the ring for a flashing light (staying connected 12 s).", flush=True)
        await asyncio.sleep(12.0)  # stay connected while it flashes (docs: ~10 s)
    return 0


async def cmd_set_time(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    async with RingSession(ring.address, capture, ring.name) as session:
        caps = await session.set_time()
    if caps is None:
        raise RingError("Time was sent, but the ring did not answer with its capabilities.")
    print("Ring clock set to local time.")
    print(f"Capabilities: {capability_flags(caps)}")
    print(f"  raw reply:  {caps.raw_hex}")
    return 0


async def cmd_monitor(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)

    def show(_char: str, packet: bytes) -> None:
        print(f"rx {packet.hex(' ')}  {protocol.describe(packet)}", flush=True)

    session = RingSession(ring.address, capture, ring.name)
    session.on_packet = show
    async with session:
        length = f"{args.seconds:g} s" if args.seconds > 0 else "until Ctrl+C"
        print(f"Connected to {session.name or ring.address}. Listening {length} ...")
        try:
            await asyncio.wait_for(session.disconnected.wait(), args.seconds if args.seconds > 0 else None)
            print("The ring disconnected.")
        except (TimeoutError, asyncio.TimeoutError):
            pass
    return 0


async def cmd_sync(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    with Store(_db_path(args.db)) as store:
        async with RingSession(ring.address, capture, ring.name) as session:
            print(f"Connected to {session.name or ring.address}. Syncing, one request at a time ...")
            try:
                report = await sync_ring(
                    session, store, days=args.days, progress=lambda text: print("  " + text, flush=True)
                )
            except BaseException as exc:  # disconnect, write failure, Ctrl+C
                partial = getattr(exc, "sync_report", None)
                if partial is not None:  # show what was stored before it stopped
                    print(partial.format())
                    print(f"Database: {store.path}", flush=True)
                raise
        print(report.format())
        print(f"Database: {store.path}")
    return 0


async def cmd_settings(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    async with RingSession(ring.address, capture, ring.name) as session:
        if args.enable_all:
            # The capability reply to set-time says whether there is a temperature sensor.
            # Setting the time is a write too, so it is announced like the others.
            now = datetime.datetime.now()
            print(
                f"Setting the clock of {session.name or ring.address} to local time first "
                "(its reply says whether there is a temperature sensor). Sending exactly:"
            )
            print(f"  {'Set time':<15} {protocol.set_time_request(now).hex(' ')}", flush=True)
            caps = await session.set_time(now)
            temperature = (caps is not None and caps.supports_temperature) or session.model == "R09"
            plan = enable_all_plan(args.hr_interval, temperature)
            print(f"Writing settings to {session.name or ring.address}. About to send exactly:")
            for kind, packet in plan:
                print(f"  {SETTING_LABELS[kind] + ' on':<15} {packet.hex(' ')}")
            if not temperature:
                print("  (temperature left alone: the ring reports no temperature sensor)")
            for kind, packet in plan:
                reply = await session.request(packet, packet[0])
                if reply is None:
                    result = "no answer"
                elif protocol.is_error_reply(reply):
                    result = f"REFUSED by the ring ({reply.hex(' ')})"
                else:
                    result = f"acknowledged ({reply.hex(' ')})"
                print(f"  {SETTING_LABELS[kind]}: {result}", flush=True)
                await asyncio.sleep(0.3)
            print("Reading back:")
        states = {kind: await session.read_setting(kind) for kind in protocol.SETTING_KINDS}
        goals = await session.read_goals()
        identity = (session.address, session.name, session.model, session.hardware, session.firmware)
    for kind, state in states.items():
        print(format_setting(kind, state))
    print(format_goals(goals))
    with Store(_db_path(args.db)) as store:
        device_id = store.upsert_device(*identity)
        for kind, state in states.items():
            if state is not None:
                store.log_setting(
                    device_id, kind, state.enabled, state.interval_minutes, bytes.fromhex(state.raw_hex)
                )
    return 0


def _store_live(args: argparse.Namespace, identity: tuple, seen: Sequence[tuple]) -> None:
    """Save the real values of a live session (also one that was cut short) as LIVE_METRIC."""
    valid = [(at, s) for at, s in seen if s.hr.valid]
    with Store(_db_path(args.db)) as store:
        device_id = store.upsert_device(*identity)
        stats = store.add_samples(
            device_id,
            None,
            [SimpleNamespace(metric=LIVE_METRIC, start=at, duration_s=1, value=s.hr.bpm) for at, s in valid],
        )
        print(f'Stored {stats.new} readings as "{LIVE_METRIC}". Database: {store.path}', flush=True)


async def cmd_live(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    seen: list[tuple[datetime.datetime, ble.LiveSample]] = []  # (local wall clock, sample)

    def show(sample: ble.LiveSample) -> None:
        seen.append((datetime.datetime.now(), sample))
        print(format_live_line(sample), flush=True)

    async with RingSession(ring.address, capture, ring.name) as session:
        before = await session.battery()
        print(f"Connected to {session.name or ring.address}. Battery before: {_battery_text(before)}")
        print(
            f"Live heart rate for {args.seconds:g} s (method {args.method}). "
            "The first value takes 10-20 s; Ctrl+C stops early and still tells the ring to stop.",
            flush=True,
        )
        identity = (session.address, session.name, session.model, session.hardware, session.firmware)
        try:
            result = await ble.live_heart_rate(
                session, seconds=args.seconds, method=args.method, on_reading=show
            )
        except BaseException:  # write failure, Ctrl+C: show what arrived; the stop was already sent
            print(format_live_summary([s for _, s in seen], ended="interrupted"), flush=True)
            if args.store:  # a session ended early keeps its readings too
                _store_live(args, identity, seen)
            raise
        after = None if result.ended == "disconnected" else await session.battery()
    print(format_live_summary(result.samples, result.error_replies, result.ended))
    if len(result.tried) > 1:
        print(f"  Methods tried:       {', '.join(result.tried)}")
    if result.restarts:
        print(f"  Stream restarts:     {result.restarts} (the ring went silent and was started again)")
    print(f"  Battery:             {_battery_text(before)} before, {_battery_text(after)} after")
    valid = [(at, s) for at, s in seen if s.hr.valid]
    if args.store:
        _store_live(args, identity, seen)
    if not valid:
        print(
            "No heart-rate value arrived. Wear the ring snugly with the sensor on the palm side "
            "of the finger, keep still, and try again (or try --method 69)."
        )
        return 1
    return 0


async def cmd_raw(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    path = pathlib.Path(args.csv) if args.csv else default_raw_csv_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    events: list[ble.RawEvent] = []
    hr: list[ble.LiveSample] = []
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(RAW_CSV_COLUMNS)
        handle.flush()

        def show(event: ble.RawEvent) -> None:
            events.append(event)
            sample = event.sample
            writer.writerow(raw_csv_row(_utc_stamp(), event.elapsed, sample.kind, sample.hex, sample.fields))
            handle.flush()
            print(format_raw_line(event), flush=True)

        def show_hr(sample: ble.LiveSample) -> None:
            hr.append(sample)
            writer.writerow(raw_csv_row(_utc_stamp(), sample.elapsed, "hr", "", {"bpm": sample.hr.bpm}))
            handle.flush()
            print(f"{sample.elapsed:6.1f} s  hr     " + (f"{sample.hr.bpm} bpm" if sample.hr.bpm else "..."), flush=True)

        try:
            async with RingSession(ring.address, capture, ring.name) as session:
                before = await session.battery()
                print(f"Connected to {session.name or ring.address}. Battery before: {_battery_text(before)}")
                on = "a1 04" if args.short_form else "a1 04 04"
                print(
                    f"Raw sensor stream for {args.seconds:g} s (on = {on}). Stock firmware sends ONE sample of each "
                    "signal per second. The ring's LEDs stay on while it runs; Ctrl+C stops early and still "
                    "sends the off sequence (a1 05, a1 05, a1 02).",
                    flush=True,
                )
                if args.with_hr:
                    print("EXPERIMENT: starting live heart rate (1e) first, then raw mode, to see whether both run.")
                try:
                    result = await ble.raw_stream(
                        session,
                        seconds=args.seconds,
                        short_form=args.short_form,
                        on_sample=show,
                        with_hr=args.with_hr,
                        on_hr=show_hr,
                    )
                except BaseException:  # write failure, Ctrl+C: show what arrived; the off was already sent
                    print(format_raw_summary(events, hr, ended="interrupted", with_hr=args.with_hr), flush=True)
                    raise
                after = None if result.ended == "disconnected" else await session.battery()
        finally:
            print(f"CSV: {path}", flush=True)
    print(
        format_raw_summary(
            result.events, result.hr, result.ended, result.still_streaming, args.with_hr, result.off_resent
        )
    )
    if result.error_replies:
        print("  Error replies:    " + ", ".join(result.error_replies))
    print(f"  Battery:          {_battery_text(before)} before, {_battery_text(after)} after")
    if not result.events:
        print(
            "No raw packet arrived. This firmware may not have the a1 raw mode, or may want the other "
            "on form (try with / without --short-form)."
        )
        return 1
    return 0


def _store_measures(args: argparse.Namespace, identity: tuple, finals: Sequence[tuple]) -> None:
    """Save final measurement values: one row per kind, metric MEASURE_METRICS[kind]."""
    with Store(_db_path(args.db)) as store:
        device_id = store.upsert_device(*identity)
        stats = store.add_samples(
            device_id,
            None,
            [
                SimpleNamespace(metric=MEASURE_METRICS[kind], start=at, duration_s=1, value=value)
                for kind, at, value in finals
            ],
        )
        names = ", ".join(f"{MEASURE_METRICS[kind]}={value:g}" for kind, _, value in finals) or "nothing"
        print(f"Stored {stats.new} values ({names}). Database: {store.path}", flush=True)


async def cmd_measure(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    kinds = list(protocol.MEASURE_KINDS) if args.kind == "all" else [args.kind]
    results: list[ble.MeasureResult] = []
    finals: list[tuple[str, datetime.datetime, float]] = []  # (kind, local wall clock, value)
    identity: tuple | None = None
    seen_at: dict[str, datetime.datetime] = {}

    def show(sample: ble.MeasureSample) -> None:
        if sample.measure.plausible:
            seen_at[sample.measure.kind] = datetime.datetime.now()
        print(format_measure_line(sample), flush=True)

    try:
        async with RingSession(ring.address, capture, ring.name) as session:
            identity = (session.address, session.name, session.model, session.hardware, session.firmware)
            print(f"Connected to {session.name or ring.address}.")
            if "temperature" in kinds and session.model != "R09":
                # Sent ONLY to a ring whose hardware string says R09; an unidentified ring does not get it.
                what = "an R12" if session.model == "R12" else "not identified as an R09"
                if args.kind != "all":
                    raise RingError(
                        f"The temperature measurement (69 0b) is only known on the R09; this ring is {what} "
                        f"(hardware: {session.hardware or 'not readable'}). Not sent."
                    )
                kinds.remove("temperature")
                print(f"Temperature left out: that measurement (69 0b) is only known on the R09; this ring is {what}.")
            for index, kind in enumerate(kinds):
                if index:
                    await asyncio.sleep(MEASURE_GAP)
                timeout = ble.MEASURE_TIMEOUTS[kind] if args.timeout is None else args.timeout
                print(
                    f"--- {MEASURE_LABELS[kind]}: measuring for up to {timeout:g} s. Keep still; "
                    "Ctrl+C stops early and still tells the ring to stop.",
                    flush=True,
                )
                result = await ble.measure(session, kind, timeout=args.timeout, on_packet=show)
                results.append(result)
                if result.final:
                    finals.append((kind, seen_at.get(kind, datetime.datetime.now()), result.value))
                print(format_measure_result(result), flush=True)
                if result.ended == "disconnected":
                    print("The ring disconnected.")
                    break
    finally:
        if args.store and identity is not None:  # a run that was cut short keeps what it measured
            _store_measures(args, identity, finals)
    if len(results) > 1:
        print("Results:")
        for result in results:
            print("  " + format_measure_result(result).splitlines()[0])
    unsettled = [r.kind for r in results if r.value is not None and not r.final]
    if unsettled and args.store:
        print("Not stored (never held for 3 packets): " + ", ".join(unsettled))
    return 0 if len(finals) == len(kinds) else 1


async def cmd_sensors_off(args: argparse.Namespace, capture: CaptureLog) -> int:
    ring = await _resolve(args.target, db=args.db)
    async with RingSession(ring.address, capture, ring.name) as session:
        print(f"Connected to {session.name or ring.address}. Sending every stop / off packet ...", flush=True)
        sent = await ble.sensors_off(session)
    for packet, written in sent:
        body = packet[: 4 if packet[0] == protocol.OP_MEASURE_STOP else 2].hex(" ")
        print(f"  {body:<12} {'sent' if written else 'NOT sent (write failed or not connected)'}")
    if protocol.ring_model_from_hardware(session.hardware) != "R09":
        print("  (6a 0b 00 00, the temperature stop, was left out: this ring is not identified as an R09)")
    print("Disconnected. If the ring's lights stay on, put it on the charger for a few seconds.")
    return 0 if all(written for _, written in sent) else 1


def cmd_summary(args: argparse.Namespace) -> int:
    if bool(args.target) == bool(args.all_rings):
        raise RingError("Give one ring (address, label or name fragment) or --all.")
    if args.days < 1:
        raise RingError("--days must be at least 1.")
    try:
        last = datetime.date.fromisoformat(args.date) if args.date else datetime.date.today()
    except ValueError:
        raise RingError(f'"{args.date}" is not a date; use YYYY-MM-DD.') from None
    path = _db_path(args.db)
    if not path.exists():
        raise RingError(f"No database at {path} yet. Run `crt sync RING` first.")
    with Store(path) as store:
        devices = store.devices()
        if not args.all_rings:
            matches = find_stored_devices(devices, args.target)
            if not matches:
                known = ", ".join(device_title(d) for d in devices) or "none"
                raise RingError(f'No stored ring matches "{args.target}". Stored rings: {known}.')
            if len(matches) > 1:
                names = ", ".join(device_title(d) for d in matches)
                raise RingError(f'"{args.target}" matches more than one stored ring: {names}.')
            devices = matches
        if not devices:
            raise RingError("The database holds no rings yet. Run `crt sync RING` first.")
        for device in devices:
            print(f"=== {device_title(device)} ===")
            for back in range(args.days - 1, -1, -1):
                day = last - datetime.timedelta(days=back)
                print(format_summary(store.daily_summary(device["id"], day)))
            print(format_coverage(store.coverage(device["id"])))
    print(f"Database: {path}")
    return 0


def cmd_label(args: argparse.Namespace) -> int:
    if not looks_like_address(args.address):
        raise RingError(f'"{args.address}" is not a Bluetooth address (AA:BB:CC:DD:EE:FF).')
    address = normalize_address(args.address)
    label = args.label.strip()
    if not label:
        raise RingError("The label is empty.")
    with Store(_db_path(args.db)) as store:
        for device in store.devices():
            if (device.get("label") or "").lower() == label.lower() and device["address"] != address:
                raise RingError(f'Label "{label}" is already used by {device_title(device)}.')
        store.upsert_device(address)  # a ring can be labelled before its first sync
        store.set_label(address, label)
        print(f'{address} is now labelled "{label}".')
        print(f"Database: {store.path}")
    return 0


_CONNECTING = {
    "info": cmd_info,
    "battery": cmd_battery,
    "find": cmd_find,
    "set-time": cmd_set_time,
    "monitor": cmd_monitor,
    "sync": cmd_sync,
    "settings": cmd_settings,
    "live": cmd_live,
    "raw": cmd_raw,
    "measure": cmd_measure,
    "sensors-off": cmd_sensors_off,
}

_LOCAL = {"summary": cmd_summary, "label": cmd_label}  # database only, no Bluetooth


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    capture: CaptureLog | None = None
    try:
        if args.command == "scan":
            return asyncio.run(cmd_scan(args))
        if args.command in _LOCAL:
            return _LOCAL[args.command](args)
        if args.command == "info" and not args.targets and not args.all_rings:
            raise RingError("Give a ring address, a name fragment, or --all-rings.")
        capture = CaptureLog(args.capture_dir or default_capture_dir(), args.session)
        return asyncio.run(_CONNECTING[args.command](args, capture))
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130
    except Exception as exc:
        if args.verbose:
            traceback.print_exc()
        print(f"crt: {ble.friendly_error(exc)}", file=sys.stderr)
        return 1
    finally:
        if capture is not None:
            capture.close()
            print(f"Capture: {capture.path}")
