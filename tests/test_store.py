import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo

import pytest

from colmi_ring_tools import store
from colmi_ring_tools.store import Store, UpsertStats

ADDR = "AA:BB:CC:DD:EE:01"
UTC = timezone.utc
EST_FIXED = timezone(timedelta(hours=-5))


# Stand-ins for history.Sample / SleepSession / SleepStage (store.py is duck-typed).
@dataclass(frozen=True)
class Sample:
    metric: str
    start: datetime
    duration_s: int
    value: float


@dataclass(frozen=True)
class SleepStage:
    stage: str
    start: datetime
    minutes: int


@dataclass(frozen=True)
class SleepSession:
    start: datetime
    end: datetime
    stages: list = field(default_factory=list)


class Eastern2026(tzinfo):
    """US Eastern for 2026 only: EDT from 8 Mar 02:00 until 1 Nov 02:00 local."""

    def _is_dst(self, dt: datetime) -> bool:
        wall = dt.replace(tzinfo=None)
        if datetime(2026, 11, 1, 1) <= wall < datetime(2026, 11, 1, 2):
            return dt.fold == 0  # the repeated hour
        return datetime(2026, 3, 8, 2) <= wall < datetime(2026, 11, 1, 1)

    def utcoffset(self, dt):
        return timedelta(hours=-4 if self._is_dst(dt) else -5)

    def dst(self, dt):
        return timedelta(hours=1 if self._is_dst(dt) else 0)

    def tzname(self, dt):
        return "EDT" if self._is_dst(dt) else "EST"


@pytest.fixture
def st(tmp_path):
    with Store(tmp_path / "t.sqlite") as s:
        yield s


@pytest.fixture
def dev(st):
    return st.upsert_device(ADDR, name="COLMI Ring 2", model="R09")


def count(st, table):
    return st._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ---------------------------------------------------------------- schema, paths


def test_schema_created(tmp_path):
    path = tmp_path / "sub" / "t.sqlite"
    with Store(path) as s:
        assert s.schema_version == store.SCHEMA_VERSION
    db = sqlite3.connect(path)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables >= {
        "schema_version", "devices", "sync_runs", "raw_packets", "samples",
        "sleep_sessions", "sleep_stages", "settings_log",
    }
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    db.close()


def test_foreign_keys_enforced(st):
    with pytest.raises(sqlite3.IntegrityError):
        st.start_sync(999, 0)


def test_reopen_keeps_data_and_single_version_row(tmp_path):
    path = tmp_path / "t.sqlite"
    with Store(path) as s:
        s.upsert_device(ADDR)
    with Store(path) as s:
        assert [d["address"] for d in s.devices()] == [ADDR]
        assert count(s, "schema_version") == 1


def test_wrong_schema_version_refused(tmp_path):
    path = tmp_path / "t.sqlite"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("UPDATE schema_version SET version = 99")
    db.commit()
    db.close()
    with pytest.raises(RuntimeError):
        Store(path)


def test_default_path_honours_env(tmp_path, monkeypatch):
    monkeypatch.setenv("COLMI_RING_TOOLS_DATA", str(tmp_path / "d"))
    assert store.default_db_path() == tmp_path / "d" / "colmi-ring-tools.sqlite"
    with Store() as s:
        assert s.path == tmp_path / "d" / "colmi-ring-tools.sqlite"
    monkeypatch.delenv("COLMI_RING_TOOLS_DATA")
    p = store.default_db_path()
    assert p.name == "colmi-ring-tools.sqlite" and p.parent.name == "data"
    assert p.parent.parent == store.pathlib.Path(store.__file__).resolve().parents[1]


# ---------------------------------------------------------------------- devices


def test_upsert_device_and_label(st):
    a = st.upsert_device(ADDR, name="COLMI Ring 2")
    b = st.upsert_device(ADDR, hardware="RT09CR2_V3.0", firmware="RT09CR2_3.00.02_260916")
    other = st.upsert_device("AA:BB:CC:DD:EE:02", name="R12")
    assert a == b != other
    st.set_label(ADDR, "A")
    d = st.devices()
    assert len(d) == 2
    assert d[0]["name"] == "COLMI Ring 2"  # None did not erase it
    assert d[0]["hardware"] == "RT09CR2_V3.0"
    assert d[0]["label"] == "A" and d[1]["label"] is None
    assert d[0]["first_seen_utc"] <= d[0]["last_seen_utc"]
    with pytest.raises(KeyError):
        st.set_label("nope", "X")


