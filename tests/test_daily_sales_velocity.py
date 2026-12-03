"""Tests for the daily sales-velocity script's new logic.

Covers the genuinely-new pieces (the rest is reused, already-tested package
code): per-day bucketing + bundle explosion, the dense 0-filled grid, the
single-SKU universe selection, and the additive `until_iso` upper bound on
ShipHeroClient.fetch_orders_window.
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import pytest
import requests

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import daily_sales_velocity as dsv  # noqa: E402

from based_inventory.registry import BundleEntry, BundleRegistry  # noqa: E402
from based_inventory.shiphero import (  # noqa: E402
    OrdersCountChangedError,
    OrdersPaginationUnstableError,
    ShipHeroClient,
    WarehouseStock,
)


# --- fixtures ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("page_seconds", "page_count", "first_scan_changes", "fails"),
    [
        (420, 20, False, False),
        (600, 20, True, False),
        (901, 1, False, True),
        (800, 35, False, True),
    ],
)
def test_order_scan_deadline_tracks_progress_and_keeps_absolute_bound(
    monkeypatch, page_seconds, page_count, first_scan_changes, fails
):
    # A late count correction needs a fresh complete scan. Both scans share
    # one 7.5-hour bound; a stalled page still fails after 15 minutes.
    clock = {"now": 0, "deadline": None}
    original_handler = object()
    monkeypatch.setattr(dsv.signal, "signal", lambda *_: original_handler)

    def alarm(seconds):
        clock["deadline"] = clock["now"] + seconds if seconds else None

    monkeypatch.setattr(dsv.signal, "alarm", alarm)
    monkeypatch.setattr(dsv.time, "monotonic", lambda: clock["now"])

    def sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(dsv.time, "sleep", sleep)
    page = 0
    count_calls = 0
    scan_count = page_count

    def post(_url, *, json, **_kwargs):
        nonlocal page, count_calls, scan_count
        if "total_count" in json["query"]:
            count_calls += 1
            if first_scan_changes and count_calls > 1:
                scan_count = page_count + 1
            if count_calls == 3:
                page = 0
            data = {"total_count": scan_count}
        else:
            clock["now"] += page_seconds
            if clock["deadline"] is not None and clock["now"] >= clock["deadline"]:
                dsv._watchdog_handler(None, None)
            page += 1
            data = {
                "edges": [
                    {
                        "node": {
                            "id": str(page),
                            "order_number": str(page),
                            "order_date": "2026-11-23T01:00:00",
                            "shop_name": "BASED",
                            "line_items": {
                                "edges": [{"node": {"id": str(page), "sku": "GEL", "quantity": 1}}],
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                            },
                        }
                    }
                ],
                "pageInfo": {"hasNextPage": page < scan_count, "endCursor": str(page)},
            }
        response = requests.Response()
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        import json as json_module

        response._content = json_module.dumps({"data": {"orders": {"data": data}}}).encode()
        return response

    monkeypatch.setattr("based_inventory.shiphero.requests.post", post)
    client = ShipHeroClient("synthetic-token")
    if fails:
        with pytest.raises(dsv._FetchTimeoutError, match="watchdog|limit"):
            dsv._fetch_orders_resilient(client, "2026-11-23", "since", "until", 100)
    else:
        result = dsv._fetch_orders_resilient(client, "2026-11-23", "since", "until", 100)
        expected = page_count + int(first_scan_changes)
        assert len(result) == expected
        assert result[-1]["id"] == str(expected)
        assert count_calls == (4 if first_scan_changes else 2)
    assert clock["deadline"] is None


def _stock(sku: str, name: str, is_kit: bool = False) -> WarehouseStock:
    return WarehouseStock(
        sku=sku,
        on_hand=0,
        available=0,
        allocated=0,
        backorder=0,
        reserve_inventory=0,
        sell_ahead=0,
        product_name=name,
        is_kit=is_kit,
    )


def _order(order_date: str, *line_items: tuple[str, int]) -> dict:
    return {
        "order_number": order_date + "-" + str(hash(line_items) % 10_000),
        "order_date": order_date,
        "line_items": {"edges": [{"node": {"sku": s, "quantity": q}} for s, q in line_items]},
    }


def _registry() -> BundleRegistry:
    """KIT1 = 1x BB-CC (Curl Cream) + 2x BB-SHMP (Shampoo)."""
    kit = BundleEntry(
        bundle_sku="KIT1",
        bundle_name="Curly Kit",
        source="shiphero",
        components_resolved=(("BB-CC", "Curl Cream", 1), ("BB-SHMP", "Shampoo", 2)),
        partially_resolved=False,
    )
    return BundleRegistry(
        bundles=(kit,), bundle_skus=frozenset({"KIT1"}), by_bundle_sku={"KIT1": kit}
    )


# --- date helpers -----------------------------------------------------------
def test_date_range_inclusive() -> None:
    out = dsv.date_range(date(2026, 3, 1), date(2026, 3, 3))
    assert out == [date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3)]


def test_date_range_empty_when_reversed() -> None:
    assert dsv.date_range(date(2026, 3, 3), date(2026, 3, 1)) == []


def test_resolve_start_date_from_days() -> None:
    assert dsv.resolve_start_date(date(2026, 6, 3), 90) == date(2026, 3, 6)


def test_resolve_start_date_explicit_overrides_days() -> None:
    # ~6 months: explicit start wins over --days.
    assert dsv.resolve_start_date(date(2026, 6, 3), 90, "2025-12-03") == date(2025, 12, 3)


def test_day_bounds() -> None:
    assert dsv.day_bounds("2026-03-01") == (
        "2026-03-01T00:00:00",
        "2026-03-02T00:00:00",
    )


# --- per-day bucketing + bundle explosion -----------------------------------
def test_units_ordered_for_day_filters_to_the_day() -> None:
    orders = [
        _order("2026-03-01T10:00:00", ("BB-CC", 3)),
        _order("2026-03-02T09:00:00", ("BB-CC", 100)),  # different day, must be excluded
    ]
    out = dsv.units_ordered_for_day(orders, _registry(), "2026-03-01")
    assert out == {"BB-CC": 3}


def test_units_ordered_for_day_explodes_bundles() -> None:
    # 2x KIT1 on the day -> 2 Curl Cream + 4 Shampoo, plus a standalone Curl Cream.
    orders = [
        _order("2026-03-01T08:00:00", ("KIT1", 2)),
        _order("2026-03-01T12:00:00", ("BB-CC", 1)),
    ]
    out = dsv.units_ordered_for_day(orders, _registry(), "2026-03-01")
    assert out == {"BB-CC": 3, "BB-SHMP": 4}
    assert "KIT1" not in out  # the bundle itself never gets counted as a SKU


def test_units_ordered_for_day_empty_day() -> None:
    assert dsv.units_ordered_for_day([], _registry(), "2026-03-01") == {}


def test_units_ordered_for_day_passes_stock_kit_flags_to_demand() -> None:
    orders = [_order("2026-03-01T08:00:00", ("UNKNOWN", 1))]
    with pytest.raises(RuntimeError, match="unresolved bundle UNKNOWN"):
        dsv.units_ordered_for_day(orders, _registry(), "2026-03-01", known_kit_skus={"UNKNOWN"})


# --- channel allowlist ------------------------------------------------------
def test_select_sales_orders_partitions_and_counts_excluded() -> None:
    orders = [
        {"shop_name": "BASED", "line_items": {"edges": []}},
        {"shop_name": "Manual Order", "line_items": {"edges": []}},
        {"shop_name": "Manual Order", "line_items": {"edges": []}},
        {"shop_name": None, "line_items": {"edges": []}},
    ]
    kept, excluded = dsv.select_sales_orders(orders, include_shops={"BASED"})
    assert len(kept) == 1 and kept[0]["shop_name"] == "BASED"
    assert excluded == {"Manual Order": 2, "(none)": 1}


def test_select_sales_orders_none_allowlist_keeps_all() -> None:
    orders = [{"shop_name": "Manual Order", "line_items": {"edges": []}}]
    kept, excluded = dsv.select_sales_orders(orders, include_shops=None)
    assert len(kept) == 1 and excluded == {}


# --- single-SKU universe ----------------------------------------------------
def test_build_sku_universe_sold_only_is_just_demand_singles() -> None:
    # Default sold_only: rows = SKUs that received demand, kits/bundles excluded.
    stock = [
        _stock("BB-CC", "Curl Cream"),
        _stock("BB-SHMP", "Shampoo"),  # active but no demand -> NO row
        _stock("KIT1", "Curly Kit", is_kit=True),
    ]
    skus, names = dsv.build_sku_universe(stock, _registry(), demand_skus={"BB-CC", "KIT1"})
    assert skus == {"BB-CC"}  # BB-SHMP dropped (no sales); KIT1 dropped (kit)
    assert names["BB-CC"] == "Curl Cream"


def test_build_sku_universe_sold_only_includes_demand_only_component() -> None:
    # A component that sold but isn't on the active warehouse page still gets a row.
    stock = [_stock("BB-CC", "Curl Cream")]
    skus, names = dsv.build_sku_universe(stock, _registry(), demand_skus={"BB-CC", "BB-OLD"})
    assert skus == {"BB-CC", "BB-OLD"}
    assert names["BB-OLD"] == "BB-OLD"  # falls back to the code when no name is known


def test_build_sku_universe_all_active_includes_zero_sale_skus() -> None:
    stock = [
        _stock("BB-CC", "Curl Cream"),
        _stock("BB-SHMP", "Shampoo"),  # no demand
        _stock("KIT1", "Curly Kit", is_kit=True),
    ]
    skus, _ = dsv.build_sku_universe(stock, _registry(), demand_skus={"BB-CC"}, sold_only=False)
    assert skus == {"BB-CC", "BB-SHMP"}  # both active singles; kit still excluded


# --- dense grid -------------------------------------------------------------
def test_build_grid_rows_zero_fills_every_day_and_sku() -> None:
    day_maps = {
        "2026-03-01": {"BB-CC": 3},
        "2026-03-02": {"BB-CC": 5, "BB-SHMP": 2},
    }
    names = {"BB-CC": "Curl Cream", "BB-SHMP": "Shampoo"}
    rows = dsv.build_grid_rows(day_maps, {"BB-CC", "BB-SHMP"}, names, ["2026-03-01", "2026-03-02"])
    # 2 days x 2 SKUs = 4 rows, every cell present (0-filled where no sale).
    assert len(rows) == 4
    as_dict = {(d, code): qty for d, _name, qty, code in rows}
    assert as_dict[("2026-03-01", "BB-CC")] == 3
    assert as_dict[("2026-03-01", "BB-SHMP")] == 0  # 0-filled
    assert as_dict[("2026-03-02", "BB-CC")] == 5
    assert as_dict[("2026-03-02", "BB-SHMP")] == 2


def test_build_grid_rows_sorted_by_date_then_name() -> None:
    day_maps = {"2026-03-02": {}, "2026-03-01": {}}
    names = {"Z-SKU": "Apple", "A-SKU": "Zebra"}
    rows = dsv.build_grid_rows(day_maps, {"A-SKU", "Z-SKU"}, names, ["2026-03-01", "2026-03-02"])
    # date asc first, then name (case-insensitive) -> Apple before Zebra.
    assert [(r[0], r[1]) for r in rows] == [
        ("2026-03-01", "Apple"),
        ("2026-03-01", "Zebra"),
        ("2026-03-02", "Apple"),
        ("2026-03-02", "Zebra"),
    ]


# --- per-channel breakout ---------------------------------------------------
def test_units_ordered_by_channel_partitions_and_explodes() -> None:
    orders = [
        {
            "shop_name": "BASED",
            "order_date": "2026-03-01T01:00:00",
            "line_items": {"edges": [{"node": {"sku": "BB-CC", "quantity": 2}}]},
        },
        {
            "shop_name": "Based Bodyworks Amazon",
            "order_date": "2026-03-01T02:00:00",
            "line_items": {"edges": [{"node": {"sku": "KIT1", "quantity": 1}}]},
        },
    ]
    out = dsv.units_ordered_by_channel(
        orders, _registry(), "2026-03-01", {"BASED", "Based Bodyworks Amazon"}
    )
    assert out["BASED"] == {"BB-CC": 2}
    # KIT1 explodes -> 1 Curl Cream + 2 Shampoo, attributed to Amazon only.
    assert out["Based Bodyworks Amazon"] == {"BB-CC": 1, "BB-SHMP": 2}


def test_units_ordered_by_channel_empty_channel_present() -> None:
    orders = [
        {
            "shop_name": "BASED",
            "order_date": "2026-03-01T01:00:00",
            "line_items": {"edges": [{"node": {"sku": "BB-CC", "quantity": 1}}]},
        },
    ]
    out = dsv.units_ordered_by_channel(orders, _registry(), "2026-03-01", {"BASED", "X"})
    assert out["X"] == {}  # channel with no sales still appears (stable tabs)


def test_units_ordered_by_channel_passes_stock_kit_flags_to_day() -> None:
    order = _order("2026-03-01T08:00:00", ("UNKNOWN", 1))
    order["shop_name"] = "BASED"
    with pytest.raises(RuntimeError, match="unresolved bundle UNKNOWN"):
        dsv.units_ordered_by_channel(
            [order], _registry(), "2026-03-01", {"BASED"}, known_kit_skus={"UNKNOWN"}
        )


def test_ordered_channels_known_first_then_alpha() -> None:
    out = dsv.ordered_channels({"BASED", "Zzz", "Based Bodyworks Amazon", "Aaa"})
    # CHANNEL_ORDER (Amazon, Shopify, TikTok) first for known ones, then others A-Z.
    assert out == ["Based Bodyworks Amazon", "BASED", "Aaa", "Zzz"]


def test_channel_label_maps_known_and_falls_back() -> None:
    assert dsv.channel_label("BASED") == "TIKTOK"
    assert dsv.channel_label("Based Bodyworks Amazon") == "AMAZON (FBM)"  # FBA not in ShipHero
    assert dsv.channel_label("Some New Channel") == "Some New Channel"


# --- raw (un-exploded) bundle sales view ------------------------------------
def test_bundle_units_by_channel_counts_raw_not_exploded() -> None:
    # 2x KIT1 as-sold stays 2x KIT1 (no component explosion); the standalone
    # single BB-CC is NOT a bundle so it never appears in this view.
    orders = [
        {
            "shop_name": "BASED",
            "order_date": "2026-03-01T01:00:00",
            "line_items": {
                "edges": [
                    {"node": {"sku": "KIT1", "quantity": 2}},
                    {"node": {"sku": "BB-CC", "quantity": 1}},
                ]
            },
        },
    ]
    out = dsv.bundle_units_by_channel(orders, _registry(), "2026-03-01", {"BASED"})
    assert out == {"BASED": {"KIT1": 2}}


def test_bundle_units_by_channel_partitions_by_shop_and_keeps_empty_channels() -> None:
    orders = [
        {
            "shop_name": "BASED",
            "order_date": "2026-03-01T01:00:00",
            "line_items": {"edges": [{"node": {"sku": "KIT1", "quantity": 1}}]},
        },
        {
            "shop_name": "Based Bodyworks Amazon",
            "order_date": "2026-03-01T02:00:00",
            "line_items": {"edges": [{"node": {"sku": "KIT1", "quantity": 3}}]},
        },
    ]
    out = dsv.bundle_units_by_channel(
        orders, _registry(), "2026-03-01", {"BASED", "Based Bodyworks Amazon", "X"}
    )
    assert out["BASED"] == {"KIT1": 1}
    assert out["Based Bodyworks Amazon"] == {"KIT1": 3}
    assert out["X"] == {}  # channel with no bundle sales still appears (stable tabs)


def test_bundle_units_by_channel_filters_to_day() -> None:
    orders = [
        {
            "shop_name": "BASED",
            "order_date": "2026-03-02T01:00:00",  # different day, must be excluded
            "line_items": {"edges": [{"node": {"sku": "KIT1", "quantity": 5}}]},
        },
    ]
    out = dsv.bundle_units_by_channel(orders, _registry(), "2026-03-01", {"BASED"})
    assert out == {"BASED": {}}


# --- coverage guards (unregistered bundles must not vanish silently) ---------
def test_unregistered_kit_skus_flags_kits_missing_from_registry() -> None:
    stock = [
        _stock("KIT1", "Curly Kit", is_kit=True),  # registered -> fine
        _stock("NEWKIT", "Brand New Kit", is_kit=True),  # NOT in registry -> flagged
        _stock("BB-CC", "Curl Cream"),  # single -> ignored
    ]
    assert dsv.unregistered_kit_skus(stock, _registry()) == {"NEWKIT"}


def test_suspicious_unexploded_skus_flags_bundleish_codes_and_names() -> None:
    codes = {"BB-CC", "BB-XYZ-2PCK", "MYSTERY1", "BB-SS-2PK", "SET1", "MYSTERY2"}
    names = {
        "BB-CC": "Curl Cream",
        "BB-XYZ-2PCK": "Thing",
        "MYSTERY1": "Thing Two Pack",
        "BB-SS-2PK": "Thing",  # PK-style pack code
        "SET1": "Thing",  # trailing-digit house style (CLAY1/KIT1)
        "MYSTERY2": "Shower Essentials",  # real Based set-name shape
    }
    assert dsv.suspicious_unexploded_skus(codes, names) == [
        "BB-SS-2PK",
        "BB-XYZ-2PCK",
        "MYSTERY1",
        "MYSTERY2",
        "SET1",
    ]


def test_suspicious_unexploded_skus_ignores_real_singles() -> None:
    codes = {"44126606262501", "BB-SRS-4OZ", "CLAY1", "BB-DEO-SS-01", "BB-ACCS-SCPS"}
    names = {
        "44126606262501": "Texture Powder",
        "BB-SRS-4OZ": "Skin Revival Spray",
        "CLAY1": "Clay",
        "BB-DEO-SS-01": "Deodorant",
        "BB-ACCS-SCPS": "Scalp Scrubber",
    }
    assert dsv.suspicious_unexploded_skus(codes, names) == []


def test_nested_bundle_skus_flags_bundle_used_as_component() -> None:
    duo = BundleEntry(
        bundle_sku="DUO1",
        bundle_name="Shower Duo",
        source="shiphero",
        components_resolved=(("BB-SHMP", "Shampoo", 1), ("BB-COND", "Conditioner", 1)),
        partially_resolved=False,
    )
    deluxe = BundleEntry(
        bundle_sku="DELUXE1",
        bundle_name="Deluxe Kit",
        source="shiphero",
        components_resolved=(("DUO1", "Shower Duo", 1), ("BB-CC", "Curl Cream", 1)),
        partially_resolved=False,
    )
    registry = BundleRegistry(
        bundles=(duo, deluxe),
        bundle_skus=frozenset({"DUO1", "DELUXE1"}),
        by_bundle_sku={"DUO1": duo, "DELUXE1": deluxe},
    )
    # DUO1 is a component of DELUXE1 -> its as-sold count may include kit lines.
    assert dsv.nested_bundle_skus(registry) == {"DUO1"}
    assert dsv.nested_bundle_skus(_registry()) == set()  # no nesting -> empty


# --- ABOUT/README lines -------------------------------------------------------
def _about_lines(**overrides):
    base = dict(
        start_date=date(2026, 3, 1),
        end_date=date(2026, 3, 1),
        n_days=1,
        sku_count=10,
        total_units=100,
        channel_totals=[("TIKTOK", 60), ("SHOPIFY", 40)],
        include_shops_key=["BASED"],
        excluded_shops={},
        all_active_skus=False,
        amazon_present=False,
        bundle_count=2,
        bundle_units=5,
        generated_at="2026-03-02 00:00:00",
        end_day_complete=True,
    )
    base.update(overrides)
    return dsv.build_about_lines(**base)


def test_build_about_lines_states_bundles_have_no_rows_and_names_the_tab() -> None:
    text = "\n".join(_about_lines())
    assert "NO row of their own" in text
    assert "BUNDLE SALES" in text  # points readers at the as-sold view
    assert "do not add" in text.lower()  # warns against double-counting


def test_build_about_lines_describes_complete_and_partial_utc_days() -> None:
    assert any("All UTC days in this window are complete." in line for line in _about_lines())
    assert any(
        "The most recent UTC day may be partial." in line
        for line in _about_lines(end_day_complete=False)
    )


def test_build_about_lines_explains_complete_order_lines_without_page_size_claim() -> None:
    assert any(
        "Order lines are fetched by cursor until complete" in line
        and "incomplete pages fail" in line
        for line in _about_lines()
    )


def test_build_about_lines_exposes_checked_order_count_only_when_known() -> None:
    known = "\n".join(_about_lines(source_order_count=203))
    unknown = "\n".join(_about_lines())
    multi_day = "\n".join(_about_lines(n_days=2, source_order_count=406))
    assert "all order and line-item cursors exhausted" in known
    assert "matched ShipHero's count before and after the pull: 203" in known
    assert "Order coverage at extraction:" not in unknown
    assert "Order coverage at extraction:" not in multi_day


def test_build_about_lines_amazon_note_only_when_amazon_present() -> None:
    with_amazon = _about_lines(amazon_present=True)
    without = _about_lines(amazon_present=False)
    assert any("FBM ONLY" in line for line in with_amazon)
    assert not any("FBM ONLY" in line for line in without)
    # The FBM caveat must come before the per-tab layout line, as today.
    fbm_i = next(i for i, line in enumerate(with_amazon) if "FBM ONLY" in line)
    tab_i = next(i for i, line in enumerate(with_amazon) if "One tab per sales channel" in line)
    assert fbm_i < tab_i


def test_build_about_lines_allowlist_note_only_when_channels_excluded() -> None:
    noisy = _about_lines(excluded_shops={"Manual Order": 3})
    quiet = _about_lines(excluded_shops={})
    assert any("strict allowlist" in line for line in noisy)
    assert not any("strict allowlist" in line for line in quiet)


# --- multi-tab / long-format writers ----------------------------------------
def test_write_xlsx_has_about_plus_one_tab_per_channel(tmp_path) -> None:
    from openpyxl import load_workbook

    rows = [("2026-03-01", "Curl Cream", 5, "BB-CC")]
    sheets = [
        (dsv._sheet_title("TIKTOK"), rows),
        (dsv._sheet_title("AMAZON"), rows),
    ]
    out = tmp_path / "v.xlsx"
    dsv.write_xlsx(sheets, out, ["about line"], include_code=True)
    wb = load_workbook(out)
    assert wb.sheetnames == ["ABOUT", "DAILY VELOCITY - TIKTOK", "DAILY VELOCITY - AMAZON"]
    ws = wb["DAILY VELOCITY - TIKTOK"]
    assert [c.value for c in ws[1]] == ["Date", "SKU", "QTY SOLD", "SKU CODE"]
    assert [c.value for c in ws[2]] == ["2026-03-01", "Curl Cream", 5, "BB-CC"]


def test_write_csv_long_format_has_channel_column(tmp_path) -> None:
    import csv

    channel_rows = [
        ("TIKTOK", [("2026-03-01", "Curl Cream", 5, "BB-CC")]),
        ("AMAZON", [("2026-03-01", "Curl Cream", 2, "BB-CC")]),
    ]
    out = tmp_path / "v.csv"
    dsv.write_csv(channel_rows, out, include_code=True)
    with open(out) as f:
        rows = list(csv.reader(f))
    assert rows[0] == ["Date", "SKU", "Channel", "QTY SOLD", "SKU CODE"]
    # Both channels present, sorted (AMAZON before TIKTOK within the same date/SKU).
    assert rows[1] == ["2026-03-01", "Curl Cream", "AMAZON", "2", "BB-CC"]
    assert rows[2] == ["2026-03-01", "Curl Cream", "TIKTOK", "5", "BB-CC"]


def test_write_csv_custom_sku_header_for_bundles_file() -> None:
    import csv
    import tempfile

    channel_rows = [("TIKTOK", [("2026-03-01", "Curly Kit", 2, "KIT1")])]
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "b.csv"
        dsv.write_csv(channel_rows, out, include_code=True, sku_header="Bundle")
        with open(out) as f:
            rows = list(csv.reader(f))
    assert rows[0] == ["Date", "Bundle", "Channel", "QTY SOLD", "SKU CODE"]
    assert rows[1] == ["2026-03-01", "Curly Kit", "TIKTOK", "2", "KIT1"]


def test_write_xlsx_extra_long_sheets_adds_bundle_tab(tmp_path) -> None:
    from openpyxl import load_workbook

    rows = [("2026-03-01", "Curl Cream", 5, "BB-CC")]
    sheets = [(dsv._sheet_title("TIKTOK"), rows)]
    bundle_header = ["Date", "Bundle", "Channel", "QTY SOLD", "SKU CODE"]
    bundle_rows = [["2026-03-01", "Curly Kit", "TIKTOK", 2, "KIT1"]]
    out = tmp_path / "v.xlsx"
    dsv.write_xlsx(
        sheets,
        out,
        ["about line"],
        include_code=True,
        extra_long_sheets=[("BUNDLE SALES", bundle_header, bundle_rows)],
    )
    wb = load_workbook(out)
    assert wb.sheetnames == ["ABOUT", "DAILY VELOCITY - TIKTOK", "BUNDLE SALES"]
    ws = wb["BUNDLE SALES"]
    assert [c.value for c in ws[1]] == bundle_header
    assert [c.value for c in ws[2]] == ["2026-03-01", "Curly Kit", "TIKTOK", 2, "KIT1"]


def test_sheet_title_is_excel_safe() -> None:
    assert dsv._sheet_title("AMAZON") == "DAILY VELOCITY - AMAZON"
    assert len(dsv._sheet_title("A VERY LONG CHANNEL NAME THAT EXCEEDS LIMIT")) <= 31


# --- end-to-end run() wiring (faked client; no network) ----------------------
def test_run_writes_bundle_view_alongside_channel_grids(tmp_path, monkeypatch) -> None:
    """One synthetic day through run(): channel grids stay exploded-only, the
    bundle view lands in .bundles.csv + the BUNDLE SALES tab, and a legacy
    checkpoint is rebuilt with the corrected demand calculation."""
    import csv
    import json

    from openpyxl import load_workbook

    orders = [
        {
            "order_number": "1",
            "shop_name": "BASED",
            "order_date": "2026-03-01T01:00:00",
            "line_items": {
                "edges": [
                    {"node": {"sku": "KIT1", "quantity": 2}},
                    # pre-exploded component lines, as ShipHero ships them
                    {"node": {"sku": "BB-CC", "quantity": 2}},
                    {"node": {"sku": "BB-SHMP", "quantity": 4}},
                ]
            },
        },
        {
            "order_number": "2",
            "shop_name": "Manual Order",  # must be excluded end-to-end
            "order_date": "2026-03-01T02:00:00",
            "line_items": {"edges": [{"node": {"sku": "BB-CC", "quantity": 999}}]},
        },
    ]

    class FakeClient:
        def fetch_orders_window(
            self, since_iso, warehouse_id=None, max_pages=0, until_iso=None, progress=None
        ):
            return orders

    stock = [
        _stock("BB-CC", "Curl Cream"),
        _stock("BB-SHMP", "Shampoo"),
        _stock("KIT1", "Curly Kit", is_kit=True),
        _stock("NEWKIT", "Brand New Kit", is_kit=True),  # unregistered -> must warn
    ]
    monkeypatch.setattr(dsv, "_build_client", lambda _floor: FakeClient())
    monkeypatch.setattr(dsv, "_load_catalog", lambda _client: (stock, _registry()))

    args = dsv.build_arg_parser().parse_args(
        ["--start-date", "2026-03-01", "--end-date", "2026-03-01", "--out-dir", str(tmp_path)]
    )
    slug = "daily-sales-velocity_2026-03-01_2026-03-01"
    (tmp_path / f"{slug}.checkpoint.json").write_text(
        json.dumps(
            {
                "schema": 6,
                "definition": dsv.DEFINITION,
                "warehouse_id": dsv.MERCHDROP_WAREHOUSE_ID,
                "include_shops": sorted(dsv.DEFAULT_SALES_CHANNELS),
                "days": {"2026-03-01": {"BASED": {"BB-CC": 999}}},
                "bundle_days": {},
                "excluded_shops": {},
            }
        )
    )
    assert dsv.run(args) == 0

    # Channel CSV: exploded components only, Manual Order excluded, no KIT1 row.
    with open(tmp_path / f"{slug}.csv") as f:
        main_rows = list(csv.DictReader(f))
    by_sku = {}
    for r in main_rows:
        by_sku[r["SKU CODE"]] = by_sku.get(r["SKU CODE"], 0) + int(r["QTY SOLD"])
    assert by_sku == {"BB-CC": 2, "BB-SHMP": 4}
    # Bundles CSV: KIT1 as-sold on TIKTOK only.
    with open(tmp_path / f"{slug}.bundles.csv") as f:
        bundle_rows = list(csv.DictReader(f))
    assert bundle_rows[0]["Bundle"] == "Curly Kit"
    tiktok = [r for r in bundle_rows if r["Channel"] == "TIKTOK"]
    assert len(tiktok) == 1 and tiktok[0]["QTY SOLD"] == "2"
    # XLSX: BUNDLE SALES tab present with the as-sold row.
    wb = load_workbook(tmp_path / f"{slug}.xlsx")
    assert "BUNDLE SALES" in wb.sheetnames
    assert any(
        "matched ShipHero's count before and after the pull: 2" in str(row[0].value)
        for row in wb["ABOUT"].iter_rows(min_col=1, max_col=1)
    )
    ws = wb["BUNDLE SALES"]
    data = [[c.value for c in row] for row in ws.iter_rows(min_row=2)]
    assert ["2026-03-01", "Curly Kit", "TIKTOK", 2, "KIT1"] in data
    # The old cached day was discarded; the new checkpoint has bundle_days.
    ckpt = json.loads((tmp_path / f"{slug}.checkpoint.json").read_text())
    assert ckpt["schema"] == 7
    assert ckpt["catalog_fingerprint"] == dsv.catalog_fingerprint(stock, _registry())
    assert ckpt["source_order_counts"] == {"2026-03-01": 2}
    assert ckpt["bundle_days"]["2026-03-01"]["BASED"] == {"KIT1": 2}
    # Coverage guard fired for the unregistered kit, INSIDE the README body
    # (before the Generated footer), not as trailing debris after it.
    readme = (tmp_path / f"{slug}.README.txt").read_text().splitlines()
    assert any("matched ShipHero's count before and after the pull: 2" in line for line in readme)
    warn_i = next(i for i, line in enumerate(readme) if "NEWKIT" in line and "WARNING" in line)
    gen_i = next(i for i, line in enumerate(readme) if line.startswith("Generated:"))
    assert warn_i < gen_i


def test_partial_utc_day_is_refetched_after_midnight(tmp_path, monkeypatch) -> None:
    """A day started before midnight must never be reused as a complete day."""
    import json

    order = {
        "order_number": "1",
        "shop_name": "BASED",
        "order_date": "2026-11-14T12:00:00",
        "line_items": {"edges": [{"node": {"sku": "BB-CC", "quantity": 2}}]},
    }

    class FakeClient:
        calls = 0

        def fetch_orders_window(
            self, since_iso, warehouse_id=None, max_pages=0, until_iso=None, progress=None
        ):
            self.calls += 1
            return [order]

    client = FakeClient()
    monkeypatch.setattr(dsv, "_build_client", lambda _floor: client)
    monkeypatch.setattr(
        dsv, "_load_catalog", lambda _client: ([_stock("BB-CC", "Curl Cream")], _registry())
    )
    clock_dates = [dsv.date(2026, 11, 14), dsv.date(2026, 11, 15)]
    monkeypatch.setattr(
        dsv,
        "_utc_today",
        lambda: clock_dates.pop(0) if clock_dates else dsv.date(2026, 11, 15),
    )
    args = dsv.build_arg_parser().parse_args(
        ["--start-date", "2026-11-14", "--end-date", "2026-11-14", "--out-dir", str(tmp_path)]
    )
    slug = "daily-sales-velocity_2026-11-14_2026-11-14"
    ckpt_path = tmp_path / f"{slug}.checkpoint.json"
    readme_path = tmp_path / f"{slug}.README.txt"

    assert dsv.run(args) == 0
    assert client.calls == 1
    assert not ckpt_path.exists()
    assert "The most recent UTC day may be partial." in readme_path.read_text()

    assert dsv.run(args) == 0
    assert client.calls == 2
    assert "Order coverage at extraction:" in readme_path.read_text()
    assert json.loads(ckpt_path.read_text())["schema"] == 7
    assert json.loads(ckpt_path.read_text())["line_items_cap"] == 15
    assert dsv.ShipHeroClient._ORDERS_EMBEDDED_LINE_ITEMS_CAP == 5
    assert "All UTC days in this window are complete." in readme_path.read_text()

    assert dsv.run(args) == 0
    assert client.calls == 2
    assert "Order coverage at extraction:" not in readme_path.read_text()


def test_changed_bundle_recipe_refetches_cached_day(tmp_path, monkeypatch) -> None:
    """Never mix already-exploded days from two live kit definitions."""
    original = _registry()
    changed_kit = BundleEntry(
        bundle_sku="KIT1",
        bundle_name="Curly Kit",
        source="shiphero",
        components_resolved=(("BB-CC", "Curl Cream", 3), ("BB-SHMP", "Shampoo", 2)),
        partially_resolved=False,
    )
    changed = BundleRegistry(
        bundles=(changed_kit,),
        bundle_skus=frozenset({"KIT1"}),
        by_bundle_sku={"KIT1": changed_kit},
    )
    current_registry = {"value": original}
    current_stock = {"value": [_stock("BB-CC", "Curl Cream"), _stock("BB-SHMP", "Shampoo")]}

    class FakeClient:
        calls = 0

        def fetch_orders_window(
            self, since_iso, warehouse_id=None, max_pages=0, until_iso=None, progress=None
        ):
            self.calls += 1
            return [
                {
                    "order_number": "one-kit",
                    "shop_name": "BASED",
                    "order_date": "2026-03-01T01:00:00",
                    "line_items": {"edges": [{"node": {"sku": "KIT1", "quantity": 1}}]},
                }
            ]

    client = FakeClient()
    monkeypatch.setattr(dsv, "_build_client", lambda _floor: client)
    monkeypatch.setattr(
        dsv,
        "_load_catalog",
        lambda _client: (current_stock["value"], current_registry["value"]),
    )
    args = dsv.build_arg_parser().parse_args(
        ["--start-date", "2026-03-01", "--end-date", "2026-03-01", "--out-dir", str(tmp_path)]
    )
    ckpt_path = tmp_path / "daily-sales-velocity_2026-03-01_2026-03-01.checkpoint.json"

    assert dsv.run(args) == 0
    assert client.calls == 1
    assert json.loads(ckpt_path.read_text())["days"]["2026-03-01"]["BASED"]["BB-CC"] == 1

    current_registry["value"] = changed
    assert dsv.run(args) == 0
    assert client.calls == 2
    new_checkpoint = json.loads(ckpt_path.read_text())
    assert new_checkpoint["days"]["2026-03-01"]["BASED"]["BB-CC"] == 3
    assert new_checkpoint["catalog_fingerprint"] == dsv.catalog_fingerprint(
        current_stock["value"], changed
    )

    assert dsv.run(args) == 0
    assert client.calls == 2

    current_stock["value"] = [
        _stock("BB-CC", "Curl Cream"),
        _stock("BB-SHMP", "Shampoo"),
        _stock("UNUSED-KIT", "Unused Kit", is_kit=True),
    ]
    assert dsv.run(args) == 0
    assert client.calls == 3


def test_run_fails_before_publishing_unknown_stock_kit_demand(tmp_path, monkeypatch) -> None:
    class FakeClient:
        def fetch_orders_window(self, **_kwargs):
            order = _order("2026-03-01T01:00:00", ("UNKNOWN", 1))
            order["shop_name"] = "BASED"
            return [order]

    monkeypatch.setattr(dsv, "_build_client", lambda _floor: FakeClient())
    monkeypatch.setattr(
        dsv,
        "_load_catalog",
        lambda _client: ([_stock("UNKNOWN", "Unknown Kit", is_kit=True)], _registry()),
    )
    args = dsv.build_arg_parser().parse_args(
        ["--start-date", "2026-03-01", "--end-date", "2026-03-01", "--out-dir", str(tmp_path)]
    )
    with pytest.raises(RuntimeError, match="unresolved bundle UNKNOWN"):
        dsv.run(args)
    assert not list(tmp_path.glob("*.xlsx"))
    assert not list(tmp_path.glob("*.csv"))
    assert not list(tmp_path.glob("*.checkpoint.json"))


# --- never repeat a completed day's pages after a failed request ------------
def test_fetch_orders_retries_only_when_source_day_changes(monkeypatch) -> None:
    waits = []
    monkeypatch.setattr(dsv.time, "sleep", waits.append)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: None)

    class ChangingClient:
        calls = 0

        def fetch_orders_window(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise OrdersCountChangedError(100, 101)
            return [{"id": "complete"}]

    client = ChangingClient()
    assert dsv._fetch_orders_resilient(client, "2026-11-14", "s", "u", 100) == [{"id": "complete"}]
    assert client.calls == 2
    assert waits == [30]


@pytest.mark.parametrize(
    "failure",
    [OrdersCountChangedError(24084, 24085), OrdersPaginationUnstableError("repeated order")],
)
def test_each_complete_retry_logs_its_own_progress_without_resetting_elapsed_budget(
    monkeypatch, caplog, failure
):
    import logging

    elapsed = [0]
    monkeypatch.setattr(dsv.time, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(dsv.time, "sleep", lambda _: None)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _: None)

    class RetriedClient:
        calls = 0

        def fetch_orders_window(self, **kwargs):
            self.calls += 1
            elapsed[0] += 100
            kwargs["progress"](1000, 24085)
            if self.calls == 1:
                elapsed[0] += 100
                kwargs["progress"](24000, 24084)
                raise failure
            return [{"id": "complete"}]

    with caplog.at_level(logging.INFO, logger="daily_sales_velocity"):
        dsv._fetch_orders_resilient(RetriedClient(), "2026-12-01", "s", "u", None)
    messages = [r.getMessage() for r in caplog.records if "fetched 1000/" in r.getMessage()]
    assert messages == [
        "2026-12-01: fetched 1000/24085 complete orders in 100s",
        "2026-12-01: fetched 1000/24085 complete orders in 300s",
    ]


def test_fetch_orders_stops_after_three_changed_day_scans(monkeypatch) -> None:
    waits = []
    monkeypatch.setattr(dsv.time, "sleep", waits.append)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: None)

    class AlwaysChangingClient:
        calls = 0

        def fetch_orders_window(self, **kwargs):
            self.calls += 1
            raise OrdersCountChangedError(100, 101)

    client = AlwaysChangingClient()
    with pytest.raises(OrdersCountChangedError, match="100 -> 101"):
        dsv._fetch_orders_resilient(client, "2026-11-14", "s", "u", 100)
    assert client.calls == 3
    assert waits == [30, 30]


def test_fetch_orders_retries_repeated_order_with_fresh_day_scan(monkeypatch) -> None:
    waits = []
    cleared = []
    monkeypatch.setattr(dsv.time, "sleep", waits.append)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: "previous")
    monkeypatch.setattr(dsv, "_clear_watchdog", cleared.append)

    class UnstableClient:
        def __init__(self):
            self.calls = []

        def fetch_orders_window(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise OrdersPaginationUnstableError("ShipHero orders pagination repeated order id")
            return [{"id": "complete"}]

    client = UnstableClient()
    assert dsv._fetch_orders_resilient(client, "2026-11-02", "s", "u", 100) == [{"id": "complete"}]
    assert len(client.calls) == 2
    assert client.calls[0] == client.calls[1]
    assert client.calls[0]["since_iso"] == "s"
    assert client.calls[0]["until_iso"] == "u"
    assert waits == [30]
    assert cleared == ["previous"]


def test_fetch_orders_stops_after_three_repeated_order_scans(monkeypatch) -> None:
    waits = []
    cleared = []
    monkeypatch.setattr(dsv.time, "sleep", waits.append)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: "previous")
    monkeypatch.setattr(dsv, "_clear_watchdog", cleared.append)

    class AlwaysUnstableClient:
        calls = 0

        def fetch_orders_window(self, **kwargs):
            self.calls += 1
            raise OrdersPaginationUnstableError("ShipHero orders pagination repeated order id")

    client = AlwaysUnstableClient()
    with pytest.raises(OrdersPaginationUnstableError, match="repeated order id"):
        dsv._fetch_orders_resilient(client, "2026-11-02", "s", "u", 100)
    assert client.calls == 3
    assert waits == [30, 30]
    assert cleared == ["previous"]


def test_fetch_orders_resilient_does_not_restart_after_network_exhaustion(monkeypatch) -> None:
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: "previous")
    monkeypatch.setattr(dsv.time, "sleep", lambda _s: None)
    cleared = []
    monkeypatch.setattr(dsv, "_clear_watchdog", cleared.append)
    calls = {"n": 0}

    class FlakyClient:
        def fetch_orders_window(
            self, since_iso, warehouse_id=None, max_pages=0, until_iso=None, progress=None
        ):
            calls["n"] += 1
            raise RuntimeError("ShipHero network error after 6 retries")

    with pytest.raises(RuntimeError, match="network error"):
        dsv._fetch_orders_resilient(FlakyClient(), "2026-03-01", "s", "u", 10)
    assert calls["n"] == 1
    assert cleared == ["previous"]


def test_fetch_orders_resilient_does_not_restart_a_day_after_credit_exhaustion(monkeypatch):
    """A failed page must not cause every completed page of the day to be fetched again."""
    calls = []
    waits = []
    cleared = []
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _seconds: "previous")
    monkeypatch.setattr(dsv, "_clear_watchdog", cleared.append)
    monkeypatch.setattr(dsv.time, "sleep", waits.append)

    class CreditExhaustedClient:
        def fetch_orders_window(self, **kwargs):
            calls.append(kwargs)
            raise RuntimeError("ShipHero GraphQL not enough credits")

    with pytest.raises(RuntimeError, match="^ShipHero GraphQL not enough credits$"):
        dsv._fetch_orders_resilient(CreditExhaustedClient(), "2026-11-01", "since", "until", 100)

    assert len(calls) == 1
    assert waits == []
    assert cleared == ["previous"]


def _graphql_response(payload):
    response = requests.Response()
    response.status_code = 200
    response.headers["Content-Type"] = "application/json"
    response._content = json.dumps(payload).encode()
    return response


def _credit_error(message="There are not enough credits to perform the operation"):
    return _graphql_response(
        {
            "errors": [
                {
                    "message": message + ": private-provider-detail",
                    "code": 30,
                    "time_remaining": "17 seconds",
                }
            ]
        }
    )


def test_real_client_credit_retry_is_bounded_and_sanitized(monkeypatch, caplog):
    monkeypatch.setattr(
        "based_inventory.shiphero.requests.post", lambda *_a, **_kw: _credit_error()
    )
    waits = []
    monkeypatch.setattr(dsv.time, "sleep", waits.append)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _: None)

    with pytest.raises(RuntimeError, match="^ShipHero GraphQL not enough credits$") as caught:
        dsv._fetch_orders_resilient(
            ShipHeroClient(token="private-token"), "2026-11-01", "since", "until", 100
        )

    assert waits == [18] * 12
    assert "private-provider-detail" not in str(caught.value) + caplog.text
    assert "private-token" not in str(caught.value) + caplog.text


@pytest.mark.parametrize(
    "message",
    [
        "operation requires too many credits",
        "operation requires too many credits; not enough credits",
    ],
)
def test_real_client_oversized_query_does_not_get_refill_retries(monkeypatch, message):
    monkeypatch.setattr(
        "based_inventory.shiphero.requests.post", lambda *_a, **_kw: _credit_error(message)
    )
    waits = []
    monkeypatch.setattr(dsv.time, "sleep", waits.append)
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _: None)

    with pytest.raises(RuntimeError, match="^ShipHero GraphQL credits limit$"):
        dsv._fetch_orders_resilient(
            ShipHeroClient(token="private-token"), "2026-11-01", "since", "until", 100
        )
    assert waits == []


@pytest.mark.parametrize(
    "message",
    [
        "ShipHero GraphQL errors: [{'message': 'bad field', 'code': 1}]",
        "ShipHero GraphQL errors: [{'message': 'permission denied', 'code': 5}]",
        "ShipHero GraphQL errors: [{'message': 'operation requires too many credits', 'code': 30}]",
    ],
)
def test_fetch_orders_resilient_does_not_retry_permanent_graphql_errors(monkeypatch, message):
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: "prior-handler")
    cleared = []
    waits = []
    monkeypatch.setattr(dsv, "_clear_watchdog", cleared.append)
    monkeypatch.setattr(dsv.time, "sleep", waits.append)

    class InvalidQueryClient:
        def fetch_orders_window(self, **kwargs):
            raise RuntimeError(message)

    with pytest.raises(RuntimeError) as caught:
        dsv._fetch_orders_resilient(InvalidQueryClient(), "2026-11-01", "since", "until", 100)

    assert str(caught.value) == message
    assert waits == []
    assert cleared == ["prior-handler"]


def test_fetch_orders_resilient_does_not_restart_after_watchdog_timeout(monkeypatch) -> None:
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: None)  # don't arm a real SIGALRM in tests
    monkeypatch.setattr(dsv, "_clear_watchdog", lambda _p: None)
    monkeypatch.setattr(dsv.time, "sleep", lambda _s: None)
    calls = {"n": 0}

    class HangingClient:
        def fetch_orders_window(
            self, since_iso, warehouse_id=None, max_pages=0, until_iso=None, progress=None
        ):
            calls["n"] += 1
            raise dsv._FetchTimeoutError("per-day fetch watchdog fired")

    with pytest.raises(dsv._FetchTimeoutError, match="watchdog"):
        dsv._fetch_orders_resilient(HangingClient(), "2026-03-01", "s", "u", 10)
    assert calls["n"] == 1


def test_fetch_orders_resilient_propagates_non_network_error(monkeypatch) -> None:
    monkeypatch.setattr(dsv, "_set_watchdog", lambda _s: None)
    monkeypatch.setattr(dsv, "_clear_watchdog", lambda _p: None)
    monkeypatch.setattr(dsv.time, "sleep", lambda _s: None)

    class BadQueryClient:
        def fetch_orders_window(
            self, since_iso, warehouse_id=None, max_pages=0, until_iso=None, progress=None
        ):
            raise RuntimeError("ShipHero GraphQL errors: [{'message': 'bad field'}]")

    try:
        dsv._fetch_orders_resilient(BadQueryClient(), "2026-03-01", "s", "u", 10)
        raise AssertionError("expected the GraphQL error to propagate")
    except RuntimeError as e:
        assert "GraphQL" in str(e)


# --- additive until_iso bound on the reused fetcher --------------------------
def test_fetch_orders_window_until_iso_is_upper_bound(monkeypatch) -> None:
    client = ShipHeroClient(token="x")
    captured: dict = {}

    def fake_execute(query, variables=None, retries=6):
        captured.update(variables or {})
        return {
            "data": {
                "orders": {
                    "data": {"total_count": 0, "edges": [], "pageInfo": {"hasNextPage": False}}
                }
            }
        }

    monkeypatch.setattr(client, "_execute", fake_execute)
    client.fetch_orders_window(since_iso="2026-03-01T00:00:00", until_iso="2026-03-02T00:00:00")
    assert captured["since"] == "2026-03-01T00:00:00"
    assert captured["until"] == "2026-03-02T00:00:00"


def test_fetch_orders_window_defaults_until_to_now(monkeypatch) -> None:
    client = ShipHeroClient(token="x")
    captured: dict = {}

    def fake_execute(query, variables=None, retries=6):
        captured.update(variables or {})
        return {
            "data": {
                "orders": {
                    "data": {"total_count": 0, "edges": [], "pageInfo": {"hasNextPage": False}}
                }
            }
        }

    monkeypatch.setattr(client, "_execute", fake_execute)
    client.fetch_orders_window(since_iso="2026-03-01T00:00:00")
    # No explicit upper bound -> a concrete 'YYYY-MM-DDTHH:MM:SS' now-timestamp.
    assert len(captured["until"]) == 19
    assert captured["until"] > captured["since"]


def test_daily_default_uses_source_count_page_budget():
    args = dsv.build_arg_parser().parse_args([])
    assert args.max_pages is None
    assert dsv.build_arg_parser().parse_args(["--max-pages", "7"]).max_pages == 7
