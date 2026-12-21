import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .exceptions import WorkbenchError
from .vault import checked_path

INDEX_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS assets_meta (
 id TEXT NOT NULL,
 vault TEXT NOT NULL CHECK (vault IN ('personal', 'work', 'shared')),
 type TEXT NOT NULL,
 title TEXT NOT NULL,
 project TEXT,
 status TEXT NOT NULL,
 priority TEXT DEFAULT 'normal',
 rel_path TEXT NOT NULL UNIQUE,
 content_hash TEXT NOT NULL,
 token_estimate INTEGER NOT NULL,
 tags_json TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 tokenizer_id TEXT NOT NULL,
 estimated INTEGER NOT NULL,
 scopes_json TEXT NOT NULL,
 PRIMARY KEY (vault, id)
);
CREATE VIRTUAL TABLE IF NOT EXISTS assets_fts USING fts5(
 id UNINDEXED, vault UNINDEXED, type UNINDEXED, title, tags, search_text,
 tokenize='unicode61'
);
CREATE TABLE IF NOT EXISTS documents (
 doc_id TEXT PRIMARY KEY, source_scope TEXT NOT NULL, rel_path TEXT NOT NULL UNIQUE,
 content_hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS l2_manifest_cache (
 doc_id TEXT PRIMARY KEY,
 source_scope TEXT NOT NULL CHECK (source_scope IN ('personal', 'work', 'shared')),
 rel_path TEXT NOT NULL UNIQUE,
 content_hash TEXT NOT NULL,
 parser_id TEXT NOT NULL,
 parser_version TEXT NOT NULL,
 short_summary TEXT NOT NULL,
 toc_json TEXT NOT NULL,
 token_estimate INTEGER NOT NULL,
 tokenizer_id TEXT NOT NULL,
 toc_confidence TEXT NOT NULL,
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS l3_digest_cache (
 vault TEXT NOT NULL CHECK (vault IN ('personal', 'work')),
 cache_key TEXT NOT NULL,
 doc_ids_json TEXT NOT NULL,
 source_scopes_json TEXT NOT NULL,
 sources_json TEXT NOT NULL,
 task_focus_hash TEXT NOT NULL,
 prompt_version TEXT NOT NULL,
 prompt_content_hash TEXT NOT NULL,
 provider TEXT NOT NULL,
 model_id TEXT NOT NULL,
 generation_params_hash TEXT NOT NULL,
 output_schema_version TEXT NOT NULL,
 compiler_version TEXT NOT NULL,
 digest_markdown TEXT NOT NULL,
 source_refs_json TEXT NOT NULL,
 token_estimate INTEGER NOT NULL,
 tokenizer_id TEXT NOT NULL,
 created_at TEXT NOT NULL,
 PRIMARY KEY (vault, cache_key)
);
PRAGMA user_version=2;
"""


@contextmanager
def open_readonly(home: Path) -> Iterator[sqlite3.Connection]:
    """Open an existing index without creating, migrating or writing anything.

    Used by diagnostics. It never falls back to the writable initializer.
    """
    path = checked_path(home, "index/context.db")
    if not path.is_file():
        raise FileNotFoundError("index/context.db")

    def snapshot() -> tuple[int, int, int, int]:
        # immutable avoids creating WAL sidecars, but ignores uncheckpointed
        # changes. Refuse journals and check for concurrent changes on exit.
        for ext in ("-journal", "-shm", "-wal"):
            if checked_path(home, "index/context.db" + ext).exists():
                raise sqlite3.OperationalError("Cannot inspect a live journal")
        stat = checked_path(home, "index/context.db").stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns

    before = snapshot()
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        yield db
    if snapshot() != before:
        raise sqlite3.OperationalError("Index changed during diagnostics")


@contextmanager
def database(home: Path) -> Iterator[sqlite3.Connection]:
    path = checked_path(home, "index/context.db")
    for ext in ("-journal", "-shm", "-wal"):
        checked_path(home, "index/context.db" + ext)
    with closing(sqlite3.connect(path, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, INDEX_VERSION):
            raise WorkbenchError(
                f"Unsupported index version {version}; expected {INDEX_VERSION}. "
                "Back up and remove index/context.db, then rebuild each Vault."
            )
        try:
            db.executescript(SCHEMA)
        except sqlite3.OperationalError as exc:
            if "fts5" in str(exc).lower():
                raise WorkbenchError("SQLite FTS5 is required") from exc
            raise
        with db:
            yield db
