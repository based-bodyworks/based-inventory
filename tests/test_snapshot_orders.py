"""Check the ShipHero order feed used only by the inventory snapshot."""

from unittest.mock import Mock

import pytest

from based_inventory.shiphero import MERCHDROP_WAREHOUSE_ID, ShipHeroClient
from based_inventory.snapshot_orders import ScanCoverage, iter_backorder_orders


def _header(order_id, shop="BASED"):
    return {"id": order_id, "shop_name": shop}


def _connection(nodes, *, more=False, cursor=None):
    return {
        "pageInfo": {"hasNextPage": more, "endCursor": cursor},
        "edges": [{"node": node} for node in nodes],
    }


def _orders(*nodes, count=None, **pagination):
    data = _connection(nodes, **pagination)
    if count is not None:
        data["total_count"] = count
    return {"data": {"orders": {"data": data}}}


def _order(order_id, shop="BASED", lines=1, more=False):
    return {
        **_header(order_id, shop),
        "fulfillment_status": "Ship Today",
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
        "allocations": [],
        "line_items": _connection(
            [
                {
                    "id": f"line-{order_id}-{i}",
                    "sku": "POMADE1",
                    "quantity_allocated": 0,
                    "backorder_quantity": 1,
                    "fulfillment_status": "pending",
                    "quantity_pending_fulfillment": 1,
                }
                for i in range(lines)
            ],
            more=more,
        ),
    }


def _client(*pages):
    client = ShipHeroClient(token="offline", min_credits_floor=2450)
    client._execute = Mock(side_effect=pages)
    return client


def test_reads_each_flagged_sales_order_once_including_custom_status(caplog):
    shopify = "basedbodyworks.myshopify.com"
    amazon = "Based Bodyworks Amazon"
    orders = [_order("A"), _order("B", shopify), _order("C", amazon)]
    client = _client(
        _orders(_header("A"), _header("B", shopify), count=5, more=True, cursor="next"),
        _orders(
            _header("B", shopify),
            _header("C", amazon),
            _header("D", "Manual Order"),
            _header("E", "other"),
        ),
        _orders(*orders),
    )
    assert list(iter_backorder_orders(client)) == orders
    first, second, batch = client._execute.call_args_list
    query = "".join(first.args[0].split())
    assert "orders(has_backorder:true)" in query
    assert first.args[1] == {"after": None}
    assert second.args[1] == {"after": "next"}
    assert batch.args[1] == {"ids": ["A", "B", "C"], "wh": MERCHDROP_WAREHOUSE_ID}
    assert "warehouse_id:$wh" in "".join(batch.args[0].split())
    assert "Manual Order" in caplog.text and "other" in caplog.text


def test_moving_queue_reports_initial_and_observed_before_shop_filter():
    coverage = ScanCoverage()
    client = _client(
        _orders(_header("A"), count=4, more=True, cursor="second"),
        _orders(_header("B", "Manual Order"), _header("C")),
        _orders(count=3),
        _orders(_order("C"), _order("A")),
    )
    assert {o["id"] for o in iter_backorder_orders(client, coverage=coverage)} == {"A", "C"}
    assert coverage == ScanCoverage(initial_count=4, observed_count=3)
    assert "created_to:$until" in client._execute.call_args_list[2].args[0]


def test_empty_queue_skips_detail_requests():
    client = _client(_orders(count=0))
    assert list(iter_backorder_orders(client)) == []
    client._execute.assert_called_once()


def test_limits_query_cost_and_replaces_partial_cart_with_full_read():
    ids = [str(n) for n in range(101)]
    client = _client(
        _orders(*map(_header, ids), count=len(ids)),
        _orders(*map(_order, ids[:100])),
        _orders(_order("100", lines=18, more=True)),
        _orders(_order("100", lines=19)),
    )
    rows = list(iter_backorder_orders(client))
    assert [o["id"] for o in rows] == ids
    assert len(rows[-1]["line_items"]["edges"]) == 19
    _, first, last, larger = client._execute.call_args_list
    assert first.args[1]["ids"] == ids[:100]
    assert last.args[1]["ids"] == larger.args[1]["ids"] == ["100"]
    assert "line_items(first:18)" in first.args[0]
    assert "line_items(first:300)" in larger.args[0]
    assert "data(first:1)" in larger.args[0]


