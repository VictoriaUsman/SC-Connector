"""Amazon FBA Inbound API v2024-03-20 client — shipment-level expiration dates.

Send to Amazon asks for an expiration date on dated products and Amazon keeps
it on each inbound item. Neither the Reports API nor the legacy v0 inbound API
exposes it, so this walks the v2024-03-20 endpoints (names and fields checked
against Amazon's published model, ``fulfillmentInbound_2024-03-20.json``):

- ``listInboundPlans``   ``GET /inboundPlans`` — ``InboundPlanSummary`` carries
  ``marketplaceIds`` (required), ``status``, ``lastUpdatedAt``; pages of <= 30.
- ``getInboundPlan``     ``GET /inboundPlans/{id}`` — ``shipments[]`` references
  (``shipmentId`` + ``status``), populated once placement is confirmed.
- ``getShipment``        ``GET /inboundPlans/{id}/shipments/{shipmentId}`` —
  ``shipmentConfirmationId`` (the ``FBA…`` number in Shipping Queue), status,
  ``destination`` and ``trackingDetails``.
- ``listShipmentItems``  ``GET /inboundPlans/{id}/shipments/{shipmentId}/items``
  — the units actually in that shipment (``Item``: msku / asin / fnsku /
  quantity / ``manufacturingLotCode`` / optional ``expiration`` ``YYYY-MM-DD``).
- ``listInboundPlanItems`` ``GET /inboundPlans/{id}/items`` — plan-level items,
  used only for a plan that has no shipments yet ("awaiting shipment
  assignment"). Once a plan has shipments, their items are authoritative and
  the plan-level list is not read, so nothing is counted twice.

``shipmentId`` is the path identifier; ``shipmentConfirmationId`` is the number
employees match in Seller Central. Both are kept.

Pagination: every list takes ``paginationToken`` fed from
``pagination.nextToken`` (the generic ``sp_api_rest.paginate`` re-sends it as
``nextToken``, so loops are hand-rolled). The original query parameters are
re-sent on every page. A repeated token or hitting the page cap raises
:class:`InboundPaginationError` rather than returning a silently short list.

Persistence: each plan is fetched completely, then replaced in Supabase as one
transaction (:mod:`shared.inbound_store`). A plan whose fetch fails keeps its
last complete snapshot; the failure is returned on the result so the job can
surface it. Requires the "Amazon Fulfillment" role: a 403 (or throttling that
outlasts the transport's retries) propagates and fails the job.

Date scoping: plans *last updated on or after* ``start_date`` (UTC), listed
newest-updated first so paging stops at the first older plan.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterator

import requests

from shared import inbound_store
from shared.config import MARKETPLACE_TIMEZONES, get_marketplace_id
from shared.schedule_compute import marketplace_today
from shared.sp_api_rest import SPAPIRequestError, sp_api_request
from shared.throttle import is_throttled

logger = logging.getLogger(__name__)

_BASE = "/inbound/fba/2024-03-20/inboundPlans"

# listInboundPlans / getShipment / listShipmentItems: 2 req/s sustained.
_REQUEST_PACING_SECONDS = 0.5
_PLANS_PAGE_SIZE = 30      # listInboundPlans max
_ITEMS_PAGE_SIZE = 1000    # listInboundPlanItems / listShipmentItems max
_MAX_PAGES = 200

# The workflow calls fetch_api with Cloud Workflows' default http.post timeout
# (300s) — the function's own 540s limit is not what binds. Stop starting new
# plans after this many seconds and report the pull as incomplete; plans already
# stored are skipped on the re-run (see _RESUME_FRESHNESS).
_TIME_BUDGET_SECONDS = 240.0

# A plan whose stored snapshot has the same Amazon lastUpdatedAt and was fetched
# this recently is reused instead of re-fetched. This is what makes a pull cut
# short by the time budget (or a workflow retry) resumable at a plan boundary.
_RESUME_FRESHNESS = timedelta(hours=2)

SNAPSHOT_CURRENT = "current"
SNAPSHOT_STALE = "stale"


class InboundPaginationError(Exception):
    """A list could not be fully walked (repeated token or page cap reached)."""


@dataclass
class PlanFailure:
    inbound_plan_id: str
    error: str


@dataclass
class InboundPullResult:
    rows: list[dict[str, Any]] = field(default_factory=list)
    failures: list[PlanFailure] = field(default_factory=list)
    incomplete_reason: str | None = None
    plans_seen: int = 0
    plans_refreshed: int = 0

    @property
    def is_complete(self) -> bool:
        return not self.failures and self.incomplete_reason is None

    def problem_summary(self) -> str | None:
        """One line for the job's error field, or None when the pull was clean."""
        parts: list[str] = []
        if self.incomplete_reason:
            parts.append(self.incomplete_reason)
        if self.failures:
            ids = ", ".join(f.inbound_plan_id for f in self.failures[:5])
            more = f" (+{len(self.failures) - 5} more)" if len(self.failures) > 5 else ""
            parts.append(
                f"{len(self.failures)} plan(s) could not be refreshed and show their last "
                f"stored snapshot (or no rows): {ids}{more}. First error: {self.failures[0].error}"
            )
        return " | ".join(parts) or None


