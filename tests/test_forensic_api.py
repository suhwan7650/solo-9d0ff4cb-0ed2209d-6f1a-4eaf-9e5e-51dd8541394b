"""End-to-end API tests for log ingestion and forensic orders."""

import pytest

from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client():
    c = TestClient(app)
    c.post("/api/demo/reset", json={})
    yield c
    c.post("/api/demo/reset", json={})


def publish(client: TestClient, alarm_id: str = "A1") -> dict:
    client.post(
        "/api/samples",
        json={
            "local_ts": "2026-12-06T09:50:00",
            "utc_low": "2026-12-06T01:50:09Z",
            "utc_high": "2026-12-06T01:50:11Z",
            "sample_id": "NTP-1",
        },
    )
    client.post(
        "/api/alarms",
        json={"local_ts": "2026-12-06T10:12:00", "alarm_id": alarm_id},
    )
    client.post("/api/clock/advance", json={"minutes": 15})
    return client.get(f"/api/alarms/{alarm_id}").json()


# ---------------------------------------------------------------------------
# Schema and reset
# ---------------------------------------------------------------------------


def test_new_routes_are_documented(client):
    paths = client.get("/openapi.json").json()["paths"]
    for path in (
        "/api/log-segments",
        "/api/forensic-orders",
        "/api/forensic-orders/{order_id}",
    ):
        assert path in paths


def test_state_exposes_log_cache_and_orders(client):
    body = client.get("/api/state").json()
    assert body["log_cache"] == {"capacity": 60, "size": 0, "segments": []}
    assert body["forensic_orders"] == []


# ---------------------------------------------------------------------------
# Segment ingestion
# ---------------------------------------------------------------------------


def test_empty_segment_is_accepted_and_marks_the_minute_received(client):
    r = client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:47Z", "payload": "", "segment_id": "E1"},
    )
    assert r.status_code == 200
    segment = r.json()["segment"]
    # Seconds truncate into the whole UTC minute bucket.
    assert segment["minute"] == "2026-12-06T02:11:00.000Z"
    assert segment["is_empty"] is True
    assert r.json()["log_cache"]["size"] == 1


def test_duplicate_segment_id_is_409_and_bad_minute_is_422(client):
    client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:00Z", "segment_id": "DUP"},
    )
    r = client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:12:00Z", "segment_id": "DUP"},
    )
    assert r.status_code == 409
    assert client.post(
        "/api/log-segments", json={"minute": "not-a-timestamp"}
    ).status_code == 422


def test_cache_evicts_oldest_unpinned_segment(client):
    for i in range(61):
        r = client.post(
            "/api/log-segments",
            json={"minute": f"2026-12-06T01:{i % 60:02d}:00Z",
                  "payload": f"p{i}", "segment_id": f"seg-{i:03d}"},
        )
        assert r.status_code == 200
    cache = client.get("/api/state").json()["log_cache"]
    assert cache["size"] == 60
    ids = [s["segment_id"] for s in cache["segments"]]
    assert "seg-000" not in ids  # oldest arrival evicted
    assert "seg-060" in ids


# ---------------------------------------------------------------------------
# Opening orders
# ---------------------------------------------------------------------------


def test_order_rejected_for_pending_and_unverified_alarms(client):
    client.post(
        "/api/alarms",
        json={"local_ts": "2026-12-06T10:12:00", "alarm_id": "PEND"},
    )
    r = client.post("/api/forensic-orders", json={"alarm_id": "PEND"})
    assert r.status_code == 409
    assert "published" in r.json()["detail"].lower()

    client.post("/api/clock/advance", json={"minutes": 15})  # -> 待核
    r = client.post("/api/forensic-orders", json={"alarm_id": "PEND"})
    assert r.status_code == 409


def test_order_on_unknown_alarm_is_404_and_unknown_order_is_404(client):
    assert client.post(
        "/api/forensic-orders", json={"alarm_id": "GHOST"}
    ).status_code == 404
    assert client.get("/api/forensic-orders/GHOST").status_code == 404


