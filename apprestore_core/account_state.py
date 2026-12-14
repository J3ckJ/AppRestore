"""Local state shared by the CLI and both GUIs. No dependency on Qt."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path

from .purchases_cache import _private_dir, _write_private, app_dir

LOGIN_NOTICE = (
    "Новый вход пока не рекомендуется. Есть сообщение о блокировке аккаунта, причина не установлена. "
    "Утилита ipatool сохраняет токен сессии в связке ключей."
)

_SERIAL = threading.RLock()
_LOCAL = threading.local()


@contextlib.contextmanager
def session_lock(*, blocking: bool = True) -> Iterator[None]:
    """Serialize access to ipatool's single live profile, including cookie writes.

    Reentrant on one thread. GUI actions can decline a switch rather than wait
    behind an interactive login. No network or GUI callbacks under a UI lock.
    """
    busy = "Другой запрос ещё использует сессию Apple ID. Попробуйте позже."
    if not _SERIAL.acquire(blocking=blocking):
        raise BlockingIOError(busy)
    try:
        if getattr(_LOCAL, "held", False):
            yield
            return
        folder = app_dir()
        _private_dir(folder)
        path = folder / "session.lock"
        if path.is_symlink():
            raise OSError("Нельзя использовать ссылку для блокировки сессии")
        with path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if blocking else msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise BlockingIOError(busy) from exc
            else:
                import fcntl

                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
                except BlockingIOError as exc:
                    raise BlockingIOError(busy) from exc
            _LOCAL.held = True
            try:
                yield
            finally:
                _LOCAL.held = False
                # Closing the descriptor releases the OS lock, also on exceptions.
    finally:
        _SERIAL.release()


def live_dir() -> Path:
    """Mirror ipatool cmd/state_directory.go after it prepared its state.

    ipatool keeps the legacy directory when migration fails or both exist.
    Never migrate third-party data from Python.
    """
    legacy = Path.home() / ".ipatool"
    if legacy.exists():
        return legacy
    for name in ("XDG_STATE_HOME", "XDG_DATA_HOME"):
        base = Path(os.environ.get(name, ""))
        if base.is_absolute():
            return base / "ipatool"
    return legacy


def vault_root() -> Path:
    return app_dir() / "keychains"


def profile_id(email: str) -> str:
    return hashlib.sha256(b"apprestore-profile-v2:" + email.strip().casefold().encode()).hexdigest()


def vault_path(email: str, root: Path | None = None) -> Path:
    return (root or vault_root()) / profile_id(email)


def active_email(root: Path | None = None) -> str:
    try:
        text = ((root or vault_root()) / "active.txt").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""
    return text if "@" in text else ""


def mark_active(email: str, root: Path | None = None) -> None:
    """Private marker for CLI revoke, even when no GUI is running."""
    if "@" not in email:
        return
    if root is None or root == vault_root():
        _private_dir(app_dir())
    _write_private((root or vault_root()) / "active.txt", email.strip().encode())


def forget_legacy_copy(email: str, root: Path) -> None:
    """Retire this profile's old encrypted backup only. Preserve unrelated files."""
    if "@" not in email:
        return
    name = "".join("_" if c in '<>:"/\\|?*' else c for c in email.strip().lower())
    folder = root / name
    if not folder.is_dir():
        return
    if folder.is_symlink() or root.is_symlink():
        raise OSError("Нельзя удалить сессию по ссылке")
    for filename in ("account", "cookies", "kbsync-v1", "email.txt"):
        (folder / filename).unlink(missing_ok=True)
    if not any(folder.iterdir()):
        folder.rmdir()


def forget_session(email: str, root: Path | None = None) -> None:
    if "@" not in email:
        return
    store = root or vault_root()
    with session_lock():
        if store.is_symlink():
            raise OSError("Нельзя удалить сессию по ссылке")
        folder = vault_path(email, store)
        if folder.is_dir():
            shutil.rmtree(folder)
        forget_legacy_copy(email, store)
        if active_email(store).casefold() == email.strip().casefold():
            (store / "active.txt").unlink(missing_ok=True)


def bindings_path() -> Path:
    return app_dir() / "device-accounts.json"


def account_email(payload: object) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("email", "appleId", "appleID", "account"):
        value = payload.get(key)
        if isinstance(value, str) and "@" in value:
            return value.strip()
    return ""


def load_bindings(path: Path | None = None) -> dict[str, str]:
    return _read_bindings(path or bindings_path(), strict=False)


def _read_bindings(file: Path, *, strict: bool) -> dict[str, str]:
    try:
        if file.is_symlink():
            raise OSError("Нельзя читать привязки устройств по ссылке")
        payload = json.loads(file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        if strict:
            raise OSError("Не удалось прочитать привязки устройств") from exc
        return {}
    raw = payload.get("bindings") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        if strict:
            raise OSError("Некорректный формат привязок устройств")
        return {}
    return {
        str(udid): str(email).strip()
        for udid, email in raw.items()
        if str(udid).strip() and isinstance(email, str) and "@" in email
    }


@session_lock()
def remember_binding(udid: str, email: str, path: Path | None = None) -> None:
    udid = udid.strip()
    email = email.strip()
    if not udid or "@" not in email:
        return
    file = path or bindings_path()
    current = _read_bindings(file, strict=True)
    current[udid] = email
    _write_private(file, json.dumps({"bindings": current}, ensure_ascii=False).encode())


@session_lock()
def forget_bindings(email: str, path: Path | None = None) -> None:
    if "@" not in email:
        return
    file = path or bindings_path()
    if not file.exists():
        return
    current = _read_bindings(file, strict=True)
    keep = {key: value for key, value in current.items() if value.casefold() != email.strip().casefold()}
    if current == keep:
        return
    if keep:
        _write_private(file, json.dumps({"bindings": keep}, ensure_ascii=False).encode())
    else:
        file.unlink(missing_ok=True)
