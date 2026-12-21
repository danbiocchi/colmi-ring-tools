"""Decoders for the history a ring stores (docs/02-ble-protocol.md section 4).

Pure logic: no Bluetooth, no file IO. Each 16-byte history command gets a
small collector: the transport feeds it every reply packet for ONE request,
asks `done`, then takes `samples()`. Big-data frames (sleep, SpO2,
temperature) are decoded whole by the decode_* functions.

Nothing here raises on bad ring data. Short packets, wrong sequence numbers,
counts that disagree and lengths that overrun are skipped and described in a
`warnings` list. Raw packets are kept elsewhere, so decoding can be re-run.

All times are naive LOCAL wall-clock, as the ring stores them.
"""

from __future__ import annotations

import datetime
from dataclasses import dataclass

from . import protocol

METRICS = (
    "hr",
    "steps",
    "calories",
    "distance_m",
    "stress",
    "hrv",
    "spo2_min",
    "spo2_max",
    "skin_temp_c",
)

# Stage 0 is a gap with no data (only inside merged naps, docs/firmware/03 section 4.4).
SLEEP_STAGES = {0x00: "gap", 0x02: "light", 0x03: "deep", 0x04: "rem", 0x05: "awake"}

# Firmware 1.0 (the owner's R09 firmware, marker "RL1.xx" in the DIS and 93 strings; docs/firmware/20 section 3.1):
# no random stage split, every asleep minute is stage 2, named "asleep" here (as core FirmwareRules in the app).
STAGE_ASLEEP = "asleep"
SLEEP_STAGES_V1 = {**SLEEP_STAGES, 0x02: STAGE_ASLEEP}


def is_v1(firmware: str | None) -> bool:
    """True for a firmware string of the owner's firmware 1.0 (RT09CR2_3.00.03_RL1.00, 3.00.03_RL1.00).

    The marker is "RL1." and a digit, at the start or after "_" (core FirmwareRules.isV1).
    """
    if not firmware:
        return False
    at = firmware.find("RL1.")
    while at >= 0:
        digit = at + 4 < len(firmware) and firmware[at + 4].isdigit()
        if digit and (at == 0 or firmware[at - 1] == "_"):
            return True
        at = firmware.find("RL1.", at + 1)
    return False

MINUTES_PER_DAY = 1440
SEQ_EMPTY = 0xFF
# Big-data day blocks carry a daysAgo byte. The rings keep about a week, so a
# block that claims to be older than this is garbage or padding, not data.
MAX_DAYS_AGO = 14
# The activity store is hourly: 43 labels hour h with "quarter" index 4h (docs/firmware/03 section 4.2).
ACTIVITY_SLOT_SECONDS = 3600
SEQ_ACTIVITY_HEADER = 0xF0


@dataclass(frozen=True)
class Sample:
    metric: str
    start: datetime.datetime  # naive local wall-clock
    duration_s: int
    value: float


@dataclass(frozen=True)
class SleepStage:
    stage: str  # "light", "deep", "rem", "awake" or "unknown_<id>"
    start: datetime.datetime
    minutes: int


@dataclass(frozen=True)
class SleepSession:
    start: datetime.datetime
    end: datetime.datetime
    stages: list[SleepStage]


def _midnight(day: datetime.date) -> datetime.datetime:
    return datetime.datetime(day.year, day.month, day.day)


def _valid_interval(minutes: int) -> bool:
    return 1 <= minutes <= 60 and MINUTES_PER_DAY % minutes == 0


def _is_packet(packet: object, opcode: int) -> bool:
    return (
        isinstance(packet, (bytes, bytearray))
        and len(packet) == protocol.PACKET_LEN
        and packet[0] == opcode
    )


# --- Slot collectors: heart rate, stress, HRV ---------------------------------