def fetch_inbound_expirations(
    client_id: str,
    marketplace: str,
    start_date: date,
    *,
    store: Any = inbound_store,
    today: date | None = None,
    now: datetime | None = None,
    time_budget_seconds: float = _TIME_BUDGET_SECONDS,
) -> InboundPullResult:
    """Sync plans updated on/after *start_date* into Supabase; return export rows."""
    marketplace_id = get_marketplace_id(marketplace)
    tz_name = MARKETPLACE_TIMEZONES[marketplace]
    today = today or marketplace_today(marketplace)
    deadline = time.monotonic() + time_budget_seconds
    result = InboundPullResult()

    try:
        for summary in _iter_plans(client_id, marketplace, start_date):
            marketplaces = summary.get("marketplaceIds")
            if marketplaces and marketplace_id not in marketplaces:
                continue
            plan_id = summary.get("inboundPlanId")
            if not plan_id:
                continue
            result.plans_seen += 1

            if time.monotonic() > deadline:
                result.incomplete_reason = (
                    f"Time budget of {int(time_budget_seconds)}s reached after "
                    f"{result.plans_refreshed} plan(s); re-run to continue (stored plans are "
                    f"reused) or use a later start date."
                )
                break

            now_ts = now or datetime.now(timezone.utc)
            reused = _try_reuse(store, client_id, marketplace, plan_id, summary, now_ts)
            if reused is not None:
                result.rows.extend(_export_rows(*reused, today, SNAPSHOT_CURRENT))
                continue

            try:
                snapshot = _fetch_plan_snapshot(client_id, marketplace, marketplace_id, summary, now_ts)
                if snapshot is None:  # detail shows another marketplace
                    result.plans_seen -= 1
                    continue
                outcome = store.replace_plan_snapshot(
                    client_id, marketplace, *snapshot,
                    marketplace_timezone=tz_name, fetched_at=now_ts,
                )
            except (SPAPIRequestError, requests.RequestException, InboundPaginationError,
                    ValueError, KeyError) as exc:
                if isinstance(exc, SPAPIRequestError) and (exc.status_code == 403 or is_throttled(exc)):
                    raise  # role / throttling problem: fail the job, don't blank every plan
                _record_failure(result, store, client_id, marketplace, plan_id, exc, today)
                continue
            except Exception as exc:  # DB write failure: keep the pull going, flag the plan
                _record_failure(result, store, client_id, marketplace, plan_id, exc, today)
                continue

            if outcome == inbound_store.SKIPPED_NEWER:
                logger.info("Inbound plan already stored newer; using stored copy",
                            extra={"client_id": client_id, "inbound_plan_id": plan_id})
                stored = store.load_plan_snapshot(client_id, marketplace, plan_id)
                if stored is not None:
                    result.rows.extend(_export_rows(*stored, today, SNAPSHOT_CURRENT))
            else:
                result.plans_refreshed += 1
                result.rows.extend(_export_rows(*snapshot, today, SNAPSHOT_CURRENT))
    except InboundPaginationError as exc:
        result.incomplete_reason = f"Plan list could not be fully read: {exc}"

    return result


# ---------------------------------------------------------------------------
# Plan listing and per-plan fetch
# ---------------------------------------------------------------------------

def _iter_plans(client_id: str, marketplace: str, start_date: date) -> Iterator[dict[str, Any]]:
    """Yield plan summaries updated on/after *start_date*, newest-updated first."""
    params = {"sortBy": "LAST_UPDATED_TIME", "sortOrder": "DESC"}
    for page in _iter_pages(client_id, marketplace, _BASE, params, _PLANS_PAGE_SIZE):
        for plan in page.get("inboundPlans") or []:
            updated = _parse_ts(plan.get("lastUpdatedAt"))
            if updated is not None and updated.date() < start_date:
                return  # sorted newest-first: everything after is older too
            yield plan


