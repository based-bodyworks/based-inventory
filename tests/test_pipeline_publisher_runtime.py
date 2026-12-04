from unittest.mock import Mock

import pytest

from based_inventory.pipeline.google_api import DYNAMIC_ID, ERP_ID, GoogleAPIError
from based_inventory.pipeline.merchant_publish import build_merchant_plan
from based_inventory.pipeline.publisher import MerchantPublisher
from based_inventory.pipeline.store import Store
from tests.test_merchant_publish import inputs


def test_lost_write_response_is_read_back_and_not_appended_twice():
    version, history, rolling, daily = inputs()
    planned = build_merchant_plan(
        version, history, rolling, daily, [["sku", "Product", 1]], "source", {}
    )
    api = Mock()
    store = Mock(spec=Store)
    stock_receipt = {"digest": "verified-stock-source", "provider_id": "stock-source"}
    receipts = {"inventory": stock_receipt}
    store.record_receipt.side_effect = (
        lambda version_id, destination, digest, provider_id: receipts.update(
            {destination: {"digest": digest, "provider_id": provider_id}}
        )
    )
    store.plan_once.return_value = planned | {
        "history_before": history,
        "rolling_before": rolling,
        "daily_before": daily,
    }
    publisher = MerchantPublisher(store, api, sleep=Mock())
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
                "history": planned["history_after"],
                "rolling": planned["rolling_after"],
                "daily": planned["daily_after"],
            },
        ]
    )
    publisher.verify_canonical = Mock()
    api.batch.side_effect = [GoogleAPIError("response lost"), None]
    publisher.publish(version, "source")
    assert api.batch.call_args_list[0].args[0] == DYNAMIC_ID
    assert api.batch.call_args_list[1].args[0] == ERP_ID
    assert api.batch.call_count == 2
    assert {c.args[1] for c in store.record_receipt.call_args_list} == {
        "history",
        "rolling",
        "erp",
        "canonical",
    }
    assert receipts["inventory"] is stock_receipt


def test_external_history_edit_blocks_stale_plan_before_any_write():
    version, history, rolling, daily = inputs()
    plan = build_merchant_plan(
        version, history, rolling, daily, [["sku", "Product", 1]], "source", {}
    )
    store = Mock(spec=Store)
    store.plan_once.return_value = plan | {
        "history_before": history,
        "rolling_before": rolling,
        "daily_before": daily,
    }
    api = Mock()
    publisher = MerchantPublisher(store, api)
    edited = [list(r) for r in history]
    edited[1][2] = 999
    publisher.collect = Mock(
        return_value={
            "history": edited,
            "rolling": rolling,
            "daily": daily,
            "map": [["sku", "Product", 1]],
            "notes": {},
        }
    )
    with pytest.raises(ValueError, match="changed outside"):
        publisher.publish(version, "source")
    api.batch.assert_not_called()


def test_saved_digital_marker_is_not_expected_in_canonical_physical_view():
    from dataclasses import replace

    from based_inventory.pipeline.merchant_publish import serial
    from based_inventory.pipeline.models import SalesRow

    version, *_ = inputs()
    version = replace(
        version,
        rows=(
            *version.rows,
            SalesRow("BASED-HOLIDAY-GIFT-DIGITAL", "Digital reveal", "Shopify", 44),
        ),
    )
    api = Mock()
    api.metadata.return_value = {
        "sheets": [
            {
                "properties": {
                    "sheetId": 2106291003,
                    "title": "Canonical Sales Raw",
                    "gridProperties": {"rowCount": 100},
                }
            }
        ]
    }
    api.values.side_effect = [
        [[serial(version.day)]],
        [[1, serial(version.day), "Product", 4, "sku", "Shopify"]],
    ]
    MerchantPublisher(Mock(spec=Store), api).verify_canonical(version)


def test_published_canonical_receipt_uses_physical_rows_and_preserves_stock_receipt():
    from dataclasses import replace

    from based_inventory.pipeline.models import SalesRow, canonical, digest

    version, history, rolling, daily = inputs()
    version = replace(
        version,
        rows=(
            *version.rows,
            SalesRow("BASED-HOLIDAY-GIFT-DIGITAL", "Digital reveal", "Shopify", 44),
        ),
    )
    plan = build_merchant_plan(
        version, history, rolling, daily, [["sku", "Product", 1]], "source", {}
    )
    store = Mock(spec=Store)
    store.plan_once.return_value = plan | {
        "history_before": history,
        "rolling_before": rolling,
        "daily_before": daily,
    }
    publisher = MerchantPublisher(store, Mock(), sleep=Mock())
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
    publisher.publish(version, "source")
    receipt = next(c for c in store.record_receipt.call_args_list if c.args[1] == "canonical")
    assert receipt.args[2] == digest(canonical([("sku", "Shopify", 4)]))
    assert not any(c.args[1] == "inventory" for c in store.record_receipt.call_args_list)