class _SlotCollector:
    """Shared logic for replies that are a header plus packets of 1-byte slots.

    Sequence byte [1]: 0xff = no data, 0x00 = header, 1..n = data. Packet 1
    carries `first_count` values starting at `first_offset`; every later
    packet carries 13 values from byte 2. A value of 0 means "no reading".
    Values are placed by sequence number, so a lost packet leaves a gap
    instead of shifting everything after it.

    Guards against the tail of a PREVIOUS reply arriving late (docs section
    6c): data packets are ignored until the header or packet 1 of this reply
    has been seen, and a "no data" packet discards anything collected so far.
    A subclass can also reject the whole reply (`rejected`); then samples()
    returns nothing.
    """

    opcode = 0
    metric = ""
    default_interval = 30
    first_offset = 3
    first_count = 12
    fallback_last_seq = 4  # last data packet when no header arrived

    def __init__(self, day: datetime.date, now: datetime.datetime | None = None) -> None:
        self.day = day
        self.now = now
        self.done = False
        self.empty = False
        self.warnings: list[str] = []
        self.interval_minutes = self.default_interval
        self.packet_count: int | None = None  # from the header, includes the header
        self.header_hex: str | None = None  # the header packet as received, if any
        self.rejected = False  # True: the reply belongs to something else; nothing is emitted
        self._values: dict[int, int] = {}  # slot index -> raw byte
        self._last_seq = 0
        self._started = False  # header or packet 1 of THIS reply seen
        self._name = type(self).__name__

    def _warn(self, text: str) -> None:
        self.warnings.append(f"{self._name}: {text}")

    def feed(self, packet: bytes) -> None:
        if not _is_packet(packet, self.opcode):
            self._warn("ignored something that is not a 16-byte reply to this request")
            return
        if self.done:
            self._warn("packet after the end of the reply ignored")
            return
        packet = bytes(packet)
        seq = packet[1]
        if seq == SEQ_EMPTY:
            if self._values:
                # The ring says this request has no data, so what arrived
                # before was the late tail of an earlier reply.
                self._warn(f"'no data' after {len(self._values)} values; they were discarded")
                self._values.clear()
            self.empty = True
            self.done = True
            return
        if seq == 0:
            self._started = True
            self.header_hex = packet.hex()
            self._header(packet)
            return
        if seq == 1:
            self._started = True
        elif not self._started:
            self._warn(
                f"packet {seq} arrived before the start of this reply "
                "(late packet of an earlier request?); ignored"
            )
            return
        if seq != self._last_seq + 1:
            self._warn(f"expected packet {self._last_seq + 1}, got {seq}")
        last = self._last_data_seq()
        if seq > last:
            self._warn(f"packet {seq} is past the last expected packet {last}; ignored")
            return
        self._last_seq = seq
        if seq == 1:
            self._first_packet(packet)
            index, values = 0, packet[self.first_offset : self.first_offset + self.first_count]
        else:
            index, values = self.first_count + 13 * (seq - 2), packet[2:15]
        if not self.rejected:
            for offset, value in enumerate(values):
                self._values[index + offset] = value
        if seq == last:
            self.done = True

    def _header(self, packet: bytes) -> None:
        """Heart-rate layout (the only one the spec documents): [2] = total
        packets including the header, [3] = minutes per slot."""
        count, interval = packet[2], packet[3]
        if count >= 2:
            self.packet_count = count
        else:
            self._warn(f"header packet count {count} makes no sense; using the default")
        if _valid_interval(interval):
            self.interval_minutes = interval
        elif interval != 0:
            self._warn(f"header interval {interval} min is not usable; assuming {self.default_interval}")

    def _last_data_seq(self) -> int:
        if self.packet_count is not None:
            return self.packet_count - 1
        return self.fallback_last_seq

    def _first_packet(self, packet: bytes) -> None:
        pass

    def samples(self) -> list[Sample]:
        if self.rejected:
            return []
        slots = MINUTES_PER_DAY // self.interval_minutes
        start_of_day = _midnight(self.day)
        out = []
        for index in sorted(self._values):
            value = self._values[index]
            if value == 0 or index >= slots:
                continue
            start = start_of_day + datetime.timedelta(minutes=index * self.interval_minutes)
            if self.now is not None and start > self.now:
                continue  # stale bytes in slots that are still in the future
            out.append(Sample(self.metric, start, self.interval_minutes * 60, float(value)))
        return out


