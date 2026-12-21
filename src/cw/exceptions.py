class WorkbenchError(Exception):
    """A user-correctable workspace error."""


class VaultAccessError(WorkbenchError):
    """A denied path, binding or source reference."""


class UnsupportedFormatError(WorkbenchError):
    """A file declares a format_version this cw build cannot read safely."""


class RemotePolicyError(VaultAccessError):
    """A denied or unconfirmed remote LLM call."""


class DocumentReadError(WorkbenchError):
    """An invalid locator, unsupported format, or oversized read_doc request."""


class TokenBudgetError(WorkbenchError):
    """Required assets or final rendered context exceeded token budget."""

    def __init__(
        self,
        message: str,
        *,
        layer: str,
        required_tokens: int,
        available_tokens: int,
        related_ids: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.layer = layer
        self.required_tokens = required_tokens
        self.available_tokens = available_tokens
        self.related_ids = list(related_ids or [])
