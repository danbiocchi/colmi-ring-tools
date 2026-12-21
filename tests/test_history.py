"""History decoders, tested against reply packets built by hand from
docs/02-ble-protocol.md section 4 (plus a few real bytes from public captures)."""

import ast
import datetime
import pathlib

import pytest

from colmi_ring_tools import history as h
from colmi_ring_tools import protocol as p

D = datetime.date
DT = datetime.datetime
TODAY = D(2026, 11, 30)


def hx(s: str) -> bytes:
    return bytes.fromhex(s)


def pkt(*head: int) -> bytes:
    """A received 16-byte packet with a valid checksum."""
    body = bytes(head).ljust(15, b"\x00")
    assert len(body) == 15
    return body + bytes([sum(body) & 0xFF])


def big(kind: int, payload: bytes) -> bytes:
    crc = p.crc16_modbus(payload)
    return bytes([0xBC, kind]) + len(payload).to_bytes(2, "little") + crc.to_bytes(2, "little") + payload


def feed_all(collector, packets):
    for packet in packets:
        collector.feed(packet)
    return collector


def by_start(samples, metric=None):
    return {s.start: s.value for s in samples if metric is None or s.metric == metric}


def test_module_is_pure():
    tree = ast.parse(pathlib.Path(h.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0] or "colmi_ring_tools")
    assert imported <= {"__future__", "datetime", "dataclasses", "colmi_ring_tools"}


def test_sample_is_frozen():
    s = h.Sample("hr", DT(2026, 11, 30), 300, 60.0)
    with pytest.raises(Exception):
        s.value = 1.0  # type: ignore[misc]


# --- heart rate ------------------------------------------------------------------


def hr_packets(day: datetime.date, values: dict[int, int], interval: int = 5, count: int = 24):
    """Full reply to a 15 request: header, packet 1 (ts + 9 values), then 13 per packet."""
    ts = int((DT(day.year, day.month, day.day) - DT(1970, 1, 1)).total_seconds())
    slots = [values.get(i, 0) for i in range(9 + 13 * (count - 2))]
    packets = [pkt(0x15, 0x00, count, interval)]
    packets.append(pkt(0x15, 0x01, *ts.to_bytes(4, "little"), *slots[:9]))
    for seq in range(2, count):
        start = 9 + 13 * (seq - 2)
        packets.append(pkt(0x15, seq, *slots[start : start + 13]))
    return packets


def test_hr_full_day():
    day = D(2026, 11, 29)
    values = {0: 61, 8: 58, 9: 57, 21: 55, 22: 70, 150: 88, 287: 64}
    packets = hr_packets(day, values)
    assert len(packets) == 24
    c = h.HrDayCollector(day)
    for packet in packets[:-1]:
        c.feed(packet)
        assert not c.done
    c.feed(packets[-1])
    assert c.done and not c.empty and c.warnings == []
    samples = c.samples()
    assert all(s.metric == "hr" and s.duration_s == 300 for s in samples)
    assert by_start(samples) == {
        DT(2026, 11, 29, 0, 0): 61.0,
        DT(2026, 11, 29, 0, 40): 58.0,  # last value of packet 1
        DT(2026, 11, 29, 0, 45): 57.0,  # first value of packet 2
        DT(2026, 11, 29, 1, 45): 55.0,  # last value of packet 2
        DT(2026, 11, 29, 1, 50): 70.0,  # first value of packet 3
        DT(2026, 11, 29, 12, 30): 88.0,
        DT(2026, 11, 29, 23, 55): 64.0,
    }
    assert [s.start for s in samples] == sorted(s.start for s in samples)


def test_hr_stale_future_slots_dropped():
    now = DT(2026, 11, 30, 10, 2)
    values = {0: 60, 120: 72, 121: 99, 200: 111, 287: 123}  # 120 = 10:00, 121 = 10:05
    c = feed_all(h.HrDayCollector(TODAY, now=now), hr_packets(TODAY, values))
    assert c.done
    assert by_start(c.samples()) == {DT(2026, 11, 30, 0, 0): 60.0, DT(2026, 11, 30, 10, 0): 72.0}
    # without `now` nothing can be dropped
    c = feed_all(h.HrDayCollector(TODAY), hr_packets(TODAY, values))
    assert len(c.samples()) == 5


def test_hr_empty_reply():
    # Gadgetbridge issue 7301: 15 FF 00 ... 14
    packet = hx("15 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 14")
    c = h.HrDayCollector(TODAY)
    assert not c.done and not c.empty
    c.feed(packet)
    assert c.done and c.empty and c.samples() == [] and c.warnings == []


def test_hr_header_interval_is_used():
    # 30-minute setting: 48 slots = packet 1 (9) + 3 packets of 13 -> count 5
    day = D(2026, 11, 28)
    packets = hr_packets(day, {0: 50, 1: 51, 47: 52}, interval=30, count=5)
    c = feed_all(h.HrDayCollector(day), packets)
    assert c.done and c.interval_minutes == 30
    samples = c.samples()
    assert by_start(samples) == {
        DT(2026, 11, 28, 0, 0): 50.0,
        DT(2026, 11, 28, 0, 30): 51.0,
        DT(2026, 11, 28, 23, 30): 52.0,
    }
    assert {s.duration_s for s in samples} == {1800}


