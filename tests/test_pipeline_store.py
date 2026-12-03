import os
from dataclasses import replace
from datetime import timedelta

import pytest

from based_inventory.pipeline.store import BusyPipelineError, Store
from tests.test_pipeline_models import verified


def test_waiting_lock_never_enters_until_released_and_unlocks_after_error(monkeypatch):
    from based_inventory.pipeline import store as module

    calls, sleeps = [], []
    available = iter((False, False, True))

    class Connection:
        def execute(self, query, args):
            calls.append(query)
            self.result = {"locked": next(available)} if "try_advisory" in query else {}
            return self

        def fetchone(self):
            return self.result

    instance = object.__new__(Store)
    instance.connection = Connection()
    monkeypatch.setattr(module.time, "monotonic", lambda: 0)
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    with (
        pytest.raises(RuntimeError, match="failed inside"),
        instance.lock_merchant_pull(wait_seconds=90),
    ):
        assert sleeps == [30, 30]
        raise RuntimeError("failed inside")
    assert "pg_advisory_unlock" in calls[-1]


def test_waiting_lock_deadline_never_unlocks_another_workers_lock(monkeypatch):
    from based_inventory.pipeline import store as module

    calls = []

    class Connection:
        def execute(self, query, args):
            calls.append(query)
            return self

        def fetchone(self):
            return {"locked": False}

    instance = object.__new__(Store)
    instance.connection = Connection()
    ticks = iter((0, 1, 31))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(module.time, "sleep", lambda _: None)
    with pytest.raises(BusyPipelineError), instance.lock_merchant_pull(wait_seconds=30):
        pytest.fail("entered while source busy")
    assert all("unlock" not in query for query in calls)


@pytest.fixture
def stores():
    dsn = os.getenv("TEST_PIPELINE_DATABASE_URL")
    if not dsn:
        pytest.skip("dedicated PostgreSQL test database required")
    with Store(dsn) as first, Store(dsn) as second:
        first.migrate()
        first.connection.execute(
            "TRUNCATE sales_versions, pipeline_receipts, pipeline_runs CASCADE"
        )
        yield first, second


def test_database_lock_prevents_competing_extraction_and_releases_on_failure(stores):
    first, second = stores
    with first.lock_merchant_pull(), pytest.raises(BusyPipelineError), second.lock_merchant_pull():
        pass
    with second.lock_merchant_pull():
        pass
    with pytest.raises(RuntimeError), first.lock_merchant_pull():
        raise RuntimeError("interrupted extraction")
    with second.lock_merchant_pull():
        pass


def test_version_is_immutable_retryable_and_stale_publication_is_blocked(stores):
    first, _ = stores
    version = verified()
    assert first.save_version(version) == first.save_version(version)
    assert first.load(version.version_id) == version
    first.record_receipt(version.version_id, "history", "c" * 64, "saved-row-set")
    assert first.receipts(version.version_id)["history"]["provider_id"] == "saved-row-set"
    newer = replace(version, captured_at=version.captured_at + timedelta(hours=1))
    first.save_version(newer)
    assert first.latest(version.day).version_id == newer.version_id
    with pytest.raises(ValueError, match="newer"):
        first.record_receipt(version.version_id, "rolling", "d" * 64, "old-write")


def test_saved_blob_corruption_and_no_run_are_visible(stores):
    first, _ = stores
    assert first.latest(verified().day) is None
    run = first.begin_run("sales", verified().day)
    assert first.latest_run("sales", verified().day)["status"] == "running"
    first.finish_run(run, "failed", error_code="extract_timeout")
    assert first.latest_run("sales", verified().day)["error_code"] == "extract_timeout"
    version = verified()
    first.save_version(version)
    first.connection.execute("UPDATE sales_versions SET report = %s", (b"bad workbook",))
    with pytest.raises(ValueError, match="report hash"):
        first.load(version.version_id)


def test_later_source_day_fences_old_stock_replay_before_receipt_exists(stores):
    first, _ = stores
    old = verified()
    newer = replace(
        old, day=old.day + timedelta(days=1), captured_at=old.captured_at + timedelta(days=1)
    )
    first.save_version(old)
    first.save_version(newer)
    first.assert_destination_current(old.version_id, "inventory")
    first.plan_once(newer.version_id, "inventory", {"captured": "newer stock"})
    with pytest.raises(ValueError, match="later reporting day"):
        first.assert_destination_current(old.version_id, "inventory")
    first.assert_destination_current(newer.version_id, "inventory")
    first.assert_destination_current(old.version_id, "target")


def test_warehouse_run_is_durable_and_independent_of_slack_sales_run(stores):
    first, second = stores
    day = verified().day
    run = first.begin_run("warehouse", day)
    assert second.latest_run("warehouse", day)["status"] == "running"
    assert second.latest_run("sales", day) is None
    first.finish_run(run, "failed", error_code="warehouse_failed")
    assert second.latest_run("warehouse", day)["status"] == "failed"


def test_stock_runs_do_not_count_as_full_tracker_success(stores):
    first, _ = stores
    day = verified().day
    run = first.begin_run("stock", day)
    first.finish_run(run, "verified")
    assert first.latest_run("stock", day)["status"] == "verified"
    assert first.latest_run("trackers", day) is None
