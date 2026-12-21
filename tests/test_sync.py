"""sync_ring against a scripted fake ring. No Bluetooth."""

import asyncio
import datetime
from datetime import timezone

import pytest

from fakering import LIVE_STEPS, CAPS_R12, FakeRing
from colmi_ring_tools import protocol, sync
from colmi_ring_tools.ble import RingError, RingSession
from colmi_ring_tools.capture import CaptureLog
from colmi_ring_tools.store import Store
from colmi_ring_tools.sync import DATA_TYPES, SyncReport, sync_ring

ADDR = "AA:BB:CC:DD:EE:FF"
TODAY = datetime.date(2026, 11, 30)
NOW = datetime.datetime(2026, 11, 30, 12, 0, 0)
UTC = timezone.utc  # local == UTC keeps the expected timestamps readable


@pytest.fixture
def capture(tmp_path):
    with CaptureLog(tmp_path / "captures", "test") as log:
        yield log


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "ring.sqlite") as st:
        yield st


def run_sync(ring, capture, store, **kw) -> SyncReport:
    async def go():
        session = RingSession(
            ADDR, capture, client_factory=ring.factory, settle_delay=0, handshake_timeout=0.05,
            drain_quiet=0,
        )
        async with session:
            report = await sync_ring(
                session, store, today=TODAY, now=NOW, tz=UTC,
                timeout=0.5, idle_timeout=0.05, retry_pause=0, **kw,
            )
            return report, list(session.unsolicited), session.on_raw

    report, unsolicited, hook = asyncio.run(go())
    assert hook is None  # the mirror hook is removed again
    report.unsolicited = unsolicited
    return report


def values(store, device_id, metric):
    return {row["start_utc"]: row["value"] for row in store.samples(device_id, metric)}


def test_full_sync_stores_everything(capture, store):
    ring = FakeRing(TODAY)
    progress = []
    report = run_sync(ring, capture, store, progress=progress.append)
    dev = report.device_id

    assert list(report.types) == list(DATA_TYPES)
    t = report.types
    assert (t["activity"].requested, t["activity"].answered) == (8, 8)
    assert (t["hr"].requested, t["hr"].answered, t["hr"].samples) == (8, 8, 7)
    assert (t["stress"].requested, t["stress"].answered, t["stress"].samples) == (1, 1, 2)
    assert (t["spo2"].requested, t["spo2"].answered, t["spo2"].samples) == (1, 1, 6)
    assert (t["sleep"].requested, t["sleep"].answered, t["sleep"].samples) == (1, 1, 1)
    assert (t["hrv"].requested, t["hrv"].answered, t["hrv"].samples) == (7, 7, 4)
    assert (t["temperature"].requested, t["temperature"].answered, t["temperature"].samples) == (1, 1, 3)
    for tr in t.values():
        assert tr.warnings == [], tr
        assert (tr.new, tr.changed, tr.unchanged) == (tr.samples, 0, 0)
    assert report.capabilities.supports_temperature
    assert progress[0] == "setting the ring clock" and any(p.startswith("hrv:") for p in progress)

    # decoded samples (local == UTC here)
    assert values(store, dev, "hr") == {
        "2026-11-29T00:00:00Z": 50.0,
        "2026-11-29T00:05:00Z": 51.0,
        "2026-11-29T00:10:00Z": 52.0,
        "2026-11-29T23:55:00Z": 70.0,
        "2026-11-30T08:00:00Z": 60.0,
        "2026-11-30T08:05:00Z": 62.0,
        "2026-11-30T08:10:00Z": 64.0,  # the stale 23:20 value is not stored
    }
    assert values(store, dev, "steps") == {
        "2026-11-29T08:00:00Z": 501.0,
        "2026-11-29T09:00:00Z": 300.0,  # arrived after the unsolicited 73 frame
        "2026-11-30T08:00:00Z": 500.0,
        "2026-11-30T09:00:00Z": 300.0,
    }
    assert values(store, dev, "calories")["2026-11-30T08:00:00Z"] == 12.0
    assert values(store, dev, "stress") == {"2026-11-30T00:00:00Z": 30.0, "2026-11-30T10:00:00Z": 45.0}
    assert values(store, dev, "hrv") == {
        "2026-11-29T01:00:00Z": 41.0,
        "2026-11-29T05:00:00Z": 55.0,
        "2026-11-30T01:00:00Z": 40.0,
        "2026-11-30T05:00:00Z": 55.0,
    }
    assert values(store, dev, "spo2_min") == {
        "2026-11-29T02:00:00Z": 94.0,
        "2026-11-29T03:00:00Z": 95.0,
        "2026-11-30T01:00:00Z": 93.0,
    }
    assert values(store, dev, "skin_temp_c") == {
        "2026-11-29T00:00:00Z": 35.0,
        "2026-11-29T23:30:00Z": 36.3,
        "2026-11-30T02:00:00Z": 35.5,
    }
    (night,) = store.sleep_sessions(dev)
    assert (night["start_utc"], night["end_utc"]) == ("2026-11-29T23:10:00Z", "2026-11-30T06:40:00Z")
    assert [s["stage"] for s in night["stages"]] == ["light", "deep", "rem", "awake", "light"]

    # the daily summary sees all of it, including the temperature metric name
    summary = store.daily_summary(dev, TODAY)
    assert summary["steps"] == 800 and summary["hr_min"] == 60 and summary["skin_temp_max"] == 35.5
    assert summary["sleep"]["minutes_asleep"] == 435

    # the unsolicited frame was kept aside, never fed to a decoder
    assert LIVE_STEPS in report.unsolicited

    device = store.devices()[0]
    assert (device["address"], device["hardware"], device["model"]) == (ADDR, "RT09CR2_V3.0", "R09")