def test_hr_values_past_the_end_of_the_day_are_ignored():
    # 24 packets hold 295 values but a day has 288 five-minute slots
    c = feed_all(h.HrDayCollector(TODAY), hr_packets(TODAY, {287: 70, 288: 80, 294: 90}))
    assert by_start(c.samples()) == {DT(2026, 11, 30, 23, 55): 70.0}


def test_hr_without_header_finishes_at_packet_23():
    packets = hr_packets(TODAY, {5: 66})[1:]  # header lost
    c = h.HrDayCollector(TODAY)
    for packet in packets[:-1]:
        c.feed(packet)
    assert not c.done
    c.feed(packets[-1])
    assert c.done and by_start(c.samples()) == {DT(2026, 11, 30, 0, 25): 66.0}


def test_hr_bad_header_falls_back():
    packets = hr_packets(TODAY, {5: 66})
    packets[0] = pkt(0x15, 0x00, 0x01, 7)  # count 1 and a 7-minute interval: nonsense
    c = feed_all(h.HrDayCollector(TODAY), packets)
    assert c.done and c.interval_minutes == 5 and len(c.warnings) == 2
    assert by_start(c.samples()) == {DT(2026, 11, 30, 0, 25): 66.0}


def test_hr_truncated_sequence():
    packets = hr_packets(TODAY, {0: 60, 10: 61, 100: 62})
    c = feed_all(h.HrDayCollector(TODAY), packets[:3])  # header + 2 data packets, then silence
    assert not c.done and not c.empty
    assert by_start(c.samples()) == {DT(2026, 11, 30, 0, 0): 60.0, DT(2026, 11, 30, 0, 50): 61.0}


def test_hr_lost_packet_leaves_a_gap_not_a_shift():
    packets = hr_packets(TODAY, {0: 60, 10: 61, 22: 62, 287: 63})
    del packets[2]  # packet 2 (slots 9..21) lost
    c = feed_all(h.HrDayCollector(TODAY), packets)
    assert c.done
    assert by_start(c.samples()) == {
        DT(2026, 11, 30, 0, 0): 60.0,
        DT(2026, 11, 30, 1, 50): 62.0,
        DT(2026, 11, 30, 23, 55): 63.0,
    }
    assert any("expected packet 2, got 3" in w for w in c.warnings)


def test_hr_defensive_inputs():
    c = h.HrDayCollector(TODAY)
    for junk in (b"", b"\x15\x01", pkt(0x15, 0x01) + b"\x00", pkt(0x37, 0x01), None, "15"):
        c.feed(junk)
    assert len(c.warnings) == 6 and c.samples() == [] and not c.done
    c.feed(pkt(0x15, 99, 1, 2, 3))  # sequence number far past the end
    assert c.samples() == [] and not c.done
    feed_all(c, hr_packets(TODAY, {0: 60}))
    assert c.done
    before = len(c.warnings)
    c.feed(pkt(0x15, 0x05, 9, 9, 9))  # stray packet after the end changes nothing
    assert len(c.warnings) == before + 1 and len(c.samples()) == 1


def test_hr_reply_stamped_with_another_day_is_not_stored():
    # a late packet 1 of the previous request must not be filed under the new day
    packets = hr_packets(D(2026, 11, 20), {0: 60, 30: 70})
    c = feed_all(h.HrDayCollector(TODAY), packets)
    assert c.done and c.rejected and c.samples() == []
    assert any("2026-11-20" in w and "NOT stored" in w for w in c.warnings)


def test_hr_zero_timestamp_is_tolerated():
    packets = hr_packets(TODAY, {0: 60})
    packets[1] = pkt(0x15, 0x01, 0, 0, 0, 0, 60)
    c = feed_all(h.HrDayCollector(TODAY), packets)
    assert not c.rejected and by_start(c.samples()) == {DT(2026, 11, 30, 0, 0): 60.0}
    assert len(c.warnings) == 1 and "no timestamp" in c.warnings[0]


def test_stale_tail_of_an_earlier_reply_is_not_stored():
    # Review finding: packet 20 of the previous day's reply arrives late, then
    # the ring answers "no data" for the day actually asked for.
    c = h.HrDayCollector(D(2026, 11, 29), DT(2026, 11, 30, 12, 0))
    c.feed(pkt(0x15, 20, *[70] * 13))
    c.feed(pkt(0x15, 0xFF))
    assert c.done and c.empty and c.samples() == []
    assert any("before the start of this reply" in w for w in c.warnings)

    # the same for HRV, and when the stale packet slips in after the header
    c = h.HrvDayCollector(1, TODAY)
    c.feed(pkt(0x39, 3, *[55] * 13))
    assert c.samples() == [] and not c.done
    c = h.HrvDayCollector(1, TODAY)
    feed_all(c, [pkt(0x39, 0x00, 5, 0x1E), pkt(0x39, 3, *[55] * 13), pkt(0x39, 0xFF)])
    assert c.done and c.empty and c.samples() == []
    assert any("discarded" in w for w in c.warnings)


