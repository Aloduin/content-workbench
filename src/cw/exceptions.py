class WorkbenchError(Exception):
    """A user-correctable workspace error."""


class VaultAccessError(WorkbenchError):
    """A denied path, binding or source reference."""


class UnsupportedFormatError(WorkbenchError):
    """A file declares a format_version this cw build cannot read safely."""


class ProjectError(WorkbenchError):
    """An invalid project declaration, task name, or a Vault mismatch."""

    def __init__(self, message: str, *, code: str = "project_declaration_invalid"):
        super().__init__(message)
        self.code = code


class ReviewError(WorkbenchError):
    """A review request that is not allowed or whose inputs changed."""


class OperationBusyError(WorkbenchError):
    """Another process holds the Vault lock."""


class OperationPendingError(WorkbenchError):
    """An earlier multi-file operation did not finish."""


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
