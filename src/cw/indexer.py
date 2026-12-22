"""Scoped inventory and transactional FTS index. Originals are never modified."""

import hashlib
import json
import logging
import re
import sqlite3
import warnings
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from functools import cache
from pathlib import Path

import yaml
from pydantic import ValidationError

from .database import database
from .exceptions import UnsupportedFormatError, VaultAccessError, WorkbenchError
from .models import (
    FOLDERS,
    AssetType,
    HistoryAsset,
    RecipeAsset,
    Reusable,
    load_asset,
)
from .operations import describe_pending, pending, stable_vault, vault_lock
from .tokenizer import DEFAULT_TOKENIZER_ID, estimate_tokens
from .vault import Binding, checked_path

TOKENIZER = DEFAULT_TOKENIZER_ID
VISIBLE = """
(a.vault=:vault OR (:shared AND a.vault='shared' AND a.type='skill' AND a.status='verified'))
AND NOT EXISTS (
 SELECT 1 FROM json_each(a.scopes_json)
 WHERE value NOT IN (SELECT value FROM json_each(:scopes))
)
"""


def permissions(binding: Binding) -> dict:
    return {
        "vault": binding.vault,
        "shared": binding.shared_skills,
        "scopes": json.dumps(sorted(binding.scopes)),
    }


def digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@cache
def segmenter():
    with warnings.catch_warnings():
        # jieba 0.42.1 uses legacy regex literals on Python 3.11+.
        for category in (SyntaxWarning, DeprecationWarning):
            warnings.filterwarnings(
                "ignore", message="invalid escape sequence", category=category
            )
        import jieba
    jieba.setLogLevel(logging.WARNING)
    return jieba.Tokenizer()


def words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", " ".join(segmenter().cut_for_search(text)))


def estimate(text: str) -> int:
    return estimate_tokens(text, TOKENIZER)


def document_id(scope: str, relative: str) -> str:
    return "doc-" + scope + "-" + hashlib.sha256(relative.encode()).hexdigest()


def sources(
    binding: Binding, scope: str, folder: Path
) -> Iterator[tuple[str, str, str, str]]:
    for child in sorted(folder.iterdir()):
        relative = child.relative_to(binding.home).as_posix()
        path = binding.source(scope, relative)
        if path.is_dir():
            yield from sources(binding, scope, path)
        elif path.is_file() and path.suffix.lower() in {".md", ".txt", ".pdf", ".docx"}:
            doc_id = document_id(scope, relative)
            with path.open("rb") as stream:
                checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            yield doc_id, scope, relative, "sha256:" + checksum


def asset_files(binding: Binding, owner: str) -> Iterator[tuple[Path, str, str]]:
    for folder, kind in FOLDERS.items():
        if owner == "shared" and kind != "skill":
            continue
        suffixes = {".yaml", ".yml"} if kind == "recipe" else {".md"}
        directories = [checked_path(binding.home, f"vaults/{owner}/{folder}")]
        if owner != "shared" and kind == "history":
            drafts = checked_path(binding.home, f"vaults/{owner}/histories/drafts")
            if drafts.is_dir():
                directories.append(drafts)
        for directory in directories:
            for child in sorted(directory.iterdir()):
                if child.suffix.lower() not in suffixes:
                    continue
                relative = child.relative_to(binding.home).as_posix()
                path = binding.asset_path(owner, relative)
                if path.is_file():
                    yield path, relative, kind


def parse(path: Path, raw: bytes, kind: str) -> tuple[Reusable, str]:
    try:
        asset, body = load_asset(path, raw)
    except UnsupportedFormatError as exc:
        raise UnsupportedFormatError(f"{path.name}: {exc}") from exc
    except ValidationError as exc:
        field = ".".join(map(str, exc.errors()[0]["loc"]))
        raise WorkbenchError(f"{path.name}: invalid {kind} field: {field}") from exc
    except (ValueError, yaml.YAMLError) as exc:
        raise WorkbenchError(
            f"{path.name}: invalid {kind} YAML, frontmatter or headings"
        ) from exc
    if kind != asset.type:
        raise WorkbenchError(f"{path.name}: asset type conflicts with directory")
    return asset, body


