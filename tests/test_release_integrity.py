"""End-to-end checks for release-time substitution using inert helper fixtures."""

import hashlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ("windows-amd64", "macos-amd64", "macos-arm64")


def test_release_pins_exact_three_packed_binaries(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "packaging"))
    from fetch_ipatool import IPATOOL_BUILD, IPATOOL_VERSION
    from pack_ipatool import pack
    from pin_helpers import pin_helpers

    files = [tmp_path / name for name in ("install-macos.sh", "install-windows.ps1")]
    for path in files:
        path.write_bytes((ROOT / path.name).read_bytes())
    before = [p.read_bytes() for p in files]
    digests = {}
    for asset in ASSETS:
        name = f"ipatool-{IPATOOL_VERSION}-{asset}"
        binary = tmp_path / (name + (".exe" if asset.startswith("windows") else ""))
        archive = tmp_path / (name + ".tar.gz")
        binary.write_bytes(b"old version")
        pack(binary, binary.name, 1000, archive)
        if asset == ASSETS[-1]:
            with pytest.raises(SystemExit, match="safety changes"):
                pin_helpers(tmp_path, tmp_path)
            assert before == [p.read_bytes() for p in files]
        binary.write_text(f"{IPATOOL_BUILD} expected-account-sha256 expected-country expected-bundle-id")
        pack(binary, binary.name, 1000, archive)
        digests[asset] = hashlib.sha256(archive.read_bytes()).hexdigest()
    pin_helpers(tmp_path, tmp_path)
    mac, win = [p.read_text(encoding="utf-8-sig") for p in files]
    assert "@@SHA256-" not in mac + win
    for asset, digest in digests.items():
        assert digest in (win if asset.startswith("win") else mac)
    assert "download/v$APPRESTORE_VERSION/" in mac
    assert "download/v$AppRestoreVersion/" in win
    with pytest.raises(SystemExit, match="pin"):
        pin_helpers(tmp_path, tmp_path)


def test_intel_wheel_rejects_wrong_architecture(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "packaging"))
    import intel_crypto

    req = tmp_path / "requirements"
    wheels = req / "wheels"
    wheels.mkdir(parents=True)
    lock = req / "runtime.lock"
    lock.write_bytes((ROOT / "requirements/runtime.lock").read_bytes())
    wheel = wheels / f"cryptography-{intel_crypto.VERSION}-cp311-abi3-macosx_12_0_arm64.whl"
    wheel.write_bytes(b"fixture")
    with pytest.raises(SystemExit, match="Intel"):
        intel_crypto.pin(tmp_path)
    wheel.rename(wheels / wheel.name.replace("arm64", "x86_64"))
    intel_crypto.pin(tmp_path)
    expected = hashlib.sha256(b"fixture").hexdigest()
    assert f"cryptography=={intel_crypto.VERSION} --hash=sha256:{expected} " in lock.read_text()


def test_publication_checks_and_attests_assets_before_draft():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    assert workflow.index("sha256sum -c SHA256SUMS.txt") < workflow.index("actions/attest-build-provenance@")
    assert workflow.index("actions/attest-build-provenance@") < workflow.index('gh release create "$tag"')
    for name in ("release", "gui-build", "cli-build"):
        text = (ROOT / f".github/workflows/{name}.yml").read_text()
        for line in text.splitlines():
            if "pip install" in line and "requirements/" in line:
                assert "--require-hashes" in line and "--no-deps" in line
        assert "pip install -U" not in text
    for job in ("gui-windows", "gui-macos"):
        section = workflow.split(f"  {job}:\n", 1)[1].split("      - name: Build, self-test", 1)[0]
        assert "run: python -m pytest -q\n" in section
