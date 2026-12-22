"""Security tests for tp_refresh_auth tool.

These tests verify that cookie values can NEVER leak into tool output.
"""

import os
from unittest.mock import patch

import pytest

from tp_mcp import auth, cli
from tp_mcp.auth import AuthResult, AuthStatus, CredentialResult, encrypted, storage
from tp_mcp.auth.browser import BrowserCookieResult
from tp_mcp.tools import refresh_auth
from tp_mcp.tools.refresh_auth import _sanitize_result


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(encrypted, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(encrypted, "CREDENTIALS_FILE", tmp_path / "credentials.enc")
    return tmp_path


COACH = 9900001
OTHER = 9900002
PIN = "account_person_id"


@pytest.fixture(autouse=True)
def _no_environment_login(monkeypatch):
    monkeypatch.delenv("TP_AUTH_COOKIE", raising=False)


def valid(person_id, athlete_id=1):
    return AuthResult(AuthStatus.VALID, athlete_id=athlete_id, person_id=person_id)


async def refresh(browser_login, stored_login=None, stored=True):
    """Refresh from a browser logged in as ``browser_login``; return (result, store mock, validate mock)."""
    extracted = BrowserCookieResult(success=True, cookie="synthetic_new_cookie", browser="chrome")
    current = (
        CredentialResult(success=True, message="Stored", cookie="synthetic_old_cookie")
        if stored_login is not None
        else CredentialResult(success=False, message="No credential")
    )
    logins = {"synthetic_new_cookie": browser_login, "synthetic_old_cookie": stored_login}

    async def validate(cookie):
        return logins[cookie]

    with (
        patch.object(refresh_auth, "extract_tp_cookie", return_value=extracted),
        patch.object(refresh_auth, "get_credential", return_value=current),
        patch.object(refresh_auth, "validate_auth", side_effect=validate) as validated,
        patch.object(refresh_auth, "store_credential", return_value=CredentialResult(stored, "Store")) as store,
    ):
        return await refresh_auth.tp_refresh_auth(), store, validated


@pytest.mark.parametrize(
    ("pin", "stored_login", "expected_success"),
    [
        pytest.param(None, valid(COACH), True, id="same-account"),
        pytest.param(None, valid(OTHER), False, id="different-account"),
        pytest.param(None, AuthResult(AuthStatus.NETWORK_ERROR), False, id="network-error"),
        pytest.param(None, valid(None), False, id="unknown-stored-account"),
        pytest.param(None, AuthResult(AuthStatus.EXPIRED), True, id="expired"),
        pytest.param(None, AuthResult(AuthStatus.INVALID), True, id="invalid"),
        pytest.param(None, None, True, id="absent"),
        pytest.param(COACH, AuthResult(AuthStatus.EXPIRED), True, id="same-pin"),
        pytest.param(OTHER, AuthResult(AuthStatus.EXPIRED), False, id="different-pin"),
    ],
)
async def test_refresh_checks_stored_account(config_dir, pin, stored_login, expected_success):
    if pin is not None:
        auth.pin_person_id(pin)
    result, store, validated = await refresh(valid(COACH, athlete_id=77), stored_login)

    assert result["success"] is expected_success
    assert validated.await_count == (2 if pin is None and stored_login is not None else 1)
    if expected_success:
        assert result["athlete_id"] == 77
        assert result["action_needed"] is None
        store.assert_called_once_with("synthetic_new_cookie")
    else:
        if stored_login.person_id is None and pin is None:
            assert "could not confirm" in result["message"].lower()
        else:
            assert "different TrainingPeaks account" in result["message"]
        assert "tp-mcp auth" in result["message"]
        store.assert_not_called()
    assert auth.get_pinned_person_id() == (COACH if expected_success else pin)


async def test_an_athlete_on_the_coachs_roster_is_a_different_account(config_dir):
    # A coach with no athlete entry of their own reports a roster athlete's id, so the
    # athlete ids match here although the logins differ.
    auth.pin_person_id(COACH)
    result, store, _ = await refresh(valid(OTHER, athlete_id=77), AuthResult(AuthStatus.EXPIRED))
    assert result["success"] is False and "different TrainingPeaks account" in result["message"]
    store.assert_not_called()
    # And the coach's own refresh passes even when the roster order, so the athlete id, changed.
    result, _, _ = await refresh(valid(COACH, athlete_id=88), AuthResult(AuthStatus.EXPIRED))
    assert result["success"] is True


async def test_refresh_refuses_a_browser_login_it_cannot_identify(config_dir):
    result, store, _ = await refresh(valid(None))
    assert result["success"] is False and "could not confirm" in result["message"].lower()
    store.assert_not_called()


@pytest.mark.parametrize("contents", [b"", b"invalid", b"9900001\n9900002", b"\xff"])
async def test_a_damaged_pin_stops_a_refresh(config_dir, contents):
    (config_dir / PIN).write_bytes(contents)
    with pytest.raises(auth.AccountPinError):
        auth.get_pinned_person_id()
    result, store, _ = await refresh(valid(OTHER), AuthResult(AuthStatus.EXPIRED))
    assert result["success"] is False and "tp-mcp auth" in result["message"]
    store.assert_not_called()
    assert (config_dir / PIN).read_bytes() == contents


async def test_a_failed_store_remembers_nothing(config_dir):
    result, _, _ = await refresh(valid(COACH), stored=False)
    assert result["success"] is False
    assert auth.get_pinned_person_id() is None


async def test_a_failed_pin_write_is_reported_not_raised(config_dir):
    with patch.object(refresh_auth, "pin_person_id", side_effect=PermissionError):
        result, _, _ = await refresh(valid(COACH))
    assert result["success"] is True and "tp-mcp auth" in result["action_needed"]


async def test_refresh_refuses_when_the_environment_sets_the_login(config_dir, monkeypatch):
    monkeypatch.setenv("TP_AUTH_COOKIE", "synthetic")
    result, store, _ = await refresh(valid(COACH))
    assert result["success"] is False and "TP_AUTH_COOKIE" in result["message"]
    store.assert_not_called()


def test_pin_replaces_the_file_whole(config_dir, monkeypatch):
    auth.pin_person_id(COACH)
    monkeypatch.setattr(storage.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("interrupted")))
    with pytest.raises(OSError):
        auth.pin_person_id(OTHER)
    assert auth.get_pinned_person_id() == COACH


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_pin_file_is_private(config_dir):
    auth.pin_person_id(COACH)
    assert (config_dir / PIN).stat().st_mode & 0o777 == 0o600