class HrDayCollector(_SlotCollector):
    """Reply to 15 <ts>: one day of heart rate.

    Header [2] = packet count, [3] = minutes per slot (5 if missing). Packet 1
    = echoed timestamp [2..5] + 9 values; later packets 13 values. Pass `now`
    (naive local) so slots later than now are dropped: today's reply can hold
    stale values from an earlier day there.

    If packet 1 is stamped with another day than the one asked for, the reply
    is not this request's (a late packet 1 of the previous day's reply) and
    nothing from it is emitted. A stamp of 0 is taken as "no stamp".
    """

    opcode = protocol.OP_HR_HISTORY
    metric = "hr"
    default_interval = 5
    first_offset = 6
    first_count = 9
    fallback_last_seq = 23  # 9 + 22 * 13 = 295 values >= 288 five-minute slots

    def _first_packet(self, packet: bytes) -> None:
        # The timestamp echoes the request (local time written as UTC).
        ts = int.from_bytes(packet[2:6], "little")
        try:
            echoed = (datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=ts)).date()
        except OverflowError:
            echoed = None
        if ts == 0:
            self._warn("packet 1 carries no timestamp; keeping the requested day")
        elif echoed != self.day:
            self.rejected = True
            self._values.clear()
            self._warn(
                f"reply is stamped {echoed}, expected {self.day}; "
                "reply NOT stored (the raw packets are kept)"
            )


class _HalfHourCollector(_SlotCollector):
    """Stress / HRV: packet 1 has the day index at [2] and 12 values from [3];
    later packets 13 values; always 30-minute slots; done at data packet 4.

    That is all the spec documents (docs section 4). The meaning of the
    header packet's bytes is NOT documented for these two commands and no real
    header has been captured yet, so the header never changes the layout. It
    is kept in `header_hex`, and a byte 3 that is neither 0 nor 30 is reported.
    """

    def _header(self, packet: bytes) -> None:
        if packet[3] not in (0, self.default_interval):
            self._warn(
                f"header byte 3 is {packet[3]} (0 or {self.default_interval} expected); "
                f"still decoded as {self.default_interval}-minute slots"
            )

    def _last_data_seq(self) -> int:
        return self.fallback_last_seq

    def __init__(
        self, days_ago: int, today: datetime.date, now: datetime.datetime | None = None
    ) -> None:
        super().__init__(today - datetime.timedelta(days=days_ago), now)
        self.days_ago = days_ago

    def _first_packet(self, packet: bytes) -> None:
        # Byte 2 of packet 1 is the day index on RT09 3.10.22 captures. One
        # client reads it as a data value instead, so the requested day is
        # trusted and a mismatch is only reported.
        if packet[2] != self.days_ago:
            self._warn(f"packet 1 byte 2 is {packet[2]}, expected day index {self.days_ago}")


class StressCollector(_HalfHourCollector):
    """Reply to 37: today's stress, one value per 30 minutes."""

    opcode = protocol.OP_STRESS_HISTORY
    metric = "stress"

    def __init__(self, today: datetime.date, now: datetime.datetime | None = None) -> None:
        super().__init__(0, today, now)


class HrvDayCollector(_HalfHourCollector):
    """Reply to 39 <daysAgo>: one day of HRV (ms), one value per 30 minutes."""

    opcode = protocol.OP_HRV_HISTORY
    metric = "hrv"


# --- Activity -----------------------------------------------------------------


