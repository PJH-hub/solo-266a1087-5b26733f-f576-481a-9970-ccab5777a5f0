"""Heartbeat target delivery: claim, receipt ordering and operator query.

Covers the task requirements:
  * claim returns the current target 编号 / enabled / real ms period and
    repeated claims of the same target keep the original number;
  * claim and save racing never mix a 编号 with another version's config;
  * both v1 and v2 saves advance the target, including reverting to an old
    value and a v1 enabled-only round-trip save;
  * pure unit backfill keeps the original target;
  * saves work while devices are offline and never-claimed intermediate
    versions leave no accumulation behind;
  * receipts are only accepted for numbers this device claimed, and claim
    records survive a service restart;
  * confirmation advances in target-version order; duplicate/older receipts
    keep the previous result;
  * the query returns current target, last confirmed config and the flag.
"""
from __future__ import annotations

import threading

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


# ---------------------------------------------------------------------------
# Claim basics
# ---------------------------------------------------------------------------

def test_claim_returns_current_target_and_reuses_number(client):
    save = client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1500, "enabled": True},
    )
    assert save.status_code == 200, save.text
    # The configurator response already carries the new target 编号.
    assert save.json()["target_no"] == 1

    claim = client.post("/api/devices/1/claim", json={})
    assert claim.status_code == 200, claim.text
    body = claim.json()
    assert body["device_id"] == 1
    # The 编号 is exposed under the canonical name and common aliases.
    for key in ("target_no", "version", "number", "target_version"):
        assert body[key] == 1, key
    assert body["enabled"] is True
    assert body["heartbeat_period_ms"] == 1500
    assert body["period_ms"] == 1500
    assert body["heartbeat_period"] == 2  # ceil(1500/1000)
    assert body["repeated"] is False
    assert body["claim_times"] == 1

    # Repeated claim of the SAME target reuses the original 编号.
    again = client.post("/api/devices/1/claim").json()
    assert again["target_no"] == 1
    assert again["heartbeat_period_ms"] == 1500
    assert again["repeated"] is True
    assert again["claim_times"] == 2

    # The GET alias is the same idempotent claim.
    get_claim = client.get("/api/v1/devices/1/claim")
    assert get_claim.status_code == 200
    assert get_claim.json()["target_no"] == 1


def test_claim_unknown_device_is_404(client):
    r = client.post("/api/devices/9999/claim", json={})
    assert r.status_code == 404


def test_query_before_any_ack_reports_unconfirmed(client):
    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    client.post("/api/devices/1/claim", json={})

    q = client.get("/api/devices/1/delivery")
    assert q.status_code == 200, q.text
    state = q.json()
    assert state["current_target"]["target_no"] == 1
    assert state["current_target"]["heartbeat_period_ms"] == 1000
    assert state["last_confirmed"] is None
    assert state["last_confirmed_no"] is None
    assert state["current_confirmed"] is False
    assert state["confirmed"] is False
    assert state["claimed_target_nos"] == [1]


def test_query_materialises_baseline_for_pristine_device(client):
    # Device 2 is a legacy 45 s row that has never been saved via the new
    # flow and never claimed.  The query still exposes its current target,
    # numbered 1 and carrying the real millisecond period.
    q = client.get("/api/v2/devices/2/delivery")
    assert q.status_code == 200, q.text
    state = q.json()
    assert state["current_target"] == {
        **state["current_target"],
        "target_no": 1,
        "heartbeat_period_ms": 45_000,
        "enabled": True,
    }
    assert state["current_confirmed"] is False

    # The materialised baseline is a real claimable target.
    claim = client.post("/api/devices/2/claim").json()
    assert claim["target_no"] == 1
    assert claim["heartbeat_period_ms"] == 45_000


# ---------------------------------------------------------------------------
# Both configurators advance the target
# ---------------------------------------------------------------------------

