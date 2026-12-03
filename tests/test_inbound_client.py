"""Tests for shared.inbound_client / shared.inbound_store — FBA Inbound
v2024-03-20 shipment-level expiration sync."""

from __future__ import annotations

import os
import sys
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "functions"))

os.environ.setdefault("GCP_PROJECT", "test-project")
os.environ.setdefault("ENVIRONMENT", "staging")

from shared import inbound_client, inbound_store  # noqa: E402
from shared.sp_api_rest import SPAPIRequestError  # noqa: E402

_US = "ATVPDKIKX0DER"
TODAY = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
START = date(2026, 11, 1)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _plan(plan_id, updated="2026-11-10T00:00:00Z", *, status="ACTIVE", marketplaces=_US, **extra):
    p = {"inboundPlanId": plan_id, "name": f"Plan {plan_id}", "status": status,
         "lastUpdatedAt": updated, "createdAt": "2026-11-01T00:00:00Z"}
    if marketplaces is not None:
        p["marketplaceIds"] = [marketplaces] if isinstance(marketplaces, str) else marketplaces
    p.update(extra)
    return p


def _detail(plan_id, shipment_ids=(), **kw):
    d = _plan(plan_id, **kw)
    d["shipments"] = [{"shipmentId": s, "status": "WORKING"} for s in shipment_ids]
    return d


def _shipment(shipment_id, fba, **kw):
    s = {"shipmentId": shipment_id, "shipmentConfirmationId": fba, "status": "WORKING",
         "name": f"name-{shipment_id}",
         "destination": {"destinationType": "AMAZON_WAREHOUSE", "warehouseId": "PHX7"},
         "trackingDetails": {"spdTrackingDetail": {"spdTrackingItems": [{"trackingId": f"1Z{shipment_id}"}]}}}
    s.update(kw)
    return s


def _item(msku, qty=10, expiration="2027-06-01", lot="LOT1"):
    it = {"msku": msku, "asin": "B0" + msku, "fnsku": "X0" + msku, "quantity": qty}
    if lot:
        it["manufacturingLotCode"] = lot
    if expiration:
        it["expiration"] = expiration
    return it


class FakeStore:
    """In-memory twin of shared.inbound_store with the same newer-wins guard."""

    def __init__(self):
        self.plans = {}      # (client, mkt, plan_id) -> dict
        self.shipments = {}  # same key -> list
        self.items = {}      # same key -> list
        self.replace_calls = 0
        self.fail_replace_for: set[str] = set()

    def get_plan_sync_state(self, client_id, marketplace, plan_id):
        p = self.plans.get((client_id, marketplace, plan_id))
        return None if p is None else {"plan_last_updated_at": p["updated"], "fetched_at": p["fetched_at"]}

    def replace_plan_snapshot(self, client_id, marketplace, plan, shipments, items, *,
                              marketplace_timezone, fetched_at):
        key = (client_id, marketplace, plan["inbound_plan_id"])
        if plan["inbound_plan_id"] in self.fail_replace_for:
            raise RuntimeError("db down")
        updated = inbound_client._parse_ts(plan.get("last_updated_at"))
        cur = self.plans.get(key)
        if cur and ((cur["updated"] and updated and cur["updated"] > updated)
                    or cur["fetched_at"] > fetched_at):
            return inbound_store.SKIPPED_NEWER
        self.replace_calls += 1
        self.plans[key] = {"plan": dict(plan), "updated": updated, "fetched_at": fetched_at,
                           "tz": marketplace_timezone}
        self.shipments[key] = [dict(s) for s in shipments]
        self.items[key] = [dict(i) for i in items]
        return inbound_store.REPLACED

    def load_plan_snapshot(self, client_id, marketplace, plan_id):
        key = (client_id, marketplace, plan_id)
        if key not in self.plans:
            return None
        return dict(self.plans[key]["plan"]), list(self.shipments[key]), list(self.items[key])

    def snapshot_of(self, client_id, marketplace, plan_id):
        key = (client_id, marketplace, plan_id)
        return self.shipments.get(key), self.items.get(key)


class Router:
    """sp_api_request stand-in. Routes are keyed by the path after /inboundPlans."""

    def __init__(self, routes):
        self.routes = {k: (list(v) if isinstance(v, list) else v) for k, v in routes.items()}
        self.calls: list[tuple[str, dict]] = []

    def __call__(self, client_id, marketplace, method, path, **kwargs):
        suffix = path.split("/inboundPlans", 1)[1]
        params = dict(kwargs.get("params") or {})
        self.calls.append((suffix, params))
        result = self.routes[suffix]
        if isinstance(result, list):
            result = result.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def paths(self):
        return [c[0] for c in self.calls]


