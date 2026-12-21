import json
import pathlib
import re
from datetime import datetime

import pytest

from colmi_ring_tools import capture
from colmi_ring_tools.capture import CaptureLog, default_capture_dir, read_capture

ADDR = "AA:BB:CC:DD:EE:FF"
CHAR = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"


def test_creates_directory_and_names_file(tmp_path):
    d = tmp_path / "a" / "b"
    with CaptureLog(d) as log:
        assert log.path.parent == d
        assert re.fullmatch(r"colmi-ring-tools-\d{8}-\d{6}\.jsonl", log.path.name)
    assert log.path.exists()


def test_session_name_in_file_name(tmp_path):
    with CaptureLog(tmp_path, "ring A/first") as log:
        assert re.fullmatch(r"colmi-ring-tools-\d{8}-\d{6}-ring_A_first\.jsonl", log.path.name)


def test_never_reuses_a_file(tmp_path):
    logs = [CaptureLog(str(tmp_path), "x") for _ in range(3)]
    for log in logs:
        log.close()
    assert len({log.path for log in logs}) == 3


def test_write_record_shape(tmp_path):
    with CaptureLog(tmp_path) as log:
        log.write(direction="tx", address=ADDR, name="R09_1234", char_uuid=CHAR,
                  data=bytes([0x03] + [0] * 14 + [0x03]), note="battery")
        log.write(direction="rx", address=ADDR, name=None, char_uuid=CHAR, data=bytearray(b"\xAB\xCD"))
    rows = list(read_capture(log.path))
    assert len(rows) == 2
    tx, rx = rows
    assert list(tx) == ["t_utc", "t_mono_ns", "dir", "address", "name", "char", "hex", "note"]
    assert tx["dir"] == "tx" and tx["address"] == ADDR and tx["name"] == "R09_1234"
    assert tx["char"] == CHAR and tx["note"] == "battery"
    assert tx["hex"] == "03" + "00" * 14 + "03"
    assert rx["hex"] == "abcd" and rx["name"] is None and rx["note"] is None
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", tx["t_utc"])
    datetime.strptime(tx["t_utc"], "%Y-%m-%dT%H:%M:%S.%fZ")
    assert isinstance(tx["t_mono_ns"], int) and rx["t_mono_ns"] >= tx["t_mono_ns"]


def test_event(tmp_path):
    with CaptureLog(tmp_path) as log:
        log.event(ADDR, "R09_1234", "connected")
    (row,) = read_capture(log.path)
    assert row["dir"] == "event" and row["hex"] == "" and row["char"] is None
    assert row["note"] == "connected" and row["name"] == "R09_1234"


def test_flushed_after_every_line(tmp_path):
    log = CaptureLog(tmp_path)
    try:
        log.event(ADDR, None, "one")
        # Read through a separate handle while the log is still open.
        assert len(log.path.read_text(encoding="utf-8").splitlines()) == 1
        log.write(direction="rx", address=ADDR, name=None, char_uuid=CHAR, data=b"\x01")
        lines = log.path.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        assert json.loads(lines[1])["hex"] == "01"
    finally:
        log.close()


def test_bad_direction_rejected(tmp_path):
    with CaptureLog(tmp_path) as log:
        with pytest.raises(ValueError):
            log.write(direction="up", address=ADDR, name=None, char_uuid=None, data=b"")
    assert list(read_capture(log.path)) == []


def test_close_is_idempotent(tmp_path):
    log = CaptureLog(tmp_path)
    log.close()
    log.close()


def test_default_capture_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("COLMI_RING_TOOLS_DATA", raising=False)
    d = default_capture_dir()
    pkg = pathlib.Path(capture.__file__).resolve().parent  # <repo>/colmi_ring_tools
    assert d == pkg.parent / "data" / "captures"
    assert pkg not in d.parents

    monkeypatch.setenv("COLMI_RING_TOOLS_DATA", str(tmp_path / "elsewhere"))
    assert default_capture_dir() == tmp_path / "elsewhere"
