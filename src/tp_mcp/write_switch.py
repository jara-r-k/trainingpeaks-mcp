"""The per-machine switch for the MCP write tools. Off unless someone turns it on.

``tp-mcp writes on`` stores it in this machine's config folder, beside the login, with
the account it was turned on for and a random part. A server compares the whole value
with the one it started with, so a switch that was turned off and on again, or turned
on for another account, does not count until that server is restarted.
"""

import os
import re
import secrets

from tp_mcp.auth import AccountPinError, encrypted, get_pinned_person_id, get_storage_backend

_SWITCH_FILE = "mcp_writes"


def switch_value() -> str | None:
    """The stored switch when it is on for the account in use, else None.

    Anything unreadable or unexpected counts as off. So does a login from
    TP_AUTH_COOKIE, because nothing ties it to the account the switch names.
    """
    if get_storage_backend() == "environment":
        return None
    try:
        value = (encrypted.CONFIG_DIR / _SWITCH_FILE).read_text(encoding="ascii")
        account = get_pinned_person_id()
    except (OSError, ValueError, AccountPinError):
        return None
    match = re.fullmatch(r"on ([0-9]+) [0-9a-f]{32}\n", value)
    return value if match and account is not None and int(match[1]) == account else None


def turn_writes_on() -> None:
    """Turn the write tools on for this machine and the remembered account."""
    account = get_pinned_person_id()
    if account is None:
        raise AccountPinError("No account is remembered yet.")
    encrypted._ensure_secure_directory()
    path = encrypted.CONFIG_DIR / _SWITCH_FILE
    temporary = path.with_suffix(".tmp")
    temporary.write_text(f"on {account} {secrets.token_hex(16)}\n", encoding="ascii")
    encrypted._set_file_permissions(temporary)
    os.replace(temporary, path)


def turn_writes_off() -> None:
    """Turn the write tools off for this machine."""
    (encrypted.CONFIG_DIR / _SWITCH_FILE).unlink(missing_ok=True)