def _fetch_plan_snapshot(
    client_id: str, marketplace: str, marketplace_id: str,
    summary: dict[str, Any], fetched_at: datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Fetch one plan completely: ``(plan, shipments, items)``.

    Raises on any failed or truncated page so the caller never stores a
    partial plan. Returns None when the plan detail belongs to another marketplace.
    """
    plan_id = summary["inboundPlanId"]
    plan_path = f"{_BASE}/{plan_id}"

    status = summary.get("status")
    detail: dict[str, Any] = summary
    if status not in inbound_store.INACTIVE_PLAN_STATUSES:
        _pace()
        detail = sp_api_request(client_id, marketplace, "GET", plan_path)
        status = detail.get("status") or status
        marketplaces = detail.get("marketplaceIds") or summary.get("marketplaceIds") or []
        if marketplaces and marketplace_id not in marketplaces:
            return None

    plan = {
        "inbound_plan_id": plan_id,
        "name": detail.get("name") or summary.get("name"),
        "status": status,
        "created_at": detail.get("createdAt") or summary.get("createdAt"),
        "last_updated_at": detail.get("lastUpdatedAt") or summary.get("lastUpdatedAt"),
    }
    shipments: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []
    if status in inbound_store.INACTIVE_PLAN_STATUSES:
        return plan, shipments, items  # stale rows must stop alerting: store it empty

    shipment_refs = detail.get("shipments") or []
    for ref in shipment_refs:
        shipment_id = ref.get("shipmentId")
        if not shipment_id:
            raise ValueError(f"plan {plan_id}: shipment reference without shipmentId")
        _pace()
        shipment = sp_api_request(client_id, marketplace, "GET", f"{plan_path}/shipments/{shipment_id}")
        norm = _normalize_shipment(shipment, ref)
        shipments.append(norm)
        if norm["status"] in inbound_store.INACTIVE_SHIPMENT_STATUSES:
            continue
        for page in _iter_pages(client_id, marketplace, f"{plan_path}/shipments/{shipment_id}/items",
                                {}, _ITEMS_PAGE_SIZE):
            items.extend(_normalize_item(raw, shipment_id) for raw in page.get("items") or [])

    if not shipment_refs:
        for page in _iter_pages(client_id, marketplace, f"{plan_path}/items", {}, _ITEMS_PAGE_SIZE):
            items.extend(_normalize_item(raw, inbound_store.UNASSIGNED_SHIPMENT_ID)
                         for raw in page.get("items") or [])

    shipments.sort(key=lambda s: s["shipment_id"])
    items.sort(key=_item_sort_key)
    return plan, shipments, items


def _iter_pages(
    client_id: str, marketplace: str, path: str, params: dict[str, Any], page_size: int,
) -> Iterator[dict[str, Any]]:
    """Yield response pages, re-sending *params* with each ``paginationToken``."""
    seen: set[str] = set()
    token: str | None = None
    for _ in range(_MAX_PAGES):
        request_params = dict(params, pageSize=page_size)
        if token:
            request_params["paginationToken"] = token
        _pace()
        resp = sp_api_request(client_id, marketplace, "GET", path, params=request_params)
        yield resp

        token = (resp.get("pagination") or {}).get("nextToken")
        if not token:
            return
        if token in seen:
            raise InboundPaginationError(f"repeated pagination token on {path}")
        seen.add(token)
    raise InboundPaginationError(f"page limit ({_MAX_PAGES}) reached on {path}")


def _try_reuse(
    store: Any, client_id: str, marketplace: str, plan_id: str,
    summary: dict[str, Any], now: datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Stored snapshot for a plan that is unchanged and was fetched recently, else None."""
    updated = _parse_ts(summary.get("lastUpdatedAt"))
    if updated is None:
        return None
    try:
        state = store.get_plan_sync_state(client_id, marketplace, plan_id)
        if not state or state["fetched_at"] is None or state["plan_last_updated_at"] is None:
            return None
        if state["plan_last_updated_at"] != updated or now - state["fetched_at"] > _RESUME_FRESHNESS:
            return None
        return store.load_plan_snapshot(client_id, marketplace, plan_id)
    except Exception:  # an unreadable cache just means "fetch it again"
        logger.warning("Could not read stored inbound snapshot", exc_info=True,
                       extra={"client_id": client_id, "inbound_plan_id": plan_id})
        return None


def _record_failure(
    result: InboundPullResult, store: Any, client_id: str, marketplace: str,
    plan_id: str, exc: Exception, today: date,
) -> None:
    logger.warning(
        "Inbound plan refresh failed; keeping last stored snapshot",
        extra={"client_id": client_id, "inbound_plan_id": plan_id, "error": str(exc)[:200]},
    )
    result.failures.append(PlanFailure(plan_id, str(exc)[:300]))
    try:
        stored = store.load_plan_snapshot(client_id, marketplace, plan_id)
    except Exception:
        stored = None
    if stored is not None:
        result.rows.extend(_export_rows(*stored, today, SNAPSHOT_STALE))


# ---------------------------------------------------------------------------
# Normalisation and export rows
# ---------------------------------------------------------------------------

def _normalize_shipment(shipment: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    destination = shipment.get("destination") or {}
    tracking = shipment.get("trackingDetails") or {}
    spd_items = (tracking.get("spdTrackingDetail") or {}).get("spdTrackingItems") or []
    ltl = tracking.get("ltlTrackingDetail") or {}
    tracking_ids = ";".join(t["trackingId"] for t in spd_items if t.get("trackingId"))
    return {
        "shipment_id": shipment.get("shipmentId") or ref["shipmentId"],
        "shipment_confirmation_id": shipment.get("shipmentConfirmationId"),
        "name": shipment.get("name"),
        "status": shipment.get("status") or ref.get("status"),
        "destination_type": destination.get("destinationType"),
        "warehouse_id": destination.get("warehouseId"),
        "tracking_ids": tracking_ids or None,
        "bill_of_lading_number": ltl.get("billOfLadingNumber"),
        "freight_bill_number": ltl.get("freightBillNumber"),
    }


def _normalize_item(raw: dict[str, Any], shipment_id: str) -> dict[str, Any]:
    return {
        "shipment_id": shipment_id,
        "msku": raw.get("msku"),
        "asin": raw.get("asin"),
        "fnsku": raw.get("fnsku"),
        "quantity": raw.get("quantity"),
        "lot_code": raw.get("manufacturingLotCode") or None,
        "expiration": _parse_expiration(raw.get("expiration")),
    }


def _parse_expiration(value: Any) -> date | None:
    """``YYYY-MM-DD`` (or a datetime starting with it) -> date; blank -> None.

    An unparseable value raises instead of becoming "missing": the plan is then
    reported as failed and keeps its last good snapshot.
    """
    if value is None or value == "":
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError as exc:
        raise ValueError(f"unparseable expiration {value!r}") from exc


def _item_sort_key(item: dict[str, Any]) -> tuple:
    return (
        item["shipment_id"], item.get("msku") or "", item.get("lot_code") or "",
        item["expiration"] or date.min, item.get("fnsku") or "", item.get("asin") or "",
        item.get("quantity") or 0,
    )


def _export_rows(
    plan: dict[str, Any], shipments: list[dict[str, Any]], items: list[dict[str, Any]],
    today: date, snapshot: str,
) -> list[dict[str, Any]]:
    """One export row per item line. A voided/errored plan exports nothing."""
    if plan.get("status") in inbound_store.INACTIVE_PLAN_STATUSES:
        return []
    by_shipment = {s["shipment_id"]: s for s in shipments}
    rows: list[dict[str, Any]] = []
    for item in items:
        shipment = by_shipment.get(item["shipment_id"]) or {}
        expiration = item["expiration"]
        in_alert_scope = shipment.get("status") not in inbound_store.INACTIVE_SHIPMENT_STATUSES
        rows.append({
            "inbound_plan_id": plan["inbound_plan_id"],
            "plan_name": plan.get("name"),
            "plan_status": plan.get("status"),
            "plan_last_updated": plan.get("last_updated_at"),
            "shipment_id": item["shipment_id"] or None,
            "shipment_confirmation_id": shipment.get("shipment_confirmation_id"),
            "shipment_status": shipment.get("status"),
            "destination_type": shipment.get("destination_type"),
            "destination_fc": shipment.get("warehouse_id"),
            "tracking_ids": shipment.get("tracking_ids"),
            "bill_of_lading_number": shipment.get("bill_of_lading_number"),
            "freight_bill_number": shipment.get("freight_bill_number"),
            "item_source": "shipment" if item["shipment_id"] else "plan_unassigned",
            "msku": item.get("msku"),
            "asin": item.get("asin"),
            "fnsku": item.get("fnsku"),
            "quantity": item.get("quantity"),
            "lot_code": item.get("lot_code"),
            "expiration": expiration.isoformat() if expiration else None,
            "alert_state": inbound_store.classify_expiration(expiration, today) if in_alert_scope else None,
            "days_to_expiry": (expiration - today).days if expiration else None,
            "snapshot": snapshot,
        })
    return rows


def _pace() -> None:
    time.sleep(_REQUEST_PACING_SECONDS)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None
