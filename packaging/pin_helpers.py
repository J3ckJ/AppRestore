"""Bind the source installers to the same local archives tested in frozen builds."""
from __future__ import annotations

import hashlib
import sys
from pathlib import Path

from fetch_ipatool import IPATOOL_VERSION, archive_binary

ROOT = Path(__file__).resolve().parents[1]


def pin_helpers(root: Path, artifacts: Path) -> None:
    rendered = {}
    for filename, assets in {
        "install-macos.sh": ("macos-arm64", "macos-amd64"),
        "install-windows.ps1": ("windows-amd64",),
    }.items():
        path = root / filename
        content = path.read_bytes()
        for asset in assets:
            archive = artifacts / f"ipatool-{IPATOOL_VERSION}-{asset}.tar.gz"
            archive_binary(archive, asset)
            token = f"@@SHA256-{asset}@@".encode()
            if content.count(token) != 1:
                raise SystemExit(f"missing or ambiguous {asset} pin")
            content = content.replace(token, hashlib.sha256(archive.read_bytes()).hexdigest().encode())
        rendered[path] = content
    for path, data in rendered.items():
        path.write_bytes(data)


if __name__ == "__main__":
    pin_helpers(ROOT, Path(sys.argv[1]))
