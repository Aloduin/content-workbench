"""Cross-process Vault lock and write-ahead operation records (V1.3 §02).

``operations/<vault>.lock`` is an OS advisory lock, released by the kernel if the
process dies, so a crash never leaves a stale lock behind. ``operations/<vault>/``
holds one JSON record per unfinished multi-file operation. While a record exists,
compilation and competing review writes are refused; read-only diagnostics still
work. Records are local only and never enter Git, the index or any context.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .exceptions import (
    OperationBusyError,
    OperationPendingError,
    VaultAccessError,
    WorkbenchError,
)
from .vault import Binding, checked_path

if os.name == "nt":
    import msvcrt

    def _try_lock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle) -> None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


_ownership = threading.local()


def sha(data: bytes | None) -> str | None:
    return None if data is None else "sha256:" + hashlib.sha256(data).hexdigest()


@contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Non-blocking exclusive OS lock on ``path``; OSError when it is held."""
    with path.open("a+b") as handle:
        _try_lock(handle)
        try:
            yield
        finally:
            _unlock(handle)


@contextmanager
def vault_lock(binding: Binding) -> Iterator[None]:
    """Only the owning thread may re-enter. All other callers take the OS lock."""
    key = (os.getpid(), binding.home, binding.vault)
    held = vars(_ownership).setdefault("held", set())
    if key in held:
        yield
        return
    folder = checked_path(binding.home, "operations")
    folder.mkdir(exist_ok=True)
    path = checked_path(binding.home, f"operations/{binding.vault}.lock")
    lock = file_lock(path)
    try:
        lock.__enter__()
    except OSError as exc:
        raise OperationBusyError(
            f"Another cw operation holds the '{binding.vault}' lock. "
            "Wait for it to finish and retry."
        ) from exc
    held.add(key)
    try:
        yield
    finally:
        held.discard(key)
        lock.__exit__(None, None, None)


def _folder(binding: Binding) -> Path:
    return checked_path(binding.home, f"operations/{binding.vault}")


def pending(binding: Binding) -> list[str]:
    folder = _folder(binding)
    if not folder.is_dir():
        return []
    return sorted(child.name for child in folder.iterdir())


def ensure_no_pending(binding: Binding) -> None:
    """Refuse work that must not run on top of a half-applied operation."""
    found = pending(binding)
    if found:
        raise OperationPendingError(
            f"Unfinished operation(s) in vault '{binding.vault}': "
            + ", ".join(found)
            + ". Run cw doctor and follow docs/phase-2.md before continuing."
        )


@contextmanager
def stable_vault(binding: Binding) -> Iterator[None]:
    """Check for interrupted reviews only after excluding competing writers."""
    with vault_lock(binding):
        ensure_no_pending(binding)
        yield


class Step(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    action: Literal["replace", "create", "delete"]
    before_hash: str | None
    after_hash: str | None
    before_text: str | None
    after_text: str | None
    done: bool = False


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str
    kind: Literal["approve", "reject"]
    vault: str
    asset_id: str
    created_at: str
    steps: list[Step]


def _write_atomic(path: Path, text: str) -> None:
    temp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    with temp.open("x", encoding="utf8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


class OperationLog:
    """Write-ahead record for one operation. Created before the first business write."""

    def __init__(self, binding: Binding, record: Record) -> None:
        self.binding = binding
        self.record = record
        self.path = checked_path(
            binding.home, f"operations/{binding.vault}/{record.operation_id}.json"
        )

    @classmethod
    def begin(
        cls, binding: Binding, kind: str, asset_id: str, steps: list[Step]
    ) -> OperationLog:
        for step in steps:
            binding.asset_path(binding.vault, step.path)
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        record = Record(
            operation_id=f"op-{stamp}-{secrets.token_hex(3)}",
            kind=kind,
            vault=binding.vault,
            asset_id=asset_id,
            created_at=datetime.now(UTC).isoformat(),
            steps=steps,
        )
        folder = _folder(binding)
        folder.mkdir(parents=True, exist_ok=True)
        log = cls(binding, record)
        with log.path.open("x", encoding="utf8") as stream:
            stream.write(record.model_dump_json(indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        return log

    def mark_done(self, index: int) -> None:
        self.record.steps[index].done = True
        _write_atomic(self.path, self.record.model_dump_json(indent=2))

    def clear(self) -> None:
        self.path.unlink()


def _classify(binding: Binding, step: Step) -> str:
    path = binding.asset_path(binding.vault, step.path)
    current = path.read_bytes() if path.is_file() else None
    now = sha(current)
    if now == step.before_hash:
        return "original"
    if now == step.after_hash:
        return "planned"
    return "unexpected"


def describe_pending(binding: Binding) -> list[str]:
    """Read-only description of unfinished records, one line per finding."""
    lines: list[str] = []
    folder = _folder(binding)
    if not folder.is_dir():
        return lines
    for child in sorted(folder.iterdir()):
        try:
            checked = checked_path(
                binding.home, f"operations/{binding.vault}/{child.name}"
            )
            record = Record.model_validate(json.loads(checked.read_text("utf8")))
        except VaultAccessError:
            raise
        except (OSError, ValueError, ValidationError, WorkbenchError):
            lines.append(f"{child.name}: record is unreadable; inspect it manually")
            continue
        if record.vault != binding.vault:
            raise VaultAccessError("Recovery record outside bound Vault")
        for step in record.steps:
            binding.asset_path(binding.vault, step.path)
        lines.append(
            f"{record.operation_id} ({record.kind} {record.asset_id}, "
            f"{record.created_at})"
        )
        for number, step in enumerate(record.steps, 1):
            try:
                state = _classify(binding, step)
            except VaultAccessError:
                raise
            except (OSError, WorkbenchError):
                state = "unreadable"
            lines.append(f"  step {number} {step.action} {step.path}: {state}")
    return lines
