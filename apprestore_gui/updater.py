"""Fetch a verified release ZIP for manual installation.

The application never executes the downloaded code or replaces its own directory.
The extraction helper below is for the CI packaging test only.
"""

from __future__ import annotations

import hashlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from apprestore_core.public_http import open_public, parse_json, read_limited

REPO = "J3ckJ/AppRestore"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOAD_PREFIX = f"https://github.com/{REPO}/releases/download/"
DOWNLOAD_HOSTS = ("github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com")
CHECKSUMS_NAME = "SHA256SUMS.txt"
USER_AGENT = "AppRestoreGUI-updater (+https://github.com/J3ckJ/AppRestore)"
HEALTH_FLAG = "--update-health-check"
MAX_METADATA_BYTES = 1024 * 1024
MAX_CHECKSUMS_BYTES = 64 * 1024
MAX_ASSET_BYTES = 1024 * 1024 * 1024
MAX_EXPANDED_BYTES = 2 * MAX_ASSET_BYTES
MAX_ENTRIES = 30_000
ASSET_BY_PLATFORM = {
    # 0.4.1 would replace the entire parent of AppRestore.exe, including IPA files.
    "win32": "AppRestore-GUI-Windows-safe.zip",
    "darwin": "AppRestore-GUI-macOS.zip",
}
INTEL_MAC_ASSET = "AppRestore-GUI-macOS-Intel.zip"
_INTEL_MACHINES = ("x86_64", "amd64", "i386")
_TAG = re.compile(r"v[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")

Fetch = Callable[[str], bytes]
Progress = Callable[[int, int], None]


class UpdateError(RuntimeError):
    """User-facing update failure (message is shown in the window)."""


def release_page(tag: str) -> str:
    if not _TAG.fullmatch(tag):
        raise UpdateError("неверный тег версии")
    return f"https://github.com/{REPO}/releases/tag/{tag}"


@dataclass(frozen=True)
class UpdateInfo:
    current: str
    latest: str
    tag: str
    notes: str
    immutable: bool = False
    asset_name: str | None = None
    asset_size: int = 0
    asset_digest: str = ""
    checksums_size: int = 0
    checksums_digest: str = ""

    @property
    def page_url(self) -> str:
        return release_page(self.tag)

    @property
    def asset_url(self) -> str | None:
        return f"{DOWNLOAD_PREFIX}{self.tag}/{self.asset_name}" if self.asset_name else None

    @property
    def checksums_url(self) -> str:
        return f"{DOWNLOAD_PREFIX}{self.tag}/{CHECKSUMS_NAME}"

    @property
    def newer(self) -> bool:
        return parse_version(self.latest) > parse_version(self.current)

    @property
    def installable(self) -> bool:
        return bool(
            self.immutable is True and self.newer and _TAG.fullmatch(self.tag) and self.tag == f"v{self.latest}"
            and self.asset_name in (*ASSET_BY_PLATFORM.values(), INTEL_MAC_ASSET)
            and _DIGEST.fullmatch(self.asset_digest) and _DIGEST.fullmatch(self.checksums_digest)
            and 0 < self.asset_size <= MAX_ASSET_BYTES and 0 < self.checksums_size <= MAX_CHECKSUMS_BYTES
        )


def parse_version(text: str) -> tuple[int, int, int]:
    raw = text.removeprefix("v") if isinstance(text, str) else ""
    if not _TAG.fullmatch("v" + raw):
        raise UpdateError("неверный номер версии")
    major, minor, patch = map(int, raw.split("."))
    return major, minor, patch


def _http_get(url: str) -> bytes:
    api = url == LATEST_URL
    headers = {"User-Agent": USER_AGENT}
    if api:
        headers["Accept"] = "application/vnd.github+json"
    request = urllib.request.Request(url, headers=headers)
    hosts = ("api.github.com",) if api else DOWNLOAD_HOSTS
    with open_public(request, hosts=hosts, timeout=30) as response:
        return read_limited(response, MAX_METADATA_BYTES if api else MAX_CHECKSUMS_BYTES)


def asset_name_for(platform: str | None = None, machine: str | None = None) -> str | None:
    if (platform or sys.platform) == "darwin":
        if machine is None and platform is None:
            import platform as _platform

            machine = _platform.machine()
        if (machine or "").lower() in _INTEL_MACHINES:
            return INTEL_MAC_ASSET
    return ASSET_BY_PLATFORM.get(platform or sys.platform)


def _release_asset(assets: list, tag: str, name: str, maximum: int) -> tuple[int, str]:
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == name]
    if len(matches) != 1:
        return 0, ""
    asset = matches[0]
    size, digest = asset.get("size"), asset.get("digest")
    if (asset.get("browser_download_url") != f"{DOWNLOAD_PREFIX}{tag}/{name}"
            or type(size) is not int or not 0 < size <= maximum
            or not isinstance(digest, str) or not _DIGEST.fullmatch(digest)):
        return 0, ""
    return size, digest


