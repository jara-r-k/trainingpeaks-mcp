"""TOOL-01: tp_auth_status - Check authentication status."""

import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any

from tp_mcp.auth import AuthStatus, get_credential, get_storage_backend, validate_auth


@lru_cache(maxsize=1)
def _read_git_sha() -> str | None:
    try:
        root = Path(__file__).resolve().parents[3]
        if not (root / ".git").exists():
            return None

        if 'name = "tp-mcp"' not in (root / "pyproject.toml").read_text(encoding="utf-8").splitlines():
            return None

        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        creationflags = 0
        if sys.platform == "win32":
            creationflags = subprocess.CREATE_NO_WINDOW

        def rev_parse(argument: str) -> str:
            # A shim's child can keep a stdout pipe open after the shim is killed on Windows.
            with TemporaryFile() as stdout:
                subprocess.run(
                    ["git", "-C", str(root), "rev-parse", argument],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=stdout,
                    stderr=subprocess.DEVNULL,
                    timeout=1,
                    check=True,
                    creationflags=creationflags,
                )
                stdout.seek(0)
                return os.fsdecode(stdout.read()).rstrip("\r\n")

        top_level = rev_parse("--show-toplevel")
        if not top_level or Path(top_level).resolve() != root:
            return None
        sha = rev_parse("HEAD")
        return sha if re.fullmatch(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})", sha) else None
    except Exception:
        return None


_SERVER_STARTED_AT = datetime.now(timezone.utc).isoformat()


async def tp_auth_status() -> dict[str, Any]:
    """Check TrainingPeaks authentication status.

    Returns:
        Dict with auth status, athlete_id if valid, any action needed, and server identity.
    """
    server_identity = {
        "server_started_at": _SERVER_STARTED_AT,
        "server_git_sha": _read_git_sha(),
    }
    cred = get_credential()

    if not cred.success or not cred.cookie:
        return {
            **server_identity,
            "valid": False,
            "athlete_id": None,
            "message": "No credential stored",
            "action_needed": "Run 'tp-mcp auth' to authenticate",
        }

    result = await validate_auth(cred.cookie)

    if result.is_valid:
        return {
            **server_identity,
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
        **server_identity,
        "valid": False,
        "athlete_id": None,
        "message": result.message,
        "action_needed": action_map.get(result.status, "Run 'tp-mcp auth' to authenticate"),
    }
