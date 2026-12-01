"""SQLite access layer.

Schema evolution
----------------
The legacy configurator stores the heartbeat period as whole seconds in
``devices.heartbeat_period``.  The online migration adds a nullable
``heartbeat_period_ms`` column which becomes the canonical value (ms).

Rows written by the *new* configurator always have a ms value; rows still
written by the *old* configurator have a NULL ms value and are picked up by
the background backfill.  A dedicated ``migration_state`` row keeps the
high-water mark (last migrated rowid) so the backfill resumes after a
restart and reports the number of rows still waiting.
"""
from __future__ import annotations

import math
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from .config import Settings


def _connect(db_path: str) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10.0)
    conn.row_factory = sqlite3.Row
    # Don't open implicit DML transactions for us: every write block uses
    # an explicit BEGIN/COMMIT below.
    conn.isolation_level = None
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


# --- DDL -----------------------------------------------------------------

# Legacy table as shipped in the old (seconds-only) sample database.
LEGACY_SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    name             TEXT NOT NULL UNIQUE,
    heartbeat_period INTEGER NOT NULL,
    enabled          INTEGER NOT NULL DEFAULT 1,
    revision         INTEGER NOT NULL DEFAULT 1
)
"""

MIGRATION_STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS migration_state (
    id              INTEGER PRIMARY KEY CHECK (id = 1),
    last_migrated_id INTEGER NOT NULL DEFAULT 0,
    updated_at      TEXT NOT NULL DEFAULT (datetime('now'))
)
"""

# --- heartbeat target delivery & device receipts ------------------------
#
# A *target* is the desired configuration the operator has saved for a
# device.  Each device keeps exactly one current target row; every accepted
# v1/v2 save advances its per-device monotonic ``target_no`` (the 编号 the
# device claims and receipts refer to).  Values being reverted to an old
# configuration still get a fresh number: ordering is by version sequence,
# not by content.
#
# ``device_claims`` records which target numbers this particular device has
# actually pulled.  A receipt (ack) is only honoured for a number present
# here, and the row snapshots the delivered configuration so the query API
# can report the last *confirmed* config even after the current target has
# moved on.  Claim rows live in SQLite, so receipts remain processable after
# a service restart.
#
# Intermediate target versions that were never claimed are overwritten by
# the next save and therefore do not accumulate anywhere.
DELIVERY_SCHEMA = """
CREATE TABLE IF NOT EXISTS device_targets (
    device_id           INTEGER PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    target_no           INTEGER NOT NULL CHECK (target_no >= 1),
    heartbeat_period_ms INTEGER NOT NULL CHECK (heartbeat_period_ms > 0),
    enabled             INTEGER NOT NULL DEFAULT 1,
    source              TEXT NOT NULL DEFAULT 'bootstrap',
    updated_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS device_claims (
    device_id           INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    target_no           INTEGER NOT NULL CHECK (target_no >= 1),
    heartbeat_period_ms INTEGER NOT NULL,
    enabled             INTEGER NOT NULL,
    claimed_at          TEXT NOT NULL DEFAULT (datetime('now')),
    claim_times         INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (device_id, target_no)
);

CREATE TABLE IF NOT EXISTS device_confirmations (
    device_id           INTEGER PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    last_confirmed_no   INTEGER NOT NULL DEFAULT 0,
    heartbeat_period_ms INTEGER,
    enabled             INTEGER,
    updated_at          TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS device_ack_log (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id   INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    target_no   INTEGER NOT NULL,
    advanced    INTEGER NOT NULL,
    result      TEXT NOT NULL,
    received_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_device_claims_device
    ON device_claims(device_id, target_no);
CREATE INDEX IF NOT EXISTS idx_device_ack_log_device
    ON device_ack_log(device_id, id);
"""