def test_requests_go_out_one_type_at_a_time_in_gadgetbridge_order(capture, store):
    ring = FakeRing(TODAY)
    run_sync(ring, capture, store)
    order = []
    for _, data in ring.writes:
        key = data[:2].hex() if data[0] == 0xBC else f"{data[0]:02x}"
        if not order or order[-1] != key:
            order.append(key)
    # 04 handshake, a1 the connect-time raw stop (a1 05), then the sync
    assert order == ["04", "a1", "01", "43", "15", "37", "bc2a", "bc27", "39", "bc25"]
    assert ring.sent(0xA1) == [protocol.raw_stop()]
    assert [p[1] for p in ring.sent(0x43)] == list(range(8))
    assert [p[1] for p in ring.sent(0x39)] == list(range(7))
    assert len(ring.sent(0x15)) == 8
    # today's HR request carries the current time, the other days their midnight
    assert ring.sent(0x15)[0] == protocol.hr_history_request(TODAY, NOW, today_uses_now=True)
    assert ring.sent(0x15)[1] == protocol.hr_history_request(TODAY - datetime.timedelta(days=1))
    # everything that reached the ring is on the allowlist, on the right characteristic
    for uuid, data in ring.writes:
        if uuid == protocol.CHAR_WRITE_V1:
            assert protocol.is_permitted_v1(data)
        else:
            assert uuid == protocol.CHAR_WRITE_V2 and protocol.is_permitted_v2(data)
    # read-only: no setting opcode at all
    assert not {p[0] for p in ring.sent()} & {0x16, 0x21, 0x2C, 0x36, 0x38, 0x3A}


def test_raw_packets_are_mirrored_into_the_store(capture, store):
    ring = FakeRing(TODAY)
    report = run_sync(ring, capture, store)
    raw = store.raw_packets(report.device_id, report.run_id)
    tx = [r["data"] for r in raw if r["dir"] == "tx"]
    rx = [r["data"] for r in raw if r["dir"] == "rx"]
    assert tx == [data for _, data in ring.writes[2:]]  # all but the handshake and a1 05, sent before the sync
    assert LIVE_STEPS in rx
    assert sum(1 for r in raw if r["dir"] == "rx" and r["char"] == protocol.CHAR_NOTIFY_V2) == 3 + 1 + 3
    assert all(r["char"] for r in raw)


def test_second_sync_is_idempotent(capture, store):
    first = run_sync(FakeRing(TODAY), capture, store)
    before = store.samples(first.device_id)
    second = run_sync(FakeRing(TODAY), capture, store)
    assert second.device_id == first.device_id and second.run_id != first.run_id
    for name in DATA_TYPES:
        a, b = first.types[name], second.types[name]
        assert (b.samples, b.new, b.changed, b.unchanged) == (a.samples, 0, 0, a.samples), name
    assert store.samples(first.device_id) == before  # same rows, still owned by the first run
    assert len(store.sleep_sessions(first.device_id)) == 1
    assert len(store.devices()) == 1