def test_order_uses_rounded_range_and_earliest_segments(client):
    alarm = publish(client)
    # Published window sits around 02:12 UTC; evidence range is the window
    # rounded outward to whole minutes, +/-1 minute.
    client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:00Z", "payload": "first",
              "segment_id": "M11-A"},
    )
    client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:00Z", "payload": "second",
              "segment_id": "M11-B"},
    )
    r = client.post(
        "/api/forensic-orders",
        json={"alarm_id": "A1", "order_id": "CASE-1"},
    )
    assert r.status_code == 200
    order = r.json()["order"]
    assert order["status"] == "open"
    assert order["status_label"] == "待封存"
    rng = order["evidence_range"]
    assert rng["low"].startswith("2026-12-06T02:11")
    assert rng["high"].startswith("2026-12-06T02:14")
    assert rng["span_minutes"] == 3
    # Earliest received segment wins the minute; output is UTC-sorted.
    assert [s["segment_id"] for s in order["segments"]] == ["M11-A"]
    assert order["missing_minutes"] == [
        "2026-12-06T02:12:00.000Z",
        "2026-12-06T02:13:00.000Z",
    ]
    # Sealing deadline is max(open 02:15, range end 02:14) + 5 = 02:20.
    assert order["seal_at"].startswith("2026-12-06T02:20")


def test_order_id_generates_sequentially_and_rejects_duplicates(client):
    publish(client)
    first = client.post("/api/forensic-orders", json={"alarm_id": "A1"}).json()
    second = client.post("/api/forensic-orders", json={"alarm_id": "A1"}).json()
    assert first["order"]["order_id"] == "for-0001"
    assert second["order"]["order_id"] == "for-0002"
    dup = client.post(
        "/api/forensic-orders",
        json={"alarm_id": "A1", "order_id": "for-0001"},
    )
    assert dup.status_code == 409


# ---------------------------------------------------------------------------
# Retention across eviction, backfill, sealing deadline
# ---------------------------------------------------------------------------


def test_pinned_segment_survives_cache_eviction(client):
    publish(client)
    client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:00Z", "payload": "kept",
              "segment_id": "KEPT"},
    )
    client.post(
        "/api/forensic-orders",
        json={"alarm_id": "A1", "order_id": "CASE-1"},
    )
    for i in range(60):
        client.post(
            "/api/log-segments",
            json={"minute": f"2026-12-06T05:{i % 60:02d}:00Z",
                  "payload": f"f{i}", "segment_id": f"flood-{i:03d}"},
        )
    order = client.get("/api/forensic-orders/CASE-1").json()
    kept = next(s for s in order["segments"] if s["segment_id"] == "KEPT")
    assert kept["payload"] == "kept"
    assert kept["in_cache"] is True  # pinned arrivals are retained in cache


def test_backfill_before_deadline_enters_the_order(client):
    publish(client)
    client.post(
        "/api/forensic-orders",
        json={"alarm_id": "A1", "order_id": "CASE-1"},
    )
    client.post("/api/clock/advance", json={"minutes": 3})  # 02:18
    r = client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:13:00Z", "payload": "backfill",
              "segment_id": "BF"},
    )
    assert r.status_code == 200
    order = client.get("/api/forensic-orders/CASE-1").json()
    assert order["status"] == "open"
    assert [s["segment_id"] for s in order["segments"]] == ["BF"]
    assert "2026-12-06T02:13:00.000Z" not in order["missing_minutes"]


def test_delivery_at_the_deadline_is_refused_and_order_seals(client):
    publish(client)
    client.post(
        "/api/forensic-orders",
        json={"alarm_id": "A1", "order_id": "CASE-1"},
    )
    # Two minutes before the deadline: still accepted.
    client.post("/api/clock/advance", json={"minutes": 3})  # 02:18
    client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:12:00Z", "payload": "in-time",
              "segment_id": "IN"},
    )
    # Land exactly on seal_at (02:20).
    tick = client.post("/api/clock/advance", json={"minutes": 2}).json()
    assert tick["sealed_orders"] == ["CASE-1"]
    late = client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:00Z", "payload": "too-late",
              "segment_id": "LATE"},
    )
    assert late.status_code == 200  # ingestion still succeeds
    order = client.get("/api/forensic-orders/CASE-1").json()
    assert order["status"] == "sealed"
    assert order["status_label"] == "已封存"
    assert [s["segment_id"] for s in order["segments"]] == ["IN"]
    assert [s["segment_id"] for s in order["rejected_after_deadline"]] == ["LATE"]
    assert "2026-12-06T02:11:00.000Z" in order["missing_minutes"]


def test_reset_clears_cache_and_orders(client):
    publish(client)
    client.post(
        "/api/log-segments",
        json={"minute": "2026-12-06T02:11:00Z", "segment_id": "X"},
    )
    client.post(
        "/api/forensic-orders",
        json={"alarm_id": "A1", "order_id": "CASE-1"},
    )
    body = client.post("/api/demo/reset", json={}).json()
    assert body["log_cache"]["size"] == 0
    assert body["forensic_orders"] == []
    assert client.get("/api/forensic-orders/CASE-1").status_code == 404