def check_for_update(
    current: str | None = None, *, fetch: Fetch | None = None, platform: str | None = None,
) -> UpdateInfo:
    if current is None:
        from apprestore_core import __version__ as current
    try:
        raw = (fetch or _http_get)(LATEST_URL)
        if len(raw) > MAX_METADATA_BYTES:
            raise UpdateError("превышен размер метаданных GitHub")
        payload = parse_json(raw.decode("utf-8"))
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("не удалось связаться с GitHub") from exc
    if (not isinstance(payload, dict) or payload.get("draft") is not False
            or payload.get("prerelease") is not False or not isinstance(payload.get("assets"), list)):
        raise UpdateError("GitHub вернул неожиданный ответ о последней версии")
    tag = str(payload.get("tag_name") or "")
    release_page(tag)
    wanted = asset_name_for(platform)
    assets = payload["assets"]
    size, digest = _release_asset(assets, tag, wanted, MAX_ASSET_BYTES) if wanted else (0, "")
    sums_size, sums_digest = _release_asset(assets, tag, CHECKSUMS_NAME, MAX_CHECKSUMS_BYTES)
    return UpdateInfo(
        current=current, latest=tag[1:], tag=tag, notes=str(payload.get("body") or "").strip()[:65536],
        immutable=payload.get("immutable") is True, asset_name=wanted if digest else None,
        asset_size=size, asset_digest=digest, checksums_size=sums_size, checksums_digest=sums_digest,
    )


def parse_checksums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-fA-F]{64})[ \t]+\*?([a-zA-Z0-9_.-]+)", line.strip())
        if not match or match[2] in result:
            raise UpdateError("неверный или повторный элемент в списке контрольных сумм")
        result[match[2]] = match[1].lower()
    return result


def _open_asset(url: str):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    return open_public(request, hosts=DOWNLOAD_HOSTS, timeout=60)


def download_update(
    info: UpdateInfo, directory: Path, *, fetch: Fetch | None = None,
    progress: Progress | None = None, opener: Callable[[str], Any] | None = None,
) -> Path:
    """Save into a new private folder only, without opening or installing the archive."""
    if not info.installable or not info.asset_name or not info.asset_url:
        raise UpdateError("для этого выпуска нет проверенного архива")
    try:
        raw = (fetch or _http_get)(info.checksums_url)
        if len(raw) != info.checksums_size or "sha256:" + hashlib.sha256(raw).hexdigest() != info.checksums_digest:
            raise UpdateError("контрольная сумма файла SHA256SUMS.txt не совпала")
        expected = parse_checksums(raw.decode("ascii")).get(info.asset_name)
        if not expected or "sha256:" + expected != info.asset_digest:
            raise UpdateError("контрольная сумма архива в GitHub и SHA256SUMS.txt различается")
    except UpdateError:
        raise
    except Exception as exc:
        raise UpdateError("не удалось получить список контрольных сумм") from exc

    if progress:
        progress(0, info.asset_size)
    directory.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(directory).free < info.asset_size + 16 * 1024 * 1024:
        raise UpdateError("недостаточно места для загрузки архива")
    work = Path(tempfile.mkdtemp(prefix=f"AppRestore-{info.tag}-", dir=directory))
    partial = work / "download.part"
    target = work / info.asset_name
    digest = hashlib.sha256()
    done = 0
    deadline = time.monotonic() + 20 * 60
    try:
        with (opener or _open_asset)(info.asset_url) as response, partial.open("xb") as out:
            read_chunk = getattr(response, "read1", response.read)
            while chunk := read_chunk(256 * 1024):
                if time.monotonic() > deadline:
                    raise UpdateError("превышено время загрузки архива")
                done += len(chunk)
                if done > info.asset_size:
                    raise UpdateError("архив превышает заявленный размер")
                digest.update(chunk)
                out.write(chunk)
                if progress:
                    progress(done, info.asset_size)
        if done != info.asset_size or digest.hexdigest() != expected:
            raise UpdateError("размер или контрольная сумма архива не совпала")
        platform = "win32" if info.asset_name == ASSET_BY_PLATFORM["win32"] else "darwin"
        with zipfile.ZipFile(partial) as archive:
            _safe_members(archive, platform)
            if archive.testzip() is not None:
                raise UpdateError("архив обновления повреждён")
        if progress:
            progress(done, info.asset_size)
        partial.rename(target)
        return target
    except Exception as exc:
        partial.unlink(missing_ok=True)
        try:
            work.rmdir()  # never delete other files, even if something was added mid-download
        except OSError:
            pass
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("не удалось скачать или проверить архив") from exc


def _name_key(name: str) -> str:
    return unicodedata.normalize("NFC", name).casefold()


