#!/usr/bin/env python3
"""Daily sales-velocity table from ShipHero -> CSV (+ XLSX).

WHAT THIS PRODUCES
------------------
Daily units sold per single-SKU over the last N days (default 90), broken out
PER SALES CHANNEL, 0-filled for SKU-days with no sales.

- XLSX: an ABOUT sheet plus one tab per channel -- "DAILY VELOCITY - TIKTOK",
  "DAILY VELOCITY - SHOPIFY", "DAILY VELOCITY - AMAZON (FBM)" -- each Date, SKU,
  QTY SOLD[, SKU CODE]. All tabs share the same SKU rows so they line up.
  Plus a "BUNDLE SALES" tab: each bundle/multipack AS-SOLD (un-exploded), per
  channel, for visibility -- those units are ALREADY inside the channel tabs.
- CSV: long format Date, SKU, Channel, QTY SOLD[, SKU CODE] -- one file holding
  every channel (sum across channels = blended demand). A sibling .bundles.csv
  carries the as-sold bundle rows (Date, Bundle, Channel, QTY SOLD[, SKU CODE]).

Amazon is FBM-only: ShipHero sees merchant-fulfilled Amazon orders (shipped from
Merchdrop), NOT Amazon FBA (ships from Amazon's warehouses, never hits this
account), so the Amazon tab undercounts any FBA-fulfilled SKU.

`SKU` is the ShipHero product display name (e.g. "Texture Powder"); the
trailing `SKU CODE` column carries the raw ShipHero SKU so display-name
collisions stay disambiguated (drop it with --no-sku-code). Rows are sorted by
Date ascending, then SKU, then code.

DEFINITION OF "SOLD" (the DEFAULT, recommended path)
----------------------------------------------------
QTY SOLD = units **ORDERED** per day (demand), read from the ShipHero
`orders` endpoint by order_date, with kit/bundle demand resolved to
component SKUs (via inventory.aggregate_orders_demand). ShipHero order
line_items contain BOTH the kit SKU and its components pre-exploded as
separate lines; the aggregator counts the pre-listed component lines and
treats the kit line as a marker, only exploding the kit definition when
the components are NOT pre-listed. This is one efficient pass over orders
and reflects true demand even during out-of-stock periods.

Caveat: bundle explosion applies CURRENT kit recipes to historical orders,
so it is slightly off if a kit's components changed inside the window.
(The alternative "units shipped" path via inventory_changes is exact but
per-SKU and far slower; this script intentionally uses the demand path.)

SCOPE
-----
Rows = single/component SKUs that actually SOLD in the window (default; pass
--all-active-skus to instead 0-fill every active non-kit SKU). Kits/bundles get
NO row of their own in the channel tabs; their sales roll INTO the component
SKUs. The separate BUNDLE SALES tab / .bundles.csv shows them as-sold (never
add it on top of the channel tabs -- that double-counts). Warehouse = Merchdrop.

Only real sales channels are counted (shop_name allowlist: BASED / Shopify /
Amazon). Internal "Manual Order" records -- ShipHero's label for manually
created orders and kit-build / component adjustments -- are excluded, because
they are not customer demand (a single Manual Order of 300k packaging units for
a Curl Mousse build was inflating a sample day by 300k). Every excluded channel
is reported in the run summary and the README so nothing is dropped silently;
override the allowlist with --include-shop / --include-all-shops.

REUSE
-----
Auth, the credit-aware client, cursor-paged orders and line items, the
kit/registry builder and the bundle-explosion aggregator all come from the
existing based_inventory package. The only new logic here is bucketing by
day and emitting the dense 0-filled grid (both unit-tested).

RUNTIME / RESUMABILITY
----------------------
A 90-day pull is a long batch (ShipHero's ~60 credits/sec refill paces the
orders calls; expect well over an hour). Progress is checkpointed to disk
per day, so a throttle or crash never loses completed days -- just re-run
the same command and it resumes from the first un-fetched day. A day fetched
before it ends in UTC appears in that run's output but is not checkpointed;
running the same window later fetches that day again.

USAGE
-----
    cd ~/tools/based-inventory
    .venv/bin/python scripts/daily_sales_velocity.py            # last 90 days
    .venv/bin/python scripts/daily_sales_velocity.py --days 7   # quick smoke
    .venv/bin/python scripts/daily_sales_velocity.py --start-date 2025-12-03 --end-date 2026-06-03  # ~6 months
    .venv/bin/python scripts/daily_sales_velocity.py --fresh    # ignore checkpoint

Reads SHIPHERO_REFRESH_TOKEN (preferred) / SHIPHERO_ACCESS_TOKEN from .env.
The refresh token is never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import signal
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from dotenv import load_dotenv  # noqa: E402

from based_inventory.inventory import aggregate_orders_demand  # noqa: E402
from based_inventory.registry import BundleRegistry, build_registry  # noqa: E402
from based_inventory.shiphero import (  # noqa: E402
    MERCHDROP_WAREHOUSE_ID,
    OrdersCountChangedError,
    OrdersPaginationUnstableError,
    ShipHeroClient,
    WarehouseStock,
)
from based_inventory.shiphero_auth import resolve_access_token  # noqa: E402

logger = logging.getLogger("daily_sales_velocity")

DATA_DIR = ROOT / "data"
COMPONENTS_PATH = DATA_DIR / "set-components.json"
DEFAULT_OUTPUT_DIR = DATA_DIR / "sales-velocity"

# Leave headroom for other ShipHero consumers, but lower than the alert
# job's 3400 floor: a long backfill should drain a little deeper so the
# refill wait between calls stays closer to the cost of a single call.
DEFAULT_CREDITS_FLOOR = 2000

# Let the client derive a bounded page budget from the source order count,
# so low-credit and short pages cannot impose an artificial daily order cap.
DEFAULT_MAX_PAGES_PER_DAY = None

DEFINITION = "ordered"  # see module docstring; "shipped" is the unused alternative

# The real DTC/retail sales channels (ShipHero shop_name values). Orders on any
# OTHER channel -- e.g. "Manual Order", ShipHero's label for manually-created
# orders and kit-build / component adjustments -- are NOT customer demand and
# are excluded by default. (A single "Manual Order" of 300k packaging units for
# a Curl Mousse build was inflating one sample day by 300k.) This is a strict
# allowlist: a NEW sales channel is dropped until added here, so every excluded
# channel is logged loudly per the run summary. Override with --include-shop.
DEFAULT_SALES_CHANNELS = (
    "BASED",  # TikTok Shop
    "basedbodyworks.myshopify.com",  # Shopify
    "Based Bodyworks Amazon",  # Amazon
)

# Friendly tab/CSV labels per shop_name, and the order channel tabs appear in.
# Amazon is "(FBM)" because ShipHero only sees merchant-fulfilled Amazon orders
# (shipped from Merchdrop); Amazon FBA ships from Amazon's own warehouses and
# never flows through this account, so the Amazon figures undercount FBA SKUs.
AMAZON_SHOP = "Based Bodyworks Amazon"
CHANNEL_LABELS = {
    AMAZON_SHOP: "AMAZON (FBM)",
    "basedbodyworks.myshopify.com": "SHOPIFY",
    "BASED": "TIKTOK",
}
CHANNEL_ORDER = (
    "Based Bodyworks Amazon",
    "basedbodyworks.myshopify.com",
    "BASED",
)

# Rebuild cached days whenever extraction or physical-demand rules change.
# Schema 7 includes nested-kit handling and the missing-recipe guard.
CHECKPOINT_SCHEMA = 7


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()  # noqa: UP017 - Render uses Python 3.10


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested in tests/test_daily_sales_velocity.py)
# ---------------------------------------------------------------------------
def date_range(start: date, end: date) -> list[date]:
    """Inclusive list of dates from start to end."""
    if end < start:
        return []
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def resolve_start_date(end_date: date, days: int, start_date_str: str | None = None) -> date:
    """Window start: explicit --start-date if given, else end_date - (days-1)."""
    if start_date_str:
        return datetime.strptime(start_date_str, "%Y-%m-%d").date()
    return end_date - timedelta(days=days - 1)


def day_bounds(day_str: str) -> tuple[str, str]:
    """('YYYY-MM-DDT00:00:00', next-day 'YYYY-MM-DDT00:00:00') for a day string."""
    d = datetime.strptime(day_str, "%Y-%m-%d")
    start = d.strftime("%Y-%m-%dT00:00:00")
    end = (d + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00")
    return start, end


def select_sales_orders(
    orders: list[dict], include_shops: set[str] | None
) -> tuple[list[dict], dict[str, int]]:
    """Split orders into (kept sales orders, excluded-shop_name -> order count).

    include_shops is the allowlist of real sales-channel shop_name values; when
    None, no channel filter is applied (every order is kept). Orders whose
    shop_name is not in the allowlist are dropped and counted by shop_name so
    the run can report exactly what it excluded (a new sales channel must not be
    silently lost).
    """
    if include_shops is None:
        return list(orders), {}
    kept: list[dict] = []
    excluded: dict[str, int] = {}
    for o in orders:
        shop = o.get("shop_name") or "(none)"
        if shop in include_shops:
            kept.append(o)
        else:
            excluded[shop] = excluded.get(shop, 0) + 1
    return kept, excluded


def units_ordered_for_day(
    orders: list[dict],
    registry: BundleRegistry,
    day_str: str,
    known_kit_skus: set[str] | None = None,
) -> dict[str, int]:
    """Exploded component-SKU -> units ordered, for orders whose order_date is day_str.

    Filters to the target day by order_date[:10] (idempotent regardless of
    whether ShipHero's order_date_to bound is inclusive, so an order landing
    on a midnight boundary is attributed to exactly one day). Kit/bundle
    demand is resolved to component SKUs by aggregate_orders_demand (pre-
    exploded component lines counted once; kit line as marker).

    Channel filtering is applied UPSTREAM (see select_sales_orders); this
    function assumes `orders` is already restricted to real sales channels.
    """
    day_orders = [o for o in orders if (o.get("order_date") or "")[:10] == day_str]
    # Preserve the captured raw orders. Only remove this verified nonphysical
    # Shopify marker from the physical-demand view, never customer freebies.
    from based_inventory.physical_scope import is_nonphysical_sale

    day_orders = [
        {
            **order,
            "line_items": {
                **(order.get("line_items") or {}),
                "edges": [
                    edge
                    for edge in (order.get("line_items") or {}).get("edges", [])
                    if not is_nonphysical_sale((edge.get("node") or {}).get("sku"), "Shopify")
                ],
            },
        }
        if order.get("shop_name") == "basedbodyworks.myshopify.com"
        else order
        for order in day_orders
    ]
    demand = aggregate_orders_demand(day_orders, registry, known_kit_skus=known_kit_skus)
    return {sku: sample.units for sku, sample in demand.items() if sample.units}


def units_ordered_by_channel(
    orders: list[dict],
    registry: BundleRegistry,
    day_str: str,
    channels: set[str],
    known_kit_skus: set[str] | None = None,
) -> dict[str, dict[str, int]]:
    """Per-channel {shop_name -> {sku -> units}} for one day.

    Splits `orders` by shop_name and runs the same day-filter + bundle explosion
    per channel, so each channel's velocity is tracked independently. Every shop
    in `channels` gets an entry (empty if it had no sales that day) so the tabs
    stay stable across the window.
    """
    out: dict[str, dict[str, int]] = {}
    for shop in channels:
        shop_orders = [o for o in orders if (o.get("shop_name") or "(none)") == shop]
        out[shop] = units_ordered_for_day(
            shop_orders, registry, day_str, known_kit_skus=known_kit_skus
        )
    return out


def bundle_units_by_channel(
    orders: list[dict], registry: BundleRegistry, day_str: str, channels: set[str]
) -> dict[str, dict[str, int]]:
    """Per-channel {shop_name -> {bundle_sku -> units AS-SOLD}} for one day.

    UN-exploded: each bundle/multipack line is counted at its raw ordered
    quantity, with NO component resolution -- this is the visibility view
    (which packs/kits sold), not the demand view. Only SKUs the registry
    knows as bundles are counted; singles never appear here. Every shop in
    `channels` gets an entry (empty if no bundle sold) so tabs stay stable.

    These units are ALREADY inside the exploded component numbers from
    units_ordered_by_channel; never add the two together.
    """
    out: dict[str, dict[str, int]] = {shop: {} for shop in channels}
    for o in orders:
        if (o.get("order_date") or "")[:10] != day_str:
            continue
        shop = o.get("shop_name") or "(none)"
        if shop not in out:
            continue
        for li in (o.get("line_items") or {}).get("edges", []):
            n = li.get("node") or {}
            sku = n.get("sku")
            qty = int(n.get("quantity") or 0)
            if sku in registry.bundle_skus and qty > 0:
                out[shop][sku] = out[shop].get(sku, 0) + qty
    return out


def unregistered_kit_skus(stock: list[WarehouseStock], registry: BundleRegistry) -> set[str]:
    """Warehouse SKUs flagged is_kit but absent from the bundle registry.

    Such a SKU has no component recipe. Demand aggregation stops if it occurs
    in a counted order; otherwise the missing definition is reported.
    """
    return {s.sku for s in stock if s.is_kit} - registry.bundle_skus


def nested_bundle_skus(registry: BundleRegistry) -> set[str]:
    """Bundle SKUs that appear as a COMPONENT of another registered bundle.

    ShipHero pre-explodes kit components as their own order lines, so a bundle
    nested inside a larger kit shows up as a line on the parent's orders and
    the AS-SOLD view can count it on top of the parent. Physical component
    demand handles nesting separately. This feeds a warning when a nested kit
    appears in the bundle view.
    """
    out: set[str] = set()
    for entry in registry.bundles:
        for comp_sku, _name, _qty in entry.components_resolved:
            if comp_sku and comp_sku in registry.bundle_skus and comp_sku != entry.bundle_sku:
                out.add(comp_sku)
    return out


# Tokens that mark a SKU code / product name as bundle-shaped. Same-product
# multipacks are ONLY exploded when ShipHero registers them as kits (set-
# components.json never lists them), so a new pack that slips through shows
# up as its own row -- these tokens catch that stray row for the run warning.
_BUNDLEISH_CODE_TOKENS = {"PCK", "PACK", "PK", "BNDL", "BUNDLE", "KIT", "DUO", "TRIO", "SET"}
_BUNDLEISH_NAME_TOKENS = {
    "pack",
    "packs",
    "bundle",
    "duo",
    "trio",
    "kit",
    "kits",
    "set",
    "essentials",
}


def suspicious_unexploded_skus(sku_codes: set[str], name_map: dict[str, str]) -> list[str]:
    """SKUs that got their own row but look like unregistered bundles/multipacks.

    Heuristic (best-effort; the hard guard is unregistered_kit_skus): a
    hyphen-separated code segment or a whitespace-separated name word matching
    the bundle-ish tokens. By construction the row universe already excludes
    every registered bundle, so any hit here is a pack the registry missed.
    """
    import re

    flagged: list[str] = []
    for code in sorted(sku_codes):
        segments = {seg.upper() for seg in code.split("-")}
        # digits allowed on either side so 2PCK, SET1, KIT3 all hit (house style
        # puts trailing digits on codes: CLAY1, POMADE2, ...).
        if any(
            re.fullmatch(r"\d*" + t + r"\d*", seg)
            for t in _BUNDLEISH_CODE_TOKENS
            for seg in segments
        ):
            flagged.append(code)
            continue
        words = {w for w in re.split(r"[^a-z]+", (name_map.get(code) or "").lower()) if w}
        if words & _BUNDLEISH_NAME_TOKENS:
            flagged.append(code)
    return flagged


def ordered_channels(channel_keys: set[str]) -> list[str]:
    """Channels in display order: known channels (CHANNEL_ORDER) first, then the rest."""
    keys = set(channel_keys)
    ordered = [s for s in CHANNEL_ORDER if s in keys]
    ordered += sorted(k for k in keys if k not in CHANNEL_ORDER)
    return ordered


def channel_label(shop_name: str) -> str:
    """Friendly label for a shop_name (falls back to the raw name)."""
    return CHANNEL_LABELS.get(shop_name, shop_name)


def _sheet_title(label: str) -> str:
    """Excel-safe sheet title (<=31 chars, no \\ / ? * [ ] :)."""
    title = f"DAILY VELOCITY - {label}"
    for bad in "\\/?*[]:":
        title = title.replace(bad, "-")
    return title[:31]


def build_sku_universe(
    stock: list[WarehouseStock],
    registry: BundleRegistry,
    demand_skus: set[str],
    sold_only: bool = True,
) -> tuple[set[str], dict[str, str]]:
    """Return (SKU set to give rows, sku->display-name map).

    sold_only=True (default): rows = exactly the SKUs that received real demand
    in the window (kits/bundles excluded -- their demand already rolled into
    components). This drops the long tail of never-selling packaging / raw-
    material / test SKUs and matches the "things that sell" shape.

    sold_only=False: rows = every active non-kit, non-bundle SKU (UNIONed with
    any demand-only SKU), i.e. the full active catalogue 0-filled even where a
    SKU never sold.
    """
    kit_skus = {s.sku for s in stock if s.is_kit}
    name_map: dict[str, str] = {s.sku: (s.product_name or s.sku) for s in stock}
    demand_singles = {d for d in demand_skus if d not in registry.bundle_skus and d not in kit_skus}
    if sold_only:
        skus = demand_singles
    else:
        base = {s.sku for s in stock if not s.is_kit and s.sku not in registry.bundle_skus}
        skus = base | demand_singles
    for d in skus:
        name_map.setdefault(d, d)
    return skus, name_map


def build_grid_rows(
    day_maps: dict[str, dict[str, int]],
    sku_codes: set[str],
    name_map: dict[str, str],
    day_strs: list[str],
) -> list[tuple[str, str, int, str]]:
    """Dense, 0-filled grid: one (date, name, qty, code) tuple per day x SKU.

    Sorted by date ascending, then display name (case-insensitive), then code.
    """
    codes = sorted(sku_codes)
    rows: list[tuple[str, str, int, str]] = []
    for day in day_strs:
        dm = day_maps.get(day, {})
        for code in codes:
            qty = int(dm.get(code, 0) or 0)
            rows.append((day, name_map.get(code, code), qty, code))
    rows.sort(key=lambda r: (r[0], r[1].lower(), r[3]))
    return rows


def build_about_lines(
    *,
    start_date: date,
    end_date: date,
    n_days: int,
    sku_count: int,
    total_units: int,
    channel_totals: list[tuple[str, int]],
    include_shops_key: list[str] | None,
    excluded_shops: dict[str, int],
    all_active_skus: bool,
    amazon_present: bool,
    bundle_count: int,
    bundle_units: int,
    generated_at: str,
    end_day_complete: bool,
    source_order_count: int | None = None,
) -> list[str]:
    """The ABOUT sheet / README methodology block (shared by both surfaces).

    Pure so the content is unit-testable; run() feeds it the computed totals.
    """
    channels_line = (
        "Sales channels counted (shop_name allowlist): " + ", ".join(include_shops_key)
        if include_shops_key
        else "Sales channels: ALL (no channel filter applied)"
    )
    excluded_line = (
        "Excluded non-sales channels (orders dropped): "
        + ", ".join(
            f"{shop} ({n})" for shop, n in sorted(excluded_shops.items(), key=lambda x: -x[1])
        )
        if excluded_shops
        else "Excluded non-sales channels: none seen in window."
    )
    scope_line = (
        "Scope: every active non-kit SKU (0-filled even where it never sold); kits/bundles get no row."
        if all_active_skus
        else "Scope: only SKUs that sold in-window (kits/bundles excluded; their sales rolled into components)."
    )
    per_channel_line = "Per-channel total units: " + " | ".join(
        f"{label}: {t}" for label, t in channel_totals
    )
    lines = [
        "BASED - Daily Sales Velocity (ShipHero)",
        "QTY SOLD = units ORDERED per day (demand), from ShipHero `orders` by order_date.",
        "Kit/bundle demand is resolved to component SKUs: ShipHero pre-explodes kit components",
        "as their own lines, so those lines are counted and the kit line is a marker; a kit",
        "whose components are NOT pre-listed is exploded using CURRENT kit recipes",
        "(slightly off if a kit's components changed inside the window).",
        "Multipacks/bundles get NO row of their own in the channel tabs; their units roll into",
        "the component SKUs. The BUNDLE SALES tab (and the .bundles.csv) lists them AS-SOLD for",
        "visibility -- those units are already inside the channel tabs, so do not add them on top.",
        "Gift-card lines may appear as ordered units; they are nonphysical and must be excluded",
        "from inventory cover calculations.",
    ]
    if amazon_present:
        lines.append(
            "AMAZON = FBM ONLY (Merchdrop-fulfilled). Amazon FBA ships from Amazon's "
            "warehouses and is NOT in ShipHero, so Amazon undercounts any FBA-fulfilled SKU."
        )
    lines.append(
        "Target store sellthrough is not in ShipHero merchant orders; Target replenishment "
        "outbound is not counted as a sales channel by default."
    )
    lines += [
        "One tab per sales channel (TikTok / Shopify / Amazon); same SKU rows on each tab.",
        f"Warehouse: Merchdrop ({MERCHDROP_WAREHOUSE_ID}).",
        channels_line,
        excluded_line,
    ]
    if include_shops_key and excluded_shops:
        lines.append(
            "NOTE: strict allowlist -- if any excluded channel above is a real sales channel, "
            "re-run with --include-shop '<name>'."
        )
    lines += [
        "Order lines are fetched by cursor until complete; incomplete pages fail the report.",
        f"Window: {start_date} .. {end_date} ({n_days} days, UTC). "
        + (
            "All UTC days in this window are complete."
            if end_day_complete
            else "The most recent UTC day may be partial."
        ),
    ]
    # A multi-day sum could count a midnight boundary order twice if the API's
    # upper date bound is inclusive. Only a single-day report gets this control.
    if source_order_count is not None and n_days == 1:
        lines.append(
            "Order coverage at extraction: all order and line-item cursors exhausted; "
            "unique IDs in the raw Merchdrop order query (including excluded shops) "
            f"matched ShipHero's count before and after the pull: {source_order_count}."
        )
    lines += [
        scope_line,
        f"SKUs (rows per tab): {sku_count}  |  Total units ordered (all channels): {total_units}",
        per_channel_line,
        f"Bundles/multipacks AS-SOLD in window: {bundle_count} ({bundle_units} units) -- BUNDLE SALES tab.",
        f"Generated: {generated_at} UTC",
    ]
    return lines


# ---------------------------------------------------------------------------
# Output writers
# ---------------------------------------------------------------------------
def write_csv(
    channel_rows: list[tuple[str, list[tuple[str, str, int, str]]]],
    path: Path,
    include_code: bool = True,
    sku_header: str = "SKU",
) -> None:
    """Long-format CSV: Date, SKU, Channel, QTY SOLD[, SKU CODE].

    channel_rows is [(channel_label, rows), ...]; one output row per
    date x SKU x channel (0-filled), so the file holds every channel and sums to
    the blended total. Sorted by date, then SKU, then channel. sku_header
    relabels the name column (the bundles file uses "Bundle").
    """
    import csv

    flat: list[tuple] = []
    for label, rows in channel_rows:
        for day, name, qty, code in rows:
            flat.append((day, name, label, qty, code))
    flat.sort(key=lambda r: (r[0], r[1].lower(), r[2], r[4]))

    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        header = ["Date", sku_header, "Channel", "QTY SOLD"]
        if include_code:
            header.append("SKU CODE")
        w.writerow(header)
        for day, name, label, qty, code in flat:
            row = [day, name, label, qty]
            if include_code:
                row.append(code)
            w.writerow(row)


def write_xlsx(
    sheets: list[tuple[str, list[tuple[str, str, int, str]]]],
    path: Path,
    about_lines: list[str],
    include_code: bool = True,
    extra_long_sheets: list[tuple[str, list[str], list[list]]] | None = None,
) -> None:
    """ABOUT sheet + one tab per (title, rows) in `sheets`.

    extra_long_sheets appends tabs with their own (title, header, rows) shape,
    e.g. the BUNDLE SALES tab whose long rows carry a Channel column.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()

    about = wb.active
    about.title = "ABOUT"
    for i, line in enumerate(about_lines, start=1):
        about.cell(row=i, column=1, value=line)
    about.column_dimensions["A"].width = 110

    header = ["Date", "SKU", "QTY SOLD"] + (["SKU CODE"] if include_code else [])
    widths = [12, 34, 10, 26]
    for title, rows in sheets:
        ws = wb.create_sheet(title)
        ws.append(header)
        for c in range(1, len(header) + 1):
            ws.cell(row=1, column=c).font = Font(bold=True)
        for day, name, qty, code in rows:
            ws.append([day, name, qty] + ([code] if include_code else []))
        ws.freeze_panes = "A2"
        for i, wdt in enumerate(widths[: len(header)], start=1):
            ws.column_dimensions[get_column_letter(i)].width = wdt

    extra_widths = [12, 34, 14, 10, 26]
    for title, xheader, xrows in extra_long_sheets or []:
        ws = wb.create_sheet(title)
        ws.append(xheader)
        for c in range(1, len(xheader) + 1):
            ws.cell(row=1, column=c).font = Font(bold=True)
        for row in xrows:
            ws.append(list(row))
        ws.freeze_panes = "A2"
        for i, wdt in enumerate(extra_widths[: len(xheader)], start=1):
            ws.column_dimensions[get_column_letter(i)].width = wdt

    wb.save(path)


