"""Authentication module for TrainingPeaks MCP Server."""

from tp_mcp.auth.encrypted import EncryptedCredentialStore
from tp_mcp.auth.keyring import CredentialResult, is_keyring_available
from tp_mcp.auth.storage import (
    AccountPinError,
    clear_credential,
    clear_pinned_person_id,
    get_credential,
    get_pinned_person_id,
    get_storage_backend,
    pin_person_id,
    store_credential,
)
from tp_mcp.auth.validator import AuthResult, AuthStatus, validate_auth, validate_auth_sync

__all__ = [
    "AccountPinError",
    "AuthResult",
    "AuthStatus",
    "CredentialResult",
    "EncryptedCredentialStore",
    "clear_credential",
    "clear_pinned_person_id",
    "get_credential",
    "get_pinned_person_id",
    "get_storage_backend",
    "is_keyring_available",
    "pin_person_id",
    "store_credential",
    "validate_auth",
    "validate_auth_sync",
]