def _run(routes, *, store=None, client="c", marketplace="US", start=START, **kw):
    store = store if store is not None else FakeStore()
    router = Router(routes)
    with patch.object(inbound_client, "sp_api_request", side_effect=router), \
         patch.object(inbound_client.time, "sleep"):
        result = inbound_client.fetch_inbound_expirations(
            client, marketplace, start, store=store, today=TODAY, now=NOW, **kw)
    return result, store, router


def _split_plan_routes():
    """One plan split into two shipments carrying the SAME SKU with different dates."""
    return {
        "": {"inboundPlans": [_plan("P1")]},
        "/P1": _detail("P1", ["S1", "S2"]),
        "/P1/shipments/S1": _shipment("S1", "FBA111AAAA"),
        "/P1/shipments/S2": _shipment("S2", "FBA222BBBB"),
        "/P1/shipments/S1/items": {"items": [_item("A", 6, "2027-03-01", "L1")]},
        "/P1/shipments/S2/items": {"items": [_item("A", 4, "2027-09-01", "L2")]},
    }


# ---------------------------------------------------------------------------
# Shipment-level attribution
# ---------------------------------------------------------------------------

class TestShipmentAttribution:
    def test_split_plan_same_sku_keeps_per_shipment_quantity_lot_and_date(self):
        result, _, router = _run(_split_plan_routes())

        rows = sorted(result.rows, key=lambda r: r["shipment_id"])
        assert [(r["shipment_id"], r["shipment_confirmation_id"], r["quantity"],
                 r["lot_code"], r["expiration"]) for r in rows] == [
            ("S1", "FBA111AAAA", 6, "L1", "2027-03-01"),
            ("S2", "FBA222BBBB", 4, "L2", "2027-09-01"),
        ]
        assert all(r["item_source"] == "shipment" and r["destination_fc"] == "PHX7" for r in rows)
        assert rows[0]["tracking_ids"] == "1ZS1"
        assert result.is_complete
        # shipments are authoritative: plan-level items are NOT read (no double count)
        assert "/P1/items" not in router.paths()

    def test_plan_without_shipments_exports_unassigned_plan_items(self):
        routes = {
            "": {"inboundPlans": [_plan("P1")]},
            "/P1": _detail("P1"),
            "/P1/items": {"items": [_item("A", 7, "2027-03-01"), _item("B", 3, None)]},
        }
        result, store, _ = _run(routes)

        assert [(r["msku"], r["item_source"], r["shipment_id"], r["shipment_confirmation_id"])
                for r in result.rows] == [("A", "plan_unassigned", None, None),
                                          ("B", "plan_unassigned", None, None)]
        _, items = store.snapshot_of("c", "US", "P1")
        assert {i["shipment_id"] for i in items} == {inbound_store.UNASSIGNED_SHIPMENT_ID}

    def test_missing_expiration_is_kept_and_flagged_missing(self):
        routes = _split_plan_routes()
        routes["/P1/shipments/S2/items"] = {"items": [_item("A", 4, None)]}
        result, _, _ = _run(routes)

        row = next(r for r in result.rows if r["shipment_id"] == "S2")
        assert row["expiration"] is None and row["alert_state"] == "missing"

    def test_export_keeps_far_future_rows_without_an_alert_state(self):
        result, _, _ = _run(_split_plan_routes())
        # 2027-03-01 is ~89 days after 2026-12-03 -> expiring_soon; 2027-09-01 is far out
        by_ship = {r["shipment_id"]: r["alert_state"] for r in result.rows}
        assert by_ship == {"S1": "expiring_soon", "S2": None}

    def test_cancelled_shipment_items_are_not_read_or_alerted(self):
        routes = _split_plan_routes()
        routes["/P1/shipments/S2"] = _shipment("S2", "FBA222BBBB", status="CANCELLED")
        result, _, router = _run(routes)

        assert [r["shipment_id"] for r in result.rows] == ["S1"]
        assert "/P1/shipments/S2/items" not in router.paths()

    def test_paginated_shipment_items_follow_tokens_and_resend_params(self):
        routes = _split_plan_routes()
        routes["/P1/shipments/S1/items"] = [
            {"items": [_item("A", 1, "2027-03-01")], "pagination": {"nextToken": "t2"}},
            {"items": [_item("B", 2, "2027-03-02")]},
        ]
        result, _, router = _run(routes)

        assert sorted(r["msku"] for r in result.rows if r["shipment_id"] == "S1") == ["A", "B"]
        pages = [p for path, p in router.calls if path == "/P1/shipments/S1/items"]
        assert pages[0].get("paginationToken") is None and pages[1]["paginationToken"] == "t2"
        assert pages[1]["pageSize"] == pages[0]["pageSize"]


