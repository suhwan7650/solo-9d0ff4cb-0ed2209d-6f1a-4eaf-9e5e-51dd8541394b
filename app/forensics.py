"""Pure time/retention logic for the log-segment forensic workflow.

Rules (see README "日志取证"):

* A bypass collector submits one log **segment** per UTC minute.  A segment may
  be empty -- an empty segment still means "this minute was received", so that
  minute is never reported as missing.
* The ingest cache keeps only the 60 most recently arrived segments for *new*
  forensic orders.  A segment already attached to an order is retained with the
  order even after the cache evicts it.
* An order is opened against a *published* alarm.  Its evidence range is the
  alarm's published UTC window rounded outward to whole UTC minutes, extended
  by one extra minute on each side.  A range wider than 120 minutes is
  rejected: the dispatcher must re-check the alarm time first.
* At most one segment per UTC minute ends up on an order -- the one that was
  received earliest.  Missing minutes can be backfilled while the order is
  still open.
* The order seals five virtual minutes after
  ``max(opened_at, range_end)``.  Segments delivered at or after that instant
  never enter the order.

Only the standard library is used so this module is unit-testable without a
web framework, mirroring :mod:`app.timeline`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

from .timeline import TimeRange, format_utc

UTC = timezone.utc
MINUTE = timedelta(minutes=1)

#: Most recently arrived segments kept in the ingest cache for new orders.
LOG_CACHE_CAPACITY = 60

#: Evidence ranges wider than this are refused at order creation.
EVIDENCE_SPAN_LIMIT_MINUTES = 120

#: Virtual minutes after ``max(created_at, range high)`` before sealing.
SEAL_GRACE_MINUTES = 5


class ForensicOrderError(ValueError):
    """Base class for order-creation failures mapped to HTTP statuses."""

    status_code = 422


class AlarmNotPublishedError(ForensicOrderError):
    """The alarm is still 待发布 / 待核 and cannot anchor an order."""

    status_code = 409


class EvidenceRangeTooWideError(ForensicOrderError):
    """The outward-rounded evidence span exceeds the 120-minute guard."""

    status_code = 422


# ---------------------------------------------------------------------------
# Minute helpers
# ---------------------------------------------------------------------------


def floor_minute(dt: datetime) -> datetime:
    """Round an instant down to the start of its UTC minute bucket."""
    return dt.astimezone(UTC).replace(second=0, microsecond=0)


def ceil_minute(dt: datetime) -> datetime:
    """Round an instant up to the next UTC minute boundary (exact stays)."""
    instant = dt.astimezone(UTC)
    floored = instant.replace(second=0, microsecond=0)
    return floored if instant == floored else floored + MINUTE


def evidence_utc_range(window: TimeRange) -> TimeRange:
    """Outward-round a published UTC window to whole minutes, then ±1 minute.

    The result is the half-open interval ``[low, high)`` whose endpoints sit on
    whole UTC minutes; every minute bucket ``m`` with ``low <= m < high`` is
    part of the evidence scope.
    """
    low = floor_minute(window.low) - MINUTE
    high = ceil_minute(window.high) + MINUTE
    return TimeRange(low, high)


def iter_minutes(low: datetime, high: datetime) -> Iterable[datetime]:
    """Yield each whole-minute bucket of the half-open range ``[low, high)``."""
    current = low
    while current < high:
        yield current
        current += MINUTE


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LogSegment:
    """One collector submission for one UTC minute bucket.

    ``payload == ""`` marks an *empty* segment: the minute counts as received
    and therefore is not a missing minute.  ``arrival_seq`` breaks ties between
    segments sharing a virtual-clock receipt time (submissions between clock
    advances), keeping "earliest received" deterministic.
    """

    segment_id: str
    minute: datetime
    payload: str
    received_at: datetime
    arrival_seq: int

    def __post_init__(self) -> None:
        if self.minute != floor_minute(self.minute):
            raise ValueError("segment minute must be a whole UTC minute")
        if self.minute.tzinfo is None or self.received_at.tzinfo is None:
            raise ValueError("segment timestamps must be timezone-aware")

    @property
    def is_empty(self) -> bool:
        return self.payload == ""

    @property
    def sort_key(self) -> tuple[datetime, int]:
        return (self.received_at, self.arrival_seq)


@dataclass
class ForensicOrder:
    """An open or sealed evidence order for one published alarm."""

    order_id: str
    alarm_id: str
    evidence_range: TimeRange
    created_at: datetime
    seal_at: datetime
    segments: dict[datetime, LogSegment]
    sealed_at: Optional[datetime] = None
    rejected_after_deadline: list[LogSegment] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.rejected_after_deadline is None:
            self.rejected_after_deadline = []

    @property
    def sealed(self) -> bool:
        return self.sealed_at is not None

    def in_scope(self, minute: datetime) -> bool:
        return self.evidence_range.low <= minute < self.evidence_range.high

    def missing_minutes(self) -> list[datetime]:
        return [
            minute
            for minute in iter_minutes(
                self.evidence_range.low, self.evidence_range.high
            )
            if minute not in self.segments
        ]


def seal_deadline(created_at: datetime, range_high: datetime) -> datetime:
    """``max(created_at, range end)`` plus the five-minute grace."""
    return max(created_at, range_high) + timedelta(minutes=SEAL_GRACE_MINUTES)


def choose_earliest_per_minute(
    segments: Iterable[LogSegment], evidence_range: TimeRange
) -> dict[datetime, LogSegment]:
    """Pick the earliest-received in-scope segment for each UTC minute.

    Cache-only candidates are passed in by the store.  Segments outside the
    evidence range are ignored.  Ties on receipt time break by arrival sequence.
    """
    chosen: dict[datetime, LogSegment] = {}
    for segment in segments:
        if not (evidence_range.low <= segment.minute < evidence_range.high):
            continue
        current = chosen.get(segment.minute)
        if current is None or segment.sort_key < current.sort_key:
            chosen[segment.minute] = segment
    return chosen


def segment_view(segment: LogSegment, *, in_cache: bool) -> dict:
    return {
        "segment_id": segment.segment_id,
        "minute": format_utc(segment.minute),
        "payload": segment.payload,
        "is_empty": segment.is_empty,
        "received_at": format_utc(segment.received_at),
        "arrival_seq": segment.arrival_seq,
        "in_cache": in_cache,
    }
