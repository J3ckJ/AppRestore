"""Offline regressions for login, revoke, profile isolation and diagnostics."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from apprestore_core import cli
from apprestore_core.account_state import (
    LOGIN_NOTICE,
    active_email,
    bindings_path,
    live_dir,
    load_bindings,
    mark_active,
    remember_binding,
    session_lock,
    vault_path,
    vault_root,
)
from apprestore_core.ipatool_api import IpatoolClient, RunResult, scrub_line
from apprestore_core.purchases_cache import CachedPurchase, PurchasesCache
from apprestore_core.service import AppRestoreError, AppRestoreService
from apprestore_core.tools import AppRestoreTools, ToolUnavailable, _public_tool_failure
from apprestore_gui import account_vault
from apprestore_gui.purchases import PurchasesLoader

A = "account-a@example.invalid"
B = "account-b@example.invalid"


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))


def test_active_session_is_checked_before_cli_download(capsys):
    tools = Mock(expected_account="")
    tools.ipatool_authenticated.return_value = True
    service = AppRestoreService(tools=tools)
    for answer in (None, {"email": B}, {"success": True}):
        tools.ipatool_auth_info.return_value = answer
        with pytest.raises(AppRestoreError, match="--email"):
            cli._ensure_auth(service, A, noninteractive=True)
        tools.ipatool_login.assert_not_called()
    tools.ipatool_auth_info.return_value = {"email": A.upper()}
    cli._ensure_auth(service, A, noninteractive=True)
    assert active_email().lower() == tools.expected_account.lower() == A
    assert A not in capsys.readouterr().out.lower()


def test_cli_interactive_login_uses_masked_tool_prompt(monkeypatch, capsys):
    calls = []

    def run(args, **_kw):
        calls.append(args)
        if "login" in args:
            assert LOGIN_NOTICE in capsys.readouterr().err
        return RunResult(0, json.dumps({"success": True, "email": A}), "")

    monkeypatch.setattr("apprestore_core.tools.resolve_tool", lambda name: name)
    tools = AppRestoreTools(runner=SimpleNamespace(run=run))
    tools._ipatool_env = lambda: {}
    tools.ipatool_authenticated = lambda: False
    cli._ensure_auth(AppRestoreService(tools=tools), None)
    assert calls[0] == ["ipatool", "auth", "login"]
    assert A not in str(calls)
    assert active_email() == A


def test_profile_change_stops_queued_download(tmp_path):
    tools = AppRestoreTools(runner=Mock())
    tools.expected_account = A
    mark_active(B)
    with pytest.raises(ToolUnavailable, match="Сессия"):
        tools.download_ipa(tmp_path / "fixture.ipa", store_id="1234")
    tools.runner.run.assert_not_called()


def test_session_lock_is_reentrant_and_excludes_another_process():
    with session_lock(), session_lock(blocking=False):
        script = """
from apprestore_core.account_state import session_lock
try:
    with session_lock(blocking=False):
        raise AssertionError("concurrent access")
except BlockingIOError:
    pass
