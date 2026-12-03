"""Verified exact identities that do not ship physical products."""

# Shopify Admin readback 2026-12-03: product 15570163990757, variant
# 68472459952357. Account gift reveal, requiresShipping=false, tracked=false.
# Exact identity only: do not infer nonphysical status from names or prices.
NONPHYSICAL_SHOPIFY_SKUS = frozenset({"BASED-HOLIDAY-GIFT-DIGITAL"})


def is_nonphysical_sale(sku, channel):
    return channel == "Shopify" and str(sku or "").strip() in NONPHYSICAL_SHOPIFY_SKUS


def physical_sales_rows(rows):
    return tuple(row for row in rows if not is_nonphysical_sale(row.sku, row.channel))
