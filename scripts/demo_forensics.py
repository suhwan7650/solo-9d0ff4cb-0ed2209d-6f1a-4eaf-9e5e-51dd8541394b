#!/usr/bin/env python3
"""Drive the log-segment forensics workflow over HTTP.

Usage:  python scripts/demo_forensics.py [base_url]

Standard library only, so it runs inside or outside the image.  The walkthrough
matches the API docs and proves the two promises called out for delivery:

1. Cache eviction -- the ingest cache holds only the 60 newest unpinned
   segments, yet a segment already on an order is retained.
2. Deadline backfill -- missing minutes can be filled while an order is open;
   a segment delivered at or after the sealing instant never enters it.
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"{method} {path} -> {exc.code}: {exc.read().decode()}"
        ) from exc


def expect_status(method: str, path: str, body: dict, status: int) -> dict:
    data = json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read())
            code = resp.status
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read().decode())
        code = exc.code
    assert code == status, f"{method} {path} -> {code}, expected {status}: {payload}"
    print(f"PASS {method} {path} -> {code}")
    return payload


def check(label: str, ok: bool) -> None:
    print(("PASS " if ok else "FAIL ") + label)
    if not ok:
        raise SystemExit(1)


def segment(minute: str, payload: str = "x", segment_id: str | None = None) -> dict:
    body: dict = {"minute": minute, "payload": payload}
    if segment_id:
        body["segment_id"] = segment_id
    return call("POST", "/api/log-segments", body)


def main() -> None:
    print(f"forensics drill against {BASE}\n")

    # 1. Fresh drill; publish an alarm so an order can be opened against it.
    call("POST", "/api/demo/reset", {})
    call("POST", "/api/samples", {
        "local_ts": "2026-12-06T09:50:00",
        "utc_low": "2026-12-06T01:50:09Z",
        "utc_high": "2026-12-06T01:50:11Z",
        "sample_id": "NTP-1",
    })
    call("POST", "/api/alarms",
         {"local_ts": "2026-12-06T10:12:00", "alarm_id": "GW-TEMP-HIGH"})
    call("POST", "/api/clock/advance", {"minutes": 15})
    alarm = call("GET", "/api/alarms/GW-TEMP-HIGH")
    check("alarm published with a UTC window", alarm["status"] == "published")

    # 待发布 / 待核 alarms cannot anchor an order (409, not a silent accept).
    call("POST", "/api/alarms",
         {"local_ts": "2026-12-06T10:30:00", "alarm_id": "PEND"})
    expect_status("POST", "/api/forensic-orders",
                  {"alarm_id": "PEND"}, 409)
    expect_status("POST", "/api/forensic-orders",
                  {"alarm_id": "UNKNOWN"}, 404)

    # 2. An out-of-scope, never-pinned segment that the flood will evict.
    segment("2026-12-06T07:00:00Z", "unpinned and old", "OLD-0700")
    # An empty segment still counts as received for its minute.
    segment("2026-12-06T02:12:00Z", "", "EMPTY-0212")

    # 3. Open the order: range = window outward-rounded to minutes, +/-1m.
    order = call("POST", "/api/forensic-orders",
                 {"alarm_id": "GW-TEMP-HIGH", "order_id": "CASE-1"})["order"]
    check("order opened (待封存)", order["status"] == "open")
    check("evidence range is whole UTC minutes 02:11..02:14",
          order["evidence_range"]["low"].startswith("2026-12-06T02:11")
          and order["evidence_range"]["high"].startswith("2026-12-06T02:14"))
    check("empty segment covers minute 02:12",
          [s["segment_id"] for s in order["segments"]] == ["EMPTY-0212"])
    check("other in-range minutes reported missing",
          order["missing_minutes"] == [
              "2026-12-06T02:11:00.000Z",
              "2026-12-06T02:13:00.000Z",
          ])
    check("seal deadline = max(open, range end) + 5 virtual minutes",
          order["seal_at"].startswith("2026-12-06T02:20"))

    # 4. Backfill one missing minute while still open.
    call("POST", "/api/clock/advance", {"minutes": 2})  # 02:17
    segment("2026-12-06T02:13:00Z", "backfilled log line", "BF-0213")
    order = call("GET", "/api/forensic-orders/CASE-1")
    check("backfill enters the open order",
          [s["segment_id"] for s in order["segments"]]
          == ["EMPTY-0212", "BF-0213"])
    check("segments are served sorted by UTC minute",
          [s["minute"] for s in order["segments"]]
          == sorted(s["minute"] for s in order["segments"]))
    check("only minute 02:11 remains missing",
          order["missing_minutes"] == ["2026-12-06T02:11:00.000Z"])

    # 5. Cache eviction: 60 newer arrivals push unpinned old segments out.
    for i in range(60):
        segment(f"2026-12-06T05:{i % 60:02d}:00Z", f"flood-{i}", f"FLOOD-{i:03d}")
    cache = call("GET", "/api/state")["log_cache"]
    check("cache holds 60 unpinned arrivals plus the 2 pinned ones",
          cache["size"] == 62)
    pinned = {s["segment_id"] for s in cache["segments"]}
    check("pinned segments retained despite eviction",
          {"EMPTY-0212", "BF-0213"} <= pinned)
    check("unpinned old segment evicted from the cache",
          "OLD-0700" not in pinned)
    order = call("GET", "/api/forensic-orders/CASE-1")
    check("order still owns its segments after the cache flood",
          {s["segment_id"] for s in order["segments"]}
          == {"EMPTY-0212", "BF-0213"})

    # 6. A second order opened now can only see what the cache still holds.
    second = call("POST", "/api/forensic-orders",
                  {"alarm_id": "GW-TEMP-HIGH", "order_id": "CASE-2"})["order"]
    check("new order snapshots the surviving pinned segments",
          {s["segment_id"] for s in second["segments"]}
          == {"EMPTY-0212", "BF-0213"})
    check("new order still reports 02:11 missing",
          second["missing_minutes"] == ["2026-12-06T02:11:00.000Z"])

    # 7. CASE-1 reaches its sealing instant (02:20); CASE-2 seals at 02:22.
    tick = call("POST", "/api/clock/advance", {"minutes": 3})
    check("clock tick reports CASE-1 sealed",
          tick["sealed_orders"] == ["CASE-1"])
    late = segment("2026-12-06T02:11:00Z", "delivered at seal time", "LATE-0211")
    check("ingestion of the late segment still succeeds", late is not None)
    order = call("GET", "/api/forensic-orders/CASE-1")
    check("CASE-1 is 已封存", order["status"] == "sealed")
    check("at-deadline segment never enters CASE-1",
          "LATE-0211" not in {s["segment_id"] for s in order["segments"]})
    check("at-deadline segment is listed as rejected by CASE-1",
          [s["segment_id"] for s in order["rejected_after_deadline"]]
          == ["LATE-0211"])
    check("missing minutes survive sealing",
          order["missing_minutes"] == ["2026-12-06T02:11:00.000Z"])
    # CASE-2 was still open, so the same in-scope delivery backfills it.
    second = call("GET", "/api/forensic-orders/CASE-2")
    check("still-open CASE-2 accepts the in-scope backfill",
          "LATE-0211" in {s["segment_id"] for s in second["segments"]})
    tick2 = call("POST", "/api/clock/advance", {"minutes": 2})  # 02:22
    check("second tick seals CASE-2", tick2["sealed_orders"] == ["CASE-2"])

    # 8. Reset wipes cache and forensic orders.
    state = call("POST", "/api/demo/reset", {})
    check("reset clears the log cache", state["log_cache"]["size"] == 0)
    check("reset clears forensic orders", state["forensic_orders"] == [])

    print("\nall forensics promises held")


if __name__ == "__main__":
    main()