"""
        subprocess.run([sys.executable, "-B", "-c", script], check=True, timeout=15)


def test_vault_migrates_only_verified_account_and_revoke_is_profile_specific(tmp_path):
    live = live_dir()
    assert live == tmp_path / "state" / "ipatool"
    live.mkdir(parents=True)
    for email in (B, A):
        folder = vault_root() / email
        folder.mkdir(parents=True)
        (folder / "account").write_text("legacy")
        (folder / "cookies").write_text("legacy cookie")
        assert not account_vault.has_session(email)
        (live / "account").write_text("encrypted")
        (live / "cookies").write_text("old plaintext")
        (live / "cookies-v2").write_text("encrypted")
        assert account_vault.save_session(email)
        assert not folder.exists()
        assert "@" not in vault_path(email).name
        assert not (vault_path(email) / "cookies").exists()
        assert (vault_path(email) / "cookies-v2").is_file()
        remember_binding(f"device-{email[8]}", email)
    if os.name != "nt":
        for path in (bindings_path(), vault_root() / "active.txt", vault_path(A) / "account"):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    tools = Mock(expected_account=A)
    tools.ipatool_revoke.side_effect = OSError("synthetic failure")
    with pytest.raises(OSError, match="synthetic"):
        AppRestoreService(tools=tools).sign_out()
    assert not account_vault.has_session(A)
    assert not active_email()
    assert account_vault.has_session(B)
    assert list(load_bindings().values()) == [B]


def test_late_save_cannot_recreate_cache_after_revoke(monkeypatch):
    cache = PurchasesCache()
    paused = threading.Event()
    resume = threading.Event()
    row = CachedPurchase(1, "local.demo", "Example")
    client = SimpleNamespace(iter_purchases=lambda cancel: iter([SimpleNamespace(total=1, items=[row])]))
    loader = PurchasesLoader(cache, lambda: client, lambda view: None)
    loader.set_account(A)
    save = cache.save

    def delayed_save(*args, **kwargs):
        paused.set()
        assert resume.wait(5)
        return save(*args, **kwargs)

    monkeypatch.setattr(cache, "save", delayed_save)
    assert loader.start()
    assert paused.wait(5)
    try:
        loader.forget()
    finally:
        resume.set()
        loader.join(5)
    assert not cache.path.exists()
    assert not loader.view.rows


def test_partial_refresh_preserves_cache_and_old_hidden_history_is_ignored():
    cache = PurchasesCache()
    key = cache.account_key(A)
    cache.path.write_text(json.dumps({"version": 1, "account": key, "items": []}))
    assert cache.load(key) is None and not cache.path.exists()
    cache.save(key, [CachedPurchase(1, "local.first", "First")])
    previous = cache.path.read_bytes()
    raw = {"level": "info", "success": True, "complete": False, "apps": [], "totalCount": 1}
    client = IpatoolClient("fake", runner=lambda *_args: RunResult(0, json.dumps(raw), ""))
    loader = PurchasesLoader(cache, lambda: client, lambda view: None)
    loader.set_account(A)
    assert loader.start()
    loader.join(5)
    assert cache.path.read_bytes() == previous
    assert "неполный" in loader.view.note and loader.view.rows


@pytest.mark.parametrize("line", [
    "Authorization: Bearer MARKER", 'directoryServicesIdentifier="MARKER"',
    "Cookie: custom=1; session=MARKER", "https://name:MARKER@proxy.invalid/sensitive",
    "https://example.invalid/path?query=MARKER", "X-Apple-Session-Token: MARKER",
])
def test_diagnostics_remove_private_values(line):
    assert "MARKER" not in scrub_line(line)
    assert "MARKER" not in _public_tool_failure(line)


def test_doctor_omits_proxy_credentials_in_all_formats(monkeypatch, capsys):
    monkeypatch.setenv("HTTPS_PROXY", "http://user:MARKER@proxy.invalid/private")
    tools = AppRestoreTools()
    tools.doctor = lambda: [tools._ipatool_proxy_check()]
    for mode in (False, True):
        cli._command_doctor(SimpleNamespace(tools=tools), mode)
        output = capsys.readouterr().out
        assert "HTTPS_PROXY" in output
        assert "MARKER" not in output and "proxy.invalid" not in output


@pytest.mark.parametrize("state", ["in", "locked"])
def test_explicit_login_never_substitutes_a_previous_session(monkeypatch, state):
    pytest.importorskip("PySide6")
    from apprestore_gui import auth_pty

    login = Mock(return_value=auth_pty.AuthResult(True, "ok"))
    unlock = Mock()
    monkeypatch.setattr(auth_pty, "probe_keychain", lambda: state)
    monkeypatch.setattr(auth_pty, "_drive_windows_login", login)
    monkeypatch.setattr(auth_pty, "_drive_windows_unlock", unlock)
    job = auth_pty.AppleLogin(A, "synthetic-pw", "123456", "synthetic-key")
    job.run()
    login.assert_called_once()
    unlock.assert_not_called()
    assert active_email() == A
    assert not (job._password or job._code or job._passphrase or job._email)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX fake binary")
def test_passphrase_does_not_mutate_authenticated_identity(tmp_path):
    pytest.importorskip("PySide6")
    from apprestore_gui.auth_pty import run_stdin_command

    result = run_stdin_command(
        [sys.executable, "-c",
         "import sys, json; sys.stdin.readline(); print(json.dumps({'email':'name@example.invalid'}))",
         "--format", "json"],
        passphrase="name", timeout=5, env=None,
    )
    assert json.loads(result.stdout) == {"email": "name@example.invalid"}


def test_missing_marker_uses_live_auth_info_to_remove_only_matching_backup():
    live = live_dir()
    live.mkdir(parents=True)
    for email in (B, A):
        (live / "account").write_text(f"session-{email}")
        assert account_vault.save_session(email)
    (vault_root() / "active.txt").unlink()
    tools = Mock(expected_account="")
    tools.ipatool_auth_info.return_value = {"email": A}
    AppRestoreService(tools=tools).sign_out()
    tools.ipatool_auth_info.assert_called_once()
    tools.ipatool_revoke.assert_called_once()
    assert account_vault.has_session(B)
    assert not account_vault.has_session(A)