def test_sync_run(st, dev):
    run = st.start_sync(dev, -300, note="first")
    row = dict(st._db.execute("SELECT * FROM sync_runs WHERE id = ?", (run,)).fetchone())
    assert row["tz_offset_min"] == -300 and row["note"] == "first"
    assert row["finished_utc"] is None and row["colmi_ring_tools_version"]
    st.finish_sync(run)
    assert st._db.execute("SELECT finished_utc FROM sync_runs").fetchone()[0].endswith("Z")
    assert st.sync_runs(dev)[0]["note"] == "first"  # no note given: the stored one stays
    st.finish_sync(run, note="aborted: RingError: The ring disconnected. (during hr)")
    assert st.sync_runs(dev)[0]["note"].startswith("aborted: RingError")


# ------------------------------------------------------------------ raw packets


def test_raw_packet_round_trip(st, dev):
    run = st.start_sync(dev, 0)
    tx = bytes.fromhex("03000000000000000000000000000003")
    rx = bytes.fromhex("03550000000000000000000000000058")
    st.add_raw(dev, run, datetime(2026, 11, 30, 18, 4, 5, 123456, tzinfo=UTC), "tx", "6e400002", tx)
    st.add_raw(dev, run, "2026-11-30T18:04:05.200000Z", "rx", "6e400003", bytearray(rx))
    st.add_raw(dev, run, None, "rx", None, b"")
    got = st.raw_packets(dev, run)
    assert [(p["dir"], p["char"], p["data"]) for p in got] == [
        ("tx", "6e400002", tx), ("rx", "6e400003", rx), ("rx", None, b""),
    ]
    assert got[0]["t_utc"] == "2026-11-30T18:04:05.123456Z"
    assert got[0]["hex"] == tx.hex()
    assert st.raw_packets(dev) == got
    assert st.raw_packets(dev, run + 1) == []


def test_raw_rejects_bad_direction_and_naive_time(st, dev):
    with pytest.raises(ValueError):
        st.add_raw(dev, None, None, "event", None, b"")
    with pytest.raises(ValueError):
        st.add_raw(dev, None, datetime(2026, 11, 30), "rx", None, b"")
    assert count(st, "raw_packets") == 0


# ---------------------------------------------------------------------- samples


def hr_samples():
    base = datetime(2026, 11, 29, 10, 0)
    return [Sample("hr", base + timedelta(minutes=5 * i), 300, 60 + i) for i in range(6)]


def test_resync_is_idempotent(st, dev):
    r1 = st.start_sync(dev, -300)
    assert st.add_samples(dev, r1, hr_samples(), EST_FIXED) == UpsertStats(6, 0, 0)
    r2 = st.start_sync(dev, -300)
    assert st.add_samples(dev, r2, hr_samples(), EST_FIXED) == UpsertStats(0, 0, 6)
    assert count(st, "samples") == 6
    # untouched rows still point at the run that first brought them
    assert {s["sync_run_id"] for s in st.samples(dev)} == {r1}


def test_changed_value_detected(st, dev):
    r1 = st.start_sync(dev, -300)
    st.add_samples(dev, r1, hr_samples(), EST_FIXED)
    again = hr_samples()
    again[2] = Sample("hr", again[2].start, 300, 99)
    again.append(Sample("hr", datetime(2026, 11, 29, 10, 30), 300, 70))
    r2 = st.start_sync(dev, -300)
    stats = st.add_samples(dev, r2, again, EST_FIXED)
    assert stats == UpsertStats(new=1, changed=1, unchanged=5)
    assert stats.total == 7
    rows = st.samples(dev, "hr")
    assert len(rows) == 7
    assert rows[2]["value"] == 99 and rows[2]["sync_run_id"] == r2
    assert rows[0]["sync_run_id"] == r1


def test_same_time_different_metric_or_device_are_separate(st, dev):
    other = st.upsert_device("AA:BB:CC:DD:EE:02")
    t = datetime(2026, 11, 29, 10, 0)
    st.add_samples(dev, None, [Sample("hr", t, 300, 60), Sample("stress", t, 1800, 30)], UTC)
    assert st.add_samples(other, None, [Sample("hr", t, 300, 61)], UTC) == UpsertStats(1, 0, 0)
    assert count(st, "samples") == 3
    assert st.samples(other)[0]["value"] == 61


