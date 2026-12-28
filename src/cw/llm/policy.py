"""Whether material may be sent to a provider, and what the user is told first."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from ..core.exceptions import RemotePolicyError
from ..core.vault import Binding
from .providers import ProviderConfig


@dataclass(frozen=True)
class RemoteDisclosure:
    vault: str
    provider: str
    model_id: str
    endpoint_host: str
    source_scopes: tuple[str, ...]
    source_paths: tuple[str, ...]
    purpose: str


ConfirmCallback = Callable[[RemoteDisclosure], bool]


def enforce_remote_policy(
    binding: Binding,
    provider_name: str,
    provider_cfg: ProviderConfig,
    model_id: str,
    *,
    source_scopes: list[str],
    source_paths: list[str],
    purpose: str,
    confirm: ConfirmCallback | None = None,
) -> None:
    if not provider_cfg.is_remote():
        return
    if not binding.allow_remote_llm:
        raise RemotePolicyError(
            f"Remote LLM provider '{provider_name}' is disabled for vault '{binding.vault}'."
        )
    if binding.require_confirmation_for_remote:
        if confirm is None:
            raise RemotePolicyError(
                f"Remote LLM provider '{provider_name}' requires explicit user confirmation."
            )
        disclosure = RemoteDisclosure(
            vault=binding.vault,
            provider=provider_name,
            model_id=model_id,
            endpoint_host=provider_cfg.endpoint_host(),
            source_scopes=tuple(sorted(set(source_scopes))),
            source_paths=tuple(source_paths),
            purpose=purpose,
        )
        if not confirm(disclosure):
            raise RemotePolicyError("Remote LLM call was declined by user.")
