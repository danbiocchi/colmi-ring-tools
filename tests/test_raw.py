"""Raw sensor stream (a1) and on-demand measurements (69 / 6a for SpO2, stress,
HRV, temperature): protocol shapes and parsers, ble.raw_stream() / ble.measure()
and the `raw` / `measure` commands, against the fake ring."""

import asyncio
import csv
import datetime
import inspect

import pytest

from fakering import CAPS_R12, CONNECT_WRITES, RAW_ACCEL, RAW_EXTRA, RAW_PPG, RAW_SPO2, RAW_STOP, FakeRing, pkt
from colmi_ring_tools import ble, cli, protocol
from colmi_ring_tools.ble import RingError, RingSession
from colmi_ring_tools.capture import CaptureLog, read_capture
from colmi_ring_tools.store import Store

ADDR = "AA:BB:CC:DD:EE:FF"
TODAY = datetime.date(2026, 12, 1)
HANDSHAKE = protocol.phone_name_request()
BATTERY = protocol.battery_request()

ON = protocol.raw_on()
ON_SHORT = protocol.raw_on(short=True)
OFF = protocol.raw_off()  # a1 02: the legacy off, last in the off sequence
STOP = protocol.raw_stop()  # a1 05: the off that really ends a1 04 on RT09CR2_3.00.03
OFF_SEQ = [STOP, STOP, OFF]  # the raw-off sequence
START_1E = protocol.live_hr_start("1e")
CONT_1E = protocol.live_hr_continue("1e")
STOP_1E = protocol.live_hr_stop("1e")
KINDS = protocol.MEASURE_KINDS
TYPE = {"spo2": 0x03, "stress": 0x08, "hrv": 0x0A, "temperature": 0x0B}

# Every 16-byte body the validator gained in this step, and nothing else.
NEW_SHAPES = {"a1 04 04", "a1 04", "a1 05", "a1 02"} | {
    body for t in TYPE.values() for body in (f"69 {t:02x} 01", f"69 {t:02x} 03", f"6a {t:02x} 00 00")
}


def body_packet(text: str) -> bytes:
    return pkt(*bytes.fromhex(text))


# --- protocol: builders ------------------------------------------------------


def test_raw_builders_are_the_documented_packets():
    assert ON == bytes.fromhex("a10404000000000000000000000000a9")  # docs section 6
    assert ON_SHORT == bytes.fromhex("a10400000000000000000000000000a5")
    assert OFF == bytes.fromhex("a10200000000000000000000000000a3")
    assert STOP == bytes.fromhex("a10500000000000000000000000000a6")
    assert ble.raw_off_sequence() == (STOP, STOP, OFF)
    assert protocol.raw_on(False) == ON and protocol.raw_on(short=False) == ON


def test_measure_builders_are_the_documented_packets():
    assert protocol.MEASURE_KINDS == ("spo2", "stress", "hrv", "temperature")
    assert protocol.MEASURE_TYPES == TYPE
    assert protocol.measure_start("spo2") == bytes.fromhex("6903010000000000000000000000006d")  # docs section 5
    assert protocol.measure_start("hrv") == bytes.fromhex("690a0100000000000000000000000074")
    assert protocol.measure_continue("hrv") == bytes.fromhex("690a0300000000000000000000000076")
    assert protocol.measure_start("temperature") == bytes.fromhex("690b0100000000000000000000000075")
    for kind, code in TYPE.items():
        assert protocol.measure_start(kind) == pkt(0x69, code, 0x01)
        assert protocol.measure_continue(kind) == pkt(0x69, code, 0x03)
        assert protocol.measure_stop(kind) == pkt(0x6A, code)
    for build in (protocol.measure_start, protocol.measure_continue, protocol.measure_stop):
        for bad in ("hr", "heart_rate", "bp", "ecg", "blood_sugar", "SPO2", "all", "", None, 3, 0x0A):
            with pytest.raises(ValueError):
                build(bad)


def test_every_builder_output_is_a_new_shape_and_all_new_shapes_have_a_builder():
    built = {ON, ON_SHORT, STOP, OFF}
    for kind in KINDS:
        built |= {protocol.measure_start(kind), protocol.measure_continue(kind), protocol.measure_stop(kind)}
    assert built == {body_packet(body) for body in NEW_SHAPES} and len(built) == 16
    assert all(protocol.is_permitted_v1(packet) and not any(packet[4:15]) for packet in built)


# --- protocol: the accept / reject matrix --------------------------------------


def test_a1_every_sub_byte():
    """a1 <sub> <second>: only 04 04, 04 00, 05 00 and 02 00 pass, over all 256 x 256 pairs."""
    passed = {
        (sub, second)
        for sub in range(256)
        for second in range(256)
        if protocol.is_permitted_v1(pkt(0xA1, sub, second))
    }
    assert passed == {(0x04, 0x04), (0x04, 0x00), (0x05, 0x00), (0x02, 0x00)}
    for sub in (0x00, 0x01, 0x03, 0x06, 0xEE, 0xFF):  # 01 / 03 are notification subtypes, never commands
        assert not protocol.is_permitted_v1(pkt(0xA1, sub))
        with pytest.raises(protocol.UnsafeOpcodeError):
            protocol.make_packet(0xA1, bytes([sub]))
    # a1 05 passes ONLY with every byte after it zero
    for index in range(2, 15):
        for value in (0x01, 0x05, 0xFF):
            args = bytearray(14)
            args[0], args[index - 1] = 0x05, value
            assert not protocol.is_permitted_v1(pkt(0xA1, *args)), (index, value)
            with pytest.raises(protocol.UnsafeOpcodeError):
                protocol.make_packet(0xA1, bytes(args))


def test_69_and_6a_every_type_with_the_listed_action_bytes():
    allowed_types = {0x01, 0x03, 0x08, 0x0A, 0x0B}  # 01 = heart rate, from the live step
    for kind in range(256):
        for action in (0x00, 0x01, 0x02, 0x03, 0x04, 0x25):
            want = kind in allowed_types and action in (0x01, 0x03)
            assert protocol.is_permitted_v1(pkt(0x69, kind, action)) is want, (kind, action)
            # the stop is 6a <type> 00 00: any action byte after the type makes it something else
            assert protocol.is_permitted_v1(pkt(0x6A, kind, action)) is (kind in allowed_types and action == 0)
    # named, so a slip in the set above cannot hide them
    for kind in (0x02, 0x04, 0x05, 0x06, 0x07, 0x09, 0x0C, 0x0D, 0x10, 0x25, 0x7F, 0xFF, 0x00):
        for packet in (pkt(0x69, kind, 0x01), pkt(0x69, kind, 0x03), pkt(0x6A, kind)):
            assert not protocol.is_permitted_v1(packet), packet.hex()
            with pytest.raises(protocol.UnsafeOpcodeError):
                protocol.make_packet(packet[0], packet[1:15])


@pytest.mark.parametrize("body", sorted(NEW_SHAPES))
def test_new_shapes_pass_and_any_changed_byte_is_refused(body):
    good = body_packet(body)
    assert protocol.is_permitted_v1(good) and protocol.is_permitted_v1(bytearray(good))
    assert protocol.make_packet(good[0], good[1:15]) == good
    everything = {body_packet(b) for b in NEW_SHAPES | {"69 01 01", "69 01 03", "6a 01 00 00"}}
    for index in range(1, 15):  # every argument byte, the trailing ones included
        for value in range(256):
            changed = bytearray(good)
            if changed[index] == value:
                continue
            changed[index] = value
            changed[15] = sum(changed[:15]) & 0xFF
            assert protocol.is_permitted_v1(bytes(changed)) is (bytes(changed) in everything), bytes(changed).hex()
    assert not protocol.is_permitted_v1(good[:15] + bytes([(good[15] + 1) & 0xFF]))  # wrong checksum
    assert not protocol.is_permitted_v1(good[:15]) and not protocol.is_permitted_v1(good + b"\x00")


def test_trailing_non_zero_bytes_are_refused():
    for body in sorted(NEW_SHAPES):
        base = bytes.fromhex(body)
        for position in range(len(base), 14):
            tail = bytearray(14 - len(base))
            tail[position - len(base)] = 0x01
            # a1 04 + 04 at the next byte is the long "on" form: the one legal neighbour
            packet = pkt(*base, *tail)
            legal = packet == ON
            assert protocol.is_permitted_v1(packet) is legal, packet.hex()


def test_everything_previously_forbidden_is_still_forbidden():
    for body in (
        "05", "05 04 01", "08", "08 01", "0a", "0a 02", "72", "7f", "7f 01 02", "80", "ff", "ff 66 66",
        "3c", "48", "a0 04 04", "a2 02", "21 a1", "1e 33", "69 01 00", "69 01 25",
    ):  # fmt: skip
        assert not protocol.is_permitted_v1(body_packet(body)), body
    for op in (0x05, 0x08, 0x0A, 0x72, 0x7F, 0x80, 0xFF):
        assert op not in protocol.ALLOWED_OPCODES
        for a in range(256):
            assert not protocol.is_permitted_v1(pkt(op, a))
            assert not protocol.is_permitted_v1(pkt(op, a, 0x04))
    assert not protocol.is_permitted_v2(ON) and not protocol.is_permitted_v2(protocol.measure_start("spo2"))


# --- protocol: parsers -------------------------------------------------------------


def test_parse_raw_accel_both_decodes_on_the_example_frame():
    sample = protocol.parse_raw(bytes.fromhex("a10312030b0d170400000000000000ec"))
    assert sample.kind == "accel" and sample.hex == "a10312030b0d170400000000000000ec"
    f = sample.fields
    assert (f["x12"], f["y12"], f["z12"]) == (372, 291, 189)
    assert (f["gx12"], f["gy12"], f["gz12"]) == (372 / 512, 291 / 512, 189 / 512)
    assert f["mag12"] == pytest.approx(0.994, abs=0.0005)
    # the same six bytes as three signed 16-bit big-endian values, in byte order
    assert (f["x16"], f["y16"], f["z16"]) == (0x1203, 0x0B0D, 0x1704)
    assert f["mag16"] == pytest.approx((0x1203**2 + 0x0B0D**2 + 0x1704**2) ** 0.5)
    assert set(f) == {"x12", "y12", "z12", "gx12", "gy12", "gz12", "mag12", "x16", "y16", "z16", "mag16"}


