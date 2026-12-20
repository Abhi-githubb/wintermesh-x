"""AWS Cloud Smoke Test for a deployed WinterMesh X stack.

Reads configuration exclusively from environment variables — NEVER hardcodes
URLs, tokens, or AWS credentials.

Usage:
    export API_BASE_URL="https://<api-id>.execute-api.<region>.amazonaws.com/v1"
    export OPERATOR_ID_TOKEN="<cognito-operator-id-token>"
    # Optional:
    export DRIVER_ID_TOKEN="<cognito-driver-id-token>"
    python infra/smoke_test_cloud.py
"""

from __future__ import annotations

import os
import sys
import time
import urllib.error
import urllib.request
import json


def _call(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {"raw": raw}
        return exc.code, payload


def main() -> int:
    base = os.environ.get("API_BASE_URL", "").rstrip("/")
    op_token = os.environ.get("OPERATOR_ID_TOKEN", "").strip()
    drv_token = os.environ.get("DRIVER_ID_TOKEN", "").strip()

    if not base or not op_token:
        print("ERROR: Set API_BASE_URL and OPERATOR_ID_TOKEN environment variables.", file=sys.stderr)
        return 2

    op_headers = {"Authorization": f"Bearer {op_token}"}
    run_id = str(int(time.time()))

    # 1. Public health check
    code, body = _call(f"{base}/health")
    assert code == 200 and body.get("status") == "ok", f"Health failed: {code} {body}"
    print("[PASS] 1. GET /health -> 200 OK")

    # 2. Fail-closed unauthenticated mutation check (must be 401!)
    code, _ = _call(
        f"{base}/disruptions",
        method="POST",
        headers={"X-Actor-Id": "spoof", "X-Actor-Role": "OPERATOR", "Idempotency-Key": f"unauth-{run_id}"},
        body={"event_type": "VEHICLE_CANCELLED", "trip_id": "X", "vehicle_id": "X", "source_sequence": 1, "occurred_at": "2026-12-19T08:00:00Z"},
    )
    assert code == 401, f"Expected 401 fail-closed on unauthenticated mutation, got {code}"
    print("[PASS] 2. Unauthenticated POST /disruptions -> 401 (fail-closed verified)")

    # 3. Optional Driver RBAC denial check
    if drv_token:
        code, _ = _call(
            f"{base}/network/seed",
            method="POST",
            headers={"Authorization": f"Bearer {drv_token}"},
            body={"seed": 2026, "num_stops": 6, "num_vehicles": 6, "num_bookings": 20},
        )
        assert code == 403, f"Expected 403 when DRIVER calls /network/seed, got {code}"
        print("[PASS] 3. DRIVER POST /network/seed -> 403 Forbidden")

    # 4. Authenticated network seed (SIMULATED)
    code, seed = _call(
        f"{base}/network/seed",
        method="POST",
        headers=op_headers,
        body={"seed": 2026, "num_stops": 8, "num_vehicles": 10, "num_bookings": 30},
    )
    assert code == 201 and seed.get("data_origin") == "SIMULATED", f"Seed failed: {code} {seed}"
    print(f"[PASS] 4. POST /network/seed -> 201 ({seed['trips']} trips, {seed['bookings']} bookings)")

    # 5. Select a populated scheduled trip
    code, snap = _call(f"{base}/network/snapshot", headers=op_headers)
    assert code == 200, f"Snapshot failed: {code}"
    candidates = [t for t in snap["trips"] if t["reserved_seats"] > 0 and t["status"] == "SCHEDULED"]
    assert candidates, "No populated scheduled trips after seed."
    target = candidates[0]

    # 6. Disruption -> automatic PROPOSED recovery plan
    idem_dis = f"smoke-cancel-{run_id}"
    code, dis = _call(
        f"{base}/disruptions",
        method="POST",
        headers={**op_headers, "Idempotency-Key": idem_dis},
        body={
            "event_type": "VEHICLE_CANCELLED",
            "trip_id": target["trip_id"],
            "vehicle_id": target["vehicle_id"],
            "source_sequence": target["last_event_sequence"] + 1,
            "occurred_at": "2026-12-19T08:00:00Z",
            "reason": "Cloud smoke test cancellation",
            "data_origin": "SIMULATED",
            "auto_replan": True,
        },
    )
    assert code == 201 and dis["processing_status"] == "APPLIED", f"Disruption failed: {code} {dis}"
    plan = dis["recovery_plan"]
    assert plan is not None and plan["status"] == "PROPOSED", f"Expected PROPOSED plan, got {plan}"
    print(f"[PASS] 5. POST /disruptions -> 201 APPLIED, plan={plan['plan_id']} ({len(plan['proposals'])} proposals)")

    # 7. Idempotent replay returns DUPLICATE_IGNORED
    code, replay = _call(
        f"{base}/disruptions",
        method="POST",
        headers={**op_headers, "Idempotency-Key": idem_dis},
        body={
            "event_type": "VEHICLE_CANCELLED",
            "trip_id": target["trip_id"],
            "vehicle_id": target["vehicle_id"],
            "source_sequence": target["last_event_sequence"] + 1,
            "occurred_at": "2026-12-19T08:00:00Z",
            "reason": "Cloud smoke test cancellation",
            "data_origin": "SIMULATED",
            "auto_replan": True,
        },
    )
    assert code == 200 and replay["processing_status"] == "DUPLICATE_IGNORED", f"Replay failed: {code} {replay}"
    print("[PASS] 6. Duplicate POST /disruptions -> 200 DUPLICATE_IGNORED")

    # 8. Approve & commit recovery plan
    code, commit = _call(
        f"{base}/plans/{plan['plan_id']}/commit",
        method="POST",
        headers=op_headers,
        body={"operator_note": f"Smoke test commit {run_id}"},
    )
    assert code == 200 and commit["status"] == "COMMITTED", f"Commit failed: {code} {commit}"
    print(f"[PASS] 7. POST /plans/{plan['plan_id']}/commit -> 200 COMMITTED ({len(commit['committed_booking_ids'])} bookings)")

    # 9. Verify packaged benchmark JSON inside Lambda zip
    code, bench = _call(f"{base}/benchmarks/results", headers=op_headers)
    assert code == 200 and len(bench.get("results", [])) >= 2, f"Benchmarks failed: {code}"
    print(f"[PASS] 8. GET /benchmarks/results -> 200 ({len(bench['results'])} rows from Lambda package)")

    # 10. Verify append-only audit log
    code, audit = _call(f"{base}/audit?limit=10", headers=op_headers)
    assert code == 200 and len(audit.get("records", [])) >= 1, f"Audit failed: {code}"
    print(f"[PASS] 9. GET /audit -> 200 ({len(audit['records'])} recent records)")

    print("\nALL CLOUD SMOKE TESTS PASSED.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
