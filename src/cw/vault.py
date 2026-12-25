import re
from dataclasses import dataclass
from pathlib import Path

from .exceptions import VaultAccessError, WorkbenchError
from .models import FOLDERS, HistoryAsset, Reusable, SkillAsset

_ID_RE = re.compile(r"^[\w.-]+$")


def is_draft_history_path(relative: str) -> bool:
    parts = relative.split("/")
    return len(parts) == 5 and parts[2] == "histories" and parts[3] == "drafts"


# A History promoted from a handoff note is named after it (V1.3 §04).
PROMOTED_PREFIX = "hist-"
_PROMOTED_RE = re.compile(PROMOTED_PREFIX + r"ho-\d{8}T\d{6}Z-[0-9a-f]{4,16}")


def is_promoted_history(asset_id: str) -> bool:
    return bool(_PROMOTED_RE.fullmatch(asset_id))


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
    allow_remote_llm: bool = False
    require_confirmation_for_remote: bool = True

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
        valid_layout = (
            len(parts) == 4 and parts[:2] == ["vaults", owner] and parts[2] in FOLDERS
        ) or (
            len(parts) == 5
            and owner == self.vault
            and parts[:4] == ["vaults", owner, "histories", "drafts"]
        )
        if not valid_layout or (
            owner != self.vault
            and not (
                self.shared_skills
                and owner == "shared"
                and len(parts) == 4
                and parts[2] == "skills"
            )
        ):
            raise VaultAccessError("Asset outside bound Vault")
        return checked_path(self.home, relative)

    def parse_asset_ref(
        self, ref: str, *, allow_shared: bool = False
    ) -> tuple[str, str]:
        if ":" in ref:
            prefix, asset_id = ref.split(":", 1)
            if (
                prefix != "shared"
                or not allow_shared
                or not self.shared_skills
                or not _ID_RE.fullmatch(asset_id)
            ):
                raise VaultAccessError("Asset reference outside bound Vault")
            return "shared", asset_id
        if not _ID_RE.fullmatch(ref):
            raise VaultAccessError("Invalid asset reference")
        return self.vault, ref

    def validate_asset_policy(self, owner: str, asset: Reusable) -> None:
        if owner == "shared":
            if not isinstance(asset, SkillAsset):
                raise VaultAccessError("Only skills are allowed in shared vault")
            if asset.status != "verified":
                raise WorkbenchError(
                    f"Shared skill '{asset.id}' must have status 'verified'"
                )
            if asset.provenance is None:
                raise WorkbenchError(
                    f"Shared skill '{asset.id}' requires provenance and publication metadata"
                )
        elif isinstance(asset, SkillAsset) and asset.provenance is not None:
            raise WorkbenchError(
                f"Private skill '{asset.id}' must not declare shared provenance"
            )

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
