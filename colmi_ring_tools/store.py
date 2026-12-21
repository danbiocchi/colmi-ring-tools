"""SQLite store: raw packets (kept forever) and decoded samples, per ring.

Layers (PLAN.md design rules):
  raw_packets   every tx/rx of a sync, append-only, never rewritten
  samples / sleep_sessions / sleep_stages   what the ring said, decoded
  (derived values come later and never overwrite either of the above)

Times are stored as ISO-8601 UTC text ("2026-11-30T18:04:05Z") with the local
UTC offset in minutes alongside. The ring runs on local wall-clock time, so
decoded samples arrive as NAIVE LOCAL datetimes and are converted here, one
timestamp at a time, so a week that spans a DST change is converted with the
right offset on each side of it.

Known limits, both in the hour of a clock change (the ring has no timezone and
simply keeps counting on the clock it was last given):
- Clocks go back: a naive local time in the repeated hour is ambiguous. The
  first occurrence (fold=0) is assumed.
- Clocks go forward: a local time in the skipped hour (02:30 on that night)
  is read with the offset from BEFORE the change, which is what a ring that
  has not been re-synced yet means by it. That is the same UTC instant as the
  wall-clock time one hour later (03:30), so two samples of one metric can
  land on one key. Within one add_samples() call the first one is kept and
  the other is counted in UpsertStats.collided, so a re-sync stays idempotent.

This module does not import history.py. Samples are any objects with
.metric, .start, .duration_s, .value; sleep sessions any objects with .start,
.end, .stages (each stage: .stage, .start, .minutes).
"""

from __future__ import annotations

import os
import pathlib
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Iterable

from . import __version__

SCHEMA_VERSION = 1
DB_FILENAME = "colmi-ring-tools.sqlite"

# Metric names daily_summary() understands. Other names are stored and show up
# in coverage(), they are just not summarised.
HR_METRICS = ("hr", "heart_rate")
STEPS_METRICS = ("steps",)
CALORIES_METRICS = ("calories",)
DISTANCE_METRICS = ("distance_m", "distance")
SPO2_MIN_METRICS = ("spo2_min", "spo2")
SPO2_MAX_METRICS = ("spo2_max", "spo2")
HRV_METRICS = ("hrv",)
STRESS_METRICS = ("stress",)
TEMP_METRICS = ("skin_temp_c", "temperature", "skin_temp", "temp")

# Resting HR = lowest mean over any 30-minute window (both ends included) that
# holds at least this many HR samples. 3 fits both the 5-minute and the
# 15-minute logging cadence seen on these rings.
RESTING_WINDOW = timedelta(minutes=30)
RESTING_MIN_SAMPLES = 3

AWAKE_STAGE = "awake"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
    id INTEGER PRIMARY KEY,
    address TEXT NOT NULL UNIQUE,
    name TEXT,
    model TEXT,
    hardware TEXT,
    firmware TEXT,
    label TEXT,
    first_seen_utc TEXT NOT NULL,
    last_seen_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id),
    started_utc TEXT NOT NULL,
    finished_utc TEXT,
    tz_offset_min INTEGER,
    colmi_ring_tools_version TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS raw_packets (
    id INTEGER PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id),
    sync_run_id INTEGER REFERENCES sync_runs(id),
    t_utc TEXT NOT NULL,
    dir TEXT NOT NULL,
    char TEXT,
    hex TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS raw_packets_run ON raw_packets(sync_run_id);
