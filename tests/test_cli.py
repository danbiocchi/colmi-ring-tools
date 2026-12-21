"""CLI and RingSession tests. No Bluetooth: a fake client stands in for BleakClient."""

import asyncio
import datetime
import inspect
from types import SimpleNamespace

import pytest

from fakering import FakeRing, big
from colmi_ring_tools import ble, cli, history, protocol
from colmi_ring_tools.ble import FoundRing, RingError, RingSession
from colmi_ring_tools.capture import CaptureLog, read_capture
from colmi_ring_tools.store import Store

ADDR = "AA:BB:CC:DD:EE:FF"


def pkt(*head: int) -> bytes:
    """A 16-byte received packet with a correct checksum (any opcode; receive side only)."""
    body = bytes(head).ljust(15, b"\x00")
    return body + bytes([sum(body) & 0xFF])


BATTERY_REPLY = pkt(0x03, 87, 1)
RAW_STOP = protocol.raw_stop()  # a1 05: sent once right after every connect (clears a stuck raw mode)
CONNECT_WRITES = [protocol.phone_name_request(), RAW_STOP]  # what every connect sends
CAPS_REPLY = pkt(0x01, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0x20, 0, 0x30)


class FakeServices:
    def __init__(self, uuids):
        self.uuids = set(uuids)

    def get_characteristic(self, uuid):
        return SimpleNamespace(uuid=uuid) if uuid in self.uuids else None


ALL_CHARS = (
    protocol.CHAR_WRITE_V1,
    protocol.CHAR_NOTIFY_V1,
    protocol.CHAR_WRITE_V2,
    protocol.CHAR_NOTIFY_V2,
    protocol.CHAR_HW_REV,
    protocol.CHAR_FW_REV,
)


class FakeClient:
    """replies: opcode -> packets notified (in order) right after that opcode is written."""

    def __init__(self, chars=ALL_CHARS, replies=None, connect_error=None):
        self.services = FakeServices(chars)
        self.replies = replies or {}
        self.connect_error = connect_error
        self.writes = []
        self.notify = {}
        self.name = "R09_0605"
        self.disconnected = False

    def factory(self, address, **kwargs):
        self.address = address
        self.kwargs = kwargs
        return self

    async def connect(self):
        if self.connect_error:
            raise self.connect_error

    async def disconnect(self):
        self.disconnected = True

    async def read_gatt_char(self, uuid):
        return {
            protocol.CHAR_HW_REV: b"RT09_V3.1\x00",
            protocol.CHAR_FW_REV: b"RT09_3.10.21_251107",
        }[uuid]

    async def start_notify(self, uuid, callback):
        self.notify[uuid] = callback

    async def write_gatt_char(self, uuid, data, response=None):
        self.writes.append((uuid, bytes(data), response))
        for reply in self.replies.get(data[0], []):
            self.push(reply)

    def push(self, data, uuid=protocol.CHAR_NOTIFY_V1):
        asyncio.get_running_loop().call_soon(
            self.notify[uuid], SimpleNamespace(uuid=uuid), bytearray(data)
        )


@pytest.fixture
def capture(tmp_path):
    with CaptureLog(tmp_path, "test") as log:
        yield log


def session(client, capture, **kw):
    kw.setdefault("drain_quiet", 0)
    return RingSession(
        ADDR, capture, client_factory=client.factory, settle_delay=0, handshake_timeout=0.01, **kw
    )


def run(coro):
    return asyncio.run(coro)


# --- argument parsing -------------------------------------------------------


def test_parse_scan():
    args = cli.build_parser().parse_args(["scan", "--timeout", "3", "--all"])
    assert (args.command, args.timeout, args.all_devices) == ("scan", 3.0, True)


def test_parse_globals_and_info():
    args = cli.build_parser().parse_args(
        ["--capture-dir", "x", "--session", "first", "-v", "info", "R09_0605", ADDR]
    )
    assert args.capture_dir == "x" and args.session == "first" and args.verbose
    assert args.targets == ["R09_0605", ADDR] and not args.all_rings
    assert cli.build_parser().parse_args(["info", "--all-rings"]).all_rings


def test_parse_single_ring_commands():
    for command in ("battery", "find", "set-time"):
        assert cli.build_parser().parse_args([command, ADDR]).target == ADDR
    args = cli.build_parser().parse_args(["monitor", ADDR, "--seconds", "5"])
    assert args.seconds == 5.0
    assert cli.build_parser().parse_args(["monitor", ADDR]).seconds == 60.0


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["battery"],
        ["bogus"],
        # `raw RING` shows the raw sensor stream; it is not a "send raw hex" command
        ["raw"],
        ["raw", ADDR, "ff6666"],
        ["raw", ADDR, "--hex", "ff6666"],
        ["send", "7f"],
        ["reset", ADDR],
    ],
)
def test_parse_rejects(argv):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


def test_no_dangerous_subcommands():
    sub = next(a for a in cli.build_parser()._actions if a.dest == "command")
    assert set(sub.choices) == {
        "scan", "info", "battery", "find", "set-time", "monitor",
        "sync", "settings", "summary", "label", "live", "raw", "measure", "sensors-off",
    }


def test_parse_step2_commands():
    parse = cli.build_parser().parse_args
    args = parse(["--db", "x.sqlite", "sync", "A"])
    assert (args.db, args.target, args.days) == ("x.sqlite", "A", 7)
    assert parse(["sync", ADDR, "--days", "2"]).days == 2
    args = parse(["settings", ADDR])
    assert not args.enable_all and args.hr_interval == 5
    args = parse(["settings", ADDR, "--enable-all", "--hr-interval", "10"])
    assert args.enable_all and args.hr_interval == 10
    args = parse(["summary", "--all", "--date", "2026-11-30", "--days", "3"])
    assert args.all_rings and args.target is None and (args.date, args.days) == ("2026-11-30", 3)
    assert parse(["summary", "A"]).days == 1
    args = parse(["label", ADDR, "A"])
    assert (args.address, args.label) == (ADDR, "A")


@pytest.mark.parametrize(
    "argv",
    [
        ["sync", ADDR, "--days", "8"],
        ["sync", ADDR, "--days", "-1"],
        ["settings", ADDR, "--hr-interval", "7"],
        ["settings", ADDR, "--hr-interval", "0"],
        ["settings", ADDR, "--disable-all"],
        ["settings", ADDR, "--set", "16020105"],
        ["label", ADDR],
    ],
)
def test_parse_rejects_step2(argv):
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