def test_both_versions_advance_target_and_revert_gets_new_number(client):
    # v2 edit -> target 1.
    r = client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    assert r.status_code == 200
    assert r.json()["target_no"] == 1
    assert client.post("/api/devices/1/claim").json()["target_no"] == 1

    # v1 reads ceil(1000ms)=1s with revision 2; an enabled-only round-trip
    # save (same second) must STILL advance the target to 2 while the
    # configurator revision stays at 2 and the real ms period is preserved.
    seen = client.get("/api/v1/devices/1").json()
    assert seen["heartbeat_period"] == 1
    assert seen["revision"] == 2
    r = client.put(
        "/api/v1/devices/1",
        json={"revision": seen["revision"], "heartbeat_period": 1,
              "enabled": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 2          # legacy round-trip rule
    assert r.json()["target_no"] == 2        # but the target advances
    claim = client.post("/api/devices/1/claim").json()
    assert claim["target_no"] == 2
    assert claim["enabled"] is False
    assert claim["heartbeat_period_ms"] == 1000  # real period preserved

    # v2 changes the period -> target 3.
    r = client.put(
        "/api/v2/devices/1",
        json={"revision": 2, "heartbeat_period_ms": 2000, "enabled": True},
    )
    assert r.status_code == 200
    assert r.json()["target_no"] == 3
    assert client.post("/api/devices/1/claim").json()["target_no"] == 3

    # Changing BACK to the original 1000 ms values still mints target 4:
    # version numbers are monotonic per device and never reused.
    r = client.put(
        "/api/v2/devices/1",
        json={"revision": 3, "heartbeat_period_ms": 1000, "enabled": True},
    )
    assert r.status_code == 200
    assert r.json()["target_no"] == 4
    claim = client.post("/api/devices/1/claim").json()
    assert claim["target_no"] == 4
    assert claim["heartbeat_period_ms"] == 1000
    assert claim["enabled"] is True

    state = client.get("/api/devices/1/delivery").json()
    assert state["current_target"]["target_no"] == 4
    assert state["claimed_target_nos"] == [1, 2, 3, 4]


def test_v1_enabled_only_on_unmigrated_row_creates_first_target(client, raw_conn):
    # Device 6 is the unmigrated 5 s, enabled row.
    before = raw_conn.execute(
        "SELECT heartbeat_period_ms, revision FROM devices WHERE id = 6"
    ).fetchone()
    assert before[0] is None and before[1] == 1

    seen = client.get("/api/v1/devices/6").json()
    r = client.put(
        "/api/v1/devices/6",
        json={"revision": seen["revision"], "heartbeat_period": seen["heartbeat_period"],
              "enabled": False},
    )
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 1
    assert r.json()["target_no"] == 1

    claim = client.post("/api/devices/6/claim").json()
    assert claim["target_no"] == 1
    assert claim["enabled"] is False
    assert claim["heartbeat_period_ms"] == 5000  # derived from whole seconds

    # The migration backfill still has no ms value invented for this row...
    row = raw_conn.execute(
        "SELECT heartbeat_period_ms, enabled, revision FROM devices WHERE id=6"
    ).fetchone()
    assert row[0] is None and row[1] == 0 and row[2] == 1
    # ...and the target snapshot is the real unit conversion.
    target = raw_conn.execute(
        "SELECT target_no, heartbeat_period_ms, enabled, source "
        "FROM device_targets WHERE device_id=6"
    ).fetchone()
    assert tuple(target) == (1, 5000, 0, "v1")


def test_stale_revision_save_creates_no_target(client, raw_conn):
    r = client.put(
        "/api/v2/devices/1",
        json={"revision": 999, "heartbeat_period_ms": 5000, "enabled": True},
    )
    assert r.status_code == 409
    assert raw_conn.execute(
        "SELECT COUNT(*) FROM device_targets WHERE device_id=1"
    ).fetchone()[0] == 0
    assert raw_conn.execute(
        "SELECT COUNT(*) FROM device_claims WHERE device_id=1"
    ).fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Backfill and offline saves
# ---------------------------------------------------------------------------

def test_pure_unit_backfill_keeps_the_original_target(client):
    # Save a real ms config -> target 1, claim it.
    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 33_333, "enabled": True},
    )
    claim = client.post("/api/devices/1/claim").json()
    assert (claim["target_no"], claim["heartbeat_period_ms"]) == (1, 33_333)

    # Run the full unit backfill.
    r = client.post("/admin/migration/run", json={"batch_limit": 100})
    assert r.status_code == 200, r.text
    assert client.get("/admin/migration/remaining").json()["done"] is True

    # The target is untouched: same number, same real ms period.
    again = client.post("/api/devices/1/claim").json()
    assert again["target_no"] == 1
    assert again["heartbeat_period_ms"] == 33_333
    state = client.get("/api/devices/1/delivery").json()
    assert state["current_target"]["target_no"] == 1
    assert state["current_target"]["heartbeat_period_ms"] == 33_333


