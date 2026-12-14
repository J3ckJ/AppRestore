from __future__ import annotations

import hashlib
import io
import json
import stat
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest

from apprestore_gui import updater

DL = "https://github.com/J3ckJ/AppRestore/releases/download/v0.3.0/"
WIN = "AppRestore-GUI-Windows-safe.zip"
MAC = "AppRestore-GUI-macOS.zip"
SUMS = "SHA256SUMS.txt"


def _zip(extra=(), mac=False):
    buffer = io.BytesIO()
    prefix = "AppRestore.app/Contents/MacOS/" if mac else "AppRestore/"
    suffix = "" if mac else ".exe"
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("AppRestore", "ipatool"):
            archive.writestr(prefix + name + suffix, b"fixture")
        for path, kind, data in extra:
            info = zipfile.ZipInfo(path)
            # ZipInfo normalizes backslashes to slashes on Windows at construction.
            # Preserve the raw fixture name in the local and central headers.
            info.filename = path
            info.external_attr = (kind | 0o755) << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def _asset(name, content):
    return {"name": name, "browser_download_url": DL + name, "size": len(content),
            "digest": "sha256:" + hashlib.sha256(content).hexdigest()}


def _release(tag="v0.3.0", data=None, sums=None):
    data = data or _zip()
    sums = sums or f"{hashlib.sha256(data).hexdigest()}  {WIN}\n".encode()
    return {"tag_name": tag, "body": "* Новое окно", "html_url": "https://evil.example/",
            "immutable": True, "draft": False, "prerelease": False,
            "assets": [_asset(WIN, data), _asset(MAC, _zip(mac=True)), _asset(SUMS, sums)]}


def _check(payload, platform="win32"):
    def fetch(url):
        assert url == updater.LATEST_URL
        return json.dumps(payload).encode()
    return updater.check_for_update("0.2.4", fetch=fetch, platform=platform)


def test_parse_version_and_compare():
    assert updater.parse_version("v0.2.4") == (0, 2, 4)
    assert updater.parse_version("0.10.0") > updater.parse_version("0.9.9")
    with pytest.raises(updater.UpdateError):
        updater.parse_version("latest")


@pytest.mark.parametrize("platform,name", [("win32", WIN), ("darwin", MAC)])
def test_check_finds_newer_release_for_platform(platform, name):
    info = _check(_release(), platform)
    assert info.newer and info.installable
    assert info.latest == "0.3.0"
    assert info.asset_name == name
    assert info.asset_url == DL + name
    assert info.checksums_url == DL + SUMS
    assert info.page_url == "https://github.com/J3ckJ/AppRestore/releases/tag/v0.3.0"
    assert "Новое окно" in info.notes


@pytest.mark.parametrize("tag", ["v0.2.4", "v0.2.3"])
def test_same_or_older_release_is_not_offered(tag):
    info = _check(_release(tag=tag))
    assert not info.newer
    assert not info.installable


@pytest.mark.parametrize("tag", ["v1.2.3/#", "v1.2.3\n", "v００.2.3", "v1.2.3-rc1"])
def test_untrusted_release_tags_are_rejected(tag):
    with pytest.raises(updater.UpdateError):
        _check(_release(tag=tag))


def test_only_immutable_verified_releases_are_downloadable():
    payload = _release()
    assets = payload["assets"]
    for change in ({"immutable": False}, {"immutable": None},
                   {"assets": assets[1:]}, {"assets": assets[:-1]}, {"assets": assets + assets}):
        info = _check({**payload, **change})
        assert info.newer and not info.installable
        assert info.page_url.endswith("/v0.3.0")


@pytest.mark.parametrize("bad_url", ["https://evil.example/", DL + MAC, DL + WIN + "?file=1",
                                     DL.replace("v0.3.0", "v0.2.0") + WIN])
def test_untrusted_urls_cannot_start_download(bad_url):
    payload = _release()
    payload["assets"][0]["browser_download_url"] = bad_url
    assert not _check(payload).installable


def test_network_error_is_user_facing():
    def broken(url):
        raise OSError("offline")

    with pytest.raises(updater.UpdateError, match="GitHub"):
        updater.check_for_update("0.2.4", fetch=broken, platform="win32")


def test_ambiguous_metadata_is_rejected():
    raw = b'{"immutable":false,' + json.dumps(_release()).encode()[1:]
    with pytest.raises(updater.UpdateError):
        updater.check_for_update("0.2.4", fetch=lambda _: raw, platform="win32")


def test_bounded_metadata_and_restricted_transport(monkeypatch):
    def fake_open(request, *, hosts, timeout):
        assert hosts == ("api.github.com",)
        assert request.full_url == updater.LATEST_URL
        return io.BytesIO(b"x" * (updater.MAX_METADATA_BYTES + 1))
    monkeypatch.setattr(updater, "open_public", fake_open)
    with pytest.raises(updater.UpdateError, match="GitHub"):
        updater.check_for_update("0.2.4")