def test_hr_today_echo_with_time_of_day_is_not_a_warning():
    ts = int((DT(2026, 11, 30, 16, 27, 56) - DT(1970, 1, 1)).total_seconds())
    c = h.HrDayCollector(TODAY)
    c.feed(pkt(0x15, 0x00, 24, 5))
    c.feed(pkt(0x15, 0x01, *ts.to_bytes(4, "little"), 60))
    assert c.warnings == []


# --- stress and HRV ----------------------------------------------------------------


def half_hour_packets(op: int, values: dict[int, int], day_index: int = 0, header=(5, 0x1E)):
    slots = [values.get(i, 0) for i in range(51)]
    packets = [pkt(op, 0x00, *header)] if header else []
    packets.append(pkt(op, 0x01, day_index, *slots[:12]))
    for seq in (2, 3, 4):
        start = 12 + 13 * (seq - 2)
        packets.append(pkt(op, seq, *slots[start : start + 13]))
    return packets


def test_stress_full_day():
    values = {0: 30, 11: 41, 12: 42, 24: 55, 25: 56, 47: 77}
    packets = half_hour_packets(0x37, values)
    c = h.StressCollector(TODAY)
    for packet in packets[:-1]:
        c.feed(packet)
        assert not c.done
    c.feed(packets[-1])
    assert c.done and not c.empty and c.warnings == []
    samples = c.samples()
    assert all(s.metric == "stress" and s.duration_s == 1800 for s in samples)
    assert by_start(samples) == {
        DT(2026, 11, 30, 0, 0): 30.0,
        DT(2026, 11, 30, 5, 30): 41.0,  # last value of packet 1
        DT(2026, 11, 30, 6, 0): 42.0,  # first value of packet 2
        DT(2026, 11, 30, 12, 0): 55.0,  # last value of packet 2
        DT(2026, 11, 30, 12, 30): 56.0,  # first value of packet 3
        DT(2026, 11, 30, 23, 30): 77.0,
    }


def test_stress_done_at_packet_4_without_header():
    c = feed_all(h.StressCollector(TODAY), half_hour_packets(0x37, {47: 9}, header=None))
    assert c.done and by_start(c.samples()) == {DT(2026, 11, 30, 23, 30): 9.0}


@pytest.mark.parametrize("header", [(4, 0x1E), (4, 1), (5, 5), (0x1E, 0), (3, 0x1E), (0, 0), (255, 60)])
def test_stress_and_hrv_layout_never_depends_on_the_header(header):
    # The spec documents the header bytes for heart rate only. Whatever a
    # stress / HRV header holds: 30-minute slots, done at data packet 4.
    values = {0: 5, 20: 6, 38: 7, 47: 8}
    expected = {
        DT(2026, 11, 30, 0, 0): 5.0,
        DT(2026, 11, 30, 10, 0): 6.0,
        DT(2026, 11, 30, 19, 0): 7.0,
        DT(2026, 11, 30, 23, 30): 8.0,
    }
    for make, op in ((lambda: h.StressCollector(TODAY), 0x37), (lambda: h.HrvDayCollector(0, TODAY), 0x39)):
        packets = half_hour_packets(op, values, header=header)
        c = make()
        for packet in packets[:-1]:
            c.feed(packet)
            assert not c.done
        c.feed(packets[-1])
        assert c.done and c.interval_minutes == 30
        samples = c.samples()
        assert by_start(samples) == expected and {s.duration_s for s in samples} == {1800}
        assert c.header_hex == packets[0].hex()
        odd_interval = header[1] not in (0, 30)
        assert len(c.warnings) == (1 if odd_interval else 0)


def test_stress_future_slots_dropped_and_empty():
    now = DT(2026, 11, 30, 9, 10)
    c = feed_all(h.StressCollector(TODAY, now=now), half_hour_packets(0x37, {18: 40, 19: 50}))
    assert by_start(c.samples()) == {DT(2026, 11, 30, 9, 0): 40.0}
    empty = feed_all(h.StressCollector(TODAY), [pkt(0x37, 0xFF)])
    assert empty.done and empty.empty and empty.samples() == []


def test_hrv_days_ago_and_real_first_packet():
    # RT09 3.10.22 capture (first data packet for day 0): hourly values in
    # half-hour slots. The last byte, 4d, is the packet checksum, not a reading.
    first = hx("39 01 00 32 00 2a 00 32 00 2b 00 2e 00 2c 00 4d")
    assert p.verify_packet(first)
    c = h.HrvDayCollector(0, TODAY)
    feed_all(c, [pkt(0x39, 0x00, 5, 0x1E), first, pkt(0x39, 2), pkt(0x39, 3), pkt(0x39, 4)])
    assert c.done and c.warnings == []
    assert by_start(c.samples()) == {
        DT(2026, 11, 30, 0, 0): 50.0,
        DT(2026, 11, 30, 1, 0): 42.0,
        DT(2026, 11, 30, 2, 0): 50.0,
        DT(2026, 11, 30, 3, 0): 43.0,
        DT(2026, 11, 30, 4, 0): 46.0,
        DT(2026, 11, 30, 5, 0): 44.0,
    }

    c = feed_all(h.HrvDayCollector(2, TODAY), half_hour_packets(0x39, {3: 35, 40: 61}, day_index=2))
    assert c.done and c.warnings == []
    samples = c.samples()
    assert all(s.metric == "hrv" and s.duration_s == 1800 for s in samples)
    assert by_start(samples) == {DT(2026, 11, 28, 1, 30): 35.0, DT(2026, 11, 28, 20, 0): 61.0}