# --- name resolution --------------------------------------------------------

RINGS = [
    FoundRing("11:11:11:11:11:11", "R09_0605", -50, "R09"),
    FoundRing("22:22:22:22:22:22", "R09_1A2B", -60, "R09"),
    FoundRing("33:33:33:33:33:33", "COLMI R12_0777", -70, "R12"),
    FoundRing("44:44:44:44:44:44", None, -80, None),
]


def test_looks_like_address():
    assert cli.looks_like_address(ADDR) and cli.looks_like_address("aa-bb-cc-dd-ee-0f")
    assert not cli.looks_like_address("R09_0605") and not cli.looks_like_address("0605")


def test_dashed_address_is_normalised_without_scanning():
    # Windows shows AA-BB-..; bleak only matches the colon form.
    ring = run(cli._resolve("aa-bb-cc-dd-ee-0f"))
    assert ring.address == "AA:BB:CC:DD:EE:0F"
    assert run(cli._resolve(ADDR)).address == ADDR


def test_resolve_target():
    assert cli.resolve_target("0605", RINGS).address == "11:11:11:11:11:11"
    assert cli.resolve_target("r09_1a2b", RINGS).address == "22:22:22:22:22:22"
    assert cli.resolve_target("R12", RINGS).model == "R12"


def test_resolve_target_errors():
    with pytest.raises(RingError, match="more than one"):
        cli.resolve_target("R09", RINGS)
    with pytest.raises(RingError, match="QRing"):
        cli.resolve_target("9999", RINGS)
    with pytest.raises(RingError, match="no rings at all"):
        cli.resolve_target("0605", [])


# --- formatting -------------------------------------------------------------


def test_markdown_row():
    info = {
        "name": "R09_0605",
        "address": ADDR,
        "model": "R09",
        "hardware": "RT09_V3.1",
        "firmware": "RT09_3.10.21_251107",
        "battery": protocol.BatteryInfo(87, False),
        "capabilities": protocol.parse_set_time_reply(CAPS_REPLY),
    }
    row = cli.format_markdown_row(info, label="A")
    cells = [c.strip() for c in row.strip("|").split("|")]
    assert len(cells) == 8  # Label, Model, name, address, hardware, firmware, Size, capability flags
    assert cells[:7] == ["A", "R09", "R09_0605", ADDR, "RT09_V3.1", "RT09_3.10.21_251107", ""]
    assert cells[7] == f"temperature, realtek, hrv, stress (`{CAPS_REPLY.hex()}`)"


def test_markdown_row_with_missing_values():
    row = cli.format_markdown_row(
        {
            "name": None,
            "address": ADDR,
            "model": None,
            "hardware": None,
            "firmware": None,
            "battery": None,
            "capabilities": None,
        }
    )
    assert row == f"|  | ? |  | {ADDR} | ? | ? |  | no reply |"


def test_format_info_and_scan():
    text = cli.format_info(
        {
            "name": "R09_0605",
            "address": ADDR,
            "model": "R09",
            "hardware": None,
            "firmware": "fw",
            "battery": protocol.BatteryInfo(40, True),
            "capabilities": None,
        }
    )
    assert "40%" in text and "Charging:     yes" in text and "no reply" in text
    assert "R09_0605" in cli.format_scan(RINGS) and "(no name)" in cli.format_scan(RINGS)


# --- scan -------------------------------------------------------------------


def adv(address, name, rssi):
    return (
        SimpleNamespace(address=address, name=name),
        SimpleNamespace(local_name=name, rssi=rssi),
    )


def test_scan_filters_and_retries():
    calls = []

    async def discover(timeout):
        calls.append(timeout)
        if len(calls) < 3:
            return {}
        return {
            "a": adv("A", "R09_0605", -70),
            "b": adv("B", "Some TV", -40),
            "c": adv("C", "R11_1234", -50),
        }

    retries = []
    rings = run(
        ble.scan(timeout=1.5, discover=discover, on_retry=lambda n, total: retries.append((n, total)))
    )
    assert calls == [1.5, 1.5, 1.5]
    assert retries == [(2, 3), (3, 3)]  # the caller is told about every extra attempt
    assert [(r.name, r.model) for r in rings] == [("R11_1234", "R12"), ("R09_0605", "R09")]


def test_scan_all_devices_and_gives_up():
    async def discover(timeout):
        return {"b": adv("B", "Some TV", -40), "n": adv("N", None, -90)}

    assert len(run(ble.scan(all_devices=True, discover=discover))) == 2
    calls = []

    async def nothing(timeout):
        calls.append(1)
        return {}

    assert run(ble.scan(discover=nothing)) == [] and len(calls) == 3


def test_scan_radio_off():
    async def discover(timeout):
        err = OSError("radio")
        err.winerror = ble.WINERROR_RADIO_OFF
        raise err

    with pytest.raises(RingError, match="Bluetooth is off"):
        run(ble.scan(discover=discover))


# --- RingSession ------------------------------------------------------------


def test_connect_handshake(capture):
    client = FakeClient()

    async def go():
        async with session(client, capture) as ring:
            return ring.hardware, ring.firmware, ring.name, ring.write_char, list(ring.notify_chars)

    hw, fw, name, write_char, notify = run(go())
    assert (hw, fw, name) == ("RT09_V3.1", "RT09_3.10.21_251107", "R09_0605")
    assert write_char == protocol.CHAR_WRITE_V1
    assert notify == [protocol.CHAR_NOTIFY_V1, protocol.CHAR_NOTIFY_V2]
    # the introduction, then the raw stop (a1 05) that clears a stuck raw mode; both without response
    assert client.writes == [(protocol.CHAR_WRITE_V1, packet, False) for packet in CONNECT_WRITES]
    assert client.kwargs["timeout"] == 20.0 and client.disconnected


