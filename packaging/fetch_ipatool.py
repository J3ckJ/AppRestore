"""Install only a locally built and tested AppRestore helper."""

from __future__ import annotations

import platform
import stat
import sys
import tarfile
from pathlib import Path

IPATOOL_VERSION = "2.8.1"
IPATOOL_BUILD = "2.8.1-apprestore.2"
MAX_BINARY_BYTES = 64 * 1024 * 1024


def current_asset() -> str:
    machine = platform.machine().lower()
    if sys.platform == "win32":
        return "windows-amd64"
    if sys.platform == "darwin":
        return "macos-arm64" if machine in ("arm64", "aarch64") else "macos-amd64"
    raise SystemExit(f"unsupported platform for the GUI bundle: {sys.platform}")


def archive_binary(archive: Path, asset: str) -> bytes:
    suffix = ".exe" if asset.startswith("windows") else ""
    expected = f"bin/ipatool-{IPATOOL_VERSION}-{asset}{suffix}"
    if archive.is_symlink() or not 0 < archive.stat().st_size <= MAX_BINARY_BYTES:
        raise SystemExit("invalid ipatool archive")
    with tarfile.open(archive, "r:gz") as tar:
        entry = tar.next()
        if not entry or not entry.isreg() or entry.name != expected or not 0 < entry.size <= MAX_BINARY_BYTES:
            raise SystemExit("unexpected ipatool archive layout")
        source = tar.extractfile(entry)
        if not source:
            raise SystemExit("missing ipatool binary")
        data = source.read(MAX_BINARY_BYTES + 1)
        if len(data) != entry.size or tar.next() is not None:
            raise SystemExit("invalid ipatool archive length")
        for marker in (IPATOOL_BUILD.encode(), b"expected-account-sha256", b"expected-country", b"expected-bundle-id"):
            if marker not in data:
                raise SystemExit("ipatool archive is missing required safety changes")
        return data


def install_archive(archive: Path, asset: str, destinations: list[Path]) -> None:
    data = archive_binary(archive, asset)
    suffix = ".exe" if asset.startswith("windows") else ""
    name = f"ipatool{suffix}"
    for destination in destinations:
        destination.mkdir(parents=True, exist_ok=True)
        target = destination / name
        target.write_bytes(data)
        if not suffix:
            target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print(f"ipatool {IPATOOL_VERSION} ({asset}) -> {target}")


def install_license(destinations: list[Path]) -> None:
    # ipatool is MIT licensed: ship its license text next to the binary.
    license_text = Path(__file__).with_name("ipatool-LICENSE.txt").read_bytes()
    for destination in destinations:
        (destination / "ipatool-LICENSE.txt").write_bytes(license_text)