def test_parse_raw_accel_signs():
    # 12-bit: Y = [2],[3]; Z = [4],[5]; X = [6],[7]; raw = (hi << 4) | (lo & 0x0f), sign bit = bit 11
    f = protocol.parse_raw(pkt(0xA1, 0x03, 0xFF, 0x0F, 0x80, 0x00, 0x7F, 0x0F)).fields
    assert (f["y12"], f["z12"], f["x12"]) == (-1, -2048, 2047)
    assert (f["gy12"], f["gz12"], f["gx12"]) == (-1 / 512, -4.0, 2047 / 512)
    assert (f["x16"], f["y16"], f["z16"]) == (-241, -32768, 0x7F0F)
    # the upper nibble of a low byte is ignored by the 12-bit decode, used by the 16-bit one
    f = protocol.parse_raw(pkt(0xA1, 0x03, 0x00, 0xF1, 0x00, 0x00, 0x00, 0x00)).fields
    assert f["y12"] == 1 and f["x16"] == 0x00F1
    # a ring lying flat: one axis at -1 g
    f = protocol.parse_raw(pkt(0xA1, 0x03, 0x00, 0x00, 0xE0, 0x00, 0x00, 0x00)).fields
    assert (f["x12"], f["y12"], f["z12"]) == (0, 0, -512) and f["mag12"] == 1.0
    assert (f["x16"], f["y16"], f["z16"]) == (0, -8192, 0) and f["mag16"] == 8192.0


def test_parse_raw_ppg_spo2_unknown():
    sample = protocol.parse_raw(bytes.fromhex("a10229812acd29c1010c01000000003c"))
    assert sample.kind == "ppg"
    assert sample.fields == {"raw": 0x2981, "max": 0x2ACD, "min": 0x29C1, "diff": 0x010C}
    sample = protocol.parse_raw(pkt(0xA1, 0x01, 0x30, 0x39, 0xAA, 5, 0xBB, 7, 0xCC, 9))
    assert sample.kind == "spo2" and sample.fields == {"raw": 12345, "b5": 5, "b7": 7, "b9": 9}
    for sub in (0x00, 0x04, 0x05, 0x06, 0xEE, 0xFF):
        sample = protocol.parse_raw(bytearray(pkt(0xA1, sub, 1, 2, 3)))
        assert sample.kind == "unknown" and sample.fields == {"sub": sub}
        assert sample.hex == pkt(0xA1, sub, 1, 2, 3).hex()
    assert protocol.RAW_KINDS == ("spo2", "ppg", "accel", "unknown")
    for other in (pkt(0x1E, 70), pkt(0x69, 0x03, 0, 97), pkt(0x21, 0x01), pkt(0xA0, 0x03), pkt(0x03, 87)):
        assert protocol.parse_raw(other) is None
    for junk in (b"", b"\xa1\x03", bytes(20), None, "a103", [0xA1] * 16):
        assert protocol.parse_raw(junk) is None  # type: ignore[arg-type]


def test_parse_measure():
    m = protocol.parse_measure(pkt(0x69, 0x03, 0, 97, 0x11, 0x22, 0x34, 0x12, 0x55))
    assert m == protocol.Measure("spo2", 0, 97, "1122341255000000000000", 0x1234)
    assert len(m.tail_hex) == 22  # bytes 4..14
    assert m.plausible and m.display == 97.0
    assert protocol.parse_measure(pkt(0x69, 0x0A, 0, 46)) == protocol.Measure("hrv", 0, 46, "00" * 11, 0)
    assert protocol.parse_measure(pkt(0x69, 0x08, 2, 30)).error == 2
    temp = protocol.parse_measure(bytearray(pkt(0x69, 0x0B, 0, 154)))
    assert temp.kind == "temperature" and temp.display == pytest.approx(35.4) and temp.plausible
    zero = protocol.parse_measure(pkt(0x69, 0x0A, 0, 0, 0, 0, 0x20, 0x03))
    assert zero.value == 0 and zero.display is None and not zero.plausible and zero.ibi_ms == 800
    # plausibility: an error flag, a zero and out-of-range values are not results
    assert not protocol.parse_measure(pkt(0x69, 0x03, 1, 97)).plausible
    assert not protocol.parse_measure(pkt(0x69, 0x03, 0, 50)).plausible
    assert not protocol.parse_measure(pkt(0x69, 0x03, 0, 101)).plausible
    assert not protocol.parse_measure(pkt(0x69, 0x08, 0, 101)).plausible
    assert not protocol.parse_measure(pkt(0x69, 0x0A, 0, 255)).plausible
    assert not protocol.parse_measure(pkt(0x69, 0x0B, 0, 3)).plausible  # 20.3 C is not a finger
    assert protocol.parse_measure(pkt(0x69, 0x0B, 0, 50)).plausible  # 25.0 C
    # not measurements of these four kinds
    for other in (
        pkt(0x69, 0x01, 0, 72), pkt(0x69, 0x02, 0, 120), pkt(0x69, 0x07, 0, 1), pkt(0x69, 0x09, 0, 1),
        pkt(0x69, 0x0C, 0, 1), pkt(0xE9, 0xEE), pkt(0x6A, 0x03), pkt(0x1E, 70), pkt(0xA1, 0x03),
    ):  # fmt: skip
        assert protocol.parse_measure(other) is None
    for junk in (b"", b"\x69\x03", bytes(20), None, "6903", [0x69] * 16):
        assert protocol.parse_measure(junk) is None  # type: ignore[arg-type]
    assert protocol.measure_value("temperature", 154) == pytest.approx(35.4)
    assert protocol.measure_value("hrv", 46) == 46.0
    assert [protocol.format_measure_value(k, v) for k, v in (("spo2", 97), ("stress", 42), ("hrv", 46), ("temperature", 154))] == [
        "97 %", "42", "46 ms", "35.4 C",
    ]  # fmt: skip


def test_parse_live_hr_still_only_takes_type_01():
    assert protocol.parse_live_hr(pkt(0x69, 0x01, 0, 72)) == protocol.LiveHr("69", 72, 0)
    for code in (0x03, 0x08, 0x0A, 0x0B, 0x02, 0x07):
        assert protocol.parse_live_hr(pkt(0x69, code, 0, 72)) is None
    assert protocol.parse_live_hr(RAW_ACCEL) is None


def test_describe_raw_and_measurements():
    d = protocol.describe
    assert d(RAW_ACCEL) == "raw accel: 12-bit x=+0.727 y=+0.568 z=+0.369 |g|=0.994; 16-bit 4611 2829 5892"
    assert d(RAW_PPG) == "raw ppg: raw=10625 max=10957 min=10689 diff=268"
    assert d(RAW_SPO2) == "raw spo2: raw=12345 b5=5 b7=7 b9=9"
    assert d(RAW_EXTRA) == "raw stream: unknown subtype 0x05"
    assert d(pkt(0x69, 0x03, 0, 97)) == "spo2 measurement: 97 %"
    assert d(pkt(0x69, 0x08, 0, 42)) == "stress measurement: 42"
    assert d(pkt(0x69, 0x0A, 0, 46)) == "hrv measurement: 46 ms"
    assert d(pkt(0x69, 0x0B, 0, 154)) == "temperature measurement: 35.4 C"
    assert d(pkt(0x69, 0x0A, 0, 0)) == "hrv measurement: still measuring"
    assert d(pkt(0x69, 0x03, 1, 0)) == "spo2 measurement: worn incorrectly"
    assert d(pkt(0x69, 0x07, 0, 1)) == "measurement reply (type 0x07)"
    assert d(pkt(0x69, 0x01, 0, 72)) == "heart-rate measurement: 72 bpm"


# --- ble: plumbing --------------------------------------------------------------


@pytest.fixture
def capture(tmp_path):
    with CaptureLog(tmp_path, "raw") as log:
        yield log


def fake(**attrs) -> FakeRing:
    ring = FakeRing(TODAY)
    ring.live_interval = 0  # measurements reply as fast as the event loop turns
    for name, value in attrs.items():
        setattr(ring, name, value)
    return ring


def connect(ring, capture, body):
    """Connect, run body(session), disconnect."""

    async def go():
        session = RingSession(
            ADDR, capture, client_factory=ring.factory, settle_delay=0, handshake_timeout=0.01, drain_quiet=0
        )
        async with session:
            return await body(session)

    return asyncio.run(go())


def raw(ring, capture, **kw):
    """One raw session with test timings. Returns (result, events seen)."""
    seen = []
    kw.setdefault("seconds", 0.25)
    kw.setdefault("on_sample", seen.append)
    kw.setdefault("off_gap", 0)
    kw.setdefault("off_check", 0)
    return connect(ring, capture, lambda session: ble.raw_stream(session, **kw)), seen


def measured(ring, capture, kind, **kw):
    """One measurement with test timings. Returns (result, samples seen)."""
    seen = []
    kw.setdefault("timeout", 2.0)
    kw.setdefault("on_packet", seen.append)
    kw.setdefault("settle_seconds", 0.1)
    return connect(ring, capture, lambda session: ble.measure(session, kind, **kw)), seen


def writes(ring):
    """Everything written after the connect (handshake, then the a1 05 cleanup)."""
    assert ring.sent()[:2] == CONNECT_WRITES
    return ring.sent()[2:]


def assert_only_permitted(ring):
    assert not ring.sent_bigdata()
    for uuid, data in ring.writes:
        assert uuid == protocol.CHAR_WRITE_V1 and protocol.is_permitted_v1(data)
    for sub in (0x01, 0x03, 0x06):
        assert pkt(0xA1, sub) not in ring.sent()


# --- ble: the raw stream ---------------------------------------------------------


