"""CLI-only import and read-only verification of redacted session snapshots."""

import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from ..config import load_settings
from ..content.indexer import document_id
from ..content.manifest import build_manifest, upsert_manifest
from ..core.database import database
from ..core.exceptions import (
    OperationBusyError,
    ProjectError,
    VaultAccessError,
    WorkbenchError,
)
from ..core.formats import check_format_version
from ..core.hashing import digest
from ..core.models import parse_yaml
from ..core.operations import stable_vault
from ..core.redaction import Redactor, unterminated_private_key
from ..core.tokenizer import check_tokenizer_offline
from ..core.vault import Binding
from .project import (
    _open_readonly,
    _plain_stat,
    find_declaration_dir,
    resolve_handoff_task,
)
from .session_logs import Tool, parse_log

MAX_BYTES = 50 * 1024 * 1024
HASH = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
NAME = re.compile(r"\d{4}-\d\d-\d\d-([a-f0-9]{12,64})\.md")


class Snapshot(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    format_version: Literal[1] = 1
    tool: Tool
    session_identity: HASH
    dedup_key: HASH
    body_hash: HASH
    imported_at: str
    parser_version: Literal[1] = 1
    redaction_version: Literal[1] = 1
    redaction_hits: dict[str, int]
    project: str
    task_key: str


def key(vault, tool, project, task_key, identity, body_hash):
    parts = [vault, tool, project, task_key, identity, body_hash]
    return digest(json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode())


def inspect_file(path, limit):
    try:
        for part in reversed(path.parents):
            if not stat.S_ISDIR(_plain_stat(part).st_mode):
                raise VaultAccessError("Invalid directory")
        info = _plain_stat(path)
    except ProjectError:
        raise VaultAccessError("Links and reparse points are not allowed") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise VaultAccessError("Expected a single regular file within the size limit")
    return info


def read_checked(path, limit):
    before = inspect_file(path, limit)
    with open(path, "rb", opener=_open_readonly) as stream:

        def verify(info):
            if (
                not os.path.samestat(before, info)
                or info.st_nlink != 1
                or info.st_size != before.st_size
                or info.st_mtime_ns != before.st_mtime_ns
            ):
                raise VaultAccessError("Session file changed")

        verify(os.fstat(stream.fileno()))
        verify(inspect_file(path, limit))
        data = stream.read(limit + 1)
        verify(os.fstat(stream.fileno()))
        verify(inspect_file(path, limit))
        if len(data) != before.st_size:
            raise VaultAccessError("Session file changed")
        return data


def external(path, home):
    path = path.absolute()
    if path.anchor.startswith("\\\\") or any(
        ":" in p or (p != ".." and p.endswith((" ", "."))) for p in path.parts[1:]
    ):
        raise VaultAccessError("Invalid local session path")
    try:
        inspect_file(path, MAX_BYTES)
        real = path.resolve(strict=True)
        if real.is_relative_to(home):
            raise VaultAccessError("Input must be outside CW_HOME")
        text = (
            read_checked(path, MAX_BYTES)
            .decode("utf-8-sig")
            .replace("\r\n", "\n")
            .replace("\r", "\n")
        )
        if not text.strip() or "\x00" in text:
            raise ValueError
        return text, os.path.normcase(str(real))
    except (OSError, ValueError, RuntimeError, WorkbenchError):
        raise VaultAccessError(
            "Expected a plain UTF-8 file outside CW_HOME (max 50 MiB)"
        ) from None


def folder(b, tool):
    if b.vault not in ("personal", "work") or tool not in (
        "manual",
        "claude-code",
        "codex",
    ):
        raise VaultAccessError("Invalid session Vault or tool")
    return b.source(b.vault, f"sources/{b.vault}/conversations/{tool}")


def candidates(b, tool):
    base = folder(b, tool)
    for part in (base.parent, base):
        if part.exists() and not part.is_dir():
            relative = part.relative_to(b.home).as_posix()
            raise WorkbenchError(f"{relative} must be a directory")
    if base.exists():
        for path in sorted(base.iterdir()):
            if NAME.fullmatch(path.name):
                yield b.source(b.vault, path.relative_to(b.home).as_posix())


def _parts(raw: bytes) -> list[str]:
    return re.split(r"(?m)^---\n", raw.decode(), maxsplit=2)


def snapshot_body(raw: bytes) -> str:
    """The redacted transcript of a snapshot that already passed validate()."""
    return _parts(raw)[2]


def validate(b, path):
    """Verify a snapshot and return it with LF endings, as it was published.

    A Git checkout may convert to CRLF, so body and reference hashes use LF.
    """
    meta, raw, _ = _verify(b, path)
    return meta, raw


def _verify(b, path):
    """As validate(), plus the bytes on disk that the checks were run against."""
    stored = read_checked(
        b.source(b.vault, path.relative_to(b.home).as_posix()), MAX_BYTES * 8
    )
    raw = stored.replace(b"\r\n", b"\n")
    try:
        start, header, body = _parts(raw)
        data = parse_yaml(header)
        if start or not isinstance(data, dict):
            raise ValueError
        # Before the field check: a newer layout may add fields.
        check_format_version("session", data.get("format_version"))
        if set(data) != set(Snapshot.model_fields):
            raise ValueError
        meta = Snapshot.model_validate(data)
        prefix = NAME.fullmatch(path.name).group(1)
        if (
            folder(b, meta.tool) != path.parent
            or digest(body.encode()) != meta.body_hash
            or not meta.dedup_key.startswith("sha256:" + prefix)
            or datetime.fromisoformat(meta.imported_at).date().isoformat()
            != path.name[:10]
            or meta.dedup_key
            != key(
                b.vault,
                meta.tool,
                meta.project,
                meta.task_key,
                meta.session_identity,
                meta.body_hash,
            )
        ):
            raise ValueError
        return meta, raw, stored
    except (ValueError, TypeError, yaml.YAMLError, RecursionError, AttributeError):
        raise WorkbenchError("Invalid session snapshot") from None


class SessionMismatch(VaultAccessError):
    """A snapshot in the authorized scope does not match its handoff."""


def available(b, note):
    return not note.session_ref or find_snapshot(b, note) is not None


def locate_snapshot(b, doc_id):
    """The imported snapshot with this document ID, as (path, meta, raw), or None."""
    if doc_id.startswith(
        ("doc-work-", "doc-personal-", "doc-shared-")
    ) and not doc_id.startswith(f"doc-{b.vault}-"):
        raise VaultAccessError("Session Scope denied")
    for tool in ("manual", "claude-code", "codex"):
        for path in candidates(b, tool):
            if document_id(b.vault, path.relative_to(b.home).as_posix()) == doc_id:
                return path, *validate(b, path)
    return None


def find_snapshot(b, note):
    """The verified snapshot ``note.session_ref`` names, as (path, meta, raw)."""
    found = locate_snapshot(b, note.session_ref)
    if found:
        _, meta, raw = found
        if (
            meta.project != note.project
            or meta.task_key != note.task_key
            or digest(raw) != note.session_content_hash
        ):
            raise SessionMismatch("Session reference mismatch")
    return found


def rename_exclusive(temp: Path, target: Path) -> None:
    """Publish atomically. Plain POSIX rename would replace an existing source."""
    if os.name == "nt":
        os.rename(temp, target)
        return
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(temp), os.fsencode(target)
    if sys.platform == "linux" and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        rename.restype = ctypes.c_int
        result = rename(-100, src, -100, dst, 1)  # AT_FDCWD, RENAME_NOREPLACE
    elif sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        result = rename(src, dst, 4)  # RENAME_EXCL
    else:
        raise WorkbenchError("Exclusive rename unavailable on this platform")
    if result:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def publish(b, meta, body):
    base = folder(b, meta.tool)
    base.mkdir(parents=True, exist_ok=True)
    header = yaml.safe_dump(meta.model_dump(), allow_unicode=True, sort_keys=False)
    raw = f"---\n{header}---\n{body}".encode()
    if len(raw) > MAX_BYTES * 8:
        raise WorkbenchError("Redacted session too large")
    # An interrupted import leaves at most an unindexed .tmp, never a review record.
    fd, filename = tempfile.mkstemp(
        dir=folder(b, meta.tool), prefix=".session-", suffix=".tmp"
    )
    temp = Path(filename)
    original = os.fstat(fd)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        for size in range(12, 65, 4):
            name = f"{meta.imported_at[:10]}-{meta.dedup_key[7 : 7 + size]}.md"
            target = folder(b, meta.tool) / name
            if not os.path.samestat(inspect_file(temp, MAX_BYTES * 8), original):
                raise VaultAccessError("Session staging file changed")
            try:
                rename_exclusive(temp, target)
            except FileExistsError:
                continue
            return target
        raise WorkbenchError("Session filename collision")
    except BaseException:
        if temp.exists() and os.path.samestat(
            inspect_file(temp, MAX_BYTES * 8), original
        ):
            temp.unlink()
        raise


def refresh(b, relative, doc_id, raw):
    check_tokenizer_offline()
    manifest = build_manifest(
        doc_id=doc_id, source_scope=b.vault, relative_path=relative, raw=raw
    )
    with database(b.home) as db:
        db.execute(
            """INSERT INTO documents VALUES (?,?,?,?)
        ON CONFLICT(doc_id) DO UPDATE SET content_hash=excluded.content_hash
        WHERE source_scope=excluded.source_scope AND rel_path=excluded.rel_path""",
            (doc_id, b.vault, relative, manifest.content_hash),
        )
        if db.execute("SELECT changes()").fetchone()[0] != 1:
            raise VaultAccessError("Document conflict")
        upsert_manifest(db, manifest)


def store(b, meta, body):
    for path in candidates(b, meta.tool):
        if meta.dedup_key.startswith("sha256:" + NAME.fullmatch(path.name).group(1)):
            old, raw, stored = _verify(b, path)
            if old.dedup_key == meta.dedup_key:
                break
    else:
        path = publish(b, meta, body)
        old, raw, stored = _verify(b, path)
        if old != meta:
            raise VaultAccessError("Snapshot changed during publication")
    relative = path.relative_to(b.home).as_posix()
    doc_id = document_id(b.vault, relative)
    try:
        # The index records the file as it is, matching what read_doc will hash.
        refresh(b, relative, doc_id, stored)
    except (
        OSError,
        sqlite3.Error,
        WorkbenchError,
        ValueError,
        RuntimeError,
        OverflowError,
    ):
        raise WorkbenchError(
            f"Snapshot saved, indexing pending. Retry import: {doc_id}"
        ) from None
    return {
        "doc_id": doc_id,
        "content_hash": digest(raw),
        "redaction_hits": old.redaction_hits,
    }


def import_session(
    b: Binding,
    path: Path,
    tool: Tool,
    project_dir: Path,
    task: str | None,
    confirm: Callable[[str], bool],
    warn: Callable[[str], None] = lambda _: None,
):
    folder(b, tool)
    ref = resolve_handoff_task(b, project_dir, task)
    root = find_declaration_dir(project_dir)
    if root is None:
        raise VaultAccessError("Missing project")
    text, identity = external(path, b.home)
    redactor = Redactor(load_settings(b.home).redaction.extra_patterns)
    if any(redactor.redact(v) != v for v in (ref.project, ref.task, ref.task_key)):
        raise WorkbenchError("Project or task name looks sensitive; rename it first")
    if tool == "manual":
        if path.suffix.lower() not in (".md", ".txt", ".markdown"):
            raise WorkbenchError("Expected Markdown or TXT")
        if cut := unterminated_private_key(text):
            warn(
                f"Private key marker on line {cut[0]} has no END line. Redaction "
                f"removes everything from there to the end ({cut[1]} lines)."
            )
    else:
        text, identity = parse_log(text, tool, root, redactor)
    # A log reports its own directory, so a match never replaces the confirmation.
    if not confirm(f"{b.vault}/{ref.task_key}"):
        raise WorkbenchError("Import not confirmed. TTY confirmation required")
    body = redactor.redact(text) if tool == "manual" else text
    identity = digest(identity.encode())
    checksum = digest(body.encode())
    meta = Snapshot(
        tool=tool,
        project=ref.project,
        task_key=ref.task_key,
        body_hash=checksum,
        session_identity=identity,
        dedup_key=key(b.vault, tool, ref.project, ref.task_key, identity, checksum),
        imported_at=datetime.now(UTC).isoformat(),
        redaction_hits=dict(redactor.hits),
    )
    deadline = time.monotonic() + 10
    while True:
        try:
            with stable_vault(b):
                return store(b, meta, body)
        except OperationBusyError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)
