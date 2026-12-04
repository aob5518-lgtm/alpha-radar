from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from alpha_radar.event_signal_calibration.config import CONTINUOUS, EVIDENCE
from alpha_radar.event_signal_calibration.data import FrozenSignal

from .protocol import NS, VERSION, encoded, qualification, timestamp
from .storage import Store


def convert(
    discovery: dict[str, Any], decision: dict[str, Any] | None
) -> tuple[FrozenSignal | None, str]:
    source = discovery["source"]
    reason = qualification(source)
    if reason != "eligible":
        return None, reason
    a = source["assessment"]
    observed = discovery["first_observed"]
    request = decision.get("research_request") if decision else None
    if request is not None and (
        decision is None
        or decision["key"] != discovery["key"]
        or decision["protocol"] != VERSION
        or request["session"] != observed["session"]
        or request["mono_ns"] < observed["mono_ns"]
        or request["utc_ns"] < observed["utc_ns"]
    ):
        raise ValueError("request_evidence_mismatch")
    signal = FrozenSignal(
        identity=source["id"],
        symbol=source["symbol"],
        horizon=source["horizon_minutes"],
        side=source["direction"],
        score=source["score"],
        state=a["state"],
        confirmed=timestamp(source["confirmed_at"]) // 1_000_000,
        generated=timestamp(source["generated_at"]) // 1_000_000,
        available=observed["utc_ns"] // 1_000_000,
        available_basis="recorded",
        request=request["utc_ns"] // 1_000_000 if request else None,
        request_basis="recorded" if request else "unknown",
        valid_until=timestamp(source["confirmed_at"]) // 1_000_000 + 90_000,
        evidence={key: a["evidence"][key] for key in EVIDENCE},
        features={key: a["features"][key] for key in CONTINUOUS},
        regime=a["regime"],
    )
    return signal, decision["reason"] if decision else "request_interrupted"


def export(store: Store, output: Path) -> None:
    """No labels, predictions or interim validation results; all source IDs accounted for."""
    if output.resolve().is_relative_to(store.root.resolve()):
        raise ValueError("export_must_be_outside_live_budget_directory")
    registration = store.load_checkpoint()
    if registration is None:
        raise ValueError("registered_source_required")
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    count = 0
    eligible = 0
    with (
        (output / "signals.json").open("xb") as target,
        (output / "lineage.jsonl").open("xb") as lineage,
    ):
        target.write(b"[")
        for key, entry in store.entries.items():
            discovery = store.read(entry.pointer)
            decision = store.read(entry.decision) if entry.decision else None
            signal, reason = convert(discovery, decision)
            if signal is not None:
                if count:
                    target.write(b",")
                target.write(encoded(signal.model_dump()))
                count += 1
                eligible += int(signal.reason() == "eligible")
            lineage.write(
                encoded(
                    {
                        "key": key,
                        "source_sha256": entry.digest,
                        "reason": reason,
                        "discovery": discovery,
                        "decision": decision,
                        "normalized": signal is not None,
                    }
                )
                + b"\n"
            )
        target.write(b"]\n")
    files: dict[str, str] = {}
    for path in sorted(store.root.iterdir()):
        if path.suffix == ".jsonl" and path.name.startswith(("signals-", "audit-", "key-")):
            with path.open("rb") as file:
                files[path.name] = hashlib.file_digest(file, "sha256").hexdigest()
    outputs: dict[str, str] = {}
    for path in output.iterdir():
        with path.open("rb") as file:
            outputs[path.name] = hashlib.file_digest(file, "sha256").hexdigest()
    manifest = {
        "protocol": VERSION,
        "registration": registration,
        "source_ids": len(store.entries),
        "normalized_ids": count,
        "strict_time_eligible": eligible,
        "journals": files,
        "outputs": outputs,
        "available_semantics": "durably_recorded_first_observation_conservative_upper_bound",
        "platform_request_at": None,
        "source_commit_at": None,
        "price_observations_separate": True,
        "frozen_minute_settlement_unchanged": True,
        "precision": f"raw UTC nanoseconds; Calibration millisecond flooring; NS={NS}",
        "population_limit": "persisted_signals_only; hashes_do_not_prove_full_market_coverage",
    }
    (output / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
