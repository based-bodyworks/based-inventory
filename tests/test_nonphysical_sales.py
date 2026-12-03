import pytest

from based_inventory.all_channel_sales import SalesDay, normalize_online_rows
from based_inventory.pipeline.models import SalesRow
from tests.test_all_channel_sales import empty_registry, model

SKU = "BASED-HOLIDAY-GIFT-DIGITAL"


def test_nonphysical_counter_matches_trimmed_exact_sku():
    from based_inventory.all_channel_sales import nonphysical_units

    assert nonphysical_units([{"sku": "  " + SKU + "  ", "units": 3}], "Shopify") == 3


def test_only_verified_shopify_digital_placeholder_is_excluded():
    records = [
        {"order_id": "1", "sku": SKU, "units": 2},
        {"order_id": "1", "sku": "SALT", "units": 1},
        {"order_id": "2", "sku": "OTHER-DIGITAL", "units": 1},
    ]
    rows, issues, mirrored = normalize_online_rows(
        records, "Shopify", empty_registry(), set(), {"SALT": "Salt"}, {}
    )
    assert {r.sku: r.units for r in rows} == {"SALT": 1, "OTHER-DIGITAL": 1}
    assert issues == ["Unmapped physical SKU: OTHER-DIGITAL"]
    assert mirrored == 0
    rows, issues, _ = normalize_online_rows(records[:1], "TikTok", empty_registry(), set(), {}, {})
    assert rows[0].units == 2
    assert issues


def legacy_capture():
    from based_inventory.all_channel_sales import decode_source_proof, encode_proof

    payload = model([SalesRow(SKU, "Unmapped", "Shopify", 2)]).payload()
    source = payload["sources"]["Shopify"]
    source["issues"] = [f"Unmapped physical SKU: {SKU}"]
    proof = decode_source_proof(source)
    proof.update(registry=[], known_kit_skus=[], inventory={}, aliases={})
    source["raw_proof_gzip"], source["raw_sha256"] = encode_proof(proof)
    return SalesDay.from_payload(payload)


def test_correction_preserves_raw_rows_and_other_channels():
    from based_inventory.all_channel_sales import decode_source_proof
    from based_inventory.nonphysical_sales import correct_digital_gift

    old = legacy_capture()
    new = correct_digital_gift(old)
    assert new.complete
    assert new.totals["Shopify"] == 0
    assert new.sources["Shopify"]["listing_units"] == 2
    assert new.sources["Shopify"]["excluded_nonphysical_listing_units"] == 2
    assert (
        decode_source_proof(new.sources["Shopify"])["rows"]
        == decode_source_proof(old.sources["Shopify"])["rows"]
    )
    for channel in ("TikTok", "Amazon", "Target"):
        assert new.sources[channel] == old.sources[channel]
    with pytest.raises(ValueError, match="already|eligible"):
        correct_digital_gift(new)


def test_nonphysical_counter_cannot_be_forged():
    from based_inventory.nonphysical_sales import correct_digital_gift

    payload = correct_digital_gift(legacy_capture()).payload()
    payload["sources"]["Shopify"]["excluded_nonphysical_listing_units"] = 3
    with pytest.raises(ValueError, match="nonphysical"):
        SalesDay.from_payload(payload)


@pytest.fixture
def pg_archive():
    import os

    from based_inventory.velocity_archive import VelocityArchive

    dsn = os.getenv("TEST_PIPELINE_DATABASE_URL")
    if not dsn:
        pytest.skip("dedicated PostgreSQL required")
    with VelocityArchive(dsn) as storage:
        storage._connection.execute("TRUNCATE daily_velocity_archive")
        yield storage


def saved_legacy(storage):
    from datetime import timedelta

    from based_inventory.sales_report_archive import SalesReportArchive, SalesReportPackage

    old = legacy_capture()
    archive = SalesReportArchive(storage)
    archive.save_day(old)
    for offset in range(1, 7):
        archive.save_day(model(day=old.day - timedelta(days=offset)))
    package = archive.save_package(
        SalesReportPackage(
            day=old.day,
            capture_id=old.capture_id,
            history_ids={str(k): v.capture_id for k, v in archive.window(old.day).items()},
            summary="Original qualified report",
            report=b"original workbook",
        )
    )
    return old, package, archive