def run_cli_auth(login, existing=None, answer=None, stored=True):
    """Run ``tp-mcp auth``: from a browser, or answering the re-authenticate question."""
    current = CredentialResult(existing is not None, "Existing", cookie="old" if existing else None)
    with (
        patch.object(cli, "is_keyring_available", return_value=False),
        patch.object(cli, "get_credential", return_value=current),
        patch.object(cli, "extract_tp_cookie", return_value=BrowserCookieResult(True, cookie="new", browser="chrome")),
        patch.object(cli, "validate_auth_sync", side_effect=lambda cookie: existing if cookie == "old" else login),
        patch.object(cli, "store_credential", return_value=CredentialResult(stored, "Store")) as store,
        patch("builtins.input", return_value=answer),
    ):
        return cli.cmd_auth(from_browser=None if answer is not None else "chrome"), store


def test_cli_auth_switches_pin(config_dir):
    auth.pin_person_id(OTHER)
    code, _ = run_cli_auth(valid(COACH))
    assert code == 0
    assert auth.get_pinned_person_id() == COACH


def test_cli_auth_repairs_a_damaged_pin(config_dir):
    (config_dir / PIN).write_bytes(b"")
    code, _ = run_cli_auth(valid(COACH))
    assert code == 0 and auth.get_pinned_person_id() == COACH


def test_cli_auth_remembers_the_account_when_the_login_is_kept(config_dir):
    # The upgrade step: the stored login still works and the answer is the default, no.
    code, store = run_cli_auth(None, existing=valid(COACH), answer="")
    assert code == 0
    store.assert_not_called()
    assert auth.get_pinned_person_id() == COACH


def test_cli_auth_keeping_an_environment_login_remembers_nothing(config_dir, monkeypatch):
    monkeypatch.setenv("TP_AUTH_COOKIE", "old")
    code, _ = run_cli_auth(None, existing=valid(COACH), answer="")
    assert code == 0 and auth.get_pinned_person_id() is None


def test_cli_auth_refuses_a_login_it_cannot_identify(config_dir):
    auth.pin_person_id(OTHER)
    code, store = run_cli_auth(valid(None))
    assert code == 1
    store.assert_not_called()
    assert auth.get_pinned_person_id() == OTHER
    code, _ = run_cli_auth(None, existing=valid(None), answer="")
    assert code == 1


def test_cli_auth_never_leaves_the_new_login_beside_the_old_account(config_dir, capsys):
    auth.pin_person_id(OTHER)
    with patch.object(cli, "pin_person_id", side_effect=PermissionError):
        code, store = run_cli_auth(valid(COACH))
    assert code == 1
    store.assert_called_once()
    assert "could not be remembered" in capsys.readouterr().out
    assert auth.get_pinned_person_id() is None  # never OTHER, which a refresh would switch back to