def _validate_links(links: dict[str, str]) -> None:
    # PyInstaller bundles contain legitimate links to and through other framework
    # links. Resolve them inside a virtual directory without touching the host FS.
    for name, target in links.items():
        parents = name.split("/")[:-1]
        pending = target.split("/")[::-1]
        hops = 0
        while pending:
            part = pending.pop()
            if part == "..":
                if len(parents) <= 1:
                    raise UpdateError("ссылка выходит за пределы программы")
                parents.pop()
            elif part != ".":
                sublink = links.get("/".join([*parents, part]))
                if sublink is None:
                    parents.append(part)
                else:
                    hops += 1
                    if hops > 32:
                        raise UpdateError("слишком длинная цепочка ссылок")
                    pending.extend(sublink.split("/")[::-1])


def _safe_members(archive: zipfile.ZipFile, platform: str) -> None:
    mac = platform == "darwin"
    root = "AppRestore.app" if mac else "AppRestore"
    required = ({"AppRestore.app/Contents/MacOS/AppRestore", "AppRestore.app/Contents/MacOS/ipatool"}
                if mac else {"AppRestore/AppRestore.exe", "AppRestore/ipatool.exe"})
    members = archive.infolist()
    if (not 0 < len(members) <= MAX_ENTRIES
            or sum(m.file_size for m in members) > MAX_EXPANDED_BYTES):
        raise UpdateError("превышены ограничения размера распаковки")
    kinds: dict[str, int] = {}
    links: dict[str, str] = {}
    for member in members:
        name = member.filename.removesuffix("/")
        parts = name.split("/")
        kind = stat.S_IFMT(member.external_attr >> 16)
        key = _name_key(name)
        if (member.orig_filename != member.filename or len(name) > 1024 or len(parts) > 64
                or any(ord(c) < 32 or c in '\\:*?"<>|' for c in name)
                or any(p in ("", ".", "..") or p.endswith((" ", ".")) for p in parts)
                or (not mac and any(re.match(r"^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", p, re.I) for p in parts))
                or key in kinds or member.flag_bits & 1 or member.file_size > MAX_ASSET_BYTES
                or member.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                or kind not in (0, stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK)):
            raise UpdateError("в архиве небезопасный путь или тип файла")
        if parts[0] != root and not (mac and parts[0] == "__MACOSX" and (len(parts) == 1 or parts[1] == root)):
            raise UpdateError("в архиве неожиданный каталог программы")
        if member.is_dir():
            if kind not in (0, stat.S_IFDIR) or member.file_size:
                raise UpdateError("в архиве повреждён каталог")
            kinds[key] = stat.S_IFDIR
        elif kind == stat.S_IFLNK:
            if not mac or parts[0] != root or not 0 < member.file_size <= 1024:
                raise UpdateError("недопустимая ссылка в архиве")
            target = archive.read(member).decode("utf-8")
            if (any(not p for p in target.split("/")) or len(target.split("/")) > 64
                    or any(ord(c) < 32 or c in "\\:" for c in target)):
                raise UpdateError("небезопасная цель ссылки")
            links[key] = _name_key(target)
            kinds[key] = kind
        else:
            if kind == stat.S_IFDIR:
                raise UpdateError("в архиве повреждён файл")
            kinds[key] = stat.S_IFREG
            if member.file_size:
                required.discard(name)
    for key in kinds:
        parts = key.split("/")
        for i in range(1, len(parts)):
            if kinds.get("/".join(parts[:i]), stat.S_IFDIR) != stat.S_IFDIR:
                raise UpdateError("в архиве путь проходит через файл или ссылку")
    _validate_links(links)
    if required:
        raise UpdateError("в архиве нет программы AppRestore или ipatool")


def extract_zip(zip_path: Path, destination: Path, platform: str | None = None) -> None:
    """CI only. Validate before unpacking into a fresh empty build folder."""
    platform = platform or sys.platform
    if destination.is_symlink() or any(destination.iterdir()):
        raise UpdateError("для распаковки нужна пустая папка")
    with zipfile.ZipFile(zip_path) as archive:
        _safe_members(archive, platform)
        if shutil.disk_usage(destination).free < sum(m.file_size for m in archive.infolist()):
            raise UpdateError("недостаточно места для распаковки")
        if platform == "darwin":
            subprocess.run(["/usr/bin/ditto", "-x", "-k", str(zip_path), str(destination)],
                           check=True, capture_output=True, timeout=600)
        else:
            archive.extractall(destination)


def health_check() -> int:
    """CI smoke check. Never connects to Apple or opens a window."""

    try:
        from importlib import metadata

        import apprestore_core.tools  # noqa: F401
        import pymobiledevice3.usbmux  # noqa: F401
        from PySide6 import QtWidgets  # noqa: F401

        from apprestore_core import __version__
        from apprestore_core.frozen import is_frozen
        from apprestore_core.paths import resolve_tool
        from apprestore_gui.theme import resources_dir
        from apprestore_gui.ui4b.window import qml_path

        if not (resources_dir() / "fonts").is_dir():
            return 3
        if not qml_path().is_file():
            return 5
        if is_frozen() and not resolve_tool("ipatool"):
            return 6
        if is_frozen() and metadata.version("apprestore") != __version__:
            return 4
    except Exception:  # noqa: BLE001
        return 2
    return 0
