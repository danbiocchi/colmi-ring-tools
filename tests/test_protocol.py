import ast
import datetime
import pathlib

import pytest

from colmi_ring_tools import protocol as p


def hx(s: str) -> bytes:
    return bytes.fromhex(s)


def pkt(body_hex: str) -> bytes:
    """Hand-build a received 16-byte packet (any opcode) with a valid checksum."""
    body = hx(body_hex).ljust(15, b"\x00")
    assert len(body) == 15
    return body + bytes([sum(body) & 0xFF])


# --- constants ---------------------------------------------------------------


def test_uuids():
    assert p.SERVICE_V1 == "6e40fff0-b5a3-f393-e0a9-e50e24dcca9e"
    assert p.CHAR_WRITE_V1 == "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
    assert p.CHAR_NOTIFY_V1 == "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
    assert p.SERVICE_V2 == "de5bf728-d711-4e47-af26-65e3012a5dc7"
    assert p.CHAR_WRITE_V2 == "de5bf72a-d711-4e47-af26-65e3012a5dc7"
    assert p.CHAR_NOTIFY_V2 == "de5bf729-d711-4e47-af26-65e3012a5dc7"
    assert p.CHAR_HW_REV == "00002a27-0000-1000-8000-00805f9b34fb"
    assert p.CHAR_FW_REV == "00002a26-0000-1000-8000-00805f9b34fb"


STEP_2_OPCODES = frozenset(
    {0x01, 0x03, 0x04, 0x50, 0x15, 0x16, 0x21, 0x2C, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43}
)


# live heart rate and the four on-demand measurements: see LIVE_PERMITTED / MEASURE_PERMITTED
LIVE_OPCODES = frozenset({0x1E, 0x69, 0x6A})
RAW_OPCODES = frozenset({0xA1})  # raw sensor stream: four exact packets, see tests/test_raw.py


def test_allowlist_is_exactly_steps_1_and_2_plus_live_and_raw():
    assert p.ALLOWED_OPCODES == STEP_2_OPCODES | LIVE_OPCODES | RAW_OPCODES
    assert isinstance(p.ALLOWED_OPCODES, frozenset)


def test_module_is_pure():
    """protocol.py must not import bluetooth or IO modules."""
    tree = ast.parse(pathlib.Path(p.__file__).read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "datetime", "dataclasses"}


# --- framing -----------------------------------------------------------------


def test_checksum():
    assert p.checksum(b"") == 0
    assert p.checksum(b"\x03") == 0x03
    assert p.checksum(hx("5055aa")) == 0x4F
    assert p.checksum(b"\xff\xff") == 0xFE


def test_make_packet_shape():
    packet = p.make_packet(0x03)
    assert len(packet) == 16
    assert packet == hx("03000000000000000000000000000003")
    assert len(p.make_packet(0x15, b"\x00\x0d\xf1\x6a")) == 16


def test_make_packet_refuses_wrong_shape_of_allowed_opcode():
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(0x04, bytes(14))  # phone name must be exactly 04 02 0a 47 42
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(0x03, b"\x01")
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(0x16, b"\x03")


def test_make_packet_payload_too_long():
    with pytest.raises(ValueError) as exc:
        p.make_packet(0x04, bytes(15))
    assert not isinstance(exc.value, p.UnsafeOpcodeError)


@pytest.mark.parametrize("opcode", [0x7F, 0x80, 0xFF, 0x08, 0xA1])
def test_unsafe_opcodes_refused(opcode):
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(opcode)
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(opcode, b"\x66\x66")


def test_only_allowlisted_opcodes_can_be_built():
    # With no payload only battery (03), stress history (37) and HRV history for
    # today (39) are valid commands. HR history with timestamp 0 (15) is refused.
    for opcode in range(-1, 300):
        if opcode in (0x03, 0x37, 0x39):
            assert p.make_packet(opcode)[0] == opcode
        else:
            with pytest.raises(p.UnsafeOpcodeError):
                p.make_packet(opcode)


@pytest.mark.parametrize("opcode", [True, 1.0, "\x01", b"\x01", None])
def test_non_int_opcode_refused(opcode):
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(opcode)


def test_unsafe_opcode_error_is_value_error():
    assert issubclass(p.UnsafeOpcodeError, ValueError)


def test_verify_packet():
    good = hx("5055aa0000000000000000000000004f")
    assert p.verify_packet(good)
    assert not p.verify_packet(good[:15])
    assert not p.verify_packet(good + b"\x00")
    assert not p.verify_packet(good[:15] + b"\x50")
    assert not p.verify_packet(b"")


def test_crc16_modbus():
    assert p.crc16_modbus(b"\xff") == 0x00FF
    assert p.crc16_modbus(b"\x02") == 0x813E
    assert p.crc16_modbus(b"") == 0xFFFF
    assert p.crc16_modbus(b"123456789") == 0x4B37  # standard check value


# --- BCD ---------------------------------------------------------------------


def test_bcd_round_trip():
    assert p.to_bcd(0) == 0x00
    assert p.to_bcd(26) == 0x26
    assert p.to_bcd(59) == 0x59
    assert p.to_bcd(99) == 0x99
    assert p.from_bcd(0x53) == 53
    for n in range(100):
        assert p.from_bcd(p.to_bcd(n)) == n


@pytest.mark.parametrize("n", [-1, 100, 2026])
def test_to_bcd_out_of_range(n):
    with pytest.raises(ValueError):
        p.to_bcd(n)


@pytest.mark.parametrize("b", [0x0A, 0xA0, 0xFF, -1, 0x100])
def test_from_bcd_rejects_non_bcd(b):
    with pytest.raises(ValueError):
        p.from_bcd(b)


# --- requests (byte-for-byte against the docs) --------------------------------


def test_battery_request():
    assert p.battery_request() == hx("03 00 00 00 00 00 00 00 00 00 00 00 00 00 00 03")


def test_find_device_request():
    assert p.find_device_request() == hx("50 55 aa 00 00 00 00 00 00 00 00 00 00 00 00 4f")


def test_set_time_request():
    dt = datetime.datetime(2026, 11, 29, 16, 20, 53)
    assert p.set_time_request(dt) == hx("01 26 11 29 16 20 53 00 00 00 00 00 00 00 00 ea")


