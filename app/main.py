"""FastAPI surface for the gateway time-sync alarm drill.

Everything here is a thin translation layer: timestamps in, :class:`DrillStore`
calls, JSON out.  The drill's time semantics live in ``app/timeline.py`` and
``app/store.py``.

Walkthrough in ``/docs`` (matches ``scripts/demo.py``):
1. ``POST /api/demo/reset`` -- virtual clock starts at 10:00 gateway time.
2. ``POST /api/alarms`` with local 10:12 -- status 待发布, no UTC claim yet.
3. ``POST /api/samples`` with an *older* local reading -- its anchor stays at
   its own stamp; arriving now makes it a late sample, which is the point.
4. ``POST /api/clock/advance`` by 15 -- the alarm publishes with its UTC
   window and half-width accuracy.  A later sharper sample cannot rewrite it.
5. A second alarm with no sync sample releases as 待核 at the cap, keeping its
   original local time label.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Path
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, model_validator

from .forensics import LOG_CACHE_CAPACITY
from .store import DrillStore
from .timeline import parse_instant, parse_utc

UTC = timezone.utc
DEFAULT_OFFSET_MINUTES = 480  # gateway in UTC+08:00

app = FastAPI(
    title="机房网关断源对时告警演练",
    version="1.0.0",
    description=(
        "Gateway lost its time source: alarms still have to reach the "
        "dispatcher, and the dispatcher has to know how precise the alarm "
        "time is.\n\n"
        "Times: `local_ts` is a *gateway local wall reading*; append an "
        "offset (`2026-12-06T10:00:00+08:00`) or submit a naive reading and "
        "supply `local_offset_minutes` (default 480).  `utc_low`/`utc_high` "
        "bound the true UTC instant of a sync sample and are parsed as UTC "
        "unless they carry an offset.\n\n"
        "Status: `待发布` (pending, waiting for samples or the cap), "
        "`已发布` (published with a UTC window), `待核` (published but no "
        "usable UTC range -- original local time is kept, flag for manual "
        "verification).\n\n"
        "Each alarm always carries its original gateway-local reading.  "
        "`utc_window` is frozen at publication (`window_final`); "
        "`review_utc_window` is what the currently known samples would say and "
        "is informational only.\n\n"
        "Forensics: bypass collectors submit UTC-minute log segments "
        "(`POST /api/log-segments`; an empty payload still counts as received); "
        "the newest 60 arrivals feed new orders.  A dispatcher opens an order "
        "against a *published* alarm (`POST /api/forensic-orders`); its range is "
        "the alarm window rounded outward to whole UTC minutes plus one minute "
        "on each side, rejected above 120 minutes.  One earliest-received "
        "segment per minute is retained, missing minutes backfill until the "
        "order seals five virtual minutes after max(open time, range end)."
    ),
)

store = DrillStore(
    initial_clock=datetime(2026, 12, 6, 2, 0, tzinfo=UTC),  # 10:00 gateway
    gateway_offset_minutes=DEFAULT_OFFSET_MINUTES,
)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class ClockAdvance(BaseModel):
    minutes: float = Field(
        ..., gt=0, le=1440,
        description="Virtual minutes to move the drill clock forward.",
        json_schema_extra={"examples": [5]},
    )


class ResetRequest(BaseModel):
    clock_utc: Optional[str] = Field(
        default=None,
        description="Initial virtual clock in UTC (e.g. 2026-12-06T02:00:00Z). "
        "Defaults to 2026-12-06T02:00:00Z (10:00 at the gateway).",
        json_schema_extra={"examples": ["2026-12-06T02:00:00Z"]},
    )
    drift_ppm: Optional[float] = Field(
        default=None, ge=1, le=1000,
        description="Maximum local clock drift rate, parts per million.",
        json_schema_extra={"examples": [75]},
    )
    wait_cap_minutes: Optional[float] = Field(
        default=None, gt=0, le=240,
        description="Maximum wait after receipt before publishing.",
        json_schema_extra={"examples": [15]},
    )
    target_accuracy_seconds: Optional[float] = Field(
        default=None, gt=0, le=600,
        description="Optional early-release threshold: publish before the cap "
        "once the UTC window half-width is at most this many seconds. Omit to "
        "always wait out the cap.",
        json_schema_extra={"examples": [10]},
    )


class SampleCreate(BaseModel):
    local_ts: str = Field(
        ..., description="Gateway local clock reading of the sync reply.",
        json_schema_extra={"examples": ["2026-12-06T09:40:00"]},
    )
    utc_low: str = Field(
        ..., description="Lower bound of the true UTC instant of local_ts.",
        json_schema_extra={"examples": ["2026-12-06T01:40:02Z"]},
    )
    utc_high: str = Field(
        ..., description="Upper bound of the true UTC instant of local_ts.",
        json_schema_extra={"examples": ["2026-12-06T01:40:06Z"]},
    )
    local_offset_minutes: Optional[int] = Field(
        default=None,
        description="Fixed offset for a naive local_ts (default 480 = +08:00).",
        json_schema_extra={"examples": [480]},
    )
    sample_id: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        description="Optional caller-supplied id; generated when omitted.",
        json_schema_extra={"examples": ["ntp-0940"]},
    )

    @model_validator(mode="after")
    def _check(self) -> "SampleCreate":
        if parse_utc(self.utc_low) > parse_utc(self.utc_high):
            raise ValueError("utc_low must not be after utc_high")
        return self


class AlarmCreate(BaseModel):
    local_ts: str = Field(
        ..., description="Gateway local clock reading when the alarm fired.",
        json_schema_extra={"examples": ["2026-12-06T10:12:00"]},
    )
    local_offset_minutes: Optional[int] = Field(
        default=None,
        description="Fixed offset for a naive local_ts (default 480 = +08:00).",
        json_schema_extra={"examples": [480]},
    )
    alarm_id: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        json_schema_extra={"examples": ["GW-TEMP-HIGH"]},
    )
    report_lag_minutes: float = Field(
        default=0.0, ge=0, le=120,
        description="How stale the collector record was when it arrived. "
        "The waiting cap starts on receipt, not at the event.",
        json_schema_extra={"examples": [0]},
    )


class LogSegmentCreate(BaseModel):
    minute: str = Field(
        ...,
        description="UTC minute bucket the segment belongs to. Seconds are "
        "truncated (the whole UTC minute is the bucket).",
        json_schema_extra={"examples": ["2026-12-06T02:11:00Z"]},
    )
    payload: str = Field(
        default="",
        description="Log text for the minute. An empty string is an empty "
        "segment: the minute still counts as received (not missing).",
        json_schema_extra={"examples": ["cpu=99% fan=FAIL"]},
    )
    segment_id: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        description="Optional caller-supplied id; generated when omitted.",
        json_schema_extra={"examples": ["seg-0211"]},
    )


class ForensicOrderCreate(BaseModel):
    alarm_id: str = Field(
        ..., min_length=1, max_length=64,
        description="Published alarm whose UTC window anchors the evidence range.",
        json_schema_extra={"examples": ["GW-TEMP-HIGH"]},
    )
    order_id: Optional[str] = Field(
        default=None, min_length=1, max_length=64,
        description="Optional caller-supplied id; generated as for-0001, ... "
        "when omitted.",
        json_schema_extra={"examples": ["CASE-001"]},
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _offset(body_offset: Optional[int]) -> int:
    return store.gateway_offset_minutes if body_offset is None else body_offset


def _parse_local(value: str, offset: Optional[int]) -> datetime:
    try:
        return parse_instant(value, offset_minutes=_offset(offset))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _parse_utc_endpoint(value: str) -> datetime:
    try:
        return parse_utc(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _domain_error(exc: ValueError) -> HTTPException:
    message = str(exc)
    # Forensic order failures carry their own HTTP status (409 for an
    # unpublishable alarm, 422 for the over-wide evidence range).
    status = getattr(exc, "status_code", None)
    if status is not None:
        return HTTPException(status_code=status, detail=message)
    if "duplicate" in message:
        return HTTPException(status_code=409, detail=message)
    return HTTPException(status_code=422, detail=message)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/docs")


@app.get("/healthz", summary="Liveness probe")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/api/state", summary="Virtual clock, alarms, samples and audit tail")
def get_state() -> dict:
    return store.state_view()


@app.post("/api/clock/advance", summary="Advance the virtual clock")
def advance_clock(body: ClockAdvance) -> dict:
    released = store.advance(body.minutes)
    state = store.state_view()
    # The store records the orders this exact tick sealed on the audit trail.
    last_advance = next(
        (e for e in reversed(state["audit"]) if e["event"] == "clock.advance"),
        {},
    )
    return {
        "advanced_minutes": body.minutes,
        "released": released,
        "sealed_orders": last_advance.get("sealed_orders", []),
        "state": state,
    }


@app.post("/api/samples", summary="Submit a sync sample (may arrive late)")
def add_sample(body: SampleCreate) -> dict:
    local = _parse_local(body.local_ts, body.local_offset_minutes)
    low = _parse_utc_endpoint(body.utc_low)
    high = _parse_utc_endpoint(body.utc_high)
    try:
        state = store.add_sample(
            local_ts=local, utc_low=low, utc_high=high, sample_id=body.sample_id
        )
    except ValueError as exc:
        raise _domain_error(exc) from exc
    return {
        "sample": store.sample_view(state.sample),
        "alarms": store.state_view()["alarms"],
    }


@app.post("/api/alarms", summary="Record an alarm and start its waiting cap")
def add_alarm(body: AlarmCreate) -> dict:
    local = _parse_local(body.local_ts, body.local_offset_minutes)
    try:
        state = store.add_alarm(
            local_ts=local,
            alarm_id=body.alarm_id,
            report_lag_minutes=body.report_lag_minutes,
        )
    except ValueError as exc:
        raise _domain_error(exc) from exc
    return {"alarm": store.alarm_view(state.record.alarm_id)}


@app.get("/api/alarms/{alarm_id}", summary="Inspect one alarm")
def get_alarm(alarm_id: Annotated[str, Path(min_length=1)]) -> dict:
    view = store.alarm_view(alarm_id)
    if view is None:
        raise HTTPException(status_code=404, detail=f"unknown alarm {alarm_id!r}")
    return view


@app.post(
    "/api/log-segments",
    summary=f"Submit a UTC-minute log segment (cache keeps the newest "
    f"{LOG_CACHE_CAPACITY})",
)
def add_log_segment(body: LogSegmentCreate) -> dict:
    try:
        minute = parse_utc(body.minute)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        segment = store.add_log_segment(
            minute=minute, payload=body.payload, segment_id=body.segment_id
        )
    except ValueError as exc:
        raise _domain_error(exc) from exc
    state = store.state_view()
    return {
        "segment": next(
            s for s in state["log_cache"]["segments"]
            if s["segment_id"] == segment.segment_id
        ),
        "log_cache": state["log_cache"],
        "forensic_orders": state["forensic_orders"],
    }


@app.post(
    "/api/forensic-orders",
    summary="Open an evidence order against a published alarm",
)
def open_forensic_order(body: ForensicOrderCreate) -> dict:
    try:
        order = store.open_forensic_order(
            alarm_id=body.alarm_id, order_id=body.order_id
        )
    except KeyError as exc:
        raise HTTPException(
            status_code=404, detail=f"unknown alarm {body.alarm_id!r}"
        ) from exc
    except ValueError as exc:
        raise _domain_error(exc) from exc
    view = store.order_view(order.order_id)
    return {"order": view, "state": store.state_view()}


@app.get(
    "/api/forensic-orders/{order_id}",
    summary="Seal status, UTC-sorted log segments and missing minutes",
)
def get_forensic_order(order_id: Annotated[str, Path(min_length=1)]) -> dict:
    view = store.order_view(order_id)
    if view is None:
        raise HTTPException(
            status_code=404, detail=f"unknown forensic order {order_id!r}"
        )
    return view


@app.post("/api/demo/reset", summary="Reset the drill (optionally re-configure)")
def reset_drill(body: ResetRequest) -> dict:
    try:
        initial = (
            parse_utc(body.clock_utc)
            if body.clock_utc
            else datetime(2026, 12, 6, 2, 0, tzinfo=UTC)
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if body.drift_ppm is not None:
        store.drift_ppm = body.drift_ppm
    if body.wait_cap_minutes is not None:
        store.wait_cap_minutes = body.wait_cap_minutes
    store.target_accuracy_seconds = body.target_accuracy_seconds
    store.reset(initial_clock=initial)
    return store.state_view()