def test_odd_length_packet_is_not_taken_as_the_reply(capture):
    # A big-data frame that happens to start with 0x03 must not reach parse_battery.
    odd = bytes([0x03, 0x01, 0x02, 0x03, 0x04])
    client = FakeClient(replies={0x03: [odd, BATTERY_REPLY]})

    async def go():
        async with session(client, capture) as ring:
            return await ring.battery(), list(ring.unsolicited)

    battery, unsolicited = run(go())
    assert battery == protocol.BatteryInfo(87, True)
    assert odd in unsolicited
    assert not ble._answers(odd, 0x03) and not ble._answers(b"", 0x03)
    assert ble._answers(BATTERY_REPLY, 0x03)


def test_cancel_during_setup_disconnects(capture):
    # Ctrl+C while waiting in setup: __aexit__ never runs, so connect() must release the ring.
    client = FakeClient()
    ring = RingSession(
        ADDR, capture, client_factory=client.factory, settle_delay=30, handshake_timeout=0.01
    )

    async def go():
        task = asyncio.create_task(ring.connect())
        await asyncio.sleep(0.05)  # now inside the settle sleep
        assert not client.disconnected
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(go())
    assert client.disconnected
    assert client.writes == []  # nothing was sent
    capture.close()
    notes = [r.get("note") for r in read_capture(capture.path)]
    assert "setup interrupted" in notes and "disconnected" in notes


def test_v2_only_ring_is_refused_and_nothing_is_written(capture):
    # Safety rule: the big-data characteristic gets the three big-data requests
    # and nothing else, so a ring without the V1 write characteristic is refused.
    client = FakeClient(chars=(protocol.CHAR_WRITE_V2, protocol.CHAR_NOTIFY_V2))
    with pytest.raises(RingError, match="only the big-data service"):
        run(session(client, capture).connect())
    assert client.writes == [] and client.disconnected


def test_missing_device_info_is_not_fatal(capture):
    client = FakeClient(chars=(protocol.CHAR_WRITE_V1, protocol.CHAR_NOTIFY_V1))

    async def go():
        async with session(client, capture) as ring:
            return ring.hardware, ring.firmware, ring.write_char, ring.notify_chars

    assert run(go()) == (None, None, protocol.CHAR_WRITE_V1, [protocol.CHAR_NOTIFY_V1])


def test_each_write_method_is_bound_to_its_own_characteristic(capture):
    # Even if the attributes are tampered with, a 16-byte command cannot go to
    # the big-data characteristic and a big-data request cannot go to V1.
    assert "write_gatt_char(protocol.CHAR_WRITE_V1," in inspect.getsource(RingSession._write)
    assert "write_gatt_char(protocol.CHAR_WRITE_V2," in inspect.getsource(RingSession._write_bigdata)
    client = FakeClient()

    async def go():
        async with session(client, capture) as ring:
            ring.write_char = protocol.CHAR_WRITE_V2
            with pytest.raises(RingError):
                await ring.battery()
            ring.write_char = protocol.CHAR_WRITE_V1
            ring.bigdata_char = protocol.CHAR_WRITE_V1
            with pytest.raises(RingError):
                await ring.bigdata_request(protocol.BIGDATA_SLEEP, 0x27, timeout=0.01)

    run(go())
    assert [w[1] for w in client.writes] == CONNECT_WRITES


def test_no_command_characteristic(capture):
    client = FakeClient(chars=(protocol.CHAR_HW_REV,))
    with pytest.raises(RingError, match="no ring command characteristic"):
        run(session(client, capture).connect())
    assert client.writes == [] and client.disconnected


def test_connect_failure_messages(capture):
    with pytest.raises(RingError, match="QRing"):
        run(session(FakeClient(connect_error=TimeoutError()), capture).connect())
    err = OSError("x")
    err.winerror = ble.WINERROR_RADIO_OFF
    with pytest.raises(RingError, match="Bluetooth is off"):
        run(session(FakeClient(connect_error=err), capture).connect())
    notes = [r["note"] for r in read_capture(capture.path) if r["dir"] == "event"]
    assert any(n.startswith("connect failed") for n in notes)


@pytest.mark.parametrize(
    "bad",
    [
        pkt(0x7F, 1, 2),  # not a command on RT09CR2_3.00.03 (firmware doc 02 section 4): unknown, so refused
        pkt(0x80),  # the same: unknown, so refused
        pkt(0xFF, 0x66, 0x66),  # factory reset
        pkt(0x08, 0x01),  # power off
        pkt(0xA1, 0x05, 0x01),  # raw: only a1 04 04, a1 04, a1 05 and a1 02 (nothing after them)
        pkt(0xA1, 0x05, 0x00, 0x01),
        pkt(0xA1, 0x06),  # what a1 02 undoes; never sent
        pkt(0xA1, 0x01),  # wipes the stored history (firmware doc 02 section 5.7)
        pkt(0xA1, 0x03),
        pkt(0x1E, 0x33),  # another client's keep-alive bug
        pkt(0x1E, 0x04),
        pkt(0x69, 0x02, 0x01),  # blood-pressure measurement
        pkt(0x69, 0x07, 0x01),  # ECG
        pkt(0x69, 0x09, 0x01),  # blood sugar
        pkt(0x69, 0x0C, 0x01),
        pkt(0x6A, 0x02),
        pkt(0x00),
    ],
)
def test_write_guard_refuses_opcodes(capture, bad):
    client = FakeClient()

    async def go():
        async with session(client, capture) as ring:
            with pytest.raises(protocol.UnsafeOpcodeError):
                await ring._write(bad)
            with pytest.raises(protocol.UnsafeOpcodeError):
                await ring.request(bad, bad[0], timeout=0.01)

    run(go())
    assert [w[1] for w in client.writes] == CONNECT_WRITES
    assert not any(r["dir"] == "tx" and r["hex"] == bad.hex() for r in read_capture(capture.path))


def test_write_guard_refuses_every_non_allowlisted_opcode(capture):
    client = FakeClient()

    async def go():
        async with session(client, capture) as ring:
            for op in range(256):
                if op in protocol.ALLOWED_OPCODES:
                    continue
                with pytest.raises(protocol.UnsafeOpcodeError):
                    await ring._write(pkt(op))

    run(go())
    assert [w[1] for w in client.writes] == CONNECT_WRITES


def test_write_guard_refuses_bad_shape(capture):
    client = FakeClient()
    good = protocol.battery_request()

    async def go():
        async with session(client, capture) as ring:
            for bad in (good[:15], good + b"\x00", b"", good[:15] + b"\x99", "03" * 8, None):
                with pytest.raises(ValueError):
                    await ring._write(bad)

    run(go())
    assert [w[1] for w in client.writes] == CONNECT_WRITES


