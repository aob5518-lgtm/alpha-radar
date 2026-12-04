from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import os
import re
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol, cast

from .protocol import MAX_INDEX, MAX_TARGETS, MIB, NS, encoded, sha, source_key, timestamp
from .storage import StorageFull, Store

FORMAT = "event-evidence-retention-v1"
MAX_SEGMENTS = 4096
MAX_SPAN = 6 * 3600 * NS
MAX_LINE = 2 * MIB + 4096
DEFAULT_BUDGET = 4096 * MIB
SEGMENT = re.compile(r"segment-[0-9]{8}")
JOURNAL = re.compile(r"(audit|signals|key)-[0-9]{8}\.jsonl")


class LineReader(Protocol):
    def readline(self, size: int, /) -> bytes: ...


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def archive_lock(root: Path) -> Iterator[None]:
    if any(path.is_symlink() for path in (root, *root.parents)):
        raise ValueError("unsafe_archive_path")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_mode & 0o077:
        raise ValueError("archive_directory_must_be_0700")
    fd = os.open(root / "archive.lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def segment_name(number: int) -> str:
    return f"segment-{number:08d}"


def inventory(root: Path) -> tuple[list[Path], int]:
    segments: list[Path] = []
    occupied = root.stat().st_blocks * 512
    directories = 0
    for path in root.iterdir():
        if path.name == "archive.lock":
            continue
        if (
            not SEGMENT.fullmatch(path.name.removesuffix(".pending"))
            or path.is_symlink()
            or not path.is_dir()
        ):
            raise ValueError("unexpected_archive_entry")
        occupied += path.stat().st_blocks * 512
        directories += 1
        if directories > MAX_SEGMENTS + 1:
            raise StorageFull("archive_segments")
        for number, member in enumerate(path.iterdir(), start=1):
            if number > Store.MAX_FILES + 1:
                raise StorageFull("archive_members")
            if (
                member.is_symlink()
                or not member.is_file()
                or not (
                    member.name == "manifest.json"
                    or (member.name.endswith(".gz") and JOURNAL.fullmatch(member.name[:-3]))
                )
            ):
                raise ValueError("unexpected_segment_member")
            stat = member.stat()
            occupied += max(stat.st_size, stat.st_blocks * 512)
        if not path.name.endswith(".pending"):
            segments.append(path)
        if len(segments) > MAX_SEGMENTS:
            raise StorageFull("archive_segments")
    return sorted(segments), occupied


def records(file: LineReader) -> Iterator[tuple[bytes, dict[str, Any]]]:
    while line := file.readline(MAX_LINE):
        if not line.endswith(b"\n"):
            raise ValueError("archive_partial_or_oversize_record")
        envelope = json.loads(line)
        row: dict[str, Any] = envelope["record"]
        if sha(row) != envelope["sha256"]:
            raise ValueError("archive_record_checksum_mismatch")
        yield line, row


def file_hash(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def member_path(directory: Path, name: str) -> Path:
    if not JOURNAL.fullmatch(name):
        raise ValueError("invalid_archive_member")
    return directory / (name + ".gz")


def coverage(row: dict[str, Any], ranges: dict[str, list[int]]) -> None:
    for key in (
        "clock",
        "started",
        "completed",
        "first_received",
        "collection_started",
        "collection_ended",
        "first_observed",
        "recorded",
        "received",
    ):
        stamp = row.get(key)
        if not isinstance(stamp, dict) or not {"session", "utc_ns", "mono_ns"} <= stamp.keys():
            continue
        fields = cast(dict[str, Any], stamp)
        session: str = fields["session"]
        utc, mono = int(fields["utc_ns"]), int(fields["mono_ns"])
        limit = ranges.setdefault(session, [utc, utc, mono, mono])
        limit[:] = [
            min(limit[0], utc),
            max(limit[1], utc),
            min(limit[2], mono),
            max(limit[3], mono),
        ]
        if len(ranges) > Store.MAX_FILES or limit[3] - limit[2] > MAX_SPAN:
            raise ValueError("archive_session_exceeds_six_hours")


def pending_targets(store: Store) -> list[dict[str, Any]]:
    completed: set[str] = set()
    for _, row in store.records("key"):
        if row["type"] == "target_result":
            if row["identity"] in completed:
                raise ValueError("archive_duplicate_target_result")
            completed.add(row["identity"])
            if len(completed) > MAX_INDEX * 2:
                raise StorageFull("archive_completed_targets")
    pending: list[dict[str, Any]] = []
    for key, entry in store.entries.items():
        decision = store.read(entry.decision) if entry.decision else None
        if not decision or decision["research_request"] is None:
            continue
        source = store.read(entry.pointer)["source"]
        for label in ("open", "expiry"):
            identity = key + ":" + label
            if identity not in completed:
                if len(pending) >= MAX_TARGETS:
                    raise StorageFull("archive_pending_targets")
                pending.append(
                    {
                        "identity": identity,
                        "source_id": source["id"],
                        "symbol": source["symbol"],
                        "request": decision["research_request"],
                        "target_ns": decision["target_" + label],
                    }
                )
    return pending


def write_member(
    path: Path, target: Path, start: int, available: int, ranges: dict[str, list[int]]
) -> dict[str, Any]:
    digest = hashlib.sha256()
    counts: Counter[str] = Counter()
    size = 0
    with path.open("rb") as source, target.open("xb") as output:
        source.seek(start)
        with gzip.GzipFile(filename="", mode="wb", fileobj=output, compresslevel=6, mtime=0) as gz:
            for line, record in records(source):
                # Charge an entire input line, plus gzip trailer and block allocation cushion.
                if output.tell() + len(line) + 8192 > available:
                    raise StorageFull("archive_bytes")
                gz.write(line)
                digest.update(line)
                counts[record["type"]] += 1
                size += len(line)
                coverage(record, ranges)
        output.flush()
        os.fsync(output.fileno())
    return {
        "start": start,
        "end": start + size,
        "bytes": size,
        "sha256": digest.hexdigest(),
        "gzip_sha256": file_hash(target),
        "gzip_bytes": target.stat().st_size,
        "counts": dict(counts),
    }


def validate_members(directory: Path, manifest: dict[str, Any]) -> None:
    members = manifest["files"]
    if len(members) > Store.MAX_FILES or {p.name for p in directory.iterdir()} != {
        "manifest.json",
        *(name + ".gz" for name in members),
    }:
        raise ValueError("segment_members_mismatch")
    ranges: dict[str, list[int]] = {}
    for name, expected in members.items():
        path = member_path(directory, name)
        if (
            path.is_symlink()
            or path.stat().st_size != expected["gzip_bytes"]
            or (file_hash(path) != expected["gzip_sha256"])
        ):
            raise ValueError("archive_compression_checksum_mismatch")
        digest = hashlib.sha256()
        counts: Counter[str] = Counter()
        size = 0
        with gzip.open(path, "rb") as file:
            for line, row in records(file):
                size += len(line)
                if size > expected["bytes"]:
                    raise ValueError("archive_member_size_mismatch")
                digest.update(line)
                counts[row["type"]] += 1
                coverage(row, ranges)
        if (
            size != expected["bytes"]
            or digest.hexdigest() != expected["sha256"]
            or counts != expected["counts"]
            or expected["start"] + size != expected["end"]
        ):
            raise ValueError("archive_member_mismatch")
    if (
        not ranges
        or manifest["sessions"] != ranges
        or manifest["first_utc_ns"] != min(stamp[0] for stamp in ranges.values())
        or manifest["end_utc_ns"] != max(stamp[1] for stamp in ranges.values())
    ):
        raise ValueError("archive_coverage_mismatch")


def load_manifest(directory: Path) -> tuple[dict[str, Any], str]:
    path = directory / "manifest.json"
    if path.is_symlink() or path.stat().st_size > 16 * MIB:
        raise ValueError("invalid_archive_manifest")
    raw = path.read_bytes()
    doc: dict[str, Any] = json.loads(raw)
    if raw != encoded(doc) or doc["format"] != FORMAT:
        raise ValueError("invalid_archive_manifest")
    return doc, hashlib.sha256(raw).hexdigest()


def reclaim_audit(store: Store, directory: Path, manifest: dict[str, Any]) -> None:
    for name, entry in manifest["files"].items():
        if not name.startswith("audit-"):
            continue
        member_path(directory, name)  # Validate the basename before addressing live files.
        path = store.root / name
        if path.exists():
            if (
                entry["start"]
                or path.stat().st_size != entry["bytes"]
                or (file_hash(path) != entry["sha256"])
            ):
                raise ValueError("live_audit_differs_from_archive")
            path.unlink()
            store.sizes["audit"] -= entry["bytes"]
    sync_directory(store.root)


def seal(store: Store, root: Path, budget: int = DEFAULT_BUDGET) -> dict[str, Any] | None:
    root = root.absolute()
    archive_path, live_path = root.resolve(), store.root.resolve()
    if archive_path.is_relative_to(live_path) or live_path.is_relative_to(archive_path):
        raise ValueError("archive_and_live_directories_must_be_disjoint")
    with archive_lock(root):
        segments, occupied = inventory(root)
        state = store.load_state("retention") or {
            "archive": str(root),
            "segment": 0,
            "previous": None,
            "pending": False,
            "next": dict.fromkeys(("audit", "signals", "key"), 0),
            "offsets": {},
        }
        if state["archive"] != str(root):
            raise ValueError("archive_path_changed")
        if occupied > budget:
            raise StorageFull("archive_bytes")
        last = state["segment"]
        if len(segments) not in (last, last + int(state["pending"])):
            raise ValueError("archive_chain_length_mismatch")
        previous = None
        if last:
            previous, digest = load_manifest(root / segment_name(last))
            if digest != state["previous"]:
                raise ValueError("archive_head_mismatch")
            if any(
                (store.root / name).exists()
                for name in previous["files"]
                if name.startswith("audit-")
            ):
                validate_members(root / segment_name(last), previous)
                reclaim_audit(store, root / segment_name(last), previous)
        inputs: dict[str, tuple[Path, int]] = {}
        for name in state["offsets"]:
            if not JOURNAL.fullmatch(name) or not (store.root / name).is_file():
                raise ValueError("live_evidence_missing")
        for kind in ("audit", "signals", "key"):
            for path in sorted(store.root.glob(f"{kind}-*.jsonl")):
                start = state["offsets"].get(path.name, 0)
                if start > path.stat().st_size:
                    raise ValueError("live_evidence_truncated")
                if start < path.stat().st_size:
                    inputs[path.name] = path, start
        if not inputs:
            return None
        if last >= MAX_SEGMENTS:
            raise StorageFull("archive_segments")
        final = root / segment_name(last + 1)
        stage = final.with_suffix(".pending")
        if not state["pending"]:
            state["pending"] = True
            store.save_state("retention", state)
        if not final.exists():
            if stage.exists():
                # Only discard incomplete derived copies. The locked originals still exist.
                for path in stage.iterdir():
                    path.unlink()
                stage.rmdir()
                _, occupied = inventory(root)
            stage.mkdir(mode=0o700)
            used = occupied + 8192
            files: dict[str, Any] = {}
            ranges: dict[str, list[int]] = {}
            for name, (path, start) in inputs.items():
                target = member_path(stage, name)
                files[name] = write_member(path, target, start, budget - used, ranges)
                stat = target.stat()
                used += max(stat.st_size, stat.st_blocks * 512)
            first = min((v[0] for v in ranges.values()), default=None)
            end = max((v[1] for v in ranges.values()), default=None)
            if first is None or end is None or end - first > MAX_SPAN:
                raise ValueError("archive_segment_requires_timestamps_within_six_hours")
            checkpoint = store.load_checkpoint()
            if checkpoint is None:
                raise ValueError("archive_registration_missing")
            manifest = {
                "format": FORMAT,
                "segment": last + 1,
                "previous_sha256": state["previous"],
                "previous_end_utc_ns": previous["end_utc_ns"] if previous else None,
                "first_utc_ns": first,
                "end_utc_ns": end,
                "gap_from_previous_ns": max(0, first - previous["end_utc_ns"])
                if previous
                else None,
                "sessions": ranges,
                "checkpoint": checkpoint,
                "files": files,
                "pending_targets": pending_targets(store),
                "source_ids_at_end": len(store.entries),
            }
            body = encoded(manifest)
            if used + len(body) + 8192 > budget:
                raise StorageFull("archive_bytes")
            with (stage / "manifest.json").open("xb") as receipt:
                receipt.write(body)
                receipt.flush()
                os.fsync(receipt.fileno())
            validate_members(stage, manifest)
            sync_directory(stage)
            _, occupied = inventory(root)
            if occupied > budget:
                raise StorageFull("archive_bytes")
            stage.rename(final)
        sync_directory(root)
        manifest, digest = load_manifest(final)
        if (
            manifest["segment"] != last + 1
            or manifest["previous_sha256"] != state["previous"]
            or set(manifest["files"]) != set(inputs)
            or manifest["checkpoint"] != store.load_checkpoint()
        ):
            raise ValueError("archive_publication_mismatch")
        validate_members(final, manifest)
        for name, (path, start) in inputs.items():
            entry = manifest["files"][name]
            with path.open("rb") as file:
                file.seek(start)
                live_sha = hashlib.file_digest(file, "sha256").hexdigest()
            if (start, path.stat().st_size, live_sha) != (
                entry["start"],
                entry["end"],
                entry["sha256"],
            ):
                raise ValueError("live_evidence_differs_from_archive")
            if name.startswith("audit-"):
                state["next"]["audit"] = max(state["next"]["audit"], int(name[6:14]) + 1)
            else:
                state["offsets"][name] = entry["end"]
        state.update(segment=last + 1, previous=digest, pending=False)
        store.save_state("retention", state)
        store.sequence["audit"] = state["next"]["audit"]
        reclaim_audit(store, final, manifest)
        return {
            **manifest,
            "manifest_sha256": digest,
            "archive_allocated_bytes": occupied,
            "archive_budget_bytes": budget,
            "capacity_review_required": occupied * 5 >= budget * 4,
        }


def verify(root: Path, expected_head: str | None = None) -> dict[str, Any]:
    if not root.is_dir():
        raise ValueError("archive_directory_missing")
    with archive_lock(root):
        segments, occupied = inventory(root)
        if any(root.glob("segment-*.pending")):
            raise ValueError("archive_staging_recovery_required")
        previous = None
        previous_hash = None
        offsets: dict[str, int] = {}
        next_audit_number = 0
        counts: Counter[str] = Counter()
        known: dict[str, tuple[str, str]] = {}
        decisions: set[str] = set()
        finished: set[str] = set()
        pending: dict[str, dict[str, Any]] = {}
        for number, directory in enumerate(segments, start=1):
            manifest, digest = load_manifest(directory)
            if (
                directory.name != segment_name(number)
                or manifest["segment"] != number
                or manifest["previous_sha256"] != previous_hash
                or manifest["end_utc_ns"] - manifest["first_utc_ns"] not in range(MAX_SPAN + 1)
                or manifest["previous_end_utc_ns"] != (previous["end_utc_ns"] if previous else None)
            ):
                raise ValueError("archive_chain_mismatch")
            if manifest["gap_from_previous_ns"] != (
                max(0, manifest["first_utc_ns"] - previous["end_utc_ns"]) if previous else None
            ):
                raise ValueError("archive_gap_mismatch")
            if previous and (
                any(
                    previous["checkpoint"][k] != manifest["checkpoint"][k]
                    for k in ("start", "end", "protocol")
                )
                or previous["checkpoint"]["upper"] > manifest["checkpoint"]["upper"]
                or previous["source_ids_at_end"] > manifest["source_ids_at_end"]
            ):
                raise ValueError("archive_checkpoint_discontinuity")
            validate_members(directory, manifest)
            for name, entry in sorted(manifest["files"].items()):
                if entry["start"] != offsets.get(name, 0) or (
                    name.startswith("audit-") and name in offsets
                ):
                    raise ValueError("archive_file_discontinuity")
                if name.startswith("audit-"):
                    if int(name[6:14]) != next_audit_number:
                        raise ValueError("archive_audit_sequence_discontinuity")
                    next_audit_number += 1
                offsets[name] = entry["end"]
                counts.update(entry["counts"])
            for kind in ("signals", "key"):
                for name in sorted(manifest["files"]):
                    if not name.startswith(kind + "-"):
                        continue
                    with gzip.open(member_path(directory, name), "rb") as file:
                        for _, row in records(file):
                            if row["type"] == "discovery":
                                if row["key"] in known:
                                    raise ValueError("archive_duplicate_signal")
                                source = row["source"]
                                if (
                                    source_key(source) != row["key"]
                                    or sha(source) != row["source_sha256"]
                                    or timestamp(source["generated_at"]) != row["generated_ns"]
                                ):
                                    raise ValueError("archive_discovery_provenance_mismatch")
                                known[row["key"]] = source["id"], source["symbol"]
                            elif row["type"] == "decision":
                                key = row["key"]
                                if key not in known or key in decisions:
                                    raise ValueError("archive_invalid_decision_lineage")
                                decisions.add(key)
                                if row["research_request"] is not None:
                                    for label in ("open", "expiry"):
                                        pending[key + ":" + label] = {
                                            "source_id": known[key][0],
                                            "symbol": known[key][1],
                                            "request": row["research_request"],
                                            "target_ns": row["target_" + label],
                                        }
                            elif row["type"] == "target_result":
                                identity = row["identity"]
                                if identity not in pending or identity in finished:
                                    raise ValueError("archive_invalid_target_lineage")
                                expected = pending.pop(identity)
                                if expected["target_ns"] != row["target"]:
                                    raise ValueError("archive_target_time_changed")
                                finished.add(identity)
                            if len(known) > MAX_INDEX or len(pending) > MAX_INDEX * 2:
                                raise StorageFull("archive_lineage_index")
            manifest_pending = {
                target["identity"]: {
                    "source_id": target["source_id"],
                    "symbol": target["symbol"],
                    "request": target["request"],
                    "target_ns": target["target_ns"],
                }
                for target in manifest["pending_targets"]
            }
            if (
                pending != manifest_pending
                or len(pending) != len(manifest["pending_targets"])
                or len(known) != manifest["source_ids_at_end"]
            ):
                raise ValueError("archive_continuation_mismatch")
            previous, previous_hash = manifest, digest
        if expected_head is not None and previous_hash != expected_head:
            raise ValueError("archive_expected_head_mismatch")
        return {
            "segments": len(segments),
            "manifest_sha256": previous_hash,
            "allocated_bytes": occupied,
            "counts": dict(counts),
            "pending_targets": len(pending),
            "checkpoint": previous["checkpoint"] if previous else None,
        }