def test_raw_stream_on_samples_off_twice(capture):
    ring = fake(raw_limit=6)
    result, seen = raw(ring, capture)
    assert result.ended == "completed" and not result.short_form and result.error_replies == ()
    assert result.events == tuple(seen) and len(seen) == 18
    assert result.counts == {"spo2": 6, "ppg": 6, "accel": 6}
    assert [e.sample.kind for e in seen[:3]] == ["spo2", "ppg", "accel"]
    assert seen[2].sample == protocol.parse_raw(RAW_ACCEL) and seen[1].sample.fields["raw"] == 0x2981
    assert all(a.t <= b.t for a, b in zip(seen, seen[1:]))
    assert all(e.elapsed == pytest.approx(e.t - result.started) and 0 <= e.elapsed < 5 for e in seen)
    assert set(result.rates) == {"spo2", "ppg", "accel"} and all(rate > 0 for rate in result.rates.values())
    assert result.rates == ble.raw_rates(seen) and result.counts == ble.raw_counts(seen)
    assert writes(ring) == [ON, *OFF_SEQ]  # a1 05, a1 05, a1 02
    # the first "stop" is the connect-time a1 05
    assert ring.raw_log == ["stop", "on", "stop", "stop", "off"] and ring._raw is None
    assert not ring.sensor_on  # the sensor and its LEDs are really off
    assert result.still_streaming is None and result.hr == ()
    assert_only_permitted(ring)


def test_packet_rate_is_computed_from_arrival_times():
    assert ble.packet_rate([10.0, 11.0, 12.0, 13.0]) == 1.0  # one a second
    assert ble.packet_rate([0.0, 0.5, 1.0]) == 2.0
    assert ble.packet_rate([]) is None and ble.packet_rate([5.0]) is None and ble.packet_rate([5.0, 5.0]) is None
    events = [
        ble.RawEvent(protocol.parse_raw(frame), t, t)
        for t in (0.0, 1.0, 2.0, 3.0, 4.0)
        for frame in (RAW_PPG, RAW_ACCEL)
    ] + [ble.RawEvent(protocol.parse_raw(RAW_EXTRA), 2.0, 2.0)]
    assert ble.raw_rates(events) == {"ppg": 1.0, "accel": 1.0, "unknown": None}
    assert ble.raw_counts(events) == {"ppg": 5, "accel": 5, "unknown": 1}


def test_raw_stream_short_form(capture):
    ring = fake(raw_limit=2)
    result, seen = raw(ring, capture, short_form=True)
    assert result.short_form and len(seen) == 6
    assert writes(ring) == [ON_SHORT, *OFF_SEQ] and ring.raw_log == ["stop", "on-short", "stop", "stop", "off"]
    assert not ring.sensor_on


def test_raw_stream_reports_unknown_subtypes(capture):
    ring = fake(raw_limit=3, raw_extra=True)
    result, seen = raw(ring, capture)
    assert result.counts == {"spo2": 3, "ppg": 3, "accel": 3, "unknown": 3}
    assert {e.sample.fields["sub"] for e in seen if e.sample.kind == "unknown"} == {0x05}
    assert writes(ring) == [ON, *OFF_SEQ]  # a1 05 .. frames arrive; the only a1 05 sent is the stop


def test_raw_stream_every_packet_is_captured(capture):
    ring = fake(raw_limit=2)
    raw(ring, capture)
    records = list(read_capture(capture.path))
    assert [r["hex"] for r in records if r["dir"] == "tx"] == [p.hex() for p in (HANDSHAKE, RAW_STOP, ON, *OFF_SEQ)]
    assert [r["hex"] for r in records if r["dir"] == "rx" and r["hex"].startswith("a1")] == [
        RAW_SPO2.hex(), RAW_PPG.hex(), RAW_ACCEL.hex()
    ] * 2  # fmt: skip


def test_raw_off_sequence_is_sent_when_the_callback_raises(capture):
    ring = fake()

    def boom(event):
        raise RuntimeError("display failed")

    with pytest.raises(RuntimeError, match="display failed"):
        raw(ring, capture, on_sample=boom, seconds=5)
    assert writes(ring) == [ON, *OFF_SEQ] and ring._raw is None and not ring.sensor_on
    assert_only_permitted(ring)


def test_raw_off_sequence_is_sent_when_the_session_is_cancelled(capture):
    ring = fake()
    seen = []

    async def body(session):
        task = asyncio.ensure_future(
            ble.raw_stream(session, seconds=30, on_sample=seen.append, off_gap=0.01, off_check=0)
        )
        await asyncio.sleep(0.1)
        task.cancel()  # what Ctrl+C does to the running command
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session._raw is None
        return await session.battery()  # the session is usable again: the lock was released

    assert connect(ring, capture, body).percent == 87 and seen
    assert writes(ring) == [ON, *OFF_SEQ, BATTERY] and ring._raw is None and not ring.sensor_on


def _failing(packet_to_fail, times):
    """Wrap session._write so the first `times` writes of one packet fail."""
    failures = []

    def install(session):
        original = session._write

        async def flaky(packet):
            if packet == packet_to_fail and len(failures) < times:
                failures.append(packet)
                raise RingError("Android refused to start the operation")
            await original(packet)

        session._write = flaky

    return install, failures