def test_backfill_does_not_accumulate_targets_for_unsaved_devices(client, raw_conn):
    client.post("/admin/migration/run", json={"batch_limit": 100})
    for device_id in range(1, 11):
        count = raw_conn.execute(
            "SELECT COUNT(*) FROM device_targets WHERE device_id=?",
            (device_id,),
        ).fetchone()[0]
        assert count == 0, device_id
        assert raw_conn.execute(
            "SELECT COUNT(*) FROM device_claims WHERE device_id=?", (device_id,)
        ).fetchone()[0] == 0


def test_offline_saves_do_not_accumulate_unclaimed_intermediates(client, raw_conn):
    # Device is "offline": nobody claims anything while the operator keeps
    # saving through both configurators.
    for _ in range(3):
        seen = client.get("/api/v2/devices/1").json()
        r = client.put(
            "/api/v2/devices/1",
            json={"revision": seen["revision"],
                  "heartbeat_period_ms": seen["heartbeat_period_ms"] + 1000,
                  "enabled": True},
        )
        assert r.status_code == 200, r.text

    seen_v1 = client.get("/api/v1/devices/1").json()
    r = client.put(
        "/api/v1/devices/1",
        json={"revision": seen_v1["revision"],
              "heartbeat_period": seen_v1["heartbeat_period"],
              "enabled": False},
    )
    assert r.status_code == 200, r.text

    # Exactly one current target row for the device (the last number), and
    # no claim/confirmation/ack rows exist for never-claimed versions.
    rows = raw_conn.execute(
        "SELECT target_no, heartbeat_period_ms, enabled, source "
        "FROM device_targets WHERE device_id=1"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["target_no"] == 4  # three v2 saves + one v1 save
    assert rows[0]["enabled"] == 0
    assert raw_conn.execute(
        "SELECT COUNT(*) FROM device_claims WHERE device_id=1"
    ).fetchone()[0] == 0
    assert raw_conn.execute(
        "SELECT COUNT(*) FROM device_confirmations WHERE device_id=1"
    ).fetchone()[0] == 0
    assert raw_conn.execute(
        "SELECT COUNT(*) FROM device_ack_log WHERE device_id=1"
    ).fetchone()[0] == 0

    # The device finally comes online and claims the single latest target;
    # it never sees the intermediate versions as a queue.
    claim = client.post("/api/devices/1/claim").json()
    assert claim["target_no"] == 4
    assert claim["enabled"] is False


# ---------------------------------------------------------------------------
# Receipt validation and ordering
# ---------------------------------------------------------------------------

def test_receipt_only_for_claimed_number_and_is_device_scoped(client):
    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    client.post("/api/devices/1/claim", json={})  # device 1 claims #1

    client.put(
        "/api/v2/devices/2",
        json={"revision": 1, "heartbeat_period_ms": 2000, "enabled": True},
    )
    client.post("/api/devices/2/claim", json={})  # device 2 claims its #1

    # A number this device never claimed is rejected.
    r = client.post("/api/devices/1/ack", json={"target_no": 99})
    assert r.status_code == 404
    assert "never claimed" in r.json()["detail"]

    # Advance device 1 to #2 and claim it; device 2 only knows its own #1.
    seen = client.get("/api/v2/devices/1").json()
    client.put(
        "/api/v2/devices/1",
        json={"revision": seen["revision"], "heartbeat_period_ms": 1100,
              "enabled": True},
    )
    client.post("/api/devices/1/claim", json={})
    assert client.get("/api/devices/1/delivery").json()["current_target_no"] == 2

    # Device 2 cannot use device 1's #2 (numbering is per device and claims
    # are scoped to the local device).
    r = client.post("/api/devices/2/ack", json={"version": 2})
    assert r.status_code == 404

    # Malformed receipt bodies are 422.
    assert client.post("/api/devices/1/ack", json={}).status_code == 422
    assert client.post("/api/devices/1/ack", json={"target_no": 0}).status_code == 422
    assert client.post("/api/devices/1/ack", json={"target_no": "x"}).status_code == 422


def test_out_of_order_and_duplicate_receipts_keep_monotonic_result(client):
    def save_v2(ms: int, enabled: bool = True) -> int:
        seen = client.get("/api/v2/devices/1").json()
        r = client.put(
            "/api/v2/devices/1",
            json={"revision": seen["revision"], "heartbeat_period_ms": ms,
                  "enabled": enabled},
        )
        assert r.status_code == 200, r.text
        no = r.json()["target_no"]
        claim = client.post("/api/devices/1/claim").json()
        assert claim["target_no"] == no
        return no

    def ack(no: int, **kw):
        return client.post("/api/devices/1/ack", json={"target_no": no, **kw})

    t1 = save_v2(1000)                 # target 1
    assert t1 == 1
    assert ack(1).json()["result"] == "advanced"

    # v1 enabled-only toggle -> target 2 (config snapshot: 1000 ms, off).
    seen_v1 = client.get("/api/v1/devices/1").json()
    r = client.put(
        "/api/v1/devices/1",
        json={"revision": seen_v1["revision"],
              "heartbeat_period": seen_v1["heartbeat_period"],
              "enabled": False},
    )
    assert r.status_code == 200
    t2 = r.json()["target_no"]
    assert t2 == 2
    client.post("/api/devices/1/claim")

    t3 = save_v2(2000)                 # target 3
    t4 = save_v2(1000)                 # revert -> target 4 with old values
    assert (t3, t4) == (3, 4)

    # Operator view before the late receipts catch up: current is 4, the
    # last confirmed config is still #1, so the current target is not
    # confirmed.
    state = client.get("/api/devices/1/delivery").json()
    assert state["current_target_no"] == 4
    assert state["last_confirmed_no"] == 1
    assert state["last_confirmed"]["heartbeat_period_ms"] == 1000
    assert state["current_confirmed"] is False

    # A late receipt for the OLD target #2 is newer than the last confirmed
    # #1, so it becomes the last confirmed (with #2's delivered config).
    r = ack(2)
    assert r.status_code == 200
    body = r.json()
    assert body["result"] == "advanced" and body["advanced"] is True
    state = client.get("/api/devices/1/delivery").json()
    assert state["last_confirmed_no"] == 2
    assert state["last_confirmed"]["enabled"] is False
    assert state["last_confirmed"]["heartbeat_period_ms"] == 1000
    assert state["current_confirmed"] is False  # current is still #4

    # Newest receipt #4 advances confirmation to the current target.
    r = ack(4)
    assert r.json()["result"] == "advanced"
    state = client.get("/api/devices/1/delivery").json()
    assert state["last_confirmed_no"] == 4
    assert state["last_confirmed"]["heartbeat_period_ms"] == 1000
    assert state["last_confirmed"]["enabled"] is True
    assert state["current_confirmed"] is True

    # Duplicate #4 and earlier #3/#2/#1 leave the result untouched.
    assert ack(4).json()["result"] == "duplicate"
    assert ack(3).json()["result"] == "older"
    assert ack(2).json()["result"] == "older"
    assert ack(1).json()["result"] == "older"
    state = client.get("/api/devices/1/delivery").json()
    assert state["last_confirmed_no"] == 4
    assert state["current_confirmed"] is True

    # The receipt log records every processed receipt with its outcome.
    receipts = state["receipts"]
    outcomes = {(r["target_no"], r["result"]) for r in receipts}
    assert (4, "duplicate") in outcomes
    assert (3, "older") in outcomes
    assert (1, "older") in outcomes
    advanced = [r for r in receipts if r["advanced"]]
    assert {r["target_no"] for r in advanced} == {1, 2, 4}


def test_ack_accepts_version_field_and_alias_paths(client):
    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    client.post("/api/v2/devices/1/claim", json={})
    for path in (
        "/api/v1/devices/1/ack",
        "/api/v2/devices/1/receipt",
        "/api/devices/1/receipts",
        "/api/devices/1/confirm",
        "/api/delivery/1/ack",
    ):
        r = client.post(path, json={"version": 1})
        assert r.status_code == 200, (path, r.text)
        assert r.json()["current_confirmed"] is True


def test_top_level_resource_endpoints_and_receipts_module(client):
    # The receipts compatibility module imports cleanly and shares the router.
    from app.routers import receipts

    assert receipts.router is not None

    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    # Top-level claim resource with device_id in the body.
    r = client.post("/api/claims", json={"device_id": 1})
    assert r.status_code == 200, r.text
    assert r.json()["target_no"] == 1

    # Top-level receipt resource with device_id + 编号 in the body, using
    # the camelCase device field alias.
    r = client.post(
        "/api/receipts", json={"deviceId": 1, "targetVersion": 1}
    )
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "advanced"
    assert r.json()["current_confirmed"] is True

    # Missing device_id is a 422, not a 500.
    assert client.post("/api/claims", json={}).status_code == 422
    assert client.post("/api/receipts", json={"target_no": 1}).status_code == 422


def test_delivery_overview_lists_all_devices(client):
    r = client.get("/api/delivery")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 10
    assert len(body["devices"]) == 10
    assert all("current_target" in d for d in body["devices"])


def test_get_alias_views_and_plain_id_field(client):
    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    claim = client.post("/api/devices/1/claim", json={}).json()
    # The claim echoes the 编号 under "id" too; a receipt built from that
    # field is accepted.
    r = client.post("/api/devices/1/ack", json={"id": claim["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["result"] == "advanced"

    # Every read-only alias path returns the same delivery view.
    for path in (
        "/api/devices/1/delivery",
        "/api/v1/devices/1/delivery",
        "/api/v2/devices/1/delivery",
        "/api/devices/1/confirmation",
        "/api/devices/1/status",
        "/api/devices/1/target",
        "/api/v1/devices/1/target",
        "/api/devices/1/ack",
        "/api/v1/devices/1/ack",
        "/api/devices/1/receipt",
        "/api/devices/1/receipts",
        "/api/delivery/1",
        "/api/receipts/1",
    ):
        r = client.get(path)
        assert r.status_code == 200, (path, r.status_code, r.text)
        assert r.json()["current_target_no"] == 1
        assert r.json()["current_confirmed"] is True


# ---------------------------------------------------------------------------
# Restart persistence
# ---------------------------------------------------------------------------

def test_claims_and_receipts_survive_restart(db_path, settings):
    # First process: save, claim and acknowledge target 1 on device 1.
    with TestClient(create_app(settings)) as c1:
        r = c1.put(
            "/api/v2/devices/1",
            json={"revision": 1, "heartbeat_period_ms": 1234, "enabled": True},
        )
        assert r.status_code == 200
        claim = c1.post("/api/devices/1/claim", json={}).json()
        assert claim["target_no"] == 1
        ack = c1.post("/api/devices/1/ack", json={"target_no": 1})
        assert ack.status_code == 200 and ack.json()["result"] == "advanced"
        state = c1.get("/api/devices/1/delivery").json()
        assert state["current_confirmed"] is True

    # Simulate a service restart: brand-new app over the same database file.
    with TestClient(create_app(settings)) as c2:
        # The previous claim is still known: re-ack is a duplicate, not a
        # rejection for an unknown number.
        r = c2.post("/api/devices/1/ack", json={"target_no": 1})
        assert r.status_code == 200, r.text
        assert r.json()["result"] == "duplicate"

        # Re-claiming the same target still returns the original number.
        claim = c2.post("/api/devices/1/claim", json={}).json()
        assert claim["target_no"] == 1
        assert claim["heartbeat_period_ms"] == 1234

        state = c2.get("/api/devices/1/delivery").json()
        assert state["last_confirmed_no"] == 1
        assert state["last_confirmed"]["heartbeat_period_ms"] == 1234
        assert state["current_confirmed"] is True

        # A number that was never claimed remains rejected after restart.
        r = c2.post("/api/devices/1/ack", json={"target_no": 7})
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Claim vs save race
# ---------------------------------------------------------------------------

def test_claim_against_concurrent_saves_always_matches_claim_snapshot(client, raw_conn):
    # Establish an initial target.
    client.put(
        "/api/v2/devices/1",
        json={"revision": 1, "heartbeat_period_ms": 1000, "enabled": True},
    )
    client.post("/api/devices/1/claim", json={})

    errors: list[Exception] = []
    stop = threading.Event()
    claims_seen: list[dict] = []
    claims_lock = threading.Lock()

    def claimer() -> None:
        try:
            while not stop.is_set():
                r = client.post("/api/devices/1/claim", json={})
                if r.status_code != 200:
                    errors.append(AssertionError(f"claim failed: {r.status_code} {r.text}"))
                    return
                body = r.json()
                with claims_lock:
                    claims_seen.append(
                        {
                            "no": body["target_no"],
                            "ms": body["heartbeat_period_ms"],
                            "enabled": body["enabled"],
                        }
                    )
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    def saver() -> None:
        try:
            for _ in range(25):
                seen = client.get("/api/v2/devices/1").json()
                r = client.put(
                    "/api/v2/devices/1",
                    json={
                        "revision": seen["revision"],
                        "heartbeat_period_ms": seen["heartbeat_period_ms"] + 10,
                        "enabled": True,
                    },
                )
                assert r.status_code in (200, 409), r.text
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    claim_thread = threading.Thread(target=claimer)
    save_thread = threading.Thread(target=saver)
    claim_thread.start()
    save_thread.start()
    save_thread.join(timeout=30)
    stop.set()
    claim_thread.join(timeout=30)

    assert not errors, errors
    assert claims_seen, "claimer never ran"

    # Every claim response must equal the persisted claim snapshot for that
    # (device, 编号): number/config were read from one consistent target row.
    for seen in claims_seen:
        row = raw_conn.execute(
            "SELECT heartbeat_period_ms, enabled FROM device_claims "
            "WHERE device_id=1 AND target_no=?",
            (seen["no"],),
        ).fetchone()
        assert row is not None, seen
        assert row["heartbeat_period_ms"] == seen["ms"], seen
        assert bool(row["enabled"]) == seen["enabled"], seen
        # The returned configuration must be a coherent target version:
        # period is a positive ms value and the number is within the range
        # of versions that exist as claims.
        assert seen["ms"] > 0
        assert seen["no"] >= 1

    # Final query is internally consistent.
    state = client.get("/api/devices/1/delivery").json()
    assert state["current_target_no"] >= 1
    assert state["current_target"]["heartbeat_period_ms"] > 0
