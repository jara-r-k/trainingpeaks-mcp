"""Tests for tp_auth_status tool."""

import os
import re
import subprocess
from datetime import datetime, timedelta
from importlib import reload
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.auth.keyring import CredentialResult
from tp_mcp.auth.validator import AuthResult, AuthStatus
from tp_mcp.tools import auth_status
from tp_mcp.tools.auth_status import tp_auth_status


def _assert_server_identity(result):
    sha = result["server_git_sha"]
    assert sha is None or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", sha)
    assert datetime.fromisoformat(result["server_started_at"]).utcoffset() == timedelta(0)


def _run_git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        env={k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=5,
    ).stdout.decode("ascii").strip()


@pytest.mark.parametrize("fake_git_marker", [False, True])
def test_site_packages_inside_another_checkout_has_no_sha(tmp_path, monkeypatch, fake_git_marker):
    _run_git(tmp_path, "init", "--quiet", "--template=")
    # A detached HEAD is enough for rev-parse to report a SHA without a commit.
    (tmp_path / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="ascii")
    installed_file = tmp_path / "venv" / "site-packages" / "tp_mcp" / "tools" / "auth_status.py"
    installed_file.parent.mkdir(parents=True)
    if fake_git_marker:
        (installed_file.parents[3] / ".git").mkdir()
        (installed_file.parents[3] / "pyproject.toml").write_text('name = "tp-mcp"\n', encoding="utf-8")
    assert _run_git(installed_file.parent, "rev-parse", "HEAD") == "a" * 40
    monkeypatch.setattr(auth_status, "__file__", str(installed_file))
    assert auth_status._read_git_sha.__wrapped__() is None


@pytest.mark.parametrize("project", [None, 'name = "other"'])
def test_target_install_in_unrelated_repo_has_no_sha(tmp_path, monkeypatch, project):
    _run_git(tmp_path, "init", "--quiet", "--template=")
    (tmp_path / ".git" / "HEAD").write_text("a" * 40 + "\n", encoding="ascii")
    if project:
        (tmp_path / "pyproject.toml").write_text(project, encoding="utf-8")
    installed_file = tmp_path / "x" / "tp_mcp" / "tools" / "auth_status.py"
    installed_file.parent.mkdir(parents=True)
    monkeypatch.setattr(auth_status, "__file__", str(installed_file))
    assert auth_status._read_git_sha.__wrapped__() is None


def test_checkout_sha_ignores_git_environment(tmp_path, monkeypatch):
    root = Path(auth_status.__file__).resolve().parents[3]
    assert Path(_run_git(root, "rev-parse", "--show-toplevel")).resolve() == root
    expected = _run_git(root, "rev-parse", "HEAD")
    assert re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", expected)
    assert auth_status._read_git_sha.__wrapped__() == expected
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "nonexistent"))
    assert auth_status._read_git_sha.__wrapped__() == expected


def test_import_does_not_run_git():
    with patch.object(subprocess, "run") as run, patch.object(subprocess, "check_output") as check_output:
        reload(auth_status)
    run.assert_not_called()
    check_output.assert_not_called()


@pytest.mark.parametrize("git_sha", ["a" * 40, "b" * 64, None])
async def test_auth_status_reads_git_once(git_sha):
    reload(auth_status)
    cred = CredentialResult(success=False, message="No credential")
    root = Path(auth_status.__file__).resolve().parents[3]

    def run_git(args, *, stdout, timeout, **kwargs):
        if git_sha is None:
            raise subprocess.TimeoutExpired(args, timeout)
        stdout.write(os.fsencode(root) if args[-1] == "--show-toplevel" else git_sha.encode("ascii"))

    with (
        patch.object(subprocess, "run", side_effect=run_git) as run,
        patch.object(auth_status, "get_credential", return_value=cred),
    ):
        try:
            first = await auth_status.tp_auth_status()
            calls = run.call_count
            second = await auth_status.tp_auth_status()
            assert first["server_git_sha"] == second["server_git_sha"] == git_sha
            assert first["server_started_at"] == second["server_started_at"]
            assert run.call_count == calls == (1 if git_sha is None else 2)
        finally:
            auth_status._read_git_sha.cache_clear()


class TestTpAuthStatus:
    """Tests for tp_auth_status tool."""

    @pytest.mark.asyncio
    async def test_valid_auth(self):
        """Test auth status with valid authentication."""
        mock_cred = CredentialResult(success=True, message="OK", cookie="test_cookie")
        mock_result = AuthResult(
            status=AuthStatus.VALID,
            athlete_id=9900001,
            email="test@example.com",
        )

        with patch("tp_mcp.tools.auth_status.get_credential", return_value=mock_cred):
            with patch(
                "tp_mcp.tools.auth_status.validate_auth",
                new_callable=AsyncMock,
                return_value=mock_result,
            ):
                with patch(
                    "tp_mcp.tools.auth_status.get_storage_backend",
                    return_value="keyring",
                ):
                    result = await tp_auth_status()

        assert result["valid"] is True
        assert result["athlete_id"] == 9900001
        assert result["email"] == "test@example.com"
        assert result["action_needed"] is None
        _assert_server_identity(result)

    @pytest.mark.asyncio
    async def test_no_credential(self):
        """Test auth status with no stored credential."""
        mock_cred = CredentialResult(success=False, message="No credential")

        with patch("tp_mcp.tools.auth_status.get_credential", return_value=mock_cred):
            result = await tp_auth_status()

        assert result["valid"] is False
        assert result["athlete_id"] is None
        assert "tp-mcp auth" in result["action_needed"]
        _assert_server_identity(result)

    @pytest.mark.asyncio
    async def test_expired_auth(self):
        """Test auth status with expired authentication."""
        mock_cred = CredentialResult(success=True, message="OK", cookie="test_cookie")
        mock_result = AuthResult(
            status=AuthStatus.EXPIRED,
            message="Session expired",
        )

        with patch("tp_mcp.tools.auth_status.get_credential", return_value=mock_cred):
            with patch(
                "tp_mcp.tools.auth_status.validate_auth",
                new_callable=AsyncMock,
                return_value=mock_result,
            ):
                result = await tp_auth_status()

        assert result["valid"] is False
        assert "expired" in result["action_needed"].lower()
        _assert_server_identity(result)
