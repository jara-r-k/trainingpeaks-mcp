"""The per-machine write switch and its command."""

import os

import pytest

from tp_mcp import cli
from tp_mcp.auth import encrypted
from tp_mcp.write_switch import set_writes, writes_enabled


def run(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["tp-mcp", *args])
    return cli.main()


def test_off_until_turned_on(monkeypatch, capsys):
    assert writes_enabled() is False
    assert run(monkeypatch, "writes") == 0
    assert "OFF" in capsys.readouterr().out
    assert not encrypted.CONFIG_DIR.exists()  # looking at the switch creates nothing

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


@pytest.mark.parametrize("contents", [b"", b"on", b"off\n", b"1", b"true\n", b"ON\n", b"\xff"])
def test_any_other_content_is_off(contents):
    encrypted.CONFIG_DIR.mkdir(parents=True)
    (encrypted.CONFIG_DIR / "mcp_writes").write_bytes(contents)
    assert writes_enabled() is False


def test_an_unreadable_switch_is_off():
    (encrypted.CONFIG_DIR / "mcp_writes").mkdir(parents=True)
    assert writes_enabled() is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_the_switch_file_is_private():
    set_writes(True)
    assert (encrypted.CONFIG_DIR / "mcp_writes").stat().st_mode & 0o777 == 0o600


def test_a_failed_change_is_reported(monkeypatch, capsys):
    monkeypatch.setattr("tp_mcp.write_switch.os.replace", lambda *args: (_ for _ in ()).throw(OSError("full")))
    assert run(monkeypatch, "writes", "on") == 1
    assert "could not change" in capsys.readouterr().out
    assert writes_enabled() is False
