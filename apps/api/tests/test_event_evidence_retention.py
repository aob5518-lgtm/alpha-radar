from __future__ import annotations

import gzip
from pathlib import Path
from typing import Any

import pytest

from alpha_radar.event_evidence_observer import retention
from alpha_radar.event_evidence_observer.integration_verify import AT, fixture
from alpha_radar.event_evidence_observer.integration_verify import TestClock as SyntheticClock
from alpha_radar.event_evidence_observer.observer import Observer
from alpha_radar.event_evidence_observer.prices import Prices
from alpha_radar.event_evidence_observer.protocol import NS, encoded, source_key
from alpha_radar.event_evidence_observer.storage import StorageFull, Store


def start(path: Path) -> tuple[Store, SyntheticClock, Observer, Prices]:
    store, clock = Store(path), SyntheticClock()
    prices = Prices(store, clock)
    observer = Observer(store, clock, AT, AT + 86400 * NS, prices.add)
    return store, clock, observer, prices


def test_lossless_archive_and_target_finishes_in_later_segment(tmp_path: Path) -> None:
    live, archive = tmp_path / "live", tmp_path / "archive"
    store, clock, observer, _ = start(live)
    row = fixture(1)
    stamp = clock.read().record()
    decision = observer.ingest(row, stamp, stamp)
    assert decision is not None and decision["research_request"] is not None
    audit = live / "audit-00000000.jsonl"
    original = audit.read_bytes()
    first = retention.seal(store, archive)
    assert first is not None and len(first["pending_targets"]) == 2
    assert (
        gzip.decompress((archive / "segment-00000001" / "audit-00000000.jsonl.gz").read_bytes())
        == original
    )
    assert not audit.exists()
    store.close()

    store, clock, observer, prices = start(live)
    try:
        stamp = clock.read().record()
        assert observer.ingest(row, stamp, stamp) is None
        assert store.read(store.entries[source_key(row)].pointer)["first_observed"] != stamp
        opening = decision["target_open"]
        clock.at = opening
        prices.consume(
            '{"stream":"btcusdt@markPrice@1s","data":{"e":"markPriceUpdate",'
            f'"s":"BTCUSDT","E":{opening // 1_000_000},"i":"101","p":"102"}}}}',
            "second-run",
        )
        clock.at += 6 * NS
        prices.finish(clock.at)
        store.append("audit", {"type": "end_test", "clock": clock.read().record()})
        second = retention.seal(store, archive)
        assert second is not None and len(second["pending_targets"]) == 1
        assert second["pending_targets"][0]["identity"].endswith(":expiry")
        assert second["previous_sha256"] == first["manifest_sha256"]
        assert retention.verify(archive)["counts"]["decision"] == 1
        assert retention.verify(archive)["counts"]["target_result"] == 1
        assert (live / "audit-00000000.jsonl").exists() is False
        assert len(list(store.records("signals"))) == 2
        expiry = decision["target_expiry"]
        clock.at = expiry
        prices.consume(
            '{"stream":"btcusdt@markPrice@1s","data":{"e":"markPriceUpdate",'
            f'"s":"BTCUSDT","E":{expiry // 1_000_000},"i":"103","p":"104"}}}}',
            "second-run",
        )
        clock.at += 6 * NS
        prices.finish(clock.at)
        store.append("audit", {"type": "end_test", "clock": clock.read().record()})
        third = retention.seal(store, archive)
        assert third is not None and not third["pending_targets"]
        verified = retention.verify(archive, third["manifest_sha256"])
        assert verified["segments"] == 3 and verified["counts"]["target_result"] == 2
        with pytest.raises(ValueError, match="archive_expected_head_mismatch"):
            retention.verify(archive, second["manifest_sha256"])
        results = [row for _, row in store.records("key") if row["type"] == "target_result"]
        assert results[0]["status"] == "coverage_or_clock_interruption"
        assert results[1]["status"] == "public_index_observation_only"
    finally:
        store.close()


