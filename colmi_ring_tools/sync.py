"""History sync: pull everything a ring stores into the Store.

Strictly ONE request at a time, in Gadgetbridge's order (docs section 7):
set time -> activity -> heart rate -> stress -> SpO2 -> sleep -> HRV -> temperature.

Read-only with respect to ring settings: the only thing written is the clock.

A request the ring does not answer is recorded as "no answer" and the sync
moves on. Nothing is retried in a loop: a request gets at most ONE retry,
after a pause, and only when the ring sent nothing at all. A request that
directly follows a silent one of the same data type is not retried, and after
two silent requests in a row the remaining days of that type are skipped
(older firmware never answers HRV; a new R09 revision may not answer the
documented HR request).

A request the ring REFUSES (error reply, opcode | 0x80 then ee) is not silence:
the same bytes are never sent again, it is reported as "refused by the ring",
and the remaining days of that data type are not asked for.

Big-data requests wait BIGDATA_FIRST_TIMEOUT for a reply to start (longer only
while pieces are arriving). Once one of them stayed silent through its retry,
the following big-data requests are not retried.

Stress, HRV, SpO2, sleep and temperature are dated "N days ago" by the ring's
own clock at the moment it gets the request. If the local date changes while
the sync runs, the requests of those types that were not sent yet are skipped
with a warning instead of being filed under the wrong day.

If the sync is cut short (the ring disconnects, a write fails, Ctrl+C) the run
is stamped "aborted: ..." in sync_runs.note, and the exception carries the
partial report as `.sync_report`. What was stored before that is kept.

Every packet of the sync (tx and rx) is mirrored into the Store's raw_packets
through RingSession.on_raw, next to the JSONL capture.
"""

from __future__ import annotations

import asyncio
import datetime
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from . import history, protocol

MAX_ACTIVITY_DAYS_AGO = 7
MAX_HRV_DAYS_AGO = 6
TEMPERATURE_FRAMES = 3  # the permitted request returns one frame per day: 2, 1 and 0 days ago
SILENT_REQUESTS_BEFORE_SKIP = 2
BIGDATA_FIRST_TIMEOUT = 10.0  # seconds a big-data reply may take to start; real ones start within about 1 s
WARNINGS_SHOWN_PER_TYPE = 12

DATA_TYPES = ("activity", "hr", "stress", "spo2", "sleep", "hrv", "temperature")

_monotonic = time.monotonic  # replaced in tests

_DATE_CHANGED = (
    "the date changed during the sync, so the ring now counts its days from a new day 0; "
    "{left} not requested (run sync again)"
)


@dataclass
class TypeReport:
    name: str
    requested: int = 0  # requests sent (retries not counted)
    answered: int = 0  # requests the ring answered: data, "no data", or a refusal
    samples: int = 0  # decoded samples (sleep: sessions)
    new: int = 0
    changed: int = 0
    unchanged: int = 0
    warnings: list[str] = field(default_factory=list)


@dataclass
class SyncReport:
    address: str
    name: str | None
    model: str | None
    hardware: str | None
    firmware: str | None
    device_id: int
    run_id: int
    today: datetime.date
    days: int
    capabilities: protocol.Capabilities | None = None
    types: dict[str, TypeReport] = field(default_factory=dict)
    aborted: str | None = None  # why the sync was cut short; None for a complete run

    @property
    def total_samples(self) -> int:
        return sum(t.samples for t in self.types.values())

    def format(self) -> str:
        """Compact table, then the warnings."""
        lines = [
            f"Sync of {self.name or self.address} [{self.address}] "
            f"{self.model or '?'} hw={self.hardware or '?'} fw={self.firmware or '?'}",
            f"Day 0 = {self.today.isoformat()}, {self.days} days back. "
            + ("Set-time was answered." if self.capabilities else "Set-time was NOT answered."),
            f"{'DATA':<12} {'ASKED':>5} {'ANSWERED':>8} {'SAMPLES':>7} {'NEW':>5} {'CHANGED':>7} {'SAME':>5} {'WARN':>5}",
        ]
        for t in self.types.values():
            lines.append(
                f"{t.name:<12} {t.requested:>5} {t.answered:>8} {t.samples:>7} "
                f"{t.new:>5} {t.changed:>7} {t.unchanged:>5} {len(t.warnings):>5}"
            )
        for t in self.types.values():
            if not t.warnings:
                continue
            lines.append(f"Warnings, {t.name}:")
            for text in t.warnings[:WARNINGS_SHOWN_PER_TYPE]:
                lines.append(f"  - {text}")
            if len(t.warnings) > WARNINGS_SHOWN_PER_TYPE:
                lines.append(f"  ... and {len(t.warnings) - WARNINGS_SHOWN_PER_TYPE} more")
        if self.aborted:
            lines.append(
                f"SYNC ABORTED: {self.aborted}. The table shows what was stored before that; "
                "run sync again for the rest."
            )
        return "\n".join(lines)