def test_set_time_request_edges():
    assert p.set_time_request(datetime.datetime(2000, 1, 1, 0, 0, 0))[:7] == hx("01000101000000")
    assert p.set_time_request(datetime.datetime(2099, 12, 31, 23, 59, 59))[:7] == hx("01991231235959")


def test_phone_name_request():
    packet = p.phone_name_request()
    # exactly the bytes in docs/02-ble-protocol.md section 3
    assert packet == hx("04 02 0a 47 42 00 00 00 00 00 00 00 00 00 00 99")
    assert packet[3:5] == b"GB"


def test_all_requests_are_valid_allowlisted_packets():
    for packet in (
        p.battery_request(),
        p.find_device_request(),
        p.phone_name_request(),
        p.set_time_request(datetime.datetime(2026, 11, 30, 9, 5, 1)),
    ):
        assert p.verify_packet(packet)
        assert packet[0] in p.ALLOWED_OPCODES


# --- parsers -----------------------------------------------------------------


def test_parse_battery():
    assert p.parse_battery(pkt("03 57 00")) == p.BatteryInfo(percent=87, charging=False)
    assert p.parse_battery(pkt("03 64 01")) == p.BatteryInfo(percent=100, charging=True)


def test_parse_battery_bad_input():
    with pytest.raises(ValueError):
        p.parse_battery(pkt("01 57 00"))
    with pytest.raises(ValueError):
        p.parse_battery(pkt("03 57 00")[:10])
    with pytest.raises(ValueError):
        p.parse_battery(b"")


def test_dataclasses_are_frozen():
    info = p.parse_battery(pkt("03 57 00"))
    with pytest.raises(Exception):
        info.percent = 1  # type: ignore[misc]


def test_parse_set_time_reply_all_flags():
    packet = pkt("01 01 00 00 00 00 00 00 00 00 00 00 20 00 30")
    caps = p.parse_set_time_reply(packet)
    assert caps == p.Capabilities(True, True, True, True, packet.hex())


def test_parse_set_time_reply_each_flag():
    none = p.parse_set_time_reply(pkt("01"))
    assert (none.supports_temperature, none.realtek_mcu, none.supports_hrv, none.supports_stress) == (
        False,
        False,
        False,
        False,
    )
    assert p.parse_set_time_reply(pkt("01 01")).supports_temperature
    assert not p.parse_set_time_reply(pkt("01 02")).supports_temperature  # must be == 1
    assert p.parse_set_time_reply(pkt("01 00 00 00 00 00 00 00 00 00 00 00 20")).realtek_mcu
    assert not p.parse_set_time_reply(pkt("01 00 00 00 00 00 00 00 00 00 00 00 df")).realtek_mcu
    hrv_only = p.parse_set_time_reply(pkt("01 00 00 00 00 00 00 00 00 00 00 00 00 00 20"))
    assert hrv_only.supports_hrv and not hrv_only.supports_stress
    stress_only = p.parse_set_time_reply(pkt("01 00 00 00 00 00 00 00 00 00 00 00 00 00 10"))
    assert stress_only.supports_stress and not stress_only.supports_hrv


def test_parse_set_time_reply_raw_hex():
    packet = pkt("01 01 02 03")
    caps = p.parse_set_time_reply(packet)
    assert caps.raw_hex == packet.hex()
    assert len(caps.raw_hex) == 32


def test_parse_set_time_reply_bad_input():
    with pytest.raises(ValueError):
        p.parse_set_time_reply(pkt("03 01"))
    with pytest.raises(ValueError):
        p.parse_set_time_reply(pkt("01 01") + b"\x00")


@pytest.mark.parametrize(
    "subtype, kind",
    [
        ("01", "new_hr_data"),
        ("03", "new_spo2_data"),
        ("04", "new_steps_data"),
        ("07", "workout_saved"),
        ("28", "unknown_28"),
        ("29", "gesture_tap"),
        ("30", "gesture_tap10"),
    ],
)
def test_parse_notification_simple(subtype, kind):
    assert p.parse_notification(pkt(f"73 {subtype}")) == p.Notification(kind, {})


def test_parse_notification_battery():
    note = p.parse_notification(pkt("73 0c 4b 01"))
    assert note == p.Notification("battery", {"percent": 75, "charging": True})
    assert p.parse_notification(pkt("73 0c 4b 00")).fields["charging"] is False


@pytest.mark.parametrize(
    "subtype, kind, field",
    [
        ("27", "temperature_stored", "value"),
        ("2a", "hid_state", "active"),
        ("2b", "hrv_stored", "value"),
        ("2c", "stress_stored", "value"),
        ("2d", "gesture_other", "arg"),
    ],
)
def test_parse_notification_value(subtype, kind, field):
    assert p.parse_notification(pkt(f"73 {subtype} 5a")) == p.Notification(kind, {field: 0x5A})


def test_parse_notification_05_is_not_temperature():
    # docs/firmware/02 section 6: subtype 05 is not a temperature push on this firmware
    assert p.parse_notification(pkt("73 05")) == p.Notification("unknown", {"subtype": 5})


def test_parse_notification_live_activity():
    # steps 0x000102 = 258, calories 0x0003e8 = 1000 cal -> 1.0 kcal, distance 0x010000 = 65536 m
    note = p.parse_notification(pkt("73 12 00 01 02 00 03 e8 01 00 00"))
    assert note.kind == "live_activity"
    assert note.fields == {"steps": 258, "kcal": 1.0, "distance_m": 65536}
    # real capture (R09 3.00.03): 2001 steps, 66520 cal = 66.52 kcal, 1572 m
    real = hx("73120007d10103d80006240000000063")
    assert p.parse_notification(real).fields == {"steps": 2001, "kcal": 66.52, "distance_m": 1572}
    assert p.describe(real) == "notification: live_activity (steps=2001, kcal=66.52, distance_m=1572)"


def test_parse_notification_unknown_subtype():
    note = p.parse_notification(pkt("73 7e"))
    assert note.kind == "unknown"
    assert note.fields == {"subtype": 0x7E}


