class WorkbenchError(Exception):
    """A user-correctable workspace error."""


class VaultAccessError(WorkbenchError):
    """A denied path, binding or source reference."""


class RemotePolicyError(VaultAccessError):
    """A denied or unconfirmed remote LLM call."""
