"""Live heart rate: ble.live_heart_rate() and the `live` command, against the fake ring."""

import asyncio
import datetime
import inspect

import pytest

from fakering import FakeRing, pkt
from colmi_ring_tools import ble, cli, protocol
from colmi_ring_tools.ble import RingError, RingSession
from colmi_ring_tools.capture import CaptureLog, read_capture
from colmi_ring_tools.store import Store

ADDR = "AA:BB:CC:DD:EE:FF"
TODAY = datetime.date(2026, 12, 1)

START_1E = protocol.live_hr_start("1e")
CONT_1E = protocol.live_hr_continue("1e")
STOP_1E = protocol.live_hr_stop("1e")
START_69 = protocol.live_hr_start("69")
CONT_69 = protocol.live_hr_continue("69")
STOP_69 = protocol.live_hr_stop("69")
SIX = {START_1E, CONT_1E, STOP_1E, START_69, CONT_69, STOP_69}
HANDSHAKE = protocol.phone_name_request()
RAW_STOP = protocol.raw_stop()  # a1 05, sent once right after every connect


@pytest.fixture
def capture(tmp_path):
    with CaptureLog(tmp_path, "live") as log:
        yield log


def fake(**attrs) -> FakeRing:
    """A fake ring that streams as fast as the event loop turns."""
    ring = FakeRing(TODAY)
    ring.live_interval = 0
    for name, value in attrs.items():
        setattr(ring, name, value)
    return ring


def live(ring, capture, *, body=None, **kw):
    """Connect, run one live session, disconnect. Returns (result, readings seen)."""
    seen = []
    kw.setdefault("seconds", 0.4)
    kw.setdefault("fallback_pause", 0)
    kw.setdefault("on_reading", seen.append)

    async def go():
        session = RingSession(
            ADDR, capture, client_factory=ring.factory, settle_delay=0, handshake_timeout=0.01, drain_quiet=0
        )
        async with session:
            if body is not None:
                return await body(session, kw)
            return await ble.live_heart_rate(session, **kw)

    return asyncio.run(go()), seen


def live_writes(ring):
    """Everything written after the connect (handshake, then the a1 05 cleanup)."""
    assert ring.sent()[:2] == [HANDSHAKE, RAW_STOP]
    return ring.sent()[2:]


def assert_only_permitted(ring):
    assert not ring.sent_bigdata()
    for uuid, data in ring.writes:
        assert uuid == protocol.CHAR_WRITE_V1
        assert protocol.is_permitted_v1(data)
        assert data in (HANDSHAKE, RAW_STOP) or data in SIX
    assert pkt(0x1E, 0x33) not in ring.sent()


# --- the stream -------------------------------------------------------------


def test_stream_delivers_readings_and_stops(capture):
    ring = fake(live_limit=20)
    result, seen = live(ring, capture, method="1e")
    assert result.method == "1e" and result.tried == ("1e",) and result.ended == "completed"
    assert result.error_replies == ()
    assert [s.hr for s in seen] == [protocol.LiveHr("1e", ring.live_bpm(n), None) for n in range(20)]
    assert result.samples == tuple(seen)
    assert [s.hr.bpm for s in seen[:3]] == [0, 0, 60]  # two "not locked yet" packets first
    assert len(result.valid) == 18 and result.first_bpm_s == seen[2].elapsed
    # timestamps: monotonic, and elapsed counts from the start of the session
    assert all(a.t <= b.t for a, b in zip(seen, seen[1:]))
    assert all(s.elapsed == pytest.approx(s.t - result.started) and 0 <= s.elapsed < 5 for s in seen)
    assert live_writes(ring) == [START_1E, STOP_1E]
    assert ring.live_log == [("1e", "start"), ("1e", "stop")]
    assert_only_permitted(ring)


def test_every_packet_is_captured(capture):
    ring = fake(live_limit=5)
    live(ring, capture, method="1e")
    records = list(read_capture(capture.path))
    tx = [r["hex"] for r in records if r["dir"] == "tx"]
    rx = [r["hex"] for r in records if r["dir"] == "rx"]
    assert tx == [HANDSHAKE.hex(), RAW_STOP.hex(), START_1E.hex(), STOP_1E.hex()]
    assert [h for h in rx if h.startswith("1e")] == [pkt(0x1E, ring.live_bpm(n)).hex() for n in range(5)]