def test_the_two_guarded_methods_are_the_only_callers_of_write_gatt_char():
    from colmi_ring_tools import sync

    assert inspect.getsource(ble).count("write_gatt_char(") == 2
    for method, validator in (
        (RingSession._write, "protocol.is_permitted_v1(packet)"),
        (RingSession._write_bigdata, "protocol.is_permitted_v2(data)"),
    ):
        source = inspect.getsource(method)
        assert source.count("write_gatt_char(") == 1
        assert source.index(validator) < source.index("write_gatt_char(")
    assert "write_gatt_char" not in inspect.getsource(cli)
    assert "write_gatt_char" not in inspect.getsource(sync)
    assert "._write" not in inspect.getsource(sync) and "._write" not in inspect.getsource(cli)


WRONG_SHAPES = [
    pkt(0x16, 0x03),  # auto-HR: neither read nor write
    pkt(0x16, 0x02, 0x01, 7),  # interval not a multiple of 5
    pkt(0x16, 0x02, 0x03, 5),
    pkt(0x16, 0x02, 0x01, 5, 0, 0, 0, 0, 1),  # longer record
    pkt(0x2C, 0x05),
    pkt(0x2C, 0x02, 0x02),
    pkt(0x36, 0x02, 0x01, 0x01),
    pkt(0x38, 0x02, 0x01, 0x0A, 0x60),  # vendor-only HRV form
    pkt(0x3A, 0x01, 0x01),
    pkt(0x3A, 0x03, 0x03),
    pkt(0x43, 0x08, 0x0F, 0x00, 0x5F, 0x01),
    pkt(0x43, 0x00),
    pkt(0x39, 0x07),
    pkt(0x39, 0x01, 0x01),
    pkt(0x37, 0x01),  # vendor-only stress paging
    pkt(0x21, 0x02),  # goals write
    pkt(0x03, 0x01),
    pkt(0x50, 0x55),
    pkt(0x01),  # set-time without a date
    pkt(0x05, 0x04),  # display
    pkt(0x0A, 0x02),  # profile
    pkt(0x69, 0x01),  # 69 01 00: the vendor app's start form
    pkt(0x69, 0x01, 0x02),
    pkt(0x69, 0x02, 0x01),  # blood pressure
    pkt(0x69, 0x03),  # SpO2 with the vendor app's start form (69 03 00)
    pkt(0x69, 0x03, 0x25),
    pkt(0x69, 0x0A, 0x02),  # HRV with an action byte that is not start / continue
    pkt(0x69, 0x0B, 0x01, 0x01),
    pkt(0x69, 0x07, 0x01),  # ECG
    pkt(0x69, 0x09, 0x01),  # blood sugar
    pkt(0x6A, 0x03, 0x01),
    pkt(0xA1),
    pkt(0xA1, 0x01),
    pkt(0xA1, 0x03),
    pkt(0xA1, 0x05, 0x01),
    pkt(0xA1, 0x05, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x01),
    pkt(0xA1, 0x05, 0x05),
    pkt(0xA1, 0x06),
    pkt(0xA1, 0x04, 0x01),
    pkt(0xA1, 0x02, 0x00, 0x01),
    pkt(0x69, 0x01, 0x01, 0x01),
    pkt(0x6A),
    pkt(0x6A, 0x02),
    pkt(0x6A, 0x01, 0x00, 0x01),
    pkt(0x1E),
    pkt(0x1E, 0x04),
    pkt(0x1E, 0x33),
    pkt(0x1E, 0x01, 0x01),
    pkt(0x72),
    pkt(0xBC, 0x27, 0x01, 0x00, 0xFF, 0x00, 0xFF),  # a big-data request as a 16-byte command
]


def test_write_guard_refuses_wrong_shapes_of_listed_opcodes(capture):
    client = FakeClient()

    async def go():
        async with session(client, capture) as ring:
            for bad in WRONG_SHAPES:
                assert protocol.verify_packet(bad)
                with pytest.raises(protocol.UnsafeOpcodeError):
                    await ring._write(bad)
                with pytest.raises(protocol.UnsafeOpcodeError):
                    await ring.request(bad, bad[0], timeout=0.01)
                with pytest.raises(protocol.UnsafeOpcodeError):
                    await ring.collect(bad, bad[0], history.StressCollector(datetime.date(2026, 11, 30)))

    run(go())
    assert [w[1] for w in client.writes] == CONNECT_WRITES
    tx = [r["hex"] for r in read_capture(capture.path) if r["dir"] == "tx"]
    assert tx == [packet.hex() for packet in CONNECT_WRITES]


def test_write_guard_passes_every_step2_builder(capture):
    client = FakeClient()
    day = datetime.date(2026, 11, 30)
    good = [
        protocol.hr_history_request(day),
        protocol.activity_history_request(7),
        protocol.stress_history_request(),
        protocol.hrv_history_request(6),
        protocol.goals_read_request(),
        protocol.setting_write_request("hr", True, 5),
        protocol.setting_write_request("temperature", True),
    ] + [protocol.setting_read_request(kind) for kind in protocol.SETTING_KINDS]

    async def go():
        async with session(client, capture) as ring:
            for packet in good:
                await ring._write(packet)

    run(go())
    assert [w[1] for w in client.writes[2:]] == good
    assert all(w[0] == protocol.CHAR_WRITE_V1 for w in client.writes)


def test_bigdata_guard_passes_exactly_three_byte_strings(capture):
    client = FakeClient()
    good = [protocol.BIGDATA_SLEEP, protocol.BIGDATA_SPO2, protocol.BIGDATA_TEMPERATURE]
    bad = [
        bytes.fromhex("bc270200ff00ff"),
        bytes.fromhex("bc2501003e8106"),
        bytes.fromhex("bc2c0100ff00ff"),  # alarms
        bytes.fromhex("bc770100ff00ff"),
        bytes.fromhex("bc270100ff00ff00"),
        bytes.fromhex("bc270100ff00"),
        protocol.battery_request(),  # a permitted 16-byte command is still not a big-data request
        pkt(0xFF, 0x66, 0x66),
        b"",
        "bc270100ff00ff",
        None,
    ] + [bytes([0xBC, kind, 1, 0, 0xFF, 0, 0xFF]) for kind in range(256) if kind not in (0x27, 0x2A)]

    async def go():
        async with session(client, capture) as ring:
            for data in bad:
                with pytest.raises(protocol.UnsafeOpcodeError):
                    await ring._write_bigdata(data)
                with pytest.raises(protocol.UnsafeOpcodeError):
                    await ring.bigdata_request(data, 0x27, timeout=0.01)
            for data in good:
                await ring._write_bigdata(data)

    run(go())
    assert client.writes[2:] == [(protocol.CHAR_WRITE_V2, data, False) for data in good]


