"""Virtual-clock drill state machine built on :mod:`app.timeline`.

Rules implemented here
----------------------
* A record enters the drill at the current virtual clock.  From that instant
  the collector has ``wait_cap_minutes`` to publish.
* Until the cap, sync samples -- including samples stamped *before* the alarm
  and delivered late -- may keep narrowing (or invalidating) the UTC window.
* When the cap is reached the alarm must go out:
    - non-empty intersection  -> ``published`` with that UTC window
    - empty / no intersection -> ``unverified`` (待核), no numeric UTC claim
* Optionally (``target_accuracy_seconds``), the collector publishes *before*
  the cap once the window half-width is already within that target.  By
  default the target is unset, so every alarm waits out the cap.
* A published alarm's time label is frozen: its local reading is always kept,
  and its UTC window is never rewritten by later samples.  Later samples are
  recorded but flagged as ignored for that alarm.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from threading import RLock
from typing import Optional

from .forensics import (
    AlarmNotPublishedError,
    EvidenceRangeTooWideError,
    EVIDENCE_SPAN_LIMIT_MINUTES,
    ForensicOrder,
    LOG_CACHE_CAPACITY,
    LogSegment,
    choose_earliest_per_minute,
    evidence_utc_range,
    floor_minute,
    iter_minutes,
    seal_deadline,
    segment_view,
)
from .timeline import (
    AlarmRecord,
    Estimate,
    TimeRange,
    TimeSample,
    estimate_alarm,
    format_instant,
    format_utc,
    offset_minutes_to_tz,
    project_sample_to_alarm,
    stable_id,
)

UTC = timezone.utc

STATUS_LABEL = {
    "pending": "待发布",
    "published": "已发布",
    "unverified": "待核",
}


@dataclass
class AlarmState:
    record: AlarmRecord
    received_at: datetime
    estimate: Optional[Estimate] = None
    published_at: Optional[datetime] = None
    published_window: Optional[TimeRange] = None
    published_status: str = "pending"
    published_reason: str = ""
    ignored_after_publish: list[str] = field(default_factory=list)

    @property
    def published(self) -> bool:
        return self.published_at is not None


@dataclass
class SampleState:
    sample: TimeSample
    submitted_at: datetime

    @property
    def late_by_seconds(self) -> float:
        return max(0.0, (self.submitted_at - self.sample.local_ts).total_seconds())


class DrillStore:
    def __init__(
        self,
        *,
        initial_clock: datetime,
        drift_ppm: float = 75.0,
        wait_cap_minutes: float = 15.0,
        target_accuracy_seconds: Optional[float] = None,
        gateway_offset_minutes: int = 480,
    ) -> None:
        self.lock = RLock()
        self.drift_ppm = drift_ppm
        self.wait_cap_minutes = wait_cap_minutes
        self.target_accuracy_seconds = target_accuracy_seconds
        self.gateway_offset_minutes = gateway_offset_minutes
        self.reset(initial_clock=initial_clock)

    # -- lifecycle --------------------------------------------------------
    def reset(self, *, initial_clock: datetime) -> None:
        with self.lock:
            self.initial_clock = initial_clock
            self.clock = initial_clock
            self.alarms: dict[str, AlarmState] = {}
            self.samples: dict[str, SampleState] = {}
            # Log-segment forensics: a bounded arrival cache plus the orders
            # that pin segments beyond the cache's retention window.
            self.log_segments: dict[str, LogSegment] = {}
            self.log_arrival_order: deque[str] = deque()
            self.orders: dict[str, ForensicOrder] = {}
            self.order_seq = 0
            self.segment_seq = 0
            self.audit: list[dict] = []
            self.tick = 0
            self._audit("drill.reset", clock_utc=format_utc(self.clock))

    # -- clock ------------------------------------------------------------
    def advance(self, minutes: float) -> list[dict]:
        """Move the virtual clock; return alarms published by this tick.

        The return contract is the published-alarm list (as before the
        forensics feature).  Forensic orders sealed on the same tick are
        available via :meth:`order_view` / :meth:`state_view`, and their ids are
        recorded in the audit trail as ``sealed_orders``.
        """
        with self.lock:
            self.clock = self.clock + timedelta(minutes=minutes)
            self.tick += 1
            released = self._release_due()
            sealed = self._seal_due_orders()
            self._audit(
                "clock.advance",
                minutes=minutes,
                clock_utc=format_utc(self.clock),
                released=[r["alarm_id"] for r in released],
                sealed_orders=[o["order_id"] for o in sealed],
            )
            return released

    # -- ingestion --------------------------------------------------------
    def add_sample(
        self,
        *,
        local_ts: datetime,
        utc_low: datetime,
        utc_high: datetime,
        sample_id: Optional[str] = None,
    ) -> SampleState:
        with self.lock:
            sid = sample_id or stable_id(
                "sam",
                format_instant(local_ts),
                format_utc(utc_low),
                format_utc(utc_high),
            )
            if sid in self.samples:
                raise ValueError(f"duplicate sample_id {sid!r}")
            sample = TimeSample(
                sid,
                local_ts,
                utc_low.astimezone(UTC),
                utc_high.astimezone(UTC),
            )
            sample.validate()
            state = SampleState(sample=sample, submitted_at=self.clock)
            self.samples[sid] = state
            # Published labels are frozen; remember the arrival for the audit.
            for alarm in self.alarms.values():
                if alarm.published:
                    alarm.ignored_after_publish.append(sid)
            self._refresh_pending()
            self._audit(
                "sample.add",
                sample_id=sid,
                local=format_instant(local_ts),
                late_by_seconds=round(state.late_by_seconds, 3),
            )
            return state

    def add_alarm(
        self,
        *,
        local_ts: datetime,
        alarm_id: Optional[str] = None,
        report_lag_minutes: float = 0.0,
    ) -> AlarmState:
        with self.lock:
            aid = alarm_id or stable_id("alm", format_instant(local_ts))
            if aid in self.alarms:
                raise ValueError(f"duplicate alarm_id {aid!r}")
            state = AlarmState(
                record=AlarmRecord(aid, local_ts, report_lag_minutes),
                received_at=self.clock,
            )
            self.alarms[aid] = state
            self._refresh_one(state)
            self._audit(
                "alarm.add",
                alarm_id=aid,
                local=format_instant(local_ts),
                status=state.published_status,
            )
            return state

    # -- log-segment ingestion --------------------------------------------
    def add_log_segment(
        self,
        *,
        minute: datetime,
        payload: str,
        segment_id: Optional[str] = None,
    ) -> LogSegment:
        """Accept a UTC-minute log segment (empty segments count as received).

        The segment lands in the bounded arrival cache, evicting the oldest
        unpinned segment beyond :data:`LOG_CACHE_CAPACITY`, and is offered to
        every still-open order whose scope contains its minute.  Orders whose
        sealing deadline has already passed never take it.
        """
        with self.lock:
            self._seal_due_orders()
            bucket = floor_minute(minute)
            self.segment_seq += 1
            # Include the monotone arrival sequence in the derived id: two
            # distinct submissions of the same minute/payload (notably empty
            # segments) must not collapse into one id.
            sid = segment_id or stable_id(
                "log", format_utc(bucket), str(payload), self.segment_seq
            )
            if sid in self.log_segments:
                raise ValueError(f"duplicate segment_id {sid!r}")
            segment = LogSegment(
                segment_id=sid,
                minute=bucket,
                payload=payload,
                received_at=self.clock,
                arrival_seq=self.segment_seq,
            )
            self.log_segments[sid] = segment
            self.log_arrival_order.append(sid)
            evicted: list[str] = self._evict_log_cache()

            accepted: list[str] = []
            rejected: list[str] = []
            for order in self.orders.values():
                if not order.in_scope(bucket):
                    continue
                # In-scope segments delivered at or after the sealing instant
                # never enter an order -- whether the order was just lazily
                # sealed or is being sealed by this very submission.
                if order.sealed or self.clock >= order.seal_at:
                    rejected.append(order.order_id)
                    order.rejected_after_deadline.append(segment)
                    continue
                current = order.segments.get(bucket)
                if current is None or segment.sort_key < current.sort_key:
                    order.segments[bucket] = segment
                    accepted.append(order.order_id)
            self._audit(
                "log_segment.add",
                segment_id=sid,
                minute=format_utc(bucket),
                empty=segment.is_empty,
                accepted_by=accepted,
                rejected_after_deadline=rejected,
                evicted=evicted,
            )
            return segment

    def _evict_log_cache(self) -> list[str]:
        """Hold at most :data:`LOG_CACHE_CAPACITY` *unpinned* arrivals.

        The cache is defined as the 60 most recently arrived segments that no
        order has pinned.  A segment attached to an order is retained no matter
        how old it is and never occupies one of the 60 slots; the order itself
        also owns a copy, so its log survives eviction either way.
        """
        unpinned = [
            sid for sid in self.log_arrival_order
            if sid in self.log_segments and not self._segment_is_pinned(
                self.log_segments[sid]
            )
        ]
        overflow = unpinned[: max(0, len(unpinned) - LOG_CACHE_CAPACITY)]
        for sid in overflow:
            self.log_arrival_order.remove(sid)
            del self.log_segments[sid]
        return overflow

    def _segment_is_pinned(self, segment: LogSegment) -> bool:
        return any(
            segment in order.segments.values() for order in self.orders.values()
        )

    # -- forensic orders ---------------------------------------------------
    def open_forensic_order(
        self, *, alarm_id: str, order_id: Optional[str] = None
    ) -> ForensicOrder:
        """Open an evidence order against a published alarm."""
        with self.lock:
            self._seal_due_orders()
            state = self.alarms.get(alarm_id)
            if state is None:
                raise KeyError(alarm_id)
            if not state.published or state.published_window is None:
                raise AlarmNotPublishedError(
                    f"alarm {alarm_id!r} is {state.published_status} "
                    f"({STATUS_LABEL[state.published_status]}); only published "
                    "alarms can open a forensic order"
                )
            evidence_range = evidence_utc_range(state.published_window)
            span_minutes = (
                evidence_range.high - evidence_range.low
            ).total_seconds() / 60.0
            if span_minutes > EVIDENCE_SPAN_LIMIT_MINUTES:
                raise EvidenceRangeTooWideError(
                    f"evidence range spans {span_minutes:g} minutes (> "
                    f"{EVIDENCE_SPAN_LIMIT_MINUTES}); verify the alarm time first"
                )
            oid = order_id or f"for-{self.order_seq + 1:04d}"
            if oid in self.orders:
                raise ValueError(f"duplicate order_id {oid!r}")
            self.order_seq += 1
            order = ForensicOrder(
                order_id=oid,
                alarm_id=alarm_id,
                evidence_range=evidence_range,
                created_at=self.clock,
                seal_at=seal_deadline(self.clock, evidence_range.high),
                segments=choose_earliest_per_minute(
                    list(self.log_segments.values()), evidence_range
                ),
            )
            self.orders[oid] = order
            self._audit(
                "forensic_order.open",
                order_id=oid,
                alarm_id=alarm_id,
                range_low=format_utc(evidence_range.low),
                range_high=format_utc(evidence_range.high),
                span_minutes=span_minutes,
                segment_minutes=len(order.segments),
                missing_minutes=len(order.missing_minutes()),
                seal_at=format_utc(order.seal_at),
            )
            return order

    def _seal_due_orders(self) -> list[dict]:
        """Seal every open order whose five-minute grace has elapsed."""
        sealed_views: list[dict] = []
        for order in self.orders.values():
            if order.sealed or self.clock < order.seal_at:
                continue
            order.sealed_at = self.clock
            self._audit(
                "forensic_order.seal",
                order_id=order.order_id,
                sealed_at=format_utc(self.clock),
                segment_minutes=len(order.segments),
                missing_minutes=len(order.missing_minutes()),
            )
            sealed_views.append(self._order_view(order))
        return sealed_views

    def order_view(self, order_id: str) -> Optional[dict]:
        with self.lock:
            order = self.orders.get(order_id)
            if order is None:
                return None
            self._seal_due_orders()
            return self._order_view(order)

    def _order_view(self, order: ForensicOrder) -> dict:
        minutes = list(
            iter_minutes(order.evidence_range.low, order.evidence_range.high)
        )
        segments = [
            segment_view(
                order.segments[minute],
                in_cache=order.segments[minute].segment_id in self.log_segments,
            )
            for minute in sorted(order.segments)
        ]
        missing = [format_utc(m) for m in order.missing_minutes()]
        status = "sealed" if order.sealed else "open"
        return {
            "order_id": order.order_id,
            "alarm_id": order.alarm_id,
            "status": status,
            "status_label": "已封存" if order.sealed else "待封存",
            "evidence_range": {
                "low": format_utc(order.evidence_range.low),
                "high": format_utc(order.evidence_range.high),
                "span_minutes": order.evidence_range.width_seconds / 60.0,
            },
            "created_at": format_utc(order.created_at),
            "seal_at": format_utc(order.seal_at),
            "sealed_at": (
                format_utc(order.sealed_at) if order.sealed_at else None
            ),
            "total_minutes": len(minutes),
            "segment_count": len(order.segments),
            "missing_count": len(missing),
            "missing_minutes": missing,
            "segments": segments,
            "rejected_after_deadline": [
                segment_view(seg, in_cache=seg.segment_id in self.log_segments)
                for seg in order.rejected_after_deadline
            ],
        }

    # -- decision ---------------------------------------------------------
    def _current_estimate(self, state: AlarmState):
        return estimate_alarm(
            state.record, [s.sample for s in self.samples.values()], self.drift_ppm
        )

    def _refresh_one(self, state: AlarmState) -> None:
        if state.published:
            return
        est = self._current_estimate(state)
        state.estimate = est
        if (
            self.target_accuracy_seconds is not None
            and est.window is not None
            and est.accuracy_seconds is not None
            and est.accuracy_seconds <= self.target_accuracy_seconds
        ):
            self._publish(
                state,
                "published",
                est.window,
                "UTC window reached the configured accuracy target before the cap",
            )

    def _refresh_pending(self) -> None:
        for state in self.alarms.values():
            self._refresh_one(state)

    def _publish(
        self, state: AlarmState, status: str, window: Optional[TimeRange], reason: str
    ) -> None:
        state.published_at = self.clock
        state.published_status = status
        state.published_window = window
        state.published_reason = reason
        self._audit(
            "alarm.publish",
            alarm_id=state.record.alarm_id,
            status=status,
            window=_window_view(window),
            reason=reason,
        )

    def _release_due(self) -> list[dict]:
        """Publish every alarm whose post-receipt waiting cap has elapsed."""
        released = []
        cap = timedelta(minutes=self.wait_cap_minutes)
        for state in self.alarms.values():
            if state.published:
                continue
            if self.clock < state.received_at + cap:
                continue
            est = self._current_estimate(state)
            state.estimate = est
            if est.window is None:
                reason = (
                    "waiting cap reached; sync samples are inconsistent, "
                    "kept original local time and flagged for manual verification"
                    if est.inconsistent
                    else "waiting cap reached without a usable sync sample, "
                    "kept original local time and flagged for manual verification"
                )
                self._publish(state, "unverified", None, reason)
            else:
                self._publish(
                    state,
                    "published",
                    est.window,
                    "waiting cap reached; published at the achievable accuracy",
                )
            released.append(self._publish_view(state))
        return released

    def _publish_view(self, state: AlarmState) -> dict:
        return {
            "alarm_id": state.record.alarm_id,
            "status": state.published_status,
            "status_label": STATUS_LABEL[state.published_status],
            "local_ts": format_instant(state.record.local_ts),
            "utc_window": _window_view(state.published_window),
            "reason": state.published_reason,
        }

    # -- views ------------------------------------------------------------
    def gateway_clock(self) -> datetime:
        return self.clock.astimezone(offset_minutes_to_tz(self.gateway_offset_minutes))

    def state_view(self) -> dict:
        with self.lock:
            self._seal_due_orders()
            return {
                "tick": self.tick,
                "clock": {
                    "utc": format_utc(self.clock),
                    "gateway": format_instant(self.gateway_clock()),
                },
                "config": {
                    "drift_ppm": self.drift_ppm,
                    "wait_cap_minutes": self.wait_cap_minutes,
                    "target_accuracy_seconds": self.target_accuracy_seconds,
                    "gateway_offset_minutes": self.gateway_offset_minutes,
                },
                "alarms": [self._alarm_view(a) for a in self._sorted_alarms()],
                "samples": [
                    self._sample_view(s)
                    for s in sorted(
                        self.samples.values(), key=lambda x: x.sample.local_ts
                    )
                ],
                "log_cache": {
                    "capacity": LOG_CACHE_CAPACITY,
                    "size": len(self.log_segments),
                    "segments": [
                        segment_view(
                            self.log_segments[sid],
                            in_cache=True,
                        )
                        for sid in self.log_arrival_order
                        if sid in self.log_segments
                    ],
                },
                "forensic_orders": [
                    self._order_view(self.orders[oid])
                    for oid in sorted(self.orders)
                ],
                "audit": self.audit[-25:],
            }

    def alarm_view(self, alarm_id: str) -> Optional[dict]:
        with self.lock:
            state = self.alarms.get(alarm_id)
            return self._alarm_view(state) if state else None

    def sample_view(self, sample: TimeSample) -> dict:
        with self.lock:
            state = self.samples[sample.sample_id]
            return self._sample_view(state)

    def _sorted_alarms(self) -> list[AlarmState]:
        return sorted(
            self.alarms.values(),
            key=lambda s: (s.record.local_ts, s.record.alarm_id),
        )

    def _alarm_view(self, state: AlarmState) -> dict:
        est = state.estimate
        review = None
        if state.published:
            window = state.published_window
            status = state.published_status
            reason = state.published_reason
            accuracy = (window.width_seconds / 2.0) if window else None
            # What the samples available *now* would say.  Reported for review
            # only: it must never be mistaken for the published label.
            review = self._current_estimate(state).window
        else:
            window = est.window if est else None
            status = "pending"
            reason = "waiting for backfill sync samples until the waiting cap"
            accuracy = est.accuracy_seconds if est else None
        return {
            "alarm_id": state.record.alarm_id,
            "status": status,
            "status_label": STATUS_LABEL[status],
            # The original gateway-local reading always survives -- including
            # for 待核 alarms and alarms published with a coarse window.
            "local_ts": format_instant(state.record.local_ts),
            "local_ts_precision": "original gateway clock reading, unadjusted",
            "utc_window": _window_view(window),
            "window_final": state.published,
            "review_utc_window": _window_view(review),
            "utc_accuracy_seconds": (
                round(accuracy, 3) if accuracy is not None else None
            ),
            "time_basis": (
                "gateway local time + UTC window derived from sync samples"
                if window
                else "gateway local time only; no usable UTC range"
            ),
            "received_at": format_instant(state.received_at),
            "deadline": format_instant(
                state.received_at + timedelta(minutes=self.wait_cap_minutes)
            ),
            "published_at": (
                format_instant(state.published_at) if state.published_at else None
            ),
            "report_lag_minutes": state.record.report_lag_minutes,
            "wait_cap_minutes": self.wait_cap_minutes,
            "needs_manual_verification": state.published and window is None,
            "reason": reason,
            "usable_sample_ids": est.usable_samples if est else [],
            "rejected_sample_ids": est.rejected_samples if est else [],
            "inconsistent_samples": est.inconsistent if est else False,
            "ignored_after_publish": list(state.ignored_after_publish),
        }

    def _sample_view(self, state: SampleState) -> dict:
        s = state.sample
        projections = []
        for alarm in self._sorted_alarms():
            _, dbg = project_sample_to_alarm(s, alarm.record, self.drift_ppm)
            projections.append({"alarm_id": alarm.record.alarm_id, **dbg})
        return {
            "sample_id": s.sample_id,
            "local_ts": format_instant(s.local_ts),
            "utc_range": _window_view(TimeRange(s.utc_low, s.utc_high)),
            "submitted_at": format_instant(state.submitted_at),
            "late_by_seconds": round(state.late_by_seconds, 3),
            "projections": projections,
        }

    def _audit(self, event: str, **details: object) -> None:
        self.audit.append({"event": event, "tick": self.tick, **details})


def _window_view(window: Optional[TimeRange]) -> Optional[dict]:
    if window is None:
        return None
    return {
        "low": format_utc(window.low),
        "high": format_utc(window.high),
        "width_seconds": round(window.width_seconds, 3),
        "half_width_seconds": round(window.width_seconds / 2.0, 3),
    }
