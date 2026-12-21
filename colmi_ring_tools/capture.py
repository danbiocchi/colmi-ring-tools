"""Append-only JSONL capture log: every packet sent or received, never rewritten.

One JSON object per line:
  t_utc      ISO-8601 UTC with microseconds, e.g. 2026-11-30T18:04:05.123456Z
  t_mono_ns  time.monotonic_ns() at write time (for intervals within one run)
  dir        "tx" | "rx" | "event"
  address    ring Bluetooth address
  name       advertised name, or null
  char       characteristic UUID, or null
  hex        payload as lowercase hex, no spaces ("" for events)
  note       free text, or null
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import time
from datetime import datetime, timezone
from typing import Iterator

DIRECTIONS = ("tx", "rx", "event")


def default_capture_dir() -> pathlib.Path:
    """<repo root>/data/captures, or $COLMI_RING_TOOLS_DATA if set."""
    override = os.environ.get("COLMI_RING_TOOLS_DATA")
    if override:
        return pathlib.Path(override)
    # colmi_ring_tools/capture.py -> the repo root is one level above the package
    return pathlib.Path(__file__).resolve().parents[1] / "data" / "captures"


class CaptureLog:
    def __init__(self, directory: pathlib.Path | str, session_name: str | None = None) -> None:
        directory = pathlib.Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        stem = "colmi-ring-tools-" + datetime.now().strftime("%Y%m%d-%H%M%S")
        if session_name:
            safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", session_name).strip("_.")
            if safe:
                stem += "-" + safe
        # Never reuse an existing file: two runs in the same second get -2, -3, ...
        path = directory / f"{stem}.jsonl"
        n = 2
        while True:
            try:
                self._file = open(path, "x", encoding="utf-8", newline="\n")
                break
            except FileExistsError:
                path = directory / f"{stem}-{n}.jsonl"
                n += 1
        self.path: pathlib.Path = path

    def write(
        self,
        *,
        direction: str,
        address: str,
        name: str | None,
        char_uuid: str | None,
        data: bytes,
        note: str | None = None,
    ) -> None:
        if direction not in DIRECTIONS:
            raise ValueError(f"direction must be one of {DIRECTIONS}, got {direction!r}")
        record = {
            "t_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "t_mono_ns": time.monotonic_ns(),
            "dir": direction,
            "address": address,
            "name": name,
            "char": char_uuid,
            "hex": bytes(data).hex(),
            "note": note,
        }
        self._file.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._file.flush()

    def event(self, address: str, name: str | None, note: str) -> None:
        self.write(direction="event", address=address, name=name, char_uuid=None, data=b"", note=note)

    def close(self) -> None:
        if not self._file.closed:
            self._file.close()

    def __enter__(self) -> "CaptureLog":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def read_capture(path: pathlib.Path | str) -> Iterator[dict]:
    """Yield each line of a capture file as a dict. Blank lines are skipped."""
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                yield json.loads(line)