def test_bigdata_needs_the_v2_characteristics(capture):
    client = FakeClient(chars=(protocol.CHAR_WRITE_V1, protocol.CHAR_NOTIFY_V1))

    async def go():
        async with session(client, capture) as ring:
            assert ring.bigdata_char is None
            with pytest.raises(RingError, match="no big-data"):
                await ring.bigdata_request(protocol.BIGDATA_SLEEP, 0x27, timeout=0.01)

    run(go())
    assert [w[1] for w in client.writes] == CONNECT_WRITES


class Collector:
    """Minimal collector: done after `need` packets."""

    def __init__(self, need):
        self.need = need
        self.fed = []

    @property
    def done(self):
        return len(self.fed) >= self.need

    def feed(self, packet):
        self.fed.append(packet)


def test_collect_feeds_only_matching_packets(capture):
    stress = [pkt(0x37, 0x00, 5, 0x1E), pkt(0x37, 0x01), pkt(0x37, 0x02)]
    live, size, stale = pkt(0x73, 0x12), pkt(0x2F, 0xF1), pkt(0x15, 0x05, 60)
    odd = b"\x37\x01\x02"
    client = FakeClient(replies={0x37: [stress[0], live, stale, odd, stress[1], size, stress[2]]})
    raw = []

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            ring.on_raw = lambda direction, char, data: raw.append((direction, char, data))
            collector = Collector(3)
            done = await ring.collect(protocol.stress_history_request(), 0x37, collector, timeout=1)
            return done, collector.fed, list(ring.unsolicited), ring.last_collect_packets

    done, fed, unsolicited, count = run(go())
    assert done and fed == stress and count == 3
    assert unsolicited == [live, stale, odd, size]  # captured and kept, never fed
    assert raw[0] == ("tx", protocol.CHAR_WRITE_V1, protocol.stress_history_request())
    assert [r[2] for r in raw[1:]] == [stress[0], live, stale, odd, stress[1], size, stress[2]]
    assert all(r[0] == "rx" and r[1] == protocol.CHAR_NOTIFY_V1 for r in raw[1:])


def test_collect_stops_on_silence_overall_timeout_and_error(capture):
    client = FakeClient(replies={0x37: [pkt(0x37, 0x00, 5, 0x1E)], 0x39: [pkt(0xB9, 0xEE)]})

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            silent = Collector(1)
            a = await ring.collect(protocol.activity_history_request(0), 0x43, silent, timeout=1, idle_timeout=0.05)
            partial = Collector(5)
            b = await ring.collect(protocol.stress_history_request(), 0x37, partial, timeout=1, idle_timeout=0.05)
            c = await ring.collect(protocol.stress_history_request(), 0x37, Collector(5), timeout=0, idle_timeout=5)
            refused = Collector(1)
            d = await ring.collect(protocol.hrv_history_request(0), 0x39, refused, timeout=1, idle_timeout=5)
            flags = (ring.last_collect_refused, ring.last_collect_packets)
            e = await ring.collect(protocol.activity_history_request(0), 0x43, Collector(1), timeout=1, idle_timeout=0.05)
            return a, silent.fed, b, len(partial.fed), c, d, refused.fed, flags, ring.last_collect_refused

    # an error reply is "refused", not silence; the flag is reset by the next collect
    assert run(go()) == (False, [], False, 1, False, False, [], (True, 0), False)


def test_disconnect_ends_a_wait_at_once(capture):
    # Review finding: a dropped link used to be sat out as a timeout ("no answer").
    client = FakeClient(replies={0x37: [pkt(0x37, 0x00, 5, 0x1E)]})

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            loop = asyncio.get_running_loop()
            started = loop.time()
            loop.call_later(0.05, ring._on_disconnect, None)
            with pytest.raises(RingError, match="disconnected"):
                await ring.collect(protocol.stress_history_request(), 0x37, Collector(5), timeout=30, idle_timeout=30)
            with pytest.raises(RingError, match="disconnected"):  # and nothing more is written
                await ring.bigdata_frames(protocol.BIGDATA_SLEEP, 0x27, timeout=30)
            with pytest.raises(RingError, match="disconnected"):
                await ring.battery()
            return loop.time() - started

    assert run(go()) < 5
    assert len(client.writes) == 3  # handshake + connect-time a1 05 + the one stress request


def test_disconnect_during_a_bigdata_wait(capture):
    client = FakeClient()

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            loop = asyncio.get_running_loop()
            started = loop.time()
            loop.call_later(0.05, ring._on_disconnect, None)
            with pytest.raises(RingError, match="disconnected"):
                await ring.bigdata_frames(protocol.BIGDATA_SLEEP, 0x27, timeout=30)
            return loop.time() - started

    assert run(go()) < 5


def test_bigdata_first_timeout_is_short_unless_pieces_are_arriving(capture):
    frame = big(0x27, bytes(range(1, 60)))
    client = FakeClient()

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            loop = asyncio.get_running_loop()
            started = loop.time()
            silent = await ring.bigdata_frames(protocol.BIGDATA_SPO2, 0x2A, timeout=30, first_timeout=0.05)
            waited = loop.time() - started
            # a slow frame: pieces keep arriving past first_timeout, so the wait goes on
            for delay, piece in ((0.03, frame[:20]), (0.08, frame[20:40]), (0.13, frame[40:])):
                loop.call_later(delay, client.push, piece, protocol.CHAR_NOTIFY_V2)
            slow = await ring.bigdata_frames(protocol.BIGDATA_SLEEP, 0x27, timeout=30, first_timeout=0.06)
            # a frame that starts and then stalls is given up on
            loop.call_later(0.01, client.push, frame[:20], protocol.CHAR_NOTIFY_V2)
            stalled = await ring.bigdata_frames(protocol.BIGDATA_SLEEP, 0x27, timeout=30, first_timeout=0.05)
            return silent, waited, slow, stalled

    silent, waited, slow, stalled = run(go())
    assert silent == [] and waited < 5
    assert slow == [frame]
    assert stalled == []