async def sync_ring(
    session: Any,
    store: Any,
    *,
    days: int = 7,
    today: datetime.date | None = None,
    now: datetime.datetime | None = None,
    tz: datetime.tzinfo | None = None,
    progress: Callable[[str], None] | None = None,
    timeout: float = 30.0,
    idle_timeout: float = 8.0,
    retry_pause: float = 1.0,
    bigdata_first_timeout: float = BIGDATA_FIRST_TIMEOUT,
) -> SyncReport:
    """Sync all stored history from a connected RingSession into the Store.

    days: how many days back (0..7); HRV stops at 6 whatever is asked.
    now: naive LOCAL wall-clock time, also written to the ring clock (default:
    the real time). today: the calendar day that is "0 days ago" (default
    now.date()). tz: zone used to convert local times to UTC (default: system).

    On any failure the exception is re-raised with the partial SyncReport
    attached as `.sync_report` (its `aborted` field says why and where).
    """
    if type(days) is not int or not 0 <= days <= MAX_ACTIVITY_DAYS_AGO:
        raise ValueError(f"days must be 0..{MAX_ACTIVITY_DAYS_AGO}, got {days!r}")
    if now is None:
        now = datetime.datetime.now()
    if today is None:
        today = now.date()
    started = _monotonic()
    stage = "start"

    def say(text: str) -> None:
        nonlocal stage
        stage = text
        if progress is not None:
            progress(text)

    def date_changed() -> bool:
        """True once the local date is no longer the one the sync started on."""
        current = now + datetime.timedelta(seconds=_monotonic() - started)
        return current.date() != now.date()

    device_id = store.upsert_device(
        session.address, session.name, session.model, session.hardware, session.firmware
    )
    aware = now.astimezone() if tz is None else now.replace(tzinfo=tz)
    offset = aware.utcoffset() or datetime.timedelta(0)
    run_id = store.start_sync(device_id, round(offset.total_seconds() / 60))
    report = SyncReport(
        address=session.address,
        name=session.name,
        model=session.model,
        hardware=session.hardware,
        firmware=session.firmware,
        device_id=device_id,
        run_id=run_id,
        today=today,
        days=days,
        types={name: TypeReport(name) for name in DATA_TYPES},
    )

    def mirror(direction: str, char: str, data: bytes) -> None:
        store.add_raw(device_id, run_id, None, direction, char, data)

    previous_hook = session.on_raw
    session.on_raw = mirror
    note = None
    try:
        say("setting the ring clock")
        report.capabilities = await session.set_time(now)

        # -- 16-byte history requests: one collector per request --

        async def collect_days(
            name: str,
            requests: list[tuple[str, list[tuple[bytes, Callable]]]],
            relative_days: bool,
        ) -> None:
            """requests: per day, a label and the attempts (packet, collector factory).
            The second attempt, if any, is the single retry.
            relative_days: the ring dates the reply by "days ago" (see date_changed)."""
            tr = report.types[name]
            silent_in_a_row = 0
            may_retry = True
            for position, (label, attempts) in enumerate(requests):
                left = len(requests) - position
                if silent_in_a_row >= SILENT_REQUESTS_BEFORE_SKIP:
                    tr.warnings.append(
                        f"{silent_in_a_row} requests in a row got no answer; skipped the other {left}"
                    )
                    break
                if relative_days and date_changed():
                    tr.warnings.append(_DATE_CHANGED.format(left=f"{left} requests"))
                    break
                say(f"{name}: {label}")
                tr.requested += 1
                collector = None
                refused = False
                sent = None
                for attempt, (packet, make) in enumerate(attempts):
                    if attempt:
                        if not may_retry or (refused and packet == sent):
                            break  # never send again what the ring just refused
                        may_retry = False
                        await asyncio.sleep(retry_pause)
                        say(f"{name}: {label} (one retry)")
                    collector = make()
                    sent = packet
                    await session.collect(
                        packet, packet[0], collector, timeout=timeout, idle_timeout=idle_timeout
                    )
                    refused = session.last_collect_refused
                    if session.last_collect_packets:
                        break
                if not session.last_collect_packets:
                    if refused:
                        tr.answered += 1
                        text = f"{label}: refused by the ring (error reply)"
                        if left > 1:
                            text += f"; the other {left - 1} requests were not sent"
                        tr.warnings.append(text)
                        break
                    silent_in_a_row += 1
                    may_retry = False
                    tr.warnings.append(f"{label}: no answer")
                    continue
                silent_in_a_row = 0
                may_retry = True
                tr.answered += 1
                if not collector.done:
                    tr.warnings.append(
                        f"{label}: reply stopped early after {session.last_collect_packets} packets"
                    )
                samples = collector.samples()
                tr.warnings.extend(f"{label}: {w}" for w in collector.warnings)
                _store_samples(tr, store.add_samples(device_id, run_id, samples, tz), len(samples))

        def day_label(days_ago: int) -> str:
            return f"{(today - datetime.timedelta(days=days_ago)).isoformat()} ({days_ago} days ago)"

        # Activity packets carry their own date and HR requests an absolute
        # timestamp, so neither depends on what the ring calls "today".
        await collect_days(
            "activity",
            [
                (
                    day_label(d),
                    [
                        (
                            protocol.activity_history_request(d),
                            lambda d=d: history.ActivityDayCollector(d, today, now),
                        )
                    ]
                    * 2,
                )
                for d in range(days + 1)
            ],
            relative_days=False,
        )

        hr_requests = []
        for d in range(days + 1):
            day = today - datetime.timedelta(days=d)
            make = lambda day=day: history.HrDayCollector(day, now)  # noqa: E731
            # Today: first the current time (what Gadgetbridge sends), and as
            # the one retry the documented midnight form.
            first = protocol.hr_history_request(day, now, today_uses_now=True)
            second = protocol.hr_history_request(day)
            hr_requests.append((day_label(d), [(first, make), (second, make)]))
        await collect_days("hr", hr_requests, relative_days=False)

        await collect_days(
            "stress",
            [
                (
                    day_label(0),
                    [(protocol.stress_history_request(), lambda: history.StressCollector(today, now))]
                    * 2,
                )
            ],
            relative_days=True,
        )

        # -- big data --

        bigdata_went_silent = False

        async def bigdata(name: str, request: bytes, kind: int, count: int = 1) -> list[bytes]:
            nonlocal bigdata_went_silent
            tr = report.types[name]
            if getattr(session, "bigdata_char", None) is None:
                tr.warnings.append("this ring has no big-data characteristic; not requested")
                return []
            if date_changed():
                tr.warnings.append(_DATE_CHANGED.format(left="this data"))
                return []
            say(f"{name}: requesting")
            tr.requested += 1
            first = min(bigdata_first_timeout, timeout)
            frames = await session.bigdata_frames(
                request, kind, count=count, timeout=timeout, first_timeout=first
            )
            if not frames and not bigdata_went_silent:
                await asyncio.sleep(retry_pause)
                say(f"{name}: requesting (one retry)")
                frames = await session.bigdata_frames(
                    request, kind, count=count, timeout=timeout, first_timeout=first
                )
            if not frames:
                tr.warnings.append(
                    "no answer (not retried: the big-data request before it got none either)"
                    if bigdata_went_silent
                    else "no answer"
                )
                bigdata_went_silent = True
                return []
            bigdata_went_silent = False
            tr.answered += 1
            return frames

        for frame in await bigdata("spo2", protocol.BIGDATA_SPO2, protocol.BIGDATA_TYPE_SPO2):
            tr = report.types["spo2"]
            samples = history.decode_spo2(frame, today, tr.warnings, now)
            _store_samples(tr, store.add_samples(device_id, run_id, samples, tz), len(samples))

        for frame in await bigdata("sleep", protocol.BIGDATA_SLEEP, protocol.BIGDATA_TYPE_SLEEP):
            tr = report.types["sleep"]
            sessions = history.decode_sleep(frame, today, tr.warnings)
            if history.is_v1(session.firmware):
                # Firmware 1.0 has no stage split (stage 2 = every asleep minute). The app names it "asleep" by the
                # sample time of its firmware history; this tool keeps no such history, so it keeps the old name.
                note = "firmware 1.0: stage 2 is every asleep minute (no split); stored here as 'light', read it as 'asleep'"
                if note not in tr.warnings:
                    tr.warnings.append(note)
            _store_samples(tr, store.add_sleep(device_id, run_id, sessions, tz), len(sessions))

        await collect_days(
            "hrv",
            [
                (
                    day_label(d),
                    [
                        (
                            protocol.hrv_history_request(d),
                            lambda d=d: history.HrvDayCollector(d, today, now),
                        )
                    ]
                    * 2,
                )
                for d in range(min(days, MAX_HRV_DAYS_AGO) + 1)
            ],
            relative_days=True,
        )

        caps = report.capabilities
        if (caps is not None and caps.supports_temperature) or session.model == "R09":
            frames = await bigdata(
                "temperature",
                protocol.BIGDATA_TEMPERATURE,
                protocol.BIGDATA_TYPE_TEMPERATURE,
                count=TEMPERATURE_FRAMES,
            )
            tr = report.types["temperature"]
            for frame in frames:
                samples = history.decode_temperature(frame, today, tr.warnings, now)
                _store_samples(tr, store.add_samples(device_id, run_id, samples, tz), len(samples))
        else:
            report.types["temperature"].warnings.append(
                "not requested: the ring does not report a temperature sensor"
            )
    except BaseException as exc:  # also Ctrl+C / cancellation: record it, then re-raise
        detail = str(exc)
        report.aborted = type(exc).__name__ + (f": {detail}" if detail else "") + f" (during: {stage})"
        note = f"aborted: {report.aborted}"
        try:
            exc.sync_report = report  # type: ignore[attr-defined]
        except AttributeError:
            pass
        raise
    finally:
        session.on_raw = previous_hook
        store.finish_sync(run_id, note)
    return report


def _store_samples(tr: TypeReport, stats: Any, count: int) -> None:
    tr.samples += count
    tr.new += stats.new
    tr.changed += stats.changed
    tr.unchanged += stats.unchanged
    collided = getattr(stats, "collided", 0)
    if collided:
        tr.warnings.append(
            f"{collided} samples fall on the same UTC time as another one (clock-change hour); "
            "the first was kept"
        )
