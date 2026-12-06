"""Unit tests for the pure log-segment forensics rules in ``app.forensics``."""

from datetime import datetime, timedelta, timezone

import pytest

from app.forensics import (
    EVIDENCE_SPAN_LIMIT_MINUTES,
    ForensicOrder,
    LogSegment,
    choose_earliest_per_minute,
    evidence_utc_range,
    floor_minute,
    iter_minutes,
    seal_deadline,
)
from app.timeline import TimeRange

UTC = timezone.utc


def dt(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 6, hh, mm, ss, tzinfo=UTC)


def seg(minute: datetime, *, received: datetime, seq: int, payload: str = "x") -> LogSegment:
    return LogSegment(
        segment_id=f"s{seq}",
        minute=minute,
        payload=payload,
        received_at=received,
        arrival_seq=seq,
    )


# ---------------------------------------------------------------------------
# Minute rounding and the evidence range
# ---------------------------------------------------------------------------


def test_floor_minute_truncates_seconds_and_normalises_timezone():
    assert floor_minute(dt(2, 11, 47)) == dt(2, 11)
    plus_eight = datetime(2026, 12, 6, 10, 11, 59, tzinfo=timezone(timedelta(hours=8)))
    assert floor_minute(plus_eight) == dt(2, 11)


def test_evidence_range_rounds_outward_and_adds_one_minute_each_side():
    # Window 02:11:30 .. 02:12:30 -> outward to [02:11, 02:13), then +/-1m.
    window = TimeRange(dt(2, 11, 30), dt(2, 12, 30))
    rng = evidence_utc_range(window)
    assert rng.low == dt(2, 10)
    assert rng.high == dt(2, 14)
    assert [m.minute for m in iter_minutes(rng.low, rng.high)] == [10, 11, 12, 13]


def test_evidence_range_keeps_exact_minute_boundaries():
    # Already on whole minutes: no extra rounding, only the +/-1m extension.
    window = TimeRange(dt(2, 11), dt(2, 12))
    rng = evidence_utc_range(window)
    assert rng.low == dt(2, 10)
    assert rng.high == dt(2, 13)


def test_max_evidence_span_is_120_minutes():
    # A 117.5-minute window rounds outward to 120 minutes: allowed.
    window = TimeRange(dt(0, 0, 30), dt(1, 58, 0))
    rng = evidence_utc_range(window)
    span = (rng.high - rng.low).total_seconds() / 60.0
    assert span == EVIDENCE_SPAN_LIMIT_MINUTES
    # One second wider makes it 121 minutes: over the guard.
    wide = TimeRange(dt(0, 0, 30), dt(1, 58, 1))
    rng2 = evidence_utc_range(wide)
    assert (rng2.high - rng2.low) > timedelta(minutes=EVIDENCE_SPAN_LIMIT_MINUTES)


# ---------------------------------------------------------------------------
# Earliest-received-per-minute and empty segments
# ---------------------------------------------------------------------------


def test_choose_earliest_per_minute_keeps_earliest_received():
    rng = TimeRange(dt(2, 10), dt(2, 13))
    first = seg(dt(2, 11), received=dt(3, 0), seq=1)
    second = seg(dt(2, 11), received=dt(3, 5), seq=2)
    third = seg(dt(2, 12), received=dt(3, 1), seq=3)
    chosen = choose_earliest_per_minute([second, third, first], rng)
    assert chosen[dt(2, 11)] is first
    assert chosen[dt(2, 12)] is third


def test_earliest_tie_breaks_by_arrival_sequence():
    rng = TimeRange(dt(2, 10), dt(2, 12))
    a = seg(dt(2, 11), received=dt(3, 0), seq=7)
    b = seg(dt(2, 11), received=dt(3, 0), seq=9)
    assert choose_earliest_per_minute([b, a], rng)[dt(2, 11)] is a


def test_out_of_scope_segments_are_ignored():
    rng = TimeRange(dt(2, 10), dt(2, 12))
    chosen = choose_earliest_per_minute(
        [seg(dt(2, 9), received=dt(3, 0), seq=1),
         seg(dt(2, 12), received=dt(3, 0), seq=2)],
        rng,
    )
    assert chosen == {}


def test_empty_segment_is_a_real_received_segment():
    empty = LogSegment("e", dt(2, 11), "", dt(3, 0), 1)
    assert empty.is_empty
    order = ForensicOrder(
        order_id="for-0001",
        alarm_id="A1",
        evidence_range=TimeRange(dt(2, 10), dt(2, 12)),
        created_at=dt(3, 0),
        seal_at=dt(3, 7),
        segments={dt(2, 10): empty},
    )
    # Minute 10 is covered by the empty segment; only minute 11 is missing.
    assert order.missing_minutes() == [dt(2, 11)]


# ---------------------------------------------------------------------------
# Sealing deadline
# ---------------------------------------------------------------------------


def test_seal_deadline_uses_the_later_of_open_time_and_range_end():
    # Range ends after the order is opened: range end drives the deadline.
    assert seal_deadline(dt(3, 0), dt(3, 30)) == dt(3, 35)
    # Order opened after the range ended: opening time drives it.
    assert seal_deadline(dt(4, 0), dt(3, 30)) == dt(4, 5)


def test_order_rejects_segments_at_or_after_deadline_semantics():
    order = ForensicOrder(
        order_id="for-0001",
        alarm_id="A1",
        evidence_range=TimeRange(dt(2, 10), dt(2, 12)),
        created_at=dt(3, 0),
        seal_at=dt(3, 35),
        segments={},
    )
    assert not order.sealed
    assert order.in_scope(dt(2, 10))
    assert not order.in_scope(dt(2, 12))  # half-open upper bound
    # Only whole-UTC-minute buckets are accepted as segment keys.
    with pytest.raises(ValueError):
        LogSegment("bad", dt(2, 11, 30), "x", dt(3, 0), 1)  # non-whole minute