class ActivityDayCollector:
    """Reply to 43 <daysAgo> 0f 00 5f 01: steps, calories, distance for one day.

    [1] = 0xff: no data. [1] = 0xf0: header ([3] == 1 means calories are
    stored /10). Otherwise one packet per non-empty slot: [1..3] date BCD,
    [4] "quarter" index Q, [5] packet index, [6] packet total,
    [7-8] calories, [9-10] steps, [11-12] distance in metres (LE16).
    Done when [5] == [6] - 1.

    The store is HOURLY (docs/firmware/03 section 4.2): the ring labels hour h
    with Q = 4h. Each slot starts at midnight + (Q // 4) h and lasts 3600 s; a Q
    that is not a multiple of 4 is counted in hour Q // 4, with a warning.

    Calories are emitted in kcal: raw / 100 when the header flag is set, and
    also when there is no header at all (we always send byte 5 = 1); raw / 1000
    when a header says the flag is off (the ring then sent the stored value x 10
    truncated to 16 bits, so a "calories may have wrapped" warning is added).
    Timestamps use the date in each packet (what the ring says).
    """

    def __init__(
        self, days_ago: int, today: datetime.date, now: datetime.datetime | None = None
    ) -> None:
        self.days_ago = days_ago
        self.day = today - datetime.timedelta(days=days_ago)
        self.now = now
        self.done = False
        self.empty = False
        self.warnings: list[str] = []
        self.calories_x10: bool | None = None  # None until a header is seen
        self._slots: dict[datetime.datetime, tuple[int, int, int, int]] = {}
        self._next_index = 0

    def _warn(self, text: str) -> None:
        self.warnings.append(f"ActivityDayCollector: {text}")

    def feed(self, packet: bytes) -> None:
        if not _is_packet(packet, protocol.OP_ACTIVITY_HISTORY):
            self._warn("ignored something that is not a 16-byte reply to this request")
            return
        if self.done:
            self._warn("packet after the end of the reply ignored")
            return
        packet = bytes(packet)
        if packet[1] == SEQ_EMPTY:
            self.empty = not self._slots
            self.done = True
            return
        if packet[1] == SEQ_ACTIVITY_HEADER:
            self.calories_x10 = packet[3] == 1
            return
        index, total = packet[5], packet[6]
        if index != self._next_index:
            self._warn(f"expected packet index {self._next_index}, got {index}")
        self._next_index = index + 1
        self._slot(packet)
        if total == 0 or index >= total:
            self._warn(f"packet index {index} of {total} makes no sense")
        if index + 1 >= total:
            self.done = True

    def _slot(self, packet: bytes) -> None:
        try:
            year, month, day = (protocol.from_bcd(b) for b in packet[1:4])
            date = datetime.date(2000 + year, month, day)
        except ValueError:
            self._warn(f"bad date bytes {packet[1:4].hex()}; packet skipped")
            return
        quarter = packet[4]
        if quarter > 95:
            self._warn(f"quarter-hour index {quarter} is out of range; packet skipped")
            return
        if date != self.day:
            self._warn(f"packet is dated {date}, expected {self.day}; keeping the packet's date")
        if quarter % 4:
            self._warn(f"quarter index {quarter} is not a multiple of 4; counted in hour {quarter // 4}")
        start = _midnight(date) + datetime.timedelta(hours=quarter // 4)
        calories = int.from_bytes(packet[7:9], "little")
        steps = int.from_bytes(packet[9:11], "little")
        distance = int.from_bytes(packet[11:13], "little")
        self._slots[start] = (quarter, calories, steps, distance)

    def samples(self) -> list[Sample]:
        if self._slots and self.calories_x10 is None:
            self.calories_x10 = True
            self._warn("no header packet; assuming calories are stored /10 (we always ask for it)")
        elif self._slots and self.calories_x10 is False:
            self._warn("header says calories are not stored /10; calories may have wrapped")
        kcal_per_raw = 0.01 if self.calories_x10 else 0.001
        duration = ACTIVITY_SLOT_SECONDS
        out = []
        for start in sorted(self._slots):
            if self.now is not None and start > self.now:
                continue
            _, calories, steps, distance = self._slots[start]
            if steps:
                out.append(Sample("steps", start, duration, float(steps)))
            if calories:
                out.append(Sample("calories", start, duration, round(calories * kcal_per_raw, 3)))
            if distance:
                out.append(Sample("distance_m", start, duration, float(distance)))
        return out


# --- Big data -----------------------------------------------------------------


def _payload(
    frame: bytes, expected_type: int, what: str, warnings: list[str]
) -> bytes | None:
    """Check a big-data frame and return its payload, or None (with a warning)."""
    header = protocol.bigdata_header(frame)
    if header is None:
        warnings.append(f"{what}: not a big-data frame")
        return None
    kind, length, _ = header
    if kind != expected_type:
        warnings.append(f"{what}: frame type is 0x{kind:02x}, expected 0x{expected_type:02x}")
        return None
    if len(frame) < protocol.BIGDATA_HEADER_LEN + length:
        warnings.append(
            f"{what}: frame is truncated ({len(frame) - protocol.BIGDATA_HEADER_LEN} of {length} payload bytes)"
        )
        return None
    if not protocol.bigdata_crc_ok(frame):
        warnings.append(f"{what}: bad CRC; frame not decoded")
        return None
    return bytes(frame[protocol.BIGDATA_HEADER_LEN : protocol.BIGDATA_HEADER_LEN + length])


def _implausible_days_ago(days_ago: int, what: str, warnings: list[str]) -> bool:
    if days_ago <= MAX_DAYS_AGO:
        return False
    warnings.append(
        f"{what}: block claims to be {days_ago} days old (more than {MAX_DAYS_AGO}); skipped"
    )
    return True


def decode_sleep(
    frame: bytes,
    today: datetime.date,
    warnings: list[str] | None = None,
    v1_at: Callable[[datetime.datetime], bool] | None = None,  # noqa: F821 (annotation only)
) -> list[SleepSession]:
    """Decode a `bc 27` sleep frame.

    Payload: <number of days>, then per night:
    <daysAgo> <n> <start LE16> <end LE16> then (n - 4) / 2 pairs of
    <stage> <minutes>. start / end are minutes after midnight; the night ends
    on (today - daysAgo) and started the evening before if start > end.
    Problems are appended to `warnings` (if given); nothing is raised.

    `v1_at`: true for a session START written by firmware 1.0; its stage 2 is
    "asleep", not "light". None (the default): the old names, as before.
    """
    warnings = [] if warnings is None else warnings
    data = _payload(frame, protocol.BIGDATA_TYPE_SLEEP, "sleep", warnings)
    if not data:
        return []
    declared_days = data[0]
    sessions = []
    index = 1
    while index < len(data):
        if index + 2 > len(data):
            warnings.append("sleep: stray byte at the end of the frame")
            break
        days_ago, block_len = data[index], data[index + 1]
        block = data[index + 2 : index + 2 + block_len]
        index += 2 + block_len
        if len(block) < block_len:
            warnings.append(f"sleep: night {days_ago} days ago runs past the end of the frame; stopped")
            break
        if block_len < 4:
            warnings.append(f"sleep: night {days_ago} days ago is too short ({block_len} bytes); skipped")
            continue
        if _implausible_days_ago(days_ago, "sleep", warnings):
            continue
        start_min = int.from_bytes(block[0:2], "little")
        end_min = int.from_bytes(block[2:4], "little")
        if start_min >= MINUTES_PER_DAY or end_min > MINUTES_PER_DAY:
            warnings.append(
                f"sleep: night {days_ago} days ago has impossible times {start_min}/{end_min}; skipped"
            )
            continue
        wake_day = _midnight(today - datetime.timedelta(days=days_ago))
        end = wake_day + datetime.timedelta(minutes=end_min)
        start = wake_day + datetime.timedelta(minutes=start_min)
        if start_min > end_min:
            start -= datetime.timedelta(days=1)
        if block_len % 2:
            warnings.append(f"sleep: night {days_ago} days ago has an odd stage byte; ignored")
        stages = []
        cursor = start
        names = SLEEP_STAGES_V1 if v1_at is not None and v1_at(start) else SLEEP_STAGES
        for i in range(4, block_len - 1, 2):
            stage_id, minutes = block[i], block[i + 1]
            name = names.get(stage_id, f"unknown_{stage_id}")
            stages.append(SleepStage(name, cursor, minutes))
            cursor += datetime.timedelta(minutes=minutes)
        if stages and cursor != end:
            warnings.append(
                f"sleep: night ending {end} has stages adding up to "
                f"{int((cursor - start).total_seconds() // 60)} min, "
                f"but start/end are {int((end - start).total_seconds() // 60)} min apart"
            )
        sessions.append(SleepSession(start, end, stages))
    if len(sessions) != declared_days:
        warnings.append(f"sleep: frame declares {declared_days} nights, decoded {len(sessions)}")
    return sessions


def decode_spo2(
    frame: bytes,
    today: datetime.date,
    warnings: list[str] | None = None,
    now: datetime.datetime | None = None,
) -> list[Sample]:
    """Decode a `bc 2a` SpO2 frame: 49-byte day blocks, <daysAgo> + 24 x <max> <min>.

    The pair order is highest, then lowest (docs/firmware/03 section 4.5).

    Emits "spo2_min" and "spo2_max" per hour, only when > 0. Hours later than
    `now` are dropped. A block older than MAX_DAYS_AGO, or a second block for
    a day already decoded, is skipped with a warning. Gadgetbridge stops
    reading at the daysAgo == 0 block; here non-empty blocks after it are
    still decoded but reported, until a real frame shows what a ring puts there.
    """
    warnings = [] if warnings is None else warnings
    data = _payload(frame, protocol.BIGDATA_TYPE_SPO2, "spo2", warnings)
    if not data:
        return []
    out = []
    seen_days: set[int] = set()
    for index in range(0, len(data), 49):
        block = data[index : index + 49]
        days_ago = block[0]
        if not any(block[1:]):
            seen_days.add(days_ago)
            continue  # an empty day, or zero padding
        if _implausible_days_ago(days_ago, "spo2", warnings):
            continue
        if days_ago in seen_days:
            warnings.append(f"spo2: a second block for {days_ago} days ago; skipped")
            continue
        if 0 in seen_days:
            warnings.append(
                f"spo2: block for {days_ago} days ago comes after today's block; decoded anyway"
            )
        seen_days.add(days_ago)
        if len(block) < 49:
            warnings.append(
                f"spo2: block for {days_ago} days ago has {len(block)} of 49 bytes; "
                "decoded the complete hours only"
            )
        start_of_day = _midnight(today - datetime.timedelta(days=days_ago))
        for hour in range((len(block) - 1) // 2):
            high, low = block[1 + 2 * hour], block[2 + 2 * hour]
            start = start_of_day + datetime.timedelta(hours=hour)
            if now is not None and start > now:
                continue
            if low:
                out.append(Sample("spo2_min", start, 3600, float(low)))
            if high:
                out.append(Sample("spo2_max", start, 3600, float(high)))
    return out


def decode_temperature(
    frame: bytes,
    today: datetime.date,
    warnings: list[str] | None = None,
    now: datetime.datetime | None = None,
) -> list[Sample]:
    """Decode a `bc 25` skin-temperature frame.

    Day blocks: <daysAgo> <interval minutes, normally 0x1e> then
    1440 / interval values; deg C = raw / 10 + 20; 0 = no reading. A block
    with no values after the two header bytes is an empty day. The ring sends
    each day as its own frame; a frame holding several blocks also decodes.
    daysAgo == 0 is today's data, not an end marker.
    """
    warnings = [] if warnings is None else warnings
    data = _payload(frame, protocol.BIGDATA_TYPE_TEMPERATURE, "temperature", warnings)
    if not data:
        return []
    out = []
    index = 0
    while index < len(data):
        if index + 2 > len(data):
            warnings.append("temperature: stray byte at the end of the frame")
            break
        days_ago, interval = data[index], data[index + 1]
        if not _valid_interval(interval):
            warnings.append(f"temperature: interval {interval} min is not usable; stopped")
            break
        count = MINUTES_PER_DAY // interval
        values = data[index + 2 : index + 2 + count]
        index += 2 + count
        if _implausible_days_ago(days_ago, "temperature", warnings):
            continue
        if 0 < len(values) < count:
            warnings.append(
                f"temperature: block for {days_ago} days ago has {len(values)} of {count} values"
            )
        start_of_day = _midnight(today - datetime.timedelta(days=days_ago))
        for slot, raw in enumerate(values):
            if raw == 0:
                continue
            start = start_of_day + datetime.timedelta(minutes=slot * interval)
            if now is not None and start > now:
                continue
            out.append(Sample("skin_temp_c", start, interval * 60, round(raw / 10 + 20, 1)))
    return out