# ---------------------------------------------------------------------------
# Plan listing: pagination, window, marketplace
# ---------------------------------------------------------------------------

class TestPlanListing:
    def test_plan_list_preserves_sort_params_across_pages(self):
        routes = {
            "": [{"inboundPlans": [_plan("P1")], "pagination": {"nextToken": "pp2"}},
                 {"inboundPlans": [_plan("P2", "2026-11-09T00:00:00Z")]}],
            "/P1": _detail("P1"), "/P1/items": {"items": [_item("A")]},
            "/P2": _detail("P2"), "/P2/items": {"items": [_item("B")]},
        }
        result, _, router = _run(routes)

        assert sorted(r["inbound_plan_id"] for r in result.rows) == ["P1", "P2"]
        listing = [p for path, p in router.calls if path == ""]
        assert listing[1]["paginationToken"] == "pp2"
        for p in listing:
            assert p["sortBy"] == "LAST_UPDATED_TIME" and p["sortOrder"] == "DESC"

    def test_stops_at_first_plan_older_than_start_date(self):
        routes = {
            "": {"inboundPlans": [_plan("NEW"), _plan("OLD", "2026-10-01T00:00:00Z")],
                 "pagination": {"nextToken": "never"}},
            "/NEW": _detail("NEW"), "/NEW/items": {"items": [_item("A")]},
        }
        result, _, router = _run(routes)

        assert [r["inbound_plan_id"] for r in result.rows] == ["NEW"]
        assert not any("/OLD" in p for p in router.paths())
        assert router.paths().count("") == 1

    def test_repeated_pagination_token_marks_pull_incomplete(self):
        routes = {
            "": [{"inboundPlans": [_plan("P1")], "pagination": {"nextToken": "same"}},
                 {"inboundPlans": [_plan("P2")], "pagination": {"nextToken": "same"}}],
            "/P1": _detail("P1"), "/P1/items": {"items": [_item("A")]},
            "/P2": _detail("P2"), "/P2/items": {"items": [_item("B")]},
        }
        result, _, _ = _run(routes)

        assert not result.is_complete and "repeated pagination token" in result.incomplete_reason
        assert "Plan list could not be fully read" in result.problem_summary()

    def test_page_cap_marks_pull_incomplete(self):
        calls = {"n": 0}

        def _side(client_id, marketplace, method, path, **kwargs):
            if path.endswith("/inboundPlans"):
                calls["n"] += 1
                return {"inboundPlans": [], "pagination": {"nextToken": f"t{calls['n']}"}}
            raise AssertionError(path)

        with patch.object(inbound_client, "sp_api_request", side_effect=_side), \
             patch.object(inbound_client.time, "sleep"), \
             patch.object(inbound_client, "_MAX_PAGES", 3):
            result = inbound_client.fetch_inbound_expirations(
                "c", "US", START, store=FakeStore(), today=TODAY, now=NOW)

        assert not result.is_complete and "page limit (3)" in result.incomplete_reason

    def test_other_marketplace_plans_are_skipped_using_summary_marketplace_ids(self):
        routes = {
            "": {"inboundPlans": [_plan("CA", marketplaces="A2EUQ1WTGCTBG2"), _plan("OK")]},
            "/OK": _detail("OK"), "/OK/items": {"items": [_item("A")]},
        }
        result, _, router = _run(routes)

        assert [r["inbound_plan_id"] for r in result.rows] == ["OK"]
        assert "/CA" not in router.paths()

    def test_summary_without_marketplace_ids_is_checked_on_plan_detail(self):
        routes = {
            "": {"inboundPlans": [_plan("NOSUM", marketplaces=None), _plan("NOSUM2", marketplaces=None)]},
            "/NOSUM": _detail("NOSUM", marketplaces="A2EUQ1WTGCTBG2"),
            "/NOSUM2": _detail("NOSUM2"),
            "/NOSUM2/items": {"items": [_item("A")]},
        }
        # NOSUM2's detail carries the US id; NOSUM's detail says Canada.
        result, _, _ = _run(routes)

        assert [r["inbound_plan_id"] for r in result.rows] == ["NOSUM2"]


