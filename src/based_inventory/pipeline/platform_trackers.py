"""Publish saved sales workbooks to dedicated, strictly owned tracker tabs.

Warehouse-only history, canonical formulas and stock-cover demand are untouched.
No sales collection or Slack publication happens in this module.
"""

from __future__ import annotations

import io
import math
from datetime import date
from time import sleep, time

import openpyxl

from .google_api import DYNAMIC_ID, ERP_ID
from .models import canonical, digest

# Fixed identities are checked by both ID and title before every write.
TABS = tuple(
    (file, first_id + offset, title, source)
    for file, first_id in ((DYNAMIC_ID, 1740410295), (ERP_ID, 1740410298))
    for offset, (title, source) in enumerate(
        (
            ("Daily SKU Sales", "SKU Velocity"),
            ("Daily Sales Sources", "Sources"),
            ("Daily Sales Methods", "Methods"),
        )
    )
)
CURSOR = "platform-tracker-current"
LOCK_DAY = date(1970, 1, 2)
MAX_ROWS = 5000
MAX_COLUMNS = 10
# Sheets documents up to 180 seconds to process a request. Allow another
# minute for transit if the client times out or the process is interrupted.
WRITE_SETTLE_SECONDS = 240


def _normalize(rows):
    result = [["" if value is None else value for value in row] for row in rows]
    for row in result:
        while row and row[-1] in ("", None):
            row.pop()
    while result and not result[-1]:
        result.pop()
    return result


def _digest(rows):
    return digest(canonical(_normalize(rows)))


def build_views(package, *, corrected=False):
    """Use exact saved workbook cells, including n/a and source qualifications."""
    title = "BASED saved daily sales report"
    scope = "Exact saved Slack workbook values. Warehouse stock cover uses its separate warehouse source."
    if corrected:
        title = "BASED corrected daily sales report"
        scope = (
            "This report uses the audited sales correction. "
            "The original Slack workbook is preserved. Warehouse stock cover uses its separate warehouse source."
        )
    book = openpyxl.load_workbook(io.BytesIO(package.report), data_only=False, read_only=True)
    try:
        if set(book.sheetnames) != {"SKU Velocity", "Sources", "Methods"}:
            raise ValueError("Unexpected frozen sales workbook sheets")
        result = {}
        for name in book.sheetnames:
            sheet = book[name]
            if sheet.max_row + 5 > MAX_ROWS or sheet.max_column > MAX_COLUMNS:
                raise ValueError("Frozen sales workbook exceeds tracker view limits")
            rows = []
            for row in sheet:
                values = []
                for cell in row:
                    value = cell.value
                    if cell.data_type in {"f", "e"}:
                        raise ValueError("Frozen sales workbook contains a formula or error")
                    if value is not None and not isinstance(value, str | int | float | bool):
                        raise ValueError("Unexpected frozen sales cell type")
                    if isinstance(value, float) and not math.isfinite(value):
                        raise ValueError("Invalid frozen sales number")
                    values.append(value)
                rows.append(values)
            result[name] = _normalize(
                [
                    [title],
                    ["Reporting date", str(package.day), "Report version", package.version_id],
                    ["Workbook SHA-256", digest(package.report)],
                    ["Scope", scope],
                    [],
                    *rows,
                ]
            )
        return result
    finally:
        book.close()


def _plan_key(day, version_id):
    return f"platform-tracker-plan:{day}:{version_id}"


def _plan(storage, package, supersedes):
    key = _plan_key(package.day, package.version_id)
    candidate = {
        "day": str(package.day),
        "version_id": package.version_id,
        "views": build_views(package, corrected=supersedes is not None),
    }
    if supersedes is not None:
        candidate["supersedes"] = supersedes
    saved = storage._read(key)
    if saved is not None and saved != candidate:
        raise ValueError("Frozen platform tracker plan changed")
    return key, candidate


