"""The per-machine write switch and its command."""

import os

import pytest

from tp_mcp import auth, cli
from tp_mcp.auth import AuthResult, AuthStatus, CredentialResult, encrypted, pin_person_id
from tp_mcp.auth.browser import BrowserCookieResult
from tp_mcp.tools.workout_files import _validate_path
from tp_mcp.write_switch import switch_value, turn_writes_off, turn_writes_on


def writes_enabled():
    return switch_value() is not None


def set_writes(enabled):
    if not enabled:
        return turn_writes_off()
    if auth.get_pinned_person_id() is None:
        pin_person_id(9900001)
    turn_writes_on()


def run(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["tp-mcp", *args])
    return cli.main()


@pytest.fixture(autouse=True)
def _at_a_terminal(monkeypatch):
    monkeypatch.delenv("TP_AUTH_COOKIE", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda prompt: "on")


def test_off_until_turned_on(monkeypatch, capsys):
    assert writes_enabled() is False
    assert run(monkeypatch, "writes") == 0
    assert "OFF" in capsys.readouterr().out
    assert not encrypted.CONFIG_DIR.exists()  # looking at the switch creates nothing

    pin_person_id(9900001)
    assert run(monkeypatch, "writes", "on") == 0
    out = capsys.readouterr().out
    assert "ON" in out and "every athlete" in out and "Restart" in out
    assert writes_enabled() is True

    assert run(monkeypatch, "writes", "off") == 0
    assert "OFF" in capsys.readouterr().out
    assert writes_enabled() is False
    assert run(monkeypatch, "writes", "off") == 0  # off twice is fine


@pytest.mark.parametrize("args", [("writes", "yes"), ("writes", "on", "please"), ("writes", "")])
def test_anything_else_changes_nothing(monkeypatch, capsys, args):
    assert run(monkeypatch, *args) == 1
    assert "Usage" in capsys.readouterr().out
    assert writes_enabled() is False


@pytest.mark.parametrize("contents", [
    b"", b"on\n", b"off\n", b"1", b"\xff", b"on 9900001\n", b"on 9900001 " + b"a" * 32,
    b"on 9900002 " + b"a" * 32 + b"\n", b"ON 9900001 " + b"a" * 32 + b"\n",
])
def test_any_other_content_is_off(contents):
    pin_person_id(9900001)
    (encrypted.CONFIG_DIR / "mcp_writes").write_bytes(contents)
    assert writes_enabled() is False


def test_an_unreadable_switch_is_off():
    pin_person_id(9900001)
    (encrypted.CONFIG_DIR / "mcp_writes").mkdir(parents=True)
    assert writes_enabled() is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_the_switch_file_is_private():
    set_writes(True)
    assert (encrypted.CONFIG_DIR / "mcp_writes").stat().st_mode & 0o777 == 0o600


def test_a_failed_change_is_reported(monkeypatch, capsys):
    pin_person_id(9900001)
    monkeypatch.setattr("tp_mcp.write_switch.os.replace", lambda *args: (_ for _ in ()).throw(OSError("full")))
    assert run(monkeypatch, "writes", "on") == 1
    assert "could not change" in capsys.readouterr().out
    assert writes_enabled() is False


def test_on_needs_a_person_at_a_terminal(monkeypatch, capsys):
    pin_person_id(9900001)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    assert run(monkeypatch, "writes", "on") == 1
    monkeypatch.setattr("builtins.input", lambda prompt: (_ for _ in ()).throw(EOFError()))
    assert run(monkeypatch, "writes", "on") == 1
    monkeypatch.setattr("builtins.input", lambda prompt: pytest.fail("asked without a terminal"))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert run(monkeypatch, "writes", "on") == 1
    assert "yourself in a terminal" in capsys.readouterr().out
    assert writes_enabled() is False
    set_writes(True)
    assert run(monkeypatch, "writes", "off") == 0  # off needs nobody
    assert writes_enabled() is False


def test_on_needs_a_remembered_account(monkeypatch, capsys):
    assert run(monkeypatch, "writes", "on") == 1
    assert "tp-mcp auth" in capsys.readouterr().out
    pin_person_id(9900001)
    (encrypted.CONFIG_DIR / "account_person_id").write_bytes(b"")
    assert run(monkeypatch, "writes", "on") == 1
    assert writes_enabled() is False


def test_an_environment_login_cannot_have_writes(monkeypatch, capsys):
    set_writes(True)
    monkeypatch.setenv("TP_AUTH_COOKIE", "synthetic")
    assert writes_enabled() is False
    assert run(monkeypatch, "writes", "on") == 1
    assert "TP_AUTH_COOKIE" in capsys.readouterr().out


def sign_in(monkeypatch, person_id):
    login = AuthResult(AuthStatus.VALID, athlete_id=1, person_id=person_id)
    monkeypatch.setattr(cli, "is_keyring_available", lambda: False)
    monkeypatch.setattr(cli, "get_credential", lambda: CredentialResult(False, "Absent"))
    monkeypatch.setattr(cli, "extract_tp_cookie", lambda b: BrowserCookieResult(True, cookie="new", browser="chrome"))
    monkeypatch.setattr(cli, "validate_auth_sync", lambda cookie: login)
    monkeypatch.setattr(cli, "store_credential", lambda cookie: CredentialResult(True, "Stored"))
    return run(monkeypatch, "auth", "--from-browser", "chrome")


def test_the_switch_ends_with_the_account(monkeypatch, capsys):
    pin_person_id(9900001)
    set_writes(True)
    assert sign_in(monkeypatch, 9900001) == 0
    assert writes_enabled() is True  # the same account, signed in again
    assert sign_in(monkeypatch, 9900002) == 0
    assert "now OFF" in capsys.readouterr().out
    assert writes_enabled() is False
    assert sign_in(monkeypatch, 9900001) == 0
    assert writes_enabled() is False  # going back does not bring it back


def test_clearing_the_login_turns_writes_off(monkeypatch):
    set_writes(True)
    monkeypatch.setattr(cli, "clear_credential", lambda: CredentialResult(True, "Cleared"))
    assert run(monkeypatch, "auth-clear") == 0
    assert writes_enabled() is False


def test_a_download_cannot_create_the_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    for folder in (".config", ".CONFIG"):
        target = tmp_path / folder / "trainingpeaks-mcp" / "mcp_writes"
        resolved, reason = _validate_path(str(target), mode="download")
        assert resolved is None and reason
