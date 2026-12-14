"""Offline compatibility check, deliberately limited to version and flag lists."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from apprestore_core.ipatool_api import IpatoolClient  # noqa: E402
from apprestore_core.paths import _compatible_ipatool  # noqa: E402


def check(binary: Path) -> None:
    if not _compatible_ipatool(binary, ()):
        raise SystemExit("AppRestore helper version mismatch")
    client = IpatoolClient(str(binary))
    if not client.capabilities().patched_build or not client.supports_purchase_binding():
        raise SystemExit("incompatible AppRestore helper command line")
    print("AppRestore client and helper CLI flags verified offline")


if __name__ == "__main__":
    check(Path(sys.argv[1]).resolve(strict=True))