def publish_views(storage, package, google, *, slack_channel=None, correction_version=None):
    """Reconcile partial writes under one cross-date lock without hiding edits."""
    with storage.lock(LOCK_DAY):
        cursor = storage._read(CURSOR)
        if cursor and date.fromisoformat(cursor["day"]) > package.day:
            raise ValueError("A later report owns the platform tracker views")
        package, supersedes = _select_package(
            storage, package, cursor, slack_channel, correction_version
        )
        key, plan = _plan(storage, package, supersedes)
        same_day = cursor is not None and cursor["day"] == str(package.day)
        if supersedes is not None:
            original_verified = (
                same_day
                and cursor["version_id"] == supersedes
                and cursor["status"] == "verified"
                and cursor.get("supersedes") is None
            )
            correction_started = (
                same_day
                and cursor["version_id"] == package.version_id
                and cursor.get("supersedes") == supersedes
            )
            if not (original_verified or correction_started):
                raise ValueError(
                    "The audited correction must replace its verified original tracker version"
                )
        elif same_day and (
            cursor["version_id"] != package.version_id or cursor.get("supersedes") is not None
        ):
            raise ValueError("A different report already owns this tracker date")
        remaining = (cursor or {}).get("unresolved_write_until", 0) - time()
        if remaining > 0:
            sleep(remaining)
        previous = (cursor or {}).get("destinations", {})
        pending_views = {}
        if cursor and cursor["status"] == "pending" and not same_day:
            pending_plan = storage._read(_plan_key(cursor["day"], cursor["version_id"]))
            if (
                pending_plan is None
                or pending_plan["day"] != cursor["day"]
                or pending_plan["version_id"] != cursor["version_id"]
                or pending_plan.get("supersedes") != cursor.get("supersedes")
            ):
                raise ValueError("Pending platform tracker plan is missing or differs")
            pending_views = pending_plan["views"]
        current = {}
        # Read every destination before creating a tab or changing any value.
        for file, tab_id, title, source in TABS:
            identity = f"{file}:{tab_id}"
            actual = google.platform_read(file, tab_id, title)
            wanted = plan["views"][source]
            actual_hash = _digest(actual or [])
            prior_hash = previous.get(identity)
            known_hashes = {_digest(wanted), prior_hash}
            if source in pending_views:
                # A prior write may have landed before its response was lost.
                known_hashes.add(_digest(pending_views[source]))
            if actual is None:
                if prior_hash and prior_hash != _digest([]):
                    raise ValueError("A previously verified platform tab is missing")
            elif actual_hash not in known_hashes:
                raise ValueError("Platform sales changed outside the saved publication plan")
            current[identity] = actual_hash
        storage._write(key, plan, once=True)
        if storage._read(key) != plan:
            raise ValueError("Platform tracker plan was not saved")
        # Persist the date fence and exact intent before the first provider write.
        state = {
            "day": str(package.day),
            "version_id": package.version_id,
            "status": "pending",
            "destinations": current.copy(),
        }
        if supersedes is not None:
            state["supersedes"] = supersedes
        storage._write(CURSOR, state)

        def record_write_attempt():
            state["unresolved_write_until"] = time() + WRITE_SETTLE_SECONDS
            storage._write(CURSOR, state)

        for file, tab_id, title, source in TABS:
            identity = f"{file}:{tab_id}"
            wanted = plan["views"][source]
            expected_hash = _digest(wanted)
            if current[identity] != expected_hash:
                before = google.platform_read(file, tab_id, title)
                if _digest(before or []) != current[identity]:
                    raise ValueError("Platform sales changed outside the saved publication plan")
                google.platform_write(file, tab_id, title, wanted, before_send=record_write_attempt)
            actual = google.platform_read(file, tab_id, title)
            if actual is None or _digest(actual) != expected_hash:
                raise ValueError("Native platform tracker readback differs from frozen report")
            state.pop("unresolved_write_until", None)
            state["destinations"][identity] = expected_hash
            storage._write(CURSOR, state)
        state["status"] = "verified"
        storage._write(CURSOR, state)
        verify_views(storage, package, google, supersedes=supersedes)
        return package.version_id