def test_collect_waits_for_stale_packets_before_sending(capture):
    # Packets still arriving from the previous request must be gone before the next one is sent.
    client = FakeClient(replies={0x37: [pkt(0x37, 0xFF)]})
    late = pkt(0x37, 0x04, 99)

    async def go():
        async with session(client, capture, drain_quiet=0.05) as ring:
            loop = asyncio.get_running_loop()
            for delay in (0.02, 0.06, 0.1):
                loop.call_later(delay, client.push, late)
            collector = Collector(1)
            done = await ring.collect(protocol.stress_history_request(), 0x37, collector, timeout=1)
            return done, collector.fed, list(ring.unsolicited)

    done, fed, unsolicited = run(go())
    assert done and fed == [pkt(0x37, 0xFF)]
    assert unsolicited == [late, late, late]


def test_bigdata_request_joins_fragments(capture):
    frame = big(0x2A, bytes(range(1, 99)))
    nap = big(0x3E, b"\x01\x02\x03")
    client = FakeClient()

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            loop = asyncio.get_running_loop()
            v2 = protocol.CHAR_NOTIFY_V2
            # an unrequested nap frame first, then the reply in three pieces (one of them 16 bytes long)
            for delay, piece in ((0.01, nap), (0.02, frame[:20]), (0.03, frame[20:36]), (0.04, frame[36:])):
                loop.call_later(delay, client.push, piece, v2)
            got = await ring.bigdata_request(protocol.BIGDATA_SPO2, 0x2A, timeout=1)
            none = await ring.bigdata_request(protocol.BIGDATA_SLEEP, 0x27, timeout=0.05)
            return got, none, list(ring.unsolicited)

    got, none, unsolicited = run(go())
    assert got == frame and protocol.bigdata_crc_ok(got)
    assert none is None
    assert unsolicited == [nap]
    assert [w[:2] for w in client.writes[2:]] == [
        (protocol.CHAR_WRITE_V2, protocol.BIGDATA_SPO2),
        (protocol.CHAR_WRITE_V2, protocol.BIGDATA_SLEEP),
    ]


def test_bigdata_frames_collects_several(capture):
    frames = [big(0x25, bytes([d, 0x1E]) + bytes(48)) for d in (2, 1, 0)]
    client = FakeClient()

    async def go():
        async with session(client, capture, drain_quiet=0) as ring:
            loop = asyncio.get_running_loop()
            for delay, frame in zip((0.01, 0.02, 0.03), frames):
                loop.call_later(delay, client.push, frame, protocol.CHAR_NOTIFY_V2)
            three = await ring.bigdata_frames(protocol.BIGDATA_TEMPERATURE, 0x25, count=3, timeout=1)
            loop.call_later(0.01, client.push, frames[0], protocol.CHAR_NOTIFY_V2)
            one = await ring.bigdata_frames(
                protocol.BIGDATA_TEMPERATURE, 0x25, count=3, timeout=1, idle_timeout=0.05
            )
            return three, one

    assert run(go()) == (frames, frames[:1])


def test_a_failing_raw_hook_does_not_stop_the_transport(capture):
    client = FakeClient(replies={0x03: [BATTERY_REPLY]})

    def boom(direction, char, data):
        raise RuntimeError("disk full")

    async def go():
        async with session(client, capture) as ring:
            ring.on_raw = boom
            return await ring.battery()

    assert run(go()) == protocol.BatteryInfo(87, True)
    capture.close()
    assert any("on_raw hook failed" in (r["note"] or "") for r in read_capture(capture.path))


def test_request_skips_unsolicited(capture):
    live = pkt(0x73, 0x12, 0, 0, 5)
    size = pkt(0x2F, 0xF1)
    client = FakeClient(replies={0x03: [live, size, BATTERY_REPLY]})

    async def go():
        async with session(client, capture) as ring:
            return await ring.battery(), list(ring.unsolicited)

    battery, unsolicited = run(go())
    assert battery == protocol.BatteryInfo(87, True)
    assert unsolicited == [live, size]
    records = list(read_capture(capture.path))
    rx = [r["hex"] for r in records if r["dir"] == "rx"]
    assert rx == [live.hex(), size.hex(), BATTERY_REPLY.hex()]
    tx = [r for r in records if r["dir"] == "tx"]
    assert [r["hex"] for r in tx] == [
        protocol.phone_name_request().hex(),
        RAW_STOP.hex(),
        protocol.battery_request().hex(),
    ]
    assert tx[0]["char"] == protocol.CHAR_WRITE_V1 and tx[0]["address"] == ADDR
    assert records[0]["note"] == "connecting" and records[-1]["note"] == "disconnected"


def test_request_timeout_returns_none(capture):
    client = FakeClient(replies={0x03: [pkt(0x73, 0x01)]})

    async def go():
        async with session(client, capture) as ring:
            raw = await ring.request(protocol.battery_request(), protocol.OP_BATTERY, timeout=0.05)
            ring_battery = await ring.request(protocol.battery_request(), 0x03, timeout=0.05)
            return raw, ring_battery, list(ring.unsolicited)

    raw, again, unsolicited = run(go())
    assert raw is None and again is None
    assert unsolicited == [pkt(0x73, 0x01), pkt(0x73, 0x01)]


def test_request_error_reply_ends_wait(capture):
    error = pkt(0x83, 0xEE)
    client = FakeClient(replies={0x03: [error]})

    async def go():
        async with session(client, capture) as ring:
            raw = await ring.request(protocol.battery_request(), protocol.OP_BATTERY, timeout=1)
            return raw, await ring.battery()

    assert run(go()) == (error, None)


def test_stale_reply_does_not_answer_a_different_request(capture):
    client = FakeClient(replies={0x01: [BATTERY_REPLY]})  # wrong opcode comes back
    when = datetime.datetime(2026, 11, 30, 12, 0, 0)

    async def go():
        async with session(client, capture) as ring:
            raw = await ring.request(
                protocol.set_time_request(when), protocol.OP_SET_TIME, timeout=0.05
            )
            return raw, list(ring.unsolicited)

    assert run(go()) == (None, [BATTERY_REPLY])