def test_add_samples_rolls_back_on_error(st, dev):
    bad = [Sample("hr", datetime(2026, 11, 29, 10, 0), 300, 60), object()]
    with pytest.raises(AttributeError):
        st.add_samples(dev, None, bad, UTC)
    assert count(st, "samples") == 0


def test_stored_time_format(st, dev):
    st.add_samples(dev, None, [Sample("hr", datetime(2026, 11, 29, 10, 0), 300, 60)], EST_FIXED)
    row = st.samples(dev)[0]
    assert row["start_utc"] == "2026-11-29T15:00:00Z"
    assert row["local_offset_min"] == -300


# -------------------------------------------------------------------------- DST


def check_dst_boundary(tz):
    f = store.local_to_utc
    assert f(datetime(2026, 10, 31, 23, 30), tz) == ("2026-11-01T03:30:00Z", -240)
    assert f(datetime(2026, 11, 1, 0, 30), tz) == ("2026-11-01T04:30:00Z", -240)
    # the repeated hour: first occurrence unless fold=1
    assert f(datetime(2026, 11, 1, 1, 30), tz) == ("2026-11-01T05:30:00Z", -240)
    assert f(datetime(2026, 11, 1, 1, 30, fold=1), tz) == ("2026-11-01T06:30:00Z", -300)
    assert f(datetime(2026, 11, 1, 2, 30), tz) == ("2026-11-01T07:30:00Z", -300)
    assert f(datetime(2026, 11, 2, 12, 0), tz) == ("2026-11-02T17:00:00Z", -300)


def test_dst_boundary_handmade_tz():
    check_dst_boundary(Eastern2026())


def test_dst_boundary_zoneinfo():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        tz = zoneinfo.ZoneInfo("America/New_York")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no tz database on this machine (tzdata not installed)")
    check_dst_boundary(tz)


def check_spring_forward(tz):
    # 2026-03-08 02:00 -> 03:00 in US Eastern: 02:30 does not exist on the wall
    # clock, but a ring that was not re-synced yet still reports that slot.
    f = store.local_to_utc
    assert f(datetime(2026, 3, 8, 1, 30), tz) == ("2026-03-08T06:30:00Z", -300)
    gap = f(datetime(2026, 3, 8, 2, 30), tz)
    assert gap == ("2026-03-08T07:30:00Z", -300)  # read with the offset from before the change
    assert f(datetime(2026, 3, 8, 3, 30), tz) == ("2026-03-08T07:30:00Z", -240)
    assert store._to_local(*gap) == datetime(2026, 3, 8, 2, 30)  # the pair is self-consistent


def test_spring_forward_handmade_tz():
    check_spring_forward(Eastern2026())


def test_spring_forward_zoneinfo():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        tz = zoneinfo.ZoneInfo("America/New_York")
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no tz database on this machine (tzdata not installed)")
    check_spring_forward(tz)


def test_offset_always_matches_the_instant_in_the_system_zone():
    # Review finding: on Windows the system zone gave 02:30 the offset of 03:30.
    # Whatever the system zone is, every time of a year must convert back to itself.
    t = datetime(2026, 1, 1, 0, 30)
    while t.year == 2026:
        text, offset = store.local_to_utc(t)
        assert store._to_local(text, offset) == t, t
        t += timedelta(hours=1)


def test_samples_colliding_in_the_skipped_hour_stay_idempotent(st, dev):
    tz = Eastern2026()
    samples = [
        Sample("hr", datetime(2026, 3, 8, 1, 30), 300, 60),
        Sample("hr", datetime(2026, 3, 8, 2, 30), 300, 61),  # skipped hour: 07:30Z
        Sample("hr", datetime(2026, 3, 8, 3, 30), 300, 62),  # also 07:30Z
        Sample("stress", datetime(2026, 3, 8, 3, 30), 1800, 40),  # another metric: no collision
    ]
    assert st.add_samples(dev, None, samples, tz) == UpsertStats(new=3, collided=1)
    # a re-sync changes nothing (it used to flip the row back and forth)
    assert st.add_samples(dev, None, samples, tz) == UpsertStats(unchanged=3, collided=1)
    rows = st.samples(dev, "hr")
    assert [(r["start_utc"], r["value"], r["local_offset_min"]) for r in rows] == [
        ("2026-03-08T06:30:00Z", 60, -300),
        ("2026-03-08T07:30:00Z", 61, -300),
    ]