def verify_views(storage, package, google, *, supersedes=None):
    """Read-only provider verification, independent of success receipts."""
    key, plan = _plan(storage, package, supersedes)
    if storage._read(key) != plan:
        raise ValueError("Platform tracker saved plan is missing or differs")
    state = storage._read(CURSOR)
    if not state or any(
        state.get(k) != v
        for k, v in {
            "day": str(package.day),
            "version_id": package.version_id,
            "status": "verified",
            "supersedes": supersedes,
        }.items()
    ):
        raise ValueError("Platform tracker version is missing or differs")
    for file, tab_id, title, source in TABS:
        actual = google.platform_read(file, tab_id, title)
        expected_hash = _digest(plan["views"][source])
        if (
            actual is None
            or _digest(actual) != expected_hash
            or state["destinations"].get(f"{file}:{tab_id}") != expected_hash
        ):
            raise ValueError("Native platform tracker readback differs from frozen report")


def report_inputs(storage, day, slack):
    from based_inventory.all_channel_sales import decode_source_proof
    from based_inventory.sales_report_archive import SalesReportArchive

    archive = SalesReportArchive(storage)
    package = archive.latest_package(day)
    if package is None:
        raise ValueError("Today's saved all-channel report is missing")
    if len(package.history_ids) != 7:
        raise ValueError("Seven saved native sales dates are required for tracker cutover")
    receipt = (
        archive.delivery_store(package, slack.channel).receipts(package.version_id).get("slack", {})
    )
    if receipt.get("status") != "verified":
        raise ValueError("Native sales report delivery is not verified")
    slack.verify(receipt["provider_id"], package)
    source = archive.captured_day(day, package.capture_id)
    parsed = decode_source_proof(source.sources["Target"])["parsed"]
    if (
        parsed.get("date") != str(day)
        or parsed.get("safe_to_write") is not True
        or parsed.get("unmapped_products")
    ):
        raise ValueError("Saved Target source is not safe for tracker publication")
    return package, parsed


def _audited_correction(storage, original, channel, version_id):
    from based_inventory.sales_report_archive import SalesReportArchive, SalesReportPackage

    archive = SalesReportArchive(storage)
    audit = storage._read(f"sales-correction:{original.day}:{original.capture_id}") or {}
    saved = audit.get("staged_package")
    delivery = archive.delivery_store(original, channel).receipts(original.version_id).get("slack")
    if (
        not isinstance(saved, dict)
        or saved.get("version_id") != version_id
        or audit.get("replacement_package") != version_id
        or audit.get("original_package")
        != {"version_id": original.version_id, "payload": original.payload()}
        or (delivery or {}).get("status") != "verified"
        or audit.get("deliveries", {}).get(channel) != delivery
    ):
        raise ValueError(
            "The requested version is not an audited correction of this delivered report"
        )
    package = SalesReportPackage.from_payload(saved["payload"])
    if (
        package.day != original.day
        or package.version_id != version_id
        or package.capture_id != audit.get("replacement_capture")
    ):
        raise ValueError("Saved tracker correction differs from its audit")
    window = archive.window(package.day)
    if (
        len(window) != 7
        or any(not source.complete for source in window.values())
        or len({source.timezone for source in window.values()}) != 1
        or package.history_ids != {str(day): source.capture_id for day, source in window.items()}
    ):
        raise ValueError(
            "Audited tracker correction does not use seven complete current source days"
        )
    return package


def _select_package(storage, original, cursor, channel, correction_version):
    if (
        correction_version is None
        and cursor
        and cursor["day"] == str(original.day)
        and cursor.get("supersedes") == original.version_id
    ):
        correction_version = cursor["version_id"]
    if correction_version is None:
        return original, None
    return (
        _audited_correction(storage, original, channel, correction_version),
        original.version_id,
    )


def check_or_publish(location, day, google, slack, *, publish=False, correction_version=None):
    """Join the frozen native report and its views, without collecting or sending."""
    from based_inventory.velocity_archive import VelocityArchive

    from .runner import require_writes

    if publish:
        require_writes()
    elif correction_version is not None:
        raise ValueError("Selecting a new tracker correction requires publishing")
    with VelocityArchive(location, read_only=not publish) as storage:
        package, _ = report_inputs(storage, day, slack)
        if publish:
            return publish_views(
                storage,
                package,
                google,
                slack_channel=slack.channel,
                correction_version=correction_version,
            )
        package, supersedes = _select_package(
            storage, package, storage._read(CURSOR), slack.channel, correction_version=None
        )
        verify_views(storage, package, google, supersedes=supersedes)
        return package.version_id