def test_parse_notification_bad_input():
    with pytest.raises(ValueError):
        p.parse_notification(pkt("03 0c"))
    with pytest.raises(ValueError):
        p.parse_notification(hx("730c"))


# --- error replies -----------------------------------------------------------


def test_is_error_reply():
    for opcode in p.ALLOWED_OPCODES:
        assert p.is_error_reply(pkt(f"{opcode | 0x80:02x} ee"))
    assert not p.is_error_reply(pkt("03 ee"))  # bit 7 not set
    assert not p.is_error_reply(pkt("83 00"))  # byte 1 not ee
    assert p.is_error_reply(pkt("9e ee"))  # live heart-rate stream refused
    assert p.is_error_reply(pkt("e9 ee"))  # measurement session refused
    assert not p.is_error_reply(pkt("ff ee"))  # 0x7f is not an opcode we send
    assert not p.is_error_reply(pkt("88 ee"))
    assert not p.is_error_reply(b"")
    assert not p.is_error_reply(b"\x83")


# --- describe ----------------------------------------------------------------


def test_describe():
    assert p.describe(pkt("03 57 01")) == "battery 87% (charging)"
    assert p.describe(pkt("03 57 00")) == "battery 87%"
    assert "temperature" in p.describe(pkt("01 01"))
    assert "hrv" in p.describe(pkt("01 00 00 00 00 00 00 00 00 00 00 00 00 00 30"))
    assert "none" in p.describe(pkt("01"))
    assert "battery" in p.describe(pkt("73 0c 4b 01"))
    assert "steps=258" in p.describe(pkt("73 12 00 01 02"))
    assert "unknown subtype 0x7e" in p.describe(pkt("73 7e"))
    assert "packet-size" in p.describe(pkt("2f f1 00 14"))
    assert p.describe(pkt("83 ee")) == "error reply to opcode 0x03"
    assert p.describe(pkt("a1 02 12 34")) == "raw ppg: raw=4660 max=0 min=0 diff=0"
    assert p.describe(pkt("a0 02 12 34")) == "unknown opcode 0xa0"
    assert p.describe(pkt("9e ee")) == "error reply to opcode 0x1e"
    assert p.describe(pkt("88 ee")) == "unknown opcode 0x88"


def test_describe_never_raises_on_bad_input():
    assert "malformed" in p.describe(b"")
    assert "malformed" in p.describe(b"\x03\x57")
    assert "malformed" in p.describe(bytes(20))
    bad = pkt("03 57 00")[:15] + b"\x00"
    assert p.describe(bad) == "battery 87% [bad checksum]"
    for op in range(256):
        text = p.describe(pkt(f"{op:02x} ee 01 02 03"))
        assert isinstance(text, str) and "\n" not in text


# --- names -------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, model",
    [
        ("R09_0605", "R09"),
        ("COLMI R12_1A2B", "R12"),
        ("R12_1A2B", "R12"),
        ("R11_1A2B", "R12"),
        ("R11C_1A2B", "R12"),
        ("R02_1234", None),
        ("r09_0605", None),
        ("COLMI R09_0605", None),
        ("R09", None),
        ("Venu Sq 2", None),
        ("", None),
        (None, None),
    ],
)
def test_ring_model_from_name(name, model):
    assert p.ring_model_from_name(name) == model


# --- Step 2: the shape-aware allowlist ------------------------------------------

PERMITTED_V1 = [
    "01 26 11 30 09 05 01",
    "03",
    "04 02 0a 47 42",
    "50 55 aa",
    "15 00 0d f1 6a",
    "15 fe ff ff ff",
    "16 01",
    "16 02 01 05",
    "16 02 02 1e",
    "16 02 01 3c",
    "21 01",
    "2c 01",
    "2c 02 00",
    "2c 02 01",
    "36 01",
    "36 02 00",
    "36 02 01",
    "38 01",
    "38 02 00",
    "38 02 01",
    "3a 03 01",
    "3a 03 02 00",
    "3a 03 02 01",
    "37",
    "39 00",
    "39 06",
    "43 00 0f 00 5f 01",
    "43 07 0f 00 5f 01",
]

FORBIDDEN_V1 = [
    # 15 with t = 0 (answers 15 ff) and t = ffffffff (stack garbage); same as Kotlin
    "15",
    "15 ff ff ff ff",
    # listed opcodes with wrong sub-bytes
    "16 00",
    "16 03",
    "16 02",  # write with no state
    "16 02 00 05",  # HR uses 01/02, not 00
    "16 02 03 05",
    "16 02 01 00",
    "16 02 01 01",
    "16 02 01 07",
    "16 02 01 41",
    "16 02 01 05 05",  # longer record: not permitted
    "16 02 01 05 00 00 00 01",
    "16 01 01",
    "21",
    "21 00",
    "21 02",
    "21 01 01",
    "2c",
    "2c 00",
    "2c 03",
    "2c 05",
    "2c 02 02",
    "2c 02 01 01",
    "2c 01 01",
    "36 00",
    "36 03",
    "36 02 02",
    "36 02 ff",
    "38 03",
    "38 02 02",
    "38 02 01 0a 60",  # vendor form; not permitted here
    "3a",
    "3a 01",
    "3a 01 01",
    "3a 02 01",
    "3a 03",
    "3a 03 00",
    "3a 03 03",
    "3a 03 02 02",
    "3a 03 02 01 01",
    "3a 03 01 01",
    "37 01",
    "37 00 00 00 00 00 00 00 00 00 00 00 00 00 01",
    "39 07",
    "39 ff",
    "39 00 01",
    "39 01 00 00 01",
    "39 01 00 00 00 01",
    "43",
    "43 08 0f 00 5f 01",
    "43 ff 0f 00 5f 01",
    "43 00 0f 00 5f 00",
    "43 00 0f 00 5f 02",
    "43 00 0f 00 60 01",
    "43 00 0e 00 5f 01",
    "43 00 0f 01 5f 01",
    "43 00 0f 00 5f 01 01",
    "43 00",
    "15 00 00 00 00 01",
    "15 00 00 00 00 00 00 00 00 00 00 00 00 00 01",
    "03 01",
    "03 00 00 00 00 00 00 00 00 00 00 00 00 00 01",
    "04",
    "04 02 0a 47 43",
    "04 02 0a 47 42 01",
    "50",
    "50 55 ab",
    "50 55 aa 01",
    "01",  # not a date
    "01 26 13 30 09 05 01",  # month 13
    "01 26 11 32 09 05 01",  # day 32
    "01 26 11 30 24 05 01",
    "01 26 11 30 09 60 01",
    "01 26 11 30 09 05 60",
    "01 2a 11 30 09 05 01",  # not BCD
    "01 26 11 30 09 05 01 06",
    # never implemented in this step
    "05 04 01 01 03 05 02",
    "08 01",
    "0a 02",
    "69 01",
    "69 02 01",
    "69 0c 01",
    "a1",
    "a1 01",
    "a1 03",
    "a1 06",
    "a1 05 01",
    "a1 05 00 01",
    "a1 05 05",
    "a1 05 00 00 00 00 00 00 00 00 00 00 00 00 01",
    "a1 04 01",
    "a1 04 04 04",
    "a1 02 02",
    "72",
    "ff 66 66",
    "7f",
    "80",
    "3c",
    "48",
    "bc 27 01 00 ff 00 ff",  # big-data bytes do not belong on V1
]


