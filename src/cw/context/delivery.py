"""Handing the rendered text to the clipboard or a file."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from ..core.exceptions import VaultAccessError, WorkbenchError
from ..core.vault import Binding


def copy_to_clipboard(text: str) -> tuple[bool, str | None]:
    """Attempt to copy rendered context to system clipboard without hiding failures."""
    try:
        import pyperclip

        pyperclip.copy(text)
    except (ImportError, OSError, RuntimeError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"
    return True, None


def _is_inside(path: Path, root: Path) -> bool:
    """Whether writing to path would write into root, however path is spelled."""
    if path.is_relative_to(root.resolve()):
        return True
    # A \\?\ prefix, a network share of the local disk or another letter case
    # all compare unequal as text, so ask the filesystem as well.
    return root.is_dir() and any(
        parent.is_dir() and parent.samefile(root) for parent in path.parents
    )


def export_rendered_context(
    binding: Binding,
    export_path: Path,
    content: str,
    *,
    force: bool = False,
) -> dict[str, object]:
    """Export rendered_context anywhere but the folders the workbench owns."""
    raw_target = export_path.expanduser()
    parent = raw_target.parent
    if not parent.exists():
        raise WorkbenchError(f"Export parent directory does not exist: {parent}")
    if parent.is_symlink() or raw_target.is_symlink():
        raise VaultAccessError("Symlink export targets are forbidden")
    resolved = raw_target.resolve()
    home = binding.home.resolve()

    other_vault = "personal" if binding.vault == "work" else "work"
    forbidden_roots = [
        home / "sources",
        home / "config",
        home / "index",
        home / "state",
        home / "operations",
        home / "templates",
        home / "vaults" / other_vault,
        home / "vaults" / "shared",
        home / "packages" / other_vault,
    ]
    for root in forbidden_roots:
        if _is_inside(resolved, root):
            raise VaultAccessError(f"Export target is inside protected path: {root}")

    if resolved.exists():
        if resolved.is_dir():
            raise WorkbenchError(f"Export target is a directory: {resolved}")
        stat = resolved.stat()
        if stat.st_nlink > 1:
            raise VaultAccessError("Linked export targets are forbidden")
        if not force:
            raise WorkbenchError(
                f"Export target already exists: {resolved} "
                f"(size={stat.st_size} bytes). Use --force to overwrite."
            )
        previous_info: dict[str, object] | None = {
            "path": str(resolved),
            "size_bytes": stat.st_size,
            "modified_at": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
        }
    else:
        previous_info = None

    resolved.write_text(content, encoding="utf-8")
    return {
        "exported_path": str(resolved),
        "overwritten": previous_info is not None,
        "previous_file": previous_info,
    }
