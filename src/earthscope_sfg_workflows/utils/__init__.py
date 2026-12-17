"""Internal utilities (custom exceptions, model_update)."""

from .custom_warnings_exceptions import MetadataRequiredError
from .model_update import deep_merge_dicts, validate_and_merge_config, validate_keys_recursively

__all__ = [
    "MetadataRequiredError",
    "deep_merge_dicts",
    "validate_and_merge_config",
    "validate_keys_recursively",
]