def test_keepalive_is_sent_every_30_packets(capture):
    ring = fake(live_limit=95)
    result, seen = live(ring, capture, method="1e", seconds=1.0)
    assert len(seen) == 95
    writes = live_writes(ring)
    assert writes == [START_1E, CONT_1E, CONT_1E, CONT_1E, STOP_1E]
    assert ring.live_log.count(("1e", "continue")) == 3
    # each continue went out right after packets 30, 60 and 90
    order = [r["hex"] for r in read_capture(capture.path) if r["hex"][:2] == "1e"]
    positions = [i for i, h in enumerate(order) if h == CONT_1E.hex()]
    received_before = [sum(1 for h in order[:i] if h not in (START_1E.hex(), CONT_1E.hex())) for i in positions]
    assert received_before == [30, 60, 90]
    assert_only_permitted(ring)


def test_without_keepalive_the_ring_stops_by_itself(capture):
    """The fake behaves like the real ring: ~60 packets per start / continue."""
    ring = fake()
    _, seen = live(ring, capture, method="1e", keepalive_packets=10_000)
    assert len(seen) == ring.live_budget == 60
    assert live_writes(ring) == [START_1E, STOP_1E]


def test_keepalive_is_also_sent_on_a_timer(capture):
    ring = fake(live_interval=0.05)  # slow stream: 30 packets would take 1.5 s
    _, seen = live(ring, capture, method="1e", seconds=0.6, keepalive_seconds=0.15)
    writes = live_writes(ring)
    assert writes[0] == START_1E and writes[-1] == STOP_1E
    assert 2 <= writes.count(CONT_1E) <= 4 and set(writes[1:-1]) == {CONT_1E}
    assert 0 < len(seen) < 30
    assert_only_permitted(ring)


def test_measurement_session_method(capture):
    ring = fake(live_limit=35)
    result, seen = live(ring, capture, method="69", seconds=0.5)
    assert result.method == "69" and result.tried == ("69",)
    assert [s.hr for s in seen] == [protocol.LiveHr("69", ring.live_bpm(n), 0) for n in range(35)]
    assert live_writes(ring) == [START_69, CONT_69, STOP_69]
    assert not ring.sent(0x1E)
    assert_only_permitted(ring)


def test_measurement_error_flags_are_reported_not_counted(capture):
    ring = fake(live_limit=4, live_error=1)
    result, seen = live(ring, capture, method="69")
    assert [s.hr.error for s in seen] == [1, 1, 1, 1]
    assert result.valid == () and result.first_bpm_s is None and result.method == "69"
    assert live_writes(ring) == [START_69, STOP_69]


# --- fallback ---------------------------------------------------------------