@pytest.mark.parametrize("body", PERMITTED_V1)
def test_is_permitted_v1_accepts(body):
    packet = pkt(body)
    assert p.is_permitted_v1(packet)
    assert p.is_permitted_v1(bytearray(packet))
    assert p.make_packet(packet[0], packet[1:15]) == packet


@pytest.mark.parametrize("body", FORBIDDEN_V1)
def test_is_permitted_v1_rejects(body):
    packet = pkt(body)
    assert not p.is_permitted_v1(packet)
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(packet[0], packet[1:15])


def test_is_permitted_v1_every_opcode_with_zero_payload():
    for opcode in range(256):
        assert p.is_permitted_v1(pkt(f"{opcode:02x}")) == (opcode in (0x03, 0x37, 0x39))
    # 39 with daysAgo 0 is an all-zero payload and is meant to be legal; 15 with ts 0 is not
    # (the ring answers 15 ff), matching the Kotlin allow-list.
    # The live heart-rate opcodes are on the list, but NOT with a zero payload:
    # 1e 00, 69 00 and 6a 00 are not commands this code may send.
    for opcode in LIVE_OPCODES:
        assert opcode in p.ALLOWED_OPCODES and not p.is_permitted_v1(pkt(f"{opcode:02x}"))


def test_is_permitted_v1_every_opcode_and_first_byte():
    """Exhaustive over opcode x first argument byte: only the documented pairs pass."""
    # 15 with only its first byte set is a timestamp < 2000-01-01: refused (as in Kotlin)
    expected = {(0x03, 0), (0x37, 0), (0x21, 1)}
    expected |= {(op, 1) for op in (0x16, 0x2C, 0x36, 0x38)}
    expected |= {(op, 2) for op in (0x2C, 0x36, 0x38)}  # write "off": <op> 02 00
    expected |= {(0x39, d) for d in range(7)}
    # live heart rate: 1e 01 / 1e 02 / 1e 03 and 6a 01 (00 00). Nothing for 69:
    # its two permitted packets need a second byte (69 01 01, 69 01 03).
    expected |= {(0x1E, 1), (0x1E, 2), (0x1E, 3), (0x6A, 1)}
    # measurement stop for SpO2, stress, HRV, temperature; raw stream on (short form), stop and off
    expected |= {(0x6A, 0x03), (0x6A, 0x08), (0x6A, 0x0A), (0x6A, 0x0B)}
    expected |= {(0xA1, 0x04), (0xA1, 0x05), (0xA1, 0x02)}
    passed = {
        (op, b)
        for op in range(256)
        for b in range(256)
        if p.is_permitted_v1(pkt(f"{op:02x} {b:02x}"))
    }
    assert passed == expected


def test_is_permitted_v1_never_passes_an_opcode_off_the_list():
    for opcode in set(range(256)) - STEP_2_OPCODES - LIVE_OPCODES - RAW_OPCODES:
        for body in PERMITTED_V1 + LIVE_PERMITTED + MEASURE_PERMITTED + ["a1 04 04", "a1 04", "a1 05", "a1 02"]:
            assert not p.is_permitted_v1(pkt(f"{opcode:02x}" + body[2:]))


# --- live heart rate: exactly six packets ---------------------------------------

LIVE_PERMITTED = ["1e 01", "1e 02", "1e 03", "69 01 01", "69 01 03", "6a 01 00 00"]
# on-demand measurements: SpO2 03, stress 08, HRV 0a, temperature 0b (start / continue / stop)
MEASURE_PERMITTED = [
    body for kind in ("03", "08", "0a", "0b") for body in (f"69 {kind} 01", f"69 {kind} 03", f"6a {kind} 00 00")
]

LIVE_FORBIDDEN = [
    "1e",
    "1e 00",
    "1e 04",
    "1e 05",
    "1e 33",  # another client's keep-alive bug (ASCII "3"); some rings answer 9e ee
    "1e 31",
    "1e 32",
    "1e ff",
    "1e 01 01",
    "1e 02 01",
    "1e 03 01",
    "1e 01 00 01",
    "1e 03 00 00 00 00 00 00 00 00 00 00 00 00 01",
    "69",
    "69 00",
    "69 00 01",
    "69 01",  # = 69 01 00, the vendor app's start form: not permitted
    "69 01 00",
    "69 01 02",
    "69 01 04",
    "69 01 25",
    "69 01 ff",
    "69 01 01 01",
    "69 01 03 01",
    "69 01 01 00 01",
    "69 01 01 00 00 00 00 00 00 00 00 00 00 00 01",
    "69 0c 01",
    "69 ff 01",
    "6a",
    "6a 00",
    "6a 00 00 00",
    "6a 02 00 00",
    "6a 04 00 00",
    "6a 09 00 00",
    "6a 0c 00 00",
    "6a 03 01",
    "6a 0a 00 01",
    "6a 01 01",
    "6a 01 03",
    "6a 01 00 01",
    "6a 01 00 00 01",
    "6a 01 00 00 00 00 00 00 00 00 00 00 00 00 01",
    "6b 01",
    "68 01 01",
    "1d 01",
    "1f 01",
]
# every measurement type that is not permitted: 02 blood pressure, 04 fatigue, 05 health
# check, 06, 07 ECG, 09 blood sugar, 0c and up
NOT_MEASURED = (0x02, 0x04, 0x05, 0x06, 0x07, 0x09, 0x0C, 0x0D)
LIVE_FORBIDDEN += [f"69 {kind:02x} {action}" for kind in NOT_MEASURED for action in ("00", "01", "03", "25")]
LIVE_FORBIDDEN += [f"6a {kind:02x} 00 00" for kind in NOT_MEASURED]
# the permitted types with the vendor app's start forms (00, 25) and other action bytes
LIVE_FORBIDDEN += [f"69 {kind} {action}" for kind in ("03", "08", "0a", "0b") for action in ("00", "02", "04", "25")]