def test_a_raw_off_that_could_not_be_written_is_tried_once_more(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_RETRY_PAUSE", 0)
    ring = fake(raw_limit=2)
    install, failures = _failing(STOP, 1)

    async def body(session):
        install(session)
        return await ble.raw_stream(session, seconds=0.15, off_gap=0, off_check=0)

    result = connect(ring, capture, body)
    assert result.ended == "completed" and len(failures) == 1
    assert writes(ring) == [ON, *OFF_SEQ]  # first a1 05: failed, retried; the rest: written
    assert not ring.sensor_on


def test_a_raw_off_is_not_retried_for_ever(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_RETRY_PAUSE", 0)
    ring = fake(raw_limit=2)
    install, failures = _failing(STOP, 99)

    async def body(session):
        install(session)
        return await ble.raw_stream(session, seconds=0.15, off_gap=0, off_check=0)

    assert connect(ring, capture, body).ended == "completed"
    assert len(failures) == 4 and writes(ring) == [ON, OFF]  # two a1 05, each tried twice; never raises


def test_raw_off_is_sent_when_the_on_write_fails(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_RETRY_PAUSE", 0)
    ring = fake()
    install, failures = _failing(ON, 99)

    async def body(session):
        install(session)
        with pytest.raises(RingError, match="refused to start"):
            await ble.raw_stream(session, seconds=0.2, off_gap=0, off_check=0)

    connect(ring, capture, body)
    assert writes(ring) == OFF_SEQ  # the on may have reached the ring all the same


def test_raw_stream_disconnect_ends_early_and_sends_nothing_more(capture):
    ring = fake()

    async def body(session):
        loop = asyncio.get_running_loop()
        loop.call_later(0.1, ring.drop)
        started = loop.time()
        result = await ble.raw_stream(session, seconds=30)
        assert loop.time() - started < 5
        return result

    result = connect(ring, capture, body)
    assert result.ended == "disconnected" and result.events and result.still_streaming is None
    assert writes(ring) == [ON]  # nobody to send the off to


def test_raw_stream_no_data_and_refused(capture):
    ring = fake()
    ring.mute = {0xA1}
    result, seen = raw(ring, capture, first_timeout=0.05, seconds=5)
    assert result.ended == "no data" and seen == [] and result.counts == {} and result.rates == {}
    assert writes(ring) == [ON, *OFF_SEQ]

    ring = fake()
    ring.refuse = {0xA1}  # answers a1 ee
    result, seen = raw(ring, capture, seconds=5)
    assert result.ended == "refused" and seen == []
    assert result.error_replies == (pkt(0xA1, 0xEE).hex(),)
    assert writes(ring) == [ON, *OFF_SEQ]


def test_raw_stream_notices_a_ring_that_ignores_the_off(capture):
    ring = fake(raw_ignores_off=True)
    result, _ = raw(ring, capture, seconds=0.1, off_settle=0.02, off_check=0.3)
    assert result.still_streaming is True and result.ended == "completed" and result.off_resent
    assert writes(ring) == [ON, *OFF_SEQ, *OFF_SEQ]  # the whole sequence once more, then no more

    ring = fake()
    result, seen = raw(ring, capture, seconds=0.1, off_settle=0.02, off_check=0.1)
    assert result.still_streaming is False
    assert result.events == tuple(seen)  # nothing after the off is counted


def test_raw_packets_outside_a_session_are_just_unsolicited(capture):
    ring = fake()

    async def body(session):
        ring.push(RAW_ACCEL)
        await asyncio.sleep(0.01)
        return list(session.unsolicited)

    assert RAW_ACCEL in connect(ring, capture, body) and writes(ring) == []


def test_raw_stream_bad_arguments_send_nothing(capture):
    for seconds in (0, -1):
        ring = fake()
        with pytest.raises(ValueError):
            raw(ring, capture, seconds=seconds)
        assert writes(ring) == []


# --- ble: raw + live heart rate (the experiment flag) ----------------------------


def test_with_hr_runs_both_and_stops_both(capture):
    ring = fake(raw_limit=5, live_limit=8, live_interval=0.005)
    beats = []
    result, seen = raw(ring, capture, with_hr=True, on_hr=beats.append)
    assert result.ended == "completed"
    assert result.counts == {"spo2": 5, "ppg": 5, "accel": 5} and len(seen) == 15
    assert result.hr == tuple(beats) and len(beats) == 8
    assert [s.hr for s in beats] == [protocol.LiveHr("1e", ring.live_bpm(n), None) for n in range(8)]
    assert result.hr_rate is not None and result.hr_rate > 0
    # heart rate is started first, then raw; raw is switched off (twice) first, then heart rate
    assert writes(ring) == [START_1E, ON, *OFF_SEQ, STOP_1E]
    assert ring.live_log == [("1e", "start"), ("1e", "stop")] and ring._live is None and ring._raw is None
    assert not ring.sensor_on
    assert_only_permitted(ring)


def test_with_hr_sends_the_keepalive(capture):
    ring = fake(raw_limit=2)  # live_interval 0: 60 packets per start / continue
    result, _ = raw(ring, capture, with_hr=True, keepalive_packets=30, seconds=0.3)
    sent = writes(ring)
    assert sent[:2] == [START_1E, ON] and sent[-4:] == [*OFF_SEQ, STOP_1E]
    assert sent.count(CONT_1E) >= 2 and set(sent[2:-4]) == {CONT_1E}
    assert len(result.hr) > 60
    assert_only_permitted(ring)


def test_with_hr_reports_when_heart_rate_does_not_run(capture):
    ring = fake(raw_limit=3)
    ring.refuse = {0x1E}
    result, seen = raw(ring, capture, with_hr=True)
    assert result.hr == () and result.hr_rate is None and len(seen) == 9
    assert result.hr_error_replies and result.hr_error_replies[0] == pkt(0x9E, 0xEE).hex()
    assert writes(ring) == [START_1E, ON, *OFF_SEQ, STOP_1E]


def test_with_hr_stops_both_when_the_callback_raises(capture):
    ring = fake(live_interval=0.005)

    def boom(event):
        raise RuntimeError("display failed")

    with pytest.raises(RuntimeError):
        raw(ring, capture, with_hr=True, on_sample=boom, seconds=5)
    assert writes(ring) == [START_1E, ON, *OFF_SEQ, STOP_1E]
    assert ring._live is None and ring._raw is None and not ring.sensor_on


def test_without_the_flag_heart_rate_is_never_started(capture):
    ring = fake(raw_limit=2)
    raw(ring, capture)
    assert not ring.sent(0x1E) and not ring.sent(0x69) and not ring.sent(0x6A)


# --- ble: measurements --------------------------------------------------------------


def test_spo2_sends_fifty_zero_frames_then_a_value_held_for_three_packets(capture):
    ring = fake()
    result, seen = measured(ring, capture, "spo2")
    assert result.kind == "spo2" and result.ended == "value" and result.confirmed and result.final
    assert (result.value, result.raw) == (97.0, 97)
    assert [s.measure.value for s in seen] == [0] * 50 + [97] * 3  # it stops at the third
    assert result.zero_frames == 50 and result.samples == tuple(seen)
    assert result.first_value_s == seen[50].elapsed and result.ibi_values == ()
    assert all(s.measure.tail_hex == "00" * 11 for s in seen)
    start, cont, stop = (f("spo2") for f in (protocol.measure_start, protocol.measure_continue, protocol.measure_stop))
    sent = writes(ring)
    assert sent[0] == start and sent[-1] == stop and set(sent[1:-1]) == {cont}
    assert sent.count(cont) == 5  # after packets 10, 20, 30, 40 and 50
    assert ring.live_log[0] == ("spo2", "start") and ring.live_log[-1] == ("spo2", "stop")
    assert ring._live is None
    assert_only_permitted(ring)


def test_stress_and_temperature(capture):
    ring = fake()
    result, seen = measured(ring, capture, "stress")
    assert result.ended == "value" and (result.value, result.raw) == (42.0, 42) and len(seen) == 8
    assert writes(ring) == [protocol.measure_start("stress"), protocol.measure_stop("stress")]

    ring = fake()
    result, seen = measured(ring, capture, "temperature")
    assert result.ended == "value" and result.raw == 154 and result.value == pytest.approx(35.4)
    assert [s.measure.value for s in seen] == [0, 0, 0, 154, 154, 154]
    assert writes(ring) == [protocol.measure_start("temperature"), protocol.measure_stop("temperature")]
    assert_only_permitted(ring)


def test_hrv_long_zero_run_then_one_value_then_silence(capture):
    """What an R09 was seen to do: 114 zero frames, ONE value, then nothing."""
    ring = fake()
    result, seen = measured(ring, capture, "hrv")
    assert [s.measure.value for s in seen] == [0] * 114 + [46]
    assert result.ended == "single value" and result.final and not result.confirmed
    assert (result.value, result.raw) == (46.0, 46) and result.zero_frames == 114
    sent = writes(ring)
    cont = protocol.measure_continue("hrv")
    assert sent[0] == protocol.measure_start("hrv") and sent[-1] == protocol.measure_stop("hrv")
    # the ring stops after 60 packets without a continue: the keep-alive is what got it to 115
    assert sent.count(cont) == 11 and set(sent[1:-1]) == {cont}
    assert_only_permitted(ring)


def test_hrv_bytes_6_and_7_are_kept(capture):
    ring = fake(measure_ibi=812)
    ring.measure_script["hrv"] = [0, 0, 46, 46, 46]
    result, seen = measured(ring, capture, "hrv")
    assert result.ended == "value" and result.ibi_values == (812,) * 5
    assert all(s.measure.ibi_ms == 812 and s.measure.tail_hex == "00002c03" + "00" * 7 for s in seen)


def test_measurement_timeout(capture):
    ring = fake(live_interval=0.01)
    ring.measure_script["spo2"] = [0] * 10_000  # never finds a value
    result, seen = measured(ring, capture, "spo2", timeout=0.3, keepalive_packets=10)
    assert result.ended == "timeout" and result.value is None and result.raw is None
    assert not result.final and not result.confirmed and result.first_value_s is None
    assert seen and all(s.measure.value == 0 for s in seen) and result.zero_frames == len(seen)
    assert writes(ring)[0] == protocol.measure_start("spo2") and writes(ring)[-1] == protocol.measure_stop("spo2")
    assert ring._live is None


def test_a_value_that_never_settles_is_returned_unconfirmed_at_the_timeout(capture):
    ring = fake(live_interval=0.01)
    ring.measure_script["spo2"] = [0, 96, 97, 98] * 500
    result, _ = measured(ring, capture, "spo2", timeout=0.3)
    assert result.ended == "timeout" and result.value in (96.0, 97.0, 98.0)
    assert not result.confirmed and not result.final
    assert writes(ring)[-1] == protocol.measure_stop("spo2")


def test_a_zero_between_two_values_restarts_the_count(capture):
    ring = fake()
    ring.measure_script["stress"] = [0, 40, 40, 0, 40, 40, 40, 40]
    result, seen = measured(ring, capture, "stress")
    assert result.ended == "value" and [s.measure.value for s in seen] == [0, 40, 40, 0, 40, 40, 40]


def test_implausible_and_flagged_values_are_not_results(capture):
    ring = fake()
    ring.measure_script["spo2"] = [0, 3, 3, 3, 3, 255, 255, 255]  # not oxygen saturations
    result, seen = measured(ring, capture, "spo2", timeout=0.3)
    assert result.value is None and result.ended == "timeout" and len(seen) == 8

    ring = fake(measure_error=1)  # worn incorrectly
    ring.measure_script["hrv"] = [46] * 6
    result, seen = measured(ring, capture, "hrv", timeout=0.3)
    assert result.value is None and len(seen) == 6 and result.zero_frames == 0


def test_measurement_no_data_and_refused(capture):
    ring = fake()
    ring.mute = {0x69}
    result, seen = measured(ring, capture, "hrv", first_timeout=0.05, timeout=5)
    assert result.ended == "no data" and seen == [] and result.value is None
    assert writes(ring) == [protocol.measure_start("hrv"), protocol.measure_stop("hrv")]

    ring = fake()
    ring.refuse = {0x69}
    result, seen = measured(ring, capture, "temperature", timeout=5)
    assert result.ended == "refused" and result.error_replies == (pkt(0xE9, 0xEE).hex(),)
    assert writes(ring) == [protocol.measure_start("temperature"), protocol.measure_stop("temperature")]


@pytest.mark.parametrize("kind", KINDS)
def test_measurement_stop_is_sent_when_the_callback_raises(capture, kind):
    ring = fake()

    def boom(sample):
        raise RuntimeError("display failed")

    with pytest.raises(RuntimeError, match="display failed"):
        measured(ring, capture, kind, on_packet=boom)
    assert writes(ring) == [protocol.measure_start(kind), protocol.measure_stop(kind)]
    assert ring._live is None and ring.live_log == [(kind, "start"), (kind, "stop")]
    assert_only_permitted(ring)


def test_measurement_stop_is_retried_once(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_RETRY_PAUSE", 0)
    stop = protocol.measure_stop("stress")
    for times, expected_failures, stop_written in ((1, 1, True), (99, 2, False)):
        ring = fake()
        install, failures = _failing(stop, times)

        async def body(session):
            install(session)
            return await ble.measure(session, "stress", timeout=2)

        assert connect(ring, capture, body).ended == "value"
        assert len(failures) == expected_failures
        assert (writes(ring)[-1] == stop) is stop_written


def test_measurement_stop_is_sent_when_cancelled_and_when_a_keepalive_fails(capture):
    ring = fake(live_interval=0.01)
    ring.measure_script["hrv"] = [0] * 10_000

    async def body(session):
        task = asyncio.ensure_future(ble.measure(session, "hrv", timeout=30))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session._live is None
        return await session.battery()

    assert connect(ring, capture, body).percent == 87
    assert writes(ring)[0] == protocol.measure_start("hrv")
    assert writes(ring)[-2:] == [protocol.measure_stop("hrv"), BATTERY]

    ring = fake()
    install, _ = _failing(protocol.measure_continue("spo2"), 99)

    async def body2(session):
        install(session)
        with pytest.raises(RingError, match="refused to start"):
            await ble.measure(session, "spo2", timeout=2)

    connect(ring, capture, body2)
    assert writes(ring) == [protocol.measure_start("spo2"), protocol.measure_stop("spo2")]


def test_measurement_disconnect(capture):
    ring = fake(live_interval=0.01)
    ring.measure_script["spo2"] = [0] * 10_000

    async def body(session):
        asyncio.get_running_loop().call_later(0.1, ring.drop)
        return await ble.measure(session, "spo2", timeout=30)

    result = connect(ring, capture, body)
    assert result.ended == "disconnected" and result.samples and result.value is None
    assert writes(ring)[-1] != protocol.measure_stop("spo2")  # nobody to send it to


def test_measurement_bad_arguments_send_nothing(capture):
    for kind, kw in (("hr", {}), ("bp", {}), ("ecg", {}), ("all", {}), (None, {}), ("spo2", {"timeout": 0}), ("hrv", {"timeout": -5})):
        ring = fake()
        with pytest.raises(ValueError):
            measured(ring, capture, kind, **kw)
        assert writes(ring) == []


def test_default_timeouts():
    assert ble.MEASURE_TIMEOUTS == {"spo2": 90.0, "stress": 90.0, "hrv": 150.0, "temperature": 90.0}
    assert (ble.MEASURE_HOLD, ble.MEASURE_KEEPALIVE_SECONDS, ble.RAW_OFF_GAP, ble.STOP_RETRY_PAUSE) == (3, 10.0, 0.2, 0.2)


# --- ble: one thing at a time ---------------------------------------------------------


def test_nothing_else_runs_while_the_raw_stream_is_on(capture):
    """A measurement, live heart rate and a battery request started during a raw
    stream all wait until both off packets are out, and then run one after the other."""
    ring = fake(raw_limit=4)

    async def body(session):
        stream = asyncio.ensure_future(ble.raw_stream(session, seconds=0.25, off_gap=0, off_check=0))
        await asyncio.sleep(0.05)
        assert session._request_lock.locked()
        measurement = asyncio.ensure_future(ble.measure(session, "stress", timeout=2))
        await asyncio.sleep(0)
        live = asyncio.ensure_future(ble.live_heart_rate(session, seconds=0.2, method="1e"))
        await asyncio.sleep(0)
        battery = asyncio.ensure_future(session.battery())
        return await asyncio.gather(stream, measurement, live, battery)

    stream, measurement, live, battery = connect(ring, capture, body)
    assert not ring.sensor_on  # switched off before the next activity started
    assert stream.counts == {"spo2": 4, "ppg": 4, "accel": 4}
    assert measurement.value == 42.0 and live.method == "1e" and battery.percent == 87
    assert not any(e.sample.kind not in ("spo2", "ppg", "accel") for e in stream.events)
    assert [p for p in writes(ring) if p != CONT_1E] == [
        ON, *OFF_SEQ,
        protocol.measure_start("stress"), protocol.measure_stop("stress"),
        START_1E, STOP_1E,
        BATTERY,
    ]  # fmt: skip


def test_a_raw_stream_waits_for_a_running_measurement_and_for_live_heart_rate(capture):
    ring = fake(raw_limit=2)

    async def body(session):
        measurement = asyncio.ensure_future(ble.measure(session, "temperature", timeout=2))
        await asyncio.sleep(0)
        stream = asyncio.ensure_future(ble.raw_stream(session, seconds=0.1, off_gap=0, off_check=0))
        await asyncio.sleep(0)
        live = asyncio.ensure_future(ble.live_heart_rate(session, seconds=0.1, method="1e"))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(ble.raw_stream(session, seconds=0.1, off_gap=0, off_check=0))
        return await asyncio.gather(measurement, stream, live, second)

    measurement, stream, live, second = connect(ring, capture, body)
    assert measurement.value == pytest.approx(35.4) and stream.events and live.samples and second.events
    assert not stream.hr and not second.hr  # no heart-rate packet leaked into a raw session
    assert [p for p in writes(ring) if p != CONT_1E] == [
        protocol.measure_start("temperature"), protocol.measure_stop("temperature"),
        ON, *OFF_SEQ,
        START_1E, STOP_1E,
        ON, *OFF_SEQ,
    ]  # fmt: skip


def test_a_history_request_waits_for_the_raw_stream(capture):
    from colmi_ring_tools import history

    ring = fake(raw_limit=2)

    async def body(session):
        stream = asyncio.ensure_future(ble.raw_stream(session, seconds=0.1, off_gap=0, off_check=0))
        await asyncio.sleep(0.02)
        collector = history.StressCollector(TODAY)
        done = await session.collect(protocol.stress_history_request(), protocol.OP_STRESS_HISTORY, collector)
        return await stream, done

    stream, done = connect(ring, capture, body)
    assert done and stream.ended == "completed"
    assert writes(ring) == [ON, *OFF_SEQ, protocol.stress_history_request()]
    assert not ring.sensor_on


def test_new_code_adds_no_write_path():
    source = "".join(
        inspect.getsource(f)
        for f in (ble.raw_stream, ble._raw_off, ble._raw_still_streaming, ble.measure, ble._write_stop)
    )
    assert "write_gatt_char" not in source and "_write_bigdata" not in source
    assert inspect.getsource(ble).count("write_gatt_char(") == 2
    # every packet these functions write comes from a protocol builder (or is the stop handed to _write_stop)
    assert source.count("session._write(") == 8
    # a1 05 / a1 02 come from their builders only (via raw_off_sequence)
    assert inspect.getsource(ble.raw_off_sequence).count("protocol.raw_stop()") == 2
    assert source.count("session._write(protocol.") + source.count("session._write(on_packet)") == 6
    assert source.count("session._write(start)") == 1 and source.count("session._write(packet)") == 1
    for forbidden in ("0x25", "bytes.fromhex", "make_packet"):
        assert forbidden not in source


# --- the `raw` command ------------------------------------------------------------------


@pytest.fixture
def ring(monkeypatch):
    monkeypatch.setattr(ble, "SETTLE_DELAY", 0)
    monkeypatch.setattr(ble, "HANDSHAKE_TIMEOUT", 0.01)
    monkeypatch.setattr(ble, "DRAIN_QUIET", 0)
    monkeypatch.setattr(ble, "RAW_OFF_GAP", 0)
    monkeypatch.setattr(ble, "RAW_OFF_SETTLE", 0.02)
    monkeypatch.setattr(ble, "RAW_OFF_CHECK", 0.05)
    monkeypatch.setattr(ble, "STOP_RETRY_PAUSE", 0)
    monkeypatch.setattr(ble, "MEASURE_SETTLE_SECONDS", 0.1)
    monkeypatch.setattr(cli, "MEASURE_GAP", 0)
    ring = fake(raw_limit=4)
    monkeypatch.setattr(ble, "_bleak_client", ring.factory)
    return ring


def run_cli(tmp_path, *argv):
    return cli.main(["--capture-dir", str(tmp_path / "cap"), "--db", str(tmp_path / "r.sqlite"), *argv])


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as handle:
        return list(csv.DictReader(handle))


def test_parse_raw_and_measure():
    parse = cli.build_parser().parse_args
    args = parse(["raw", ADDR])
    assert (args.target, args.seconds, args.short_form, args.csv, args.with_hr) == (ADDR, 30.0, False, None, False)
    args = parse(["raw", "A", "--seconds", "5", "--short-form", "--csv", "x.csv", "--with-hr"])
    assert (args.seconds, args.short_form, args.csv, args.with_hr) == (5.0, True, "x.csv", True)
    for kind in ("spo2", "stress", "hrv", "temperature", "all"):
        args = parse(["measure", ADDR, kind])
        assert (args.target, args.kind, args.timeout, args.store) == (ADDR, kind, None, False)
    args = parse(["measure", "A", "hrv", "--timeout", "200", "--store"])
    assert (args.timeout, args.store) == (200.0, True)
    for bad in (
        ["raw"],
        ["raw", ADDR, "--seconds", "0"],
        ["raw", ADDR, "--seconds", "x"],
        ["raw", ADDR, "--sub", "5"],
        ["raw", ADDR, "a105"],
        ["measure"],
        ["measure", ADDR],
        ["measure", ADDR, "hr"],
        ["measure", ADDR, "bp"],
        ["measure", ADDR, "ecg"],
        ["measure", ADDR, "blood-sugar"],
        ["measure", ADDR, "7"],
        ["measure", ADDR, "0b"],
        ["measure", ADDR, "spo2", "--timeout", "0"],
        ["measure", ADDR, "spo2", "--type", "2"],
    ):
        with pytest.raises(SystemExit):
            parse(bad)


def test_main_raw(tmp_path, capsys, ring):
    path = tmp_path / "out" / "raw.csv"
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "0.2", "--csv", str(path)) == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "Battery before: 87%" in lines[0]
    assert "on = a1 04 04" in out and "ONE sample of each signal per second" in out
    accel = [line for line in lines if " accel " in line and " s  " in line]
    assert len(accel) == 4
    # both decodes and both magnitudes on the accelerometer line, plus the raw hex
    assert accel[0].endswith(
        "accel  12-bit x=+0.727 y=+0.568 z=+0.369 |g|=0.994  16-bit  +4611  +2829  +5892 |v|=7999  " + RAW_ACCEL.hex()
    )
    assert any(line.endswith("ppg    raw=10625 max=10957 min=10689 diff=268  " + RAW_PPG.hex()) for line in lines)
    assert any(line.endswith("spo2   raw=12345 b5=5 b7=7 b9=9  " + RAW_SPO2.hex()) for line in lines)
    assert "Packets / rate:   spo2 4 (" in out and "ppg 4 (" in out and "accel 4 (" in out and " Hz)" in out
    assert "Accel 12-bit:     mean |g| = 0.994 (sd 0.000)" in out
    assert "Accel 16-bit:     mean |v| = 7999 counts (sd 0) = 0.976 g if the scale is 8192 counts/g" in out
    assert "Closer to 1.0 g:  12-bit decode (12-bit is off by 0.006 g, 16-bit by 0.024 g)" in out
    assert "upper nibble of bytes 3/5/7 non-zero in 0 of 4 packets" in out
    assert "PPG raw:          min 10625, max 10625, mean 10625.0" in out
    assert "Off:              the stream stopped after the off sequence a1 05, a1 05, a1 02" in out
    assert "Battery:          87% before, 87% after" in out
    assert f"CSV: {path}" in out and "Capture: " in out and "Heart rate" not in out
    assert ring.sent() == [HANDSHAKE, RAW_STOP, BATTERY, ON, *OFF_SEQ, BATTERY]
    assert not ring.sensor_on
    assert not (tmp_path / "r.sqlite").exists()

    rows = read_csv(path)
    assert list(rows[0]) == list(cli.RAW_CSV_COLUMNS)
    assert list(rows[0])[:4] == ["t_utc", "elapsed_s", "kind", "hex"]
    assert [r["kind"] for r in rows] == ["spo2", "ppg", "accel"] * 4
    row = rows[2]
    assert row["hex"] == RAW_ACCEL.hex()
    assert (row["x12"], row["y12"], row["z12"]) == ("372", "291", "189")
    assert (row["x16"], row["y16"], row["z16"]) == ("4611", "2829", "5892")
    assert float(row["gx12"]) == pytest.approx(372 / 512, abs=1e-6)
    assert float(row["mag12"]) == pytest.approx(0.993574, abs=1e-6)
    assert float(row["mag16"]) == pytest.approx(7998.764, abs=1e-3)
    assert row["raw"] == "" and row["bpm"] == ""
    assert (rows[1]["raw"], rows[1]["max"], rows[1]["min"], rows[1]["diff"]) == ("10625", "10957", "10689", "268")
    assert (rows[0]["raw"], rows[0]["b5"], rows[0]["b7"], rows[0]["b9"]) == ("12345", "5", "7", "9")
    assert rows[1]["x12"] == "" and float(row["elapsed_s"]) >= 0
    stamp = datetime.datetime.fromisoformat(row["t_utc"])
    assert stamp.utcoffset() == datetime.timedelta(0)
    assert abs((datetime.datetime.now(datetime.timezone.utc) - stamp).total_seconds()) < 60


def test_main_raw_default_csv_path_and_short_form(tmp_path, capsys, ring, monkeypatch):
    monkeypatch.setenv("COLMI_RING_TOOLS_DATA", str(tmp_path / "data"))
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "0.1", "--short-form") == 0
    out = capsys.readouterr().out
    (path,) = (tmp_path / "data" / "raw").glob("raw-*.csv")
    assert len(path.stem) == len("raw-20261201-185500") and f"CSV: {path}" in out
    assert "on = a1 04)" in out
    assert len(read_csv(path)) == 12
    assert ring.sent() == [HANDSHAKE, RAW_STOP, BATTERY, ON_SHORT, *OFF_SEQ, BATTERY]
    fixed = cli.default_raw_csv_path(datetime.datetime(2026, 12, 1, 18, 55, 0))
    assert fixed == tmp_path / "data" / "raw" / "raw-20261201-185500.csv"


def test_main_raw_with_hr(tmp_path, capsys, ring):
    ring.live_interval, ring.live_limit = 0.005, 6
    path = tmp_path / "raw.csv"
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "0.25", "--csv", str(path), "--with-hr") == 0
    out = capsys.readouterr().out
    assert "EXPERIMENT" in out
    assert "Heart rate (1e):  6 packets (" in out and "/s), 4 with a value" in out
    assert "Raw, all kinds:   12 packets (" in out
    assert "Experiment:       both streams ran together" in out
    assert ring.sent() == [HANDSHAKE, RAW_STOP, BATTERY, START_1E, ON, *OFF_SEQ, STOP_1E, BATTERY]
    rows = read_csv(path)
    hr = [r for r in rows if r["kind"] == "hr"]
    assert [r["bpm"] for r in hr] == ["0", "0", "60", "61", "62", "63"] and len(rows) == 18
    assert all(r["hex"] == "" and r["x12"] == "" for r in hr)


def test_main_raw_with_hr_reports_a_ring_that_does_not_run_both(tmp_path, capsys, ring):
    ring.mute = {0x1E}
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "0.1", "--csv", str(tmp_path / "x.csv"), "--with-hr") == 0
    out = capsys.readouterr().out
    assert "Heart rate (1e):  0 packets (n/a), 0 with a value" in out
    assert "raw data arrived, heart rate did NOT while raw mode was on" in out


