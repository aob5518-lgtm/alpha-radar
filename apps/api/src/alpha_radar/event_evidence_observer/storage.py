from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import MAX_INDEX, MIB, VERSION, encoded, sha, source_key, timestamp


class StorageFull(RuntimeError):
    pass


@dataclass(frozen=True)
class Pointer:
    file: str
    offset: int


@dataclass
class Entry:
    pointer: Pointer
    digest: str
    generated: int
    decision: Pointer | None = None


class Store:
    """Single-writer fsynced journals; bounded lightweight index, no evidence array."""

    MAX_FILES = 512

    def __init__(
        self, root: Path, limits: dict[str, int] | None = None, *, archive_recovery: bool = False
    ) -> None:
        self.root = root.absolute()
        if root.is_symlink() or any(p.is_symlink() for p in root.parents):
            raise ValueError("symlink_directory")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if root.stat().st_mode & 0o077:
            raise ValueError("research_directory_must_be_0700")
        self.limits = limits or {
            "signals": 64 * MIB,
            "raw": 128 * MIB,
            "key": 256 * MIB,
            "audit": 16 * MIB,
            "tmp": 32 * MIB,
            "total": 768 * MIB,
        }
        self.fragment = min(4 * MIB, self.limits["raw"] // 4)
        self.entries: dict[str, Entry] = {}
        self.warned: set[str] = set()
        self.sizes: dict[str, int] = dict.fromkeys(("signals", "raw", "key", "audit", "tmp"), 0)
        self.sequence: dict[str, int] = dict.fromkeys(("signals", "raw", "key", "audit"), 0)
        self.repaired: list[dict[str, Any]] = []
        allowed = re.compile(
            r"(?:owner.json|writer.lock|checkpoint.json|(?:signals|raw|key|audit)-[0-9]{8}\.jsonl"
            r"|tail-[a-f0-9]{64}\.bin|checkpoint\.tmp|retention\.(?:json|tmp))$"
        )
        for path in root.iterdir():
            if path.is_symlink() or not path.is_file() or not allowed.fullmatch(path.name):
                raise ValueError("unknown_or_unsafe_research_file")
        self.lock = (root / "writer.lock").open("a+b")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.lock.close()
            raise
        owner = root / "owner.json"
        if owner.exists():
            if json.loads(owner.read_bytes()) != {"protocol": VERSION, "limits": self.limits}:
                self.close()
                raise ValueError("protocol_or_budget_changed")
        else:
            if any(p.name != "writer.lock" for p in root.iterdir()):
                self.close()
                raise ValueError("unowned_directory")
            self._exclusive(owner, encoded({"protocol": VERSION, "limits": self.limits}))
        try:
            retention = self.load_state("retention")
            if retention:
                if retention["pending"] and not archive_recovery:
                    raise ValueError("archive_recovery_required_before_observation")
                for kind in ("signals", "key", "audit"):
                    number = retention["next"][kind]
                    if type(number) is not int or not 0 <= number <= 99_999_999:
                        raise ValueError("invalid_retention_sequence")
                    self.sequence[kind] = number
            for kind in self.sequence:
                paths = sorted(root.glob(f"{kind}-*.jsonl"))
                for path in paths:
                    self.sequence[kind] = max(self.sequence[kind], int(path.stem.split("-")[1]))
                    for pointer, value in self._read_file(
                        path, repair=path == paths[-1] and not (retention and retention["pending"])
                    ):
                        if kind == "signals":
                            self._index(pointer, value)
                    self.sizes[kind] += path.stat().st_size
            self.sizes["tmp"] = sum(p.stat().st_size for p in root.glob("tail-*.bin"))
            for kind, size in self.sizes.items():
                if size > self.limits[kind]:
                    raise StorageFull(kind)
            if self.total() >= self.limits["total"]:
                raise StorageFull("total")
            if not (retention and retention["pending"]):
                for repair in self.repaired:
                    self.append("audit", {"type": "partial_tail_quarantined", **repair})
                self.repaired.clear()
                self._recover_deletions()
        except BaseException:
            self.close()
            raise

    def _exclusive(self, path: Path, data: bytes) -> None:
        self._file_slot(path)
        with path.open("xb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        self._sync_dir()

    def _sync_dir(self) -> None:
        fd = os.open(self.root, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def total(self) -> int:
        # Include allocated blocks: many tiny crash tails must not evade the disk cap.
        total = self.root.stat().st_blocks * 512
        count = 0
        for path in self.root.iterdir():
            count += 1
            if count > self.MAX_FILES:
                raise StorageFull("file_count")
            info = path.stat()
            total += max(info.st_size, info.st_blocks * 512)
        return total

    def _file_slot(self, path: Path) -> None:
        if not path.exists() and sum(1 for _ in self.root.iterdir()) >= self.MAX_FILES:
            raise StorageFull("file_count")

    def _read_file(
        self, path: Path, *, repair: bool = False
    ) -> Iterator[tuple[Pointer, dict[str, Any]]]:
        with path.open("rb") as file:
            while True:
                offset = file.tell()
                line = file.readline(2 * MIB + 4096)
                if not line:
                    return
                if not line.endswith(b"\n"):
                    if not repair or file.read(1):
                        raise ValueError("oversized_or_corrupt_journal")
                    digest = hashlib.sha256(line).hexdigest()
                    backup = self.root / f"tail-{digest}.bin"
                    if self.total() + len(line) >= self.limits["total"]:
                        raise StorageFull("partial_tail")
                    if (
                        sum(p.stat().st_size for p in self.root.glob("tail-*.bin")) + len(line)
                        > self.limits["tmp"]
                    ):
                        raise StorageFull("partial_tail")
                    if not backup.exists():
                        self._exclusive(backup, line)
                    # Only an incomplete, uncommitted tail is truncated; backup remains immutable.
                    with path.open("r+b") as target:
                        target.truncate(offset)
                        target.flush()
                        os.fsync(target.fileno())
                    self.repaired.append(
                        {"file": path.name, "offset": offset, "backup": backup.name}
                    )
                    return
                envelope = json.loads(line)
                value: dict[str, Any] = envelope["record"]
                if envelope["sha256"] != sha(value):
                    raise ValueError("journal_checksum_mismatch")
                yield Pointer(path.name, offset), value

    def records(self, kind: str) -> Iterator[tuple[Pointer, dict[str, Any]]]:
        for path in sorted(self.root.glob(f"{kind}-*.jsonl")):
            yield from self._read_file(path)

    def read(self, pointer: Pointer) -> dict[str, Any]:
        with (self.root / pointer.file).open("rb") as file:
            file.seek(pointer.offset)
            envelope = json.loads(file.readline(2 * MIB + 4096))
        record: dict[str, Any] = envelope["record"]
        if envelope["sha256"] != sha(record):
            raise ValueError("journal_checksum_mismatch")
        return record

    def _index(self, pointer: Pointer, value: dict[str, Any]) -> None:
        key = value["key"]
        if value["type"] == "discovery":
            if (
                sha(value["source"]) != value["source_sha256"]
                or source_key(value["source"]) != key
                or timestamp(value["source"]["generated_at"]) != value["generated_ns"]
            ):
                raise ValueError("discovery_provenance_mismatch")
            if key in self.entries:
                raise ValueError("duplicate_discovery_journal")
            if len(self.entries) >= MAX_INDEX:
                raise StorageFull("signal_index")
            self.entries[key] = Entry(pointer, value["source_sha256"], value["generated_ns"])
        elif value["type"] == "decision":
            entry = self.entries[key]
            if entry.decision is not None:
                raise ValueError("duplicate_request_decision")
            entry.decision = pointer

    def append(self, kind: str, value: dict[str, Any]) -> Pointer:
        if kind not in self.sequence:
            raise ValueError("unknown_journal")
        if kind == "signals":
            existing = self.entries.get(value["key"])
            if value["type"] == "discovery" and (existing or len(self.entries) >= MAX_INDEX):
                raise ValueError("duplicate_or_full_discovery_index")
            if value["type"] == "decision" and (existing is None or existing.decision is not None):
                raise ValueError("orphan_or_duplicate_decision")
        data = encoded({"record": value, "sha256": sha(value)}) + b"\n"
        if len(data) > 2 * MIB:
            raise StorageFull("record_bytes")
        if self.sizes[kind] + len(data) > self.limits[kind] - (8192 if kind == "audit" else 0):
            raise StorageFull(kind)
        if self.total() + len(data) > self.limits["total"] - 8192:
            raise StorageFull("total")
        for budget in (kind, "total"):
            size = self.sizes[kind] if budget == kind else self.total()
            if size + len(data) >= self.limits[budget] * 0.8 and budget not in self.warned:
                self.warned.add(budget)
                self.append(
                    "audit",
                    {
                        "type": "capacity_review_required",
                        "budget": budget,
                        "bytes": size,
                        "limit": self.limits[budget],
                    },
                )
        path = self.root / f"{kind}-{self.sequence[kind]:08d}.jsonl"
        if path.exists() and path.stat().st_size + len(data) > self.fragment:
            self.sequence[kind] += 1
            path = self.root / f"{kind}-{self.sequence[kind]:08d}.jsonl"
        fresh = not path.exists()
        self._file_slot(path)
        with path.open("ab") as file:
            pointer = Pointer(path.name, file.tell())
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        if fresh:
            self._sync_dir()
        self.sizes[kind] += len(data)
        if kind == "signals":
            self._index(pointer, value)
        return pointer

    def emergency(self, reason: str, report: dict[str, Any] | None = None) -> None:
        """Reserved audit bytes for stop, never evict evidence to make space."""
        import time

        data: dict[str, Any] = {
            "type": "collection_stopped",
            "reason": reason,
            "utc_ns": time.time_ns(),
        }
        if report is not None:
            data.update(
                termination=report["termination"],
                public_restriction=report["public_restriction"],
                incomplete_coverage_from=report.get("incomplete_coverage_from"),
            )
        line = encoded({"record": data, "sha256": sha(data)}) + b"\n"
        if (
            self.sizes["audit"] + len(line) <= self.limits["audit"]
            and self.total() + len(line) <= self.limits["total"]
        ):
            path = self.root / f"audit-{self.sequence['audit']:08d}.jsonl"
            with path.open("ab") as file:
                file.write(line)
                file.flush()
                os.fsync(file.fileno())
            self.sizes["audit"] += len(line)
            self._sync_dir()

    def checkpoint(self, value: dict[str, Any]) -> None:
        self.save_state("checkpoint", value)

    def save_state(self, name: str, value: dict[str, Any]) -> None:
        if name not in ("checkpoint", "retention"):
            raise ValueError("invalid_state_file")
        data = encoded({"record": value, "sha256": sha(value)})
        if self.total() + len(data) > self.limits["total"] - 8192 or len(data) > self.limits["tmp"]:
            raise StorageFull("checkpoint")
        path = self.root / f"{name}.tmp"
        self._file_slot(path)
        with path.open("wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(path, self.root / f"{name}.json")
        self._sync_dir()

    def load_checkpoint(self) -> dict[str, Any] | None:
        return self.load_state("checkpoint")

    def load_state(self, name: str) -> dict[str, Any] | None:
        if name not in ("checkpoint", "retention"):
            raise ValueError("invalid_state_file")
        path = self.root / f"{name}.json"
        if not path.exists():
            return None
        value = json.loads(path.read_bytes())
        if sha(value["record"]) != value["sha256"]:
            raise ValueError(f"{name}_checksum_mismatch")
        return value["record"]

    def rotate_raw(self, before_ns: int, now_ns: int) -> None:
        """Only sealed fragments older than the bounded pre-target buffer are deletable."""
        if self.sizes["raw"] < self.limits["raw"] - 2 * self.fragment:
            return
        paths = sorted(self.root.glob("raw-*.jsonl"))
        for path in paths[:-1]:
            first: dict[str, Any] | None = None
            last: dict[str, Any] | None = None
            for _, row in self._read_file(path):
                first = first or row
                last = row
            if last is None or last["received"]["utc_ns"] >= before_ns:
                continue
            with path.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            size = path.stat().st_size
            self.append(
                "audit",
                {
                    "type": "delete_intent",
                    "file": path.name,
                    "sha256": digest,
                    "bytes": size,
                    "utc_ns": now_ns,
                    "first": first,
                    "last": last,
                    "reason": "raw_budget",
                    "proof": "key_copy_fsync_precedes_raw_append; prebuffer_expired",
                },
            )
            path.unlink()
            self._sync_dir()
            self.sizes["raw"] -= size
            self.append("audit", {"type": "delete_complete", "file": path.name, "utc_ns": now_ns})
            if self.sizes["raw"] < self.limits["raw"] - 2 * self.fragment:
                break

    def _recover_deletions(self) -> None:
        pending: dict[str, dict[str, Any]] = {}
        for _, row in self.records("audit"):
            if row["type"] == "delete_intent":
                pending[row["file"]] = row
            elif row["type"] in ("delete_complete", "delete_recovered"):
                pending.pop(row["file"], None)
            if len(pending) > 128:
                raise ValueError("unbounded_pending_deletions")
        for name in pending:
            # A crash before unlink cancels deletion; the normal audited path may retry later.
            self.append(
                "audit",
                {
                    "type": "delete_recovered",
                    "file": name,
                    "file_present": (self.root / name).exists(),
                },
            )

    def close(self) -> None:
        if not self.lock.closed:
            fcntl.flock(self.lock, fcntl.LOCK_UN)
            self.lock.close()