@pytest.mark.parametrize(
    "pages",
    [
        [_orders(count=True)],
        [_orders(_header("A"), count=2)],
        [_orders(_header(""), count=1)],
        [_orders(_header("A", ""), count=1)],
        [_orders(_header("A"), _header("A"), count=2)],
        [_orders(count=2, more=True, cursor="unused")],
        [_orders(_header("A"), count=2, more=True)],
        [_orders(_header("A"), count=1, more="no")],
        [_orders(_header("A"), count=2, more=True, cursor="a"), _orders(_header("A"))],
        [
            _orders(_header("A"), count=3, more=True, cursor="a"),
            _orders(_header("B"), more=True, cursor="b"),
            _orders(_header("C"), more=True, cursor="a"),
        ],
        [
            _orders(_header("A"), count=2, more=True, cursor="a"),
            _orders(_header("A", "Manual Order"), _header("B")),
        ],
        [_orders(_header("A"), count=1), _orders()],
        [_orders(_header("A"), count=1), _orders(_order("B"))],
        [_orders(_header("A"), count=1), _orders(_order("A"), more=True)],
        [_orders(_header("A"), count=1), _orders(_order("A", "Manual Order"))],
        [_orders(_header("A"), count=1), _orders(_order("A"), _order("A"))],
        [_orders(_header("A"), count=1), _orders(_order("A", lines=0))],
        [
            _orders(_header("A"), count=1),
            _orders(_order("A", more=True)),
            _orders(_order("A", more=True)),
        ],
        [
            _orders(_header("A"), count=1),
            _orders(_order("A", more=True)),
            _orders(_order("B")),
        ],
        [_orders(_header("A"), count=1), {"data": None}],
        [_orders(_header("A"), count=1), RuntimeError("network")],
    ],
)
def test_incomplete_or_unverifiable_scan_raises(pages):
    with pytest.raises(RuntimeError):
        list(iter_backorder_orders(_client(*pages)))


def test_duplicate_line_is_not_counted_twice():
    order = _order("A", lines=2)
    lines = order["line_items"]["edges"]
    lines[1]["node"]["id"] = lines[0]["node"]["id"]
    with pytest.raises(RuntimeError, match="repeated"):
        list(iter_backorder_orders(_client(_orders(_header("A"), count=1), _orders(order))))


@pytest.mark.parametrize("current", [None, -1, True, 3, 502])
def test_rejects_unexplained_missing_header_page(current):
    client = _client(
        _orders(_header("A"), count=3, more=True, cursor="second"),
        _orders(_header("B")),
        _orders(count=current),
    )
    with pytest.raises(RuntimeError):
        list(iter_backorder_orders(client))


def test_accepts_large_drop_after_verifying_queue_shrank():
    client = _client(
        _orders(_header("A"), count=502, more=True, cursor="second"),
        _orders(_header("B")),
        _orders(count=2),
        _orders(_order("A"), _order("B")),
    )
    assert len(list(iter_backorder_orders(client))) == 2
    assert "total_count" in client._execute.call_args_list[2].args[0]


def test_rejects_unbounded_cursor_scan(monkeypatch):
    monkeypatch.setattr("based_inventory.snapshot_orders._MAX_HEADER_PAGES", 1)
    client = _client(_orders(_header("A"), count=2, more=True, cursor="next"))
    with pytest.raises(RuntimeError, match="page budget"):
        list(iter_backorder_orders(client))
    client._execute.assert_called_once()