def test_info_and_set_time(capture):
    client = FakeClient(replies={0x01: [CAPS_REPLY], 0x03: [BATTERY_REPLY]})
    when = datetime.datetime(2026, 11, 29, 16, 20, 53)

    async def go():
        async with session(client, capture, name="R09_0605") as ring:
            caps = await ring.set_time(when)
            return caps, await ring.info()

    caps, info = run(go())
    assert caps.supports_temperature and caps.realtek_mcu
    assert caps.supports_hrv and caps.supports_stress
    assert client.writes[2][1] == protocol.set_time_request(when)
    assert info["model"] == "R09" and info["hardware"] == "RT09_V3.1"
    assert info["battery"].percent == 87 and info["capabilities"] == caps
    assert all(w[2] is False for w in client.writes)
    assert {w[1][0] for w in client.writes} <= protocol.ALLOWED_OPCODES


def test_find_sends_find(capture):
    client = FakeClient(replies={0x50: [pkt(0x50, 0x55, 0xAA)]})

    async def go():
        async with session(client, capture) as ring:
            await ring.find()

    run(go())
    assert client.writes[-1][1] == protocol.find_device_request()


def test_on_packet_callback_and_capture_of_malformed_data(capture):
    client = FakeClient()
    seen = []

    async def go():
        ring = session(client, capture)
        ring.on_packet = lambda char, data: seen.append((char, data))
        async with ring:
            client.push(b"\x01\x02\x03", protocol.CHAR_NOTIFY_V2)
            await asyncio.sleep(0.01)

    run(go())
    assert seen == [(protocol.CHAR_NOTIFY_V2, b"\x01\x02\x03")]
    rx = [r for r in read_capture(capture.path) if r["dir"] == "rx"]
    assert rx[0]["hex"] == "010203" and rx[0]["char"] == protocol.CHAR_NOTIFY_V2


# --- main() -----------------------------------------------------------------


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(ble, "SETTLE_DELAY", 0)
    monkeypatch.setattr(ble, "HANDSHAKE_TIMEOUT", 0.01)


def test_main_failure_is_one_line_and_prints_capture(tmp_path, monkeypatch, capsys, fast):
    monkeypatch.setattr(ble, "_bleak_client", FakeClient(connect_error=TimeoutError()).factory)
    code = cli.main(["--capture-dir", str(tmp_path), "battery", ADDR])
    out = capsys.readouterr()
    assert code == 1
    assert out.err.startswith("crt: Could not connect") and "Traceback" not in out.err
    assert len(out.err.strip().splitlines()) == 1
    assert "Capture: " in out.out and len(list(tmp_path.glob("*.jsonl"))) == 1


def test_main_info_end_to_end(tmp_path, monkeypatch, capsys, fast):
    client = FakeClient(replies={0x01: [CAPS_REPLY], 0x03: [BATTERY_REPLY]})
    monkeypatch.setattr(ble, "_bleak_client", client.factory)
    code = cli.main(["--capture-dir", str(tmp_path), "--session", "t", "info", ADDR])
    out = capsys.readouterr().out
    assert code == 0
    assert "RT09_V3.1" in out and "87%" in out and "| R09 | R09_0605 |" in out
    assert "Capture: " in out
    assert {w[1][0] for w in client.writes} == {0x04, 0xA1, 0x01, 0x03}
    assert [w[1] for w in client.writes if w[1][0] == 0xA1] == [RAW_STOP]


def test_main_info_needs_a_target(tmp_path, capsys):
    assert cli.main(["--capture-dir", str(tmp_path), "info"]) == 1
    assert "--all-rings" in capsys.readouterr().err


# --- Step 2 commands --------------------------------------------------------


@pytest.fixture
def ring(monkeypatch, fast):
    monkeypatch.setattr(ble, "DRAIN_QUIET", 0)
    fake = FakeRing(datetime.date.today())
    monkeypatch.setattr(ble, "_bleak_client", fake.factory)
    return fake


def run_cli(tmp_path, *argv):
    return cli.main(["--capture-dir", str(tmp_path / "cap"), "--db", str(tmp_path / "r.sqlite"), *argv])


SETTING_OPCODES = {0x16, 0x2C, 0x36, 0x38, 0x3A}


def test_main_settings_is_read_only(tmp_path, capsys, ring):
    assert run_cli(tmp_path, "settings", ADDR) == 0
    out = capsys.readouterr().out
    assert "Heart rate:  off, every 30 min" in out and "Temperature: off" in out
    assert "Goals:       8000 steps, 300 calories, 5000 m, 30 min sport, 480 min sleep" in out
    assert "About to send" not in out and "Capture: " in out
    sent = ring.sent()
    assert sent[:2] == CONNECT_WRITES
    assert sent[2:] == [protocol.setting_read_request(k) for k in protocol.SETTING_KINDS] + [
        protocol.goals_read_request()
    ]
    # no write of any kind: no `02` action, no set-time, nothing on the big-data characteristic
    for packet in sent:
        action = packet[2] if packet[0] == 0x3A else packet[1]
        assert not (packet[0] in SETTING_OPCODES and action != 0x01)
    assert not ring.sent(0x01) and not ring.sent_bigdata()
    assert all(not state[0] for state in ring.settings.values())
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        log = store.settings_log(device["id"])
    assert [(r["kind"], r["enabled"], r["interval_minutes"]) for r in log] == [
        ("hr", 0, 30), ("spo2", 0, None), ("stress", 0, None), ("hrv", 0, None), ("temperature", 0, None)
    ]