def test_hrv_day_index_mismatch_warns_and_keeps_requested_day():
    c = feed_all(h.HrvDayCollector(1, TODAY), half_hour_packets(0x39, {0: 33}, day_index=4))
    assert by_start(c.samples()) == {DT(2026, 11, 29, 0, 0): 33.0}
    assert len(c.warnings) == 1 and "day index" in c.warnings[0]


def test_hrv_truncated_and_wrong_opcode():
    packets = half_hour_packets(0x39, {0: 33, 20: 44})
    c = feed_all(h.HrvDayCollector(0, TODAY), packets[:2])
    assert not c.done and by_start(c.samples()) == {DT(2026, 11, 30, 0, 0): 33.0}
    c.feed(pkt(0x37, 0x02, 9, 9))  # a stress packet does not belong here
    assert len(c.warnings) == 1 and len(c.samples()) == 1
    c.feed(packets[1])  # packet 1 again: out of order, reported, harmless
    assert any("expected packet 2, got 1" in w for w in c.warnings)


# --- activity ----------------------------------------------------------------------


def activity_packet(day: datetime.date, quarter: int, index: int, total: int, cal: int, steps: int, dist: int):
    return pkt(
        0x43,
        p.to_bcd(day.year % 100),
        p.to_bcd(day.month),
        p.to_bcd(day.day),
        quarter,
        index,
        total,
        *cal.to_bytes(2, "little"),
        *steps.to_bytes(2, "little"),
        *dist.to_bytes(2, "little"),
    )


def test_activity_real_frame_on_the_hour_slots():
    # 43 26 11 10 1C 00 09 BE 00 20 00 1A 00 00 00 A7 (RT09 3.10.22 capture)
    real = hx("43 26 11 10 1c 00 09 be 00 20 00 1a 00 00 00 a7")
    assert p.verify_packet(real)
    day = D(2026, 11, 10)
    packets = [pkt(0x43, 0xF0, 0x09, 0x01), real]
    packets += [activity_packet(day, 32 + 4 * i, i, 9, 100 * i, 10 * i, 7 * i) for i in range(1, 9)]
    c = h.ActivityDayCollector(0, day)
    for packet in packets[:-1]:
        c.feed(packet)
        assert not c.done
    c.feed(packets[-1])
    assert c.done and not c.empty and c.warnings == [] and c.calories_x10 is True
    samples = c.samples()
    # the store is hourly (docs/firmware/03 section 4.2): every slot lasts 3600 s
    assert {s.duration_s for s in samples} == {3600}
    assert by_start(samples, "steps")[DT(2026, 11, 10, 7, 0)] == 32.0
    assert by_start(samples, "calories")[DT(2026, 11, 10, 7, 0)] == 1.9  # raw 190, /100 kcal
    assert by_start(samples, "distance_m")[DT(2026, 11, 10, 7, 0)] == 26.0
    assert by_start(samples, "steps")[DT(2026, 11, 10, 16, 0)] == 80.0
    assert len(samples) == 27


def test_activity_odd_quarter_index_and_no_x10_flag():
    day = TODAY - datetime.timedelta(days=3)
    packets = [
        pkt(0x43, 0xF0, 0x02, 0x00),
        activity_packet(day, 33, 0, 2, 1500, 200, 150),  # Q 33: counted in hour 8
        activity_packet(day, 92, 1, 2, 0, 12, 0),  # 23:00, steps only
    ]
    c = feed_all(h.ActivityDayCollector(3, TODAY), packets)
    assert c.done and c.calories_x10 is False
    assert c.warnings == ["ActivityDayCollector: quarter index 33 is not a multiple of 4; counted in hour 8"]
    assert c.samples() == [
        h.Sample("steps", DT(2026, 11, 27, 8, 0), 3600, 200.0),
        h.Sample("calories", DT(2026, 11, 27, 8, 0), 3600, 1.5),
        h.Sample("distance_m", DT(2026, 11, 27, 8, 0), 3600, 150.0),
        h.Sample("steps", DT(2026, 11, 27, 23, 0), 3600, 12.0),
    ]
    # a header with the flag off: raw / 1000 and a "may have wrapped" warning
    assert c.warnings[-1] == "ActivityDayCollector: header says calories are not stored /10; calories may have wrapped"