def test_hrv_never_answers(capture, store):
    ring = FakeRing(TODAY, hrv_silent=True)
    report = run_sync(ring, capture, store)
    hrv = report.types["hrv"]
    assert (hrv.requested, hrv.answered, hrv.samples) == (2, 0, 0)
    assert any("no answer" in w for w in hrv.warnings) and any("skipped the other 5" in w for w in hrv.warnings)
    # day 0 asked twice (one retry), day 1 once, then given up: never a retry loop
    assert [p[1] for p in ring.sent(0x39)] == [0, 0, 1]
    # the sync carried on to temperature and everything else is intact
    assert report.types["temperature"].samples == 3
    assert report.types["hr"].samples == 7
    assert "no answer" in report.format()


def test_hr_answers_empty(capture, store):
    ring = FakeRing(TODAY, hr_empty=True)
    report = run_sync(ring, capture, store)
    hr = report.types["hr"]
    assert (hr.requested, hr.answered, hr.samples, hr.warnings) == (8, 8, 0, [])
    assert len(ring.sent(0x15)) == 8  # an empty answer is an answer: no retry
    assert store.samples(report.device_id, "hr") == []
    assert report.types["stress"].samples == 2


def test_hr_today_retried_once_with_the_midnight_form(capture, store):
    ring = FakeRing(TODAY, hr_now_silent=True)
    report = run_sync(ring, capture, store)
    hr = report.types["hr"]
    assert (hr.requested, hr.answered, hr.samples, hr.warnings) == (8, 8, 7, [])
    sent = ring.sent(0x15)
    assert len(sent) == 9
    assert sent[0] == protocol.hr_history_request(TODAY, NOW, today_uses_now=True)
    assert sent[1] == protocol.hr_history_request(TODAY)


def test_ring_without_temperature_is_not_asked_for_it(capture, store):
    ring = FakeRing(
        TODAY, hardware=b"RT11CR_V1.0", firmware=b"RT11CR_1.00.08_250514", caps=CAPS_R12,
        name="COLMI R12_2C01",
    )
    report = run_sync(ring, capture, store)
    temp = report.types["temperature"]
    assert (temp.requested, temp.answered, temp.samples) == (0, 0, 0)
    assert "not requested" in temp.warnings[0]
    assert ring.sent_bigdata() == [protocol.BIGDATA_SPO2, protocol.BIGDATA_SLEEP]


def test_fewer_days_and_bad_days(capture, store):
    ring = FakeRing(TODAY)
    report = run_sync(ring, capture, store, days=1)
    assert [p[1] for p in ring.sent(0x43)] == [0, 1]
    assert [p[1] for p in ring.sent(0x39)] == [0, 1]
    assert len(ring.sent(0x15)) == 2 and report.types["hr"].samples == 7
    with pytest.raises(ValueError):
        asyncio.run(sync_ring(None, store, days=8))


def test_report_table(capture, store):
    text = run_sync(FakeRing(TODAY), capture, store).format()
    lines = text.splitlines()
    assert "RT09CR2_V3.0" in lines[0] and "2026-11-30" in lines[1]
    assert lines[2].split() == ["DATA", "ASKED", "ANSWERED", "SAMPLES", "NEW", "CHANGED", "SAME", "WARN"]
    assert lines[3].split()[0] == "activity" and lines[4].split() == ["hr", "8", "8", "7", "7", "0", "0", "0"]
    assert len(lines) == 3 + len(DATA_TYPES)  # no warnings section


# --- review fixes -----------------------------------------------------------------


def test_complete_run_is_stamped_without_a_note(capture, store):
    report = run_sync(FakeRing(TODAY), capture, store)
    (run,) = store.sync_runs(report.device_id)
    assert run["finished_utc"] and run["note"] is None and report.aborted is None
    assert "ABORTED" not in report.format()