def test_sleep_across_a_clock_change_ends_at_the_right_wall_time(st, dev):
    # Review finding: the wake time was converted with the offset of the start.
    tz = Eastern2026()
    start, end = datetime(2026, 10, 31, 23, 0), datetime(2026, 11, 1, 6, 40)  # EDT -> EST
    st.add_sleep(dev, None, [SleepSession(start, end, [SleepStage("light", start, 520)])], tz)
    row = st.sleep_sessions(dev)[0]
    assert (row["start_utc"], row["local_offset_min"]) == ("2026-11-01T03:00:00Z", -240)
    assert (row["end_utc"], row["end_offset_min"]) == ("2026-11-01T11:40:00Z", -300)
    sleep = st.daily_summary(dev, date(2026, 11, 1))["sleep"]
    assert (sleep["start"], sleep["end"]) == ("2026-10-31T23:00:00", "2026-11-01T06:40:00")


def test_database_from_before_end_offset_is_upgraded_in_place(tmp_path):
    path = tmp_path / "old.sqlite"
    db = sqlite3.connect(path)
    db.executescript(store._SCHEMA.replace("    end_offset_min INTEGER,\n", ""))
    db.execute("INSERT INTO schema_version (version) VALUES (1)")
    db.execute("INSERT INTO devices (id, address, first_seen_utc, last_seen_utc) VALUES (1, ?, 'x', 'x')", (ADDR,))
    db.execute(
        "INSERT INTO sleep_sessions (device_id, start_utc, end_utc, local_offset_min)"
        " VALUES (1, '2026-11-29T04:00:00Z', '2026-11-29T11:00:00Z', -300)"
    )
    db.commit()
    assert "end_offset_min" not in {r[1] for r in db.execute("PRAGMA table_info(sleep_sessions)")}
    db.close()
    with Store(path) as s:
        assert s.sleep_sessions(1)[0]["end_offset_min"] is None
        # the old row is still summarised (with the start offset) ...
        assert s.daily_summary(1, date(2026, 11, 29))["sleep"]["end"] == "2026-11-29T06:00:00"
        # ... and gets its end offset the next time the same night is synced
        same = SleepSession(datetime(2026, 11, 28, 23, 0), datetime(2026, 11, 29, 6, 0), [])
        assert s.add_sleep(1, None, [same], EST_FIXED) == UpsertStats(unchanged=1)
        assert s.sleep_sessions(1)[0]["end_offset_min"] == -300


def test_dst_week_stored_per_sample_and_summarised_by_local_date(st, dev):
    tz = Eastern2026()
    samples = [
        Sample("steps", datetime(2026, 10, 31, 23, 45), 900, 10),  # EDT, 03:45Z on 1 Nov
        Sample("steps", datetime(2026, 11, 1, 0, 15), 900, 20),    # EDT
        Sample("steps", datetime(2026, 11, 1, 23, 45), 900, 40),   # EST, 04:45Z on 2 Nov
        Sample("steps", datetime(2026, 11, 2, 0, 15), 900, 80),    # EST
    ]
    st.add_samples(dev, None, samples, tz)
    rows = st.samples(dev, "steps")
    assert [(r["start_utc"], r["local_offset_min"]) for r in rows] == [
        ("2026-11-01T03:45:00Z", -240),
        ("2026-11-01T04:15:00Z", -240),
        ("2026-11-02T04:45:00Z", -300),
        ("2026-11-02T05:15:00Z", -300),
    ]
    assert st.daily_summary(dev, date(2026, 10, 31))["steps"] == 10
    assert st.daily_summary(dev, date(2026, 11, 1))["steps"] == 60
    assert st.daily_summary(dev, date(2026, 11, 2))["steps"] == 80


def test_default_tz_is_system_local():
    naive = datetime(2026, 7, 1, 12, 0)
    aware = naive.astimezone()
    text, offset = store.local_to_utc(naive)
    assert store.parse_utc(text) == aware
    assert offset == aware.utcoffset().total_seconds() / 60