def test_activity_duration_does_not_depend_on_which_slots_are_filled():
    # Review finding: a day with only on-the-hour slots used to get 3600 s and
    # flip to 900 s on a later sync, which re-wrote the stored rows.
    early = feed_all(h.ActivityDayCollector(0, TODAY), [activity_packet(TODAY, 0, 0, 1, 0, 5, 0)])
    later = feed_all(
        h.ActivityDayCollector(0, TODAY),
        [activity_packet(TODAY, 0, 0, 2, 0, 5, 0), activity_packet(TODAY, 4, 1, 2, 0, 7, 0)],
    )
    assert early.samples() == [h.Sample("steps", DT(2026, 11, 30, 0, 0), 3600, 5.0)]
    assert later.samples()[0] == early.samples()[0]


def test_activity_empty_day():
    # RT09CR2: empty day 0 is 43 ff 00 01
    c = feed_all(h.ActivityDayCollector(0, TODAY), [pkt(0x43, 0xFF, 0x00, 0x01)])
    assert c.done and c.empty and c.samples() == [] and c.warnings == []


def test_activity_without_header_warns_once():
    # no header at all: calories are / 100, because we always send byte 5 = 1 (spec 05 F3)
    c = feed_all(h.ActivityDayCollector(0, TODAY), [activity_packet(TODAY, 40, 0, 1, 500, 50, 30)])
    assert c.done
    assert by_start(c.samples(), "calories") == {DT(2026, 11, 30, 10, 0): 5.0}
    assert c.calories_x10 is True
    c.samples()
    assert len(c.warnings) == 1 and "no header" in c.warnings[0]


def test_activity_truncated_and_out_of_order():
    packets = [pkt(0x43, 0xF0, 0x03, 0x01)]
    packets += [activity_packet(TODAY, 4 * i, i, 4, 10, 5, 3) for i in range(4)]
    c = feed_all(h.ActivityDayCollector(0, TODAY), packets[:3])
    assert not c.done and len(by_start(c.samples(), "steps")) == 2
    c = feed_all(h.ActivityDayCollector(0, TODAY), [packets[0], packets[1], packets[3], packets[4]])
    assert c.done and len(by_start(c.samples(), "steps")) == 3
    assert any("expected packet index 1, got 2" in w for w in c.warnings)


def test_activity_bad_packets_are_skipped():
    c = h.ActivityDayCollector(0, TODAY)
    c.feed(pkt(0x43, 0xF0, 0x04, 0x01))
    c.feed(pkt(0x43, 0x26, 0x13, 0x30, 4, 0, 4, 1, 0, 1, 0))  # month 13
    c.feed(pkt(0x43, 0x2A, 0x11, 0x30, 4, 1, 4, 1, 0, 1, 0))  # year byte is not BCD
    c.feed(activity_packet(TODAY, 96, 2, 4, 1, 1, 1))  # quarter index past the day
    c.feed(pkt(0x43, 0x26, 0x02, 0x30, 4, 2, 4, 1, 0, 1, 0))  # 30 February
    c.feed(b"\x43\x26")
    c.feed(pkt(0x15, 0x01))
    assert c.samples() == [] and not c.done and len(c.warnings) >= 6
    c.feed(activity_packet(TODAY, 8, 3, 4, 0, 9, 0))
    assert c.done and by_start(c.samples()) == {DT(2026, 11, 30, 2, 0): 9.0}


def test_activity_date_mismatch_keeps_packet_date_and_future_dropped():
    other = D(2026, 11, 25)
    c = feed_all(h.ActivityDayCollector(0, TODAY), [activity_packet(other, 8, 0, 1, 0, 9, 0)])
    assert by_start(c.samples()) == {DT(2026, 11, 25, 2, 0): 9.0}
    assert any("2026-11-25" in w for w in c.warnings)
    now = DT(2026, 11, 30, 9, 0)
    c = h.ActivityDayCollector(0, TODAY, now=now)
    feed_all(c, [activity_packet(TODAY, 32, 0, 2, 0, 9, 0), activity_packet(TODAY, 80, 1, 2, 0, 7, 0)])
    assert by_start(c.samples()) == {DT(2026, 11, 30, 8, 0): 9.0}


def test_activity_zero_total_does_not_hang():
    c = feed_all(h.ActivityDayCollector(0, TODAY), [activity_packet(TODAY, 8, 0, 0, 0, 9, 0)])
    assert c.done and c.warnings


# --- sleep -------------------------------------------------------------------------


def sleep_night(days_ago: int, start_min: int, end_min: int, stages: list[tuple[int, int]]) -> bytes:
    body = start_min.to_bytes(2, "little") + end_min.to_bytes(2, "little")
    body += b"".join(bytes(pair) for pair in stages)
    return bytes([days_ago, len(body)]) + body


def test_sleep_night_crossing_midnight():
    # asleep 23:10 yesterday, awake 06:40 today = 450 minutes
    stages = [(2, 60), (3, 90), (4, 45), (5, 15), (2, 240)]
    frame = big(0x27, b"\x01" + sleep_night(0, 23 * 60 + 10, 6 * 60 + 40, stages))
    warnings: list[str] = []
    sessions = h.decode_sleep(frame, TODAY, warnings)
    assert warnings == []
    assert sessions == [
        h.SleepSession(
            start=DT(2026, 11, 29, 23, 10),
            end=DT(2026, 11, 30, 6, 40),
            stages=[
                h.SleepStage("light", DT(2026, 11, 29, 23, 10), 60),
                h.SleepStage("deep", DT(2026, 11, 30, 0, 10), 90),
                h.SleepStage("rem", DT(2026, 11, 30, 1, 40), 45),
                h.SleepStage("awake", DT(2026, 11, 30, 2, 25), 15),
                h.SleepStage("light", DT(2026, 11, 30, 2, 40), 240),
            ],
        )
    ]