@pytest.mark.parametrize("body", LIVE_PERMITTED)
def test_live_hr_shapes_are_permitted(body):
    packet = pkt(body)
    assert p.is_permitted_v1(packet)
    assert p.is_permitted_v1(bytearray(packet))
    assert p.make_packet(packet[0], packet[1:15]) == packet
    assert not any(packet[4:15])


@pytest.mark.parametrize("body", LIVE_FORBIDDEN)
def test_live_hr_neighbours_are_refused(body):
    packet = pkt(body)
    assert not p.is_permitted_v1(packet)
    with pytest.raises(p.UnsafeOpcodeError):
        p.make_packet(packet[0], packet[1:15])


def test_live_hr_opcodes_pass_exactly_six_packets():
    """Exhaustive: every 1e / 69 / 6a packet over two leading argument bytes
    (and a few third bytes), then every single-byte change of a permitted packet.
    Six packets are live heart rate; twelve more are the four on-demand measurements."""
    assert len({pkt(body) for body in LIVE_PERMITTED}) == 6
    permitted = {pkt(body) for body in LIVE_PERMITTED + MEASURE_PERMITTED}
    assert len(permitted) == 18
    passed = set()
    for op in LIVE_OPCODES:
        for a in range(256):
            for b in range(256):
                for c in (0, 1, 2, 3, 0x25, 0x33, 0xFF):
                    packet = pkt(f"{op:02x} {a:02x} {b:02x} {c:02x}")
                    if p.is_permitted_v1(packet):
                        passed.add(packet)
    assert passed == permitted
    for good in permitted:
        for index in range(1, 15):
            for value in range(256):
                changed = bytearray(good)
                if changed[index] == value:
                    continue
                changed[index] = value
                changed[15] = sum(changed[:15]) & 0xFF
                assert (bytes(changed) in permitted) == p.is_permitted_v1(bytes(changed))
    # and with a correct shape but a wrong checksum
    for good in permitted:
        assert not p.is_permitted_v1(good[:15] + bytes([(good[15] + 1) & 0xFF]))


def test_live_hr_builders():
    assert p.LIVE_HR_METHODS == ("1e", "69")
    assert p.live_hr_start("1e") == hx("1e 01 00 00 00 00 00 00 00 00 00 00 00 00 00 1f")
    assert p.live_hr_continue("1e") == hx("1e 03 00 00 00 00 00 00 00 00 00 00 00 00 00 21")
    assert p.live_hr_stop("1e") == hx("1e 02 00 00 00 00 00 00 00 00 00 00 00 00 00 20")
    assert p.live_hr_start("69") == hx("6901010000000000000000000000006b")  # docs section 5
    assert p.live_hr_continue("69") == hx("6901030000000000000000000000006d")
    assert p.live_hr_stop("69") == hx("6a01000000000000000000000000006b")
    built = {f(m) for m in p.LIVE_HR_METHODS for f in (p.live_hr_start, p.live_hr_continue, p.live_hr_stop)}
    assert built == {pkt(body) for body in LIVE_PERMITTED}
    assert pkt("1e 33") not in built
    for build in (p.live_hr_start, p.live_hr_continue, p.live_hr_stop):
        for bad in ("auto", "1E", "6a", "a1", "", None, 0x1E, 0x69):
            with pytest.raises(ValueError):
                build(bad)


def test_parse_live_hr():
    assert p.parse_live_hr(pkt("1e 48")) == p.LiveHr("1e", 72, None)
    assert p.parse_live_hr(bytearray(pkt("1e 00"))) == p.LiveHr("1e", 0, None)
    assert p.parse_live_hr(pkt("69 01 00 48")) == p.LiveHr("69", 72, 0)
    assert p.parse_live_hr(pkt("69 01 00 00")) == p.LiveHr("69", 0, 0)
    assert p.parse_live_hr(pkt("69 01 01 00")) == p.LiveHr("69", 0, 1)
    assert p.parse_live_hr(pkt("69 01 02 50")) == p.LiveHr("69", 80, 2)
    assert p.LiveHr("1e", 72, None).valid and p.LiveHr("69", 72, 0).valid
    assert not p.LiveHr("1e", 0, None).valid
    assert not p.LiveHr("69", 0, 0).valid
    assert not p.LiveHr("69", 80, 2).valid  # a value with an error flag is not trusted
    for other in ("69 03 00 62", "69 0a 00 2e", "6a 01", "9e ee", "e9 ee", "03 57", "15 00 18 05"):
        assert p.parse_live_hr(pkt(other)) is None
    for junk in (b"", b"\x1e\x48", bytes(20), None, "1e48", [0x1E] * 16):
        assert p.parse_live_hr(junk) is None  # type: ignore[arg-type]
    assert p.live_hr_error_text(None) == "" and p.live_hr_error_text(0) == ""
    assert p.live_hr_error_text(1) == "worn incorrectly"
    assert p.live_hr_error_text(2) == "temporary error"
    assert p.live_hr_error_text(7) == "error 7"
    with pytest.raises(Exception):
        p.LiveHr("1e", 72, None).bpm = 1  # type: ignore[misc]