def test_parse_checksums_formats_and_duplicates():
    a, b = "a" * 64, "B" * 64
    text = f"{a}  {WIN}\n{b} *{MAC}\n"
    assert updater.parse_checksums(text) == {WIN: a, MAC: b.lower()}
    for bad in (text + text, text + "junk", f"{a}  ./bad"):
        with pytest.raises(updater.UpdateError):
            updater.parse_checksums(bad)


def _download(tmp, data, *, received=None, sums=None, changed_sums=None, progress=None):
    sums = sums or f"{hashlib.sha256(data).hexdigest()}  {WIN}\n".encode()
    info = _check(_release(data=data, sums=sums))

    def fetch(url):
        assert url == DL + SUMS
        return changed_sums or sums

    def opener(url):
        assert url == DL + WIN
        return io.BytesIO(received if received is not None else data)

    return updater.download_update(info, tmp, fetch=fetch, opener=opener, progress=progress)


def test_download_preserves_existing_files_including_ipa_library(tmp_path):
    files = [tmp_path / "AppRestore.exe", tmp_path / "ipas" / "personal.ipa", tmp_path / WIN]
    for item in files:
        item.parent.mkdir(exist_ok=True)
        item.write_bytes(b"existing")
    seen = []
    data = _zip()
    path = _download(tmp_path, data, progress=lambda done, total: seen.append((done, total)))
    assert seen and seen[-1] == (len(data), len(data))
    assert path.name == WIN and path.parent.parent == tmp_path and path.read_bytes() == data
    assert all(item.read_bytes() == b"existing" for item in files)
    assert list(path.parent.iterdir()) == [path]
    assert not hasattr(updater, "launch_swap")


@pytest.mark.parametrize("variant", ["bad_hash", "truncated", "long", "wrong_sums", "bad_list", "different_list"])
def test_invalid_download_leaves_no_files(tmp_path, variant):
    data = _zip()
    bad = f"{'f' * 64}  {WIN}\n".encode()
    args = {
        "bad_hash": {"received": b"x" * len(data)},
        "truncated": {"received": data[:-1]},
        "long": {"received": data + b"x"},
        "wrong_sums": {"sums": bad},
        "bad_list": {"sums": bad + bad},
        "different_list": {"changed_sums": bad},
    }
    with pytest.raises(updater.UpdateError):
        _download(tmp_path, data, **args[variant])
    assert list(tmp_path.iterdir()) == []


def test_malformed_info_cannot_write_arbitrary_path(tmp_path):
    info = replace(_check(_release()), asset_name="../other.zip")
    with pytest.raises(updater.UpdateError):
        updater.download_update(info, tmp_path)


def test_cancellation_removes_partial_download(tmp_path):
    def cancel(done, total):
        if done:
            assert list(tmp_path.glob("*/download.part"))
            raise updater.UpdateError("cancelled")

    with pytest.raises(updater.UpdateError, match="cancelled"):
        _download(tmp_path, _zip(), progress=cancel)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["../other", "AppRestore/../file", "AppRestore/x:y", "/x",
                                  "AppRestore/CON", "AppRestore/space ", "AppRestore/a\\b",
                                  "AppRestore/APPRESTORE.EXE", "AppRestore/ipatool.exe/x", "wrong/file"])
def test_archive_rejects_unsafe_names(tmp_path, name):
    data = _zip([(name, stat.S_IFREG, b"x")])
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.infolist()[-1].orig_filename == name
    with pytest.raises(updater.UpdateError):
        _download(tmp_path, data)
    assert list(tmp_path.iterdir()) == []


def test_archive_rejects_symlinks_on_windows_and_excess_size(tmp_path, monkeypatch):
    with pytest.raises(updater.UpdateError):
        _download(tmp_path, _zip([("AppRestore/link", stat.S_IFLNK, b"ipatool.exe")]))
    monkeypatch.setattr(updater, "MAX_EXPANDED_BYTES", 3)
    with pytest.raises(updater.UpdateError):
        _download(tmp_path, _zip())
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("target", [b"/tmp", b"../../../tmp", b"link", b"other/../../outside"])
def test_mac_archive_resolves_link_chains_in_bundle(target):
    base = "AppRestore.app/Contents/"
    data = _zip([(base + "link", stat.S_IFLNK, target), (base + "other", stat.S_IFLNK, b"../Contents")], mac=True)
    with zipfile.ZipFile(io.BytesIO(data)) as z, pytest.raises(updater.UpdateError):
        updater._safe_members(z, "darwin")


def test_packaging_archive_requires_empty_destination_and_both_programs(tmp_path):
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(_zip())
    with pytest.raises(updater.UpdateError):
        updater.extract_zip(archive, tmp_path, "win32")
    dest = tmp_path / "out"
    dest.mkdir()
    updater.extract_zip(archive, dest, "win32")
    assert (dest / "AppRestore" / "ipatool.exe").read_bytes() == b"fixture"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("AppRestore/AppRestore.exe", b"ok")
    with zipfile.ZipFile(archive) as z, pytest.raises(updater.UpdateError):
        updater._safe_members(z, "win32")


def test_health_check_passes_in_dev_env():
    pytest.importorskip("PySide6")
    pytest.importorskip("pymobiledevice3")
    assert updater.health_check() == 0
