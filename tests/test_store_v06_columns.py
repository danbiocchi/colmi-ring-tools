"""App v0.6 (spec 08 section 11, Integration): a database that carries the phone's v0.6 science columns and
tables still opens, summarises and takes new rows with the Python tool.

The v0.6 additions are applied here with raw SQL, copied from the Android Schema.kt (TABLES science part,
COLUMNS, INDEXES), on top of a database the Python tool made itself. No ring and no Bluetooth are involved.
"""

import datetime
import sqlite3
from datetime import timezone

from colmi_ring_tools import cli
from colmi_ring_tools.history import Sample, SleepSession, SleepStage
from colmi_ring_tools.store import Store

ADDR = "AA:BB:CC:DD:EE:01"
DAY = datetime.date(2026, 12, 3)
UTC = timezone.utc

V06_TABLES = [
    """CREATE TABLE IF NOT EXISTS nightly_metrics (
        device_id INTEGER NOT NULL REFERENCES devices(id),
        day TEXT NOT NULL, metric TEXT NOT NULL,
        value REAL, value2 REAL,
        n INTEGER, coverage REAL,
        provenance TEXT NOT NULL, grade TEXT, status TEXT NOT NULL, reason TEXT,
        algo TEXT NOT NULL, detail_json TEXT, computed_utc TEXT NOT NULL,
        PRIMARY KEY (device_id, day, metric))""",
    """CREATE TABLE IF NOT EXISTS baselines (
        device_id INTEGER NOT NULL REFERENCES devices(id),
        metric TEXT NOT NULL, as_of_day TEXT NOT NULL,
        median REAL, robust_sd REAL, te REAL, n INTEGER NOT NULL,
        state TEXT NOT NULL, mad_floor INTEGER NOT NULL DEFAULT 0,
        epoch_start TEXT, algo TEXT NOT NULL, computed_utc TEXT NOT NULL,
        PRIMARY KEY (device_id, metric, as_of_day))""",
    """CREATE TABLE IF NOT EXISTS baseline_epochs (
        id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL REFERENCES devices(id),
        start_day TEXT NOT NULL, reason TEXT NOT NULL, created_utc TEXT NOT NULL,
        UNIQUE (device_id, start_day, reason))""",
    """CREATE TABLE IF NOT EXISTS calibrations (
        id INTEGER PRIMARY KEY, device_id INTEGER NOT NULL REFERENCES devices(id),
        kind TEXT NOT NULL,
        metric TEXT, day TEXT, t_utc TEXT NOT NULL,
        payload_json TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1)""",
    """CREATE TABLE IF NOT EXISTS tags (
        id INTEGER PRIMARY KEY, day TEXT NOT NULL, tag TEXT NOT NULL,
        value REAL, note TEXT, created_utc TEXT NOT NULL,
        UNIQUE (day, tag))""",
    """CREATE TABLE IF NOT EXISTS imports (
        id INTEGER PRIMARY KEY,
        source_device TEXT NOT NULL,
        source_kind TEXT NOT NULL,
        metric TEXT NOT NULL, day TEXT NOT NULL, context TEXT NOT NULL DEFAULT 'night',
        value REAL NOT NULL, unit TEXT,
        provenance TEXT NOT NULL,
        batch TEXT, note TEXT, created_utc TEXT NOT NULL,
        UNIQUE (source_device, metric, day, context))""",
    """CREATE TABLE IF NOT EXISTS feature_gates (
        device_id INTEGER NOT NULL REFERENCES devices(id), gate TEXT NOT NULL,
        status TEXT NOT NULL,
        evidence_json TEXT NOT NULL, decided_utc TEXT NOT NULL,
        decided_by TEXT NOT NULL,
        algo TEXT,
        PRIMARY KEY (device_id, gate))""",
    """CREATE TABLE IF NOT EXISTS data_gaps (
        device_id INTEGER NOT NULL REFERENCES devices(id),
        start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
        kind TEXT NOT NULL,
        algo TEXT NOT NULL,
        PRIMARY KEY (device_id, start_utc))""",
    "CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)",
]

# (table, column, definition), as in Schema.COLUMNS; added only when missing, as the app does.
V06_COLUMNS = [
    ("samples", "quality", "TEXT"),
    ("samples", "quality_reason", "TEXT"),
    ("samples", "source", "TEXT"),
    ("sleep_sessions", "end_offset_min", "INTEGER"),
    ("sleep_sessions", "kind", "TEXT NOT NULL DEFAULT 'main'"),
    ("sleep_sessions", "wake_date", "TEXT"),
    ("sleep_sessions", "stages_quality", "TEXT DEFAULT 'synthetic_split'"),
    ("sleep_sessions", "source", "TEXT"),
    ("samples", "provenance", "TEXT"),
    ("samples", "prov_reason", "TEXT"),
    ("samples", "grade", "TEXT"),
    ("samples", "prov_algo", "TEXT"),
    ("sleep_sessions", "provenance", "TEXT"),
]

V06_INDEXES = [
    "CREATE INDEX IF NOT EXISTS sleep_wake ON sleep_sessions(device_id, kind, wake_date)",
    "CREATE INDEX IF NOT EXISTS nightly_metric_day ON nightly_metrics(device_id, metric, day)",
    "CREATE INDEX IF NOT EXISTS imports_metric_day ON imports(metric, day)",
    "CREATE INDEX IF NOT EXISTS tags_day ON tags(day)",
    "CREATE INDEX IF NOT EXISTS samples_unprov ON samples(device_id) WHERE provenance IS NULL",
]


