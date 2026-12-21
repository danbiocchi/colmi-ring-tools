"""Colmi R09 / R12 packet codec.

Pure logic: no Bluetooth, no file IO. Protocol notes: the colmi-ring-firmware
docs, https://github.com/danbiocchi/colmi-ring-firmware/tree/main/docs (doc 02
for the 16-byte commands, doc 03 for the big-data channel).

SAFETY: some commands are destructive. On the R09's stock firmware 81 can
rewrite the Bluetooth address, a1 01 wipes the stored history and ff 66 66 is a
factory reset (colmi-ring-firmware doc 02 sections 5.7 and 11, doc 07 section
3.1). 7f and 80 are not commands on RT09CR2_3.00.03 (doc 02 section 4); they are
refused like every other unknown byte string. The allowlist is SHAPE-aware:
is_permitted_v1() (16-byte commands) and is_permitted_v2() (big-data requests)
are the single source of truth for which exact byte strings may reach a ring.
make_packet() refuses to return anything is_permitted_v1() rejects, and the
transport guard must call the same two functions.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

# --- GATT UUIDs (docs section 1) -------------------------------------------

SERVICE_V1 = "6e40fff0-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_WRITE_V1 = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
CHAR_NOTIFY_V1 = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

SERVICE_V2 = "de5bf728-d711-4e47-af26-65e3012a5dc7"
CHAR_WRITE_V2 = "de5bf72a-d711-4e47-af26-65e3012a5dc7"
CHAR_NOTIFY_V2 = "de5bf729-d711-4e47-af26-65e3012a5dc7"

CHAR_HW_REV = "00002a27-0000-1000-8000-00805f9b34fb"
CHAR_FW_REV = "00002a26-0000-1000-8000-00805f9b34fb"

# --- Opcodes ----------------------------------------------------------------

OP_SET_TIME = 0x01
OP_BATTERY = 0x03
OP_PHONE_NAME = 0x04
OP_FIND_DEVICE = 0x50
OP_PACKET_SIZE = 0x2F  # receive only
OP_NOTIFICATION = 0x73  # receive only


OP_HR_HISTORY = 0x15
OP_HR_SETTING = 0x16
OP_GOALS = 0x21
OP_SPO2_SETTING = 0x2C
OP_STRESS_SETTING = 0x36
OP_STRESS_HISTORY = 0x37
OP_HRV_SETTING = 0x38
OP_HRV_HISTORY = 0x39
OP_TEMPERATURE_SETTING = 0x3A
OP_ACTIVITY_HISTORY = 0x43
OP_LIVE_HR = 0x1E  # real-time heart-rate stream: 1e 01 start, 1e 02 stop, 1e 03 continue
OP_MEASURE = 0x69  # measurement session; ONLY types 01, 03, 08, 0a, 0b are permitted
OP_MEASURE_STOP = 0x6A  # stop a measurement session; ONLY 6a <01|03|08|0a|0b> 00 00
OP_RAW = 0xA1  # raw sensor stream (factory/debug path); ONLY a1 04 04, a1 04, a1 05 and a1 02
OP_BIGDATA = 0xBC  # first byte of every big-data frame (other characteristic)

# First bytes of the 16-byte commands this code can send (Steps 1 and 2 of
# PLAN.md, plus live heart rate). Being in this set is NOT enough: the whole packet must also pass
# is_permitted_v1(), which checks the sub-bytes.
ALLOWED_OPCODES: frozenset[int] = frozenset(
    {
        OP_SET_TIME,
        OP_BATTERY,
        OP_PHONE_NAME,
        OP_FIND_DEVICE,
        OP_HR_HISTORY,
        OP_HR_SETTING,
        OP_GOALS,
        OP_SPO2_SETTING,
        OP_STRESS_SETTING,
        OP_STRESS_HISTORY,
        OP_HRV_SETTING,
        OP_HRV_HISTORY,
        OP_TEMPERATURE_SETTING,
        OP_ACTIVITY_HISTORY,
        OP_LIVE_HR,
        OP_MEASURE,
        OP_MEASURE_STOP,
        OP_RAW,
    }
)

PACKET_LEN = 16
MAX_PAYLOAD = 14

# Big-data requests (docs section 4). These three byte strings are the ONLY
# things that may be written to the V2 (big data) write characteristic.
BIGDATA_TYPE_TEMPERATURE = 0x25
BIGDATA_TYPE_SLEEP = 0x27
BIGDATA_TYPE_SPO2 = 0x2A
BIGDATA_SLEEP = bytes.fromhex("bc270100ff00ff")
BIGDATA_SPO2 = bytes.fromhex("bc2a0100ff00ff")
BIGDATA_TEMPERATURE = bytes.fromhex("bc2501003e8102")
_PERMITTED_V2: frozenset[bytes] = frozenset({BIGDATA_SLEEP, BIGDATA_SPO2, BIGDATA_TEMPERATURE})

HR_INTERVALS = tuple(range(5, 61, 5))  # minutes the auto-HR setting accepts

# Measurement sessions (69 <type> ..) this code may start. Type 01 is heart rate
# (live_hr_*); the other four are the on-demand measurements (measure_*).
# NOT here, and refused: 02 blood pressure, 04 fatigue, 05 health check, 06,
# 07 ECG, 09 blood sugar, and everything above 0b.
MEASURE_TYPE_HR = 0x01
MEASURE_KINDS = ("spo2", "stress", "hrv", "temperature")
MEASURE_TYPES = {"spo2": 0x03, "stress": 0x08, "hrv": 0x0A, "temperature": 0x0B}
_MEASURE_KIND_BY_TYPE = {code: kind for kind, code in MEASURE_TYPES.items()}
_PERMITTED_MEASURE_TYPES = frozenset({MEASURE_TYPE_HR, *MEASURE_TYPES.values()})

# The four raw-stream commands, as the two argument bytes after a1: on (long and
# short form), stop (a1 05: the off that really ends a1 04 on RT09CR2_3.00.03)
# and the legacy off (a1 02: on that firmware it only undoes a1 01 / a1 06).
_PERMITTED_RAW_ARGS = frozenset({b"\x04\x04", b"\x04\x00", b"\x05\x00", b"\x02\x00"})

# Second byte of an a1 reply that means "refused": a1 ee (the error-reply form)
# and a1 ff (what RT09CR2_3.00.03 sends while charging or for an unknown sub-command).
RAW_REFUSAL_BYTES = frozenset({0xEE, 0xFF})


class UnsafeOpcodeError(ValueError):
    """Raised when asked to build a packet for an opcode not on the allowlist."""


# --- Framing ----------------------------------------------------------------


def checksum(data: bytes) -> int:
    """Sum of all bytes, low 8 bits."""
    return sum(data) & 0xFF


def make_packet(opcode: int, payload: bytes = b"") -> bytes:
    """Build a 16-byte packet: opcode, payload zero-padded to 14, checksum.

    Raises UnsafeOpcodeError unless the finished packet passes is_permitted_v1().
    """
    if type(opcode) is not int or opcode not in ALLOWED_OPCODES:
        raise UnsafeOpcodeError(f"opcode {opcode!r} is not on the allowlist; refusing to build")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload is {len(payload)} bytes, max is {MAX_PAYLOAD}")
    body = bytes([opcode]) + bytes(payload).ljust(MAX_PAYLOAD, b"\x00")
    packet = body + bytes([checksum(body)])
    if not is_permitted_v1(packet):
        raise UnsafeOpcodeError(
            f"packet {packet.hex()} is not a permitted command shape; refusing to build"
        )
    return packet


def verify_packet(packet: bytes) -> bool:
    """True if the packet is 16 bytes and its checksum byte is correct."""
    return len(packet) == PACKET_LEN and checksum(packet[:15]) == packet[15]


# --- The allowlist (single source of truth) ---------------------------------


def _is_bcd(b: int) -> bool:
    return (b >> 4) <= 9 and (b & 0x0F) <= 9


def _valid_time_args(a: bytes) -> bool:
    """01 YY MM DD hh mm ss, each BCD and in range, nothing after."""
    if any(a[6:]) or not all(_is_bcd(b) for b in a[:6]):
        return False
    _, month, day, hour, minute, second = (((b >> 4) * 10 + (b & 0x0F)) for b in a[:6])
    return 1 <= month <= 12 and 1 <= day <= 31 and hour <= 23 and minute <= 59 and second <= 59


def _on_off_setting(a: bytes) -> bool:
    """<op> 01 (read) or <op> 02 <00|01> (write), nothing after."""
    if a[0] == 0x01:
        return not any(a[1:])
    return a[0] == 0x02 and a[1] in (0x00, 0x01) and not any(a[2:])


def is_permitted_v1(packet: bytes) -> bool:
    """True only for the exact 16-byte commands this code may send to a ring.

    Checks length, checksum, opcode AND every argument byte (unused bytes must
    be zero). Anything not listed here is refused:

        01 YY MM DD hh mm ss     set time (valid BCD date/time)
        03                       battery
        04 02 0a 47 42           phone name
        50 55 aa                 find device
        15 <ts LE32>             HR history
        16 01                    read auto-HR
        16 02 <01|02> <minutes>  write auto-HR (on/off, 5..60 in steps of 5)
        21 01                    read goals
        2c|36|38 01              read SpO2 / stress / HRV setting
        2c|36|38 02 <00|01>      write SpO2 / stress / HRV setting
        3a 03 01                 read temperature setting
        3a 03 02 <00|01>         write temperature setting
        37                       stress history
        39 <daysAgo 0..6>        HRV history (LE32, so the next three bytes are 0)
        43 <daysAgo 0..7> 0f 00 5f 01   activity history
        1e 01 | 1e 02 | 1e 03    live heart-rate stream: start / stop / continue
        69 <t> 01 | 69 <t> 03    measurement session: start / continue
        6a <t> 00 00             measurement session: stop
                                 <t> = 01 heart rate, 03 SpO2, 08 stress, 0a HRV,
                                 0b temperature, and no other type
        a1 04 04 | a1 04         raw sensor stream on (long / short form)
        a1 05                    raw sensor stream stop (the real off for a1 04)
        a1 02                    raw sensor stream off (legacy; undoes only a1 01 / a1 06)

    Every other 1e / 69 / 6a / a1 form is refused: 1e 33 (another client's
    keep-alive bug), 69 <t> 00 and 69 <t> 25 (the vendor app's start forms),
    69 02 (blood pressure), 04, 05, 06, 07 (ECG), 09 (blood sugar), anything
    above 0b, and a1 01, a1 03, a1 06, a1 05 with any non-zero byte after it,
    and every other a1 sub-byte.
    """
    if not isinstance(packet, (bytes, bytearray)) or len(packet) != PACKET_LEN:
        return False
    packet = bytes(packet)
    if not verify_packet(packet):
        return False
    op = packet[0]
    a = packet[1:15]  # the 14 argument bytes
    if op == OP_SET_TIME:
        return _valid_time_args(a)
    if op in (OP_BATTERY, OP_STRESS_HISTORY):
        return not any(a)
    if op == OP_PHONE_NAME:
        return a[:4] == b"\x02\x0aGB" and not any(a[4:])
    if op == OP_FIND_DEVICE:
        return a[:2] == b"\x55\xaa" and not any(a[2:])
    if op == OP_HR_HISTORY:
        # t = 0 answers 15 ff; ffffffff makes the ring read stack garbage (02 section 5.4).
        # Same rule as the Kotlin allow-list (Protocol.isPermittedV1).
        ts = int.from_bytes(bytes(a[:4]), "little")
        return not any(a[4:]) and 946684800 < ts < 0xFFFFFFFF
    if op == OP_HR_SETTING:
        if a[0] == 0x01:
            return not any(a[1:])
        return (
            a[0] == 0x02 and a[1] in (0x01, 0x02) and a[2] in HR_INTERVALS and not any(a[3:])
        )
    if op == OP_GOALS:
        return a[0] == 0x01 and not any(a[1:])
    if op in (OP_SPO2_SETTING, OP_STRESS_SETTING, OP_HRV_SETTING):
        return _on_off_setting(a)
    if op == OP_TEMPERATURE_SETTING:
        return a[0] == 0x03 and _on_off_setting(a[1:])
    if op == OP_HRV_HISTORY:
        return a[0] <= 6 and not any(a[1:])
    if op == OP_ACTIVITY_HISTORY:
        return a[0] <= 7 and a[1:5] == b"\x0f\x00\x5f\x01" and not any(a[5:])
    if op == OP_LIVE_HR:
        return a[0] in (0x01, 0x02, 0x03) and not any(a[1:])
    if op == OP_MEASURE:
        return a[0] in _PERMITTED_MEASURE_TYPES and a[1] in (0x01, 0x03) and not any(a[2:])
    if op == OP_MEASURE_STOP:
        return a[0] in _PERMITTED_MEASURE_TYPES and not any(a[1:])
    if op == OP_RAW:
        return a[:2] in _PERMITTED_RAW_ARGS and not any(a[2:])
    return False


def is_permitted_v2(data: bytes) -> bool:
    """True only for the three permitted big-data requests (sleep, SpO2, temperature)."""
    return isinstance(data, (bytes, bytearray)) and bytes(data) in _PERMITTED_V2


def crc16_modbus(data: bytes) -> int:
    """CRC-16/MODBUS (init 0xFFFF, reflected poly 0xA001), used by big-data packets."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


# --- BCD --------------------------------------------------------------------


def to_bcd(n: int) -> int:
    """12 -> 0x12. Accepts 0..99."""
    if not 0 <= n <= 99:
        raise ValueError(f"cannot BCD-encode {n!r} (need 0..99)")
    return (n // 10) << 4 | (n % 10)


def from_bcd(b: int) -> int:
    """0x12 -> 12. Rejects bytes whose nibbles are not decimal digits."""
    if not 0 <= b <= 0xFF or (b >> 4) > 9 or (b & 0x0F) > 9:
        raise ValueError(f"not a BCD byte: {b!r}")
    return (b >> 4) * 10 + (b & 0x0F)


# --- Requests ---------------------------------------------------------------


def battery_request() -> bytes:
    return make_packet(OP_BATTERY)


def phone_name_request() -> bytes:
    """04 02 0a 47 42 ("GB"): exactly the documented bytes (docs section 3).

    Do not change the name until a real ring has been seen to accept this form.
    """
    return make_packet(OP_PHONE_NAME, b"\x02\x0aGB")


def find_device_request() -> bytes:
    return make_packet(OP_FIND_DEVICE, b"\x55\xaa")


def set_time_request(local_dt: datetime.datetime) -> bytes:
    """01 YY MM DD hh mm ss, each BCD, from a naive LOCAL wall-clock datetime."""
    payload = bytes(
        to_bcd(v)
        for v in (
            local_dt.year % 100,
            local_dt.month,
            local_dt.day,
            local_dt.hour,
            local_dt.minute,
            local_dt.second,
        )
    )
    return make_packet(OP_SET_TIME, payload)


# --- Requests, Step 2: history and settings ---------------------------------

_EPOCH = datetime.datetime(1970, 1, 1)


def hr_history_request(
    day: datetime.date,
    now: datetime.datetime | None = None,
    today_uses_now: bool = False,
) -> bytes:
    """15 <ts LE32>: heart-rate history for one calendar day.

    ts is that day's LOCAL midnight written as if it were UTC (epoch seconds),
    because the ring runs on local wall-clock time and has no timezone.

    today_uses_now: Gadgetbridge (and the vendor app) send the current local
    time instead of midnight when the day asked for is today. Off by default;
    with it on and `now` (naive local) falling on `day`, ts is `now`.
    """
    if isinstance(day, datetime.datetime):
        day = day.date()
    moment = datetime.datetime(day.year, day.month, day.day)
    if today_uses_now and now is not None and now.date() == day:
        moment = now.replace(microsecond=0, tzinfo=None)
    ts = int((moment - _EPOCH).total_seconds())
    if not 0 <= ts <= 0xFFFFFFFF:
        raise ValueError(f"date {day} does not fit a 32-bit timestamp")
    return make_packet(OP_HR_HISTORY, ts.to_bytes(4, "little"))


def activity_history_request(days_ago: int) -> bytes:
    """43 <daysAgo> 0f 00 5f 01: steps / calories / distance, days_ago 0..7."""
    if type(days_ago) is not int or not 0 <= days_ago <= 7:
        raise ValueError(f"days_ago must be 0..7, got {days_ago!r}")
    return make_packet(OP_ACTIVITY_HISTORY, bytes([days_ago, 0x0F, 0x00, 0x5F, 0x01]))


def stress_history_request() -> bytes:
    """37: stress history (today)."""
    return make_packet(OP_STRESS_HISTORY)


def hrv_history_request(days_ago: int) -> bytes:
    """39 <daysAgo LE32>: HRV history, days_ago 0..6."""
    if type(days_ago) is not int or not 0 <= days_ago <= 6:
        raise ValueError(f"days_ago must be 0..6, got {days_ago!r}")
    return make_packet(OP_HRV_HISTORY, days_ago.to_bytes(4, "little"))


def goals_read_request() -> bytes:
    return make_packet(OP_GOALS, b"\x01")


SETTING_KINDS = ("hr", "spo2", "stress", "hrv", "temperature")

_SETTING_OPCODES = {
    "hr": OP_HR_SETTING,
    "spo2": OP_SPO2_SETTING,
    "stress": OP_STRESS_SETTING,
    "hrv": OP_HRV_SETTING,
    "temperature": OP_TEMPERATURE_SETTING,
}
_SETTING_KIND_BY_OPCODE = {op: kind for kind, op in _SETTING_OPCODES.items()}

HR_DEFAULT_INTERVAL_ON = 5  # densest the ring offers
HR_DEFAULT_INTERVAL_OFF = 30  # factory default; what other clients send with "off"


def _setting_opcode(kind: str) -> int:
    if kind not in _SETTING_OPCODES:
        raise ValueError(f"unknown setting {kind!r}; expected one of {SETTING_KINDS}")
    return _SETTING_OPCODES[kind]


def setting_read_request(kind: str) -> bytes:
    """Read one measurement setting: 16 01, 2c 01, 36 01, 38 01 or 3a 03 01."""
    op = _setting_opcode(kind)
    return make_packet(op, b"\x03\x01" if kind == "temperature" else b"\x01")


def setting_write_request(
    kind: str, enabled: bool, interval_minutes: int | None = None
) -> bytes:
    """Write one measurement setting.

    hr:           16 02 <01 on | 02 off> <minutes>   (minutes: 5..60 in steps of 5;
                  default 5 when turning on, 30 when turning off)
    spo2/stress/hrv:  <op> 02 <01|00>
    temperature:  3a 03 02 <01|00>

    The HR form is the short record. The "8-byte record" in docs section 6c is
    the same 16 bytes on the wire (the extra bytes are zero padding), and the
    short form is the one reported working on RT09CR2 firmware.
    interval_minutes is only meaningful for "hr"; passing it for another kind
    is an error.
    """
    op = _setting_opcode(kind)
    if type(enabled) is not bool:
        raise ValueError(f"enabled must be True or False, got {enabled!r}")
    if kind == "hr":
        if interval_minutes is None:
            interval_minutes = HR_DEFAULT_INTERVAL_ON if enabled else HR_DEFAULT_INTERVAL_OFF
        if type(interval_minutes) is not int or interval_minutes not in HR_INTERVALS:
            raise ValueError(
                f"HR interval must be a multiple of 5 from 5 to 60 minutes, got {interval_minutes!r}"
            )
        return make_packet(op, bytes([0x02, 0x01 if enabled else 0x02, interval_minutes]))
    if interval_minutes is not None:
        raise ValueError(f"the {kind} setting has no interval")
    flag = 0x01 if enabled else 0x00
    if kind == "temperature":
        return make_packet(op, bytes([0x03, 0x02, flag]))
    return make_packet(op, bytes([0x02, flag]))


# --- Requests: live heart rate ----------------------------------------------

LIVE_HR_METHODS = ("1e", "69")  # real-time stream, measurement session


def _live_method(method: str) -> str:
    if method not in LIVE_HR_METHODS:
        raise ValueError(f"unknown live heart-rate method {method!r}; expected one of {LIVE_HR_METHODS}")
    return method


def live_hr_start(method: str) -> bytes:
    """1e 01 (real-time stream) or 69 01 01 (measurement session)."""
    if _live_method(method) == "1e":
        return make_packet(OP_LIVE_HR, b"\x01")
    return make_packet(OP_MEASURE, bytes([MEASURE_TYPE_HR, 0x01]))


def live_hr_continue(method: str) -> bytes:
    """Keep-alive: 1e 03 or 69 01 03. (Never 1e 33: that is another client's bug.)"""
    if _live_method(method) == "1e":
        return make_packet(OP_LIVE_HR, b"\x03")
    return make_packet(OP_MEASURE, bytes([MEASURE_TYPE_HR, 0x03]))


def live_hr_stop(method: str) -> bytes:
    """1e 02 or 6a 01 00 00."""
    if _live_method(method) == "1e":
        return make_packet(OP_LIVE_HR, b"\x02")
    return make_packet(OP_MEASURE_STOP, bytes([MEASURE_TYPE_HR]))


# --- Requests: raw sensor stream (docs section 6) -----------------------------


def raw_on(short: bool = False) -> bytes:
    """a1 04 04 (the documented form) or, with short=True, a1 04."""
    return make_packet(OP_RAW, b"\x04" if short else b"\x04\x04")


def raw_stop() -> bytes:
    """a1 05: the off that really ends raw mode (a1 04) on RT09CR2_3.00.03.

    Firmware sub-command 5 releases the sensor user that a1 04 registered,
    clears the factory flag, sets mode 0 and stops the notify timer. It is
    harmless when raw mode is not on. ble._raw_off() sends it twice, then a1 02.
    """
    return make_packet(OP_RAW, b"\x05")


def raw_off() -> bytes:
    """a1 02: the legacy off. On RT09CR2_3.00.03 it only undoes a1 01 / a1 06 and
    stops the notify timer; the PPG sensor and LEDs of a1 04 stay on. Sent once,
    after the two a1 05, for older firmware (docs section 6)."""
    return make_packet(OP_RAW, b"\x02")


def is_raw_refusal(packet: bytes) -> bool:
    """True for a1 ee / a1 ff: the ring refused a raw command (charging, unknown sub)."""
    return (
        isinstance(packet, (bytes, bytearray))
        and len(packet) >= 2
        and packet[0] == OP_RAW
        and packet[1] in RAW_REFUSAL_BYTES
    )


# --- Requests: on-demand measurements (docs section 5) ------------------------


def _measure_type(kind: str) -> int:
    if not isinstance(kind, str) or kind not in MEASURE_TYPES:
        raise ValueError(f"unknown measurement {kind!r}; expected one of {MEASURE_KINDS}")
    return MEASURE_TYPES[kind]


def measure_start(kind: str) -> bytes:
    """69 <type> 01 for kind "spo2" (03), "stress" (08), "hrv" (0a) or "temperature" (0b)."""
    return make_packet(OP_MEASURE, bytes([_measure_type(kind), 0x01]))


def measure_continue(kind: str) -> bytes:
    """Keep-alive: 69 <type> 03."""
    return make_packet(OP_MEASURE, bytes([_measure_type(kind), 0x03]))


def measure_stop(kind: str) -> bytes:
    """6a <type> 00 00."""
    return make_packet(OP_MEASURE_STOP, bytes([_measure_type(kind)]))


# --- Big data (V2 characteristic) -------------------------------------------

BIGDATA_HEADER_LEN = 6
BIGDATA_MAX_LEN = 8192  # sanity limit on a declared payload length
# Reply types the ring is known to send; used only to recognise a new frame
# starting in the middle of an unfinished one.
_BIGDATA_KNOWN_TYPES = frozenset(
    {BIGDATA_TYPE_TEMPERATURE, BIGDATA_TYPE_SLEEP, BIGDATA_TYPE_SPO2, 0x3E}
)


def bigdata_header(data: bytes) -> tuple[int, int, int] | None:
    """(type, payload length, crc) from `bc <type> <len LE16> <crc LE16>`, or None."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < BIGDATA_HEADER_LEN:
        return None
    if data[0] != OP_BIGDATA:
        return None
    return (
        data[1],
        int.from_bytes(data[2:4], "little"),
        int.from_bytes(data[4:6], "little"),
    )


def bigdata_crc_ok(frame: bytes) -> bool:
    """True if the frame is complete and its CRC-16/MODBUS matches the payload."""
    header = bigdata_header(frame)
    if header is None:
        return False
    _, length, crc = header
    payload = bytes(frame[BIGDATA_HEADER_LEN : BIGDATA_HEADER_LEN + length])
    return len(payload) == length and crc16_modbus(payload) == crc


class BigDataAssembler:
    """Joins big-data notifications into whole frames.

    feed(fragment) returns the complete frame (header + payload, exactly
    len + 6 bytes) once enough bytes have arrived, else None. It then resets
    itself for the next frame. Only the first fragment carries a header.

    If a fragment that looks like a fresh header (bc + a known reply type +
    a sane length) arrives while a frame is unfinished, the unfinished frame
    is dropped and assembly restarts from the new header. Problems are
    appended to `warnings`; feed() never raises.
    """

    def __init__(self) -> None:
        self._buffer = b""
        self.warnings: list[str] = []

    @property
    def pending(self) -> bool:
        """True while a frame has started but is not complete."""
        return bool(self._buffer)

    def reset(self) -> None:
        self._buffer = b""

    def feed(self, fragment: bytes) -> bytes | None:
        if not isinstance(fragment, (bytes, bytearray)) or not fragment:
            return None
        fragment = bytes(fragment)
        if self._buffer and self._looks_like_new_frame(fragment):
            self.warnings.append(
                f"new big-data header after {len(self._buffer)} bytes of an unfinished frame; restarting"
            )
            self._buffer = b""
        if not self._buffer and fragment[0] != OP_BIGDATA:
            self.warnings.append(f"dropped {len(fragment)} bytes that do not start a big-data frame")
            return None
        self._buffer += fragment
        header = bigdata_header(self._buffer)
        if header is None:
            return None  # fewer than 6 bytes so far
        length = header[1]
        if length > BIGDATA_MAX_LEN:
            self.warnings.append(f"big-data frame declares {length} bytes; dropped")
            self._buffer = b""
            return None
        total = BIGDATA_HEADER_LEN + length
        if len(self._buffer) < total:
            return None
        frame, extra = self._buffer[:total], self._buffer[total:]
        self._buffer = b""
        if extra:
            if extra[0] == OP_BIGDATA:
                self._buffer = extra  # start of the next frame
            else:
                self.warnings.append(f"dropped {len(extra)} bytes after the end of a big-data frame")
        return frame

    @staticmethod
    def _looks_like_new_frame(fragment: bytes) -> bool:
        header = bigdata_header(fragment)
        return (
            header is not None
            and header[0] in _BIGDATA_KNOWN_TYPES
            and header[1] <= BIGDATA_MAX_LEN
        )


# --- Replies ----------------------------------------------------------------


@dataclass(frozen=True)
class BatteryInfo:
    percent: int
    charging: bool


@dataclass(frozen=True)
class Capabilities:
    supports_temperature: bool
    realtek_mcu: bool
    supports_hrv: bool
    supports_stress: bool
    raw_hex: str


@dataclass(frozen=True)
class Notification:
    kind: str
    fields: dict


@dataclass(frozen=True)
class SettingState:
    kind: str  # "hr", "spo2", "stress", "hrv" or "temperature"
    enabled: bool
    interval_minutes: int | None  # only "hr" has one; None if absent or 0
    raw_hex: str
    action: str = "read"  # "read" = answer to a read, "write" = acknowledgement of a write


@dataclass(frozen=True)
class Goals:
    steps: int
    calories: int
    distance_m: int
    sport_minutes: int
    sleep_minutes: int
    raw_hex: str


# A live "bpm" byte outside this range is not shown, counted or stored as a heart rate.
# The Kotlin port (core Protocol.kt) uses the same two numbers.
LIVE_HR_MIN_BPM = 20
LIVE_HR_MAX_BPM = 250


@dataclass(frozen=True)
class LiveHr:
    method: str  # "1e" (real-time stream) or "69" (measurement session)
    bpm: int  # 0 = not locked yet / still measuring
    error: int | None  # "69" only: 0 ok, 1 worn incorrectly, 2 temporary. None for "1e"

    @property
    def valid(self) -> bool:
        """True for a real heart-rate value: plausible (LIVE_HR_MIN_BPM..LIVE_HR_MAX_BPM)
        and not flagged as an error. 0 is "no value yet"; 1..19 and 251..255 are not
        heart rates (a ring echoing the keep-alive `1e 03` would read as 3 bpm)."""
        return LIVE_HR_MIN_BPM <= self.bpm <= LIVE_HR_MAX_BPM and not self.error


# --- Raw sensor stream notifications (a1 ..) ----------------------------------

RAW_KINDS = ("spo2", "ppg", "accel", "unknown")
_RAW_KIND_BY_SUB = {0x01: "spo2", 0x02: "ppg", 0x03: "accel"}
ACCEL_12BIT_COUNTS_PER_G = 512  # R09-style 12-bit packed decode: +-4 g


@dataclass(frozen=True)
class RawSample:
    kind: str  # "spo2", "ppg", "accel" or "unknown"
    fields: dict  # decoded values, see parse_raw()
    hex: str  # the whole 16-byte packet


def _signed12(value: int) -> int:
    return value - 0x1000 if value & 0x800 else value


def _be16(b: bytes) -> int:
    return int.from_bytes(b, "big")


def parse_raw(packet: bytes) -> RawSample | None:
    """One raw-stream notification (a1 <sub> ..), or None if this is not one. Never raises.

    spo2  (a1 01): raw = u16 big-endian [2..3]; b5, b7, b9 = bytes [5], [7], [9]
                   (meaning unverified)
    ppg   (a1 02): raw [2..3], max [4..5], min [6..7], diff [8..9], u16 big-endian
    accel (a1 03): decoded BOTH ways, because it is not known which one our
                   hardware uses:
        12-bit packed (R09-style): Y = [2],[3]; Z = [4],[5]; X = [6],[7];
            count = (hi << 4) | (lo & 0x0f), sign-extended from 12 bits.
            x12, y12, z12 = counts; gx12, gy12, gz12 = counts / 512; mag12 = |g|
        16-bit (one R12 report): three signed big-endian values in byte order,
            x16 = [2..3], y16 = [4..5], z16 = [6..7] (which axis is which is
            unknown, the names are positional); mag16 = vector length in counts
            (the scale is unknown)
    unknown (any other sub-byte, e.g. a1 05): sub = the sub-byte
    """
    if not isinstance(packet, (bytes, bytearray)) or len(packet) != PACKET_LEN:
        return None
    packet = bytes(packet)
    if packet[0] != OP_RAW:
        return None
    kind = _RAW_KIND_BY_SUB.get(packet[1], "unknown")
    if kind == "spo2":
        fields = {"raw": _be16(packet[2:4]), "b5": packet[5], "b7": packet[7], "b9": packet[9]}
    elif kind == "ppg":
        fields = {
            "raw": _be16(packet[2:4]),
            "max": _be16(packet[4:6]),
            "min": _be16(packet[6:8]),
            "diff": _be16(packet[8:10]),
        }
    elif kind == "accel":
        y12, z12, x12 = (
            _signed12((packet[i] << 4) | (packet[i + 1] & 0x0F)) for i in (2, 4, 6)
        )
        x16, y16, z16 = (int.from_bytes(packet[i : i + 2], "big", signed=True) for i in (2, 4, 6))
        fields = {
            "x12": x12,
            "y12": y12,
            "z12": z12,
            "gx12": x12 / ACCEL_12BIT_COUNTS_PER_G,
            "gy12": y12 / ACCEL_12BIT_COUNTS_PER_G,
            "gz12": z12 / ACCEL_12BIT_COUNTS_PER_G,
            "mag12": (x12 * x12 + y12 * y12 + z12 * z12) ** 0.5 / ACCEL_12BIT_COUNTS_PER_G,
            "x16": x16,
            "y16": y16,
            "z16": z16,
            "mag16": float((x16 * x16 + y16 * y16 + z16 * z16) ** 0.5),
        }
    else:
        fields = {"sub": packet[1]}
    return RawSample(kind, fields, packet.hex())


# --- On-demand measurement replies (69 <type> <err> <value>) -------------------

MEASURE_UNITS = {"spo2": "%", "stress": "", "hrv": "ms", "temperature": "C"}
# A value outside these (in display units) is not taken as a result.
MEASURE_PLAUSIBLE = {
    "spo2": (70.0, 100.0),
    "stress": (1.0, 100.0),
    "hrv": (1.0, 250.0),
    "temperature": (25.0, 45.0),
}


def measure_value(kind: str, raw: int) -> float:
    """The value byte of a measurement reply in display units.
    Temperature is raw / 10 + 20 degrees C; the others are the byte itself."""
    _measure_type(kind)
    return raw / 10 + 20 if kind == "temperature" else float(raw)


@dataclass(frozen=True)
class Measure:
    kind: str  # "spo2", "stress", "hrv" or "temperature"
    error: int  # 0 ok, 1 worn incorrectly, 2 temporary
    value: int  # the raw value byte [3]; 0 = still measuring
    tail_hex: str  # bytes [4..14], kept so undocumented fields can be checked later
    ibi_ms: int  # u16 little-endian at [6..7]: ONE unreplicated report says HRV frames carry
    # an inter-beat interval there. 0 on every frame means the report does not hold.

    @property
    def display(self) -> float | None:
        """The value in display units (see measure_value); None while it is 0."""
        return measure_value(self.kind, self.value) if self.value else None

    @property
    def plausible(self) -> bool:
        """True for a non-zero value with no error flag, inside MEASURE_PLAUSIBLE."""
        if self.error or not self.value:
            return False
        low, high = MEASURE_PLAUSIBLE[self.kind]
        return low <= measure_value(self.kind, self.value) <= high


def parse_measure(packet: bytes) -> Measure | None:
    """A reply of an SpO2 / stress / HRV / temperature measurement, or None. Never raises.

    69 <03|08|0a|0b> <err> <value> ...; heart rate (69 01) is parse_live_hr()'s,
    every other type and every error reply (e9 ee) gives None.
    """
    if not isinstance(packet, (bytes, bytearray)) or len(packet) != PACKET_LEN:
        return None
    packet = bytes(packet)
    if packet[0] != OP_MEASURE or packet[1] not in _MEASURE_KIND_BY_TYPE:
        return None
    return Measure(
        kind=_MEASURE_KIND_BY_TYPE[packet[1]],
        error=packet[2],
        value=packet[3],
        tail_hex=packet[4:15].hex(),
        ibi_ms=int.from_bytes(packet[6:8], "little"),
    )


def format_measure_value(kind: str, raw: int) -> str:
    """Text for a value byte: 97 %, 46 ms, 35.4 C, 42 (stress has no unit)."""
    value = measure_value(kind, raw)
    text = f"{value:.1f}" if kind == "temperature" else f"{value:.0f}"
    unit = MEASURE_UNITS[kind]
    return f"{text} {unit}" if unit else text


def _expect(packet: bytes, opcode: int, what: str) -> None:
    if len(packet) != PACKET_LEN:
        raise ValueError(f"{what}: expected {PACKET_LEN} bytes, got {len(packet)}")
    if packet[0] != opcode:
        raise ValueError(f"{what}: expected opcode 0x{opcode:02x}, got 0x{packet[0]:02x}")


def _be24(b: bytes) -> int:
    return int.from_bytes(b, "big")


def parse_battery(packet: bytes) -> BatteryInfo:
    """Reply to 03: [1] = percent, [2] = 1 if charging."""
    _expect(packet, OP_BATTERY, "battery reply")
    return BatteryInfo(percent=packet[1], charging=packet[2] == 1)


def parse_set_time_reply(packet: bytes) -> Capabilities:
    """Reply to 01 is a capability bitmap (docs section 6b)."""
    _expect(packet, OP_SET_TIME, "set-time reply")
    return Capabilities(
        supports_temperature=packet[1] == 1,
        realtek_mcu=bool(packet[12] & 0x20),
        supports_hrv=bool(packet[14] & 0x20),
        supports_stress=bool(packet[14] & 0x10),
        raw_hex=bytes(packet).hex(),
    )


def parse_setting_reply(packet: bytes) -> SettingState:
    """Reply to a setting read or write (opcodes 16, 2c, 36, 38, 3a).

    16:        [1] action, [2] 01 = enabled (02 = disabled), [3] minutes
    2c/36/38:  [1] action, [2] 01 = enabled
    3a:        [1] 03, [2] action, [3] 01 = enabled

    action 01 is the answer to a read. A write acknowledgement (action 02)
    does NOT reliably echo the state (seen: `16 02 01 00` after turning HR on
    at 5 minutes), so read the setting back to confirm it.
    Raises ValueError for anything that is not a 16-byte setting reply.
    """
    if not isinstance(packet, (bytes, bytearray)) or len(packet) != PACKET_LEN:
        raise ValueError(f"setting reply: expected {PACKET_LEN} bytes")
    packet = bytes(packet)
    kind = _SETTING_KIND_BY_OPCODE.get(packet[0])
    if kind is None:
        raise ValueError(f"setting reply: 0x{packet[0]:02x} is not a setting opcode")
    interval = None
    if kind == "temperature":
        if packet[1] != 0x03:
            raise ValueError(f"temperature setting reply: expected 3a 03, got 3a {packet[1]:02x}")
        action_byte, enabled = packet[2], packet[3] == 0x01
    else:
        action_byte, enabled = packet[1], packet[2] == 0x01
        if kind == "hr" and packet[3] != 0:
            interval = packet[3]
    action = {0x01: "read", 0x02: "write"}.get(action_byte, "unknown")
    return SettingState(kind, enabled, interval, packet.hex(), action)


def parse_goals(packet: bytes) -> Goals:
    """Reply to 21 01 (Gadgetbridge layout): steps [2..4], calories [5..7],
    distance m [8..10] (each LE24), sport minutes [11..12], sleep minutes [13..14] (LE16)."""
    _expect(packet, OP_GOALS, "goals reply")
    packet = bytes(packet)
    return Goals(
        steps=int.from_bytes(packet[2:5], "little"),
        calories=int.from_bytes(packet[5:8], "little"),
        distance_m=int.from_bytes(packet[8:11], "little"),
        sport_minutes=int.from_bytes(packet[11:13], "little"),
        sleep_minutes=int.from_bytes(packet[13:15], "little"),
        raw_hex=packet.hex(),
    )


def parse_live_hr(packet: bytes) -> LiveHr | None:
    """A live heart-rate packet, or None if this is not one.

    1e <bpm>              real-time stream, about one a second
    69 01 <err> <bpm>     heart-rate measurement session

    Never raises. 69 packets of another measurement type and error replies
    (9e ee / e9 ee) give None.
    """
    if not isinstance(packet, (bytes, bytearray)) or len(packet) != PACKET_LEN:
        return None
    if packet[0] == OP_LIVE_HR:
        return LiveHr("1e", packet[1], None)
    if packet[0] == OP_MEASURE and packet[1] == MEASURE_TYPE_HR:
        return LiveHr("69", packet[3], packet[2])
    return None


_LIVE_HR_ERRORS = {1: "worn incorrectly", 2: "temporary error"}


def live_hr_error_text(error: int | None) -> str:
    """Plain words for LiveHr.error; "" when there is no error."""
    if not error:
        return ""
    return _LIVE_HR_ERRORS.get(error, f"error {error}")


_SIMPLE_NOTIFICATIONS = {
    0x01: "new_hr_data",
    0x03: "new_spo2_data",
    0x04: "new_steps_data",
    0x07: "workout_saved",
    0x28: "unknown_28",
    0x29: "gesture_tap",
    0x30: "gesture_tap10",
}

# subtype -> (kind, name of the value byte [2])
_VALUE_NOTIFICATIONS = {
    0x27: ("temperature_stored", "value"),
    0x2A: ("hid_state", "active"),
    0x2B: ("hrv_stored", "value"),
    0x2C: ("stress_stored", "value"),
    0x2D: ("gesture_other", "arg"),
}


def parse_notification(packet: bytes) -> Notification:
    """Ring -> phone push, opcode 73. [1] is the subtype (docs/firmware/02 section 6).

    73 12 calories are small calories (cal); the field is "kcal" = cal / 1000.
    Subtype 05 is not a temperature push on this firmware: it is "unknown".
    """
    _expect(packet, OP_NOTIFICATION, "notification")
    subtype = packet[1]
    if subtype in _SIMPLE_NOTIFICATIONS:
        return Notification(_SIMPLE_NOTIFICATIONS[subtype], {})
    if subtype in _VALUE_NOTIFICATIONS:
        kind, field = _VALUE_NOTIFICATIONS[subtype]
        return Notification(kind, {field: packet[2]})
    if subtype == 0x0C:
        return Notification("battery", {"percent": packet[2], "charging": packet[3] == 1})
    if subtype == 0x12:
        return Notification(
            "live_activity",
            {
                "steps": _be24(packet[2:5]),
                "kcal": _be24(packet[5:8]) / 1000,
                "distance_m": _be24(packet[8:11]),
            },
        )
    return Notification("unknown", {"subtype": subtype})


def is_error_reply(packet: bytes) -> bool:
    """Error replies are (request opcode | 0x80) followed by 0xee.

    `a1 ee` is ambiguous: it is the error form of the goals read (21 | 80) and
    would also be the error form of the raw stream (a1 | 80 = a1). Which one it
    is depends on what was asked: ble.raw_stream() takes it as a refusal of raw
    mode, a pending goals request takes it as its own, and the two never run
    together. describe() names both.
    """
    return (
        len(packet) >= 2
        and packet[1] == 0xEE
        and bool(packet[0] & 0x80)
        and (packet[0] & 0x7F) in ALLOWED_OPCODES
    )


def describe(packet: bytes) -> str:
    """Short one-line decode of any received packet, for logs and the CLI."""
    if len(packet) != PACKET_LEN:
        return f"malformed packet ({len(packet)} bytes)"
    text = _describe_body(packet)
    if not verify_packet(packet):
        text += " [bad checksum]"
    return text


def _describe_body(packet: bytes) -> str:
    op = packet[0]
    if is_error_reply(packet):
        if op == OP_RAW:
            return "error reply to the raw stream (a1) or to opcode 0x21 (same bytes)"
        return f"error reply to opcode 0x{op & 0x7F:02x}"
    if op == OP_RAW and packet[1] == 0xFF:
        return "raw stream refused (a1 ff: charging or unknown sub-command)"
    if op == OP_BATTERY:
        info = parse_battery(packet)
        return f"battery {info.percent}%" + (" (charging)" if info.charging else "")
    if op == OP_SET_TIME:
        caps = parse_set_time_reply(packet)
        flags = [
            name
            for name, on in (
                ("temperature", caps.supports_temperature),
                ("realtek", caps.realtek_mcu),
                ("hrv", caps.supports_hrv),
                ("stress", caps.supports_stress),
            )
            if on
        ]
        return "set-time reply, capabilities: " + (", ".join(flags) or "none")
    if op == OP_NOTIFICATION:
        note = parse_notification(packet)
        if note.kind == "unknown":
            return f"notification: unknown subtype 0x{packet[1]:02x}"
        detail = ", ".join(f"{k}={v}" for k, v in note.fields.items())
        return f"notification: {note.kind}" + (f" ({detail})" if detail else "")
    if op == OP_PACKET_SIZE:
        return "packet-size indicator"
    if op == OP_PHONE_NAME:
        return "phone-name reply"
    if op == OP_FIND_DEVICE:
        return "find-device reply"
    if op in _HISTORY_NAMES:
        return _describe_history(packet)
    if op in _SETTING_KIND_BY_OPCODE:
        try:
            state = parse_setting_reply(packet)
        except ValueError:
            return f"{_SETTING_KIND_BY_OPCODE[op]} setting reply (unrecognised)"
        if state.action == "write":
            return f"{state.kind} setting write acknowledged"
        text = f"{state.kind} setting: " + ("on" if state.enabled else "off")
        if state.interval_minutes is not None:
            text += f", every {state.interval_minutes} min"
        return text
    if op == OP_GOALS:
        goals = parse_goals(packet)
        return f"goals: {goals.steps} steps, {goals.sleep_minutes} min sleep"
    live = parse_live_hr(packet)
    if live is not None:
        name = "live heart rate" if live.method == "1e" else "heart-rate measurement"
        if live.error:
            return f"{name}: {live_hr_error_text(live.error)}"
        if live.bpm == 0:
            return f"{name}: " + ("not locked yet" if live.method == "1e" else "still measuring")
        return f"{name}: {live.bpm} bpm"
    measured = parse_measure(packet)
    if measured is not None:
        name = f"{measured.kind} measurement"
        if measured.error:
            return f"{name}: {live_hr_error_text(measured.error)}"
        if measured.value == 0:
            return f"{name}: still measuring"
        return f"{name}: {format_measure_value(measured.kind, measured.value)}"
    if op == OP_MEASURE:
        return f"measurement reply (type 0x{packet[1]:02x})"
    raw = parse_raw(packet)
    if raw is not None:
        f = raw.fields
        if raw.kind == "accel":
            return (
                f"raw accel: 12-bit x={f['gx12']:+.3f} y={f['gy12']:+.3f} z={f['gz12']:+.3f} "
                f"|g|={f['mag12']:.3f}; 16-bit {f['x16']} {f['y16']} {f['z16']}"
            )
        if raw.kind == "unknown":
            return f"raw stream: unknown subtype 0x{f['sub']:02x}"
        return f"raw {raw.kind}: " + " ".join(f"{k}={v}" for k, v in f.items())
    if op == OP_MEASURE_STOP:
        return "measurement stop reply"
    return f"unknown opcode 0x{op:02x}"


_HISTORY_NAMES = {
    OP_HR_HISTORY: "heart-rate history",
    OP_STRESS_HISTORY: "stress history",
    OP_HRV_HISTORY: "HRV history",
    OP_ACTIVITY_HISTORY: "activity history",
}


def _describe_history(packet: bytes) -> str:
    name = _HISTORY_NAMES[packet[0]]
    seq = packet[1]
    if seq == 0xFF:
        return f"{name}: no data"
    if seq == 0x00 or (packet[0] == OP_ACTIVITY_HISTORY and seq == 0xF0):
        return f"{name}: header"
    if packet[0] == OP_ACTIVITY_HISTORY:
        return f"{name}: slot {packet[4]}, packet {packet[5] + 1} of {packet[6]}"
    return f"{name}: packet {seq}"


# --- Names ------------------------------------------------------------------

_R12_PREFIXES = ("COLMI R12_", "R12_", "R11_", "R11C_")


def ring_model_from_name(name: str | None) -> str | None:
    """Map a BLE advertised name to "R09" / "R12", or None if it is not one of ours."""
    if not name:
        return None
    if name.startswith("R09_"):
        return "R09"
    if name.startswith(_R12_PREFIXES):
        return "R12"
    if name.startswith("COLMI Ring"):
        # Newer units advertise a generic name (seen: "COLMI Ring 2" on an R09,
        # hardware RT09CR2_V3.0). The model is only known from the hardware string.
        return "COLMI"
    return None


def ring_model_from_hardware(hardware: str | None) -> str | None:
    """Map a hardware revision string (GATT 2A27) to a model name, or None if unknown.

    RT09... is an R09 (RT09CR2_V3.0, RT09_V3.1). RT11CR... is an R12: the R12 reports
    RT11CR_V1.0. RT12CR2... is the COLMI Ring 2 (RT12CR2_V1.0), not an R12. Any other
    string, RT12COL_V1.0 included, has no known retail model and gives None.
    """
    if not hardware:
        return None
    if hardware.startswith(("RT09", "R09")):
        return "R09"
    if hardware.startswith("RT12CR2"):
        return "Ring 2"
    if hardware.startswith(("RT11CR", "R12")):
        return "R12"
    return None