def test_describe_live_hr():
    assert p.describe(pkt("1e 48")) == "live heart rate: 72 bpm"
    assert p.describe(pkt("1e 00")) == "live heart rate: not locked yet"
    assert p.describe(pkt("69 01 00 48")) == "heart-rate measurement: 72 bpm"
    assert p.describe(pkt("69 01 00 00")) == "heart-rate measurement: still measuring"
    assert p.describe(pkt("69 01 01 00")) == "heart-rate measurement: worn incorrectly"
    assert p.describe(pkt("69 01 02 00")) == "heart-rate measurement: temporary error"
    assert p.describe(pkt("69 02 00 62")) == "measurement reply (type 0x02)"
    assert p.describe(pkt("6a 01")) == "measurement stop reply"
    assert p.describe(pkt("9e ee")) == "error reply to opcode 0x1e"
    assert p.describe(pkt("e9 ee")) == "error reply to opcode 0x69"


def test_is_permitted_v1_rejects_bad_framing():
    good = p.battery_request()
    assert not p.is_permitted_v1(good[:15])
    assert not p.is_permitted_v1(good + b"\x00")
    assert not p.is_permitted_v1(good[:15] + b"\x04")  # bad checksum
    assert not p.is_permitted_v1(b"")
    assert not p.is_permitted_v1(None)  # type: ignore[arg-type]
    assert not p.is_permitted_v1(good.hex())  # type: ignore[arg-type]
    assert not p.is_permitted_v1(list(good))  # type: ignore[arg-type]


def test_is_permitted_v2_exactly_three():
    assert p.BIGDATA_SLEEP == hx("bc 27 01 00 ff 00 ff")
    assert p.BIGDATA_SPO2 == hx("bc 2a 01 00 ff 00 ff")
    assert p.BIGDATA_TEMPERATURE == hx("bc 25 01 00 3e 81 02")
    for data in (p.BIGDATA_SLEEP, p.BIGDATA_SPO2, p.BIGDATA_TEMPERATURE):
        assert p.is_permitted_v2(data)
        assert p.is_permitted_v2(bytearray(data))
        assert p.bigdata_crc_ok(data)
        assert not p.is_permitted_v1(data)
        assert not p.is_permitted_v2(data + b"\x00")
        assert not p.is_permitted_v2(data[:-1])
        for i in range(len(data)):
            for bit in range(8):
                changed = bytearray(data)
                changed[i] ^= 1 << bit
                assert not p.is_permitted_v2(bytes(changed))


@pytest.mark.parametrize(
    "data",
    [
        "bc 2c 01 00 ff 00 ff",  # alarms
        "bc 26 01 00 bf 40 00",  # may delete temperature data
        "bc 25 01 00 3f 42 06",  # vendor 7-day temperature form
        "bc 27 02 00 81 80 ff 01",  # vendor sleep form
        "bc 30 00 00 ff ff",
        "bc 77 02 00 00 00 00 00",
        "bc 01 00 00 ff ff",  # OTA
        "bc",
        "",
        "03 00 00 00 00 00 00 00 00 00 00 00 00 00 00 03",
    ],
)
def test_is_permitted_v2_rejects(data):
    assert not p.is_permitted_v2(hx(data))


def test_is_permitted_v2_rejects_non_bytes():
    assert not p.is_permitted_v2(None)  # type: ignore[arg-type]
    assert not p.is_permitted_v2("bc270100ff00ff")  # type: ignore[arg-type]


# --- Step 2: request builders -----------------------------------------------------


def test_hr_history_request_midnight_as_utc():
    # Gadgetbridge issue 7301 capture: 2026-11-09 -> 15 00 0D F1 6A ... 7D
    packet = p.hr_history_request(datetime.date(2026, 11, 9))
    assert packet == hx("15 00 0d f1 6a 00 00 00 00 00 00 00 00 00 00 7d")
    assert p.hr_history_request(datetime.date(2026, 11, 8))[:5] == hx("15 80 bb ef 6a")


def test_hr_history_request_today_uses_now():
    day = datetime.date(2026, 11, 10)
    now = datetime.datetime(2026, 11, 10, 16, 27, 56, 123456)
    midnight = p.hr_history_request(day)
    assert p.hr_history_request(day, now) == midnight  # flag off: always midnight
    assert p.hr_history_request(day, today_uses_now=True) == midnight  # no now given
    # same capture: today at 16:27:56 local -> 15 0C 46 F3 6A ... C4
    assert p.hr_history_request(day, now, today_uses_now=True) == hx(
        "15 0c 46 f3 6a 00 00 00 00 00 00 00 00 00 00 c4"
    )
    # a past day never uses now
    past = datetime.date(2026, 11, 9)
    assert p.hr_history_request(past, now, today_uses_now=True) == p.hr_history_request(past)


def test_hr_history_request_accepts_datetime_and_rejects_out_of_range():
    assert p.hr_history_request(datetime.datetime(2026, 11, 9, 13, 0)) == p.hr_history_request(
        datetime.date(2026, 11, 9)
    )
    with pytest.raises(ValueError):
        p.hr_history_request(datetime.date(1969, 12, 31))
    with pytest.raises(ValueError):
        p.hr_history_request(datetime.date(2200, 1, 1))


def test_history_requests_match_the_docs():
    assert p.activity_history_request(0) == hx("43 00 0f 00 5f 01 00 00 00 00 00 00 00 00 00 b2")
    assert p.activity_history_request(7)[:6] == hx("43 07 0f 00 5f 01")
    assert p.stress_history_request() == hx("37 00 00 00 00 00 00 00 00 00 00 00 00 00 00 37")
    assert p.hrv_history_request(1) == hx("39 01 00 00 00 00 00 00 00 00 00 00 00 00 00 3a")
    assert p.hrv_history_request(6)[:5] == hx("39 06 00 00 00")
    assert p.goals_read_request() == pkt("21 01")


@pytest.mark.parametrize("bad", [-1, 8, 255, 1.0, True, None, "1"])
def test_activity_history_request_range(bad):
    with pytest.raises(ValueError):
        p.activity_history_request(bad)


