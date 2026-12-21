"""A scripted fake ring for tests: stands in for BleakClient, answers each
request the way docs/02-ble-protocol.md section 4 describes. No Bluetooth."""

import asyncio
import datetime
from types import SimpleNamespace

from colmi_ring_tools import protocol

V1 = protocol.CHAR_NOTIFY_V1
V2 = protocol.CHAR_NOTIFY_V2

ALL_CHARS = (
    protocol.CHAR_WRITE_V1,
    protocol.CHAR_NOTIFY_V1,
    protocol.CHAR_WRITE_V2,
    protocol.CHAR_NOTIFY_V2,
    protocol.CHAR_HW_REV,
    protocol.CHAR_FW_REV,
)


def pkt(*head: int) -> bytes:
    """A 16-byte received packet with a correct checksum."""
    body = bytes(head).ljust(15, b"\x00")
    return body + bytes([sum(body) & 0xFF])


def big(kind: int, payload: bytes) -> bytes:
    crc = protocol.crc16_modbus(payload)
    return bytes([0xBC, kind]) + len(payload).to_bytes(2, "little") + crc.to_bytes(2, "little") + payload


# Capability replies (the reply to set-time): colmi-ring-firmware doc 02 section 5.1 (R09, the
# first-contact capture) and doc 19 section 5.6 (R12 and R09).
CAPS_R09 = bytes.fromhex("01010000020000000001002000003055")
CAPS_R12 = bytes.fromhex("01000000020000000001002001003055")
SIZE_FRAME = pkt(0x2F, 0xF4)
LIVE_STEPS = pkt(0x73, 0x12, 0, 0, 5)  # unsolicited live-activity push

# Raw-stream frames. NOT captured from our rings and NOT in docs section 6 (which has no sample
# frames): the accelerometer and PPG ones are example frames of unrecorded origin, kept because
# they are self-consistent (12-bit |g| = 0.994; PPG max - min = diff). Replace them with frames
# from our own RT09CR2 / R12 once the first raw capture exists.
RAW_ACCEL = bytes.fromhex("a10312030b0d170400000000000000ec")
RAW_PPG = bytes.fromhex("a10229812acd29c1010c01000000003c")
RAW_SPO2 = pkt(0xA1, 0x01, 0x30, 0x39, 0, 5, 0, 7, 0, 9)
RAW_EXTRA = pkt(0xA1, 0x05, 1, 2, 3)

MEASURE_TYPES = {0x03: "spo2", 0x08: "stress", 0x0A: "hrv", 0x0B: "temperature"}

# What every RingSession.connect() writes: the introduction, then one a1 05 (raw stop)
# that clears a raw mode left on by an older version or a crash.
HANDSHAKE = protocol.phone_name_request()
RAW_STOP = protocol.raw_stop()
CONNECT_WRITES = [HANDSHAKE, RAW_STOP]


def hr_packets(day, values, interval=5, count=24):
    ts = int((datetime.datetime(day.year, day.month, day.day) - datetime.datetime(1970, 1, 1)).total_seconds())
    slots = [values.get(i, 0) for i in range(9 + 13 * (count - 2))]
    packets = [pkt(0x15, 0x00, count, interval), pkt(0x15, 0x01, *ts.to_bytes(4, "little"), *slots[:9])]
    for seq in range(2, count):
        start = 9 + 13 * (seq - 2)
        packets.append(pkt(0x15, seq, *slots[start : start + 13]))
    return packets


def half_hour_packets(op, values, day_index=0):
    slots = [values.get(i, 0) for i in range(51)]
    packets = [pkt(op, 0x00, 5, 0x1E), pkt(op, 0x01, day_index, *slots[:12])]
    for seq in (2, 3, 4):
        start = 12 + 13 * (seq - 2)
        packets.append(pkt(op, seq, *slots[start : start + 13]))
    return packets


def activity_packet(day, quarter, index, total, cal, steps, dist):
    return pkt(
        0x43,
        protocol.to_bcd(day.year % 100),
        protocol.to_bcd(day.month),
        protocol.to_bcd(day.day),
        quarter,
        index,
        total,
        *cal.to_bytes(2, "little"),
        *steps.to_bytes(2, "little"),
        *dist.to_bytes(2, "little"),
    )


