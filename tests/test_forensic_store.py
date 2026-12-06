"""State-machine tests for log-segment cache and forensic orders."""

from datetime import datetime, timezone

import pytest

from app.forensics import LOG_CACHE_CAPACITY
from app.store import DrillStore

UTC = timezone.utc


def dt(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(2026, 12, 6, hh, mm, ss, tzinfo=UTC)


def make_store(**kwargs) -> DrillStore:
    base = dict(
        initial_clock=dt(2, 0),
        drift_ppm=75,
        wait_cap_minutes=15,
    )
    base.update(kwargs)
    return DrillStore(**base)


def publish_alarm(store: DrillStore, alarm_id: str = "A1") -> None:
    """Create and publish an alarm whose window rounds to a small range."""
    store.add_sample(
        local_ts=dt(2, 10), utc_low=dt(2, 10), utc_high=dt(2, 10, 10),
        sample_id="S1",
    )
    store.add_alarm(local_ts=dt(2, 12), alarm_id=alarm_id)
    store.advance(15)
    assert store.alarm_view(alarm_id)["status"] == "published"


# ---------------------------------------------------------------------------
# Ingestion cache: 60 most recent arrivals, empty segments count
# ---------------------------------------------------------------------------


def test_cache_keeps_only_the_60_most_recent_unpinned_segments():
    store = make_store()
    for i in range(LOG_CACHE_CAPACITY + 5):
        store.add_log_segment(minute=dt(0, i % 60), payload=f"f{i}",
                              segment_id=f"f{i:03d}")
    view = store.state_view()
    assert view["log_cache"]["capacity"] == LOG_CACHE_CAPACITY
    assert view["log_cache"]["size"] == LOG_CACHE_CAPACITY
    ids = [s["segment_id"] for s in view["log_cache"]["segments"]]
    # The five oldest arrivals were evicted, arrival order otherwise preserved.
    assert ids == [f"f{i:03d}" for i in range(5, 65)]


def test_duplicate_segment_id_is_rejected():
    store = make_store()
    store.add_log_segment(minute=dt(2, 11), payload="x", segment_id="DUP")
    with pytest.raises(ValueError, match="duplicate"):
        store.add_log_segment(minute=dt(2, 12), payload="y", segment_id="DUP")


def test_seconds_are_truncated_into_the_utc_minute_bucket():
    store = make_store()
    seg = store.add_log_segment(minute=dt(2, 11, 47), payload="x", segment_id="T")
    assert seg.minute == dt(2, 11)


def test_empty_segment_is_recorded_as_received():
    store = make_store()
    seg = store.add_log_segment(minute=dt(2, 11), payload="", segment_id="EMPTY")
    assert seg.is_empty
    view = next(
        s for s in store.state_view()["log_cache"]["segments"]
        if s["segment_id"] == "EMPTY"
    )
    assert view["is_empty"] is True
    assert view["payload"] == ""


def test_auto_ids_distinguish_same_minute_including_empty_segments():
    # Without caller ids, two submissions for the same minute/payload must not
    # collide -- multiple segments per minute are legitimate candidates.
    store = make_store()
    first = store.add_log_segment(minute=dt(2, 11), payload="")
    second = store.add_log_segment(minute=dt(2, 11), payload="")
    third = store.add_log_segment(minute=dt(2, 11), payload="same text")
    fourth = store.add_log_segment(minute=dt(2, 11), payload="same text")
    assert len({first.segment_id, second.segment_id,
                third.segment_id, fourth.segment_id}) == 4
    assert store.state_view()["log_cache"]["size"] == 4


def test_out_of_scope_delivery_is_not_marked_deadline_rejected():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.open_forensic_order(alarm_id="A1", order_id="CASE-1")  # seal 02:20
    store.advance(6)  # 02:21, past the deadline
    store.add_log_segment(minute=dt(7, 0), payload="out-of-scope",
                          segment_id="OO-SCOPE")
    view = store.order_view("CASE-1")
    assert view["rejected_after_deadline"] == []
    # An in-scope delivery at the same late time is rejected explicitly.
    store.add_log_segment(minute=dt(2, 11), payload="in-scope-late",
                          segment_id="IN-LATE")
    view = store.order_view("CASE-1")
    assert [s["segment_id"] for s in view["rejected_after_deadline"]] == ["IN-LATE"]


# ---------------------------------------------------------------------------
# Order creation: published-only, 120-minute guard, snapshot from cache
# ---------------------------------------------------------------------------


def test_order_requires_a_published_alarm():
    store = make_store()
    store.add_alarm(local_ts=dt(2, 12), alarm_id="PENDING")
    with pytest.raises(Exception) as info:
        store.open_forensic_order(alarm_id="PENDING")
    assert info.value.status_code == 409

    store.advance(15)  # publishes as 待核 (no samples)
    with pytest.raises(Exception) as info2:
        store.open_forensic_order(alarm_id="PENDING")
    assert info2.value.status_code == 409


def test_order_on_unknown_alarm_is_a_key_error():
    store = make_store()
    with pytest.raises(KeyError):
        store.open_forensic_order(alarm_id="GHOST")


def test_order_snapshots_earliest_segment_per_minute_from_cache():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    # Evidence range of the 02:12 window: [02:11, 02:14).
    store.add_log_segment(minute=dt(2, 11), payload="late-arrival",
                          segment_id="m11-first")
    store.add_log_segment(minute=dt(2, 11), payload="second-arrival",
                          segment_id="m11-second")
    store.add_log_segment(minute=dt(2, 12), payload="", segment_id="m12-empty")
    order = store.open_forensic_order(alarm_id="A1", order_id="CASE-1")
    view = store.order_view("CASE-1")
    assert view["status"] == "open"
    assert view["evidence_range"]["low"].startswith("2026-12-06T02:11")
    assert view["evidence_range"]["high"].startswith("2026-12-06T02:14")
    by_minute = {s["minute"]: s for s in view["segments"]}
    assert by_minute["2026-12-06T02:11:00.000Z"]["segment_id"] == "m11-first"
    assert by_minute["2026-12-06T02:12:00.000Z"]["is_empty"] is True
    # Minute 13 has no segment at all -> missing.
    assert view["missing_minutes"] == ["2026-12-06T02:13:00.000Z"]
    assert view["missing_count"] == 1
    assert order.alarm_id == "A1"


def test_evidence_span_over_120_minutes_is_rejected():
    store = make_store(drift_ppm=0)
    # Hand-build a published alarm with an over-wide window: widen the sample
    # window directly on the stored alarm state.
    from app.timeline import TimeRange
    publish_alarm(store, "WIDE")
    state = store.alarms["WIDE"]
    state.published_window = TimeRange(dt(0, 0), dt(2, 5))  # >120m after rounding
    with pytest.raises(Exception) as info:
        store.open_forensic_order(alarm_id="WIDE")
    assert info.value.status_code == 422
    assert "120" in str(info.value)


def test_duplicate_order_id_is_rejected():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.open_forensic_order(alarm_id="A1", order_id="CASE-1")
    with pytest.raises(ValueError, match="duplicate"):
        store.open_forensic_order(alarm_id="A1", order_id="CASE-1")


# ---------------------------------------------------------------------------
# Cache eviction must not lose segments already on an order
# ---------------------------------------------------------------------------


def test_evicted_segment_survives_on_the_order():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.add_log_segment(minute=dt(2, 11), payload="kept", segment_id="KEPT")
    order = store.open_forensic_order(alarm_id="A1", order_id="CASE-1")

    # Flood the cache; KEPT is pinned by the order so it stays, while 60 fresh
    # arrivals force every unpinned old segment out.
    for i in range(LOG_CACHE_CAPACITY):
        store.add_log_segment(minute=dt(5, i), payload=f"f{i}",
                              segment_id=f"flood-{i:03d}")
    cache_ids = {s["segment_id"] for s in store.state_view()["log_cache"]["segments"]}
    assert "KEPT" in cache_ids  # pinned segments are retained in the cache too
    # The order's own copy is independent of the cache regardless.
    assert order.segments[dt(2, 11)].segment_id == "KEPT"
    view = store.order_view("CASE-1")
    kept = next(s for s in view["segments"] if s["segment_id"] == "KEPT")
    assert kept["in_cache"] is True
    assert kept["payload"] == "kept"


def test_unpinned_old_segments_are_evicted_and_unavailable_to_new_orders():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.add_log_segment(minute=dt(2, 11), payload="early", segment_id="EARLY")
    for i in range(LOG_CACHE_CAPACITY):
        store.add_log_segment(minute=dt(6, i), payload=f"f{i}",
                              segment_id=f"flood-{i:03d}")
    # EARLY was never pinned and has been evicted.
    assert "EARLY" not in {
        s["segment_id"] for s in store.state_view()["log_cache"]["segments"]
    }
    order = store.open_forensic_order(alarm_id="A1", order_id="CASE-2")
    assert dt(2, 11) not in order.segments
    view = store.order_view("CASE-2")
    assert "2026-12-06T02:11:00.000Z" in view["missing_minutes"]


# ---------------------------------------------------------------------------
# Backfill and the sealing deadline
# ---------------------------------------------------------------------------


def test_backfill_fills_missing_minutes_before_sealing():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    order = store.open_forensic_order(alarm_id="A1", order_id="CASE-1")
    # Range [02:11, 02:14), created at 02:15 -> seal_at = max(02:15, 02:14)+5.
    assert order.seal_at == dt(2, 20)

    store.advance(3)  # 02:18
    store.add_log_segment(minute=dt(2, 13), payload="backfill",
                          segment_id="BF-13")
    view = store.order_view("CASE-1")
    assert view["status"] == "open"
    assert view["missing_minutes"] == [
        "2026-12-06T02:11:00.000Z",
        "2026-12-06T02:12:00.000Z",
    ]
    assert view["segments"][-1]["segment_id"] == "BF-13"  # UTC-sorted output


def test_segment_delivered_at_the_deadline_is_not_accepted():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.open_forensic_order(alarm_id="A1", order_id="CASE-1")  # seal 02:20
    store.advance(5)  # clock now exactly 02:20 == seal_at
    store.add_log_segment(minute=dt(2, 11), payload="too-late",
                          segment_id="LATE")
    view = store.order_view("CASE-1")
    assert view["status"] == "sealed"
    assert view["sealed_at"].startswith("2026-12-06T02:20")
    assert [s["segment_id"] for s in view["segments"]] == []
    assert [s["segment_id"] for s in view["rejected_after_deadline"]] == ["LATE"]
    assert "2026-12-06T02:11:00.000Z" in view["missing_minutes"]


def test_sealing_happens_on_clock_advance_and_freezes_the_order():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.open_forensic_order(alarm_id="A1", order_id="CASE-1")  # seal 02:20
    store.add_log_segment(minute=dt(2, 11), payload="in-time", segment_id="IN")
    store.advance(4)  # 02:19: still open
    assert store.order_view("CASE-1")["status"] == "open"
    store.advance(1)  # 02:20
    seal_event = next(
        e for e in store.audit
        if e["event"] == "forensic_order.seal" and e["order_id"] == "CASE-1"
    )
    assert seal_event["sealed_at"].startswith("2026-12-06T02:20")
    view = store.order_view("CASE-1")
    assert view["status_label"] == "已封存"
    # Even an in-scope delivery after sealing cannot change the frozen order.
    store.add_log_segment(minute=dt(2, 12), payload="after-seal",
                          segment_id="AFTER")
    view2 = store.order_view("CASE-1")
    assert [s["segment_id"] for s in view2["segments"]] == ["IN"]
    assert view2["sealed_at"] == view["sealed_at"]


def test_range_end_after_open_time_drives_the_deadline():
    store = make_store(drift_ppm=0)
    # Publish first, then open the order *before* the (fictional) range end by
    # widening the stored window so the range high sits in the future.
    from app.timeline import TimeRange
    publish_alarm(store, "LATE")
    state = store.alarms["LATE"]
    state.published_window = TimeRange(dt(2, 12), dt(2, 13))
    # Range rounds to [02:11, 02:14); opened at 02:15 so open time is later.
    order = store.open_forensic_order(alarm_id="LATE", order_id="CASE-9")
    assert order.seal_at == dt(2, 20)

    # Now an order whose range end is later than its creation time.
    state.published_window = TimeRange(dt(3, 0), dt(3, 10))
    order2 = store.open_forensic_order(alarm_id="LATE", order_id="CASE-10")
    # Range rounds outward to [02:59, 03:11); seal = 03:11 + 5 = 03:16.
    assert order2.evidence_range.low == dt(2, 59)
    assert order2.evidence_range.high == dt(3, 11)
    assert order2.seal_at == dt(3, 16)


def test_reset_clears_log_cache_and_orders():
    store = make_store(drift_ppm=0)
    publish_alarm(store)
    store.add_log_segment(minute=dt(2, 11), payload="x", segment_id="X")
    store.open_forensic_order(alarm_id="A1", order_id="CASE-1")
    state = store.state_view()
    assert state["log_cache"]["size"] == 1
    assert len(state["forensic_orders"]) == 1

    store.reset(initial_clock=dt(2, 0))
    state = store.state_view()
    assert state["log_cache"]["size"] == 0
    assert state["forensic_orders"] == []
    assert store.order_view("CASE-1") is None