def _python_db(path):
    with Store(path) as st:
        dev = st.upsert_device(ADDR, "R09_EE01", "R09", "R09_V3.0", "3.00.10_241122")
        run = st.start_sync(dev, 0)
        start = datetime.datetime(2026, 12, 3, 0, 0)
        hr = [55, 54, 97, 56, 53, 58]  # 97 is in the high fallback band; the phone would tag it, Python keeps it
        st.add_samples(dev, run, [Sample("hr", start + datetime.timedelta(minutes=5 * i), 300, v) for i, v in enumerate(hr)], tz=UTC)
        st.add_samples(dev, run, [Sample("steps", datetime.datetime(2026, 12, 3, 9, 0), 900, 812)], tz=UTC)
        st.add_sleep(dev, run, [SleepSession(
            datetime.datetime(2026, 12, 2, 23, 10), datetime.datetime(2026, 12, 3, 6, 40),
            [SleepStage("light", datetime.datetime(2026, 12, 2, 23, 10), 200),
             SleepStage("deep", datetime.datetime(2026, 12, 3, 2, 30), 250)])], tz=UTC)
        st.finish_sync(run)
        return dev


def _apply_v06(path, dev):
    db = sqlite3.connect(path)
    try:
        for sql in V06_TABLES:
            db.execute(sql)
        for table, column, definition in V06_COLUMNS:
            have = {r[1] for r in db.execute(f"PRAGMA table_info({table})")}
            if column not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        for sql in V06_INDEXES:
            db.execute(sql)
        # What the phone's migration and engine leave behind.
        db.execute("UPDATE samples SET provenance = 'ring_reported_unverified', grade = 'C', prov_algo = 'screen-1'")
        db.execute("UPDATE samples SET provenance = 'likely_substituted', grade = 'X', prov_reason = 'high fallback band'"
                   " WHERE metric = 'hr' AND value = 97")
        db.execute("UPDATE sleep_sessions SET provenance = 'vendor_synthetic', wake_date = '2026-12-03'")
        db.execute("INSERT INTO nightly_metrics VALUES (?, '2026-12-03', 'rhr_night', 55.0, NULL, 5, 0.9,"
                   " 'ring_reported_unverified', 'C', 'ok', NULL, 'nhr1', '{\"n\":\"5\"}', '2026-12-05T10:00:00Z')", (dev,))
        db.execute("INSERT INTO baselines VALUES (?, 'rhr_night', '2026-12-04', 55.0, 1.2, 1.0, 1, 'none', 0, NULL, 'bl1',"
                   " '2026-12-05T10:00:00Z')", (dev,))
        db.execute("INSERT INTO tags (day, tag, value, note, created_utc) VALUES ('2026-12-03', 'alcohol', 2, NULL, '2026-12-05T10:00:00Z')")
        db.execute("INSERT INTO imports (source_device, source_kind, metric, day, value, unit, provenance, created_utc)"
                   " VALUES ('Polar H10', 'chest_strap', 'rhr_night', '2026-12-03', 54, 'bpm', 'user_entered', '2026-12-05T10:00:00Z')")
        db.execute("INSERT INTO data_gaps VALUES (?, '2026-12-03T12:00:00Z', '2026-12-03T14:00:00Z', 'no_readings', 'gp1')", (dev,))
        db.execute("INSERT INTO feature_gates VALUES (?, 'trends_14_nights', 'locked', '{}', '2026-12-05T10:00:00Z', 'engine', 'g1')", (dev,))
        db.execute("INSERT OR REPLACE INTO app_meta VALUES ('ext_schema', '3')")
        db.commit()
    finally:
        db.close()


def test_v06_database_opens_summarises_and_takes_new_rows(tmp_path, capsys):
    path = tmp_path / "colmi-ring-tools.sqlite"
    dev = _python_db(path)
    _apply_v06(path, dev)

    with Store(path) as st:
        assert st.schema_version == 1
        (device,) = st.devices()
        assert device["address"] == ADDR
        s = st.daily_summary(dev, DAY)
        assert s["hr_count"] == 6 and s["hr_min"] == 53 and s["hr_max"] == 97
        assert s["steps"] == 812
        assert s["sleep"] is not None
        cov = st.coverage(dev)
        assert "hr" in cov and "steps" in cov
        rows = st.samples(dev, "hr")
        assert len(rows) == 6 and {r["provenance"] for r in rows} == {"ring_reported_unverified", "likely_substituted"}

        # A later Python sync still writes into the v0.6 file; the new row leaves the science columns empty
        # (the phone tags it on its next open) and the existing rows keep their tags.
        run = st.start_sync(dev, 0)
        stats = st.add_samples(dev, run, [Sample("hr", datetime.datetime(2026, 12, 3, 0, 30), 300, 57)], tz=UTC)
        st.finish_sync(run)
        assert stats.new == 1
        rows = st.samples(dev, "hr")
        assert len(rows) == 7
        assert sum(1 for r in rows if r["provenance"] is None) == 1

    # The science tables are untouched by the Python tool.
    db = sqlite3.connect(path)
    try:
        for table, n in [("nightly_metrics", 1), ("baselines", 1), ("tags", 1), ("imports", 1), ("data_gaps", 1),
                         ("feature_gates", 1), ("baseline_epochs", 0), ("calibrations", 0)]:
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == n, table
        assert db.execute("SELECT value FROM app_meta WHERE key = 'ext_schema'").fetchone()[0] == "3"
    finally:
        db.close()

    # The CLI summary reads it too (no Bluetooth: summary only opens the database).
    code = cli.main(["--db", str(path), "summary", ADDR, "--date", DAY.isoformat()])
    out = capsys.readouterr().out
    assert code == 0
    assert DAY.isoformat() in out and "812 steps" in out and "Heart rate:" in out
    assert "Stored data (times in UTC):" in out