@pytest.mark.parametrize("bad", [-1, 7, 8, 1.0, True, None])
def test_hrv_history_request_range(bad):
    with pytest.raises(ValueError):
        p.hrv_history_request(bad)


def test_setting_read_requests():
    assert p.setting_read_request("hr") == pkt("16 01")
    assert p.setting_read_request("spo2") == pkt("2c 01")
    assert p.setting_read_request("stress") == pkt("36 01")
    assert p.setting_read_request("hrv") == pkt("38 01")
    assert p.setting_read_request("temperature") == pkt("3a 03 01")
    with pytest.raises(ValueError):
        p.setting_read_request("display")


def test_setting_write_requests():
    assert p.setting_write_request("hr", True) == pkt("16 02 01 05")
    assert p.setting_write_request("hr", True, 5) == hx(
        "16 02 01 05 00 00 00 00 00 00 00 00 00 00 00 1e"
    )
    assert p.setting_write_request("hr", True, 60) == pkt("16 02 01 3c")
    assert p.setting_write_request("hr", False) == pkt("16 02 02 1e")
    assert p.setting_write_request("hr", False, 10) == pkt("16 02 02 0a")
    assert p.setting_write_request("spo2", True) == pkt("2c 02 01")
    assert p.setting_write_request("spo2", False) == pkt("2c 02 00")
    assert p.setting_write_request("stress", True) == pkt("36 02 01")
    assert p.setting_write_request("stress", False) == pkt("36 02 00")
    assert p.setting_write_request("hrv", True) == pkt("38 02 01")
    assert p.setting_write_request("hrv", False) == pkt("38 02 00")
    assert p.setting_write_request("temperature", True) == pkt("3a 03 02 01")
    assert p.setting_write_request("temperature", False) == pkt("3a 03 02 00")


@pytest.mark.parametrize("minutes", [0, 1, 4, 7, 61, 65, 120, -5, 5.0, True, "5"])
def test_setting_write_hr_interval_must_be_multiple_of_5(minutes):
    with pytest.raises(ValueError):
        p.setting_write_request("hr", True, minutes)