def test_pg_preview_changes_nothing_and_apply_retains_original(pg_archive):
    from based_inventory.nonphysical_sales import reconcile_unsent

    old, package, archive = saved_legacy(pg_archive)
    preview = reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id)
    assert archive.latest_day(old.day) == old
    assert archive.latest_package(old.day) == package
    assert preview.capture_id != old.capture_id
    new = reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id, apply=True)
    assert archive.latest_package(old.day) == new
    audit = pg_archive._read(f"sales-correction:{old.day}:{old.capture_id}")
    assert audit["original_source"]["payload"] == old.payload()
    assert audit["original_package"]["payload"] == package.payload()


@pytest.mark.parametrize("status", ["pending", "verified", "ambiguous"])
def test_pg_all_receipts_block_correction(pg_archive, status):
    from based_inventory.nonphysical_sales import reconcile_unsent

    old, package, archive = saved_legacy(pg_archive)
    pg_archive._write(f"all-channel-delivery:{old.day}:OTHER_CHANNEL", {"status": status})
    with pytest.raises(ValueError, match="receipt"):
        reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id, apply=True)
    assert archive.latest_package(old.day) == package


def test_pg_stale_identity_and_dependent_report_block_correction(pg_archive):
    from datetime import timedelta

    from based_inventory.nonphysical_sales import reconcile_unsent

    old, package, archive = saved_legacy(pg_archive)
    with pytest.raises(ValueError, match="expected"):
        reconcile_unsent(pg_archive, old.day, "0" * 64, package.version_id, apply=True)
    pg_archive._write(
        f"sales-package:{old.day + timedelta(days=1)}",
        {"payload": {"history_ids": {str(old.day): old.capture_id}}},
    )
    with pytest.raises(ValueError, match="depends"):
        reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id, apply=True)
    assert archive.latest_package(old.day) == package


def test_pg_write_failure_rolls_back_audit_source_and_package(pg_archive, monkeypatch):
    from based_inventory.nonphysical_sales import reconcile_unsent

    old, package, archive = saved_legacy(pg_archive)
    write = pg_archive._write

    def fail(key, value, **kwargs):
        if key == f"sales-package:{old.day}":
            raise RuntimeError("simulated package write failure")
        write(key, value, **kwargs)

    monkeypatch.setattr(pg_archive, "_write", fail)
    with pytest.raises(RuntimeError, match="simulated"):
        reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id, apply=True)
    assert archive.latest_day(old.day) == old
    assert archive.latest_package(old.day) == package
    assert pg_archive._read(f"sales-correction:{old.day}:{old.capture_id}") is None


def test_pg_later_report_lock_blocks_correction(pg_archive):
    from datetime import timedelta

    from based_inventory.nonphysical_sales import reconcile_unsent
    from based_inventory.velocity_archive import VelocityArchive

    old, package, archive = saved_legacy(pg_archive)
    with (
        VelocityArchive(pg_archive.location) as other,
        other.lock(old.day + timedelta(days=6)),
        pytest.raises(RuntimeError, match="already running"),
    ):
        reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id, apply=True)
    assert archive.latest_day(old.day) == old
    assert archive.latest_package(old.day) == package


def test_pg_missing_history_blocks_correction(pg_archive):
    from datetime import timedelta

    from based_inventory.nonphysical_sales import reconcile_unsent

    old, package, archive = saved_legacy(pg_archive)
    pg_archive._connection.execute(
        "DELETE FROM daily_velocity_archive WHERE archive_key=%s",
        (f"sales-day:{old.day - timedelta(days=6)}",),
    )
    with pytest.raises(ValueError, match="missing|Seven"):
        reconcile_unsent(pg_archive, old.day, old.capture_id, package.version_id, apply=True)
    assert archive.latest_day(old.day) == old