def test_refused_request_is_not_sent_again(capture, store):
    # Review finding: an error reply used to count as silence and was re-sent.
    ring = FakeRing(TODAY)
    ring.refuse = {0x39}
    report = run_sync(ring, capture, store)
    hrv = report.types["hrv"]
    assert [p[1] for p in ring.sent(0x39)] == [0]  # once: no retry, no other days
    assert (hrv.requested, hrv.answered, hrv.samples) == (1, 1, 0)
    assert len(hrv.warnings) == 1
    assert "refused by the ring" in hrv.warnings[0] and "other 6 requests were not sent" in hrv.warnings[0]
    assert "no answer" not in report.format()
    assert report.types["temperature"].samples == 3  # the sync carried on

    ring = FakeRing(TODAY)
    ring.refuse = {0x37}
    report = run_sync(ring, capture, store)
    assert len(ring.sent(0x37)) == 1
    assert report.types["stress"].warnings == ["2026-11-30 (0 days ago): refused by the ring (error reply)"]


def test_refused_hr_form_is_not_repeated_but_the_other_form_is_tried(capture, store):
    # today's "current time" form refused: the midnight form is different bytes, tried once
    ring = FakeRing(TODAY, hr_now_refused=True)
    report = run_sync(ring, capture, store)
    hr = report.types["hr"]
    assert (hr.requested, hr.answered, hr.samples, hr.warnings) == (8, 8, 7, [])
    sent = ring.sent(0x15)
    assert len(sent) == 9 and sent[0] != sent[1] == protocol.hr_history_request(TODAY)

    # both forms refused: two different packets, each sent once, then HR is given up
    ring = FakeRing(TODAY)
    ring.refuse = {0x15}
    report = run_sync(ring, capture, store)
    sent = ring.sent(0x15)
    assert len(sent) == 2 and sent[0] != sent[1]
    hr = report.types["hr"]
    assert (hr.requested, hr.answered, hr.samples) == (1, 1, 0) and "refused" in hr.warnings[0]


def test_aborted_sync_is_recorded_as_aborted_and_keeps_what_it_stored(capture, store):
    # Review finding: a sync cut short looked exactly like a complete one.
    ring = FakeRing(TODAY)
    ring.fail_on = 0x37  # the link dies when stress is requested

    async def go():
        session = RingSession(
            ADDR, capture, client_factory=ring.factory, settle_delay=0, handshake_timeout=0.05,
            drain_quiet=0,
        )
        async with session:
            try:
                await sync_ring(session, store, today=TODAY, now=NOW, tz=UTC,
                                timeout=0.5, idle_timeout=0.05, retry_pause=0)
            finally:
                assert session.on_raw is None  # the mirror hook is removed even then

    with pytest.raises(RingError) as caught:
        asyncio.run(go())
    report = caught.value.sync_report
    assert report.aborted.startswith("RingError") and "(during: stress: 2026-11-30" in report.aborted
    assert report.types["hr"].samples == 7 and report.types["stress"].requested == 1
    assert "SYNC ABORTED" in report.format()
    (run,) = store.sync_runs(report.device_id)
    assert run["finished_utc"] and run["note"].startswith("aborted: RingError")
    assert len(store.samples(report.device_id, "hr")) == 7  # stored before the failure, kept


def test_cancelled_sync_is_recorded_as_aborted(capture, store):
    ring = FakeRing(TODAY)

    async def go():
        session = RingSession(
            ADDR, capture, client_factory=ring.factory, settle_delay=0, handshake_timeout=0.05,
            drain_quiet=0,
        )
        async with session:
            task = asyncio.current_task()
            await sync_ring(
                session, store, today=TODAY, now=NOW, tz=UTC, timeout=0.5, idle_timeout=0.05,
                retry_pause=0, progress=lambda text: text.startswith("hrv") and task.cancel(),
            )

    with pytest.raises(asyncio.CancelledError) as caught:
        asyncio.run(go())
    assert "CancelledError (during: hrv" in caught.value.sync_report.aborted
    device = store.devices()[0]
    assert store.sync_runs(device["id"])[0]["note"].startswith("aborted: CancelledError")