# ---------------------------------------------------------------------------
# Atomic refresh, retries, stale data
# ---------------------------------------------------------------------------

class TestSnapshots:
    def test_failed_second_page_keeps_last_complete_snapshot_and_flags_job(self):
        store = FakeStore()
        good = _split_plan_routes()
        first, _, _ = _run(good, store=store)
        before = store.snapshot_of("c", "US", "P1")

        bad = _split_plan_routes()
        bad["/P1/shipments/S1/items"] = [
            {"items": [_item("A", 99, "2030-01-01")], "pagination": {"nextToken": "t2"}},
            SPAPIRequestError(500, "boom"),
        ]
        later = NOW + timedelta(hours=3)   # past the reuse window, so the plan is re-fetched
        router = Router(bad)
        with patch.object(inbound_client, "sp_api_request", side_effect=router), \
             patch.object(inbound_client.time, "sleep"):
            result = inbound_client.fetch_inbound_expirations(
                "c", "US", START, store=store, today=TODAY, now=later)

        assert store.snapshot_of("c", "US", "P1") == before          # untouched
        assert [f.inbound_plan_id for f in result.failures] == ["P1"]
        assert "could not be refreshed" in result.problem_summary()
        assert {r["snapshot"] for r in result.rows} == {"stale"}    # last good rows, labelled
        assert len(result.rows) == len(first.rows)

    def test_one_failing_plan_does_not_abort_the_others(self):
        routes = {
            "": {"inboundPlans": [_plan("BAD"), _plan("GOOD", "2026-11-09T00:00:00Z")]},
            "/BAD": SPAPIRequestError(404, "Not Found"),
            "/GOOD": _detail("GOOD"), "/GOOD/items": {"items": [_item("A")]},
        }
        result, _, _ = _run(routes)

        assert [r["inbound_plan_id"] for r in result.rows] == ["GOOD"]
        assert [f.inbound_plan_id for f in result.failures] == ["BAD"]

    def test_db_write_failure_is_reported_not_swallowed(self):
        store = FakeStore()
        store.fail_replace_for.add("P1")
        result, _, _ = _run(_split_plan_routes(), store=store)

        assert [f.inbound_plan_id for f in result.failures] == ["P1"]
        assert "db down" in result.failures[0].error

    def test_retry_replays_identically(self):
        store = FakeStore()
        first, _, _ = _run(_split_plan_routes(), store=store)
        snap1 = store.snapshot_of("c", "US", "P1")
        # same fetch time again (a workflow retry): identical rows, no duplicates
        second, _, _ = _run(_split_plan_routes(), store=store)

        assert store.snapshot_of("c", "US", "P1") == snap1
        assert second.rows == first.rows
        assert len(snap1[1]) == 2

    def test_removed_item_disappears_from_the_stored_snapshot(self):
        store = FakeStore()
        _run(_split_plan_routes(), store=store)
        assert len(store.snapshot_of("c", "US", "P1")[1]) == 2

        shrunk = _split_plan_routes()
        shrunk["/P1/shipments/S2/items"] = {"items": []}
        shrunk[""] = {"inboundPlans": [_plan("P1", "2026-11-11T00:00:00Z")]}
        shrunk["/P1"] = _detail("P1", ["S1", "S2"], updated="2026-11-11T00:00:00Z")
        router = Router(shrunk)
        with patch.object(inbound_client, "sp_api_request", side_effect=router), \
             patch.object(inbound_client.time, "sleep"):
            result = inbound_client.fetch_inbound_expirations(
                "c", "US", START, store=store, today=TODAY, now=NOW + timedelta(hours=3))

        _, items = store.snapshot_of("c", "US", "P1")
        assert [i["shipment_id"] for i in items] == ["S1"]
        assert [r["shipment_id"] for r in result.rows] == ["S1"]

    def test_voided_plan_is_cleared_and_exports_nothing(self):
        store = FakeStore()
        _run(_split_plan_routes(), store=store)

        routes = {"": {"inboundPlans": [_plan("P1", "2026-11-12T00:00:00Z", status="VOIDED")]}}
        router = Router(routes)
        with patch.object(inbound_client, "sp_api_request", side_effect=router), \
             patch.object(inbound_client.time, "sleep"):
            result = inbound_client.fetch_inbound_expirations(
                "c", "US", START, store=store, today=TODAY, now=NOW + timedelta(hours=3))

        shipments, items = store.snapshot_of("c", "US", "P1")
        assert shipments == [] and items == []
        assert store.plans[("c", "US", "P1")]["plan"]["status"] == "VOIDED"
        assert result.rows == [] and router.paths() == [""]  # no detail calls for a voided plan

    def test_older_overlapping_pull_cannot_overwrite_newer_data(self):
        store = FakeStore()
        newer_routes = _split_plan_routes()
        newer_routes["/P1/shipments/S1/items"] = {"items": [_item("A", 6, "2027-12-31", "NEWER")]}
        newer = Router(newer_routes)
        with patch.object(inbound_client, "sp_api_request", side_effect=newer), \
             patch.object(inbound_client.time, "sleep"):
            inbound_client.fetch_inbound_expirations(
                "c", "US", START, store=store, today=TODAY, now=NOW + timedelta(minutes=10))

        older, _, _ = _run(_split_plan_routes(), store=store)   # fetched_at = NOW (earlier)

        _, items = store.snapshot_of("c", "US", "P1")
        assert {i["lot_code"] for i in items} == {"NEWER", "L2"}
        assert {r["lot_code"] for r in older.rows} == {"NEWER", "L2"}  # export uses the stored copy

    def test_clients_and_marketplaces_are_isolated(self):
        store = FakeStore()
        _run(_split_plan_routes(), store=store, client="acme", marketplace="US")
        other = _split_plan_routes()
        other["/P1/shipments/S1/items"] = {"items": [_item("Z", 1, "2027-01-01")]}
        _run(other, store=store, client="globex", marketplace="US")

        a = store.snapshot_of("acme", "US", "P1")[1]
        g = store.snapshot_of("globex", "US", "P1")[1]
        assert {i["msku"] for i in a} == {"A"} and {i["msku"] for i in g} == {"Z", "A"}
        assert store.snapshot_of("acme", "CA", "P1") == (None, None)

    def test_incremental_run_leaves_plans_outside_the_window_alone(self):
        store = FakeStore()
        _run(_split_plan_routes(), store=store)
        before = store.snapshot_of("c", "US", "P1")

        routes = {"": {"inboundPlans": [_plan("P9", "2026-12-01T00:00:00Z")]},
                  "/P9": _detail("P9"), "/P9/items": {"items": [_item("N")]}}
        _run(routes, store=store, start=date(2026, 12, 1))

        assert store.snapshot_of("c", "US", "P1") == before
        assert store.snapshot_of("c", "US", "P9")[1][0]["msku"] == "N"

    def test_unchanged_recent_plan_is_reused_without_api_calls(self):
        store = FakeStore()
        _run(_split_plan_routes(), store=store)

        routes = {"": {"inboundPlans": [_plan("P1")]}}
        router = Router(routes)
        with patch.object(inbound_client, "sp_api_request", side_effect=router), \
             patch.object(inbound_client.time, "sleep"):
            result = inbound_client.fetch_inbound_expirations(
                "c", "US", START, store=store, today=TODAY, now=NOW + timedelta(minutes=30))

        assert router.paths() == [""] and len(result.rows) == 2 and result.is_complete

    def test_time_budget_stops_at_a_plan_boundary_and_reports_incomplete(self):
        routes = {
            "": {"inboundPlans": [_plan("P1"), _plan("P2", "2026-11-09T00:00:00Z")]},
            "/P1": _detail("P1"), "/P1/items": {"items": [_item("A")]},
        }
        result, store, router = _run(routes, time_budget_seconds=-1)

        assert result.rows == [] and "Time budget" in result.incomplete_reason
        assert store.plans == {} and "/P1" not in router.paths()


