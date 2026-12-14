"""TOOL-01: tp_auth_status - Check authentication status."""

import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tp_mcp.auth import AuthStatus, get_credential, get_storage_backend, validate_auth


def _read_git_sha() -> str | None:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=Path(__file__).parent,
            stderr=subprocess.DEVNULL,
            timeout=1,
        ).decode("ascii").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


_SERVER_IDENTITY = {
    "server_started_at": datetime.now(timezone.utc).isoformat(),
    "server_git_sha": _read_git_sha(),
}


async def tp_auth_status() -> dict[str, Any]:
    """Check TrainingPeaks authentication status.

    Returns:
        Dict with auth status, athlete_id if valid, any action needed, and server identity.
    """
    cred = get_credential()

    if not cred.success or not cred.cookie:
        return {
            **_SERVER_IDENTITY,
            "valid": False,
            "athlete_id": None,
            "message": "No credential stored",
            "action_needed": "Run 'tp-mcp auth' to authenticate",
        }

    result = await validate_auth(cred.cookie)

    if result.is_valid:
        return {
            **_SERVER_IDENTITY,
            "valid": True,
            "athlete_id": result.athlete_id,
            "email": result.email,
            "storage": get_storage_backend(),
            "message": "Authentication valid",
            "action_needed": None,
        }

    action_map = {
        AuthStatus.EXPIRED: "Session expired. Run 'tp-mcp auth' to re-authenticate.",
        AuthStatus.INVALID: "Invalid credentials. Run 'tp-mcp auth' to re-authenticate.",
        AuthStatus.NETWORK_ERROR: "Network error. Check connection and retry.",
    }

    return {
        **_SERVER_IDENTITY,
        "valid": False,
        "athlete_id": None,
        "message": result.message,
        "action_needed": action_map.get(result.status, "Run 'tp-mcp auth' to authenticate"),
    }