def test_main_raw_without_data_fails_plainly(tmp_path, capsys, ring, monkeypatch):
    monkeypatch.setattr(ble, "RAW_FIRST_TIMEOUT", 0.05)
    ring.mute = {0xA1}
    path = tmp_path / "x.csv"
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "5", "--csv", str(path)) == 1
    out = capsys.readouterr().out
    assert "no raw packets arrived" in out and "The ring sent no raw packet after raw-on." in out
    assert "No raw packet arrived." in out and "--short-form" in out
    assert read_csv(path) == [] and path.read_text(encoding="utf-8").startswith("t_utc,elapsed_s,kind,hex,")
    assert ring.sent() == [HANDSHAKE, RAW_STOP, BATTERY, ON, *OFF_SEQ, BATTERY]


def test_main_raw_warns_when_the_ring_keeps_streaming(tmp_path, capsys, ring):
    ring.raw_ignores_off = True
    ring.raw_limit = None
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "0.1", "--csv", str(tmp_path / "x.csv")) == 0
    out = capsys.readouterr().out
    assert "WARNING: raw packets kept arriving after the off sequence" in out
    assert "put it on the charger for a few seconds" in out
    assert "disconnect" not in out.lower()  # a disconnect does NOT end raw mode; never claim it does
    assert all(p[0] != 0xA1 or p in (ON, STOP, OFF) for p in ring.sent())
    assert ring.sent()[-8:-1] == [ON, *OFF_SEQ, *OFF_SEQ]  # the sequence went out a second time