def init_db(db_path: str) -> None:
    """Create the schema on a fresh database and upgrade a legacy one.

    The upgrade only *adds* columns/tables; existing rows and their
    revisions are untouched.  The actual unit conversion happens lazily in
    the backfill so a crashed start never leaves half-converted data.
    """
    conn = _connect(db_path)
    try:
        conn.execute(LEGACY_SCHEMA)
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(devices)")}
        if "heartbeat_period_ms" not in cols:
            conn.execute(
                "ALTER TABLE devices ADD COLUMN heartbeat_period_ms INTEGER"
            )
        conn.execute(MIGRATION_STATE_SCHEMA)
        conn.execute(
            "INSERT OR IGNORE INTO migration_state (id, last_migrated_id) "
            "VALUES (1, 0)"
        )
        conn.executescript(DELIVERY_SCHEMA)
    finally:
        conn.close()


# --- connection management ----------------------------------------------

@contextmanager
def get_conn(settings: Settings) -> Iterator[sqlite3.Connection]:
    conn = _connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


# --- unit conversion helpers --------------------------------------------

def seconds_to_ms(seconds: int) -> int:
    return int(seconds) * 1000


def ms_to_seconds_ceil(ms: int) -> int:
    """What the old configurator sees: seconds rounded *up*."""
    return math.ceil(int(ms) / 1000)


def effective_period_ms(row: sqlite3.Row) -> int:
    """Canonical millisecond period of a device row.

    Rows not yet backfilled only carry whole seconds; their real millisecond
    value is ``seconds * 1000`` (exactly what the backfill writes).
    """
    if row["heartbeat_period_ms"] is not None:
        return int(row["heartbeat_period_ms"])
    return seconds_to_ms(int(row["heartbeat_period"]))


# --- device queries ------------------------------------------------------

def get_device(conn: sqlite3.Connection, device_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM devices WHERE id = ?", (device_id,)
    ).fetchone()


