from unittest.mock import Mock

import pytest

from based_inventory.pipeline.merchant_publish import build_merchant_plan
from based_inventory.pipeline.publisher import MerchantPublisher
from based_inventory.pipeline.store import Store
from tests.test_merchant_publish import inputs


def inventory_readback(status="Complete"):
    rolling = [[] for _ in range(7)] + [
        ["Product", "sku", 30, 30, 10, 70, 10, 46347, 46353, "Complete"]
    ]
    row = [None] * 36
    row[:5] = ["sku", "Product", "warehouse", 280, 140]
    row[8:16] = [70, 10, 14, 2, 4, 46347, 46353, status]
    if status.startswith("Inventory snapshot stale"):
        row[8:13] = ["n/a"] * 5
    rows = [[] for _ in range(7)] + [row]
    api = Mock()
    api.values.return_value = rows
    api.cells.return_value = {
        "sheets": [
            {
                "data": [
                    {
                        "startRow": 7,
                        "rowData": [
                            {
                                "values": [
                                    {"userEnteredValue": {"formulaValue": "=A1"}} for _ in range(8)
                                ]
                            }
                        ],
                    }
                ]
            }
        ]
    }
    return api, rows, rolling


@pytest.mark.parametrize("status", ["Complete", "Sales stale through 2026-11-27"])
def test_inventory_demand_matches_the_saved_window_even_for_an_older_day(status):
    api, _, rolling = inventory_readback(status)
    MerchantPublisher(Mock(), api).verify_inventory(rolling)


@pytest.mark.parametrize(
    "status",
    [
        "Sales stale through 2026-11-26",
        "Inventory snapshot stale; sales through 2026-11-27",
        "Sales window incomplete",
    ],
)
def test_inventory_staleness_cannot_hide_a_wrong_window_or_stale_stock(status):
    api, _, rolling = inventory_readback(status)
    with pytest.raises(ValueError):
        MerchantPublisher(Mock(), api).verify_inventory(rolling)


@pytest.mark.parametrize("column,value", [(8, 71), (10, 15), (13, 46346)])
def test_a_matching_historical_label_cannot_hide_wrong_demand_or_cover(column, value):
    api, rows, rolling = inventory_readback("Sales stale through 2026-11-27")
    rows[7][column] = value
    with pytest.raises(ValueError):
        MerchantPublisher(Mock(), api).verify_inventory(rolling)


@pytest.mark.parametrize("cell", [{}, {"effectiveValue": {"errorValue": {"type": "REF"}}}])
def test_a_historical_window_still_requires_working_inventory_formulas(cell):
    api, _, rolling = inventory_readback("Sales stale through 2026-11-27")
    api.cells.return_value["sheets"][0]["data"][0]["rowData"][0]["values"][0] = cell
    with pytest.raises(ValueError, match="formulas"):
        MerchantPublisher(Mock(), api).verify_inventory(rolling)


def test_warehouse_sales_publish_without_replacing_or_requiring_the_stock_capture():
    version, history, rolling, daily = inputs()
    plan = build_merchant_plan(
        version, history, rolling, daily, [["sku", "Product", 1]], "source", {}
    )
    api, _, _ = inventory_readback("Inventory snapshot stale; sales through 2026-11-27")
    store = Mock(spec=Store)
    store.plan_once.side_effect = lambda _version, _destination, candidate: candidate
    stock_receipt = {"digest": "original-stock-capture", "provider_id": "stock-source"}
    receipts = {"inventory": stock_receipt}
    store.record_receipt.side_effect = (
        lambda _version, destination, digest, provider_id: receipts.update(
            {destination: {"digest": digest, "provider_id": provider_id}}
        )
    )
    publisher = MerchantPublisher(store, api, sleep=lambda _: None)
    publisher.collect = Mock(
        side_effect=[
            {
                "history": history,
                "rolling": rolling,
                "daily": daily,
                "map": [["sku", "Product", 1]],
                "notes": {},
            },
            {
                "history": plan["history_after"],
                "rolling": plan["rolling_after"],
                "daily": plan["daily_after"],
            },
        ]
    )
    publisher.verify_canonical = Mock()
    result = publisher.publish(version, "source")
    assert result["daily_after"][1][1:5] == [0, 4, 0, 4]
    assert result["rolling_after"][7][5] == 22
    assert set(receipts) == {"history", "rolling", "erp", "canonical", "inventory"}
    assert receipts["inventory"] is stock_receipt