def test_main_raw_switches_off_and_keeps_the_csv_when_printing_fails(tmp_path, capsys, ring, monkeypatch):
    real = cli.format_raw_line
    shown = []

    def breaks_at_the_fifth(event):
        shown.append(event)
        if len(shown) == 5:
            raise OSError("console gone")
        return real(event)

    monkeypatch.setattr(cli, "format_raw_line", breaks_at_the_fifth)
    path = tmp_path / "x.csv"
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "5", "--csv", str(path)) == 1
    captured = capsys.readouterr()
    assert "console gone" in captured.err and "Ended before the time was up." in captured.out
    assert f"CSV: {path}" in captured.out
    assert ring.sent()[-3:] == OFF_SEQ and ring._raw is None and not ring.sensor_on
    assert len(read_csv(path)) == 5  # rows are written (and flushed) before they are printed


def test_raw_summary_tells_true_16_bit_data_apart():
    """A made-up 16-bit accelerometer at 16384 counts/g: the 12-bit decode is far from 1 g
    and the low bytes use their upper nibble."""

    def event(n, frame):
        return ble.RawEvent(protocol.parse_raw(frame), float(n), float(n))

    frames = [pkt(0xA1, 0x03, 0x01, 0x37 + n, 0xFF, 0xC5, 0x3F, 0xF2) for n in range(5)]  # ~(311, -59, 16370)
    summary = cli.accel_summary([protocol.parse_raw(f) for f in frames])
    assert summary["count"] == 5 and summary["high_nibble"] == 5
    assert summary["scale16"] == 16384 and summary["g16"] == pytest.approx(1.0, abs=0.01)
    assert summary["closer"] == "16-bit" and abs(summary["mean12"] - 1) > 0.5
    text = cli.format_raw_summary([event(n, f) for n, f in enumerate(frames)])
    assert "accel 5 (1.00 Hz)" in text and "Closer to 1.0 g:  16-bit decode" in text
    assert "non-zero in 5 of 5 packets" in text
    assert cli.accel_summary([protocol.parse_raw(RAW_PPG)]) is None
    empty = cli.format_raw_summary([])
    assert "no raw packets arrived" in empty and "Accel" not in empty
    unknown = cli.format_raw_summary([event(0, RAW_EXTRA), event(1, RAW_EXTRA)])
    assert "unknown 2 (1.00 Hz)" in unknown and "Unknown subtypes: a1 05" in unknown
    assert cli.format_raw_line(event(3, RAW_EXTRA)) == "   3.0 s  a1 05  (unknown subtype)  " + RAW_EXTRA.hex()


# --- the `measure` command ------------------------------------------------------------------


def test_main_measure_spo2(tmp_path, capsys, ring):
    assert run_cli(tmp_path, "measure", ADDR, "spo2") == 0
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if " s  err=" in line]
    assert len(lines) == 53
    assert lines[0].endswith("err=0 value=0   (measuring)  tail " + "00" * 11)
    assert lines[-1].endswith("err=0 value=97  (97 %)  tail " + "00" * 11)
    assert "--- SpO2: measuring for up to 90 s." in out
    assert "SpO2:        97 % (held for 3 packets, first seen after " in out
    assert "53 packets, 50 zero frames)" in out
    assert "bytes 6-7 were 0 in all 53 packets" in out
    assert "Stored" not in out and "Results:" not in out and "Capture: " in out
    sent = ring.sent()
    assert sent[:2] == CONNECT_WRITES and sent[2] == protocol.measure_start("spo2") and sent[-1] == protocol.measure_stop("spo2")
    assert set(sent[3:-1]) == {protocol.measure_continue("spo2")}
    assert not (tmp_path / "r.sqlite").exists()


def test_main_measure_hrv_shows_bytes_6_and_7(tmp_path, capsys, ring):
    ring.measure_ibi = 812
    assert run_cli(tmp_path, "measure", ADDR, "hrv", "--timeout", "5") == 0
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if " s  err=" in line]
    assert len(lines) == 115 and all(line.endswith("tail 00002c03" + "00" * 7 + "  ibi_ms=812") for line in lines)
    assert "--- HRV: measuring for up to 5 s." in out
    assert "HRV:         46 ms (the ring sent it and then went quiet, after " in out
    assert "115 packets, 114 zero frames)" in out
    assert "bytes 6-7 non-zero in 115 of 115 packets (u16 LE 812..812)" in out


def test_main_measure_all_and_store(tmp_path, capsys, ring):
    before = datetime.datetime.now(datetime.timezone.utc)
    assert run_cli(tmp_path, "measure", ADDR, "all", "--store") == 0
    out = capsys.readouterr().out
    assert out.index("--- SpO2") < out.index("--- Stress") < out.index("--- HRV") < out.index("--- Temperature")
    assert "--- HRV: measuring for up to 150 s." in out and "--- Temperature: measuring for up to 90 s." in out
    results = out[out.index("Results:") :]
    for expected in ("SpO2:        97 %", "Stress:      42 ", "HRV:         46 ms", "Temperature: 35.4 C"):
        assert expected in results
    assert "Stored 4 values (spo2_spot=97, stress_spot=42, hrv_spot=46, skin_temp_spot_c=35.4)." in out
    # each measurement is started and stopped before the next one begins
    order = [p for p in ring.sent() if p[0] in (0x69, 0x6A) and p[2] != 0x03]
    assert order == [f(k) for k in KINDS for f in (protocol.measure_start, protocol.measure_stop)]
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        assert device["address"] == ADDR and device["hardware"] == "RT09CR2_V3.0"
        rows = {r["metric"]: r for r in store.samples(device["id"])}
        assert store.daily_summary(device["id"], datetime.date.today())["spo2_min"] is None  # kept apart from history
    assert {m: r["value"] for m, r in rows.items()} == {
        "spo2_spot": 97.0, "stress_spot": 42.0, "hrv_spot": 46.0, "skin_temp_spot_c": pytest.approx(35.4),
    }  # fmt: skip
    from colmi_ring_tools.store import parse_utc

    after = datetime.datetime.now(datetime.timezone.utc)
    assert all(r["duration_s"] == 1 and before <= parse_utc(r["start_utc"]) <= after for r in rows.values())
    assert cli.MEASURE_METRICS == {
        "spo2": "spo2_spot", "stress": "stress_spot", "hrv": "hrv_spot", "temperature": "skin_temp_spot_c",
    }  # fmt: skip