def test_clear_removes_pin(config_dir):
    auth.pin_person_id(COACH)
    with (
        patch.object(storage, "is_keyring_available", return_value=False),
        patch.object(storage, "clear_credential_encrypted", return_value=CredentialResult(True, "Cleared")),
    ):
        assert auth.clear_credential().success
    assert auth.get_pinned_person_id() is None


class TestSanitizeResult:
    """Test the result sanitization function."""

    def test_redacts_cookie_key(self):
        """Cookie values must never appear in output — key kept, value replaced."""
        result = {
            "success": True,
            "cookie": "SENSITIVE_VALUE_12345",
            "message": "OK",
        }
        sanitized = _sanitize_result(result)
        assert sanitized["cookie"] == "<redacted>"
        assert "SENSITIVE_VALUE" not in str(sanitized)

    def test_redacts_auth_token_key(self):
        """Auth-related keys must have their values replaced."""
        result = {
            "success": True,
            "auth_token": "secret123",
            "token": "secret456",
            "message": "OK",
        }
        sanitized = _sanitize_result(result)
        assert sanitized["auth_token"] == "<redacted>"
        assert sanitized["token"] == "<redacted>"
        # Original values must not appear.
        assert "secret123" not in str(sanitized)
        assert "secret456" not in str(sanitized)

    def test_redacts_credential_key(self):
        """Credential keys must have their values replaced."""
        result = {
            "success": True,
            "credential": "mycred",
            "user_credential": "othercred",
            "message": "OK",
        }
        sanitized = _sanitize_result(result)
        assert sanitized["credential"] == "<redacted>"
        # user_credential contains "credential" as a substring but the sanitiser
        # matches exact keys (case-folded) — user_credential is not in the key list
        # so its value is preserved.
        assert sanitized["user_credential"] == "othercred"

    def test_preserves_safe_keys(self):
        """Safe keys should be preserved."""
        result = {
            "success": True,
            "message": "Authentication refreshed",
            "athlete_id": 12345,
            "email": "test@example.com",
            "browser": "chrome",
        }
        sanitized = _sanitize_result(result)
        assert sanitized == result

    def test_case_insensitive_filtering(self):
        """Filtering should be case-insensitive — values replaced, keys kept."""
        result = {
            "success": True,
            "COOKIE": "value1",
            "Cookie": "value2",
            "AUTH_TOKEN": "value3",
            "message": "OK",
        }
        sanitized = _sanitize_result(result)
        assert sanitized["COOKIE"] == "<redacted>"
        assert sanitized["Cookie"] == "<redacted>"
        # AUTH_TOKEN folds to "auth_token" which is in _SENSITIVE_KEYS.
        assert sanitized["AUTH_TOKEN"] == "<redacted>"


class TestCredentialResultRepr:
    """Test that CredentialResult doesn't leak cookies in repr."""

    def test_repr_hides_cookie(self):
        """Cookie value must not appear in repr."""
        from tp_mcp.auth.keyring import CredentialResult

        result = CredentialResult(
            success=True,
            message="Credential retrieved",
            cookie="SUPER_SECRET_VALUE_67890",
        )
        repr_str = repr(result)
        assert "SUPER_SECRET" not in repr_str
        assert "67890" not in repr_str
        assert "cookie=<present>" in repr_str

    def test_repr_shows_none_for_missing_cookie(self):
        from tp_mcp.auth.keyring import CredentialResult

        result = CredentialResult(success=False, message="No cred")
        repr_str = repr(result)
        assert "cookie=<None>" in repr_str


class TestBrowserCookieResultRepr:
    """Test that BrowserCookieResult doesn't leak cookies in repr."""

    def test_repr_hides_cookie_value(self):
        """Cookie value must not appear in repr."""
        from tp_mcp.auth.browser import BrowserCookieResult

        result = BrowserCookieResult(
            success=True,
            cookie="SUPER_SECRET_COOKIE_VALUE_12345",
            browser="chrome",
            message="Found cookie",
        )
        repr_str = repr(result)
        assert "SUPER_SECRET" not in repr_str
        assert "12345" not in repr_str
        assert "cookie=<present>" in repr_str

    def test_repr_shows_none_for_missing_cookie(self):
        """Repr should indicate when cookie is None."""
        from tp_mcp.auth.browser import BrowserCookieResult

        result = BrowserCookieResult(success=False, message="Not found")
        repr_str = repr(result)
        assert "cookie=<None>" in repr_str