# ---------------------------------------------------------------------------
# Checkpoint
# ---------------------------------------------------------------------------
def catalog_fingerprint(stock: list[WarehouseStock], registry: BundleRegistry) -> str:
    """Identify the catalog rules that determine cached physical SKU units."""
    effective_bundles = [
        {
            "sku": sku,
            "name": entry.bundle_name,
            "source": entry.source,
            "components": entry.components_resolved,
            "partially_resolved": entry.partially_resolved,
        }
        for sku, entry in sorted(registry.by_bundle_sku.items())
    ]
    from based_inventory.physical_scope import NONPHYSICAL_SHOPIFY_SKUS

    definition = {
        "nonphysical_shopify_skus": sorted(NONPHYSICAL_SHOPIFY_SKUS),
        "bundle_skus": sorted(registry.bundle_skus),
        "effective_bundles": effective_bundles,
        "warehouse_kit_skus": sorted({item.sku for item in stock if item.is_kit}),
    }
    encoded = json.dumps(definition, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def load_checkpoint(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        logger.warning("Checkpoint at %s is unreadable; starting fresh.", path)
        return None


def save_checkpoint(path: Path, state: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(path)  # atomic on POSIX


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------
def _build_client(credits_floor: int) -> ShipHeroClient:
    refresh = os.environ.get("SHIPHERO_REFRESH_TOKEN")
    fallback = os.environ.get("SHIPHERO_ACCESS_TOKEN")
    if not refresh and not fallback:
        sys.exit("ERROR: neither SHIPHERO_REFRESH_TOKEN nor SHIPHERO_ACCESS_TOKEN in .env")
    token = resolve_access_token(refresh_token=refresh, fallback_access_token=fallback)
    api_url = os.environ.get("SHIPHERO_API_URL") or "https://public-api.shiphero.com/graphql"
    return ShipHeroClient(token=token, api_url=api_url, min_credits_floor=credits_floor)


def _load_catalog(client: ShipHeroClient) -> tuple[list[WarehouseStock], BundleRegistry]:
    """Active warehouse stock + the merged bundle registry (with component backfill)."""
    logger.info("Loading warehouse stock (Merchdrop)...")
    stock = client.fetch_warehouse_stock(warehouse_id=MERCHDROP_WAREHOUSE_ID)
    logger.info("  %d active warehouse_products", len(stock))

    logger.info("Loading kit definitions...")
    kits = client.fetch_all_kits()
    logger.info("  %d kits", len(kits))

    # Backfill any component SKU missing from the warehouse page (so the
    # registry + display names see it). One targeted lookup each.
    component_skus = {c[0] for k in kits for c in k.components}
    known = {s.sku for s in stock}
    missing = sorted(component_skus - known)
    if missing:
        logger.info("  backfilling %d component SKUs missing from page-1 stock", len(missing))
    for sku in missing:
        try:
            row = client.fetch_warehouse_product_for_sku(sku, MERCHDROP_WAREHOUSE_ID)
            if row is not None:
                stock.append(row)
        except RuntimeError:
            continue

    registry = build_registry(kits, stock, COMPONENTS_PATH)
    logger.info("  %d bundle SKUs in registry", len(registry.bundle_skus))
    return stock, registry


# Let large scans continue while complete order pages advance. A stalled page
# still fails after 15 minutes. Complete retries share one 7.5-hour limit.
# The cloud parent allows eight hours including inventory/catalog collection.
_DAY_FETCH_WATCHDOG_SECS = 900
_DAY_FETCH_MAX_SECS = 27000


class _FetchTimeoutError(Exception):
    """Raised by the per-day watchdog when a single day's fetch hangs."""


def _watchdog_handler(signum, frame):
    raise _FetchTimeoutError("per-day fetch watchdog fired")


def _set_watchdog(secs: int):
    """Arm a SIGALRM watchdog; returns the previous handler (or None if unavailable)."""
    try:
        previous = signal.signal(signal.SIGALRM, _watchdog_handler)
        signal.alarm(secs)
        return previous
    except (ValueError, OSError):  # not the main thread / unsupported platform
        return None


def _clear_watchdog(previous) -> None:
    if previous is None:
        return
    try:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    except (ValueError, OSError):
        pass


def _fetch_orders_resilient(
    client: ShipHeroClient, day: str, since: str, until: str, max_pages: int | None
) -> list[dict]:
    """Fetch one complete day; retry if the source day or its page order changes.

    The ShipHero client retries a failed request in place. If those retries or
    the watchdog are exhausted, the day fails closed. A changed order count or
    repeated order invalidates the whole cursor scan, so a bounded fresh scan
    is safe. Earlier completed days remain checkpointed and are never fetched
    again.
    """
    previous = _set_watchdog(_DAY_FETCH_WATCHDOG_SECS)
    started = time.monotonic()
    last_logged = 0

    def progress(fetched: int, expected: int) -> None:
        nonlocal last_logged
        elapsed = time.monotonic() - started
        remaining = _DAY_FETCH_MAX_SECS - elapsed
        if remaining <= 0:
            raise _FetchTimeoutError("per-day fetch absolute time limit exceeded")
        if previous is not None:
            signal.alarm(max(1, min(_DAY_FETCH_WATCHDOG_SECS, int(remaining))))
        if fetched - last_logged >= 1000 or fetched == expected:
            logger.info(
                "%s: fetched %d/%d complete orders in %.0fs", day, fetched, expected, elapsed
            )
            last_logged = fetched

    try:
        for attempt in range(3):
            try:
                return client.fetch_orders_window(
                    since_iso=since,
                    warehouse_id=MERCHDROP_WAREHOUSE_ID,
                    max_pages=max_pages,
                    until_iso=until,
                    progress=progress,
                )
            except (OrdersCountChangedError, OrdersPaginationUnstableError) as exc:
                if attempt == 2:
                    raise
                logger.warning(
                    "%s: %s; retrying the complete day (%d/2).",
                    day,
                    exc,
                    attempt + 1,
                )
                time.sleep(30)
    finally:
        _clear_watchdog(previous)


def run(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    end_date = (
        datetime.strptime(args.end_date, "%Y-%m-%d").date()
        if args.end_date
        else datetime.now(timezone.utc).date()  # noqa: UP017 - Render uses Python 3.10
    )
    start_date = resolve_start_date(end_date, args.days, args.start_date)
    day_strs = [d.strftime("%Y-%m-%d") for d in date_range(start_date, end_date)]
    slug = f"daily-sales-velocity_{start_date.isoformat()}_{end_date.isoformat()}"
    ckpt_path = out_dir / f"{slug}.checkpoint.json"

    include_shops = None if args.include_all_shops else set(args.include_shop)
    include_shops_key = sorted(include_shops) if include_shops is not None else None

    logger.info(
        "Window: %s .. %s (%d days, UTC). QTY SOLD = units %s/day.",
        start_date,
        end_date,
        len(day_strs),
        DEFINITION,
    )
    logger.info(
        "Sales channels counted: %s",
        ", ".join(include_shops_key) if include_shops_key else "ALL (no channel filter)",
    )

    client = _build_client(args.credits_floor)
    stock, registry = _load_catalog(client)
    known_kit_skus = {item.sku for item in stock if item.is_kit}
    catalog_hash = catalog_fingerprint(stock, registry)

    # --- checkpoint state ---
    # The cached per-day, per-channel maps are channel-filtered + bundle-
    # exploded, so a change to the definition, warehouse, channel allowlist, or
    # checkpoint schema invalidates them.
    state = None if args.fresh else load_checkpoint(ckpt_path)
    if state and (
        state.get("schema") != CHECKPOINT_SCHEMA
        or state.get("definition") != DEFINITION
        or state.get("warehouse_id") != MERCHDROP_WAREHOUSE_ID
        or state.get("include_shops") != include_shops_key
        or state.get("catalog_fingerprint") != catalog_hash
    ):
        logger.warning(
            "Checkpoint schema/definition/warehouse/channel/catalog mismatch; starting fresh."
        )
        state = None
    if state is None:
        state = {
            "schema": CHECKPOINT_SCHEMA,
            "definition": DEFINITION,
            "warehouse_id": MERCHDROP_WAREHOUSE_ID,
            "line_items_cap": ShipHeroClient._ORDERS_LINE_ITEMS_CAP,
            "include_shops": include_shops_key,
            "catalog_fingerprint": catalog_hash,
            "days": {},
            "bundle_days": {},
            "excluded_shops": {},
            "source_order_counts": {},
        }
    # days_done[day] = {shop_name: {sku: units}}  (per-channel, exploded)
    days_done: dict[str, dict[str, dict[str, int]]] = state["days"]
    # bundle_days[day] = {shop_name: {bundle_sku: units}}  (AS-SOLD, un-exploded)
    bundle_days: dict[str, dict[str, dict[str, int]]] = state.setdefault("bundle_days", {})
    excluded_shops: dict[str, int] = state.setdefault("excluded_shops", {})
    source_order_counts: dict[str, int] = state.setdefault("source_order_counts", {})

    # --- fetch each day not already checkpointed ---
    todo = [d for d in day_strs if d not in days_done]
    logger.info(
        "%d/%d days already cached; fetching %d.",
        len(day_strs) - len(todo),
        len(day_strs),
        len(todo),
    )
    partial_days: set[str] = set()
    for idx, day in enumerate(todo, start=1):
        t0 = time.time()
        since, until = day_bounds(day)
        # Decide before fetching: a pull begun before this UTC day ends cannot
        # become a reusable complete-day checkpoint, even if midnight passes.
        day_complete_before_fetch = date.fromisoformat(day) < _utc_today()
        orders = _fetch_orders_resilient(client, day, since, until, args.max_pages)
        sales_orders, excluded = select_sales_orders(orders, include_shops)
        for shop, n in excluded.items():
            excluded_shops[shop] = excluded_shops.get(shop, 0) + n
        # Which channels to break out: the allowlist when set, else whatever
        # shop_names actually appear in the kept orders.
        day_channels = (
            include_shops
            if include_shops is not None
            else {o.get("shop_name") or "(none)" for o in sales_orders}
        )
        channel_maps = units_ordered_by_channel(
            sales_orders, registry, day, day_channels, known_kit_skus=known_kit_skus
        )
        days_done[day] = channel_maps
        bundle_days[day] = bundle_units_by_channel(sales_orders, registry, day, day_channels)
        source_order_counts[day] = len(orders)
        # fetch_orders_window returns only after exhausting order/line cursors,
        # validating unique IDs, and matching source counts before and after.
        # Cloud publication requires this fresh coverage receipt, not just cached totals.
        state.setdefault("source_coverage", {})[day] = {
            "before": len(orders),
            "after": len(orders),
            "fetched_unique": len(orders),
            "complete": True,
        }
        if not day_complete_before_fetch:
            partial_days.add(day)
        # Keep the in-memory partial day in this run's output, but never save
        # it or a later day to the reusable checkpoint.
        if not partial_days:
            save_checkpoint(ckpt_path, state)
        per_ch = ", ".join(
            f"{channel_label(s)}:{sum(channel_maps[s].values())}"
            for s in ordered_channels(set(channel_maps))
        )
        excl_note = ""
        if excluded:
            excl_note = " | EXCLUDED " + ", ".join(
                f"{shop}:{n}" for shop, n in sorted(excluded.items(), key=lambda x: -x[1])
            )
        logger.info(
            "[%d/%d] %s: %d orders (%d sales) -> [%s] (%.1fs)%s",
            idx,
            len(todo),
            day,
            len(orders),
            len(sales_orders),
            per_ch,
            time.time() - t0,
            excl_note,
        )

    # --- build a dense grid PER CHANNEL over a shared SKU universe ---
    # Channels to emit (a tab each), and the shared row universe = every SKU that
    # sold on ANY channel in the window, so all channel tabs line up row-for-row.
    all_channels: set[str] = set()
    for day in day_strs:
        all_channels |= set(days_done.get(day, {}).keys())
    if include_shops is not None:
        all_channels |= set(include_shops)  # guarantee a tab for every allowlisted channel
    emit_channels = ordered_channels(all_channels)

    demand_skus: set[str] = set()
    for day in day_strs:
        for ch_map in days_done.get(day, {}).values():
            demand_skus |= set(ch_map.keys())
    sku_codes, name_map = build_sku_universe(
        stock, registry, demand_skus, sold_only=not args.all_active_skus
    )

    # Per channel: a {day: {sku: units}} view, then the dense 0-filled grid.
    channel_rows: list[tuple[str, list[tuple[str, str, int, str]]]] = []
    channel_totals: list[tuple[str, int]] = []
    for shop in emit_channels:
        ch_day_maps = {day: days_done.get(day, {}).get(shop, {}) for day in day_strs}
        rows = build_grid_rows(ch_day_maps, sku_codes, name_map, day_strs)
        label = channel_label(shop)
        channel_rows.append((label, rows))
        channel_totals.append((label, sum(r[2] for r in rows)))

    total_units = sum(t for _label, t in channel_totals)

    # --- bundle/multipack AS-SOLD view (un-exploded; informational only) ---
    # These units are already inside the exploded channel tabs above; this view
    # exists so packs/kits/duos are visible as their own lines.
    bundle_skus_seen: set[str] = set()
    for day in day_strs:
        for ch_map in bundle_days.get(day, {}).values():
            bundle_skus_seen |= set(ch_map.keys())
    bundle_name_map = {
        sku: (registry.by_bundle_sku[sku].bundle_name if sku in registry.by_bundle_sku else sku)
        for sku in bundle_skus_seen
    }
    bundle_channel_rows: list[tuple[str, list[tuple[str, str, int, str]]]] = []
    for shop in emit_channels:
        ch_day_maps = {day: bundle_days.get(day, {}).get(shop, {}) for day in day_strs}
        bundle_channel_rows.append(
            (
                channel_label(shop),
                build_grid_rows(ch_day_maps, bundle_skus_seen, bundle_name_map, day_strs),
            )
        )
    bundle_units_total = sum(qty for _l, rows in bundle_channel_rows for _d, _n, qty, _c in rows)

    # --- coverage guards: a missing recipe must never vanish silently ---
    missing_kits = unregistered_kit_skus(stock, registry)
    if missing_kits:
        logger.warning(
            "COVERAGE GUARD: %d kit-flagged SKUs lack a component recipe; none appeared in "
            "counted orders (the run stops if one does): %s",
            len(missing_kits),
            ", ".join(sorted(missing_kits)),
        )
    stray_bundles = suspicious_unexploded_skus(sku_codes, name_map)
    if stray_bundles:
        logger.warning(
            "COVERAGE GUARD: %d row SKUs look like unregistered bundles/multipacks (counted "
            "raw, NOT exploded into components): %s",
            len(stray_bundles),
            ", ".join(stray_bundles),
        )
    nested = nested_bundle_skus(registry) & bundle_skus_seen
    if nested:
        logger.warning(
            "COVERAGE GUARD: %d bundles are nested inside other bundles -- their AS-SOLD "
            "counts may include lines pre-exploded from the parent kit: %s",
            len(nested),
            ", ".join(sorted(nested)),
        )

    about_lines = build_about_lines(
        start_date=start_date,
        end_date=end_date,
        n_days=len(day_strs),
        sku_count=len(sku_codes),
        total_units=total_units,
        channel_totals=channel_totals,
        include_shops_key=include_shops_key,
        excluded_shops=excluded_shops,
        all_active_skus=args.all_active_skus,
        amazon_present=AMAZON_SHOP in emit_channels,
        bundle_count=len(bundle_skus_seen),
        bundle_units=bundle_units_total,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),  # noqa: UP017 - Render uses Python 3.10
        end_day_complete=end_date < _utc_today() and not partial_days,
        source_order_count=(
            source_order_counts[day_strs[0]]
            if len(day_strs) == 1
            and day_strs[0] in todo
            and type(source_order_counts.get(day_strs[0])) is int
            and source_order_counts[day_strs[0]] >= 0
            else None
        ),
    )
    guard_lines: list[str] = []
    if missing_kits:
        guard_lines.append(
            f"WARNING: {len(missing_kits)} kit-flagged SKUs missing from the bundle registry "
            f"(none appeared in counted orders; a sale would stop the run): "
            f"{', '.join(sorted(missing_kits))}"
        )
    if stray_bundles:
        guard_lines.append(
            "WARNING: possible unregistered multipacks counted as their own rows "
            f"(not exploded): {', '.join(stray_bundles)}"
        )
    if nested:
        guard_lines.append(
            "WARNING: bundles nested inside other bundles -- their as-sold counts may "
            f"include the parent kit's pre-exploded lines: {', '.join(sorted(nested))}"
        )
    # Inside the body, above the Generated footer -- warnings must be read.
    about_lines[-1:-1] = guard_lines

    # CSV is long-format (a Channel column) so it carries every channel in one
    # file; the XLSX gives each channel its own tab. Bundles get their own
    # sibling .bundles.csv so the main CSV keeps summing to blended demand.
    csv_path = out_dir / f"{slug}.csv"
    write_csv(channel_rows, csv_path, include_code=not args.no_sku_code)
    bundles_csv_path = out_dir / f"{slug}.bundles.csv"
    write_csv(
        bundle_channel_rows,
        bundles_csv_path,
        include_code=not args.no_sku_code,
        sku_header="Bundle",
    )
    readme_path = out_dir / f"{slug}.README.txt"
    readme_path.write_text("\n".join(about_lines) + "\n")
    written = [csv_path, bundles_csv_path, readme_path]

    if not args.no_xlsx:
        try:
            xlsx_path = out_dir / f"{slug}.xlsx"
            sheets = [(_sheet_title(label), rows) for label, rows in channel_rows]
            bundle_header = ["Date", "Bundle", "Channel", "QTY SOLD"] + (
                ["SKU CODE"] if not args.no_sku_code else []
            )
            bundle_flat: list[list] = []
            for label, rows in bundle_channel_rows:
                for day, name, qty, code in rows:
                    bundle_flat.append(
                        [day, name, label, qty] + ([code] if not args.no_sku_code else [])
                    )
            bundle_flat.sort(key=lambda r: (r[0], str(r[1]).lower(), r[2]))
            write_xlsx(
                sheets,
                xlsx_path,
                about_lines,
                include_code=not args.no_sku_code,
                extra_long_sheets=[("BUNDLE SALES", bundle_header, bundle_flat)],
            )
            written.append(xlsx_path)
        except ImportError:
            logger.warning("openpyxl not available; skipped XLSX (CSV written).")

    print("\n".join(about_lines))
    print("\nWrote:")
    for p in written:
        print(f"  {p}")
    print(f"  {ckpt_path}  (checkpoint; safe to delete once you have the CSV)")
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Daily ShipHero sales-velocity table -> CSV/XLSX.")
    p.add_argument(
        "--days",
        type=int,
        default=90,
        help="Trailing window length when --start-date is omitted (default 90).",
    )
    p.add_argument(
        "--start-date",
        default=None,
        help="First day of the window, YYYY-MM-DD (overrides --days). E.g. 2025-12-03 for ~6 months.",
    )
    p.add_argument(
        "--end-date",
        default=None,
        help="Last day of the window, YYYY-MM-DD (default: today UTC, a partial day).",
    )
    p.add_argument(
        "--out-dir",
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"Output directory (default: {DEFAULT_OUTPUT_DIR}).",
    )
    p.add_argument(
        "--credits-floor",
        type=int,
        default=DEFAULT_CREDITS_FLOOR,
        help=f"Keep the ShipHero credit pool above this (default {DEFAULT_CREDITS_FLOOR}).",
    )
    p.add_argument(
        "--max-pages",
        type=int,
        default=DEFAULT_MAX_PAGES_PER_DAY,
        help="Max order pages per day (default: source order count plus 500 overlap pages).",
    )
    p.add_argument(
        "--include-shop",
        action="append",
        default=list(DEFAULT_SALES_CHANNELS),
        metavar="SHOP_NAME",
        help="Sales-channel shop_name to count (repeatable). Defaults to the 3 real "
        "channels: BASED, basedbodyworks.myshopify.com, Based Bodyworks Amazon.",
    )
    p.add_argument(
        "--include-all-shops",
        action="store_true",
        help="Disable the channel allowlist and count every order (incl. Manual Order).",
    )
    p.add_argument(
        "--all-active-skus",
        action="store_true",
        help="Give a row to every active non-kit SKU (0-filled), not just SKUs that sold.",
    )
    p.add_argument("--no-xlsx", action="store_true", help="Skip the XLSX output.")
    p.add_argument(
        "--no-sku-code",
        action="store_true",
        help="Drop the trailing SKU CODE column (exact 3-column Date,SKU,QTY SOLD shape).",
    )
    p.add_argument(
        "--fresh", action="store_true", help="Ignore any existing checkpoint and refetch."
    )
    p.add_argument("--log-level", default="INFO", help="Logging level (default INFO).")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    # Load .env at run time (NOT import time) so importing this module for tests
    # doesn't leak real env into the pytest session.
    load_dotenv(ROOT / ".env")
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