# ---------------------------------------------------------------------------
# Errors that must fail the job
# ---------------------------------------------------------------------------

class TestHardFailures:
    def test_plan_list_failure_propagates(self):
        with patch.object(inbound_client, "sp_api_request",
                          side_effect=SPAPIRequestError(500, "down")), \
             patch.object(inbound_client.time, "sleep"):
            with pytest.raises(SPAPIRequestError):
                inbound_client.fetch_inbound_expirations("c", "US", START, store=FakeStore(),
                                                         today=TODAY, now=NOW)

    def test_403_on_plan_detail_fails_the_job_instead_of_blanking_every_plan(self):
        routes = {"": {"inboundPlans": [_plan("P1"), _plan("P2")]},
                  "/P1": SPAPIRequestError(403, "Forbidden")}
        with pytest.raises(SPAPIRequestError) as exc:
            _run(routes)
        assert exc.value.status_code == 403

    def test_unparseable_expiration_fails_that_plan_instead_of_reading_as_missing(self):
        routes = _split_plan_routes()
        routes["/P1/shipments/S1/items"] = {"items": [_item("A", 1, "soon")]}
        result, store, _ = _run(routes)

        assert [f.inbound_plan_id for f in result.failures] == ["P1"]
        assert "unparseable expiration" in result.failures[0].error
        assert store.plans == {}