def test_aware_datetime_passes_through():
    aware = datetime(2026, 7, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    assert store.local_to_utc(aware, EST_FIXED) == ("2026-07-01T10:00:00Z", 120)


# ------------------------------------------------------------------------ sleep


def night(deep_minutes=60):
    start = datetime(2026, 11, 28, 23, 0)
    stages = [
        SleepStage("light", start, 120),
        SleepStage("deep", start + timedelta(minutes=120), deep_minutes),
        SleepStage("rem", start + timedelta(minutes=120 + deep_minutes), 90),
        SleepStage("awake", start + timedelta(minutes=210 + deep_minutes), 10),
        SleepStage("light", start + timedelta(minutes=220 + deep_minutes), 140),
    ]
    return SleepSession(start, start + timedelta(minutes=360 + deep_minutes), stages)


def test_sleep_idempotent_and_replace(st, dev):
    r1 = st.start_sync(dev, -300)
    assert st.add_sleep(dev, r1, [night()], EST_FIXED) == UpsertStats(1, 0, 0)
    assert st.add_sleep(dev, r1, [night()], EST_FIXED) == UpsertStats(0, 0, 1)
    assert count(st, "sleep_sessions") == 1 and count(st, "sleep_stages") == 5
    first = st.sleep_sessions(dev)[0]
    assert first["start_utc"] == "2026-11-29T04:00:00Z"
    assert first["end_utc"] == "2026-11-29T11:00:00Z"
    assert first["local_offset_min"] == -300
    assert [s["seq"] for s in first["stages"]] == [0, 1, 2, 3, 4]
    assert first["stages"][1] == {
        "seq": 1, "stage": "deep", "start_utc": "2026-11-29T06:00:00Z", "minutes": 60,
    }

    # the same night re-read later, longer and with fewer stages
    r2 = st.start_sync(dev, -300)
    longer = night(deep_minutes=75)
    longer = SleepSession(longer.start, longer.end, longer.stages[:4])
    assert st.add_sleep(dev, r2, [longer], EST_FIXED) == UpsertStats(0, 1, 0)
    assert count(st, "sleep_sessions") == 1 and count(st, "sleep_stages") == 4
    again = st.sleep_sessions(dev)[0]
    assert again["id"] == first["id"] and again["sync_run_id"] == r2
    assert again["end_utc"] == "2026-11-29T11:15:00Z"
    assert [s["minutes"] for s in again["stages"]] == [120, 75, 90, 10]


def test_sleep_replace_is_atomic(st, dev):
    st.add_sleep(dev, None, [night()], EST_FIXED)
    broken = night(deep_minutes=75)
    broken.stages[3] = object()  # fails after the session row was matched
    with pytest.raises(AttributeError):
        st.add_sleep(dev, None, [broken], EST_FIXED)
    kept = st.sleep_sessions(dev)[0]
    assert [s["minutes"] for s in kept["stages"]] == [120, 60, 90, 10, 140]
    assert kept["end_utc"] == "2026-11-29T11:00:00Z"


# --------------------------------------------------------------------- settings


def test_log_setting(st, dev):
    st.log_setting(dev, "hr", enabled=True, interval_minutes=5, raw=bytes.fromhex("16010105"))
    st.log_setting(dev, "spo2", enabled=False)
    st.log_setting(dev, "goals", raw=b"\x21\x01", t_utc="2026-11-30T00:00:00Z")
    rows = st.settings_log(dev)
    assert [(r["kind"], r["enabled"], r["interval_minutes"], r["raw_hex"]) for r in rows] == [
        ("hr", 1, 5, "16010105"), ("spo2", 0, None, ""), ("goals", None, None, "2101"),
    ]
    assert rows[2]["t_utc"] == "2026-11-30T00:00:00Z"


# ---------------------------------------------------------------------- summary


def build_day(st, dev, tz=EST_FIXED):
    d = datetime(2026, 11, 29)
    samples = []
    # HR every 5 min: 03:00-03:30 asleep (lowest half hour), 12:00-12:30 awake
    for i, v in enumerate([52, 50, 48, 50, 52, 54, 58]):
        samples.append(Sample("hr", d.replace(hour=3) + timedelta(minutes=5 * i), 300, v))
    for i, v in enumerate([70, 80, 90, 100, 110, 120, 130]):
        samples.append(Sample("hr", d.replace(hour=12) + timedelta(minutes=5 * i), 300, v))
    # one isolated low reading must not become the resting HR
    samples.append(Sample("hr", d.replace(hour=20), 300, 40))
    # neighbours on the days either side
    samples.append(Sample("hr", datetime(2026, 11, 28, 23, 55), 300, 200))
    samples.append(Sample("hr", datetime(2026, 11, 30, 0, 0), 300, 30))
    for hour, steps, cal, dist in [(9, 100, 40, 70), (9.25, 250, 90, 180), (18, 1000, 400, 750)]:
        t = d + timedelta(hours=hour)
        samples += [
            Sample("steps", t, 900, steps),
            Sample("calories", t, 900, cal),
            Sample("distance_m", t, 900, dist),
        ]
    samples.append(Sample("steps", datetime(2026, 11, 30, 0, 0), 900, 5000))
    for hour, lo, hi in [(2, 94, 98), (3, 91, 97), (14, 96, 99)]:
        samples.append(Sample("spo2_min", d.replace(hour=hour), 3600, lo))
        samples.append(Sample("spo2_max", d.replace(hour=hour), 3600, hi))
    for i, v in enumerate([40, 50, 60]):
        samples.append(Sample("hrv", d.replace(hour=1) + timedelta(minutes=30 * i), 1800, v))
    for i, v in enumerate([20, 30, 70, 40]):
        samples.append(Sample("stress", d.replace(hour=8) + timedelta(minutes=30 * i), 1800, v))
    for i, v in enumerate([35.1, 36.4, 35.8]):
        samples.append(Sample("temperature", d.replace(hour=4) + timedelta(minutes=30 * i), 1800, v))
    st.add_samples(dev, None, samples, tz)
    st.add_sleep(dev, None, [night()], tz)
    # tonight's sleep ends tomorrow, so it is not part of the 29th
    late = datetime(2026, 11, 29, 23, 30)
    st.add_sleep(dev, None, [SleepSession(late, late + timedelta(hours=7),
                                          [SleepStage("light", late, 420)])], tz)


def test_daily_summary(st, dev):
    build_day(st, dev)
    s = st.daily_summary(dev, date(2026, 11, 29))
    assert s["date"] == "2026-11-29"
    assert s["hr_count"] == 15
    assert s["hr_min"] == 40 and s["hr_max"] == 130
    assert s["hr_avg"] == pytest.approx((364 + 700 + 40) / 15)
    assert s["resting_hr"] == pytest.approx(364 / 7)  # 03:00-03:30, both ends included
    assert s["steps"] == 1350
    assert s["calories"] == 530
    assert s["distance_m"] == 1000
    assert s["spo2_min"] == 91 and s["spo2_max"] == 99
    assert s["hrv_avg"] == pytest.approx(50)
    assert s["stress_avg"] == pytest.approx(40)
    assert s["skin_temp_min"] == pytest.approx(35.1)
    assert s["skin_temp_max"] == pytest.approx(36.4)
    assert s["sleep"] == {
        "start": "2026-11-28T23:00:00",
        "end": "2026-11-29T06:00:00",
        "minutes_total": 420,
        "minutes_asleep": 410,
        "minutes_by_stage": {"light": 260, "deep": 60, "rem": 90, "awake": 10},
        "sessions": 1,
    }


def test_daily_summary_empty_day_and_other_device(st, dev):
    build_day(st, dev)
    other = st.upsert_device("AA:BB:CC:DD:EE:02")
    for s in (st.daily_summary(dev, date(2026, 11, 20)), st.daily_summary(other, date(2026, 11, 29))):
        assert s["hr_count"] == 0
        for key, value in s.items():
            if key not in ("date", "hr_count"):
                assert value is None, key


def test_resting_hr_needs_three_samples_in_a_window(st, dev):
    d = datetime(2026, 11, 29)
    two = [Sample("hr", d.replace(hour=3), 300, 50), Sample("hr", d.replace(hour=3, minute=15), 300, 52)]
    st.add_samples(dev, None, two, UTC)
    assert st.daily_summary(dev, date(2026, 11, 29))["resting_hr"] is None
    # 15-minute cadence: three samples span exactly 30 minutes
    st.add_samples(dev, None, [Sample("hr", d.replace(hour=3, minute=30), 300, 54)], UTC)
    assert st.daily_summary(dev, date(2026, 11, 29))["resting_hr"] == pytest.approx(52)


def test_coverage(st, dev):
    assert st.coverage(dev) == {}
    build_day(st, dev)
    cov = st.coverage(dev)
    assert cov["hr"] == {"first": "2026-11-29T04:55:00Z", "last": "2026-11-30T05:00:00Z", "count": 17}
    assert cov["temperature"]["count"] == 3
    assert cov["sleep"] == {"first": "2026-11-29T04:00:00Z", "last": "2026-11-30T04:30:00Z", "count": 2}
    assert set(cov) == {
        "hr", "steps", "calories", "distance_m", "spo2_min", "spo2_max",
        "hrv", "stress", "temperature", "sleep",
    }