def test_date_change_during_the_sync_stops_the_days_ago_requests(capture, store, monkeypatch):
    # Review finding: after local midnight the ring counts "days ago" from a new
    # day, so stress / SpO2 / sleep / HRV / temperature would be filed a day off.
    clock = {"t": 1000.0}
    monkeypatch.setattr(sync, "_monotonic", lambda: clock["t"])
    ring = FakeRing(TODAY)

    def progress(text):
        if text.startswith("hr: 2026-11-23"):  # the last HR day: 13 hours pass (NOW is 12:00)
            clock["t"] += 13 * 3600

    report = run_sync(ring, capture, store, progress=progress)
    t = report.types
    assert (t["activity"].answered, t["hr"].answered, t["hr"].samples) == (8, 8, 7)
    for name in ("stress", "spo2", "sleep", "hrv", "temperature"):
        assert (t[name].requested, t[name].samples) == (0, 0), name
        assert len(t[name].warnings) == 1 and "the date changed during the sync" in t[name].warnings[0]
    assert not ring.sent(0x37) and not ring.sent(0x39) and not ring.sent_bigdata()

    # a date change in the middle of HRV stops the remaining HRV days only
    clock["t"] = 1000.0
    ring = FakeRing(TODAY)

    def progress(text):
        if text.startswith("hrv: 2026-11-29"):
            clock["t"] += 13 * 3600

    report = run_sync(ring, capture, store, progress=progress)
    assert [p[1] for p in ring.sent(0x39)] == [0, 1]
    assert "5 requests not requested" in report.types["hrv"].warnings[0]
    assert report.types["temperature"].requested == 0


def test_silent_bigdata_is_retried_once_in_total(capture, store):
    # Review finding: every big-data type waited the full timeout twice.
    ring = FakeRing(TODAY)
    ring.mute = {0x2A, 0x27, 0x25}
    report = run_sync(ring, capture, store)
    assert ring.sent_bigdata() == [
        protocol.BIGDATA_SPO2, protocol.BIGDATA_SPO2, protocol.BIGDATA_SLEEP, protocol.BIGDATA_TEMPERATURE,
    ]
    assert report.types["spo2"].warnings == ["no answer"]
    assert "not retried" in report.types["sleep"].warnings[0]
    assert "not retried" in report.types["temperature"].warnings[0]
    assert report.types["hrv"].samples == 4  # the 16-byte requests in between are unaffected

    # one silent type does not cost the next one its retry once something answered again
    ring = FakeRing(TODAY)
    ring.mute = {0x2A, 0x25}
    report = run_sync(ring, capture, store)
    assert ring.sent_bigdata() == [
        protocol.BIGDATA_SPO2, protocol.BIGDATA_SPO2, protocol.BIGDATA_SLEEP,
        protocol.BIGDATA_TEMPERATURE, protocol.BIGDATA_TEMPERATURE,
    ]
    assert report.types["sleep"].samples == 1


def test_a_ring_that_answers_nothing_gets_a_bounded_number_of_requests(capture, store):
    ring = FakeRing(TODAY)
    ring.mute = {"all"}  # only the handshake and set-time are answered
    report = run_sync(ring, capture, store)
    keys = [d[:2].hex() if d[0] == 0xBC else f"{d[0]:02x}" for _, d in ring.writes]
    assert keys == (
        ["04", "a1", "01"]
        + ["43"] * 3  # day 0, its one retry, day 1; then the type is given up
        + ["15"] * 3
        + ["37"] * 2
        + ["bc2a"] * 2
        + ["bc27"]
        + ["39"] * 3
        + ["bc25"]
    )
    assert report.total_samples == 0
    assert all(tr.answered == 0 for tr in report.types.values())
    for uuid, data in ring.writes:
        ok = protocol.is_permitted_v1(data) if uuid == protocol.CHAR_WRITE_V1 else protocol.is_permitted_v2(data)
        assert ok and uuid in (protocol.CHAR_WRITE_V1, protocol.CHAR_WRITE_V2)


def test_bigdata_characteristic_only_ever_gets_the_three_requests(capture, store):
    ring = FakeRing(TODAY)
    run_sync(ring, capture, store)
    on_v2 = {data for uuid, data in ring.writes if uuid == protocol.CHAR_WRITE_V2}
    assert on_v2 == {protocol.BIGDATA_SPO2, protocol.BIGDATA_SLEEP, protocol.BIGDATA_TEMPERATURE}
    assert all(len(data) == 16 for uuid, data in ring.writes if uuid == protocol.CHAR_WRITE_V1)