def test_sleep_several_nights_and_same_day_start():
    payload = b"\x02"
    payload += sleep_night(2, 22 * 60, 5 * 60, [(2, 200), (3, 220)])
    payload += sleep_night(0, 60, 6 * 60 + 50, [(3, 100), (9, 250)])  # asleep 01:00, unknown stage 9
    warnings: list[str] = []
    sessions = h.decode_sleep(big(0x27, payload), TODAY, warnings)
    assert warnings == []
    assert [(s.start, s.end) for s in sessions] == [
        (DT(2026, 11, 27, 22, 0), DT(2026, 11, 28, 5, 0)),
        (DT(2026, 11, 30, 1, 0), DT(2026, 11, 30, 6, 50)),
    ]
    assert [st.stage for st in sessions[1].stages] == ["deep", "unknown_9"]
    assert sessions[1].stages[1].start == DT(2026, 11, 30, 2, 40)


def test_sleep_empty_and_wrong_frames():
    assert h.decode_sleep(big(0x27, b""), TODAY) == []
    assert h.decode_sleep(big(0x27, b"\x00"), TODAY) == []
    for bad in (b"", b"\xbc\x27", big(0x2A, b"\x00"), bytes(16), None):
        warnings: list[str] = []
        assert h.decode_sleep(bad, TODAY, warnings) == []
        assert len(warnings) == 1


def test_sleep_bad_crc_and_truncated_frame_decode_nothing():
    frame = big(0x27, b"\x01" + sleep_night(0, 1380, 400, [(2, 100)]))
    warnings: list[str] = []
    assert h.decode_sleep(frame[:-1] + bytes([frame[-1] ^ 1]), TODAY, warnings) == []
    assert "CRC" in warnings[0]
    warnings = []
    assert h.decode_sleep(frame[:-3], TODAY, warnings) == []
    assert "truncated" in warnings[0]


def test_sleep_inner_length_overruns():
    good = sleep_night(1, 1380, 400, [(2, 200), (3, 200), (2, 60)])
    bad = bytes([0, 40]) + (1320).to_bytes(2, "little") + (420).to_bytes(2, "little") + bytes([2, 100])
    warnings: list[str] = []
    sessions = h.decode_sleep(big(0x27, b"\x02" + good + bad), TODAY, warnings)
    assert [(s.start, s.end) for s in sessions] == [(DT(2026, 11, 28, 23, 0), DT(2026, 11, 29, 6, 40))]
    assert any("past the end" in w for w in warnings)
    assert any("declares 2 nights, decoded 1" in w for w in warnings)


def test_sleep_odd_values_warn_but_do_not_raise():
    payload = b"\x03"
    payload += bytes([0, 2, 1, 2])  # block too short for start/end
    payload += sleep_night(1, 2000, 300, [(2, 10)])  # start minute past the day
    payload += sleep_night(2, 1380, 60, [(2, 30)])  # stages add up to 30 of 100 minutes
    payload += b"\x07"  # stray byte
    warnings: list[str] = []
    sessions = h.decode_sleep(big(0x27, payload), TODAY, warnings)
    assert [(s.start, s.end) for s in sessions] == [(DT(2026, 11, 27, 23, 0), DT(2026, 11, 28, 1, 0))]
    assert len(warnings) == 5  # too short, impossible, mismatch, stray byte, night count


# --- SpO2 --------------------------------------------------------------------------


def spo2_block(days_ago: int, hours: dict[int, tuple[int, int]]) -> bytes:
    """hours: {hour: (min, max)}, encoded the way the ring sends it: max first, then min."""
    out = bytes([days_ago])
    for hour in range(24):
        low, high = hours.get(hour, (0, 0))
        out += bytes([high, low])
    assert len(out) == 49
    return out


def test_spo2_pair_order_is_max_then_min():
    # docs/firmware/03 section 4.5: byte 1 of each hour is the highest reading, byte 2 the lowest
    payload = bytes([0, 99, 91]) + bytes(46)
    samples = h.decode_spo2(big(0x2A, payload), TODAY)
    assert samples == [
        h.Sample("spo2_min", DT(2026, 11, 30, 0, 0), 3600, 91.0),
        h.Sample("spo2_max", DT(2026, 11, 30, 0, 0), 3600, 99.0),
    ]


