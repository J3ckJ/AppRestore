"""Exercise only the data selection functions against isolated fixtures.

Never run the uninstall entry point, invoke ipatool or edit the real PATH.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "uninstall-windows.ps1"
SHELL = shutil.which("pwsh") or shutil.which("powershell")


def _probe(tmp_path, *commands):
    if not SHELL:
        pytest.skip("PowerShell required for data cleanup tests")
    script = SCRIPT.read_text(encoding="utf-8-sig")
    start = script.index("function Assert-PlainDirectoryTree")
    end = script.index("# End of data cleanup functions.")
    probe = tmp_path / "probe.ps1"
    probe.write_text(
        "Set-StrictMode -Version Latest\n$ErrorActionPreference='Stop'\n"
        + script[start:end]
        + "\n$Root = Join-Path $PSScriptRoot 'data'\n"
        + "\n".join(commands), encoding="utf-8-sig",
    )
    return subprocess.run(
        [SHELL, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(probe)],
        cwd=tmp_path, capture_output=True, timeout=30,
    )


def _files(root, paths):
    for path in paths:
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fixture")


@pytest.mark.parametrize("group,selected", [
    ("AppData", ["keychains/active.txt", "keychains/user@example.test/account", "keychains/user@example.test/cookies",
                 "keychains/" + "a"*64 + "/email.txt", "keychains/" + "b"*64 + "/cookies-v2",
                 "purchases/purchases-cache.json", "purchases/salt", "licenses_acquired.jsonl", "device-accounts.json"]),
    ("Cache", ["known-apps.json", "ipa-index.sqlite3-wal", "artwork/index-v2.json", "artwork/round-" + "a"*16 + ".png",
               ".known-apps.json.a1b2c3d4.tmp", "artwork/.art-a1b2c3d4"]),
    ("SharedSession", ["account", "cookies", "cookies-v2", "kbsync-v1"]),
    ("SharedTransaction", ["previous/account", "new/cookies-v2"]),
    ("SharedRuntime", ["unicorn/2.1.4/" + "c"*64 + "/libunicorn.dll", "sap/apple-assets-macos-27-26A434-arm64-v5/commerce"]),
    ("IpaLibrary", ["Personal.ipa", ".apprestore-download-123abcde/attempt-1-" + "a"*32 + "/download.ipa"]),
])
def test_cleanup_groups_and_dry_run(tmp_path, group, selected):
    root = tmp_path / "data"
    keep = ["unrelated.txt", "nested/private.ipa", "unrelated/account", "keychains/other/account"]
    if group != "IpaLibrary":
        keep.append("Personal.ipa")
    _files(root, keep + selected)
    invoke = f"Remove-AppRestoreData -Path $Root -Group {group}"
    result = _probe(tmp_path, invoke + " -WhatIf")
    assert result.returncode == 0, result.stderr
    assert all((root / path).exists() for path in keep + selected)
    result = _probe(tmp_path, invoke + " -Confirm:$false")
    assert result.returncode == 0, result.stderr
    assert all(not (root / path).exists() for path in selected)
    assert all((root / path).read_bytes() == b"fixture" for path in keep)
    assert not (root / "keychains/user@example.test").exists()


def test_cleanup_rejects_redirected_directory(tmp_path):
    outside = tmp_path / "outside"
    _files(outside, ["account"])
    try:
        (tmp_path / "data").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory links unavailable")
    result = _probe(tmp_path, "Remove-AppRestoreData -Path $Root -Group SharedSession -Confirm:$false")
    assert result.returncode != 0
    assert (outside / "account").read_bytes() == b"fixture"


def test_shared_session_and_ipa_purges_require_separate_switches():
    text = SCRIPT.read_text(encoding="utf-8-sig")
    assert "if ($PurgeIpaToolData)" in text
    assert "if ($PurgeIpas)" in text
    assert "& $IpaTool" not in text
    assert "Remove-Item -LiteralPath $UserDataTarget -Recurse" not in text
