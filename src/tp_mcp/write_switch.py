"""The per-machine switch for the MCP write tools. Off unless someone turns it on.

``tp-mcp writes on`` stores it in this machine's config folder, beside the login.
Anything but the exact stored value, an unreadable file included, counts as off.
"""

import os

from tp_mcp.auth import encrypted

_SWITCH_FILE = "mcp_writes"
_ON = b"on\n"


def writes_enabled() -> bool:
    """Whether write tools are switched on for this machine."""
    try:
        return (encrypted.CONFIG_DIR / _SWITCH_FILE).read_bytes() == _ON
    except OSError:
        return False


def set_writes(enabled: bool) -> None:
    """Turn the write tools on or off for this machine."""
    path = encrypted.CONFIG_DIR / _SWITCH_FILE
    if not enabled:
        path.unlink(missing_ok=True)
        return
    encrypted._ensure_secure_directory()
    temporary = path.with_suffix(".tmp")
    temporary.write_bytes(_ON)
    encrypted._set_file_permissions(temporary)
    os.replace(temporary, path)
