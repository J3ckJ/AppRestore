"""One encrypted ipatool session per Apple ID.

ipatool keeps a single live directory, ``~/.ipatool``. After a session is
open, a copy of those files is kept under ``~/.apprestore/keychains``. The
copy stays encrypted with the keychain passphrase. Neither that passphrase
nor the Apple ID password is written here.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

from apprestore_core.account_state import (
    active_email as active_email,
    forget_legacy_copy,
    forget_session as forget_session,
    live_dir,
    mark_active as _mark_active,
    profile_id as _folder_name,
    session_lock,
    vault_path,
    vault_root,
)
from apprestore_core.purchases_cache import _private_dir

_FILES = ("account", "cookies-v2", "kbsync-v1")


class SessionRecoveryError(OSError):
    """A failed rollback left the previous session in a private backup."""

    def __init__(self, backup: Path) -> None:
        self.backup = backup
        super().__init__(f"Не удалось вернуть прежнюю сессию. Резервная копия: {backup}")


def next_account_step(current: str, wanted: str, *, saved: bool, kept: bool) -> str:
    """What to do when the selected phone wants a different Apple ID.

    ``stay`` leaves the open session alone. ``switch`` restores a saved
    session. ``login`` asks for the Apple ID password, which is not stored.
    An unknown current session stays put so its files are not overwritten.
    """

    wanted = wanted.strip()
    current = current.strip()
    if kept or not wanted or not current or wanted.lower() == current.lower():
        return "stay"
    return "switch" if saved else "login"


def has_session(email: str, root: Path | None = None) -> bool:
    if "@" not in email:
        return False
    return (vault_path(email, root) / "account").is_file()


def saved_accounts(root: Path | None = None) -> list[str]:
    """List saved sessions without opening encrypted credential files."""

    store = root or vault_root()
    try:
        folders = list(store.iterdir())
    except OSError:
        return []
    result: dict[str, str] = {}
    for folder in folders:
        if folder.is_symlink() or not folder.is_dir() or not (folder / "account").is_file():
            continue
        try:
            email = (folder / "email.txt").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            email = folder.name  # Sessions saved before multi-account enumeration.
        if "@" in email and _folder_name(email) == folder.name:
            result[email.lower()] = email
    return [result[key] for key in sorted(result)]


def save_session(email: str, *, live: Path | None = None, root: Path | None = None) -> bool:
    email = email.strip()
    if "@" not in email:
        return False
    source = live or live_dir()
    dest = vault_path(email, root)
    with session_lock():
        if not (source / "account").is_file():
            return False
        _replace_session(source, dest, email, dest.parent, saved=True)
        forget_legacy_copy(email, dest.parent)
        return True


def restore_session(email: str, *, live: Path | None = None, root: Path | None = None) -> bool:
    email = email.strip()
    if "@" not in email:
        return False
    source = vault_path(email, root)
    dest = live or live_dir()
    with session_lock():
        if not (source / "account").is_file():
            return False
        _replace_session(source, dest, email, source.parent, saved=False)
        return True


def _replace_session(source: Path, dest: Path, email: str, root: Path, *, saved: bool) -> None:
    """Stage a complete directory before replacing it, retaining rollback data.

    The caller holds session_lock and QuickSession excludes ipatool work while
    switching. Directory renames stay on the same volume. Unrelated ipatool
    files are preserved. This handles I/O errors, but power loss during a rename
    may still require recovery of the previous directory.
    """

    if source.is_symlink() or dest.is_symlink() or root.is_symlink():
        raise OSError("Нельзя использовать ссылку вместо каталога сессии")
    if saved:
        _private_dir(dest.parent)
    else:
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    transaction = Path(tempfile.mkdtemp(prefix=f".{dest.name}-session-", dir=dest.parent))
    staged = transaction / "new"
    backup = transaction / "previous"
    moved = installed = False
    keep_backup = False
    try:
        if dest.exists():
            shutil.copytree(dest, staged, symlinks=True)
            staged.chmod(0o700)
        else:
            staged.mkdir(mode=0o700)
        (staged / "cookies").unlink(missing_ok=True)  # never carry forward plaintext cookies
        _copy_session(source, staged)
        if saved:
            label = staged / "email.txt"
            label.unlink(missing_ok=True)
            label.write_text(email, encoding="utf-8")
            label.chmod(0o600)
        if dest.exists():
            dest.rename(backup)
            moved = True
        staged.rename(dest)
        installed = True
        _mark_active(email, root)
    except BaseException:
        try:
            if installed:
                dest.rename(staged)
            if moved:
                backup.rename(dest)
        except OSError as rollback_error:
            keep_backup = True
            raise SessionRecoveryError(backup if moved else dest) from rollback_error
        raise
    finally:
        # Never delete the user's previous session if rollback itself failed.
        if not keep_backup:
            shutil.rmtree(transaction, ignore_errors=True)


def _copy_session(source: Path, dest: Path) -> None:
    for name in _FILES:
        origin = source / name
        target = dest / name
        # A staged symlink must never redirect a write outside the transaction.
        target.unlink(missing_ok=True)
        if origin.is_symlink():
            raise OSError("Нельзя использовать ссылку вместо файла сессии")
        if origin.is_file():
            shutil.copy2(origin, target)
            target.chmod(0o600)
