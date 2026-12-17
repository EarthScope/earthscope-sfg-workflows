"""Project-specific exception classes."""


class MetadataRequiredError(RuntimeError):
    """Raised when a service method is called without required session metadata."""