@pytest.mark.parametrize("phase", ["compress", "publish", "reclaim"])
def test_recovery_at_each_durable_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    live, archive = tmp_path / "live", tmp_path / "archive"
    store, _, _, _ = start(live)
    prior = (live / "audit-00000000.jsonl").read_bytes()
    original = store.save_state

    def fail(*args: Any) -> Any:
        raise OSError("synthetic crash")

    def fail_receipt(name: str, value: dict[str, Any]) -> None:
        if value["segment"] > 0:
            fail()
        original(name, value)

    with monkeypatch.context() as patch:
        if phase == "compress":
            patch.setattr(retention, "write_member", fail)
        elif phase == "publish":
            patch.setattr(store, "save_state", fail_receipt)
        else:
            patch.setattr(retention, "reclaim_audit", fail)
        with pytest.raises(OSError, match="synthetic crash"):
            retention.seal(store, archive)
    assert (live / "audit-00000000.jsonl").read_bytes() == prior
    store.close()
    if phase != "reclaim":
        with pytest.raises(ValueError, match="archive_recovery_required"):
            Store(live)
    recovered = Store(live, archive_recovery=True)
    try:
        retention.seal(recovered, archive)
        assert retention.verify(archive)["segments"] == 1
        assert retention.verify(archive)["counts"]["session_started"] == 1
        assert not list(live.glob("audit-*"))
    finally:
        recovered.close()


def test_budget_never_reclaims_unverified_files(tmp_path: Path) -> None:
    live, archive = tmp_path / "live", tmp_path / "archive"
    store, _, _, _ = start(live)
    try:
        prior = (live / "audit-00000000.jsonl").read_bytes()
        with pytest.raises(StorageFull, match="archive_bytes"):
            retention.seal(store, archive, 1024)
        assert (live / "audit-00000000.jsonl").read_bytes() == prior
        assert not list(archive.glob("segment-????????"))
        assert retention.seal(store, archive) is not None
    finally:
        store.close()


def test_corrupt_published_member_blocks_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live, archive = tmp_path / "live", tmp_path / "archive"
    store, _, _, _ = start(live)

    def stop(*args: Any) -> None:
        raise OSError("after receipt")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(retention, "reclaim_audit", stop)
            with pytest.raises(OSError, match="after receipt"):
                retention.seal(store, archive)
        path = archive / "segment-00000001" / "audit-00000000.jsonl.gz"
        path.write_bytes(b"corrupt")
        with pytest.raises(ValueError, match="compression_checksum"):
            retention.seal(store, archive)
        with pytest.raises(ValueError, match="compression_checksum"):
            retention.verify(archive)
        assert (live / "audit-00000000.jsonl").exists()
    finally:
        store.close()


def test_verifier_detects_missing_initial_audit_fragment(tmp_path: Path) -> None:
    live, archive = tmp_path / "live", tmp_path / "archive"
    store, _, _, _ = start(live)
    try:
        assert retention.seal(store, archive) is not None
        directory = archive / "segment-00000001"
        manifest, _ = retention.load_manifest(directory)
        first, later = "audit-00000000.jsonl", "audit-00000001.jsonl"
        manifest["files"][later] = manifest["files"].pop(first)
        (directory / (first + ".gz")).rename(directory / (later + ".gz"))
        (directory / "manifest.json").write_bytes(encoded(manifest))
        with pytest.raises(ValueError, match="audit_sequence_discontinuity"):
            retention.verify(archive)
    finally:
        store.close()


def test_six_hour_limit_preserves_sources(tmp_path: Path) -> None:
    live, archive = tmp_path / "live", tmp_path / "archive"
    store, clock, _, _ = start(live)
    try:
        clock.at += retention.MAX_SPAN + 1
        store.append("audit", {"type": "late", "clock": clock.read().record()})
        with pytest.raises(ValueError, match="six_hours"):
            retention.seal(store, archive)
        assert (live / "audit-00000000.jsonl").exists()
    finally:
        store.close()
