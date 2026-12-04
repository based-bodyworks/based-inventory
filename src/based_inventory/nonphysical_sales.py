"""Correct physical unit history while preserving the original delivery evidence."""

import re
from contextlib import ExitStack
from datetime import UTC, date, datetime, timedelta
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from based_inventory.all_channel_report import build_sales_workbook, render_sales_report
from based_inventory.all_channel_sales import (
    NONPHYSICAL_SHOPIFY_SKUS,
    SalesDay,
    decode_source_proof,
    encode_proof,
    nonphysical_units,
)
from based_inventory.sales_report_archive import SalesReportArchive, SalesReportPackage

_WORKBOOK_STAMP = re.compile(rb"(<dcterms:(created|modified)\b[^>]*>)[^<]+(</dcterms:\2>)")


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


def _replacement(original, history):
    current = history[original.day]
    if len(history) != 7 or not all(record.complete for record in history.values()):
        raise ValueError("Seven complete source days are required")
    if any(record.timezone != current.timezone for record in history.values()):
        raise ValueError("Sales history has mixed reporting timezones")
    workbook = build_sales_workbook(current, history, original.merchant)
    return SalesReportPackage(
        day=original.day,
        capture_id=current.capture_id,
        history_ids={str(day): record.capture_id for day, record in history.items()},
        summary=render_sales_report(current, history, original.merchant),
        report=_stable_workbook(workbook, original.day),
        merchant=original.merchant,
    )


def _stable_workbook(content, day):
    """Make a correction preview and apply produce the same workbook bytes."""
    output = BytesIO()
    stamp = f"{day}T00:00:00Z".encode()
    with ZipFile(BytesIO(content)) as source, ZipFile(output, "w") as destination:
        for name in source.namelist():
            data = source.read(name)
            if name == "docProps/core.xml":
                data, count = _WORKBOOK_STAMP.subn(lambda match: match[1] + stamp + match[3], data)
                if count != 2:
                    raise ValueError("Correction workbook is missing its date metadata")
            destination.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
    return output.getvalue()


def _package_record(package):
    return {"version_id": package.version_id, "payload": package.payload()}


def _verified_deliveries(storage, archive, package):
    receipts = {}
    for row in storage._connection.execute(
        "SELECT archive_key, payload FROM daily_velocity_archive WHERE archive_key LIKE %s",
        (f"all-channel-delivery:{package.day}:%",),
    ).fetchall():
        channel = row["payload"].get("channel")
        if not channel or row["archive_key"] != f"all-channel-delivery:{package.day}:{channel}":
            raise ValueError(f"Saved delivery is unresolved for {package.day}")
        receipt = archive.delivery_store(package, channel).receipts(package.version_id)
        if receipt.get("slack", {}).get("status") != "verified":
            raise ValueError(f"Saved delivery is unresolved for {package.day}")
        receipts[channel] = receipt["slack"]
    return receipts


def reconcile_saved_window(storage, expected, *, apply=False, reviewed=None):
    """Correct two consecutive source dates without invalidating delivered workbooks.

    For an unsent date, replace the report. For a delivered date, keep its exact
    report and receipt in place and stage the revised workbook in the audit.
    This operation does not send a report or publish any workbook views.
    """
    days = sorted(expected)
    if len(days) != 2 or days[1] - days[0] != timedelta(days=1):
        raise ValueError("A correction window requires two consecutive dates")
    connection = storage._connection
    if connection is None or (apply and storage.read_only):
        raise ValueError("Correction requires PostgreSQL and writes must be authorized to apply")
    archive = SalesReportArchive(storage)
    originals, corrected, deliveries = {}, {}, {}
    with ExitStack() as locks:
        for offset in range(8):
            locks.enter_context(storage.lock(days[0] + timedelta(days=offset)))
        locks.enter_context(connection.transaction())
        for day in days:
            old = archive.latest_day(day)
            package = archive.latest_package(day)
            if (
                old is None
                or package is None
                or (old.capture_id, package.version_id) != expected[day]
            ):
                raise ValueError(
                    f"Saved source or package differs from expected correction for {day}"
                )
            if old.capture_id != package.capture_id:
                raise ValueError(f"A correction already exists for {day}")
            deliveries[day] = _verified_deliveries(storage, archive, package)
            originals[day] = package
            corrected[day] = correct_digital_gift(old)

        dependents = set()
        for day in days:
            for row in connection.execute(
                "SELECT payload->'payload'->>'day' AS day FROM daily_velocity_archive "
                "WHERE archive_key LIKE 'sales-package:%%' "
                "AND payload->'payload'->'history_ids'->>%s = %s",
                (str(day), expected[day][0]),
            ).fetchall():
                dependents.add(date.fromisoformat(row["day"]))
        for day in sorted(dependents.difference(days)):
            package = archive.latest_package(day)
            if package is None or not _verified_deliveries(storage, archive, package):
                raise ValueError(f"A dependent report for {day} has no verified delivery")

        replacements = {}
        for day in days:
            history = archive.window(day)
            history.update({key: corrected[key] for key in days if key <= day})
            replacements[day] = _replacement(originals[day], history)
        if not apply:
            return replacements
        if reviewed != {day: package.version_id for day, package in replacements.items()}:
            raise ValueError("The reviewed replacement package IDs do not match the correction")

        audits = {}
        for day in days:
            capture_id = expected[day][0]
            audit_key = f"sales-correction:{day}:{capture_id}"
            if storage._read(audit_key) is not None:
                raise ValueError(f"Correction audit already exists for {day}")
            replacement = replacements[day]
            audit = {
                "reason": "Verified Shopify digital Mystery Gift reveal ships no physical product",
                "corrected_at": datetime.now(UTC).isoformat(),
                "original_source": storage._read(f"sales-day:{day}"),
                "original_package": _package_record(originals[day]),
                "replacement_capture": replacement.capture_id,
                "replacement_package": replacement.version_id,
                "staged_package": _package_record(replacement) if deliveries[day] else None,
                "deliveries": deliveries[day],
            }
            storage._write(audit_key, audit, once=True)
            audits[day] = (audit_key, audit)
            storage._write(
                f"sales-day:{day}",
                {"capture_id": replacement.capture_id, "payload": corrected[day].payload()},
            )
            if not deliveries[day]:
                storage._write(f"sales-package:{day}", _package_record(replacement))
        for day in days:
            key, audit = audits[day]
            expected_package = originals[day] if deliveries[day] else replacements[day]
            if (
                storage._read(key) != audit
                or archive.latest_day(day) != corrected[day]
                or archive.latest_package(day) != expected_package
                or _verified_deliveries(storage, archive, expected_package) != deliveries[day]
            ):
                raise ValueError(f"Corrected sales package failed readback for {day}")
        return replacements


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
        new = _replacement(package, history)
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
            storage._write(f"sales-package:{day}", _package_record(new))
            assert archive.latest_package(day).version_id == new.version_id
        return new