CREATE TABLE IF NOT EXISTS samples (
    device_id INTEGER NOT NULL REFERENCES devices(id),
    metric TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    duration_s INTEGER NOT NULL,
    value REAL NOT NULL,
    local_offset_min INTEGER NOT NULL,
    sync_run_id INTEGER REFERENCES sync_runs(id),
    PRIMARY KEY (device_id, metric, start_utc)
);
CREATE TABLE IF NOT EXISTS sleep_sessions (
    id INTEGER PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id),
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    local_offset_min INTEGER NOT NULL,
    end_offset_min INTEGER,
    sync_run_id INTEGER REFERENCES sync_runs(id),
    UNIQUE (device_id, start_utc)
);
CREATE TABLE IF NOT EXISTS sleep_stages (
    session_id INTEGER NOT NULL REFERENCES sleep_sessions(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    stage TEXT NOT NULL,
    start_utc TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE TABLE IF NOT EXISTS settings_log (
    device_id INTEGER NOT NULL REFERENCES devices(id),
    t_utc TEXT NOT NULL,
    kind TEXT NOT NULL,
    enabled INTEGER,
    interval_minutes INTEGER,
    raw_hex TEXT
);
"""


@dataclass(frozen=True)
class UpsertStats:
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    collided: int = 0  # not stored: same UTC instant as an earlier sample of this batch

    @property
    def total(self) -> int:
        return self.new + self.changed + self.unchanged


def default_data_dir() -> pathlib.Path:
    """<repo root>/data, or $COLMI_RING_TOOLS_DATA if set."""
    override = os.environ.get("COLMI_RING_TOOLS_DATA")
    if override:
        return pathlib.Path(override)
    # colmi_ring_tools/store.py -> the repo root is one level above the package
    return pathlib.Path(__file__).resolve().parents[1] / "data"


def default_db_path() -> pathlib.Path:
    return default_data_dir() / DB_FILENAME


# ---------------------------------------------------------------- time helpers


def format_utc(dt: datetime) -> str:
    """Aware datetime -> '2026-11-30T18:04:05Z' (microseconds only if non-zero)."""
    dt = dt.astimezone(timezone.utc)
    if dt.microsecond:
        return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> datetime:
    """Inverse of format_utc(); returns an aware UTC datetime."""
    fmt = "%Y-%m-%dT%H:%M:%S.%fZ" if "." in text else "%Y-%m-%dT%H:%M:%SZ"
    return datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)


def local_to_utc(local: datetime, tz: tzinfo | None = None) -> tuple[str, int]:
    """Naive local wall-clock time -> (UTC text, UTC offset in minutes used).

    tz=None means the system local zone. The offset is looked up for this
    timestamp, so DST is handled per sample. An already-aware datetime is
    taken as it is and tz is ignored.

    The offset returned is always (local wall clock - UTC instant), so the
    pair converts back to exactly the local time that was given. That matters
    for a time in the hour skipped when clocks go forward: the platform may
    report the offset of the hour after it, which would not match the input.
    """
    if local.tzinfo is None:
        aware = local.astimezone() if tz is None else local.replace(tzinfo=tz)
    else:
        aware = local
    if aware.utcoffset() is None:
        raise ValueError(f"tzinfo {tz!r} gave no UTC offset for {local!r}")
    utc = aware.astimezone(timezone.utc)
    wall = local.replace(tzinfo=None)
    if local.tzinfo is None:
        # A wall-clock time that does not exist (skipped hour) does not survive
        # the trip to UTC and back. Zone implementations disagree on which
        # offset they pick for it; settle on the one from before the change,
        # which is the later of the two possible UTC instants.
        back = (utc.astimezone() if tz is None else utc.astimezone(tz)).replace(tzinfo=None)
        if back < wall:
            utc += wall - back
    offset = wall - utc.replace(tzinfo=None)
    return format_utc(utc), round(offset.total_seconds() / 60)


def _to_local(utc_text: str, offset_min: int) -> datetime:
    """Stored UTC text + stored offset -> naive local wall-clock datetime."""
    return parse_utc(utc_text).replace(tzinfo=None) + timedelta(minutes=offset_min)


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _utc_text(t: datetime | str | None) -> str:
    if t is None:
        return _now_utc()
    if isinstance(t, str):
        return t
    if t.tzinfo is None:
        raise ValueError("t_utc must be an aware datetime or an ISO-8601 UTC string")
    return format_utc(t)


# ------------------------------------------------------------------- the store


class Store:
    def __init__(self, path: pathlib.Path | str | None = None) -> None:
        self.path = pathlib.Path(path) if path is not None else default_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: no implicit transactions; _tx() makes them explicit.
        self._db = sqlite3.connect(self.path, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._create_schema()

    def _create_schema(self) -> None:
        self._db.executescript(_SCHEMA)
        # Added after the first databases were made: the offset at the END of a
        # sleep session (a night can span a clock change). NULL in older rows.
        columns = {r["name"] for r in self._db.execute("PRAGMA table_info(sleep_sessions)")}
        if "end_offset_min" not in columns:
            self._db.execute("ALTER TABLE sleep_sessions ADD COLUMN end_offset_min INTEGER")
        row = self._db.execute("SELECT version FROM schema_version").fetchone()
        if row is None:
            self._db.execute("INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,))
        elif row["version"] != SCHEMA_VERSION:
            found = row["version"]
            self._db.close()
            raise RuntimeError(
                f"{self.path} has schema version {found}, this colmi-ring-tools needs {SCHEMA_VERSION}"
            )

    @property
    def schema_version(self) -> int:
        return self._db.execute("SELECT version FROM schema_version").fetchone()["version"]

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    class _Tx:
        def __init__(self, db: sqlite3.Connection) -> None:
            self._db = db

        def __enter__(self) -> None:
            self._db.execute("BEGIN IMMEDIATE")

        def __exit__(self, exc_type: object, *rest: object) -> None:
            self._db.execute("COMMIT" if exc_type is None else "ROLLBACK")

    def _tx(self) -> "Store._Tx":
        """All-or-nothing block: commits on success, rolls back on any exception."""
        return Store._Tx(self._db)

    # ------------------------------------------------------------- devices

    def upsert_device(
        self,
        address: str,
        name: str | None = None,
        model: str | None = None,
        hardware: str | None = None,
        firmware: str | None = None,
    ) -> int:
        """Create the device or refresh it. None never erases a stored value."""
        now = _now_utc()
        with self._tx():
            row = self._db.execute("SELECT id FROM devices WHERE address = ?", (address,)).fetchone()
            if row is None:
                cur = self._db.execute(
                    "INSERT INTO devices (address, name, model, hardware, firmware,"
                    " first_seen_utc, last_seen_utc) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (address, name, model, hardware, firmware, now, now),
                )
                return int(cur.lastrowid)
            self._db.execute(
                "UPDATE devices SET name = COALESCE(?, name), model = COALESCE(?, model),"
                " hardware = COALESCE(?, hardware), firmware = COALESCE(?, firmware),"
                " last_seen_utc = ? WHERE id = ?",
                (name, model, hardware, firmware, now, row["id"]),
            )
            return int(row["id"])

    def set_label(self, address: str, label: str | None) -> None:
        cur = self._db.execute("UPDATE devices SET label = ? WHERE address = ?", (label, address))
        if cur.rowcount == 0:
            raise KeyError(f"no device with address {address!r}")

    def devices(self) -> list[dict]:
        rows = self._db.execute("SELECT * FROM devices ORDER BY id").fetchall()
        return [dict(r) for r in rows]

    # ----------------------------------------------------------- sync runs

    def start_sync(self, device_id: int, tz_offset_min: int, note: str | None = None) -> int:
        cur = self._db.execute(
            "INSERT INTO sync_runs (device_id, started_utc, tz_offset_min, colmi_ring_tools_version, note)"
            " VALUES (?, ?, ?, ?, ?)",
            (device_id, _now_utc(), tz_offset_min, __version__, note),
        )
        return int(cur.lastrowid)

    def finish_sync(self, run_id: int, note: str | None = None) -> None:
        """Stamp the end of a run. note: None for a complete run; for a run that
        was cut short, why ("aborted: ..."). A given note replaces the stored one."""
        self._db.execute(
            "UPDATE sync_runs SET finished_utc = ?, note = COALESCE(?, note) WHERE id = ?",
            (_now_utc(), note, run_id),
        )

    def sync_runs(self, device_id: int) -> list[dict]:
        rows = self._db.execute("SELECT * FROM sync_runs WHERE device_id = ? ORDER BY id", (device_id,))
        return [dict(r) for r in rows]

    # ---------------------------------------------------------- raw packets

    def add_raw(
        self,
        device_id: int,
        run_id: int | None,
        t_utc: datetime | str | None,
        direction: str,
        char: str | None,
        data: bytes,
    ) -> None:
        """Append one packet. t_utc: aware datetime, UTC text, or None for now."""
        if direction not in ("tx", "rx"):
            raise ValueError(f"direction must be 'tx' or 'rx', got {direction!r}")
        self._db.execute(
            "INSERT INTO raw_packets (device_id, sync_run_id, t_utc, dir, char, hex)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (device_id, run_id, _utc_text(t_utc), direction, char, bytes(data).hex()),
        )

    def raw_packets(self, device_id: int, run_id: int | None = None) -> list[dict]:
        """Stored packets in arrival order, with 'data' as bytes next to 'hex'."""
        sql = "SELECT * FROM raw_packets WHERE device_id = ?"
        args: list = [device_id]
        if run_id is not None:
            sql += " AND sync_run_id = ?"
            args.append(run_id)
        out = []
        for r in self._db.execute(sql + " ORDER BY id", args):
            d = dict(r)
            d["data"] = bytes.fromhex(d["hex"])
            out.append(d)
        return out

    # -------------------------------------------------------------- samples

    def add_samples(
        self,
        device_id: int,
        run_id: int | None,
        samples: Iterable,
        tz: tzinfo | None = None,
    ) -> UpsertStats:
        """Upsert decoded samples keyed by (device, metric, start). Newest value wins.

        Two samples of one call that fall on the same key (only possible in
        the hour of a clock change, see the module docstring) do not overwrite
        each other: the first is kept, the other counted as `collided`.
        """
        new = changed = unchanged = collided = 0
        seen: set[tuple[str, str]] = set()
        with self._tx():
            for s in samples:
                start_utc, offset = local_to_utc(s.start, tz)
                if (s.metric, start_utc) in seen:
                    collided += 1
                    continue
                seen.add((s.metric, start_utc))
                duration = int(s.duration_s)
                value = float(s.value)
                row = self._db.execute(
                    "SELECT duration_s, value FROM samples"
                    " WHERE device_id = ? AND metric = ? AND start_utc = ?",
                    (device_id, s.metric, start_utc),
                ).fetchone()
                if row is None:
                    self._db.execute(
                        "INSERT INTO samples (device_id, metric, start_utc, duration_s, value,"
                        " local_offset_min, sync_run_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (device_id, s.metric, start_utc, duration, value, offset, run_id),
                    )
                    new += 1
                elif row["value"] == value and row["duration_s"] == duration:
                    unchanged += 1
                else:
                    self._db.execute(
                        "UPDATE samples SET duration_s = ?, value = ?, local_offset_min = ?,"
                        " sync_run_id = ? WHERE device_id = ? AND metric = ? AND start_utc = ?",
                        (duration, value, offset, run_id, device_id, s.metric, start_utc),
                    )
                    changed += 1
        return UpsertStats(new, changed, unchanged, collided)

    def samples(self, device_id: int, metric: str | None = None) -> list[dict]:
        sql = "SELECT * FROM samples WHERE device_id = ?"
        args: list = [device_id]
        if metric is not None:
            sql += " AND metric = ?"
            args.append(metric)
        return [dict(r) for r in self._db.execute(sql + " ORDER BY metric, start_utc", args)]

    # ---------------------------------------------------------------- sleep

    def add_sleep(
        self,
        device_id: int,
        run_id: int | None,
        sessions: Iterable,
        tz: tzinfo | None = None,
    ) -> UpsertStats:
        """Upsert sleep sessions keyed by (device, start).

        A session already stored with a different end or stage list has its
        stages replaced as a whole, inside one transaction.
        """
        new = changed = unchanged = 0
        with self._tx():
            for sess in sessions:
                start_utc, offset = local_to_utc(sess.start, tz)
                end_utc, end_offset = local_to_utc(sess.end, tz)
                stages = [
                    (seq, st.stage, local_to_utc(st.start, tz)[0], int(st.minutes))
                    for seq, st in enumerate(sess.stages)
                ]
                row = self._db.execute(
                    "SELECT id, end_utc, end_offset_min FROM sleep_sessions"
                    " WHERE device_id = ? AND start_utc = ?",
                    (device_id, start_utc),
                ).fetchone()
                if row is None:
                    cur = self._db.execute(
                        "INSERT INTO sleep_sessions (device_id, start_utc, end_utc,"
                        " local_offset_min, end_offset_min, sync_run_id) VALUES (?, ?, ?, ?, ?, ?)",
                        (device_id, start_utc, end_utc, offset, end_offset, run_id),
                    )
                    session_id = int(cur.lastrowid)
                    new += 1
                else:
                    session_id = int(row["id"])
                    stored = [
                        tuple(r)
                        for r in self._db.execute(
                            "SELECT seq, stage, start_utc, minutes FROM sleep_stages"
                            " WHERE session_id = ? ORDER BY seq",
                            (session_id,),
                        )
                    ]
                    if row["end_utc"] == end_utc and stored == stages:
                        if row["end_offset_min"] is None:  # row from before the column existed
                            self._db.execute(
                                "UPDATE sleep_sessions SET end_offset_min = ? WHERE id = ?",
                                (end_offset, session_id),
                            )
                        unchanged += 1
                        continue
                    self._db.execute(
                        "UPDATE sleep_sessions SET end_utc = ?, local_offset_min = ?,"
                        " end_offset_min = ?, sync_run_id = ? WHERE id = ?",
                        (end_utc, offset, end_offset, run_id, session_id),
                    )
                    self._db.execute("DELETE FROM sleep_stages WHERE session_id = ?", (session_id,))
                    changed += 1
                self._db.executemany(
                    "INSERT INTO sleep_stages (session_id, seq, stage, start_utc, minutes)"
                    " VALUES (?, ?, ?, ?, ?)",
                    [(session_id, *st) for st in stages],
                )
        return UpsertStats(new, changed, unchanged)

    def sleep_sessions(self, device_id: int) -> list[dict]:
        """Stored sessions, oldest first, each with its 'stages' list."""
        out = []
        for r in self._db.execute(
            "SELECT * FROM sleep_sessions WHERE device_id = ? ORDER BY start_utc", (device_id,)
        ).fetchall():
            d = dict(r)
            d["stages"] = [
                dict(s)
                for s in self._db.execute(
                    "SELECT seq, stage, start_utc, minutes FROM sleep_stages"
                    " WHERE session_id = ? ORDER BY seq",
                    (d["id"],),
                )
            ]
            out.append(d)
        return out

    # ------------------------------------------------------------- settings

    def log_setting(
        self,
        device_id: int,
        kind: str,
        enabled: bool | None = None,
        interval_minutes: int | None = None,
        raw: bytes = b"",
        t_utc: datetime | str | None = None,
    ) -> None:
        """Record a setting as read from (or written to) the ring. Append-only."""
        self._db.execute(
            "INSERT INTO settings_log (device_id, t_utc, kind, enabled, interval_minutes, raw_hex)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                device_id,
                _utc_text(t_utc),
                kind,
                None if enabled is None else int(bool(enabled)),
                interval_minutes,
                bytes(raw).hex(),
            ),
        )

    def settings_log(self, device_id: int) -> list[dict]:
        rows = self._db.execute(
            "SELECT * FROM settings_log WHERE device_id = ? ORDER BY rowid", (device_id,)
        )
        return [dict(r) for r in rows]

    # -------------------------------------------------------------- reading

    def coverage(self, device_id: int) -> dict[str, dict]:
        """Per metric: first and last start (UTC text) and row count. Sleep is listed as 'sleep'."""
        out: dict[str, dict] = {}
        for r in self._db.execute(
            "SELECT metric, MIN(start_utc) AS first, MAX(start_utc) AS last, COUNT(*) AS n"
            " FROM samples WHERE device_id = ? GROUP BY metric ORDER BY metric",
            (device_id,),
        ):
            out[r["metric"]] = {"first": r["first"], "last": r["last"], "count": r["n"]}
        r = self._db.execute(
            "SELECT MIN(start_utc) AS first, MAX(start_utc) AS last, COUNT(*) AS n"
            " FROM sleep_sessions WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        if r["n"]:
            out["sleep"] = {"first": r["first"], "last": r["last"], "count": r["n"]}
        return out

    def _samples_on(self, device_id: int, local_date: date) -> dict[str, list[tuple[datetime, float]]]:
        """metric -> [(naive local start, value)] for samples whose local date matches."""
        # Offsets are within +-14 h, so a UTC window one day wider on each side holds them all.
        midnight = datetime(local_date.year, local_date.month, local_date.day, tzinfo=timezone.utc)
        lo = format_utc(midnight - timedelta(days=1))
        hi = format_utc(midnight + timedelta(days=2))
        out: dict[str, list[tuple[datetime, float]]] = {}
        for r in self._db.execute(
            "SELECT metric, start_utc, value, local_offset_min FROM samples"
            " WHERE device_id = ? AND start_utc >= ? AND start_utc < ? ORDER BY start_utc",
            (device_id, lo, hi),
        ):
            local = _to_local(r["start_utc"], r["local_offset_min"])
            if local.date() == local_date:
                out.setdefault(r["metric"], []).append((local, r["value"]))
        return out

    def _sleep_on(self, device_id: int, local_date: date) -> dict | None:
        """Sleep that ENDED on local_date (last night's sleep belongs to the morning)."""
        midnight = datetime(local_date.year, local_date.month, local_date.day, tzinfo=timezone.utc)
        lo = format_utc(midnight - timedelta(days=1))
        hi = format_utc(midnight + timedelta(days=2))
        starts, ends = [], []
        by_stage: dict[str, int] = {}
        for r in self._db.execute(
            "SELECT id, start_utc, end_utc, local_offset_min, end_offset_min FROM sleep_sessions"
            " WHERE device_id = ? AND end_utc >= ? AND end_utc < ? ORDER BY start_utc",
            (device_id, lo, hi),
        ).fetchall():
            # The start and the end each have their own offset: a night can span
            # a clock change. Rows from before end_offset_min existed fall back
            # to the start offset.
            end_offset = r["end_offset_min"]
            if end_offset is None:
                end_offset = r["local_offset_min"]
            end_local = _to_local(r["end_utc"], end_offset)
            if end_local.date() != local_date:
                continue
            starts.append(_to_local(r["start_utc"], r["local_offset_min"]))
            ends.append(end_local)
            for s in self._db.execute(
                "SELECT stage, minutes FROM sleep_stages WHERE session_id = ?", (r["id"],)
            ):
                by_stage[s["stage"]] = by_stage.get(s["stage"], 0) + s["minutes"]
        if not starts:
            return None
        total = sum(by_stage.values())
        return {
            "start": min(starts).isoformat(),
            "end": max(ends).isoformat(),
            "minutes_total": total,
            "minutes_asleep": total - by_stage.get(AWAKE_STAGE, 0),
            "minutes_by_stage": by_stage,
            "sessions": len(starts),
        }

    def daily_summary(self, device_id: int, local_date: date) -> dict:
        """One local calendar day of one ring. None wherever there is no data.

        steps / calories / distance_m are sums of the day's buckets (calories in
        the ring's raw unit). Sleep is the sleep that ended on this date;
        minutes_total counts every stage including awake.
        """
        by_metric = self._samples_on(device_id, local_date)

        def values(names: tuple[str, ...]) -> list[float]:
            return [v for name in names for _, v in by_metric.get(name, [])]

        def agg(fn, names: tuple[str, ...]):
            vals = values(names)
            return fn(vals) if vals else None

        def mean(vals: list[float]) -> float:
            return sum(vals) / len(vals)

        hr = sorted(p for name in HR_METRICS for p in by_metric.get(name, []))
        return {
            "date": local_date.isoformat(),
            "hr_min": agg(min, HR_METRICS),
            "hr_max": agg(max, HR_METRICS),
            "hr_avg": agg(mean, HR_METRICS),
            "hr_count": len(hr),
            "resting_hr": _resting_hr(hr),
            "steps": agg(sum, STEPS_METRICS),
            "calories": agg(sum, CALORIES_METRICS),
            "distance_m": agg(sum, DISTANCE_METRICS),
            "spo2_min": agg(min, SPO2_MIN_METRICS),
            "spo2_max": agg(max, SPO2_MAX_METRICS),
            "hrv_avg": agg(mean, HRV_METRICS),
            "stress_avg": agg(mean, STRESS_METRICS),
            "skin_temp_min": agg(min, TEMP_METRICS),
            "skin_temp_max": agg(max, TEMP_METRICS),
            "sleep": self._sleep_on(device_id, local_date),
        }


def _resting_hr(hr: list[tuple[datetime, float]]) -> float | None:
    """Lowest mean over a 30-minute window of time-sorted (start, bpm) pairs."""
    best = None
    for i, (t0, _) in enumerate(hr):
        window = []
        for t, v in hr[i:]:
            if t - t0 > RESTING_WINDOW:
                break
            window.append(v)
        if len(window) >= RESTING_MIN_SAMPLES:
            m = sum(window) / len(window)
            if best is None or m < best:
                best = m
    return best
