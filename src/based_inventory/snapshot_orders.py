"""Read the live ShipHero backorder queue for the recurring inventory snapshot."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from based_inventory.shiphero import MERCHDROP_WAREHOUSE_ID, ShipHeroClient

logger = logging.getLogger(__name__)
_SALES_SHOPS = {"BASED", "basedbodyworks.myshopify.com", "Based Bodyworks Amazon"}
_MAX_HEADER_PAGES = 320
_BATCH_SIZE = 100
_HEADERS = """
query($after:String) {
  orders(has_backorder:true) {
    data(first:500, after:$after) {
      total_count
      pageInfo { hasNextPage endCursor }
      edges { node { id shop_name } }
    }
  }
}
"""
# ShipHero reserves credits for every nested slot. 100 x 18 fits under
# the account cap. Re-read a larger cart on its own to avoid joining
# pages of line items fetched at different stages of allocation.
_DETAILS = """
query($ids:[String!], $wh:String!) {
  orders(ids:$ids, warehouse_id:$wh) {
    data(first:100) {
      pageInfo { hasNextPage }
      edges { node {
        id shop_name fulfillment_status allow_partial hold_until_date
        holds { fraud_hold address_hold shipping_method_hold operator_hold payment_hold client_hold }
        allocations {
          warehouse_id ready_to_ship
          line_items { sku line_item_id quantity_allocated is_kit_component }
        }
        line_items(first:18) {
          pageInfo { hasNextPage endCursor }
          edges { node {
            id sku quantity_allocated backorder_quantity fulfillment_status quantity_pending_fulfillment
          } }
        }
      } }
    }
  }
}
"""
_LARGE_ORDER = _DETAILS.replace("first:100", "first:1").replace("first:18", "first:300")


@dataclass
class ScanCoverage:
    """All shops before filtering. The queue can change as orders ship."""

    initial_count: int = 0
    observed_count: int = 0


def _nodes(connection: dict[str, Any]) -> list[dict[str, Any]]:
    edges = connection["edges"]
    if not isinstance(edges, list) or type(connection["pageInfo"]["hasNextPage"]) is not bool:
        raise RuntimeError("Malformed ShipHero order page")
    nodes = [edge["node"] for edge in edges]
    seen = set()
    for node in nodes:
        key = node["id"]
        if not isinstance(key, str) or not key.strip() or key in seen:
            raise RuntimeError("Missing or repeated ShipHero ID within a page")
        seen.add(key)
    return nodes


def _candidates(client: ShipHeroClient, coverage: ScanCoverage) -> dict[str, str]:
    # Restricting the entire search by warehouse times out on large queues.
    # Collect IDs across all statuses, then apply Merchdrop to each batch.
    shops: dict[str, str] = {}
    cursors: set[str] = set()
    cursor = None
    for page in range(_MAX_HEADER_PAGES):
        query = _HEADERS if not page else _HEADERS.replace("total_count", "")
        response = client._execute(query, {"after": cursor}, retries=5)
        data = response["data"]["orders"]["data"]
        if not page:
            total = data["total_count"]
            if type(total) is not int or total < 0:
                raise RuntimeError("Invalid ShipHero backorder count")
            coverage.initial_count = total
            cutoff = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")  # noqa: UP017
        previous = len(shops)
        for node in _nodes(data):
            shop = node["shop_name"]
            if not isinstance(shop, str) or not shop.strip():
                raise RuntimeError("Missing ShipHero sales channel")
            # Adjacent cursor pages can overlap as the queue changes.
            if shops.setdefault(node["id"], shop) != shop:
                raise RuntimeError("ShipHero order changed sales channels")
        info = data["pageInfo"]
        if len(shops) == previous and (page or info["hasNextPage"]):
            raise RuntimeError("ShipHero backorder page added no orders")
        if not info["hasNextPage"]:
            if not page and len(shops) != coverage.initial_count:
                raise RuntimeError("Incomplete ShipHero backorder page")
            break
        cursor = info["endCursor"]
        if not isinstance(cursor, str) or not cursor.strip() or cursor in cursors:
            raise RuntimeError("Missing or repeated ShipHero backorder cursor")
        cursors.add(cursor)
    else:
        raise RuntimeError("ShipHero backorder search exceeded its page budget")

    coverage.observed_count = len(shops)
    logger.info("Backorder queue: initial=%d observed=%d", coverage.initial_count, len(shops))
    # Check every deficit against the changing queue. Exclude new arrivals
    # from the recheck. This is a coverage guard, not an atomic snapshot.
    if coverage.initial_count > len(shops):
        response = client._execute(
            """query($until:ISODateTime!) {
              orders(has_backorder:true,created_to:$until) { data(first:1) { total_count } }
            }""",
            {"until": cutoff},
            retries=5,
        )
        current = response["data"]["orders"]["data"]["total_count"]
        if type(current) is not int or not 0 <= current <= len(shops):
            raise RuntimeError("ShipHero backorder count exceeds verified coverage")
    for shop, count in Counter(shops.values()).items():
        if shop not in _SALES_SHOPS:
            logger.warning("Excluded %d orders from ShipHero channel %r", count, shop)
    return {key: shop for key, shop in shops.items() if shop in _SALES_SHOPS}


def _batch(
    client: ShipHeroClient, shops: dict[str, str], ids: list[str], *, large: bool = False
) -> list[dict[str, Any]]:
    query = _LARGE_ORDER if large else _DETAILS
    response = client._execute(query, {"ids": ids, "wh": MERCHDROP_WAREHOUSE_ID}, retries=5)
    data = response["data"]["orders"]["data"]
    orders = _nodes(data)
    if data["pageInfo"]["hasNextPage"] or {o["id"] for o in orders} != set(ids):
        raise RuntimeError("Incomplete Merchdrop backorder batch")
    for order in orders:
        if order["shop_name"] != shops[order["id"]]:
            raise RuntimeError("ShipHero order changed sales channels")
        items = order["line_items"]
        if not _nodes(items) or (large and items["pageInfo"]["hasNextPage"]):
            raise RuntimeError("Incomplete ShipHero order lines")
    return orders


def iter_backorder_orders(
    client: ShipHeroClient, *, coverage: ScanCoverage | None = None
) -> Iterator[dict[str, Any]]:
    """Yield one current record per flagged sales order. Discard totals on any error."""
    started = time.monotonic()
    try:
        shops = _candidates(client, coverage if coverage is not None else ScanCoverage())
        ids = list(shops)
        for start in range(0, len(ids), _BATCH_SIZE):
            for order in _batch(client, shops, ids[start : start + _BATCH_SIZE]):
                if order["line_items"]["pageInfo"]["hasNextPage"]:
                    order = _batch(client, shops, [order["id"]], large=True)[0]
                yield order
    except (TypeError, KeyError) as exc:
        raise RuntimeError("Malformed ShipHero backorder response") from exc
    logger.info("Read %d Merchdrop orders in %.1fs", len(ids), time.monotonic() - started)