def test_spo2_two_day_frame():
    payload = spo2_block(1, {0: (94, 98), 23: (95, 99)}) + spo2_block(0, {3: (93, 97), 9: (0, 96)})
    warnings: list[str] = []
    samples = h.decode_spo2(big(0x2A, payload), TODAY, warnings)
    assert warnings == []
    assert samples == [
        h.Sample("spo2_min", DT(2026, 11, 29, 0, 0), 3600, 94.0),
        h.Sample("spo2_max", DT(2026, 11, 29, 0, 0), 3600, 98.0),
        h.Sample("spo2_min", DT(2026, 11, 29, 23, 0), 3600, 95.0),
        h.Sample("spo2_max", DT(2026, 11, 29, 23, 0), 3600, 99.0),
        h.Sample("spo2_min", DT(2026, 11, 30, 3, 0), 3600, 93.0),
        h.Sample("spo2_max", DT(2026, 11, 30, 3, 0), 3600, 97.0),
        h.Sample("spo2_max", DT(2026, 11, 30, 9, 0), 3600, 96.0),  # min was 0: not emitted
    ]


def test_spo2_data_after_the_today_block_is_decoded_but_reported():
    # Undocumented either way (Gadgetbridge stops at the daysAgo == 0 block).
    payload = spo2_block(0, {1: (90, 91)}) + spo2_block(2, {1: (92, 93)})
    warnings: list[str] = []
    samples = h.decode_spo2(big(0x2A, payload), TODAY, warnings)
    assert {s.start for s in samples} == {DT(2026, 11, 30, 1, 0), DT(2026, 11, 28, 1, 0)}
    assert len(warnings) == 1 and "after today's block" in warnings[0]
    # zero padding after today's block is neither data nor a warning
    warnings = []
    samples = h.decode_spo2(big(0x2A, spo2_block(0, {1: (90, 91)}) + bytes(49)), TODAY, warnings)
    assert len(samples) == 2 and warnings == []


def test_bigdata_blocks_with_an_implausible_age_are_skipped():
    # Review finding: a garbage daysAgo byte used to date samples months back.
    warnings: list[str] = []
    payload = spo2_block(200, {1: (95, 96)}) + spo2_block(1, {2: (93, 97)}) + spo2_block(1, {3: (1, 2)})
    samples = h.decode_spo2(big(0x2A, payload), TODAY, warnings)
    assert {s.start for s in samples} == {DT(2026, 11, 29, 2, 0)}
    assert len(warnings) == 2 and "200 days old" in warnings[0] and "second block" in warnings[1]

    warnings = []
    payload = temp_block(250, {0: 150}) + temp_block(h.MAX_DAYS_AGO, {0: 151})
    samples = h.decode_temperature(big(0x25, payload), TODAY, warnings)
    assert [s.value for s in samples] == [35.1]
    assert len(warnings) == 1 and "250 days old" in warnings[0]

    warnings = []
    payload = b"\x02" + sleep_night(250, 1380, 400, [(2, 230), (3, 230)])
    payload += sleep_night(1, 1380, 400, [(2, 230), (3, 230)])
    sessions = h.decode_sleep(big(0x27, payload), TODAY, warnings)
    assert [s.end for s in sessions] == [DT(2026, 11, 29, 6, 40)]
    assert any("250 days old" in w for w in warnings)


def test_spo2_future_hours_dropped_when_now_given():
    payload = spo2_block(0, {8: (95, 96), 20: (97, 98)})
    samples = h.decode_spo2(big(0x2A, payload), TODAY, now=DT(2026, 11, 30, 8, 30))
    assert {s.start for s in samples} == {DT(2026, 11, 30, 8, 0)}


def test_spo2_empty_truncated_and_bad_frames():
    assert h.decode_spo2(hx("bc 2a 00 00 ff ff"), TODAY) == []  # new ring
    # a second block that stops after hour 1 (and half of hour 2)
    payload = spo2_block(1, {0: (94, 98)}) + spo2_block(0, {0: (90, 91), 1: (92, 93), 2: (88, 89)})[:6]
    warnings: list[str] = []
    samples = h.decode_spo2(big(0x2A, payload), TODAY, warnings)
    assert len(warnings) == 1 and "6 of 49" in warnings[0]
    assert by_start(samples, "spo2_min") == {
        DT(2026, 11, 29, 0, 0): 94.0,
        DT(2026, 11, 30, 0, 0): 90.0,
        DT(2026, 11, 30, 1, 0): 92.0,
    }
    for bad in (b"", big(0x27, b"\x00"), big(0x2A, spo2_block(0, {}))[:-5], None):
        warnings = []
        assert h.decode_spo2(bad, TODAY, warnings) == []
        assert len(warnings) == 1


# --- temperature -------------------------------------------------------------------


def temp_block(days_ago: int, slots: dict[int, int], interval: int = 0x1E) -> bytes:
    count = 1440 // interval
    return bytes([days_ago, interval]) + bytes(slots.get(i, 0) for i in range(count))


def test_temperature_block():
    block = temp_block(1, {0: 150, 1: 152, 47: 163})
    assert len(block) == 50
    warnings: list[str] = []
    samples = h.decode_temperature(big(0x25, block), TODAY, warnings)
    assert warnings == []
    assert samples == [
        h.Sample("skin_temp_c", DT(2026, 11, 29, 0, 0), 1800, 35.0),
        h.Sample("skin_temp_c", DT(2026, 11, 29, 0, 30), 1800, 35.2),
        h.Sample("skin_temp_c", DT(2026, 11, 29, 23, 30), 1800, 36.3),
    ]