def test_setting_write_bad_arguments():
    with pytest.raises(ValueError):
        p.setting_write_request("display", True)
    with pytest.raises(ValueError):
        p.setting_write_request("spo2", True, 5)  # no interval for this kind
    with pytest.raises(ValueError):
        p.setting_write_request("spo2", 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        p.setting_write_request("hr", None)  # type: ignore[arg-type]


def test_every_step_2_builder_output_is_permitted():
    packets = [p.setting_read_request(k) for k in p.SETTING_KINDS]
    packets += [p.setting_write_request(k, on) for k in p.SETTING_KINDS for on in (True, False)]
    packets += [p.setting_write_request("hr", True, m) for m in range(5, 61, 5)]
    packets += [p.activity_history_request(d) for d in range(8)]
    packets += [p.hrv_history_request(d) for d in range(7)]
    packets += [p.stress_history_request(), p.goals_read_request()]
    packets += [p.hr_history_request(datetime.date(2026, 11, 30) - datetime.timedelta(days=d)) for d in range(8)]
    for packet in packets:
        assert len(packet) == 16 and p.verify_packet(packet)
        assert p.is_permitted_v1(packet)
        assert packet[0] in p.ALLOWED_OPCODES


# --- Step 2: setting and goal replies ----------------------------------------------


def test_parse_setting_reply_hr():
    packet = pkt("16 01 02 1e 05")  # new RT09CR2 ring: off, 30 min
    assert p.parse_setting_reply(packet) == p.SettingState("hr", False, 30, packet.hex(), "read")
    on = p.parse_setting_reply(pkt("16 01 01 05 05"))
    assert (on.kind, on.enabled, on.interval_minutes, on.action) == ("hr", True, 5, "read")
    ack = p.parse_setting_reply(pkt("16 02 01 00"))
    assert ack.action == "write" and ack.interval_minutes is None


@pytest.mark.parametrize("op, kind", [("2c", "spo2"), ("36", "stress"), ("38", "hrv")])
def test_parse_setting_reply_on_off(op, kind):
    on = p.parse_setting_reply(pkt(f"{op} 01 01"))
    assert (on.kind, on.enabled, on.interval_minutes, on.action) == (kind, True, None, "read")
    off = p.parse_setting_reply(pkt(f"{op} 01 00"))
    assert off.enabled is False and off.raw_hex == pkt(f"{op} 01 00").hex()
    assert p.parse_setting_reply(pkt(f"{op} 02 01")).action == "write"
    assert p.parse_setting_reply(pkt(f"{op} 07 01")).action == "unknown"


def test_parse_setting_reply_temperature():
    on = p.parse_setting_reply(pkt("3a 03 01 01"))
    assert (on.kind, on.enabled, on.interval_minutes, on.action) == ("temperature", True, None, "read")
    assert p.parse_setting_reply(pkt("3a 03 01 00")).enabled is False
    assert p.parse_setting_reply(pkt("3a 03 02 01")).action == "write"
    with pytest.raises(ValueError):
        p.parse_setting_reply(pkt("3a 01 01 01"))


def test_parse_setting_reply_bad_input():
    for bad in (pkt("03 01 01"), pkt("96 ee"), pkt("16 01 01")[:10], b"", None):
        with pytest.raises(ValueError):
            p.parse_setting_reply(bad)


def test_parse_goals():
    # steps 8000 = 0x001f40, calories 300, distance 5000 m, sport 30 min, sleep 480 min
    packet = pkt("21 01 40 1f 00 2c 01 00 88 13 00 1e 00 e0 01")
    assert p.parse_goals(packet) == p.Goals(8000, 300, 5000, 30, 480, packet.hex())
    with pytest.raises(ValueError):
        p.parse_goals(pkt("03 01"))
    with pytest.raises(ValueError):
        p.parse_goals(packet[:8])


def test_error_replies_for_step_2_opcodes():
    assert p.is_error_reply(pkt("95 ee"))
    assert p.is_error_reply(pkt("c3 ee"))
    assert p.describe(pkt("b9 ee")) == "error reply to opcode 0x39"


def test_describe_step_2_replies():
    assert p.describe(pkt("16 01 01 05 05")) == "hr setting: on, every 5 min"
    assert p.describe(pkt("2c 01 00")) == "spo2 setting: off"
    assert p.describe(pkt("3a 03 02 01")) == "temperature setting write acknowledged"
    assert "unrecognised" in p.describe(pkt("3a 01"))
    assert p.describe(pkt("15 ff")) == "heart-rate history: no data"
    assert p.describe(pkt("43 f0 09 01")) == "activity history: header"
    assert p.describe(pkt("39 00 05 1e")) == "HRV history: header"
    assert p.describe(pkt("37 02 10 20")) == "stress history: packet 2"
    assert "8000 steps" in p.describe(pkt("21 01 40 1f 00"))


# --- Step 2: big data ----------------------------------------------------------------


def big(kind: int, payload: bytes) -> bytes:
    """Hand-build a big-data frame: bc <type> <len LE16> <crc LE16> <payload>."""
    crc = p.crc16_modbus(payload)
    return bytes([0xBC, kind]) + len(payload).to_bytes(2, "little") + crc.to_bytes(2, "little") + payload


def test_bigdata_header():
    assert p.bigdata_header(p.BIGDATA_TEMPERATURE) == (0x25, 1, 0x813E)
    assert p.bigdata_header(hx("bc 2a 00 00 ff ff")) == (0x2A, 0, 0xFFFF)
    assert p.bigdata_header(hx("bc 2a 00 00 ff")) is None  # too short
    assert p.bigdata_header(hx("bd 2a 00 00 ff ff")) is None
    assert p.bigdata_header(b"") is None
    assert p.bigdata_header(None) is None  # type: ignore[arg-type]


def test_bigdata_crc_ok():
    frame = big(0x2A, bytes(range(49)))
    assert p.bigdata_crc_ok(frame)
    assert p.bigdata_crc_ok(hx("bc 2a 00 00 ff ff"))  # empty reply from a new ring
    assert p.bigdata_crc_ok(hx("bc 25 02 00 81 b8 00 1e"))  # empty temperature day (RT09CR2)
    assert not p.bigdata_crc_ok(frame[:-1])  # truncated
    assert not p.bigdata_crc_ok(frame[:-1] + b"\xff")  # corrupted
    assert not p.bigdata_crc_ok(b"\x00" + frame[1:])
    assert not p.bigdata_crc_ok(b"")


def test_assembler_single_and_split_frames():
    frame = big(0x27, bytes(range(100)))
    asm = p.BigDataAssembler()
    assert asm.feed(frame) == frame
    assert not asm.pending
    # the same frame in 20-byte notifications
    parts = [frame[i : i + 20] for i in range(0, len(frame), 20)]
    results = [asm.feed(part) for part in parts]
    assert results[:-1] == [None] * (len(parts) - 1)
    assert results[-1] == frame
    assert not asm.pending and asm.warnings == []
    # and it is ready for the next one
    assert asm.feed(hx("bc 2a 00 00 ff ff")) == hx("bc 2a 00 00 ff ff")


def test_assembler_header_split_across_notifications():
    frame = big(0x25, b"\x00\x1e" + bytes(48))
    asm = p.BigDataAssembler()
    assert asm.feed(frame[:3]) is None
    assert asm.pending
    assert asm.feed(frame[3:]) == frame


def test_assembler_restarts_on_new_header_mid_frame():
    first = big(0x2A, bytes(98))
    second = big(0x25, b"\x00\x1e" + bytes(range(1, 49)))
    asm = p.BigDataAssembler()
    assert asm.feed(first[:20]) is None
    assert asm.feed(second[:20]) is None  # new header: the unfinished frame is dropped
    assert asm.feed(second[20:]) == second
    assert len(asm.warnings) == 1 and "restarting" in asm.warnings[0]


def test_assembler_does_not_restart_on_data_that_merely_starts_with_bc():
    # a continuation fragment whose first data byte is 0xbc (e.g. 38.8 C)
    payload = bytes(14) + b"\xbc\x30\x31\x32\x33\x34\x35" + bytes(20)
    frame = big(0x25, payload)
    asm = p.BigDataAssembler()
    assert asm.feed(frame[:20]) is None
    assert asm.feed(frame[20:]) == frame
    assert asm.warnings == []


def test_assembler_ignores_garbage_and_keeps_following_frame():
    asm = p.BigDataAssembler()
    assert asm.feed(b"") is None
    assert asm.feed(None) is None  # type: ignore[arg-type]
    assert asm.feed(hx("01 02 03")) is None  # no header: dropped
    assert not asm.pending and len(asm.warnings) == 1
    a, b = big(0x2A, bytes(10)), big(0x25, b"\x00\x1e")
    assert asm.feed(a + b[:4]) == a  # two frames run together
    assert asm.pending
    assert asm.feed(b[4:]) == b
    assert asm.feed(a + b"\x01\x02") == a  # trailing junk is dropped with a warning
    assert not asm.pending and len(asm.warnings) == 2


def test_assembler_drops_absurd_length_and_reset():
    asm = p.BigDataAssembler()
    assert asm.feed(hx("bc 27 ff ff 00 00 01 02")) is None
    assert not asm.pending and asm.warnings
    asm.feed(hx("bc 27 10 00 00 00"))
    assert asm.pending
    asm.reset()
    assert not asm.pending


def test_generic_colmi_name_and_hardware_model():
    from colmi_ring_tools import protocol as p
    assert p.ring_model_from_name('COLMI Ring 2') == 'COLMI'
    assert p.ring_model_from_hardware('RT09CR2_V3.0') == 'R09'
    assert p.ring_model_from_hardware('RT11CR_V1.0') == 'R12'
    assert p.ring_model_from_hardware('RT09_V3.1') == 'R09'
    assert p.ring_model_from_hardware('RT12CR2_V1.0') == 'Ring 2'  # COLMI Ring 2, not an R12
    assert p.ring_model_from_hardware('RT12COL_V1.0') is None
    assert p.ring_model_from_hardware('RT11_V9.9') is None
    assert p.ring_model_from_hardware(None) is None
    assert p.ring_model_from_hardware('XYZ') is None