def test_main_measure_waits_between_the_kinds_of_all(tmp_path, capsys, ring, monkeypatch):
    assert "MEASURE_GAP = 2.0" in inspect.getsource(cli)  # the real gap; the fixture sets it to 0
    monkeypatch.setattr(cli, "MEASURE_GAP", 0.2)
    started = datetime.datetime.now()
    assert run_cli(tmp_path, "measure", ADDR, "all") == 0
    assert (datetime.datetime.now() - started).total_seconds() >= 0.6  # three gaps for four measurements


def test_main_measure_timeout_stores_nothing(tmp_path, capsys, ring):
    ring.live_interval = 0.01
    ring.measure_script["stress"] = [0] * 10_000
    assert run_cli(tmp_path, "measure", ADDR, "stress", "--timeout", "0.3", "--store") == 1
    out = capsys.readouterr().out
    assert "Stress:      no value (timed out; " in out and "Stored 0 values (nothing)." in out
    assert ring.sent()[-1] == protocol.measure_stop("stress")
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        assert store.samples(device["id"]) == []


def test_main_measure_unconfirmed_value_is_shown_but_not_stored(tmp_path, capsys, ring):
    ring.live_interval = 0.01
    ring.measure_script["spo2"] = [0, 96, 97, 98] * 500
    assert run_cli(tmp_path, "measure", ADDR, "spo2", "--timeout", "0.3", "--store") == 1
    out = capsys.readouterr().out
    assert "NOT CONFIRMED (timed out before it was held for 3 packets" in out
    assert "Stored 0 values (nothing)." in out and "Not stored (never held for 3 packets): spo2" in out


def test_main_measure_shows_error_flags_and_refusals(tmp_path, capsys, ring):
    ring.measure_error = 1
    ring.measure_script["hrv"] = [0, 0, 46]
    assert run_cli(tmp_path, "measure", ADDR, "hrv", "--timeout", "0.3") == 1
    out = capsys.readouterr().out
    assert "err=1 value=0   (measuring)" in out and "[worn incorrectly]" in out
    assert "HRV:         no value (timed out; 3 packets, 0 zero frames, 3 with an error flag)" in out

    ring.refuse = {0x69}
    assert run_cli(tmp_path, "measure", ADDR, "stress") == 1
    assert "Stress:      refused by the ring (" + pkt(0xE9, 0xEE).hex() + ")" in capsys.readouterr().out


def test_main_measure_temperature_is_not_sent_to_an_r12(tmp_path, capsys, ring):
    ring.hardware, ring.firmware, ring.caps, ring.name = b"RT11CR_V1.0", b"RT11CR_1.00.08_250514", CAPS_R12, "COLMI R12_2C01"
    assert run_cli(tmp_path, "measure", ADDR, "temperature") == 1
    assert "only known on the R09" in capsys.readouterr().err
    assert ring.sent() == CONNECT_WRITES

    assert run_cli(tmp_path, "measure", ADDR, "all") == 0
    out = capsys.readouterr().out
    assert "Temperature left out" in out and "--- Temperature" not in out
    assert not any(p[1] == 0x0B for p in ring.sent(0x69) + ring.sent(0x6A))
    assert [p for p in ring.sent(0x69) if p[2] == 0x01] == [protocol.measure_start(k) for k in ("spo2", "stress", "hrv")]


def test_main_measure_stops_the_ring_and_stores_what_it_has_when_printing_fails(tmp_path, capsys, ring, monkeypatch):
    real = cli.format_measure_line
    shown = []

    def breaks_during_stress(sample):
        shown.append(sample)
        if sample.measure.kind == "stress":
            raise OSError("console gone")
        return real(sample)

    monkeypatch.setattr(cli, "format_measure_line", breaks_during_stress)
    assert run_cli(tmp_path, "measure", ADDR, "all", "--store") == 1
    captured = capsys.readouterr()
    assert "console gone" in captured.err and "Stored 1 values (spo2_spot=97)." in captured.out
    assert ring.sent()[-1] == protocol.measure_stop("stress") and ring._live is None
    assert not any(p[1] in (0x0A, 0x0B) for p in ring.sent(0x69))  # the rest was never started


def test_measure_formatting():
    def sample(kind, error, value, elapsed, ibi=0):
        code = TYPE[kind]
        m = protocol.parse_measure(pkt(0x69, code, error, value, 0, 0, *ibi.to_bytes(2, "little")))
        return ble.MeasureSample(m, 100.0 + elapsed, elapsed)

    assert cli.format_measure_line(sample("spo2", 0, 0, 1.04)) == "   1.0 s  err=0 value=0   (measuring)  tail " + "00" * 11
    assert cli.format_measure_line(sample("temperature", 0, 154, 12.5)).startswith("  12.5 s  err=0 value=154 (35.4 C)  tail ")
    assert cli.format_measure_line(sample("hrv", 2, 0, 3.0)).endswith("  [temporary error]")
    assert "(3 %, not plausible, ignored)" in cli.format_measure_line(sample("spo2", 0, 3, 3.0))
    assert cli.format_measure_line(sample("hrv", 0, 0, 40.0, ibi=800)).endswith("  ibi_ms=800")
    gone = ble.MeasureResult("spo2", ended="disconnected", samples=(sample("spo2", 0, 0, 1.0),))
    assert cli.format_measure_result(gone).splitlines()[0] == (
        "SpO2:        no value (the ring disconnected; 1 packets, 1 zero frames)"
    )
    silent = ble.MeasureResult("temperature", ended="no data")
    assert cli.format_measure_result(silent) == "Temperature: no reply at all"


# --- fixes after review ------------------------------------------------------------------


def test_a1_ee_is_described_as_ambiguous_and_never_as_plain_goals():
    reply = pkt(0xA1, 0xEE)
    assert protocol.describe(reply) == "error reply to the raw stream (a1) or to opcode 0x21 (same bytes)"
    assert protocol.describe(pkt(0xE9, 0xEE)) == "error reply to opcode 0x69"
    assert protocol.describe(pkt(0x9E, 0xEE)) == "error reply to opcode 0x1e"
    # the raw stream takes it as its own refusal (tested above); a pending goals read may too
    assert protocol.is_error_reply(reply) and ble._is_raw(reply) and not ble._is_live(reply)


def traced(ring, capture, kind, **kw):
    """One measurement; returns (result, [("tx" | "rx", packet), ...])."""
    trace = []

    async def body(session):
        session.on_raw = lambda direction, _uuid, data: trace.append((direction, data))
        return await ble.measure(session, kind, **kw)

    return connect(ring, capture, body), trace


def after_value(trace, value_packet):
    index = max(i for i, item in enumerate(trace) if item == ("rx", value_packet))
    return trace[index + 1 :]


@pytest.mark.parametrize("zeros", [9, 19, 114, 116, 118, 119])
def test_no_keepalive_follows_a_single_value_whatever_its_position(capture, zeros):
    """HRV on an R09: zeros, ONE value, silence. A continue sent after that value could
    restart the measurement, so none is: not by packet count (the value as the 10th
    packet since the last keep-alive) and not by the timer."""
    ring = fake()
    ring.measure_script["hrv"] = [0] * zeros + [46]
    result, trace = traced(ring, capture, "hrv", timeout=5, settle_seconds=0.1, keepalive_packets=10)
    assert result.ended == "single value" and result.final and result.raw == 46
    assert after_value(trace, pkt(0x69, 0x0A, 0, 46)) == [("tx", protocol.measure_stop("hrv"))]
    assert writes(ring).count(protocol.measure_continue("hrv")) == zeros // 10
    assert_only_permitted(ring)


def test_the_keepalive_timer_is_off_during_the_silence_after_a_value(capture):
    ring = fake(live_interval=0.02)
    ring.measure_script["hrv"] = [0, 0, 46]
    result, trace = traced(
        ring, capture, "hrv", timeout=5, settle_seconds=0.3, keepalive_seconds=0.05, keepalive_packets=1000
    )
    assert result.ended == "single value" and result.raw == 46
    assert after_value(trace, pkt(0x69, 0x0A, 0, 46)) == [("tx", protocol.measure_stop("hrv"))]


def test_a_keepalive_due_on_a_value_goes_out_one_packet_later_when_the_ring_keeps_sending(capture):
    """Values that never settle must not starve the ring of keep-alives."""
    ring = fake(live_interval=0.005, live_budget=15)  # stops by itself after 15 packets without a continue
    ring.measure_script["spo2"] = [96, 97] * 500
    result, trace = traced(ring, capture, "spo2", timeout=0.4, settle_seconds=0.2, keepalive_packets=10)
    assert result.ended == "timeout" and not result.final and len(result.samples) > 20
    rx_before_first_continue = 0
    for direction, data in trace:
        if (direction, data) == ("tx", protocol.measure_continue("spo2")):
            break
        rx_before_first_continue += direction == "rx" and data[0] == 0x69
    assert rx_before_first_continue == 11  # due at the 10th (a value), sent after the 11th
    assert writes(ring)[-1] == protocol.measure_stop("spo2")


def _timed(ring, times):
    real_write, real_disconnect = ring.write_gatt_char, ring.disconnect

    async def write(uuid, data, response=None):
        await real_write(uuid, data, response=response)
        times[bytes(data)] = asyncio.get_running_loop().time()

    async def disconnect():
        times["disconnect"] = asyncio.get_running_loop().time()
        await real_disconnect()

    ring.write_gatt_char, ring.disconnect = write, disconnect
    return ring