def test_fallback_when_1e_is_refused(capture):
    ring = fake(live_limit=6)
    ring.refuse = {0x1E}  # answers every 1e packet with 9e ee
    result, seen = live(ring, capture)
    assert result.method == "69" and result.tried == ("1e", "69") and result.ended == "completed"
    assert result.error_replies == (pkt(0x9E, 0xEE).hex(),)
    assert [s.hr.method for s in seen] == ["69"] * 6
    # 1e is stopped before 69 starts, and 69 is stopped at the end
    assert live_writes(ring) == [START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted(ring)


def test_fallback_when_1e_is_silent(capture):
    ring = fake(live_limit=6)
    ring.mute = {0x1E}
    result, seen = live(ring, capture, first_timeout=0.05, seconds=0.5)
    assert result.method == "69" and result.tried == ("1e", "69")
    assert result.error_replies == ()
    assert len(seen) == 6 and seen[0].elapsed >= 0.05  # only after the 1e wait
    assert live_writes(ring) == [START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted(ring)


def test_no_fallback_when_a_method_is_forced(capture):
    ring = fake()
    ring.refuse = {0x1E}
    result, seen = live(ring, capture, method="1e")
    assert result.method is None and result.ended == "refused" and seen == []
    assert result.error_replies == (pkt(0x9E, 0xEE).hex(),)
    assert live_writes(ring) == [START_1E, STOP_1E]

    ring = fake()
    ring.mute = {0x1E}
    result, _ = live(ring, capture, method="1e", first_timeout=0.05)
    assert result.method is None and result.ended == "no data"
    assert live_writes(ring) == [START_1E, STOP_1E]


def test_both_methods_silent(capture):
    ring = fake()
    ring.mute = {0x1E, 0x69}
    result, seen = live(ring, capture, first_timeout=0.05, seconds=1.0)
    assert result.method is None and result.ended == "no data" and seen == []
    assert result.tried == ("1e", "69")
    assert live_writes(ring) == [START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted(ring)


def test_a_working_1e_stream_never_starts_69(capture):
    ring = fake(live_limit=3)
    result, _ = live(ring, capture, first_timeout=0.05, seconds=0.3)  # goes quiet after 3 packets
    assert result.method == "1e" and result.tried == ("1e",)
    assert not ring.sent(0x69) and not ring.sent(0x6A)


def test_a_stream_of_only_zeros_is_not_silence(capture):
    """An unworn ring answers with bpm 0 every second: the method works, so no fallback."""
    ring = fake(live_warmup=10_000, live_limit=15)
    result, seen = live(ring, capture, first_timeout=0.05, seconds=0.3)
    assert result.tried == ("1e",) and result.method == "1e" and result.ended == "completed"
    assert len(seen) == 15 and result.valid == () and all(s.hr.bpm == 0 for s in seen)
    assert live_writes(ring) == [START_1E, STOP_1E]
    assert not ring.sent(0x69) and not ring.sent(0x6A)


def test_unsolicited_packets_do_not_count_as_live_data(capture):
    """73 / 2f pushes during a silent 1e neither stop the fallback nor reach on_reading."""
    from fakering import LIVE_STEPS

    size_push = pkt(0x2F, 0xF4)
    ring = fake(live_limit=4)
    ring.mute = {0x1E}

    async def body(session, kw):
        async def pushes():
            while True:
                ring.push(LIVE_STEPS)
                ring.push(size_push)
                await asyncio.sleep(0.01)

        task = asyncio.ensure_future(pushes())
        try:
            return await ble.live_heart_rate(session, **kw), list(session.unsolicited)
        finally:
            task.cancel()

    (result, unsolicited), seen = live(ring, capture, body=body, first_timeout=0.08, seconds=0.5)
    assert result.tried == ("1e", "69") and result.method == "69"
    assert [s.hr.method for s in seen] == ["69"] * 4  # only real live packets reach on_reading
    assert LIVE_STEPS in unsolicited and size_push in unsolicited
    assert live_writes(ring) == [START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted(ring)


# --- a stream that dies mid-session -----------------------------------------


def test_a_stream_that_goes_silent_is_stopped_and_started_again(capture):
    ring = fake(live_limit=3, live_interval=0.005)  # every start gives three packets, then silence
    result, seen = live(ring, capture, method="1e", seconds=0.5, stall_seconds=0.08)
    assert result.ended == "completed" and result.tried == ("1e",) and result.restarts >= 2
    assert len(seen) == 3 * (result.restarts + 1)
    writes = live_writes(ring)
    assert writes == [START_1E, STOP_1E] * (result.restarts + 1)  # each start has its stop, in order
    assert_only_permitted(ring)


def test_a_stream_that_stays_dead_after_the_restart_falls_back_to_69(capture):
    ring = fake(live_limit=3, live_interval=0.005)
    seen = []

    def reading(sample):
        seen.append(sample)
        if len(seen) == 3:
            ring.mute = {0x1E}  # from now on the ring ignores 1e: the restart gets nothing

    result, _ = live(
        ring, capture, on_reading=reading, seconds=1.0, stall_seconds=0.08, first_timeout=0.08
    )
    assert result.tried == ("1e", "69") and result.method == "69" and result.restarts >= 1  # 69 goes silent too
    assert [s.hr.method for s in seen[:3]] == ["1e"] * 3 and seen[3].hr.method == "69"
    assert live_writes(ring)[:6] == [START_1E, STOP_1E, START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted(ring)


def test_a_forced_method_that_stays_dead_ends_with_no_data(capture):
    ring = fake(live_limit=3, live_interval=0.005)
    seen = []

    def reading(sample):
        seen.append(sample)
        if len(seen) == 3:
            ring.mute = {0x1E}

    result, _ = live(
        ring, capture, method="1e", on_reading=reading, seconds=1.0, stall_seconds=0.08, first_timeout=0.08
    )
    assert result.ended == "no data" and result.tried == ("1e",) and result.restarts == 1
    assert live_writes(ring) == [START_1E, STOP_1E, START_1E, STOP_1E]
    assert not ring.sent(0x69)


# --- the stop is always sent ------------------------------------------------


def _failing_stop(times):
    """body() for live(): the first `times` writes of the 1e stop packet fail."""
    failures = []

    async def body(session, kw):
        original = session._write

        async def flaky(packet):
            if packet == STOP_1E and len(failures) < times:
                failures.append(packet)
                raise RingError("Android refused to start the operation")
            await original(packet)

        session._write = flaky
        return await ble.live_heart_rate(session, **kw)

    return body, failures


def test_a_stop_that_could_not_be_written_is_tried_once_more(capture, monkeypatch):
    monkeypatch.setattr(ble, "LIVE_STOP_RETRY_PAUSE", 0)
    ring = fake(live_limit=5)
    body, failures = _failing_stop(1)
    result, _ = live(ring, capture, body=body, method="1e")
    assert result.ended == "completed" and len(failures) == 1
    assert live_writes(ring) == [START_1E, STOP_1E] and ring._live is None  # the second try got through


def test_a_stop_is_not_tried_a_third_time(capture, monkeypatch):
    monkeypatch.setattr(ble, "LIVE_STOP_RETRY_PAUSE", 0)
    ring = fake(live_limit=5)
    body, failures = _failing_stop(99)
    result, _ = live(ring, capture, body=body, method="1e")
    assert result.ended == "completed" and len(failures) == 2  # never raises, never loops
    assert live_writes(ring) == [START_1E]


@pytest.mark.parametrize("method, stop", [("1e", STOP_1E), ("69", STOP_69)])
def test_stop_is_sent_when_the_callback_raises(capture, method, stop):
    ring = fake()

    def boom(sample):
        if sample.hr.bpm:
            raise RuntimeError("display failed")

    with pytest.raises(RuntimeError, match="display failed"):
        live(ring, capture, method=method, on_reading=boom)
    assert live_writes(ring)[-1] == stop and ring.live_log[-1] == (method, "stop")
    assert ring._live is None  # the fake ring is no longer measuring
    assert_only_permitted(ring)


def test_stop_is_sent_when_the_session_is_cancelled(capture):
    ring = fake(live_interval=0.01)

    async def body(session, kw):
        task = asyncio.ensure_future(ble.live_heart_rate(session, **{**kw, "seconds": 30}))
        await asyncio.sleep(0.1)
        task.cancel()  # what Ctrl+C does to the running command
        with pytest.raises(asyncio.CancelledError):
            await task
        assert session._live is None
        return await session.battery()  # the session is usable again: the lock was released

    battery, seen = live(ring, capture, body=body)
    assert battery.percent == 87 and seen
    assert live_writes(ring)[:1] == [START_1E]
    assert live_writes(ring)[-2:] == [STOP_1E, protocol.battery_request()]


def test_stop_is_sent_when_a_keepalive_write_fails(capture):
    ring = fake()

    async def body(session, kw):
        original = session._write

        async def flaky(packet):
            if packet == CONT_1E:
                raise RingError("write failed")
            await original(packet)

        session._write = flaky
        with pytest.raises(RingError, match="write failed"):
            await ble.live_heart_rate(session, **kw)

    live(ring, capture, body=body, method="1e")
    assert live_writes(ring) == [START_1E, STOP_1E]


def test_disconnect_ends_the_session_early_and_sends_nothing_more(capture):
    ring = fake(live_interval=0.01)

    async def body(session, kw):
        asyncio.get_running_loop().call_later(0.1, ring.drop)
        started = asyncio.get_running_loop().time()
        result = await ble.live_heart_rate(session, **{**kw, "seconds": 30})
        assert asyncio.get_running_loop().time() - started < 5
        return result

    result, seen = live(ring, capture, body=body)
    assert result.ended == "disconnected" and result.method == "1e" and seen
    assert result.samples == tuple(seen)
    assert live_writes(ring) == [START_1E]  # no stop: there is nobody to send it to


def test_other_requests_wait_until_the_stop_has_been_sent(capture):
    """One thing at a time: a battery request made during a live session goes out after the stop."""
    ring = fake(live_limit=5)

    async def body(session, kw):
        live_task = asyncio.ensure_future(ble.live_heart_rate(session, **kw))
        await asyncio.sleep(0.05)
        battery = await session.battery()
        return await live_task, battery

    (result, battery), _ = live(ring, capture, body=body, method="1e", seconds=0.3)
    assert battery.percent == 87 and result.ended == "completed"
    assert live_writes(ring) == [START_1E, STOP_1E, protocol.battery_request()]


def test_bad_arguments_send_nothing(capture):
    for kw in ({"method": "a1"}, {"method": "6a"}, {"seconds": 0}, {"seconds": -1}):
        ring = fake()
        with pytest.raises(ValueError):
            live(ring, capture, **kw)
        assert live_writes(ring) == []


def test_live_code_adds_no_write_path():
    source = inspect.getsource(ble.live_heart_rate) + inspect.getsource(ble._live_stop)
    assert "write_gatt_char" not in source and "_write_bigdata" not in source
    assert inspect.getsource(ble).count("write_gatt_char(") == 2
    # every packet it writes comes from one of the three builders
    assert source.count("session._write(") == 4
    assert source.count("session._write(protocol.live_hr_") == 4
    assert "1e 33" not in source and "0x33" not in source


def test_live_packets_outside_a_session_are_just_unsolicited(capture):
    ring = fake()

    async def body(session, kw):
        ring.push(pkt(0x1E, 70))
        await asyncio.sleep(0.01)
        return list(session.unsolicited)

    unsolicited, _ = live(ring, capture, body=body)
    assert pkt(0x1E, 70) in unsolicited and live_writes(ring) == []


# --- the `live` command -----------------------------------------------------


@pytest.fixture
def ring(monkeypatch):
    monkeypatch.setattr(ble, "SETTLE_DELAY", 0)
    monkeypatch.setattr(ble, "HANDSHAKE_TIMEOUT", 0.01)
    monkeypatch.setattr(ble, "DRAIN_QUIET", 0)
    monkeypatch.setattr(ble, "LIVE_FALLBACK_PAUSE", 0)
    ring = fake(live_limit=12)
    monkeypatch.setattr(ble, "_bleak_client", ring.factory)
    return ring


def run_cli(tmp_path, *argv):
    return cli.main(["--capture-dir", str(tmp_path / "cap"), "--db", str(tmp_path / "r.sqlite"), *argv])


def test_parse_live():
    parse = cli.build_parser().parse_args
    args = parse(["live", ADDR])
    assert (args.target, args.seconds, args.method, args.store) == (ADDR, 60.0, "auto", False)
    args = parse(["live", "A", "--seconds", "15", "--method", "69", "--store"])
    assert (args.seconds, args.method, args.store) == (15.0, "69", True)
    assert parse(["live", "A", "--method", "1e"]).method == "1e"
    for bad in (
        ["live"],
        ["live", ADDR, "--method", "a1"],
        ["live", ADDR, "--method", "hrv"],
        ["live", ADDR, "--seconds", "0"],
        ["live", ADDR, "--seconds", "-5"],
        ["live", ADDR, "--seconds", "x"],
        ["live", ADDR, "--raw", "1e33"],
        ["live", ADDR, "--type", "3"],
    ):
        with pytest.raises(SystemExit):
            parse(bad)


def test_main_live(tmp_path, capsys, ring):
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3") == 0
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert "Battery before: 87%" in lines[0]
    readings = [line for line in lines if " s  " in line]
    assert len(readings) == 12
    assert readings[0].endswith("...") and readings[1].endswith("...") and readings[2].endswith(" 60 bpm")
    assert "Method that worked:  1e (real-time stream)" in out
    assert "First value after:" in out
    assert "Readings:            10 with a value, 2 without" in out
    assert "Min / avg / max:     60 / 64.5 / 69 bpm" in out
    assert "Error replies:       none" in out
    assert "Battery:             87% before, 87% after" in out
    assert "Methods tried" not in out and "Stored" not in out and "Capture: " in out
    sent = ring.sent()
    assert sent == [HANDSHAKE, RAW_STOP, protocol.battery_request(), START_1E, STOP_1E, protocol.battery_request()]
    assert not (tmp_path / "r.sqlite").exists()  # nothing is stored without --store


def test_main_live_store(tmp_path, capsys, ring):
    before = datetime.datetime.now(datetime.timezone.utc)
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3", "--store") == 0
    out = capsys.readouterr().out
    assert 'Stored 10 readings as "hr_live".' in out and f"Database: {tmp_path / 'r.sqlite'}" in out
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        assert device["address"] == ADDR and device["hardware"] == "RT09CR2_V3.0"
        rows = store.samples(device["id"], cli.LIVE_METRIC)
        assert store.samples(device["id"]) == rows  # nothing else, and not as "hr"
        assert store.daily_summary(device["id"], datetime.date.today())["hr_count"] == 0
        assert store.coverage(device["id"])["hr_live"]["count"] == 10
    assert [r["value"] for r in rows] == [float(v) for v in range(60, 70)]  # the zeros are not stored
    assert all(r["duration_s"] == 1 and r["sync_run_id"] is None for r in rows)
    after = datetime.datetime.now(datetime.timezone.utc)
    from colmi_ring_tools.store import parse_utc

    assert all(before <= parse_utc(r["start_utc"]) <= after for r in rows)


def test_main_live_falls_back_and_reports_it(tmp_path, capsys, ring):
    ring.refuse = {0x1E}
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3") == 0
    out = capsys.readouterr().out
    assert "Method that worked:  69 (measurement session)" in out
    assert "Error replies:       " + pkt(0x9E, 0xEE).hex() in out
    assert "Methods tried:       1e, 69" in out
    assert [p for p in ring.sent() if p in SIX] == [START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted_cli(ring)


def assert_only_permitted_cli(ring):
    allowed = SIX | {HANDSHAKE, RAW_STOP, protocol.battery_request()}
    assert all(data in allowed and uuid == protocol.CHAR_WRITE_V1 for uuid, data in ring.writes)


def test_main_live_with_no_value_fails_plainly(tmp_path, capsys, ring, monkeypatch):
    monkeypatch.setattr(ble, "LIVE_FIRST_TIMEOUT", 0.05)
    ring.mute = {0x1E, 0x69}
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.5", "--store") == 1
    out = capsys.readouterr().out
    assert "Method that worked:  none" in out and "No heart-rate value arrived" in out
    assert 'Stored 0 readings as "hr_live".' in out
    assert [p for p in ring.sent() if p in SIX] == [START_1E, STOP_1E, START_69, STOP_69]
    assert_only_permitted_cli(ring)


def test_main_live_stops_the_ring_when_printing_fails(tmp_path, capsys, ring, monkeypatch):
    def broken(sample):
        raise OSError("console gone")

    monkeypatch.setattr(cli, "format_live_line", broken)
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3") == 1
    captured = capsys.readouterr()
    assert "console gone" in captured.err and "Ended before the time was up." in captured.out
    assert ring.sent()[-1] == STOP_1E and ring._live is None


def test_main_live_store_keeps_the_readings_of_a_session_cut_short(tmp_path, capsys, ring, monkeypatch):
    """Ctrl+C or a failure mid-session: what was measured is still stored."""
    real = cli.format_live_line
    shown = []

    def breaks_at_the_sixth(sample):
        shown.append(sample)
        if len(shown) == 6:
            raise OSError("console gone")
        return real(sample)

    monkeypatch.setattr(cli, "format_live_line", breaks_at_the_sixth)
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3", "--store") == 1
    out = capsys.readouterr().out
    assert "Ended before the time was up." in out and 'Stored 4 readings as "hr_live".' in out
    assert ring.sent()[-1] == STOP_1E and ring._live is None
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        rows = store.samples(device["id"], cli.LIVE_METRIC)
    assert [r["value"] for r in rows] == [60.0, 61.0, 62.0, 63.0]  # packets 3-6; the two zeros are not stored


def test_main_live_without_store_stores_nothing_when_cut_short(tmp_path, capsys, ring, monkeypatch):
    def broken(sample):
        raise OSError("console gone")

    monkeypatch.setattr(cli, "format_live_line", broken)
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3") == 1
    assert "Stored" not in capsys.readouterr().out and not (tmp_path / "r.sqlite").exists()


def test_only_a_plausible_value_is_a_heart_rate():
    assert (protocol.LIVE_HR_MIN_BPM, protocol.LIVE_HR_MAX_BPM) == (20, 250)
    cases = ((0, False), (1, False), (3, False), (19, False), (20, True), (72, True), (250, True), (251, False), (255, False))
    for bpm, valid in cases:
        assert protocol.LiveHr("1e", bpm, None).valid is valid, bpm
        assert protocol.LiveHr("69", bpm, 0).valid is valid, bpm
        assert protocol.LiveHr("69", bpm, 1).valid is False and protocol.LiveHr("69", bpm, 2).valid is False
    # an echoed keep-alive (1e 03) parses, but is not a heart rate
    echoed = protocol.parse_live_hr(protocol.live_hr_continue("1e"))
    assert echoed == protocol.LiveHr("1e", 3, None) and not echoed.valid
    line = cli.format_live_line(ble.LiveSample(echoed, 100.0, 5.0))
    assert line == "   5.0 s    3 bpm  (not a heart rate, ignored)"


def test_an_implausible_value_is_not_stored(tmp_path, capsys, ring):
    ring.live_bpm = lambda n: (0, 3, 255, 70, 71)[n % 5]
    assert run_cli(tmp_path, "live", ADDR, "--seconds", "0.3", "--store") == 0
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        values = {r["value"] for r in store.samples(device["id"], cli.LIVE_METRIC)}
    assert values == {70.0, 71.0}


def test_live_formatting():
    def sample(method, bpm, error, elapsed):
        return ble.LiveSample(protocol.LiveHr(method, bpm, error), 100.0 + elapsed, elapsed)

    assert cli.format_live_line(sample("1e", 0, None, 1.04)) == "   1.0 s  ..."
    assert cli.format_live_line(sample("1e", 72, None, 12.5)) == "  12.5 s   72 bpm"
    assert cli.format_live_line(sample("69", 0, 1, 3.0)) == "   3.0 s  ...  (worn incorrectly)"
    assert cli.format_live_line(sample("69", 110, 0, 61.0)) == "  61.0 s  110 bpm"
    text = cli.format_live_summary(
        [sample("69", 0, 1, 1.0), sample("69", 70, 0, 14.0), sample("69", 80, 0, 15.0)],
        ["9eee" + "00" * 13 + "8c"],
        "disconnected",
    )
    assert "Method that worked:  69 (measurement session)" in text
    assert "First value after:   14.0 s" in text
    assert "Readings:            2 with a value, 1 without" in text
    assert "Min / avg / max:     70 / 75.0 / 80 bpm" in text
    assert "error flag (worn incorrectly / temporary): 1" in text
    assert "Error replies:       9eee" in text and "disconnected" in text
    empty = cli.format_live_summary([])
    assert "Method that worked:  none" in empty and "none with a value (0 packets" in empty