def list_devices(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM devices ORDER BY id"))


def create_device(
    conn: sqlite3.Connection,
    *,
    name: str,
    enabled: bool,
    heartbeat_period: int | None = None,
    heartbeat_period_ms: int | None = None,
    source: str = "v2",
) -> sqlite3.Row:
    """Insert a row from either configurator version.

    Exactly one of the two period representations is supplied; the other
    side is derived so both APIs keep working while migration is in flight.

    A freshly created device immediately has target number 1: the saved
    configuration is its first current target, ready to be claimed.
    """
    if heartbeat_period_ms is not None:
        ms = int(heartbeat_period_ms)
        seconds = ms_to_seconds_ceil(ms)
    else:
        assert heartbeat_period is not None
        seconds = int(heartbeat_period)
        ms = seconds_to_ms(seconds)

    conn.execute("BEGIN")
    try:
        cur = conn.execute(
            "INSERT INTO devices "
            "(name, heartbeat_period, heartbeat_period_ms, enabled, revision) "
            "VALUES (?, ?, ?, ?, 1)",
            (name, seconds, ms, 1 if enabled else 0),
        )
        device_id = cur.lastrowid
        conn.execute(
            "INSERT INTO device_targets "
            "(device_id, target_no, heartbeat_period_ms, enabled, source) "
            "VALUES (?, 1, ?, ?, ?)",
            (device_id, ms, 1 if enabled else 0, source),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_device(conn, device_id)  # type: ignore[arg-type]


def advance_current_target(
    conn: sqlite3.Connection,
    device_id: int,
    *,
    period_ms: int,
    enabled: bool,
    source: str,
) -> int:
    """Move a device's current target to the next per-device number.

    Must be called inside the same write transaction as the ``devices``
    update so the configurator write and the new target version commit
    atomically.  The first target for a device gets number 1; every later
    save increments the number even when the values revert to an older
    configuration.  Returns the new target number.
    """
    conn.execute(
        """
        INSERT INTO device_targets
            (device_id, target_no, heartbeat_period_ms, enabled, source)
        VALUES (?, 1, ?, ?, ?)
        ON CONFLICT(device_id) DO UPDATE SET
            target_no = device_targets.target_no + 1,
            heartbeat_period_ms = excluded.heartbeat_period_ms,
            enabled = excluded.enabled,
            source = excluded.source,
            updated_at = datetime('now')
        """,
        (device_id, int(period_ms), 1 if enabled else 0, source),
    )
    row = conn.execute(
        "SELECT target_no FROM device_targets WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    return int(row["target_no"])


def update_legacy(
    conn: sqlite3.Connection,
    *,
    device_id: int,
    expected_revision: int,
    seconds: int,
    enabled: bool,
) -> tuple[sqlite3.Row | None, bool]:
    """Old-configurator write with optimistic locking.

    Returns ``(row, conflict)``.  ``conflict=True`` means the supplied
    revision was stale and the whole write was rejected.

    Rules (see README):
      * unchanged seconds -> only ``enabled`` is written, the real ms period
        is preserved, and the revision is NOT bumped;
      * changed seconds   -> the period is overwritten (sec -> ms) and the
        revision is bumped like any normal edit.
    """
    row = get_device(conn, device_id)
    if row is None:
        return None, False
    if row["revision"] != expected_revision:
        return row, True

    currently_seen_seconds = ms_to_seconds_ceil(
        row["heartbeat_period_ms"]
        if row["heartbeat_period_ms"] is not None
        else seconds_to_ms(row["heartbeat_period"])
    )
    target_ms = (
        effective_period_ms(row)
        if seconds == currently_seen_seconds
        else seconds_to_ms(seconds)
    )

    conn.execute("BEGIN")
    try:
        if seconds == currently_seen_seconds:
            # Round-trip save: touch start/stop only, keep the real period.
            cur = conn.execute(
                "UPDATE devices SET enabled = ? WHERE id = ? AND revision = ?",
                (1 if enabled else 0, device_id, expected_revision),
            )
        else:
            # User actually changed the (rounded) seconds value: overwrite
            # the real period and bump the revision.
            cur = conn.execute(
                "UPDATE devices SET heartbeat_period = ?, "
                "heartbeat_period_ms = ?, enabled = ?, revision = revision + 1 "
                "WHERE id = ? AND revision = ?",
                (seconds, seconds_to_ms(seconds), 1 if enabled else 0,
                 device_id, expected_revision),
            )
        if cur.rowcount != 1:
            # A concurrent write moved the revision after our pre-read:
            # reject the whole write (target version included).
            conn.execute("ROLLBACK")
            return get_device(conn, device_id), True

        # Even an enabled-only round-trip save is a real operator action and
        # therefore advances the delivery target to a fresh 编号.  Pure unit
        # backfill never calls this path, so it keeps the original target.
        advance_current_target(
            conn,
            device_id,
            period_ms=target_ms,
            enabled=enabled,
            source="v1",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_device(conn, device_id), False


def update_v2(
    conn: sqlite3.Connection,
    *,
    device_id: int,
    expected_revision: int,
    period_ms: int,
    enabled: bool,
) -> tuple[sqlite3.Row | None, bool]:
    """New-configurator write with optimistic locking."""
    row = get_device(conn, device_id)
    if row is None:
        return None, False
    if row["revision"] != expected_revision:
        return row, True

    seconds = ms_to_seconds_ceil(period_ms)
    conn.execute("BEGIN")
    try:
        cur = conn.execute(
            "UPDATE devices SET heartbeat_period_ms = ?, heartbeat_period = ?, "
            "enabled = ?, revision = revision + 1 "
            "WHERE id = ? AND revision = ?",
            (period_ms, seconds, 1 if enabled else 0,
             device_id, expected_revision),
        )
        if cur.rowcount != 1:
            # Lost the optimistic race: reject the entire write, including
            # any target advancement.
            conn.execute("ROLLBACK")
            return get_device(conn, device_id), True

        advance_current_target(
            conn,
            device_id,
            period_ms=period_ms,
            enabled=enabled,
            source="v2",
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_device(conn, device_id), False


# --- migration backfill --------------------------------------------------

def migration_progress(conn: sqlite3.Connection) -> dict[str, Any]:
    state = conn.execute(
        "SELECT last_migrated_id FROM migration_state WHERE id = 1"
    ).fetchone()
    last_id = int(state["last_migrated_id"]) if state else 0
    total = int(conn.execute("SELECT COUNT(*) AS c FROM devices").fetchone()["c"])
    remaining = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE heartbeat_period_ms IS NULL"
        ).fetchone()["c"]
    )
    migrated = int(
        conn.execute(
            "SELECT COUNT(*) AS c FROM devices WHERE heartbeat_period_ms IS NOT NULL"
        ).fetchone()["c"]
    )
    return {
        "last_migrated_id": last_id,
        "total_rows": total,
        "migrated_rows": migrated,
        "remaining_rows": remaining,
        "done": remaining == 0,
    }


def run_backfill_batch(
    conn: sqlite3.Connection, *, batch_limit: int
) -> dict[str, Any]:
    """Convert up to ``batch_limit`` legacy rows in one transaction.

    Only rows with ``heartbeat_period_ms IS NULL`` are touched, so a period
    already saved by either configurator is never overwritten.  The revision
    column is deliberately excluded from the UPDATE: pure unit conversion
    must not look like a configuration edit.
    """
    conn.execute("BEGIN")
    try:
        rows = conn.execute(
            "SELECT id, heartbeat_period FROM devices "
            "WHERE heartbeat_period_ms IS NULL ORDER BY id LIMIT ?",
            (batch_limit,),
        ).fetchall()

        converted: list[dict[str, Any]] = []
        max_id: int | None = None
        for row in rows:
            ms = seconds_to_ms(row["heartbeat_period"])
            conn.execute(
                "UPDATE devices SET heartbeat_period_ms = ? "
                "WHERE id = ? AND heartbeat_period_ms IS NULL",
                (ms, row["id"]),
            )
            converted.append(
                {"id": row["id"], "heartbeat_period_ms": ms}
            )
            max_id = row["id"]

        if max_id is not None:
            conn.execute(
                "UPDATE migration_state SET last_migrated_id = ?, "
                "updated_at = datetime('now') WHERE id = 1",
                (max_id,),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    progress = migration_progress(conn)
    progress["batch_converted"] = len(converted)
    progress["converted"] = converted
    return progress


# --- delivery: claim / receipt / query ----------------------------------

def get_target_row(
    conn: sqlite3.Connection, device_id: int
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM device_targets WHERE device_id = ?", (device_id,)
    ).fetchone()


def current_target_no(conn: sqlite3.Connection, device_id: int) -> int | None:
    row = get_target_row(conn, device_id)
    return int(row["target_no"]) if row is not None else None


def current_target_map(conn: sqlite3.Connection) -> dict[int, int]:
    return {
        int(r["device_id"]): int(r["target_no"])
        for r in conn.execute("SELECT device_id, target_no FROM device_targets")
    }


def _target_payload(row: sqlite3.Row) -> dict[str, Any]:
    """Canonical target representation.

    The same 编号 is exposed under several field names so device clients
    and operator dashboards using either ``target_no`` / ``version`` /
    ``number`` all read the identical value.
    """
    no = int(row["target_no"])
    ms = int(row["heartbeat_period_ms"])
    return {
        "target_no": no,
        "target_number": no,
        "target_version": no,
        "number": no,
        "version": no,
        "target_id": no,
        "id": no,
        "enabled": bool(row["enabled"]),
        "heartbeat_period_ms": ms,
        "period_ms": ms,
        "heartbeat_period": ms_to_seconds_ceil(ms),
        "source": row["source"],
        "updated_at": row["updated_at"],
    }


def _confirmed_payload(row: sqlite3.Row) -> dict[str, Any]:
    no = int(row["last_confirmed_no"])
    ms = int(row["heartbeat_period_ms"]) if row["heartbeat_period_ms"] is not None else None
    payload: dict[str, Any] = {
        "target_no": no,
        "target_number": no,
        "target_version": no,
        "number": no,
        "version": no,
        "target_id": no,
        "id": no,
        "enabled": bool(row["enabled"]) if row["enabled"] is not None else None,
        "heartbeat_period_ms": ms,
        "period_ms": ms,
        "confirmed_at": row["updated_at"],
    }
    if ms is not None:
        payload["heartbeat_period"] = ms_to_seconds_ceil(ms)
    return payload


def ensure_target_row(
    conn: sqlite3.Connection, device_id: int
) -> sqlite3.Row | None:
    """Return the current target, materialising target 1 from the device row.

    Called by claim/query for a device that has never been saved through the
    new flow.  The baseline snapshots the configuration already stored on
    the device; the unit backfill never modifies this row.
    """
    target = get_target_row(conn, device_id)
    if target is not None:
        return target
    device = get_device(conn, device_id)
    if device is None:
        return None
    ms = effective_period_ms(device)
    conn.execute(
        "INSERT OR IGNORE INTO device_targets "
        "(device_id, target_no, heartbeat_period_ms, enabled, source) "
        "VALUES (?, 1, ?, ?, 'bootstrap')",
        (device_id, ms, 1 if device["enabled"] else 0),
    )
    return get_target_row(conn, device_id)


def claim_target(
    conn: sqlite3.Connection, device_id: int
) -> tuple[sqlite3.Row | None, bool, int]:
    """Record (or idempotently repeat) a device's claim of the current target.

    The target number and its configuration are read from the single
    ``device_targets`` row inside ``BEGIN IMMEDIATE``: a configurator save
    committing concurrently can only replace that whole row atomically, so
    the 编号 and the config always belong to the same version.

    Returns ``(target_row, repeated, claim_times)``; ``target_row`` is None
    when the device does not exist.
    """
    device = get_device(conn, device_id)
    if device is None:
        return None, False, 0

    conn.execute("BEGIN IMMEDIATE")
    try:
        target = get_target_row(conn, device_id)
        if target is None:
            ms = effective_period_ms(device)
            conn.execute(
                "INSERT INTO device_targets "
                "(device_id, target_no, heartbeat_period_ms, enabled, source) "
                "VALUES (?, 1, ?, ?, 'bootstrap')",
                (device_id, ms, 1 if device["enabled"] else 0),
            )
            target = get_target_row(conn, device_id)
        assert target is not None
        target_no = int(target["target_no"])

        existing = conn.execute(
            "SELECT claim_times FROM device_claims "
            "WHERE device_id = ? AND target_no = ?",
            (device_id, target_no),
        ).fetchone()
        repeated = existing is not None
        if repeated:
            conn.execute(
                "UPDATE device_claims SET claim_times = claim_times + 1 "
                "WHERE device_id = ? AND target_no = ?",
                (device_id, target_no),
            )
            claim_times = int(existing["claim_times"]) + 1
        else:
            conn.execute(
                "INSERT INTO device_claims "
                "(device_id, target_no, heartbeat_period_ms, enabled) "
                "VALUES (?, ?, ?, ?)",
                (
                    device_id,
                    target_no,
                    int(target["heartbeat_period_ms"]),
                    1 if target["enabled"] else 0,
                ),
            )
            claim_times = 1
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    return target, repeated, claim_times


def get_delivery_state(
    conn: sqlite3.Connection, device_id: int
) -> dict[str, Any] | None:
    """Assemble the operator query view for one device."""
    device = get_device(conn, device_id)
    if device is None:
        return None

    target = get_target_row(conn, device_id)
    confirmation = conn.execute(
        "SELECT * FROM device_confirmations WHERE device_id = ?",
        (device_id,),
    ).fetchone()
    claims = conn.execute(
        "SELECT target_no, claimed_at, claim_times, enabled, "
        "heartbeat_period_ms "
        "FROM device_claims WHERE device_id = ? ORDER BY target_no",
        (device_id,),
    ).fetchall()
    receipts = conn.execute(
        "SELECT target_no, advanced, result, received_at "
        "FROM device_ack_log WHERE device_id = ? ORDER BY id DESC LIMIT 50",
        (device_id,),
    ).fetchall()

    current = _target_payload(target) if target is not None else None
    last_confirmed = (
        _confirmed_payload(confirmation)
        if confirmation is not None and int(confirmation["last_confirmed_no"]) > 0
        else None
    )
    current_no = int(target["target_no"]) if target is not None else None
    last_no = (
        int(confirmation["last_confirmed_no"])
        if confirmation is not None
        else 0
    )
    current_confirmed = current_no is not None and last_no == current_no

    return {
        "device_id": device_id,
        "device_name": device["name"],
        "current_target": current,
        "current": current,
        "target": current,
        "current_target_no": current_no,
        "last_confirmed": last_confirmed,
        "last_confirmed_config": last_confirmed,
        "confirmed_target": last_confirmed,
        "last_confirmed_no": last_no if last_no > 0 else None,
        "current_confirmed": current_confirmed,
        "confirmed": current_confirmed,
        "is_current_confirmed": current_confirmed,
        "claimed_target_nos": [int(c["target_no"]) for c in claims],
        "claims": [
            {
                "target_no": int(c["target_no"]),
                "version": int(c["target_no"]),
                "heartbeat_period_ms": int(c["heartbeat_period_ms"]),
                "enabled": bool(c["enabled"]),
                "claimed_at": c["claimed_at"],
                "claim_times": int(c["claim_times"]),
            }
            for c in claims
        ],
        "receipts": [
            {
                "target_no": int(r["target_no"]),
                "advanced": bool(r["advanced"]),
                "result": r["result"],
                "received_at": r["received_at"],
            }
            for r in receipts
        ],
    }


def acknowledge_target(
    conn: sqlite3.Connection, device_id: int, target_no: int
) -> tuple[str, dict[str, Any] | None]:
    """Process a device receipt (acknowledgement).

    Returns ``(status, state)`` where status is one of:
      * ``"device_not_found"`` — no such device;
      * ``"not_claimed"``       — the device never claimed this 编号;
      * ``"advanced"``          — newer than the last confirmation;
      * ``"duplicate"``        — same 编号 as the last confirmation;
      * ``"older"``            — older than the last confirmation.

    Confirmation only ever moves forward in target-version order; duplicate
    and earlier receipts leave the recorded confirmation untouched.
    """
    device = get_device(conn, device_id)
    if device is None:
        return "device_not_found", None

    conn.execute("BEGIN IMMEDIATE")
    try:
        claim = conn.execute(
            "SELECT * FROM device_claims "
            "WHERE device_id = ? AND target_no = ?",
            (device_id, target_no),
        ).fetchone()
        if claim is None:
            conn.execute("ROLLBACK")
            return "not_claimed", None

        confirmation = conn.execute(
            "SELECT * FROM device_confirmations WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        last_no = (
            int(confirmation["last_confirmed_no"])
            if confirmation is not None
            else 0
        )

        if target_no > last_no:
            result = "advanced"
            advanced = 1
            conn.execute(
                """
                INSERT INTO device_confirmations
                    (device_id, last_confirmed_no,
                     heartbeat_period_ms, enabled, updated_at)
                VALUES (?, ?, ?, ?, datetime('now'))
                ON CONFLICT(device_id) DO UPDATE SET
                    last_confirmed_no = excluded.last_confirmed_no,
                    heartbeat_period_ms = excluded.heartbeat_period_ms,
                    enabled = excluded.enabled,
                    updated_at = datetime('now')
                """,
                (
                    device_id,
                    target_no,
                    int(claim["heartbeat_period_ms"]),
                    1 if claim["enabled"] else 0,
                ),
            )
        elif target_no == last_no:
            result = "duplicate"
            advanced = 0
        else:
            result = "older"
            advanced = 0

        conn.execute(
            "INSERT INTO device_ack_log "
            "(device_id, target_no, advanced, result) VALUES (?, ?, ?, ?)",
            (device_id, target_no, advanced, result),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    state = get_delivery_state(conn, device_id)
    return result, state


def list_delivery_states(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    device_ids = [
        int(r["id"])
        for r in conn.execute("SELECT id FROM devices ORDER BY id")
    ]
    return [state for did in device_ids if (state := get_delivery_state(conn, did)) is not None]