# ---------------------------------------------------------------------------
# Alert boundaries (Python twin of the inbound_expiration_alerts CASE)
# ---------------------------------------------------------------------------

class TestAlertBoundaries:
    @pytest.mark.parametrize("delta,expected", [
        (None, "missing"),
        (-1, "expired"),          # yesterday
        (0, "expiring_soon"),     # today
        (90, "expiring_soon"),    # day 90, inclusive
        (91, None),               # day 91: not an alert
    ])
    def test_boundaries(self, delta, expected):
        exp = None if delta is None else TODAY + timedelta(days=delta)
        assert inbound_store.classify_expiration(exp, TODAY) == expected

    def test_sql_view_uses_the_same_rules(self):
        """Guard against the view drifting from the documented table."""
        sql = open(os.path.join(os.path.dirname(__file__), "..", "infra", "supabase", "schema.sql"),
                   encoding="utf-8").read()
        view = sql[sql.index("CREATE OR REPLACE VIEW inbound_expiration_alerts"):]
        view = view[:view.index(";")]
        assert "WHEN i.expiration IS NULL THEN 'missing'" in view
        assert "WHEN i.expiration < d.today THEN 'expired'" in view
        assert "i.expiration <= d.today + 90" in view
        assert "now() AT TIME ZONE p.marketplace_timezone" in view
        assert "security_invoker = true" in view
        assert inbound_store.EXPIRING_SOON_DAYS == 90


# ---------------------------------------------------------------------------
# Store SQL path (fake cursor — no live database in unit tests)
# ---------------------------------------------------------------------------

class _Cur:
    def __init__(self, returning=(1,)):
        self.sql: list[str] = []
        self.returning = returning
        self.fail_on: str | None = None

    def execute(self, query, params=None):
        text = " ".join(str(query).split())
        if self.fail_on and self.fail_on in text:
            raise RuntimeError("insert failed")
        self.sql.append(text)

    def fetchone(self):
        return self.returning

    def close(self):
        pass


def _store_call(cur):
    conn = MagicMock()
    conn.cursor.return_value = cur
    plan = {"inbound_plan_id": "P1", "name": "n", "status": "ACTIVE",
            "created_at": "2026-11-01T00:00:00Z", "last_updated_at": "2026-11-10T00:00:00Z"}
    shipments = [{"shipment_id": "S1"}]
    items = [{"shipment_id": "S1", "msku": "A", "expiration": date(2027, 1, 1)}]
    with patch.object(inbound_store, "_conn", return_value=conn), \
         patch("psycopg2.extras.execute_values") as ev:
        try:
            out = inbound_store.replace_plan_snapshot(
                "c", "US", plan, shipments, items,
                marketplace_timezone="America/Los_Angeles", fetched_at=NOW)
        finally:
            inserts = ev.call_count
    return out, inserts


class TestStoreTransaction:
    def test_replace_is_one_transaction_that_deletes_then_inserts(self):
        cur = _Cur()
        out, inserts = _store_call(cur)

        assert out == inbound_store.REPLACED and inserts == 2
        kinds = [s.split(" ")[0] for s in cur.sql]
        assert kinds == ["BEGIN", "INSERT", "DELETE", "DELETE", "COMMIT"]
        assert "plan_last_updated_at <= EXCLUDED.plan_last_updated_at" in cur.sql[1]
        assert "fetched_at <= EXCLUDED.fetched_at" in cur.sql[1]

    def test_older_pull_is_rolled_back_without_touching_children(self):
        cur = _Cur(returning=None)
        out, inserts = _store_call(cur)

        assert out == inbound_store.SKIPPED_NEWER and inserts == 0
        assert [s.split(" ")[0] for s in cur.sql] == ["BEGIN", "INSERT", "ROLLBACK"]

    def test_failure_mid_replace_rolls_back(self):
        cur = _Cur()
        cur.fail_on = "DELETE FROM inbound_plan_shipments"
        with pytest.raises(RuntimeError):
            _store_call(cur)
        assert cur.sql[-1] == "ROLLBACK" and "COMMIT" not in cur.sql
