"""Build on Intel macOS, then pin the same native wheel in the source release."""
from __future__ import annotations

import hashlib
import os
import platform
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = "50.0.0"
SHA256 = "eeac2acb5a20ed25e0ad6d1df9891a520b78b404266b6d11778f25d5d691a6c9"


def build() -> None:
    if sys.platform != "darwin" or platform.machine() != "x86_64" or sys.version_info[:2] != (3, 11):
        raise SystemExit("build with CPython 3.11 on Intel macOS for the stable ABI")
    req = ROOT / "requirements"
    pip = (sys.executable, "-m", "pip")
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        tools = work / "tools.txt"
        runtime = (req / "runtime.lock").read_text()
        entries = runtime.replace(chr(92) + "\n", " ").splitlines()
        tools.write_text(
            "maturin==1.16.0 --hash=sha256:2216d731c9324869d3bff72c0c73009bb6e640b3fa7d340174ae70dc874d1d9f "
            "--hash=sha256:131fcc17ddb3ccc48aa183d2172ebf994c322b858e1b9694fb8744d783df66f6\n"
            + "\n".join(line for line in entries if line.startswith(("cffi==", "pycparser=="))) + "\n"
        )
        subprocess.run([*pip, "install", "--require-hashes", "--no-deps", "--only-binary=:all:",
                        "-r", req / "build.lock", "-r", tools], check=True)
        source = work / "source.txt"
        source.write_text(f"cryptography=={VERSION} --hash=sha256:{SHA256}\n")
        ssl = subprocess.check_output(["brew", "--prefix", "openssl@3"], text=True).strip()
        if not (Path(ssl) / "lib/libcrypto.a").is_file():
            raise SystemExit("missing static OpenSSL 3")
        env = dict(os.environ, OPENSSL_DIR=ssl, OPENSSL_STATIC="1", MACOSX_DEPLOYMENT_TARGET="12.0")
        # The sdist includes Cargo.lock and requests a locked build from maturin.
        subprocess.run([*pip, "wheel", "--no-cache-dir", "--no-deps", "--require-hashes",
                        "--no-build-isolation", "--no-binary=cryptography", "-r", source,
                        "-w", req / "wheels"], env=env, check=True)


def pin(root: Path = ROOT) -> None:
    req = root / "requirements"
    wheels = list((req / "wheels").glob("cryptography-*.whl"))
    if len(wheels) != 1 or wheels[0].is_symlink() or not re.fullmatch(
        rf"cryptography-{re.escape(VERSION)}-cp(?:39|311)-abi3-macosx_\d+_\d+_x86_64\.whl", wheels[0].name
    ):
        raise SystemExit("expected a single Intel macOS stable ABI wheel")
    digest = hashlib.sha256(wheels[0].read_bytes()).hexdigest()
    lock = req / "runtime.lock"
    text = lock.read_text()
    start = f"cryptography=={VERSION} "
    if text.count(start) != 1:
        raise SystemExit("unexpected cryptography version in lock")
    lock.write_text(text.replace(start, f"{start}--hash=sha256:{digest} "))


if __name__ == "__main__":
    if sys.argv[1:] == ["build"]:
        build()
    elif sys.argv[1:] != ["pin"]:
        raise SystemExit("usage: intel_crypto.py build|pin")
    pin()
