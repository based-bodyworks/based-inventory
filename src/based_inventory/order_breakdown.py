"""Count open products by the evidence on each order, independent of warehouse counters."""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from based_inventory.physical_scope import is_nonphysical_sale
from based_inventory.shiphero import MERCHDROP_WAREHOUSE_ID

_CLOSED = {"canceled", "cancelled", "fulfilled", "broken_in_sets"}
_HOLDS = (
    "fraud_hold",
    "address_hold",
    "shipping_method_hold",
    "operator_hold",
    "payment_hold",
    "client_hold",
)


@dataclass
class OrderBreakdown:
    backordered: Counter[str] = field(default_factory=Counter)
    unfulfillable: Counter[str] = field(default_factory=Counter)
    bundles: Counter[str] = field(default_factory=Counter)
    ready_bundles: Counter[str] = field(default_factory=Counter)
    unreserved_bundles: int = 0
    bundle_orders: int = 0
    checked: int = 0
    queue_changed: bool = False


def _count(value: Any) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("Invalid ShipHero line quantity")
    return value


def _closed(row: dict[str, Any]) -> bool:
    status = row["fulfillment_status"]
    if not isinstance(status, str) or not status.strip():
        raise ValueError("Invalid ShipHero fulfillment status")
    return status.strip().lower() in _CLOSED


def _reservations(order: dict[str, Any], *, ready: bool) -> Counter[tuple[str, str]]:
    """Match stock to a specific order line and shipment at Merchdrop."""
    result: Counter[tuple[str, str]] = Counter()
    for allocation in order["allocations"]:
        if (
            allocation["warehouse_id"] != MERCHDROP_WAREHOUSE_ID
            or allocation["ready_to_ship"] is not ready
        ):
            continue
        for line in allocation["line_items"]:
            if line["is_kit_component"] is False:
                result[line["line_item_id"], line["sku"]] += _count(line["quantity_allocated"])
    return result


def _must_wait_for_stock(order: dict[str, Any]) -> bool:
    holds = order["holds"]
    until = order["hold_until_date"]
    if until:
        until = datetime.fromisoformat(until.replace("Z", "+00:00"))
        utc = timezone.utc  # noqa: UP017
        if (until if until.tzinfo else until.replace(tzinfo=utc)) > datetime.now(utc):
            return False
    return (
        order["allow_partial"] is False
        and isinstance(holds, dict)
        and all(holds.get(flag) is False for flag in _HOLDS)
    )


def classify_orders(orders: Iterable[dict[str, Any]], kit_skus: set[str]) -> OrderBreakdown:
    result = OrderBreakdown()
    for order in orders:
        result.checked += 1
        if _closed(order):
            continue
        shopify = order["shop_name"] == "basedbodyworks.myshopify.com"
        short_skus = set()
        reserved = []
        has_bundle = False
        for edge in order["line_items"]["edges"]:
            line = edge["node"]
            if _closed(line):
                continue
            pending = _count(line["quantity_pending_fulfillment"])
            if not pending:
                continue
            sku = line["sku"]
            if not isinstance(sku, str) or not sku.strip():
                raise ValueError("Missing order SKU")
            if shopify and is_nonphysical_sale(sku, "Shopify"):
                continue
            short = _count(line["backorder_quantity"])
            allocated = _count(line["quantity_allocated"])
            if sku in kit_skus:
                # One pending kit may report 13 backorders. That number is
                # neither a quantity of kits nor proof that every item is short.
                if short:
                    has_bundle = True
                    result.bundles[sku] += pending
                    if not allocated:
                        result.unreserved_bundles += pending
                        short_skus.add(sku)
                    else:
                        # A kit can carry a backorder flag even when reserved.
                        ready = _reservations(order, ready=True)[line["id"], sku]
                        if 0 < ready <= allocated <= pending:
                            result.ready_bundles[sku] += ready
                continue
            if short + allocated != pending:
                raise ValueError("Inconsistent ShipHero single-item quantities")
            if short:
                result.backordered[sku] += short
                short_skus.add(sku)
            if allocated:
                reserved.append((line["id"], sku, allocated))
        result.bundle_orders += int(has_bundle)
        if short_skus and reserved and _must_wait_for_stock(order):
            blocked = _reservations(order, ready=False)
            ready = _reservations(order, ready=True)
            for line_id, sku, units in reserved:
                waiting = blocked[line_id, sku]
                if waiting and waiting + ready[line_id, sku] == units and short_skus - {sku}:
                    result.unfulfillable[sku] += waiting
    return result