def validate_recipe(
    db: sqlite3.Connection, binding: Binding, recipe: RecipeAsset
) -> None:
    params = permissions(binding)
    for group, items in recipe.l1_assets:
        allow_shared = group == "skills"
        for item in items:
            target_vault, target_id = binding.parse_asset_ref(
                item.id, allow_shared=allow_shared
            )
            row = db.execute(
                f"""SELECT 1 FROM assets_meta a
                WHERE a.vault=:target_vault AND a.id=:id AND a.type=:type AND {VISIBLE}""",
                {
                    **params,
                    "target_vault": target_vault,
                    "id": target_id,
                    "type": FOLDERS[group],
                },
            ).fetchone()
            if not row:
                raise VaultAccessError("Recipe asset missing or denied")
    for doc in recipe.l2_sources:
        row = db.execute(
            """SELECT 1 FROM documents WHERE doc_id=:id
            AND source_scope IN (SELECT value FROM json_each(:scopes))""",
            {**params, "id": doc.doc_id},
        ).fetchone()
        if not row:
            raise VaultAccessError("Recipe document missing or denied")


def history_link_error(
    history: HistoryAsset, target: tuple[str, str | None] | None
) -> str | None:
    """Same predecessor contract for in-memory diagnostics and indexed assets."""
    if target is None:
        return "history_previous_missing"
    kind, project = target
    if kind != "history":
        return "history_previous_invalid_type"
    if project != history.project:
        return "history_previous_project_mismatch"
    return None


def validate_history_links(
    db: sqlite3.Connection, binding: Binding, histories: list[HistoryAsset]
) -> None:
    for history in histories:
        if history.previous_snapshot_id is None:
            continue
        row = db.execute(
            """SELECT type, project FROM assets_meta
            WHERE vault=? AND id=?""",
            (binding.vault, history.previous_snapshot_id),
        ).fetchone()
        if history_link_error(history, (row["type"], row["project"]) if row else None):
            raise WorkbenchError(
                f"History '{history.id}' references invalid previous_snapshot_id "
                f"'{history.previous_snapshot_id}' for project '{history.project}'"
            )


