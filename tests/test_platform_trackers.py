import io
from datetime import date

import openpyxl
import pytest

from based_inventory.pipeline.models import digest
from based_inventory.pipeline.platform_trackers import (
    TABS,
    build_views,
    publish_views,
    verify_views,
)
from based_inventory.sales_report_archive import SalesReportPackage
from based_inventory.velocity_archive import VelocityArchive


def package(day=date(2026, 11, 18), *, units=42, average="n/a"):
    book = openpyxl.Workbook()
    book.remove(book.active)
    for title in ("SKU Velocity", "Sources", "Methods"):
        sheet = book.create_sheet(title)
        sheet.append(["Meaning", "Units"])
        sheet.append(["Amazon includes FBA", units])
        sheet.append(
            ["Seven-day average" if average != "n/a" else "Missing history average", average]
        )
    buffer = io.BytesIO()
    book.save(buffer)
    return SalesReportPackage(
        day, "a" * 64, {str(day): "a" * 64}, "Saved report", buffer.getvalue()
    )


class Google:
    def __init__(self):
        self.tabs = {}
        self.writes = []
        self.fail_after = None

    def platform_read(self, file, tab_id, title):
        current = self.tabs.get((file, tab_id))
        if current and current[0] != title:
            raise ValueError("Unexpected tab identity")
        return current[1] if current else None

    def platform_write(self, file, tab_id, title, rows, *, before_send=None):
        if before_send:
            before_send()
        self.tabs[file, tab_id] = (title, rows)
        self.writes.append((file, tab_id))
        if self.fail_after == len(self.writes):
            raise RuntimeError("Lost response after provider accepted write")


@pytest.fixture(autouse=True)
def tracker_clock(monkeypatch):
    from based_inventory.pipeline import platform_trackers

    class Clock:
        now = 1000

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    monkeypatch.setattr(platform_trackers, "time", lambda: clock.now, raising=False)
    monkeypatch.setattr(platform_trackers, "sleep", clock.sleep, raising=False)
    return clock


def test_views_copy_exact_workbook_cells_and_bind_package_identity():
    report = package()
    views = build_views(report)
    assert set(views) == {"SKU Velocity", "Sources", "Methods"}
    for rows in views.values():
        assert report.version_id in rows[1]
        assert digest(report.report) in rows[2]
        assert rows[5:] == [
            ["Meaning", "Units"],
            ["Amazon includes FBA", 42],
            ["Missing history average", "n/a"],
        ]


def test_retries_do_not_rewrite_verified_views_and_monitor_reads_live(tmp_path):
    google = Google()
    with VelocityArchive(tmp_path) as storage:
        report = package()
        publish_views(storage, report, google)
        assert len(google.writes) == 6
        publish_views(storage, report, google)
        assert len(google.writes) == 6
        verify_views(storage, report, google)
        key = next(iter(google.tabs))
        google.tabs[key][1][6][1] = 999
        with pytest.raises(ValueError, match="differs"):
            verify_views(storage, report, google)
        with pytest.raises(ValueError, match="outside"):
            publish_views(storage, report, google)


def test_lost_response_reconciles_same_values_and_blocks_older_day(tmp_path):
    google = Google()
    google.fail_after = 2
    with VelocityArchive(tmp_path) as storage:
        report = package()
        with pytest.raises(RuntimeError):
            publish_views(storage, report, google)
        google.fail_after = None
        publish_views(storage, report, google)
        verify_views(storage, report, google)
        assert len(google.writes) == 6
        with pytest.raises(ValueError, match="later"):
            publish_views(storage, package(date(2026, 11, 17)), google)
        assert len(google.writes) == 6