def spo2_block(days_ago, hours):
    """hours: {hour: (min, max)}. Encoded the way the ring sends it: max first, then min."""
    out = bytes([days_ago])
    for hour in range(24):
        low, high = hours.get(hour, (0, 0))
        out += bytes([high, low])
    return out


def temp_block(days_ago, slots):
    return bytes([days_ago, 0x1E]) + bytes(slots.get(i, 0) for i in range(48))


def sleep_night(days_ago, start_min, end_min, stages):
    body = start_min.to_bytes(2, "little") + end_min.to_bytes(2, "little")
    body += b"".join(bytes(pair) for pair in stages)
    return bytes([days_ago, len(body)]) + body


class FakeRing:
    """Fake BleakClient holding two days of data (today and yesterday).

    Switches: hrv_silent (never answers 39), hr_empty (answers 15 with ff),
    hr_now_silent (ignores a 15 request whose timestamp is not a midnight),
    hr_now_refused (answers such a request with an error reply).
    Attributes that can be set after construction:
      mute     opcodes (16-byte commands) / big-data types the ring ignores;
               "all" = ignore everything except the handshake and set-time
      refuse   opcodes answered with an error reply (opcode | 0x80, ee)
      fail_on  opcode whose write raises, as bleak does once the link is gone
    `settings` is the ring's setting state: kind -> [enabled, minutes].

    Live heart rate (1e stream and 69 01 measurement session): after a start
    the ring pushes one packet every live_interval seconds, live_warmup zeros
    first and then live_bpm(n). Like the real ring it stops by itself after
    live_budget packets unless it gets a continue, which refills the budget.
    live_limit caps the packets of one start (None = no cap), live_error is
    the error byte of 69 packets. mute / refuse work for 0x1e and 0x69 too.
    live_log lists what the ring understood: ("1e", "start"), ("69", "stop") ...

    On-demand measurements (69 03 / 08 / 0a / 0b) use the same slot, timing,
    budget and log (("spo2", "start"), ...). The ring sends measure_script[kind]
    one value byte per packet and then goes quiet: SpO2 50 zeros and then its
    value over and over, HRV 114 zeros and then ONE value. measure_error is the
    error byte, measure_ibi a u16 written little-endian into bytes 6..7.

    Raw stream (a1), modelled on firmware RT09CR2_3.00.03: after "on" (a1 04 04
    or a1 04) sensor_on is True and the ring pushes one SpO2, one PPG and one
    accelerometer frame every raw_interval seconds (and an a1 05 .. frame with
    raw_extra), until a1 05 / a1 02 or raw_limit ticks. a1 02 stops the packets
    but leaves sensor_on True (the bug: LEDs on, no notifications); only a1 05
    clears it. A dropped link clears nothing. It runs next to the live slot, not
    instead of it. raw_ignores_off makes a1 05 and a1 02 do nothing (one R12
    report); raw_ignores_offs ignores only that many; raw_charging answers every
    a1 command with a1 ff. raw_log lists "on", "on-short", "stop", "off".
    """

    def __init__(
        self,
        today: datetime.date,
        *,
        chars=ALL_CHARS,
        hardware=b"RT09CR2_V3.0",
        firmware=b"RT09CR2_3.00.02_260916",
        caps=CAPS_R09,
        name="COLMI Ring 2",
        hrv_silent=False,
        hr_empty=False,
        hr_now_silent=False,
        hr_now_refused=False,
    ):
        self.today = today
        self.services = SimpleNamespace(
            get_characteristic=lambda uuid: SimpleNamespace(uuid=uuid) if uuid in chars else None
        )
        self.hardware = hardware
        self.firmware = firmware
        self.caps = caps
        self.name = name
        self.hrv_silent = hrv_silent
        self.hr_empty = hr_empty
        self.hr_now_silent = hr_now_silent
        self.hr_now_refused = hr_now_refused
        self.mute: set = set()
        self.refuse: set = set()
        self.fail_on = None
        self.settings = {
            "hr": [False, 30],
            "spo2": [False, 0],
            "stress": [False, 0],
            "hrv": [False, 0],
            "temperature": [False, 0],
        }
        self.writes: list[tuple[str, bytes]] = []
        self.notify = {}
        self.disconnected = False
        self.live_interval = 0.02
        self.live_warmup = 2
        self.live_budget = 60
        self.live_limit = None
        self.live_error = 0
        self.live_log: list[tuple[str, str]] = []
        self.on_disconnect = None  # the session's disconnected_callback
        self._live = None  # the running stream: {"method", "budget", "sent"}
        self._live_tasks: list = []
        self.measure_script = {
            "spo2": [0] * 50 + [97] * 20,
            "stress": [0] * 5 + [42] * 20,
            "hrv": [0] * 114 + [46],
            "temperature": [0] * 3 + [154] * 20,  # 35.4 C
        }
        self.measure_error = 0
        self.measure_ibi = 0
        self.raw_interval = 0.005
        self.raw_limit = None
        self.raw_extra = False
        self.raw_ignores_off = False
        self.raw_ignores_offs = 0  # this many a1 05 / a1 02 packets are ignored, then they work
        self.raw_charging = False  # every a1 command is answered with a1 ff and does nothing
        self.sensor_on = False  # the PPG sensor / LEDs of raw mode (a1 04); only a1 05 clears it
        self.raw_log: list[str] = []
        self.raw_frames = lambda n: [RAW_SPO2, RAW_PPG, RAW_ACCEL]
        self._raw = None  # the running raw stream: {"ticks"}

    # -- BleakClient surface --

    def factory(self, address, **kwargs):
        self.address = address
        self.on_disconnect = kwargs.get("disconnected_callback")
        return self

    def drop(self):
        """The link goes away, as when the ring walks out of range."""
        self._live = None
        self._raw = None
        self.fail_on = "all"
        if self.on_disconnect is not None:
            self.on_disconnect(self)

    async def connect(self):
        pass

    async def disconnect(self):
        self.disconnected = True

    async def read_gatt_char(self, uuid):
        return {protocol.CHAR_HW_REV: self.hardware, protocol.CHAR_FW_REV: self.firmware}[uuid]

    async def start_notify(self, uuid, callback):
        self.notify[uuid] = callback

    async def write_gatt_char(self, uuid, data, response=None):
        data = bytes(data)
        if self.fail_on is not None and self.fail_on in ("all", data[0]):
            raise OSError("Not connected")
        self.writes.append((uuid, data))
        bigdata = uuid == protocol.CHAR_WRITE_V2 and data[0] == 0xBC
        key = data[1] if bigdata else data[0]
        if key in self.mute or ("all" in self.mute and (bigdata or key not in (0x04, 0x01))):
            return
        if bigdata:
            for fragment in self.bigdata_reply(data):
                self.push(fragment, V2)
        elif key in self.refuse:
            self.push(pkt(key | 0x80, 0xEE), V1)
        else:
            for reply in self.reply(data):
                self.push(reply, V1)

    def push(self, data, uuid=V1):
        asyncio.get_running_loop().call_soon(
            self.notify[uuid], SimpleNamespace(uuid=uuid), bytearray(data)
        )

    # -- what was sent --

    def sent(self, opcode=None):
        """16-byte commands written, optionally only those with this opcode."""
        return [d for _, d in self.writes if len(d) == 16 and (opcode is None or d[0] == opcode)]

    def sent_bigdata(self):
        return [d for _, d in self.writes if len(d) != 16]

    # -- the script --

    def day(self, days_ago):
        return self.today - datetime.timedelta(days=days_ago)

    def reply(self, p: bytes) -> list[bytes]:
        op = p[0]
        if op == 0x04:
            return [pkt(0x04)]
        if op == 0x01:
            return [SIZE_FRAME, self.caps]
        if op == 0x03:
            return [pkt(0x03, 87, 0)]
        if op == 0x43:
            return self.activity(p[1])
        if op == 0x15:
            return self.heart_rate(int.from_bytes(p[1:5], "little"))
        if op == 0x37:
            return half_hour_packets(0x37, {0: 30, 20: 45, 47: 77})  # 47 = 23:30, still in the future at noon
        if op == 0x39:
            if self.hrv_silent:
                return []
            if p[1] > 1:
                return [pkt(0x39, 0xFF)]
            return half_hour_packets(0x39, {2: 40 + p[1], 10: 55}, day_index=p[1])
        if op == 0x21:
            return [pkt(0x21, 0x01, 0x40, 0x1F, 0x00, 0x2C, 0x01, 0x00, 0x88, 0x13, 0x00, 30, 0, 0xE0, 0x01)]
        if op in (0x16, 0x2C, 0x36, 0x38, 0x3A):
            return self.setting(p)
        if op in (0x1E, 0x69, 0x6A):
            self.live(p)
        if op == 0xA1:
            self.raw(p)
        return []

    # -- raw stream --

    def raw(self, p):
        """Models RT09CR2_3.00.03: a1 04 (04) switches the sensor on (sensor_on) and
        starts the packets; a1 02 stops the packets but leaves the sensor on (it only
        releases what a1 01 / a1 06 registered); a1 05 stops the packets AND switches
        the sensor off. Everything else is ignored. While charging (raw_charging) every
        a1 command is answered with a1 ff and does nothing."""
        action = {
            b"\xa1\x04\x04": "on",
            b"\xa1\x04\x00": "on-short",
            b"\xa1\x05\x00": "stop",
            b"\xa1\x02\x00": "off",
        }.get(bytes(p[:3]))
        if action is None or any(p[3:15]):
            return
        if self.raw_charging:
            self.push(pkt(0xA1, 0xFF), V1)
            return
        self.raw_log.append(action)
        if action in ("off", "stop"):
            if self.raw_ignores_off:
                return
            if self.raw_ignores_offs > 0:
                self.raw_ignores_offs -= 1
                return
            self._raw = None
            if action == "stop":
                self.sensor_on = False
            return
        self.sensor_on = True
        if self._raw is None:
            self._raw = stream = {"ticks": 0}
            self._live_tasks.append(asyncio.get_running_loop().create_task(self._raw_stream(stream)))

    async def _raw_stream(self, stream):
        while True:
            await asyncio.sleep(self.raw_interval)
            if self._raw is not stream:
                return
            if self.raw_limit is not None and stream["ticks"] >= self.raw_limit:
                return
            frames = list(self.raw_frames(stream["ticks"]))
            if self.raw_extra:
                frames.append(RAW_EXTRA)
            stream["ticks"] += 1
            for frame in frames:
                self.notify[V1](SimpleNamespace(uuid=V1), bytearray(frame))

    # -- live heart rate --

    def live(self, p):
        """Only the documented packets do anything; the rest is ignored."""
        body = bytes(p[:4])
        actions = {
            b"\x1e\x01\x00\x00": ("1e", "start"),
            b"\x1e\x03\x00\x00": ("1e", "continue"),
            b"\x1e\x02\x00\x00": ("1e", "stop"),
            b"\x69\x01\x01\x00": ("69", "start"),
            b"\x69\x01\x03\x00": ("69", "continue"),
            b"\x6a\x01\x00\x00": ("69", "stop"),
        }
        for code, kind in MEASURE_TYPES.items():
            actions[bytes([0x69, code, 0x01, 0x00])] = (kind, "start")
            actions[bytes([0x69, code, 0x03, 0x00])] = (kind, "continue")
            actions[bytes([0x6A, code, 0x00, 0x00])] = (kind, "stop")
        action = actions.get(body)
        if action is None or any(p[4:15]):
            return
        self.live_log.append(action)
        method, what = action
        if what == "start":
            # HR stream and measurement share one slot: a start replaces what was running.
            self._live = stream = {"method": method, "budget": self.live_budget, "sent": 0}
            self._live_tasks.append(asyncio.get_running_loop().create_task(self._stream(stream)))
        elif self._live is not None and self._live["method"] == method:
            if what == "continue":
                self._live["budget"] = self.live_budget
            else:
                self._live = None

    def live_bpm(self, n):
        return 0 if n < self.live_warmup else 60 + (n - self.live_warmup) % 40

    async def _stream(self, stream):
        while True:
            await asyncio.sleep(self.live_interval)
            if self._live is not stream or stream["budget"] <= 0:
                return
            if self.live_limit is not None and stream["sent"] >= self.live_limit:
                return
            if stream["method"] in self.measure_script:
                script = self.measure_script[stream["method"]]
                if stream["sent"] >= len(script):
                    return  # the measurement is over: the ring goes quiet
                code = {kind: code for code, kind in MEASURE_TYPES.items()}[stream["method"]]
                packet = pkt(
                    0x69, code, self.measure_error, script[stream["sent"]], 0, 0,
                    *self.measure_ibi.to_bytes(2, "little"),
                )
                stream["sent"] += 1
                stream["budget"] -= 1
                self.notify[V1](SimpleNamespace(uuid=V1), bytearray(packet))
                continue
            bpm = self.live_bpm(stream["sent"])
            stream["sent"] += 1
            stream["budget"] -= 1
            if stream["method"] == "1e":
                packet = pkt(0x1E, bpm)
            else:
                packet = pkt(0x69, 0x01, self.live_error, bpm)
            self.notify[V1](SimpleNamespace(uuid=V1), bytearray(packet))

    def activity(self, days_ago):
        if days_ago > 1:
            return [pkt(0x43, 0xFF)]
        day = self.day(days_ago)
        header = pkt(0x43, 0xF0, 0x02, 0x01)
        first = activity_packet(day, 32, 0, 2, 1200, 500 + days_ago, 350)  # 08:00
        second = activity_packet(day, 36, 1, 2, 800, 300, 210)  # 09:00
        if days_ago == 1:
            return [header, first, LIVE_STEPS, second]  # a push in the middle of the reply
        return [header, first, second]

    def heart_rate(self, ts):
        moment = datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=ts)
        if self.hr_empty:
            return [pkt(0x15, 0xFF)]
        if self.hr_now_silent and moment.time() != datetime.time(0, 0):
            return []
        if self.hr_now_refused and moment.time() != datetime.time(0, 0):
            return [pkt(0x95, 0xEE)]
        days_ago = (self.today - moment.date()).days
        if days_ago == 0:
            # slot 96 = 08:00; slot 280 = 23:20 is stale data in a future slot
            return hr_packets(self.today, {96: 60, 97: 62, 98: 64, 280: 99})
        if days_ago == 1:
            return hr_packets(moment.date(), {0: 50, 1: 51, 2: 52, 287: 70})
        return [pkt(0x15, 0xFF)]

    def setting(self, p):
        op = p[0]
        kind = {0x16: "hr", 0x2C: "spo2", 0x36: "stress", 0x38: "hrv", 0x3A: "temperature"}[op]
        state = self.settings[kind]
        args = p[2:] if kind == "temperature" else p[1:]
        prefix = [op, 0x03] if kind == "temperature" else [op]
        if args[0] == 0x02:  # write
            if kind == "hr":
                state[0], state[1] = args[1] == 0x01, args[2]
            else:
                state[0] = args[1] == 0x01
            return [pkt(*prefix, 0x02, 0x01 if kind == "hr" else args[1])]
        if kind == "hr":
            return [pkt(op, 0x01, 0x01 if state[0] else 0x02, state[1])]
        return [pkt(*prefix, 0x01, 0x01 if state[0] else 0x00)]

    def bigdata_reply(self, request: bytes) -> list[bytes]:
        kind = request[1]
        if kind == 0x2A:
            frame = big(0x2A, spo2_block(1, {2: (94, 98), 3: (95, 99)}) + spo2_block(0, {1: (93, 97)}))
            return [frame[:20], frame[20:60], frame[60:]]  # split over three notifications
        if kind == 0x27:
            # asleep 23:10 yesterday, awake 06:40 today
            stages = [(2, 60), (3, 90), (4, 45), (5, 15), (2, 240)]
            return [big(0x27, b"\x01" + sleep_night(0, 23 * 60 + 10, 6 * 60 + 40, stages))]
        if kind == 0x25:
            return [
                big(0x25, temp_block(2, {})),
                big(0x25, temp_block(1, {0: 150, 47: 163})),
                big(0x25, temp_block(0, {4: 155})),
            ]
        return []
