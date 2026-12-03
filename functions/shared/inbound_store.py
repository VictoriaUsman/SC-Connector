"""Supabase persistence for FBA inbound plan snapshots (expiration sync).

Three tables (``infra/supabase/schema.sql``), all scoped by
``(client_id, marketplace, inbound_plan_id)``:

- ``inbound_plans``          one row per plan (status, Amazon update time, fetch time)
- ``inbound_plan_shipments`` the plan's shipments (both Amazon IDs, status, destination)
- ``inbound_plan_items``     item lines; ``shipment_id = ''`` marks plan-level
                             items not yet assigned to a shipment

A plan's contents are replaced as one transaction (:func:`replace_plan_snapshot`),
and only after every API page for that plan succeeded — so a failed refresh
leaves the last complete snapshot untouched. A replace is refused when the
stored plan is newer than the incoming one (an older overlapping pull must not
overwrite fresher data).

The alert view ``inbound_expiration_alerts`` classifies each stored item
against the marketplace's current calendar date; :func:`classify_expiration`
is the Python twin of that CASE expression (used for the Drive export) and is
tested against the same boundaries.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

EXPIRING_SOON_DAYS = 90

ALERT_MISSING = "missing"
ALERT_EXPIRED = "expired"
ALERT_EXPIRING_SOON = "expiring_soon"

# Plans/shipments in these states never raise alerts (the plan failed, was
# voided, or the shipment was cancelled before any units were sent).
INACTIVE_PLAN_STATUSES = frozenset({"VOIDED", "ERRORED"})
INACTIVE_SHIPMENT_STATUSES = frozenset({"CANCELLED", "DELETED", "ABANDONED"})

UNASSIGNED_SHIPMENT_ID = ""

REPLACED = "replaced"
SKIPPED_NEWER = "skipped_newer"


def classify_expiration(expiration: date | None, today: date) -> str | None:
    """Alert state for one item, or None when it is outside the alert window.

    Absent -> ``missing``; before *today* -> ``expired``; *today* through
    today + 90 days inclusive -> ``expiring_soon``; later -> None.
    """
    if expiration is None:
        return ALERT_MISSING
    if expiration < today:
        return ALERT_EXPIRED
    if expiration <= today + timedelta(days=EXPIRING_SOON_DAYS):
        return ALERT_EXPIRING_SOON
    return None


def _conn():
    from shared import db  # lazy: keeps this module importable without psycopg2

    return db._get_connection()


def get_plan_sync_state(client_id: str, marketplace: str, plan_id: str) -> dict[str, Any] | None:
    """Stored ``plan_last_updated_at`` / ``fetched_at`` for a plan, or None."""
    with _conn().cursor() as cur:
        cur.execute(
            "SELECT plan_last_updated_at, fetched_at FROM inbound_plans "
            "WHERE client_id = %s AND marketplace = %s AND inbound_plan_id = %s",
            [client_id, marketplace, plan_id],
        )
        row = cur.fetchone()
    if row is None:
        return None
    return {"plan_last_updated_at": row[0], "fetched_at": row[1]}


def replace_plan_snapshot(
    client_id: str,
    marketplace: str,
    plan: dict[str, Any],
    shipments: list[dict[str, Any]],
    items: list[dict[str, Any]],
    *,
    marketplace_timezone: str,
    fetched_at: datetime,
) -> str:
    """Atomically replace one plan's stored contents. Returns REPLACED or SKIPPED_NEWER.

    The upsert's ``WHERE`` rejects the write when the stored plan is newer
    (by Amazon's ``lastUpdatedAt`` or by our own fetch time); the row lock the
    upsert takes then serialises concurrent pulls of the same plan until commit.
    """
    from psycopg2.extras import execute_values

    conn = _conn()
    key = [client_id, marketplace, plan["inbound_plan_id"]]
    cur = conn.cursor()
    try:
        cur.execute("BEGIN")
        cur.execute(
            """
            INSERT INTO inbound_plans (
                client_id, marketplace, inbound_plan_id, plan_name, plan_status,
                plan_created_at, plan_last_updated_at, marketplace_timezone,
                fetched_at, synced_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now())
            ON CONFLICT (client_id, marketplace, inbound_plan_id) DO UPDATE SET
                plan_name = EXCLUDED.plan_name,
                plan_status = EXCLUDED.plan_status,
                plan_created_at = EXCLUDED.plan_created_at,
                plan_last_updated_at = EXCLUDED.plan_last_updated_at,
                marketplace_timezone = EXCLUDED.marketplace_timezone,
                fetched_at = EXCLUDED.fetched_at,
                synced_at = now()
            WHERE (inbound_plans.plan_last_updated_at IS NULL
                   OR EXCLUDED.plan_last_updated_at IS NULL
                   OR inbound_plans.plan_last_updated_at <= EXCLUDED.plan_last_updated_at)
              AND inbound_plans.fetched_at <= EXCLUDED.fetched_at
            RETURNING 1
            """,
            key + [
                plan.get("name"), plan.get("status"), plan.get("created_at"),
                plan.get("last_updated_at"), marketplace_timezone, fetched_at,
            ],
        )
        if cur.fetchone() is None:
            cur.execute("ROLLBACK")
            return SKIPPED_NEWER

        cur.execute(
            "DELETE FROM inbound_plan_items "
            "WHERE client_id = %s AND marketplace = %s AND inbound_plan_id = %s", key)
        cur.execute(
            "DELETE FROM inbound_plan_shipments "
            "WHERE client_id = %s AND marketplace = %s AND inbound_plan_id = %s", key)

        if shipments:
            execute_values(
                cur,
                "INSERT INTO inbound_plan_shipments (client_id, marketplace, inbound_plan_id, "
                "shipment_id, shipment_confirmation_id, shipment_name, shipment_status, "
                "destination_type, destination_warehouse_id, tracking_ids, "
                "bill_of_lading_number, freight_bill_number) VALUES %s",
                [
                    tuple(key) + (
                        s["shipment_id"], s.get("shipment_confirmation_id"), s.get("name"),
                        s.get("status"), s.get("destination_type"), s.get("warehouse_id"),
                        s.get("tracking_ids"), s.get("bill_of_lading_number"),
                        s.get("freight_bill_number"),
                    )
                    for s in shipments
                ],
            )
        if items:
            execute_values(
                cur,
                "INSERT INTO inbound_plan_items (client_id, marketplace, inbound_plan_id, "
                "shipment_id, line_no, msku, asin, fnsku, quantity, lot_code, expiration) "
                "VALUES %s",
                [
                    tuple(key) + (
                        it["shipment_id"], line_no, it.get("msku"), it.get("asin"),
                        it.get("fnsku"), it.get("quantity"), it.get("lot_code"),
                        it.get("expiration"),
                    )
                    for line_no, it in enumerate(items)
                ],
            )
        cur.execute("COMMIT")
        return REPLACED
    except Exception:
        try:
            cur.execute("ROLLBACK")
        except Exception:  # connection already gone; nothing more to undo
            logger.warning("ROLLBACK failed after inbound snapshot error", exc_info=True)
        raise
    finally:
        cur.close()


def load_plan_snapshot(
    client_id: str, marketplace: str, plan_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Stored ``(plan, shipments, items)`` in the same shape the fetch produces."""
    conn = _conn()
    key = [client_id, marketplace, plan_id]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT plan_name, plan_status, plan_created_at, plan_last_updated_at "
            "FROM inbound_plans WHERE client_id = %s AND marketplace = %s AND inbound_plan_id = %s",
            key,
        )
        p = cur.fetchone()
        if p is None:
            return None
        cur.execute(
            "SELECT shipment_id, shipment_confirmation_id, shipment_name, shipment_status, "
            "destination_type, destination_warehouse_id, tracking_ids, bill_of_lading_number, "
            "freight_bill_number FROM inbound_plan_shipments "
            "WHERE client_id = %s AND marketplace = %s AND inbound_plan_id = %s "
            "ORDER BY shipment_id",
            key,
        )
        shipment_rows = cur.fetchall()
        cur.execute(
            "SELECT shipment_id, msku, asin, fnsku, quantity, lot_code, expiration "
            "FROM inbound_plan_items "
            "WHERE client_id = %s AND marketplace = %s AND inbound_plan_id = %s "
            "ORDER BY shipment_id, line_no",
            key,
        )
        item_rows = cur.fetchall()

    plan = {
        "inbound_plan_id": plan_id,
        "name": p[0],
        "status": p[1],
        "created_at": _iso(p[2]),
        "last_updated_at": _iso(p[3]),
    }
    shipments = [
        {
            "shipment_id": r[0], "shipment_confirmation_id": r[1], "name": r[2],
            "status": r[3], "destination_type": r[4], "warehouse_id": r[5],
            "tracking_ids": r[6], "bill_of_lading_number": r[7], "freight_bill_number": r[8],
        }
        for r in shipment_rows
    ]
    items = [
        {
            "shipment_id": r[0], "msku": r[1], "asin": r[2], "fnsku": r[3],
            "quantity": r[4], "lot_code": r[5], "expiration": r[6],
        }
        for r in item_rows
    ]
    return plan, shipments, items


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return str(value)
