"""Security tests for tp_refresh_auth tool.

These tests verify that cookie values can NEVER leak into tool output.
"""

from unittest.mock import call, patch

import pytest

from tp_mcp.auth import AuthResult, AuthStatus, CredentialResult
from tp_mcp.auth.browser import BrowserCookieResult
from tp_mcp.tools import refresh_auth
from tp_mcp.tools.refresh_auth import _sanitize_result


@pytest.mark.parametrize(
    ("stored_validation", "expected_success"),
    [
        pytest.param(AuthResult(AuthStatus.VALID, athlete_id=9900001), True, id="same-account"),
        pytest.param(AuthResult(AuthStatus.VALID, athlete_id=9900002), False, id="different-account"),
        pytest.param(AuthResult(AuthStatus.EXPIRED), True, id="expired"),
        pytest.param(None, True, id="absent"),
    ],
)
async def test_refresh_checks_stored_account(stored_validation, expected_success):
    extracted = BrowserCookieResult(success=True, cookie="synthetic_new_cookie", browser="chrome")
    stored = (
        CredentialResult(success=True, message="Stored", cookie="synthetic_old_cookie")
        if stored_validation is not None
        else CredentialResult(success=False, message="No credential")
    )
    validations = [AuthResult(AuthStatus.VALID, athlete_id=9900001)]
    expected_calls = [call(extracted.cookie)]
    if stored_validation is not None:
        validations.append(stored_validation)
        expected_calls.append(call(stored.cookie))

    with (
        patch.object(refresh_auth, "extract_tp_cookie", return_value=extracted),
        patch.object(refresh_auth, "get_credential", return_value=stored),
        patch.object(refresh_auth, "validate_auth", side_effect=validations) as validate,
        patch.object(refresh_auth, "store_credential", return_value=CredentialResult(True, "Stored")) as store,
    ):
        result = await refresh_auth.tp_refresh_auth()

    assert result["success"] is expected_success
    assert validate.await_args_list == expected_calls
    if expected_success:
        assert result["athlete_id"] == 9900001
        store.assert_called_once_with(extracted.cookie)
    else:
        assert "different TrainingPeaks account" in result["message"]
        assert "tp-mcp auth" in result["message"]
        store.assert_not_called()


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
