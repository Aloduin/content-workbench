import re
from dataclasses import dataclass
from pathlib import Path

from .exceptions import VaultAccessError
from .models import FOLDERS, HistoryAsset, Reusable


def checked_path(home: Path, relative: str) -> Path:
    """Reject traversal before normalization, including Windows drive and ADS forms."""
    parts = relative.split("/")
    if any(
        not p
        or p in (".", "..")
        or p.endswith((" ", "."))
        or re.search(r"[\\:\x00-\x1f]|%[a-fA-F0-9]{2}", p)
        or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?", p)
        for p in parts
    ):
        raise VaultAccessError("Invalid workspace path")
    path = home
    for part in parts:
        path = path / part
        if path.is_symlink() or path.resolve() != path:
            raise VaultAccessError("Workspace links are forbidden")
    if path.is_file() and path.stat().st_nlink > 1:
        raise VaultAccessError("Linked files are forbidden")
    return path


@dataclass(frozen=True)
class Binding:
    home: Path
    vault: str
    scopes: frozenset[str]
    shared_skills: bool

    def source(self, scope: str, relative: str, *, shared: bool = False) -> Path:
        if (
            scope not in self.scopes
            or (shared and scope != "shared")
            or not relative.startswith(f"sources/{scope}/")
        ):
            raise VaultAccessError("Source Scope denied")
        return checked_path(self.home, relative)

    def asset_path(self, owner: str, relative: str) -> Path:
        parts = relative.split("/")
        if (
            len(parts) != 4
            or parts[:2] != ["vaults", owner]
            or parts[2] not in FOLDERS
            or (
                owner != self.vault
                and not (
                    self.shared_skills and owner == "shared" and parts[2] == "skills"
                )
            )
        ):
            raise VaultAccessError("Asset outside bound Vault")
        return checked_path(self.home, relative)

    def validate_refs(self, owner: str, asset: Reusable) -> set[str]:
        refs = getattr(asset, "source_refs", [])
        if isinstance(asset, HistoryAsset):
            refs = [
                *asset.source_sessions,
                *(r for task in asset.open_tasks for r in task.source_refs),
            ]
        for ref in refs:
            self.source(ref.source_scope, ref.path, shared=owner == "shared")
        return {ref.source_scope for ref in refs}