def test_main_settings_enable_all(tmp_path, capsys, ring):
    assert run_cli(tmp_path, "settings", ADDR, "--enable-all", "--hr-interval", "10") == 0
    out = capsys.readouterr().out
    plan = cli.enable_all_plan(10, True)
    assert [kind for kind, _ in plan] == ["hr", "spo2", "stress", "hrv", "temperature"]
    assert plan[0][1][:4] == bytes([0x16, 0x02, 0x01, 10])
    # every packet is printed before it is sent, and exactly those are the writes
    announced = out.index("About to send exactly:")
    for _, packet in plan:
        assert announced < out.index(packet.hex(" ")) < out.index("acknowledged")
    # the clock write that comes first is announced too, with its exact bytes
    (set_time,) = ring.sent(0x01)
    assert "Setting the clock" in out
    assert out.index(set_time.hex(" ")) < announced
    assert [p[0] for p in ring.sent()][:4] == [0x04, 0xA1, 0x01, 0x16]
    writes = [p for p in ring.sent() if p[0] in SETTING_OPCODES and (p[2] if p[0] == 0x3A else p[1]) == 0x02]
    assert writes == [packet for _, packet in plan]
    assert ring.settings == {
        "hr": [True, 10], "spo2": [True, 0], "stress": [True, 0], "hrv": [True, 0], "temperature": [True, 0]
    }
    after = out[out.index("Reading back:"):]
    assert "Heart rate:  on, every 10 min" in after and "Temperature: on" in after and "SpO2:        on" in after


def test_enable_all_leaves_temperature_alone_without_a_sensor(tmp_path, capsys, monkeypatch, fast):
    from fakering import CAPS_R12

    fake = FakeRing(datetime.date.today(), hardware=b"RT11CR_V1.0", caps=CAPS_R12, name="COLMI R12_2C01")
    monkeypatch.setattr(ble, "_bleak_client", fake.factory)
    assert run_cli(tmp_path, "settings", ADDR, "--enable-all") == 0
    assert "temperature left alone" in capsys.readouterr().out
    assert fake.settings["temperature"] == [False, 0] and fake.settings["hr"] == [True, 5]
    assert fake.sent(0x3A) == [protocol.setting_read_request("temperature")]


def test_main_sync_then_summary_and_label(tmp_path, capsys, ring):
    assert run_cli(tmp_path, "sync", ADDR) == 0
    out = capsys.readouterr().out
    assert "ANSWERED" in out and "temperature" in out
    assert f"Database: {tmp_path / 'r.sqlite'}" in out and "Capture: " in out
    assert len(list((tmp_path / "cap").glob("*.jsonl"))) == 1
    writes = len(ring.writes)

    # label, then use the label as the target; none of this touches Bluetooth
    assert run_cli(tmp_path, "label", ADDR.lower().replace(":", "-"), "A") == 0
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    assert run_cli(tmp_path, "summary", "a", "--date", yesterday) == 0
    out = capsys.readouterr().out
    assert f"=== A: COLMI Ring 2 [{ADDR}] R09 ===" in out
    assert yesterday in out and "801 steps" in out and "Heart rate: 50-70 bpm" in out
    assert "Skin temp:  35.0-36.3 C" in out and "SpO2:       94-99 %" in out
    assert "Stored data (times in UTC):" in out and "skin_temp_c" in out and "sleep" in out
    assert "Capture: " not in out
    assert run_cli(tmp_path, "summary", "--all", "--days", "2") == 0
    out = capsys.readouterr().out
    assert out.count("Heart rate:") == 2 and "Sleep:      23:10 -> 06:40, asleep 7 h 15 min" in out
    assert run_cli(tmp_path, "summary", "Ring 2") == 0  # name fragment of a stored ring
    assert len(ring.writes) == writes and len(list((tmp_path / "cap").glob("*.jsonl"))) == 1
    capsys.readouterr()

    # a stored label resolves to the address for connecting commands, without a scan
    assert run(cli._resolve("A", db=str(tmp_path / "r.sqlite"))).address == ADDR
    assert run_cli(tmp_path, "battery", "A") == 0
    assert "Battery: 87%" in capsys.readouterr().out

    # a second sync adds nothing
    assert run_cli(tmp_path, "sync", "A", "--days", "1") == 0
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        assert device["label"] == "A"
        runs = {row["sync_run_id"] for row in store.samples(device["id"])}
    assert len(runs) == 1


def test_main_sync_that_fails_midway_prints_what_was_stored(tmp_path, capsys, ring):
    # Review finding: after a failure the user got one error line and no report.
    ring.fail_on = 0x37
    assert run_cli(tmp_path, "sync", ADDR, "--days", "1") == 1
    captured = capsys.readouterr()
    assert "SYNC ABORTED: RingError" in captured.out and "(during: stress" in captured.out
    assert "ANSWERED" in captured.out and f"Database: {tmp_path / 'r.sqlite'}" in captured.out
    assert captured.err.startswith("crt: ") and len(captured.err.strip().splitlines()) == 1
    with Store(tmp_path / "r.sqlite") as store:
        (device,) = store.devices()
        assert store.sync_runs(device["id"])[0]["note"].startswith("aborted: ")
        assert store.samples(device["id"], "hr")  # heart rate was stored before the failure


def test_summary_and_label_errors(tmp_path, capsys):
    assert run_cli(tmp_path, "summary", "A") == 1
    assert "No database" in capsys.readouterr().err
    assert not (tmp_path / "r.sqlite").exists()  # summary never creates a database
    assert run_cli(tmp_path, "label", "not-an-address", "A") == 1
    assert run_cli(tmp_path, "label", ADDR, "A") == 0  # before any sync
    assert run_cli(tmp_path, "label", "11:22:33:44:55:66", "a") == 1
    assert "already used" in capsys.readouterr().err
    assert run_cli(tmp_path, "summary") == 1
    assert run_cli(tmp_path, "summary", "A", "--all") == 1
    assert run_cli(tmp_path, "summary", "A", "--date", "30/11/2026") == 1
    assert run_cli(tmp_path, "summary", "zzz") == 1
    err = capsys.readouterr().err
    assert "YYYY-MM-DD" in err and 'No stored ring matches "zzz"' in err
    assert run_cli(tmp_path, "summary", "A") == 0
    out = capsys.readouterr().out
    assert "Heart rate: no data" in out and "Stored data: none" in out and "Capture" not in out


def test_format_summary_with_no_data():
    with_none = dict.fromkeys(
        ["hr_min", "hr_max", "hr_avg", "resting_hr", "steps", "calories", "distance_m", "spo2_min",
         "spo2_max", "hrv_avg", "stress_avg", "skin_temp_min", "skin_temp_max", "sleep"]
    )
    text = cli.format_summary({"date": "2026-11-30", "hr_count": 0, **with_none})
    assert text.splitlines()[0] == "2026-11-30" and text.count("no data") == 7
