from datetime import UTC, date, datetime, timedelta

import pytest

from based_inventory.pipeline.cloud_helpers.amazon_inventory_plan import build_plan
from based_inventory.pipeline.target_refresh import asset

METRIC = "amazonsp_order_items.raw.quantity_ordered"
DUSK_TITLE = (
    "BASED Body Lotion with Ceramides - Dusk Scent (13.5 Fl Oz, Pack of 1) | "
    "Men\u2019s Hydrating Moisturizer - Fast Absorbing Non Greasy Formula - Softens Dry Skin - "
    "Formulated & Filled in USA"
)


def inputs(now, start="2026-11-24", end="2026-11-30"):
    snapshot = {
        "connector_key": "amazon-selling-partner",
        "operation": "inventory",
        "datasource_id": "223f61d4-92f0-408a-9c2b-c3b42a8e53c8",
        "account_label": "Synthetic test account",
        "fetched_at": now.isoformat(),
        "row_count": 1,
        "truncated": False,
        "rows": [
            {
                "marketplace_id": "ATVPDKIKX0DER",
                "sku": "BB-BDYLTN-SINGLE-DUSK-FBA",
                "asin": "B0HGNWB32R",
                "product_name": DUSK_TITLE,
                "condition": "NewItem",
                "fulfillable": 0,
                "inbound_working": 5400,
                "inbound_shipped": 0,
                "inbound_receiving": 0,
                "reserved": 0,
                "unfulfillable": 0,
                "total": 5400,
            }
        ],
    }
    sales = {
        "query_timezone": "UTC",
        "marketplace": "ATVPDKIKX0DER",
        "sales_channel": "Amazon.com",
        "fulfillment_channel": "AFN",
        "status_excluded": "Canceled",
        "metric": METRIC,
        "date_from": start,
        "date_to": end,
        "truncated": False,
        "row_limit_reached": False,
        "rows": [
            {
                "date": (date.fromisoformat(start) + timedelta(days=n)).isoformat(),
                "sku": "BB-BDYLTN-SINGLE-DUSK-FBA",
                METRIC: 1,
            }
            for n in range(7)
        ],
    }
    annotations = {
        "B0HGNWB32R": {
            "label": "Body Lotion Dusk",
            "kind": "single",
            "provider_product_title": DUSK_TITLE,
        }
    }
    return snapshot, sales, annotations


def test_verified_dusk_listing_is_counted_as_its_own_single_item():
    now = datetime(2026, 12, 1, 20, 38, tzinfo=UTC)
    snapshot, sales, _ = inputs(now)
    plan = build_plan(
        snapshot,
        sales,
        asset("amazon_listing_annotations.json"),
        "2026-11-24",
        "2026-11-30",
        now=now,
    )
    item = plan["zero_ready_recent_singles"][0]
    assert item["label"] == "Body Lotion Dusk"
    assert item["units7"] == 7
    assert item["inbound"] == 5400
    assert plan["expected_readback"][0][1] == "BB-BDYLTN-SINGLE-DUSK-FBA"


@pytest.mark.parametrize(
    "now,start,end",
    [
        (datetime(2026, 12, 2, 1, tzinfo=UTC), "2026-11-24", "2026-11-30"),
        (datetime(2026, 7, 2, 1, tzinfo=UTC), "2026-06-24", "2026-06-30"),
        (datetime(2026, 12, 2, 1, tzinfo=UTC), "2026-11-25", "2026-12-01"),
    ],
)
def test_latest_utc_or_saved_pacific_reporting_day_has_a_complete_sales_window(now, start, end):
    snapshot, sales, annotations = inputs(now, start, end)
    plan = build_plan(snapshot, sales, annotations, start, end, now=now)
    assert plan["zero_ready_recent_singles"][0]["units7"] == 7


@pytest.mark.parametrize(
    "now,start,end",
    [
        (datetime(2026, 12, 2, 1, tzinfo=UTC), "2026-11-23", "2026-11-29"),
        (datetime(2026, 12, 2, 9, tzinfo=UTC), "2026-11-24", "2026-11-30"),
        (datetime(2026, 12, 2, 1, tzinfo=UTC), "2026-11-26", "2026-12-02"),
        (datetime(2026, 12, 2, 1, tzinfo=UTC), "2026-11-27", "2026-12-03"),
    ],
)
def test_older_or_incomplete_reporting_windows_still_fail(now, start, end):
    snapshot, sales, annotations = inputs(now, start, end)
    with pytest.raises(ValueError, match="latest"):
        build_plan(snapshot, sales, annotations, start, end, now=now)


def test_pacific_reporting_window_still_requires_fresh_inventory():
    now = datetime(2026, 12, 2, 1, tzinfo=UTC)
    snapshot, sales, annotations = inputs(now)
    snapshot["fetched_at"] = "2026-12-02T00:29:00Z"
    with pytest.raises(ValueError, match="stale"):
        build_plan(snapshot, sales, annotations, "2026-11-24", "2026-11-30", now=now)