def test_formula_workbook_and_existing_foreign_tab_rejected_before_writes(tmp_path):
    report = package()
    book = openpyxl.load_workbook(io.BytesIO(report.report))
    book["Methods"]["A2"] = "=1+1"
    output = io.BytesIO()
    book.save(output)
    from dataclasses import replace

    with pytest.raises(ValueError, match="formula"):
        build_views(replace(report, report=output.getvalue()))
    google = Google()
    file, tab_id, title, _ = TABS[-1]
    google.tabs[file, tab_id] = ("Owner sheet", [["preserve"]])
    with VelocityArchive(tmp_path) as storage, pytest.raises(ValueError):
        publish_views(storage, report, google)
    assert not google.writes


def test_join_uses_saved_report_checks_slack_and_readonly_mode(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import timedelta

    from based_inventory.pipeline.platform_trackers import check_or_publish
    from based_inventory.sales_report_archive import SalesReportArchive
    from tests.test_all_channel_sales import model

    report = package()
    with VelocityArchive(tmp_path) as storage:
        archive = SalesReportArchive(storage)
        records = []
        from based_inventory.all_channel_sales import SalesDay, decode_source_proof, encode_proof

        for i in range(7):
            payload = model(day=report.day - timedelta(days=i)).payload()
            proof = decode_source_proof(payload["sources"]["Target"])
            proof["parsed"]["safe_to_write"] = True
            proof["parsed"]["unmapped_products"] = []
            encoded, identity = encode_proof(proof)
            payload["sources"]["Target"]["raw_proof_gzip"] = encoded
            payload["sources"]["Target"]["raw_sha256"] = identity
            records.append(archive.save_day(SalesDay.from_payload(payload)))
        report = archive.save_package(
            replace(
                report,
                capture_id=records[0].capture_id,
                history_ids={str(record.day): record.capture_id for record in records},
            )
        )
        delivery = archive.delivery_store(report, "C_TEST")
        delivery.record_receipt(
            report.version_id, "slack", digest(report.report), "F_TEST", status="pending"
        )

    class Slack:
        channel = "C_TEST"

        def verify(self, file_id, saved):
            assert file_id == "F_TEST" and saved.version_id == report.version_id

    google = Google()
    monkeypatch.setenv("PIPELINE_ALLOW_WRITES", "1")
    with pytest.raises(ValueError, match="delivery"):
        check_or_publish(tmp_path, report.day, google, Slack(), publish=True)
    assert not google.writes
    with VelocityArchive(tmp_path) as storage:
        SalesReportArchive(storage).delivery_store(report, "C_TEST").record_receipt(
            report.version_id, "slack", digest(report.report), "F_TEST", status="verified"
        )
    assert (
        check_or_publish(tmp_path, report.day, google, Slack(), publish=True) == report.version_id
    )
    count = len(google.writes)
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    monkeypatch.setenv("PIPELINE_ALLOW_WRITES", "0")
    check_or_publish(tmp_path, report.day, google, Slack())
    assert before == {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    assert len(google.writes) == count
    with pytest.raises(PermissionError):
        check_or_publish(tmp_path, report.day, google, Slack(), publish=True)


def test_readonly_archive_does_not_migrate_or_allow_writes(tmp_path, monkeypatch):
    from unittest.mock import Mock

    connection = Mock()
    connect = Mock(return_value=connection)
    monkeypatch.setattr("based_inventory.velocity_archive.psycopg.connect", connect)
    with VelocityArchive("postgresql://synthetic/test", read_only=True) as storage:
        connection.execute.assert_not_called()
        assert connect.call_args.kwargs["options"] == "-c default_transaction_read_only=on"
        with pytest.raises(PermissionError):
            storage._write("test", {})


@pytest.fixture
def staged_tracker_correction(tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import timedelta

    from based_inventory.all_channel_sales import SalesDay, decode_source_proof, encode_proof
    from based_inventory.nonphysical_sales import correct_digital_gift
    from based_inventory.sales_report_archive import SalesReportArchive
    from tests.test_all_channel_sales import model
    from tests.test_nonphysical_sales import legacy_capture

    current_day = date(2026, 12, 3)
    old_payload = legacy_capture(current_day).payload()
    target = old_payload["sources"]["Target"]
    proof = decode_source_proof(target)
    proof["parsed"].update(safe_to_write=True, unmapped_products=[])
    target["raw_proof_gzip"], target["raw_sha256"] = encode_proof(proof)
    old = SalesDay.from_payload(old_payload)
    corrected = correct_digital_gift(old)
    with VelocityArchive(tmp_path) as storage:
        archive = SalesReportArchive(storage)
        archive.save_day(old)
        for offset in range(1, 7):
            archive.save_day(model(day=current_day - timedelta(days=offset)))
        original = archive.save_package(
            replace(
                package(current_day),
                capture_id=old.capture_id,
                history_ids={
                    str(day): row.capture_id for day, row in archive.window(current_day).items()
                },
            )
        )
        archive.delivery_store(original, "C_TEST").record_receipt(
            original.version_id, "slack", digest(original.report), "F_ORIGINAL"
        )
        staged = replace(
            package(current_day, units=39, average=8.25),
            capture_id=corrected.capture_id,
            history_ids=dict(original.history_ids) | {str(current_day): corrected.capture_id},
        )
        storage._write(
            f"sales-correction:{current_day}:{old.capture_id}",
            {
                "original_source": {"capture_id": old.capture_id, "payload": old.payload()},
                "original_package": {
                    "version_id": original.version_id,
                    "payload": original.payload(),
                },
                "replacement_capture": corrected.capture_id,
                "replacement_package": staged.version_id,
                "staged_package": {"version_id": staged.version_id, "payload": staged.payload()},
                "deliveries": {
                    "C_TEST": {
                        "digest": digest(original.report),
                        "status": "verified",
                        "provider_id": "F_ORIGINAL",
                    }
                },
            },
        )
        storage._write(
            f"sales-day:{current_day}",
            {"capture_id": corrected.capture_id, "payload": corrected.payload()},
        )

    class Slack:
        channel = "C_TEST"

        def verify(self, file_id, saved):
            assert file_id == "F_ORIGINAL" and saved == original

    monkeypatch.setenv("PIPELINE_ALLOW_WRITES", "1")
    return original, staged, Slack(), Google()


def test_exact_audited_correction_updates_both_trackers_and_keeps_original(
    tmp_path, staged_tracker_correction
):
    from based_inventory.pipeline.platform_trackers import check_or_publish
    from based_inventory.sales_report_archive import SalesReportArchive

    original, staged, slack, google = staged_tracker_correction
    assert (
        check_or_publish(tmp_path, original.day, google, slack, publish=True) == original.version_id
    )
    assert len(google.writes) == 6
    with pytest.raises(ValueError, match="audited correction"):
        check_or_publish(
            tmp_path, original.day, google, slack, publish=True, correction_version="0" * 64
        )
    assert len(google.writes) == 6
    assert (
        check_or_publish(
            tmp_path,
            original.day,
            google,
            slack,
            publish=True,
            correction_version=staged.version_id,
        )
        == staged.version_id
    )
    assert len(google.writes) == 12
    for _, rows in google.tabs.values():
        assert rows[0] == ["BASED corrected daily sales report"]
        assert "The original Slack workbook is preserved" in rows[3][1]
        assert rows[6] == ["Amazon includes FBA", 39]
        assert rows[7] == ["Seven-day average", 8.25]
    assert check_or_publish(tmp_path, original.day, google, slack) == staged.version_id
    assert (
        check_or_publish(tmp_path, original.day, google, slack, publish=True) == staged.version_id
    )
    assert len(google.writes) == 12
    with VelocityArchive(tmp_path, read_only=True) as storage:
        archive = SalesReportArchive(storage)
        assert archive.latest_package(original.day) == original
        assert (
            archive.delivery_store(original, "C_TEST").receipts(original.version_id)["slack"][
                "provider_id"
            ]
            == "F_ORIGINAL"
        )


def test_interrupted_correction_reuses_saved_intent_and_older_correction_cannot_replace_newer(
    tmp_path, staged_tracker_correction
):
    from datetime import timedelta

    from based_inventory.pipeline.platform_trackers import check_or_publish

    original, staged, slack, google = staged_tracker_correction
    check_or_publish(tmp_path, original.day, google, slack, publish=True)
    google.fail_after = 8
    with pytest.raises(RuntimeError, match="Lost response"):
        check_or_publish(
            tmp_path,
            original.day,
            google,
            slack,
            publish=True,
            correction_version=staged.version_id,
        )
    with pytest.raises(ValueError, match="version"):
        check_or_publish(tmp_path, original.day, google, slack)
    google.fail_after = None
    assert (
        check_or_publish(tmp_path, original.day, google, slack, publish=True) == staged.version_id
    )
    assert len(google.writes) == 12
    with VelocityArchive(tmp_path) as storage:
        publish_views(storage, package(original.day + timedelta(days=1)), google)
    with pytest.raises(ValueError, match="later report"):
        check_or_publish(
            tmp_path,
            original.day,
            google,
            slack,
            publish=True,
            correction_version=staged.version_id,
        )
    assert len(google.writes) == 18


def test_regular_run_selects_corrected_version_after_lock(
    tmp_path, staged_tracker_correction, monkeypatch
):
    from contextlib import contextmanager

    from based_inventory.pipeline.platform_trackers import LOCK_DAY, check_or_publish

    original, staged, slack, google = staged_tracker_correction
    check_or_publish(tmp_path, original.day, google, slack, publish=True)
    original_lock = VelocityArchive.lock
    overlap = True

    @contextmanager
    def correction_publishes_first(storage, day):
        nonlocal overlap
        if day == LOCK_DAY and overlap:
            overlap = False
            check_or_publish(
                tmp_path,
                original.day,
                google,
                slack,
                publish=True,
                correction_version=staged.version_id,
            )
        with original_lock(storage, day):
            yield

    monkeypatch.setattr(VelocityArchive, "lock", correction_publishes_first)
    assert (
        check_or_publish(tmp_path, original.day, google, slack, publish=True) == staged.version_id
    )
    assert len(google.writes) == 12


def test_next_date_reconciles_pending_correction_without_accepting_owner_edits(
    tmp_path, staged_tracker_correction
):
    from datetime import timedelta

    from based_inventory.pipeline.platform_trackers import check_or_publish

    original, staged, slack, google = staged_tracker_correction
    check_or_publish(tmp_path, original.day, google, slack, publish=True)
    google.fail_after = 8
    with pytest.raises(RuntimeError, match="Lost response"):
        check_or_publish(
            tmp_path,
            original.day,
            google,
            slack,
            publish=True,
            correction_version=staged.version_id,
        )

    next_report = package(original.day + timedelta(days=1))
    with VelocityArchive(tmp_path) as storage:
        file, tab_id, title, _ = TABS[1]
        saved = google.tabs[file, tab_id]
        google.tabs[file, tab_id] = (title, [["Unapproved edit"]])
        with pytest.raises(ValueError, match="outside"):
            publish_views(storage, next_report, google)
        assert len(google.writes) == 8
        google.tabs[file, tab_id] = saved
        # Lose the response before the next report reaches the pending corrected tab.
        google.fail_after = 9
        with pytest.raises(RuntimeError, match="Lost response"):
            publish_views(storage, next_report, google)
        google.fail_after = None
        publish_views(storage, next_report, google)
        verify_views(storage, next_report, google)
    assert len(google.writes) == 14


def test_newer_report_waits_for_delayed_google_write(
    tmp_path, staged_tracker_correction, monkeypatch, tracker_clock
):
    from datetime import timedelta

    from based_inventory.pipeline import platform_trackers

    original, staged, slack, google = staged_tracker_correction
    platform_trackers.check_or_publish(tmp_path, original.day, google, slack, publish=True)
    real_write = google.platform_write
    delayed = []

    def time_out(file, tab_id, title, rows, *, before_send=None):
        if before_send:
            before_send()
        delayed.append((file, tab_id, title, rows))
        raise RuntimeError("Response timed out before write finished")

    monkeypatch.setattr(google, "platform_write", time_out)
    with pytest.raises(RuntimeError, match="timed out"):
        platform_trackers.check_or_publish(
            tmp_path,
            original.day,
            google,
            slack,
            publish=True,
            correction_version=staged.version_id,
        )
    assert len(google.writes) == 6
    monkeypatch.setattr(google, "platform_write", real_write)

    def finish_during_wait(seconds):
        assert seconds >= 180
        assert len(google.writes) == 6
        real_write(*delayed.pop())
        tracker_clock.sleep(seconds)

    monkeypatch.setattr(platform_trackers, "sleep", finish_during_wait)
    next_report = package(original.day + timedelta(days=1))
    with VelocityArchive(tmp_path) as storage:
        publish_views(storage, next_report, google)
        verify_views(storage, next_report, google)
    assert not delayed
    assert len(google.writes) == 13


def test_complete_view_cycle_with_production_adapter_respects_google_quota(tmp_path):
    from datetime import timedelta
    from urllib.parse import unquote

    from based_inventory.pipeline.google_api import GoogleAPI
    from tests.test_pipeline_google import response

    class Server:
        now = 0.0

        def __init__(self):
            self.tabs = {}
            self.read_times = []
            self.quota_errors = 0

        def sleep(self, seconds):
            self.now += seconds

        def post(self, *args, **kwargs):
            return response(200, {"access_token": "synthetic"})

        def request(self, method, url, **kwargs):
            if method == "GET":
                recent = [t for t in self.read_times if self.now - 60 < t <= self.now]
                if len(recent) >= 60:
                    self.quota_errors += 1
                    return response(429, {})
                self.read_times.append(self.now)
            file = url.split("/spreadsheets/")[1].split("/")[0].split(":")[0]
            tabs = self.tabs.setdefault(file, {})
            if method == "GET" and "/values/" in url:
                title = unquote(url.split("/values/")[1]).split("!")[0].strip("'")
                item = next(item for item in tabs.values() if item["properties"]["title"] == title)
                return response(200, {"values": item["values"]})
            if method == "GET":
                ranges = kwargs.get("params", {}).get("ranges")
                sheets = []
                for item in tabs.values():
                    props = item["properties"]
                    if ranges and not any(
                        r.startswith("'" + props["title"] + "'!") for r in ranges
                    ):
                        continue
                    sheets.append({"properties": props, "data": []})
                return response(200, {"sheets": sheets})
            for request in kwargs["json"]["requests"]:
                if "addSheet" in request:
                    props = request["addSheet"]["properties"]
                    assert props["sheetId"] not in tabs
                    tabs[props["sheetId"]] = {"properties": props, "values": []}
                elif "updateCells" in request:
                    update = request["updateCells"]
                    tabs[update["range"]["sheetId"]]["values"] = [
                        [
                            next(iter(cell["userEnteredValue"].values()))
                            if "userEnteredValue" in cell
                            else ""
                            for cell in row["values"]
                        ]
                        for row in update["rows"]
                    ]
            return response(200, {})

    server = Server()
    google = GoogleAPI(
        "id",
        "secret",
        "refresh",
        session=server,
        sleep=server.sleep,
        clock=lambda: server.now,
        jitter=lambda: 0,
    )
    with VelocityArchive(tmp_path) as storage:
        # Account for the source-refresh requests before view publication.
        for _ in range(40):
            google.metadata(TABS[0][0])
        first = package()
        publish_views(storage, first, google)
        verify_views(storage, first, google)
        second = package(first.day + timedelta(days=1))
        publish_views(storage, second, google)
        publish_views(storage, second, google)
        verify_views(storage, second, google)
    assert len(server.read_times) > 200
    assert server.quota_errors == 0