def test_temperature_today_block_and_several_blocks_in_one_frame():
    payload = temp_block(0, {2: 140}) + temp_block(2, {4: 141}) + temp_block(1, {6: 142})
    samples = h.decode_temperature(big(0x25, payload), TODAY)
    assert by_start(samples) == {
        DT(2026, 11, 30, 1, 0): 34.0,
        DT(2026, 11, 28, 2, 0): 34.1,
        DT(2026, 11, 29, 3, 0): 34.2,
    }
    late = h.decode_temperature(big(0x25, temp_block(0, {2: 140, 40: 150})), TODAY, now=DT(2026, 11, 30, 15, 30))
    assert by_start(late) == {DT(2026, 11, 30, 1, 0): 34.0}


def test_temperature_other_interval():
    samples = h.decode_temperature(big(0x25, temp_block(0, {1: 100, 23: 110}, interval=60)), TODAY)
    assert samples == [
        h.Sample("skin_temp_c", DT(2026, 11, 30, 1, 0), 3600, 30.0),
        h.Sample("skin_temp_c", DT(2026, 11, 30, 23, 0), 3600, 31.0),
    ]


def test_temperature_empty_day_from_a_new_ring():
    warnings: list[str] = []
    assert h.decode_temperature(hx("bc 25 02 00 81 b8 00 1e"), TODAY, warnings) == []
    assert warnings == []


def test_temperature_defensive():
    warnings: list[str] = []
    short = temp_block(0, {0: 150, 9: 151})[:12]  # 10 of 48 values
    samples = h.decode_temperature(big(0x25, short), TODAY, warnings)
    assert by_start(samples) == {DT(2026, 11, 30, 0, 0): 35.0, DT(2026, 11, 30, 4, 30): 35.1}
    assert len(warnings) == 1 and "10 of 48" in warnings[0]

    warnings = []
    assert h.decode_temperature(big(0x25, bytes([0, 0]) + bytes(48)), TODAY, warnings) == []
    assert "interval 0" in warnings[0]

    warnings = []
    payload = temp_block(1, {0: 150}) + b"\x00"  # stray byte after a full block
    assert len(h.decode_temperature(big(0x25, payload), TODAY, warnings)) == 1
    assert "stray" in warnings[0]

    frame = big(0x25, temp_block(0, {0: 150}))
    for bad in (b"", frame[:-1], frame[:-1] + b"\x99", big(0x2A, temp_block(0, {})), None):
        warnings = []
        assert h.decode_temperature(bad, TODAY, warnings) == []
        assert len(warnings) == 1


def test_sleep_stage_zero_is_a_gap():
    # stage 0 = gap / no data, only inside merged naps (docs/firmware/03 section 4.4)
    payload = b"\x01" + sleep_night(0, 780, 900, [(2, 30), (0, 60), (3, 30)])
    warnings: list[str] = []
    session = h.decode_sleep(big(0x27, payload), TODAY, warnings)[0]
    assert warnings == []
    assert [s.stage for s in session.stages] == ["light", "gap", "deep"]
    assert h.SLEEP_STAGES[0] == "gap"


# --- firmware 1.0 (app v0.11, docs/firmware/20 section 3.1) -------------------------


def test_firmware_v1_marker():
    assert h.is_v1("RT09CR2_3.00.03_RL1.00")
    assert h.is_v1("3.00.03_RL1.00")
    assert h.is_v1("RT09CR2_3.00.03_RL1.01")
    assert h.is_v1("RT09CR2_3.00.03_RL1.10")  # firmware 1.1 (2026-12-19): same rules as 1.0
    assert not h.is_v1("RT09CR2_3.00.03_260929")
    assert not h.is_v1("RT11CR_1.00.08_250514")
    assert not h.is_v1("RL10")
    assert not h.is_v1("")
    assert not h.is_v1(None)


def test_sleep_v1_nights_name_stage_2_asleep_by_session_start():
    # two nights: the older one (2 days ago) before the install, the newer one (today) after it
    old = sleep_night(1, 23 * 60, 6 * 60, [(2, 200), (3, 100), (4, 60), (5, 60)])
    new = sleep_night(0, 23 * 60, 6 * 60, [(2, 200), (5, 20), (2, 200)])
    frame = big(0x27, b"\x02" + old + new)
    boundary = DT(2026, 11, 29, 12, 0)
    sessions = h.decode_sleep(frame, TODAY, [], v1_at=lambda start: start >= boundary)
    assert [s.stage for s in sessions[0].stages] == ["light", "deep", "rem", "awake"]
    assert [s.stage for s in sessions[1].stages] == ["asleep", "awake", "asleep"]
    # without v1_at (the default) every night keeps the old names, byte for byte as before
    plain = h.decode_sleep(frame, TODAY, [])
    assert [s.stage for s in plain[1].stages] == ["light", "awake", "light"]
    assert [s.start for s in plain] == [s.start for s in sessions]
