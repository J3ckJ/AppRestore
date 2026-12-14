"""packaging/pack_ipatool.py writes a reproducible ipatool archive."""

from __future__ import annotations

import gzip
import hashlib
import importlib.util
import os
import struct
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MTIME = 1791308622  # commit time of majd/ipatool cde7d00


def _pack_module():
    spec = importlib.util.spec_from_file_location("pack_ipatool", ROOT / "packaging" / "pack_ipatool.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fetch_module():
    spec = importlib.util.spec_from_file_location("fetch_ipatool", ROOT / "packaging" / "fetch_ipatool.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_same_binary_gives_same_archive_regardless_of_file_metadata(tmp_path: Path) -> None:
    pack = _pack_module().pack
    payload = os.urandom(4096) + b"appstore.CountryCodeFromStoreFront"
    first_bin = tmp_path / "a" / "ipatool"
    second_bin = tmp_path / "b" / "other-name"
    for path, stamp, mode in ((first_bin, 1_000_000_000, 0o600), (second_bin, 1_700_000_000, 0o777)):
        path.parent.mkdir()
        path.write_bytes(payload)
        os.utime(path, (stamp, stamp))
        path.chmod(mode)
    first = tmp_path / "one.tar.gz"
    second = tmp_path / "out" / "two.tar.gz"
    pack(first_bin, "ipatool-2.6.0-windows-amd64.exe", MTIME, first)
    pack(second_bin, "ipatool-2.6.0-windows-amd64.exe", MTIME, second)
    assert hashlib.sha256(first.read_bytes()).digest() == hashlib.sha256(second.read_bytes()).digest()

    other_time = tmp_path / "three.tar.gz"
    pack(first_bin, "ipatool-2.6.0-windows-amd64.exe", MTIME + 1, other_time)
    assert other_time.read_bytes() != first.read_bytes()


def test_archive_layout_and_headers_are_fixed(tmp_path: Path) -> None:
    pack = _pack_module().pack
    binary = tmp_path / "ipatool"
    binary.write_bytes(b"\x7fELF fake")
    archive = tmp_path / "ipatool.tar.gz"
    pack(binary, "ipatool-2.6.0-macos-arm64", MTIME, archive)

    head = archive.read_bytes()[:10]
    assert head[:3] == b"\x1f\x8b\x08"
    assert head[3] == 0  # no FNAME/FCOMMENT/FEXTRA: no host file name inside
    assert struct.unpack("<I", head[4:8])[0] == MTIME
    assert head[9] == 0xFF

    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        assert [m.name for m in members] == ["bin/ipatool-2.6.0-macos-arm64"]
        member = members[0]
        assert member.isreg() and member.mode == 0o755
        assert (member.uid, member.gid, member.uname, member.gname) == (0, 0, "", "")
        assert member.mtime == MTIME
        assert not member.pax_headers
        extracted = tar.extractfile(member)
        assert extracted is not None and extracted.read() == b"\x7fELF fake"
    # The tar stream is plain USTAR: exactly header + one data block + 2 zero blocks,
    # padded to tarfile's 10240-byte record.
    assert len(gzip.decompress(archive.read_bytes())) == 10240


def test_locally_built_archive_can_be_installed_into_gui_bundle(tmp_path: Path) -> None:
    binary = tmp_path / "built.exe"
    binary.write_bytes(b"MZ 2.8.1-apprestore.2 expected-account-sha256 expected-country expected-bundle-id\0appstore.CountryCodeFromStoreFront")
    archive = tmp_path / "ipatool.tar.gz"
    _pack_module().pack(binary, "ipatool-2.8.1-windows-amd64.exe", MTIME, archive)
    destination = tmp_path / "AppRestore"
    _fetch_module().install_archive(archive, "windows-amd64", [destination])
    assert (destination / "ipatool.exe").read_bytes() == binary.read_bytes()


def test_build_script_packs_through_python_with_fixed_mtime() -> None:
    script = (ROOT / "packaging" / "build-ipatool.sh").read_text(encoding="utf-8")
    assert "packaging/pack_ipatool.py" in script
    assert "SOURCE_DATE_EPOCH" in script
    assert 'log -1 --format=%ct "$commit"' in script
    assert "tar -C" not in script and "-czf" not in script
    assert "0001-ipatool-auth-info-country.patch:" in script
    assert "0002-ipatool-list-purchases-all.patch:" in script
    # A marker starting with "--" must not be read by grep as an option.
    assert 'grep -a -F -q -e "$marker"' in script


def test_patch_pins_match_files_and_order() -> None:
    import re

    script = (ROOT / "packaging" / "build-ipatool.sh").read_text(encoding="utf-8")
    entries = re.findall(r'"([0-9]{4}-[\w.-]+\.patch):([0-9a-f]{64})"', script)
    assert [name for name, _ in entries] == [
        "0001-ipatool-auth-info-country.patch",
        "0002-ipatool-list-purchases-all.patch",
        "0003-ipatool-keychain-passphrase-env-stdin.patch",
        "0004-ipatool-readonly-download-probe.patch",
        "0005-ipatool-purchase-locker.patch",
        "0006-ipatool-product-post-redirects.patch",
        "0007-ipatool-purchase-evidence.patch",
        "0008-ipatool-unavailable-redownload-update-probe.patch",
        "0009-ipatool-session-and-store-safety.patch",
        "0015-ipatool-dependencies.patch",
    ]
    patches = ROOT / "packaging" / "patches"
    for name, pinned in entries:
        assert hashlib.sha256((patches / name).read_bytes()).hexdigest() == pinned, name
    assert sorted(p.name for p in patches.glob("*.patch")) == [name for name, _ in entries]
    for marker in (
        "appstore.CountryCodeFromStoreFront",
        "--all cannot be combined with --page or --max-results",
        "keychain-passphrase-stdin",
        "store AMD state is not provisioned",
        "Inspect download channels without purchase, asset download or private response data",
        "invalid Apple product redirect",
        "purchase response unconfirmed",
        "update_unpinned",
        "vt=lockerData",
    ):
        assert f'"{marker}"' in script


def test_go_toolchain_pin_matches_ci_workflow() -> None:
    import re

    script = (ROOT / "packaging" / "build-ipatool.sh").read_text(encoding="utf-8")
    workflow = (ROOT / ".github" / "workflows" / "build-ipatool.yml").read_text(encoding="utf-8")
    pinned = re.search(r'IPATOOL_GOTOOLCHAIN:-go([0-9.]+)\}', script)
    assert pinned, "build-ipatool.sh must pin GOTOOLCHAIN"
    assert 'export GOTOOLCHAIN="$go_toolchain"' in script
    versions = set(re.findall(r'go-version:\s*"([0-9.]+)"', workflow))
    assert versions == {pinned.group(1)}


def test_gui_workflows_build_and_bundle_current_patched_ipatool() -> None:
    for name in ("release.yml", "gui-build.yml"):
        workflow = (ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
        assert "packaging/build-ipatool.sh" in workflow, name
        assert "--ipatool-archive" in workflow, name
        assert "go-version: \"1.26.12\"" in workflow, name
    selftest = (ROOT / "apprestore_gui" / "selftest.py").read_text(encoding="utf-8")
    assert "capabilities.patched_build" in selftest
    assert "appstore.CountryCodeFromStoreFront" in selftest