def test_disconnect_waits_after_a_stop_packet_so_it_is_not_dropped(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_FLUSH_PAUSE", 0.25)
    times = {}
    ring = _timed(fake(), times)
    ring.measure_script["stress"] = [42, 42, 42]
    result, _ = measured(ring, capture, "stress")
    assert result.ended == "value" and ring.disconnected
    assert times["disconnect"] - times[protocol.measure_stop("stress")] >= 0.2

    def boom(event):
        raise OSError("console gone")

    # raw off (Ctrl+C / exception exit, where no battery request follows) and 1e 02 as well
    for with_hr, last in ((False, OFF), (True, STOP_1E)):
        times.clear()
        ring = _timed(fake(), times)
        with pytest.raises(OSError):
            raw(ring, capture, on_sample=boom, with_hr=with_hr)
        assert ring.sent()[-1] == last and ring.disconnected
        assert times["disconnect"] - times[last] >= 0.2


def test_disconnect_does_not_wait_without_a_recent_stop_or_after_the_link_dropped(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_FLUSH_PAUSE", 5)
    started = datetime.datetime.now()
    connect(fake(), capture, lambda session: session.battery())  # no stop packet was written
    ring = fake()
    ring.measure_script["hrv"] = [0] * 10_000

    async def body(session):
        asyncio.get_running_loop().call_later(0.05, ring.drop)
        return await ble.measure(session, "hrv", timeout=5)

    assert connect(ring, capture, body).ended == "disconnected"
    assert (datetime.datetime.now() - started).total_seconds() < 3


def test_the_real_stop_flush_pause():
    assert "STOP_FLUSH_PAUSE = 0.3" in inspect.getsource(ble)  # the conftest fixture sets it to 0


@pytest.mark.parametrize("hardware, name", [(b"", "COLMI Ring 2"), (b"XYZ_V1", None)])
def test_main_measure_temperature_is_only_sent_to_a_ring_identified_as_r09(tmp_path, capsys, ring, hardware, name):
    ring.hardware, ring.name = hardware, name
    what = "not identified as an R09"
    assert run_cli(tmp_path, "measure", ADDR, "temperature") == 1
    err = capsys.readouterr().err
    assert "only known on the R09" in err and what in err
    assert ring.sent() == CONNECT_WRITES

    assert run_cli(tmp_path, "measure", ADDR, "all") == 0
    out = capsys.readouterr().out
    assert "Temperature left out" in out and what in out and "--- Temperature" not in out
    assert not any(p[1] == 0x0B for p in ring.sent(0x69) + ring.sent(0x6A))
    assert [p for p in ring.sent(0x69) if p[2] == 0x01] == [protocol.measure_start(k) for k in ("spo2", "stress", "hrv")]


# --- a1 05: the off that really ends raw mode (RT09CR2_3.00.03) ---------------------------


def test_regression_a1_02_alone_leaves_the_sensor_on(capture):
    """The bug: the old off (a1 02, twice) stops the notifications, so the ring looks
    stopped, but firmware sub-command 2 does not release what a1 04 registered: the PPG
    sensor and its LEDs stay on. Only a1 05 switches them off."""
    ring = fake()

    async def body(session):
        await session._write(ON)
        await asyncio.sleep(0.05)
        for _ in range(2):  # what the old version sent
            await session._write(OFF)
        await asyncio.sleep(0.05)
        quiet_after_old_off = ring._raw is None
        sensor_after_old_off = ring.sensor_on
        await session._write(STOP)
        return quiet_after_old_off, sensor_after_old_off

    quiet, sensor = connect(ring, capture, body)
    assert quiet and sensor  # no packets, LEDs still on: the "silence check" would have been fooled
    assert not ring.sensor_on  # a1 05 did it


def test_a_disconnect_does_not_switch_raw_mode_off_but_the_next_connect_does(capture):
    ring = fake()

    async def stuck(session):  # an old version: raw on, the link drops, nothing more is sent
        await session._write(ON)
        await asyncio.sleep(0.02)
        ring.drop()

    connect(ring, capture, stuck)
    assert ring.sensor_on  # the drop released nothing
    ring.fail_on = None
    ring.writes = []
    connect(ring, capture, lambda session: session.battery())
    assert ring.sent()[:2] == CONNECT_WRITES and not ring.sensor_on  # the connect-time a1 05


def test_the_connect_time_stop_never_fails_the_connect(capture):
    ring = fake()
    ring.fail_on = 0xA1  # the a1 05 write raises

    async def body(session):
        return await session.battery()

    assert connect(ring, capture, body).percent == 87
    assert ring.sent() == [HANDSHAKE, BATTERY]  # the a1 05 failed; nothing else was affected
    capture.close()
    notes = [r.get("note") or "" for r in read_capture(capture.path)]
    assert any(n.startswith("connect cleanup: raw stop (a1 05) not sent") for n in notes)


def test_the_connect_time_stop_comes_before_anything_else(capture):
    ring = fake()
    connect(ring, capture, lambda session: ble.measure(session, "stress", timeout=2))
    assert ring.sent()[:3] == [HANDSHAKE, RAW_STOP, protocol.measure_start("stress")]


def test_a1_ff_is_a_refusal_not_a_sample(capture):
    ring = fake(raw_charging=True)  # the ring answers every a1 command with a1 ff
    result, seen = raw(ring, capture, seconds=5, off_settle=0.02, off_check=0.1)
    assert result.ended == "refused" and seen == [] and result.counts == {}
    assert result.error_replies == (pkt(0xA1, 0xFF).hex(),)
    assert writes(ring) == [ON, *OFF_SEQ]  # the off sequence still goes out
    # the a1 ff replies to the off sequence are not stray raw packets
    assert result.still_streaming is False and not result.off_resent
    assert protocol.is_raw_refusal(pkt(0xA1, 0xFF)) and protocol.is_raw_refusal(pkt(0xA1, 0xEE))
    assert not protocol.is_raw_refusal(RAW_PPG) and not protocol.is_raw_refusal(pkt(0xE9, 0xEE))
    assert protocol.describe(pkt(0xA1, 0xFF)) == "raw stream refused (a1 ff: charging or unknown sub-command)"


def test_a_ring_that_is_not_free_gets_the_off_sequence_once_more(capture):
    # 4: the connect-time a1 05 and the whole first off sequence are ignored; the second works
    ring = fake(raw_ignores_offs=4)
    result, _ = raw(ring, capture, seconds=0.1, off_settle=0.02, off_check=0.1)
    assert result.off_resent and result.still_streaming is False
    assert writes(ring) == [ON, *OFF_SEQ, *OFF_SEQ]
    assert not ring.sensor_on


def test_main_raw_reports_an_off_that_needed_a_second_sequence(tmp_path, capsys, ring):
    ring.raw_limit, ring.raw_ignores_offs = None, 4  # the connect-time a1 05 + the first sequence
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "0.1", "--csv", str(tmp_path / "x.csv")) == 0
    out = capsys.readouterr().out
    assert "the stream stopped after the off sequence a1 05, a1 05, a1 02 (sent a second time)" in out
    assert "WARNING" not in out and not ring.sensor_on


def test_the_sensor_is_off_after_every_raw_session_end(capture, monkeypatch):
    monkeypatch.setattr(ble, "STOP_RETRY_PAUSE", 0)
    # completed (the time ran out)
    ring = fake(raw_limit=3)
    raw(ring, capture)
    assert ring.sent(0xA1)[-3:] == OFF_SEQ and not ring.sensor_on
    # no data: the sensor came on, but no packet arrived
    ring = fake()
    ring.raw_frames = lambda n: []
    result, _ = raw(ring, capture, first_timeout=0.05, seconds=5)
    assert result.ended == "no data" and not ring.sensor_on
    # the on write fails (it may have landed all the same)
    ring = fake()
    install, _ = _failing(ON, 99)

    async def body(session):
        install(session)
        ring.sensor_on = True  # as if the on reached the ring
        with pytest.raises(RingError):
            await ble.raw_stream(session, seconds=0.2, off_gap=0, off_check=0)

    connect(ring, capture, body)
    assert not ring.sensor_on


def test_main_raw_leaves_the_sensor_off_when_interrupted(tmp_path, capsys, ring, monkeypatch):
    """Leaving the screen = the command is stopped (Ctrl+C): the off sequence goes out."""

    def interrupt(event):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "format_raw_line", interrupt)
    assert run_cli(tmp_path, "raw", ADDR, "--seconds", "5", "--csv", str(tmp_path / "x.csv")) == 130
    assert ring.sent()[-3:] == OFF_SEQ and not ring.sensor_on


# --- the `sensors-off` command -------------------------------------------------------------


def test_parse_sensors_off():
    parse = cli.build_parser().parse_args
    assert parse(["sensors-off", ADDR]).target == ADDR
    for bad in (["sensors-off"], ["sensors-off", ADDR, "a105"], ["sensors-off", ADDR, "--hex", "a105"]):
        with pytest.raises(SystemExit):
            parse(bad)


def test_main_sensors_off_on_an_r09(tmp_path, capsys, ring):
    ring.sensor_on = True  # left on by an older version
    assert run_cli(tmp_path, "sensors-off", ADDR) == 0
    out = capsys.readouterr().out
    assert ring.sent() == CONNECT_WRITES + [
        STOP, STOP, OFF, STOP_1E,
        protocol.measure_stop("spo2"), protocol.measure_stop("stress"),
        protocol.measure_stop("hrv"), protocol.measure_stop("temperature"),
    ]  # fmt: skip
    assert not ring.sensor_on and ring.disconnected
    assert "a1 05" in out and "6a 0b 00 00" in out and "charger" in out
    assert_only_permitted(ring)


@pytest.mark.parametrize(
    "hardware, name",
    [(b"RT11CR_V1.0", "COLMI R12_2C01"), (b"", "R09_0605"), (b"XYZ_V1", "COLMI R09")],
)
def test_main_sensors_off_sends_the_temperature_stop_only_to_a_ring_whose_hardware_says_r09(
    tmp_path, capsys, ring, hardware, name
):
    ring.hardware, ring.name = hardware, name
    assert run_cli(tmp_path, "sensors-off", ADDR) == 0
    out = capsys.readouterr().out
    assert protocol.measure_stop("temperature") not in ring.sent()
    assert ring.sent()[2:] == [
        STOP, STOP, OFF, STOP_1E,
        protocol.measure_stop("spo2"), protocol.measure_stop("stress"), protocol.measure_stop("hrv"),
    ]  # fmt: skip
    assert "left out" in out


def test_sensors_off_reports_a_failed_write_and_sends_the_rest(tmp_path, capsys, ring):
    ring.fail_on = 0x1E
    assert run_cli(tmp_path, "sensors-off", ADDR) == 1
    out = capsys.readouterr().out
    assert "1e 02" in out and "NOT sent" in out
    assert protocol.measure_stop("hrv") in ring.sent()  # one failure does not stop the rest
    assert ble.sensors_off_packets("RT09CR2_V3.0")[-1] == protocol.measure_stop("temperature")
    assert protocol.measure_stop("temperature") not in ble.sensors_off_packets(None)
