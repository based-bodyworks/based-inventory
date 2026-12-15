"""Exercise the scheduled snapshot's dry-run output without any live services."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from based_inventory.jobs import weekly_snapshot as job
from based_inventory.shiphero import MERCHDROP_WAREHOUSE_ID, KitDefinition, WarehouseStock

HAIR = "BB-HRELXR-SINGLE"
POMADE = "POMADE1"
KIT = "TEST-KIT"


def item(sku, allocated=0, short=0, *, pending=None, status="pending"):
    return {
        "id": "line-" + sku,
        "sku": sku,
        "quantity_allocated": allocated,
        "quantity_pending_fulfillment": allocated + short if pending is None else pending,
        "backorder_quantity": short,
        "fulfillment_status": status,
    }


def order(*lines, **overrides):
    allocations = [
        {
            "sku": line["sku"],
            "quantity_allocated": line["quantity_allocated"],
            "line_item_id": line["id"],
            "is_kit_component": False,
        }
        for line in lines
        if line["quantity_allocated"]
    ]
    return {
        "id": "A",
        "shop_name": "BASED",
        "fulfillment_status": "Ship Today",
        "line_items": {"pageInfo": {"hasNextPage": False}, "edges": [{"node": x} for x in lines]},
        "allow_partial": False,
        "hold_until_date": None,
        "holds": dict.fromkeys(
            [
                "fraud_hold",
                "address_hold",
                "shipping_method_hold",
                "operator_hold",
                "payment_hold",
                "client_hold",
            ],
            False,
        ),
        "allocations": [
            {
                "warehouse_id": MERCHDROP_WAREHOUSE_ID,
                "ready_to_ship": False,
                "line_items": allocations,
            }
        ]
        if allocations
        else [],
        **overrides,
    }


@pytest.fixture
def snapshot(monkeypatch, capsys):
    def run(*orders, extra_stock=(), catalog_error=False):
        client = Mock()
        client.fetch_warehouse_stock.return_value = [
            WarehouseStock(HAIR, 93465, 82270, 0, 6186, 0, 0, "Hair Elixir", False),
            WarehouseStock(POMADE, 7387, 0, 0, 14594, 0, 0, "Pomade", False),
            *extra_stock,
        ]
        client.fetch_all_kits.return_value = [
            KitDefinition(KIT, "Hair Duo", ((HAIR, 1), (POMADE, 1)), True)
        ]
        if catalog_error:
            client.fetch_all_kits.side_effect = RuntimeError("incomplete")
        client.fetch_fba_inventory.side_effect = lambda sku: (
            [{"marketplace_id": job.US_MARKETPLACE_ID, "quantity": 5}] if sku == HAIR else []
        )
        client.fetch_warehouse_product_for_sku.return_value = None

        def feed(client, *, coverage):
            coverage.initial_count = coverage.observed_count = len(orders)
            for row in orders:
                if isinstance(row, Exception):
                    raise row
                yield row

        monkeypatch.setattr(job, "iter_backorder_orders", feed, raising=False)
        monkeypatch.setattr(
            job,
            "AUDIT_LAYOUT",
            [("Hair", ["Hair Elixir", "Pomade", "Conditioner", "Leave-In Conditioner"])],
        )
        monkeypatch.setattr(job, "ShipHeroClient", lambda **kwargs: client)
        monkeypatch.setattr(job, "resolve_access_token", lambda **kwargs: "unused")
        job._run(
            SimpleNamespace(
                shiphero_refresh_token=None,
                shiphero_access_token=None,
                shiphero_api_url="offline",
                slack_bot_token="offline",
                slack_channel="test",
                dry_run=True,
            )
        )
        blocks = json.loads(capsys.readouterr().out.split("blocks: ", 1)[1])
        return "\n".join(
            element["text"]
            for block in blocks
            for element in ([block["text"]] if "text" in block else block.get("elements", []))
        )

    return run


def test_order_lines_replace_the_warehouse_counter_in_the_slack_post(snapshot):
    text = snapshot(order(item(HAIR, allocated=2), item(POMADE, short=1)))
    hair = next(line for line in text.splitlines() if "Hair Elixir" in line)
    assert "🟢" in hair and "*82,270* available" in hair
    assert "*2* unfulfillable" in hair and "FBA: *5*" in hair
    assert "*1* backordered" in text
    assert "6,186" not in text and "14,594" not in text


def test_bundle_quantities_are_not_component_shortages(snapshot):
    text = snapshot(order(item(KIT, short=26, pending=2), item(HAIR, allocated=1)))
    assert "*Unclassified*" in text and "2 bundles" in text and "1 order" in text
    assert "Hair Duo" in text and "Check Pomade" in text
    assert "*26* backordered" not in text
    assert "*1* unfulfillable" in text


def test_snapshot_keeps_stock_on_incomplete_order_scan(snapshot):
    text = snapshot(order(item(HAIR, allocated=2), item(POMADE, short=1)), RuntimeError("timeout"))
    assert "82,270" in text and "Order breakdown unavailable" in text
    assert "6,186" not in text and "*Backordered*" not in text and "*Unfulfillable*" not in text


@pytest.mark.parametrize(
    "reason",
    [
        "partial",
        "hold",
        "held_until",
        "ready",
        "wrong_warehouse",
        "no_match",
        "kit_part",
        "incomplete",
    ],
)
def test_no_unverified_reservations_in_the_post(snapshot, reason):
    row = order(item(HAIR, allocated=2), item(POMADE, short=1))
    allocation = row["allocations"][0]
    if reason == "partial":
        row["allow_partial"] = True
    elif reason == "hold":
        row["holds"]["payment_hold"] = True
    elif reason == "held_until":
        row["hold_until_date"] = "2099-01-01T00:00:00"
    elif reason == "ready":
        allocation["ready_to_ship"] = True
    elif reason == "wrong_warehouse":
        allocation["warehouse_id"] = "other"
    elif reason == "no_match":
        allocation["line_items"][0]["line_item_id"] = "other"
    elif reason == "kit_part":
        allocation["line_items"][0]["is_kit_component"] = True
    else:
        allocation["line_items"][0]["quantity_allocated"] = 1
    text = snapshot(row)
    assert "*1* backordered" in text
    assert "*2* unfulfillable" not in text
    assert "Order breakdown unavailable" not in text


def test_counts_only_pending_units_on_open_lines_and_no_duplicate_kit(snapshot):
    text = snapshot(
        order(
            item(KIT, short=13, status="broken_in_sets"),
            item(HAIR, allocated=1),
            item(POMADE, short=2),
            item("EXTRA", short=2, status="canceled"),
        )
    )
    assert "No flagged bundles" in text and "*2* backordered" in text
    assert "*1* unfulfillable" in text and "Hair Duo" not in text


def test_ignores_completed_and_cancelled_lines_even_if_their_counter_is_positive(snapshot):
    text = snapshot(
        order(item(HAIR, allocated=1), item(POMADE, short=4, pending=0)),
        order(item(POMADE, short=2, status="canceled")),
        order(item(HAIR, short=3, status="fulfilled")),
        order(item(POMADE, short=5), fulfillment_status="canceled"),
    )
    assert text.count("*0 units*") == 2
    assert "6,186" not in text and "14,594" not in text


def test_separate_lines_for_the_same_sku_do_not_block_one_another(snapshot):
    text = snapshot(order(item(HAIR, allocated=3, short=2)))
    assert "*2* backordered" in text and "*3* unfulfillable" not in text
    text = snapshot(order(item(HAIR, allocated=3, short=2), item(POMADE, short=1)))
    assert "*2* backordered" in text and "*3* unfulfillable" in text
    assert "*3 units* marked short" in text


def test_ready_kit_is_flagged_as_ambiguous_but_does_not_block_the_other_product(snapshot):
    row = order(item(KIT, allocated=1, short=12, pending=1), item(HAIR, allocated=1))
    row["allocations"][0]["ready_to_ship"] = True
    text = snapshot(row)
    assert "*1 bundle*" in text and "ready to ship" in text
    assert "*12*" not in text and "*1* unfulfillable" not in text
    assert "Check Pomade" not in text


def test_multiple_unresolved_kits_per_order_only_count_the_order_once(snapshot):
    text = snapshot(
        order(
            item(KIT, short=26, pending=2), item(KIT, short=13, pending=1, status="broken_in_sets")
        ),
        order(item(HAIR, short=1)),
    )
    assert "*2 bundles* across *1 order* (50.0%" in text


def test_explains_which_bundles_need_review_without_guessing_a_shortage(snapshot):
    ready = order(item(KIT, short=12, allocated=1, pending=1))
    ready["allocations"][0]["ready_to_ship"] = True
    text = snapshot(
        ready,
        order(item(KIT, short=13, pending=2)),
        order(item(KIT, short=12, allocated=1, pending=1)),
    )
    assert "4 bundles" in text and "2 without a bundle reservation" in text
    assert (
        "1 marked ready to ship" in text
        and "1 with a reservation but no ready confirmation" in text
    )
    assert "Check Pomade (0 available) first" in text
    assert text.count("*0 units*") == 2


@pytest.mark.parametrize(("qty", "show_hint"), [(1, True), (100, True), (101, False)])
def test_low_stock_is_only_a_lead_for_investigating_a_set(snapshot, qty, show_hint):
    stock = [
        WarehouseStock("DUO", 0, 0, 0, 0, 0, 0, "Shower Duo", False),
        WarehouseStock("C", 200, qty, 0, 0, 0, 0, "Conditioner", False),
    ]
    text = snapshot(order(item("DUO", short=2, pending=1)), extra_stock=stock)
    assert (f"Check Conditioner ({qty} available)" in text) is show_hint
    if show_hint:
        assert "100 or fewer available" in text and "doesn't prove" in text
    assert "*0 units* marked short" in text


@pytest.mark.parametrize("bad", [None, -1, 2.0, True, 42])
def test_bad_item_counts_do_not_publish_as_backorders(snapshot, bad):
    line = item(POMADE, short=1)
    line["backorder_quantity"] = bad
    text = snapshot(order(line))
    assert "Order breakdown unavailable" in text
    assert "14,594" not in text


def test_failed_kit_lookup_keeps_stock_and_suppresses_order_counts(snapshot):
    text = snapshot(order(item(POMADE, short=1)), catalog_error=True)
    assert "82,270" in text and "Order breakdown unavailable" in text
    assert "*Backordered*" not in text


@pytest.mark.parametrize(("name", "flag"), [("Shower Duo", False), ("Warehouse set", True)])
def test_bundle_outside_the_kit_catalog_is_still_a_whole_set(snapshot, name, flag):
    row = WarehouseStock("OTHER", 1, 0, 0, 0, 0, 0, name, flag)
    text = snapshot(order(item("OTHER", short=2, pending=1)), extra_stock=[row])
    assert "1 bundle" in text and name in text and "*0 units* marked short" in text


def test_missing_product_does_not_borrow_another_variants_units(snapshot):
    leave_in = WarehouseStock("BB-LEAVEIN-ONE", 4, 0, 0, 5, 0, 0, "Leave-In Conditioner", False)
    text = snapshot(
        order(item("BB-LEAVEIN-ONE", short=2), item("OTHER", short=4)), extra_stock=[leave_in]
    )
    assert text.count("*2* backordered") == 1 and "❓ Conditioner" in text
    assert "*6 units* marked short" in text and "account for 4 backordered" in text


def test_missing_set_component_never_suggests_a_similarly_named_product(snapshot):
    stock = [
        WarehouseStock("DUO", 0, 0, 0, 0, 0, 0, "Shower Duo", False),
        WarehouseStock("BB-LEAVEIN-ONE", 4, 0, 0, 5, 0, 0, "Leave-In Conditioner", False),
    ]
    text = snapshot(order(item("DUO", short=1)), extra_stock=stock)
    assert "Shower Duo" in text and "Check Leave-In Conditioner" not in text


def test_digital_gift_does_not_block_a_physical_product(snapshot):
    text = snapshot(
        order(
            item("BASED-HOLIDAY-GIFT-DIGITAL", short=2),
            item(HAIR, allocated=3),
            shop_name="basedbodyworks.myshopify.com",
        )
    )
    assert text.count("*0 units*") == 2


def test_counts_only_the_blocked_part_of_a_reservation_after_a_hold_expires(snapshot):
    row = order(
        item(HAIR, allocated=3), item(POMADE, short=1), hold_until_date="2000-01-01T00:00:00Z"
    )
    blocked = row["allocations"][0]
    line = blocked["line_items"][0]
    line["quantity_allocated"] = 2
    row["allocations"].append(
        dict(blocked, ready_to_ship=True, line_items=[dict(line, quantity_allocated=1)])
    )
    assert "*2* unfulfillable" in snapshot(row)