def insert_asset(
    db: sqlite3.Connection,
    owner: str,
    relative: str,
    asset: Reusable,
    body: str,
    checksum: str,
    scopes: set[str],
) -> None:
    title = asset.name if isinstance(asset, RecipeAsset) else asset.title
    content = asset.model_dump_json() + "\n" + body
    try:
        db.execute(
            """INSERT INTO assets_meta
          (id,vault,type,title,project,status,priority,rel_path,content_hash,token_estimate,
           tags_json,updated_at,tokenizer_id,estimated,scopes_json)
          VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                asset.id,
                owner,
                asset.type,
                title,
                getattr(asset, "project", None),
                asset.status,
                getattr(asset, "priority", "normal"),
                relative,
                checksum,
                estimate(body or content),
                json.dumps(asset.tags, ensure_ascii=False),
                datetime.now(UTC).isoformat(),
                TOKENIZER,
                1,
                json.dumps(sorted(scopes)),
            ),
        )
    except sqlite3.IntegrityError as exc:
        raise WorkbenchError(
            f"Duplicate asset ID '{asset.id}' or path at {relative} in vault '{owner}'."
        ) from exc
    db.execute(
        "INSERT INTO assets_fts VALUES (?,?,?,?,?,?)",
        (
            asset.id,
            owner,
            asset.type,
            title,
            " ".join(asset.tags),
            " ".join(words(content)),
        ),
    )


def index(binding: Binding, rebuild: bool = False, *, list_docs: bool = False) -> dict:
    """Refresh the index under the Vault lock (re-entrant inside a review)."""
    with stable_vault(binding):
        return _index(binding, rebuild, list_docs=list_docs)


def recovery_rebuild(binding: Binding, confirm: Callable[[str], bool]) -> dict:
    """Explicit recovery only. Never remove the maintainer's operation records."""
    with vault_lock(binding):
        if not pending(binding):
            raise WorkbenchError("No pending review operation to recover")
        describe_pending(binding)
        if not confirm(binding.vault):
            raise WorkbenchError(
                "Recovery rebuild requires interactive Vault confirmation"
            )
        return _index(binding, True, list_docs=False)


def _index(binding: Binding, rebuild: bool, *, list_docs: bool) -> dict:
    owners = [binding.vault] + (["shared"] if binding.shared_skills else [])
    counts = {"assets": 0, "documents": 0, "updated": 0}
    with database(binding.home) as db:
        db.execute("BEGIN IMMEDIATE")
        from .manifest import get_or_build_manifest

        for scope in sorted(binding.scopes):
            root = checked_path(binding.home, f"sources/{scope}")
            db.execute("DELETE FROM documents WHERE source_scope=?", (scope,))
            if rebuild:
                db.execute(
                    "DELETE FROM l2_manifest_cache WHERE source_scope=?", (scope,)
                )
            doc_ids: list[str] = []
            for row in sources(binding, scope, root):
                db.execute("INSERT INTO documents VALUES (?,?,?,?)", row)
                doc_ids.append(row[0])
                counts["documents"] += 1
            db.execute(
                """DELETE FROM l2_manifest_cache
                WHERE source_scope=?
                  AND doc_id NOT IN (SELECT doc_id FROM documents WHERE source_scope=?)""",
                (scope, scope),
            )
            for doc_id in doc_ids:
                get_or_build_manifest(db, binding, doc_id)
        recipes = []
        histories = []
        pending = []
        for owner in owners:
            seen_ids: dict[str, str] = {}
            old = {
                r["rel_path"]: r
                for r in db.execute(
                    "SELECT rel_path,id,content_hash FROM assets_meta WHERE vault=?",
                    (owner,),
                )
            }
            for path, relative, kind in asset_files(binding, owner):
                raw = path.read_bytes()
                asset, body = parse(path, raw, kind)
                binding.validate_asset_policy(owner, asset)
                if asset.id in seen_ids:
                    raise WorkbenchError(
                        f"Duplicate asset ID '{asset.id}' in vault '{owner}': "
                        f"{seen_ids[asset.id]} and {relative}"
                    )
                seen_ids[asset.id] = relative
                scopes = binding.validate_refs(owner, asset)
                if isinstance(asset, RecipeAsset):
                    recipes.append(asset)
                elif isinstance(asset, HistoryAsset) and owner == binding.vault:
                    histories.append(asset)
                counts["assets"] += 1
                checksum = digest(raw)
                if (
                    not rebuild
                    and relative in old
                    and old[relative]["content_hash"] == checksum
                ):
                    del old[relative]
                else:
                    pending.append((owner, relative, asset, body, checksum, scopes))
            for stale in old.values():
                key = (owner, stale["id"])
                db.execute("DELETE FROM assets_fts WHERE vault=? AND id=?", key)
                db.execute("DELETE FROM assets_meta WHERE vault=? AND id=?", key)
        for entry in pending:
            insert_asset(db, *entry)
        counts["updated"] = len(pending)
        validate_history_links(db, binding, histories)
        for recipe in recipes:
            validate_recipe(db, binding, recipe)
        if list_docs:
            counts["sources"] = [
                dict(row)
                for row in db.execute(
                    """SELECT doc_id, source_scope, rel_path, content_hash FROM documents
                WHERE source_scope IN (SELECT value FROM json_each(:scopes)) ORDER BY rel_path""",
                    permissions(binding),
                )
            ]
    return counts


def search(
    binding: Binding, query: str, asset_type: AssetType | None = None, limit: int = 5
) -> list[dict]:
    tokens = words(query)
    if not tokens or not 1 <= limit <= 100:
        raise WorkbenchError("Enter keywords and a limit between 1 and 100")
    match = " AND ".join(f'"{token}"' for token in dict.fromkeys(tokens))
    params = {**permissions(binding), "query": match, "type": asset_type}
    result = []
    with stable_vault(binding), database(binding.home) as db:
        rows = db.execute(
            f"""SELECT a.* FROM assets_fts f
          JOIN assets_meta a ON a.id=f.id AND a.vault=f.vault AND a.type=f.type
          WHERE assets_fts MATCH :query AND {VISIBLE}
          AND (:type IS NULL OR a.type=:type) ORDER BY rank,a.vault,a.id""",
            params,
        )
        for row in rows:
            path = binding.asset_path(row["vault"], row["rel_path"])
            if not path.is_file():
                continue
            raw = path.read_bytes()
            if digest(raw) != row["content_hash"]:
                continue
            asset, _ = parse(path, raw, row["type"])
            binding.validate_asset_policy(row["vault"], asset)
            binding.validate_refs(row["vault"], asset)
            if isinstance(asset, RecipeAsset):
                validate_recipe(db, binding, asset)
            fields = (
                "id",
                "vault",
                "type",
                "title",
                "status",
                "token_estimate",
                "tokenizer_id",
            )
            result.append(
                {
                    **{key: row[key] for key in fields},
                    "estimated": bool(row["estimated"]),
                }
            )
            if len(result) == limit:
                break
    return result
