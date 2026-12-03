"""Narrow, proof-preserving correction of an unsent digital gift capture."""

from contextlib import ExitStack
from datetime import UTC, datetime, timedelta

from based_inventory.all_channel_report import build_sales_workbook, render_sales_report
from based_inventory.all_channel_sales import (
    NONPHYSICAL_SHOPIFY_SKUS,
    SalesDay,
    decode_source_proof,
    encode_proof,
    nonphysical_units,
)
from based_inventory.sales_report_archive import SalesReportArchive, SalesReportPackage


def correct_digital_gift(current):
    payload = current.payload()
    source = payload["sources"]["Shopify"]
    expected_issues = [f"Unmapped physical SKU: {sku}" for sku in sorted(NONPHYSICAL_SHOPIFY_SKUS)]
    if source.get("issues") != expected_issues or "excluded_nonphysical_listing_units" in source:
        raise ValueError("Capture is not eligible or is already corrected")
    proof = decode_source_proof(source)
    excluded = nonphysical_units(proof["rows"], "Shopify")
    removed = sum(
        row["units"] for row in source["normalized_rows"] if row["sku"] in NONPHYSICAL_SHOPIFY_SKUS
    )
    if not excluded or excluded != removed:
        raise ValueError("Digital gift raw rows and normalized rows do not reconcile")
    proof.update(
        excluded_nonphysical_listing_units=excluded,
        nonphysical_shopify_skus=sorted(NONPHYSICAL_SHOPIFY_SKUS),
    )
    source["raw_proof_gzip"], source["raw_sha256"] = encode_proof(proof)
    source["excluded_nonphysical_listing_units"] = excluded
    source["normalized_rows"] = [
        row for row in source["normalized_rows"] if row["sku"] not in NONPHYSICAL_SHOPIFY_SKUS
    ]
    source["component_units"] -= excluded
    source["issues"] = []
    payload["rows"] = [
        row
        for row in payload["rows"]
        if not (row["channel"] == "Shopify" and row["sku"] in NONPHYSICAL_SHOPIFY_SKUS)
    ]
    corrected = SalesDay.from_payload(payload)
    if not corrected.complete:
        raise ValueError("Other source issues remain")
    return corrected


def reconcile_unsent(storage, day, expected_capture, expected_package, *, apply=False):
    """Require PostgreSQL, exact old identities, no receipt, and one transaction.

    The normal reporter uses this same day lock while reserving/uploading Slack.
    All receipt states and all channels block this operation, including pending
    uploads. Original sources, package bytes and history are retained verbatim.
    """
    connection = storage._connection
    if connection is None or storage.read_only:
        raise ValueError("Correction requires writable PostgreSQL")
    with ExitStack() as locks:
        # Any of these report dates can include this source in its seven-day
        # history. Exclude their collectors/freezers before checking dependents.
        for offset in range(7):
            locks.enter_context(storage.lock(day + timedelta(days=offset)))
        locks.enter_context(connection.transaction())
        archive = SalesReportArchive(storage)
        old = archive.latest_day(day)
        package = archive.latest_package(day)
        if (
            old is None
            or package is None
            or old.capture_id != expected_capture
            or package.version_id != expected_package
        ):
            raise ValueError("Saved source or package differs from expected correction")
        receipts = connection.execute(
            "SELECT archive_key FROM daily_velocity_archive WHERE archive_key LIKE %s",
            (f"all-channel-delivery:{day}:%",),
        ).fetchall()
        if receipts:
            raise ValueError("A Slack receipt exists; correction is prohibited")
        # Do not silently invalidate any other day's already frozen package.
        dependents = connection.execute(
            "SELECT archive_key FROM daily_velocity_archive WHERE archive_key LIKE 'sales-package:%%' "
            "AND archive_key <> %s AND payload->'payload'->'history_ids'->>%s = %s",
            (f"sales-package:{day}", str(day), expected_capture),
        ).fetchall()
        if dependents:
            raise ValueError("Another frozen report depends on this source")
        corrected = correct_digital_gift(old)
        history = archive.window(day)
        history[day] = corrected
        if len(history) != 7 or not all(record.complete for record in history.values()):
            raise ValueError("Seven complete source days are required")
        new = SalesReportPackage(
            day=day,
            capture_id=corrected.capture_id,
            history_ids={str(key): value.capture_id for key, value in history.items()},
            summary=render_sales_report(corrected, history, package.merchant),
            report=build_sales_workbook(corrected, history, package.merchant),
            merchant=package.merchant,
        )
        if apply:
            audit_key = f"sales-correction:{day}:{expected_capture}"
            if storage._read(audit_key) is not None:
                raise ValueError("Correction audit already exists")
            storage._write(
                audit_key,
                {
                    "reason": "Verified Shopify digital Mystery Gift reveal ships no physical product",
                    "corrected_at": datetime.now(UTC).isoformat(),
                    "original_source": storage._read(f"sales-day:{day}"),
                    "original_package": storage._read(f"sales-package:{day}"),
                    "replacement_capture": corrected.capture_id,
                    "replacement_package": new.version_id,
                },
                once=True,
            )
            storage._write(
                f"sales-day:{day}",
                {"capture_id": corrected.capture_id, "payload": corrected.payload()},
            )
            storage._write(
                f"sales-package:{day}", {"version_id": new.version_id, "payload": new.payload()}
            )
            assert archive.latest_package(day).version_id == new.version_id
        return new
