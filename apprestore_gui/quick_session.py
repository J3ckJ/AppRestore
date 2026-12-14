"""Live phone data for the Qt Quick window.

The home list is the offloaded apps on the connected device. Restoring one
asks iOS to download it, and falls back to an IPA install when iOS refuses.
"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
from pathlib import Path

from PySide6.QtCore import Property, QObject, Signal, Slot

from apprestore_core.account_state import LOGIN_NOTICE, forget_bindings, mark_active, session_lock
from apprestore_core.models import Device, InstalledApp, IpaMetadata, OffloadedApp
from apprestore_gui.account_bindings import account_email, load_bindings, remember_binding
from apprestore_gui.account_vault import (
    SessionRecoveryError,
    active_email,
    forget_session,
    has_session,
    next_account_step,
    restore_session,
    save_session,
    saved_accounts,
)
from apprestore_gui.auth_pty import WRONG_CODE_TEXT, AppleLogin, AuthResult, keychain_has_saved_account, probe_keychain
from apprestore_gui.device_form import device_form, device_noun
from apprestore_gui.errors import (
    NOT_OWNED_TEXT,
    StoreOperationError,
    explain_store_operation_error,
    explain_user_error,
    is_license_missing,
)
from apprestore_core.license_gate import (
    STORE_MISMATCH_TEXT,
    LicenseDenied,
    is_store_mismatch,
    run_with_free_license,
)
from apprestore_gui.popular_apps import POPULAR_APPS
from apprestore_gui.service_adapter import GuiService
from apprestore_gui.shelf_probe import probe_store
from apprestore_core.ipatool_api import ErrorCode, IpatoolClient, IpatoolError, classify_error
from apprestore_core.paths import resolve_tool
from apprestore_core.purchases_cache import PurchasesCache
from apprestore_gui.purchases import (
    SESSION_UNKNOWN,
    PurchasesLoader,
    PurchasesView,
    SessionChecker,
    SessionView,
    gui_runner,
)

_PROGRESS = re.compile(r"downloading\s+(\d+)\s*%", re.IGNORECASE)

_TILES: tuple[tuple[str, str], ...] = (
    ("#21A038", "#FFFFFF"),
    ("#FFDD2D", "#1C1C1E"),
    ("#0A2896", "#FFFFFF"),
    ("#EF3124", "#FFFFFF"),
    ("#0077FF", "#FFFFFF"),
    ("#5E5CE6", "#FFFFFF"),
    ("#FF9F0A", "#1C1C1E"),
    ("#1C1C1E", "#FFFFFF"),
    ("#34C759", "#1C1C1E"),
    ("#FF2D55", "#FFFFFF"),
)


def offloaded_card(app: OffloadedApp) -> dict[str, str]:
    """One home-screen tile. ``storeId`` is the bundle id the window uses as a key."""

    name = app.name.strip() or app.bundle_id
    version = app.version.strip()
    color, ink = _TILES[sum(ord(char) for char in app.bundle_id) % len(_TILES)]
    return {
        "storeId": app.bundle_id,
        "name": name,
        "detail": version if version and version != "?" else "сгружено",
        "mark": "",  # never a letter (Ника): the window shows real artwork or a neutral tile
        "color": color,
        "ink": ink,
    }


def _tile(key: str) -> tuple[str, str]:
    return _TILES[sum(ord(char) for char in key) % len(_TILES)]


def phone_card(app: InstalledApp) -> dict[str, object]:
    """One installed app the Files sheet can copy into the IPA library."""

    name = app.name.strip() or app.bundle_id
    version = app.version.strip()
    color, ink = _tile(app.bundle_id)
    return {
        "bundleId": app.bundle_id,
        "storeId": app.store_id or "",
        "name": name,
        "detail": version if version and version != "?" else "на устройстве",
        "mark": "",  # never a letter (Ника): the window shows real artwork or a neutral tile
        "color": color,
        "ink": ink,
    }


def library_card(entry: IpaMetadata) -> dict[str, object]:
    """One IPA already stored on the computer."""

    name = entry.name.strip() or entry.bundle_id or entry.path.stem
    version = entry.version.strip()
    key = entry.bundle_id or entry.path.name
    color, ink = _tile(key)
    return {
        "path": str(entry.path),
        "bundleId": entry.bundle_id,
        "storeId": "",
        "name": name,
        "detail": version if version and version != "?" else entry.path.name,
        "mark": "",  # never a letter (Ника): the window shows real artwork or a neutral tile
        "color": color,
        "ink": ink,
        "placed": False,
    }


class QuickSession(QObject):
    """USB poll and restore calls. The window reads the properties after ``changed``."""

    changed = Signal()
    appRestored = Signal(str)
    restoreSettled = Signal(str)
    installSettled = Signal(str, bool, str)
    installProgress = Signal(int, str)
    deviceSwitched = Signal()
    filesChanged = Signal()
    filesFlagChanged = Signal()
    filesNoteChanged = Signal(str, bool)
    phoneLoadingChanged = Signal(bool)
    copySettled = Signal(str, bool, str)
    # Queue completions are tagged per invocation. Legacy QML and file
    # exports continue using their existing signals.
    operationSettled = Signal(object, str, bool, str)
    keychainPrompt = Signal(str)
    loginPrompt = Signal(str)
    followAccount = Signal(str)
    sessionChanged = Signal()
    purchasesChanged = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.service = GuiService(demo_mode=False)
        self.service.core.on_device_install = self._note_device_install
        self._lock = threading.Lock()
        self._tool_lock = threading.Lock()
        self._probe_started = False
        self._output_tail = ""
        self._thread_started = False
        self._busy = False
        self._force = False
        self._ready = False
        self._udid = ""
        self._rows: list[dict[str, str]] = []
        self._by_key: dict[str, OffloadedApp] = {}
        self._loading = True
        self._connected = False
        self._form = "iphone-island"
        self._noun = "iPhone"
        self._signed = False
        self._note = ""
        self._udid_order: list[str] = []
        self._device_cache: dict[str, Device] = {}
        self._device_generation = 0
        self._loaded_udid = ""
        self._seen_udids: tuple[str, ...] = ()
        self._bindings = load_bindings()
        self._phase = "checking"
        self._account_email = ""
        self._auth_status = "Смотрим сессию…"
        self._pending_email = ""
        self._auth_job: AppleLogin | None = None
        self._passphrases: dict[str, str] = {}
        self._kept: dict[str, str] = {}
        self._switch_asked: tuple[str, str] | None = None
        self._keychain_prompted = False
        self._unlock_attempt = False
        self._after_unlock = ""
        self._return_account = ""
        self.followAccount.connect(self._begin_switch)
        self._phone_rows: list[dict[str, object]] = []
        self._library_rows: list[dict[str, object]] = []
        self._phone_by_bundle: dict[str, InstalledApp] = {}
        self._phone_udid = ""
        self._files_note = ""
        self._files_busy = False
        self._phone_loading = False
        self._files_mode = False
        self._session_view: SessionView = SESSION_UNKNOWN
        self._purchases_view = PurchasesView()
        self._session_checker = SessionChecker(
            self._ipatool_client, self._on_session_view, fallback_factory=self._ipatool_client_pty
        )
        self._purchases = PurchasesLoader(
            PurchasesCache(),
            self._ipatool_client,
            self._on_purchases_view,
            fallback_factory=self._ipatool_client_pty,
        )

    # -- session check and purchase list (logic in apprestore_gui.purchases) --

    def _ipatool_client_pty(self) -> IpatoolClient:
        return self._ipatool_client(force_pty=True)

    def _ipatool_client(self, force_pty: bool = False) -> IpatoolClient:
        binary = resolve_tool("ipatool")
        if not binary:
            raise IpatoolError(ErrorCode.BINARY_MISSING, "ipatool binary not found")
        tools = self.service.core.tools
        # keychain_passphrase="" keeps the passphrase out of argv and env;
        # gui_runner sends it via --keychain-passphrase-stdin (patched ipatool)
        # or answers the prompt on the hidden terminal (old ipatool).
        return IpatoolClient(
            binary,
            keychain_passphrase="",
            runner=gui_runner(
                self.service.keychain_passphrase, tools._ipatool_env, force_pty=force_pty,
                expected_account=getattr(tools, "expected_account", ""),
            ),
        )

    def _on_session_view(self, view: SessionView) -> None:
        with self._lock:
            before = self._session_view
            self._session_view = view
            email = self._account_email
        self.sessionChanged.emit()
        if view.relogin and not before.relogin:
            self.loginPrompt.emit(email)

    def _relogin_if_store_mismatch(self, exc: BaseException) -> None:
        """Apple's "Account Not In This Store": same "sign in again" state as
        an expired session (the sign-in's store differs from the Apple ID's)."""

        if is_store_mismatch(str(exc)):
            self._on_session_view(SessionView("expired", STORE_MISMATCH_TEXT, relogin=True))

    def _on_purchases_view(self, view: PurchasesView) -> None:
        with self._lock:
            self._purchases_view = view
        self.purchasesChanged.emit()
        if view.session_problem:
            self._on_session_view(SessionView("expired", view.note, relogin=True))

    def _follow_purchases_account(self, email: str) -> None:
        self._purchases.set_account(email)

    @Property(str, notify=sessionChanged)
    def sessionState(self) -> str:
        with self._lock:
            return self._session_view.state

    @Property(str, notify=sessionChanged)
    def sessionNote(self) -> str:
        with self._lock:
            return self._session_view.note

    @Property(bool, notify=sessionChanged)
    def sessionRelogin(self) -> bool:
        with self._lock:
            return self._session_view.relogin

    @Property("QVariantList", notify=purchasesChanged)
    def purchases(self) -> list[dict[str, object]]:
        with self._lock:
            return [dict(row) for row in self._purchases_view.rows]

    @Property(bool, notify=purchasesChanged)
    def purchasesBusy(self) -> bool:
        with self._lock:
            return self._purchases_view.busy

    @Property(str, notify=purchasesChanged)
    def purchasesProgress(self) -> str:
        with self._lock:
            return self._purchases_view.progress

    @Property(str, notify=purchasesChanged)
    def purchasesNote(self) -> str:
        with self._lock:
            return self._purchases_view.note

    @Property(bool, notify=purchasesChanged)
    def purchasesFromCache(self) -> bool:
        with self._lock:
            return self._purchases_view.from_cache

    @Slot()
    def checkSession(self) -> None:
        with self._lock:
            signed = self._signed
        if signed:
            self._session_checker.start()

    @Slot()
    def loadPurchases(self) -> None:
        """Cached list at once, then a refresh page by page."""

        self._purchases.start()

    @Slot()
    def cancelPurchases(self) -> None:
        self._purchases.cancel()

    def _noun_now(self) -> str:
        with self._lock:
            return self._noun or "iPhone"

    def _snapshot(self) -> dict[str, object]:
        with self._lock:
            return {
                "apps": list(self._rows),
                "loading": self._loading,
                "connected": self._connected,
                "deviceForm": self._form,
                "deviceNoun": self._noun,
                "signedIn": self._signed,
                "note": self._note,
                "devices": self._device_rows_unlocked(),
                "deviceName": self._selected_name_unlocked(),
                "boundEmail": self._bindings.get(self._udid, ""),
                "accountEmail": self._account_email,
                "authPhase": self._phase,
                "authStatus": self._auth_status,
                "accounts": self._account_rows_unlocked(),
            }

    def _device_rows_unlocked(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for udid in self._udid_order:
            info = self._device_cache.get(udid)
            product = info.product_type if info is not None else ""
            kind = info.device_class if info is not None else ""
            form = device_form(product, kind)
            name = (info.name if info is not None else "").strip() or device_noun(form)
            rows.append(
                {
                    "udid": udid,
                    "name": name,
                    "ios": info.ios_version if info is not None else "",
                    "form": form,
                    "noun": device_noun(form),
                    "account": self._bindings.get(udid, ""),
                    "active": udid == self._udid,
                }
            )
        return rows

    def _selected_name_unlocked(self) -> str:
        info = self._device_cache.get(self._udid)
        if info is None or not info.name.strip():
            return ""
        return info.name.strip()

    def _label_unlocked(self, udid: str) -> str:
        info = self._device_cache.get(udid)
        if info is None or not info.name.strip():
            return ""
        return info.name.strip()

    def _account_rows_unlocked(self) -> list[dict[str, object]]:
        grouped: dict[str, list[str]] = {}
        for udid, email in self._bindings.items():
            label = self._label_unlocked(udid)
            names = grouped.setdefault(email, [])
            if label and label not in names:
                names.append(label)
        current = self._account_email.strip()
        for email in saved_accounts():
            if not any(key.lower() == email.lower() for key in grouped):
                grouped[email] = []
        if current and not any(email.lower() == current.lower() for email in grouped):
            grouped[current] = []
        rows: list[dict[str, object]] = []
        for email, labels in grouped.items():
            rows.append(
                {
                    "email": email,
                    "devices": " · ".join(labels),
                    "active": bool(current) and email.lower() == current.lower(),
                    "saved": has_session(email),
                }
            )
        rows.sort(key=lambda row: (not bool(row["active"]), str(row["email"]).lower()))
        return rows

    def offloaded_snapshot(self) -> list[OffloadedApp]:
        """Offloaded apps of the selected device, in list order (4b window)."""

        with self._lock:
            rows = list(self._rows)
            by_key = dict(self._by_key)
        return [by_key[str(row["storeId"])] for row in rows if str(row.get("storeId")) in by_key]

    def current_udid(self) -> str:
        with self._lock:
            return self._udid

    @Property("QVariantList", notify=changed)
    def apps(self) -> list[dict[str, str]]:
        return list(self._snapshot()["apps"])  # type: ignore[arg-type]

    @Property(bool, notify=changed)
    def loading(self) -> bool:
        return bool(self._snapshot()["loading"])

    @Property(bool, notify=changed)
    def connected(self) -> bool:
        return bool(self._snapshot()["connected"])

    @Property(str, notify=changed)
    def deviceForm(self) -> str:
        return str(self._snapshot()["deviceForm"])

    @Property(str, notify=changed)
    def deviceNoun(self) -> str:
        return str(self._snapshot()["deviceNoun"])

    @Property(bool, notify=changed)
    def signedIn(self) -> bool:
        return bool(self._snapshot()["signedIn"])

    @Property(str, notify=changed)
    def note(self) -> str:
        return str(self._snapshot()["note"])

    @Property("QVariantList", notify=changed)
    def devices(self) -> list[dict[str, object]]:
        return list(self._snapshot()["devices"])  # type: ignore[arg-type]

    @Property(str, notify=changed)
    def deviceName(self) -> str:
        return str(self._snapshot()["deviceName"])

    @Property(str, notify=changed)
    def boundEmail(self) -> str:
        return str(self._snapshot()["boundEmail"])

    @Property(str, notify=changed)
    def accountEmail(self) -> str:
        return str(self._snapshot()["accountEmail"])

    @Property(str, notify=changed)
    def authPhase(self) -> str:
        return str(self._snapshot()["authPhase"])

    @Property(str, constant=True)
    def loginNotice(self) -> str:
        return LOGIN_NOTICE

    @Property(str, notify=changed)
    def authStatus(self) -> str:
        return str(self._snapshot()["authStatus"])

    @Property("QVariantList", notify=changed)
    def accounts(self) -> list[dict[str, object]]:
        return list(self._snapshot()["accounts"])  # type: ignore[arg-type]

    @Property("QVariantList", notify=filesChanged)
    def phoneApps(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._phone_rows)

    @Property("QVariantList", notify=filesChanged)
    def libraryFiles(self) -> list[dict[str, object]]:
        with self._lock:
            return list(self._library_rows)

    @Property(str, notify=filesFlagChanged)
    def filesNote(self) -> str:
        with self._lock:
            return self._files_note

    @Property(bool, notify=filesFlagChanged)
    def filesBusy(self) -> bool:
        with self._lock:
            return self._files_busy

    @Slot()
    def refresh(self) -> None:
        if self._thread_started:
            with self._lock:
                self._force = True
            return
        self._thread_started = True
        threading.Thread(target=self._loop, name="apprestore-quick", daemon=True).start()
        self._maybe_probe_shelf()

    @Slot("QVariantList")
    def restore(self, keys: list[object], *, expected_udid: str = "", expected_account: str = "",
                operation_token: object = None) -> bool:
        chosen_keys = [str(key) for key in list(keys or []) if str(key)]
        with self._lock:
            if (self._busy or self._files_busy or self._auth_job is not None or not chosen_keys
                    or (operation_token is not None and len(chosen_keys) != 1)
                    or (expected_udid and self._udid != expected_udid)
                    or (expected_account and (not self._signed or
                        self._account_email.casefold() != expected_account.casefold()))):
                return False
            self._busy = True
            udid = self._udid
            chosen = [(key, self._by_key.get(key)) for key in chosen_keys]
        threading.Thread(
            target=self._restore,
            args=(udid, chosen, operation_token),
            name="apprestore-restore",
            daemon=True,
        ).start()
        return True

    @Slot(str, result=bool)
    def installStore(self, store_id: str, *, acquire: bool = False, expected_account: str = "", expected_country: str = "",
                     expected_udid: str = "", expected_bundle_id: str = "",
                     operation_token: object = None) -> bool:
        # Calls from legacy QML never authorize account changes.
        return self._start_install(store_id, acquire=acquire, expected_account=expected_account,
                                   expected_country=expected_country,
                                   expected_udid=expected_udid, expected_bundle_id=expected_bundle_id,
                                   operation_token=operation_token)

    @Slot()
    def loadLibrary(self) -> None:
        threading.Thread(target=self._load_library, name="apprestore-library", daemon=True).start()

    @Slot()
    def loadPhone(self) -> None:
        with self._lock:
            if self._phone_loading or self._busy or self._files_busy:
                return
            self._phone_loading = True
            generation = self._device_generation
            udid = self._udid
            noun = self._noun or "iPhone"
            looking = f"Смотрим приложения на {noun}…"
            self._files_note = looking
            busy = self._files_busy
        self.phoneLoadingChanged.emit(True)
        self.filesNoteChanged.emit(looking, busy)
        threading.Thread(
            target=self._load_phone,
            args=(udid, generation),
            name="apprestore-phone-apps",
            daemon=True,
        ).start()

    @Slot("QVariantList")
    def saveCopies(self, bundle_ids: list[object]) -> None:
        ids = [str(item) for item in list(bundle_ids or []) if str(item)]
        with self._lock:
            if not ids:
                return
            chosen: list[InstalledApp] = []
            if not self._udid or self._phone_udid != self._udid:
                self._files_note = "Устройство изменилось. Заново откройте список приложений."
                busy = True
            elif self._busy or self._files_busy:
                self._files_note = "Сначала дождитесь текущей операции."
                busy = True
            else:
                busy = False
                self._busy = True
                self._files_busy = True
                self._files_note = "Сохраняем копию…"
                chosen = [self._phone_by_bundle[item] for item in ids if item in self._phone_by_bundle]
        self._emit_files_note()
        if busy:
            return
        if not chosen:
            self._finish_files("Эти приложения уже не в списке.")
            return
        threading.Thread(
            target=self._save_copies,
            args=(chosen,),
            name="apprestore-save",
            daemon=True,
        ).start()

    @Slot(str)
    def installSaved(self, path: str, *, expected_udid: str = "", expected_account: str = "",
                     expected_bundle_id: str = "", operation_token: object = None) -> bool:
        with self._lock:
            if (not path or self._auth_job is not None or (expected_udid and self._udid != expected_udid)
                    or (expected_account and (not self._signed or
                        self._account_email.casefold() != expected_account.casefold()))):
                return False
            if not self._udid:
                return False
            if self._busy or self._files_busy:
                self._files_note = "Сначала дождитесь текущей операции."
                rejected = True
                udid = ""
            else:
                rejected = False
                self._busy = True
                self._files_busy = True
                noun = self._noun or "iPhone"
                self._files_note = f"Ставим копию на {noun}…"
                udid = self._udid
        self._emit_files_note()
        if rejected:
            return False
        threading.Thread(
            target=self._install_saved,
            args=(udid, path, expected_bundle_id, operation_token),
            name="apprestore-install-ipa",
            daemon=True,
        ).start()
        return True

    def _start_install(self, store_id: str, *, acquire: bool, expected_account: str = "", expected_country: str = "",
                       expected_udid: str = "", expected_bundle_id: str = "",
                       operation_token: object = None) -> bool:
        store_id = store_id.strip()
        with self._lock:
            if self._busy or self._files_busy or self._auth_job is not None or not store_id:
                return False
            if expected_udid and expected_udid != self._udid:
                return False
            if expected_account and (not self._signed or expected_account.lower() != self._account_email.strip().lower()):
                return False
            if acquire and (not expected_account or not expected_udid or not expected_country):
                return False
            self._busy = True
            udid = self._udid
        threading.Thread(
            target=self._install_store,
            args=(udid, store_id, acquire, expected_account, expected_bundle_id, operation_token, expected_country),
            name="apprestore-install",
            daemon=True,
        ).start()
        return True

    def _switch_device_unlocked(self, udid: str) -> None:
        """Invalidate all device-bound data on manual and automatic switches."""
        self._device_generation += 1
        self._udid = udid
        self._loaded_udid = ""
        self._connected = bool(udid)
        self._ready = False
        self._loading = bool(udid)
        self._rows = []
        self._by_key = {}
        self._phone_rows = []
        self._phone_by_bundle = {}
        self._phone_udid = ""
        self._phone_loading = False
        self._files_note = ""
        for row in self._library_rows:
            row["placed"] = False
        info = self._device_cache.get(udid)
        if info is not None:
            self._form = device_form(info.product_type, info.device_class)
            self._noun = device_noun(self._form)

    @Slot(str)
    def selectDevice(self, udid: str) -> None:
        udid = udid.strip()
        with self._lock:
            if not udid or udid not in self._udid_order or udid == self._udid or self._busy:
                return
            self._switch_device_unlocked(udid)
            self._force = True
        self.deviceSwitched.emit()
        self.changed.emit()
        self.filesChanged.emit()
        self._consider_account()

    @Slot(str, str)
    def login(self, email: str, password: str) -> None:
        if not self._acquire_account_change():
            return
        try:
            with session_lock(blocking=False):
                self._login_idle(email, password)
        except BlockingIOError:
            self._set_auth(self._phase, "Дождитесь завершения текущего запроса.")
        except OSError as exc:
            self._session_storage_error(exc)
        finally:
            self._tool_lock.release()

    def _session_storage_error(self, error: OSError, *, invalidate: bool = False) -> None:
        """A failed switch must not advance the account shown in the window."""

        invalidate = invalidate or isinstance(error, SessionRecoveryError)
        if invalidate:
            self.service.clear_keychain_passphrase()
        with self._lock:
            self._switch_asked = None
            self._return_account = ""
            self._auth_status = (
                str(error) if isinstance(error, SessionRecoveryError)
                else "Не удалось сохранить или переключить сессию Apple ID. "
                     "Проверьте свободное место и права на папки, затем повторите."
            )
            if invalidate:
                self._signed = False
                self._phase = "locked" if keychain_has_saved_account() else "out"
                self._account_email = ""
                self._pending_email = ""
                self._after_unlock = ""
                self._auth_status += " Откройте сессию заново."
        if invalidate:
            try:
                self._follow_purchases_account("")
            except OSError:
                self._on_purchases_view(PurchasesView())
            self._on_session_view(SESSION_UNKNOWN)
        self.changed.emit()

    def _acquire_account_change(self) -> bool:
        with self._lock:
            busy = self._busy or self._files_busy or self._auth_job is not None
        if busy or self.purchasesBusy or self._session_checker.running or not self._tool_lock.acquire(blocking=False):
            with self._lock:
                self._auth_status = "Дождитесь завершения текущего запроса перед сменой Apple ID."
            self.changed.emit()
            return False
        return True

    def _login_idle(self, email: str, password: str) -> None:
        email = email.strip()
        if "@" not in email:
            self._set_auth("out", "Укажите почту Apple ID.")
            return
        if not password:
            self._set_auth("out", "Введите пароль. Программа его не сохраняет.")
            return
        if self._auth_job is not None:
            return
        with self._lock:
            current = self._account_email.strip() if self._signed else ""
        self._return_account = ""
        if current and current.lower() != email.lower() and keychain_has_saved_account():
            self._verify_current(current)
            if not save_session(current):
                raise OSError("Файлы текущей сессии не найдены")
            self._return_account = current
            # The device provisioning entry (anisette-v4) survives logout
            # and profile switches. Keep the same local keyring passphrase.
            previous_secret = self.service.keychain_passphrase()
            if previous_secret:
                self._passphrases[current.lower()] = previous_secret
        self._pending_email = email
        self._signed = False
        self._account_email = ""
        self._set_auth("running", "Входим…")
        self._start_job(AppleLogin(email, password, "", self.service.keychain_passphrase()))

    @Slot(str)
    def submitCode(self, code: str) -> None:
        """«Подтвердить» / Enter on the 2FA sheet (Ника 04-auth §3): exactly six digits,
        one code per ipatool process, typed into the SAME process. The code is not
        kept here: it goes straight to the terminal."""

        code = code.strip()
        if not re.fullmatch(r"\d{6}", code):
            code = ""
            return  # the button is inactive until six digits; ipatool would refuse anyway
        job = self._auth_job
        if job is None:
            code = ""
            self._set_auth("out", "Вход уже завершился. Нажмите «Войти» ещё раз.")
            return
        with self._lock:
            waiting = self._phase == "need_code"
        if not waiting:
            return  # a second «Подтвердить» / Enter is ignored
        job.submit("code", code)
        code = ""
        self._set_auth("checking_code", "Проверяем…")

    @Slot()
    def cancelLogin(self) -> None:
        """«Отмена» while signing in: stop ipatool (AppleLogin.cancel); nothing is retried."""

        job = self._auth_job
        if job is not None:
            job.cancel()
            self._set_auth("running", "Отменяем вход…")

    @Slot(str)
    def unlock(self, passphrase: str) -> None:
        if not passphrase:
            self._set_auth(self._phase or "locked", "Введите пароль связки ключей. Это не пароль Apple ID.")
            return
        job = self._auth_job
        if job is not None and self._phase in ("running", "need_code", "checking_code"):
            return
        self._unlock_attempt = job is None
        self.service.remember_keychain_passphrase(passphrase, session_open=False)
        if job is not None:
            job.submit("passphrase", passphrase)
            self._set_auth("running", "Пароль связки отправлен.")
            return
        self._set_auth("running", "Открываем сохранённую сессию…")
        self._start_job(AppleLogin("", "", "", passphrase))

    @Slot()
    def keepAccount(self) -> None:
        with self._lock:
            udid = self._udid
            wanted = self._bindings.get(udid, "").strip()
            if udid and wanted:
                self._kept[udid] = wanted.lower()
                self._switch_asked = (udid, wanted.lower())

    @Slot(str)
    def useAccount(self, email: str) -> None:
        email = email.strip()
        if "@" not in email:
            return
        with self._lock:
            self._kept.pop(self._udid, None)
            self._switch_asked = None
            current = self._account_email.strip()
            signed = self._signed
        if signed and current.lower() == email.lower():
            return
        if not signed and keychain_has_saved_account():
            self._after_unlock = email
            self.keychainPrompt.emit("")
            return
        if has_session(email):
            self.followAccount.emit(email)
            return
        self.loginPrompt.emit(email)

    @Slot()
    def signOut(self) -> None:
        if not self._acquire_account_change():
            return
        try:
            with session_lock(blocking=False):
                self._sign_out_idle()
        except BlockingIOError:
            self._set_auth(self._phase, "Дождитесь завершения текущего запроса перед выходом.")
        except OSError:
            self._set_auth(self._phase, "Не удалось открыть хранилище для выхода. Повторите попытку.")
        finally:
            self._tool_lock.release()

    def _sign_out_idle(self) -> None:
        email = self._account_email or active_email()
        failed = False
        # Revoke, erase both forms of the saved copy and drop the list even
        # when one part fails. Never report a successful logout on an error.
        for action in (
            self.service.revoke, lambda: forget_session(email), lambda: forget_bindings(email),
            self._purchases.forget,
        ):
            try:
                action()
            except Exception:  # noqa: BLE001 - raw keychain errors can contain personal data
                failed = True
        self.service.clear_keychain_passphrase()
        self.service.core.tools.expected_account = ""
        with self._lock:
            self._signed = False
            self._phase = "out"
            self._account_email = self._pending_email = self._return_account = self._after_unlock = ""
            self._auth_status = (
                "Выход выполнен не полностью. На компьютере могли остаться данные сессии. Повторите выход."
                if failed else "Сессия Apple ID завершена."
            )
            self._passphrases.clear()
            self._kept.clear()
            self._switch_asked = None
            self._keychain_prompted = self._unlock_attempt = False
            self._bindings = {k: v for k, v in self._bindings.items() if v.casefold() != email.casefold()}
        self._on_session_view(SESSION_UNKNOWN)
        self.changed.emit()

    def _set_auth(self, phase: str, status: str) -> None:
        with self._lock:
            self._phase = phase
            self._auth_status = status
        self.changed.emit()

    def _start_job(self, job: AppleLogin) -> None:
        job.need_input.connect(self._on_auth_need)
        job.status.connect(self._on_auth_status)
        job.done.connect(self._on_auth_done)
        self._auth_job = job
        job.start()

    def _on_auth_need(self, kind: str) -> None:
        if kind == "code":
            self._set_auth(
                "need_code",
                "Apple просит код из сообщения. Введите его и нажмите «Отправить код».",
            )
            return
        if kind != "passphrase":
            return
        secret = self.service.keychain_passphrase()
        job = self._auth_job
        if secret and job is not None:
            job.submit("passphrase", secret)
            self._set_auth("running", "Пароль связки отправлен.")
            return
        with self._lock:
            email = self._pending_email or self._account_email
        self._set_auth("need_passphrase", "Нужен пароль связки ключей. Это не пароль Apple ID.")
        self.keychainPrompt.emit(email)

    def _on_auth_status(self, text: str) -> None:
        with self._lock:
            if self._phase in ("need_code", "checking_code", "need_passphrase"):
                return
            self._auth_status = text
        self.changed.emit()

    def _on_auth_done(self, result: object) -> None:
        auth = result if isinstance(result, AuthResult) else AuthResult(False, "Вход завершился без ответа.")
        self._auth_job = None
        unlock_attempt = self._unlock_attempt
        self._unlock_attempt = False
        passphrase = self.service.keychain_passphrase()
        if auth.ok and passphrase:
            self.service.remember_keychain_passphrase(passphrase, session_open=auth.session_open)
        elif not auth.ok:
            self.service.clear_keychain_passphrase()
            passphrase = ""
        with self._lock:
            self._signed = False
            self._account_email = ""
            if auth.ok and auth.session_open:
                # The label, device binding and purchase cache are assigned
                # only after auth info confirms the actual live identity.
                self._phase = "checking"
                self._auth_status = "Смотрим сессию…"
            elif auth.ok:
                self._phase = "out"
                self._pending_email = ""
                self._auth_status = auth.message
            else:
                self._auth_status = auth.message or "Не удалось войти."
                self._phase = "locked" if keychain_has_saved_account() else "out"
                if auth.message == WRONG_CODE_TEXT:
                    self._phase = "out"
                if unlock_attempt and self._pending_email:
                    self._passphrases.pop(self._pending_email.lower(), None)
                if not unlock_attempt:
                    self._pending_email = ""
        self.changed.emit()
        if not auth.ok and unlock_attempt:
            with self._lock:
                pending = self._pending_email
            self.keychainPrompt.emit(pending)
            return
        if auth.ok:
            self._return_account = ""
            if not auth.session_open:
                return
        elif self._return_account:
            previous = self._return_account
            self._return_account = ""
            try:
                with session_lock(blocking=False):
                    if active_email().casefold() not in ("", previous.casefold()) or not restore_session(previous):
                        raise OSError("Сохранённая сессия не найдена")
            except OSError as exc:
                self._session_storage_error(exc, invalidate=True)
                return
            secret = self._passphrases.get(previous.lower(), "")
            if secret:
                self.service.remember_keychain_passphrase(secret, session_open=True)
            with self._lock:
                self._pending_email = previous
                self._phase = "checking" if secret else "locked"
            self.changed.emit()
            if not secret:
                self.keychainPrompt.emit(previous)
                return
        elif not auth.ok or not auth.session_open:
            return
        threading.Thread(target=self._refresh_auth, name="apprestore-auth", daemon=True).start()

    def _verify_current(self, email: str) -> None:
        """Never save an unverified or externally replaced profile under a label."""
        if not self._signed:
            raise OSError("Сначала откройте текущую сессию")
        tools = self.service.core.tools
        if getattr(tools, "expected_account", ""):
            if active_email().casefold() != email.casefold():
                raise OSError("Сессия изменилась")
        try:
            actual = account_email(tools.ipatool_auth_info())
        except Exception as exc:
            raise OSError("Не удалось подтвердить текущий Apple ID") from exc
        if actual.casefold() != email.casefold():
            raise OSError("Не удалось подтвердить текущий Apple ID")

    def _refresh_auth(self) -> None:
        try:
            with self._tool_lock, session_lock():
                follow = self._refresh_locked()
            # Account changes acquire both locks themselves. Do not launch
            # background history requests for a profile we are switching away from.
            if follow:
                self.followAccount.emit(follow)
        except OSError as exc:
            self._session_storage_error(exc, invalidate=True)

    def _refresh_locked(self) -> str | None:
        with self._lock:
            if self._phase not in ("checking", "in"):
                return
            pending = self._pending_email
            previous = self._account_email
        tools = self.service.core.tools
        info = None
        if self.service.keychain_ready():
            try:
                info = tools.ipatool_auth_info()
            except Exception:
                pass
        state = "in" if info else probe_keychain()
        if state == "in" and info is None:
            try:
                info = tools.ipatool_auth_info()
            except Exception:
                pass
        email = account_email(info)
        expected = pending or previous
        if self._signed and state != "in" and not pending:
            return
        if ((state == "in" and not email)
                or (expected and (not email or expected.casefold() != email.casefold()))):
            self.service.clear_keychain_passphrase()
            with self._lock:
                self._phase = "locked" if keychain_has_saved_account() else "out"
                self._signed = False
                self._pending_email = self._account_email = self._after_unlock = ""
                self._auth_status = "Не удалось подтвердить выбранный Apple ID. Выполните вход заново."
            self._follow_purchases_account("")
            self._on_session_view(SESSION_UNKNOWN)
            self.changed.emit()
            return
        prompt = False
        follow = ""
        storage_failed = False
        with self._lock:
            self._signed = state == "in"
            self._account_email = email
            self._pending_email = ""
            self._phase = state
            if self._auth_status.startswith("Смотрим"):
                if state == "locked":
                    self._auth_status = "Сессия сохранена. Откройте её паролем связки ключей."
                elif state == "in":
                    self._auth_status = "Сессия открыта."
                else:
                    self._auth_status = ""
            if state == "locked" and not self.service.keychain_ready() and not self._keychain_prompted:
                self._keychain_prompted = True
                prompt = True
            udid = self._udid
            secret = self.service.keychain_passphrase()
            if email and secret:
                self._passphrases[email.lower()] = secret
            if email:
                follow = self._after_unlock
                self._after_unlock = ""
                bound = self._bindings.get(udid, "")
                if not pending and not follow and bound.casefold() != email.casefold():
                    if self._kept.get(udid, "") != bound.lower() and has_session(bound):
                        follow = bound
                if follow.casefold() == email.casefold():
                    follow = ""
        if email:
            tools.expected_account = email
            try:
                # macOS may use native Keychain with no file profile to copy.
                if not save_session(email):
                    mark_active(email)
                if udid and not follow and (pending or not bound):
                    remember_binding(udid, email)
                    with self._lock:
                        self._bindings[udid] = email
            except OSError as exc:
                storage_failed = True
                self._session_storage_error(exc)
                if isinstance(exc, SessionRecoveryError):
                    return
                follow = ""
            if follow:
                return follow
            self._follow_purchases_account(email)
            self._purchases.start()
            self._session_checker.start()
        elif state == "out":
            self._follow_purchases_account("")
        self.changed.emit()
        if prompt:
            self.keychainPrompt.emit("")
        if not storage_failed:
            self._consider_account()

    def _consider_account(self) -> None:
        with self._lock:
            if self._busy or self._auth_job is not None:
                return
            udid = self._udid
            wanted = self._bindings.get(udid, "").strip()
            current = self._account_email.strip()
            kept = bool(wanted) and self._kept.get(udid, "") == wanted.lower()
            signed = self._signed
            phase = self._phase
        if not udid or not wanted:
            return
        if signed:
            step = next_account_step(
                current,
                wanted,
                saved=has_session(wanted),
                kept=kept,
            )
        elif kept or phase not in ("locked", "out"):
            return
        elif phase == "locked" and active_email().lower() in ("", wanted.lower()):
            return
        elif has_session(wanted):
            step = "switch"
        elif phase == "out":
            step = "login"
        else:
            return
        if step == "stay":
            return
        key = (udid, wanted.lower())
        with self._lock:
            if self._switch_asked == key:
                return
            self._switch_asked = key
        if step == "switch":
            self.followAccount.emit(wanted)
        else:
            self.loginPrompt.emit(wanted)

    @Slot(str)
    def _begin_switch(self, email: str) -> None:
        if not self._acquire_account_change():
            return
        try:
            with session_lock(blocking=False):
                self._switch_idle(email)
        except BlockingIOError:
            self._set_auth(self._phase, "Дождитесь завершения текущего запроса.")
        except OSError as exc:
            self._session_storage_error(exc)
        finally:
            self._tool_lock.release()

    def _switch_idle(self, email: str) -> None:
        email = email.strip()
        if "@" not in email:
            return
        with self._lock:
            if self._auth_job is not None:
                return
            current = self._account_email.strip()
            signed = self._signed
        if signed and current.lower() == email.lower():
            return
        known = current or active_email()
        if known.lower() == email.lower() and keychain_has_saved_account():
            self._set_auth(
                "locked",
                f"Нужен пароль связки для {email}. Это не пароль Apple ID.",
            )
            self.keychainPrompt.emit(email)
            return
        if keychain_has_saved_account() and not signed:
            self._after_unlock = email
            self.keychainPrompt.emit("")
            return
        if signed and known and known.lower() != email.lower() and keychain_has_saved_account():
            self._verify_current(known)
            if not save_session(known):
                raise OSError("Файлы текущей сессии не найдены")
        if not restore_session(email):
            self.loginPrompt.emit(email)
            return
        self._follow_purchases_account("")
        self._on_session_view(SESSION_UNKNOWN)
        secret = self._passphrases.get(email.lower(), "") or self.service.keychain_passphrase()
        with self._lock:
            self._pending_email = email
            self._unlock_attempt = bool(secret)
            self._signed = False
            self._account_email = ""
            self._phase = "running" if secret else "locked"
            self._auth_status = (
                f"Открываем {email}…"
                if secret
                else f"Нужен пароль связки для {email}. Это не пароль Apple ID."
            )
        self.changed.emit()
        if secret:
            self.service.remember_keychain_passphrase(secret, session_open=False)
            self._start_job(AppleLogin("", "", "", secret))
            return
        self.service.clear_keychain_passphrase()
        self.keychainPrompt.emit(email)

    def _ensure_keychain(self) -> bool:
        if self._auth_job is not None or self._phase == "checking":
            return False
        if self._signed and (self.service.keychain_ready() or probe_keychain() == "in"):
            return True
        with self._lock:
            email = self._account_email
        self.keychainPrompt.emit(email)
        return False

    def _loop(self) -> None:
        threading.Thread(target=self._refresh_auth, name="apprestore-auth", daemon=True).start()
        while True:
            try:
                self._poll_once()
            except Exception as exc:  # noqa: BLE001
                self._publish(connected=False, loading=False, note=explain_user_error(str(exc)), rows=[])
            time.sleep(2)

    def _poll_once(self) -> None:
        with self._lock:
            if self._busy:
                return
            forced = self._force
            generation = self._device_generation
            self._force = False
        if forced:
            invalidate = getattr(self.service, "invalidate_device_apps", None)
            if callable(invalidate):
                invalidate()
        try:
            udids = self.service.connected_udids()
        except Exception as exc:  # noqa: BLE001
            self._publish(connected=False, loading=False, note=explain_user_error(str(exc)), rows=[], udid="")
            return
        self._bindings = load_bindings()
        for udid in udids:
            if udid in self._device_cache:
                continue
            try:
                self._device_cache[udid] = self.service.core.tools.device_info(udid)
            except Exception:
                self._device_cache[udid] = Device(udid=udid)
        with self._lock:
            if self._busy or generation != self._device_generation:
                self._force = True
                return
            self._udid_order = list(udids)
            selected = self._udid if self._udid in udids else (udids[0] if udids else "")
            switched = selected != self._udid
            if switched:
                self._switch_device_unlocked(selected)
                generation = self._device_generation
            need_apps = bool(selected) and (forced or not self._ready or selected != self._loaded_udid)
            seen = tuple(udids)
            list_changed = seen != self._seen_udids
            self._seen_udids = seen
        if switched:
            self.deviceSwitched.emit()
            self.filesChanged.emit()
        if not selected:
            self._publish(connected=False, loading=False, note="", rows=[], udid="", ready=True)
            return
        info = self._device_cache.get(selected)
        form = device_form(
            info.product_type if info is not None else "",
            info.device_class if info is not None else "",
        )
        noun = device_noun(form)
        if not need_apps:
            if list_changed:
                with self._lock:
                    if generation != self._device_generation:
                        return
                    self._form = form
                    self._noun = noun
                    self._connected = True
                self.changed.emit()
            self._consider_account()
            return
        # A re-read of the same phone must not blank the offloaded list. The
        # missing-app list stays, so an empty publish shows only those (the
        # «37» after one restore: 33 removed + 4 other-region, 500+ offloaded gone).
        with self._lock:
            if generation != self._device_generation or self._busy:
                return
            same_phone = selected == self._loaded_udid
            kept_rows = list(self._rows) if same_phone else []
            kept_keys = dict(self._by_key) if same_phone else {}
        self._publish(
            connected=True,
            loading=True,
            note="",
            rows=kept_rows,
            by_key=kept_keys,
            udid=selected,
            form=form,
            noun=noun,
            ready=False,
        )
        self._consider_account()
        try:
            apps = self.service.offloaded(selected)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                if generation != self._device_generation or self._busy:
                    return
            self._publish(
                connected=True,
                loading=False,
                note=explain_user_error(str(exc)),
                rows=[],
                udid=selected,
                form=form,
                noun=noun,
            )
            return
        with self._lock:
            if generation != self._device_generation or self._busy:
                return
            self._loaded_udid = selected
        self._publish(
            connected=True,
            loading=False,
            note="",
            rows=[offloaded_card(app) for app in apps],
            by_key={app.bundle_id: app for app in apps},
            udid=selected,
            form=form,
            noun=noun,
        )

    def _publish(
        self,
        *,
        connected: bool,
        loading: bool,
        note: str,
        rows: list[dict[str, str]],
        udid: str | None = None,
        by_key: dict[str, OffloadedApp] | None = None,
        form: str | None = None,
        noun: str | None = None,
        signed: bool | None = None,
        ready: bool = True,
    ) -> None:
        with self._lock:
            if self._busy or (udid and udid != self._udid):
                return
            if not connected and self._udid:
                self._switch_device_unlocked("")
            self._connected = connected
            self._loading = loading
            self._note = note
            self._rows = rows
            self._ready = ready
            if by_key is not None:
                self._by_key = by_key
            elif not rows and not loading:
                self._by_key = {}
            if form is not None:
                self._form = form
            if noun is not None:
                self._noun = noun
            if signed is not None:
                self._signed = signed
        self.changed.emit()

    def _restore(self, udid: str, chosen: list[tuple[str, OffloadedApp | None]],
                 operation_token: object = None) -> None:
        errors: list[str] = []
        ok = False
        try:
            if not udid:
                errors.append(f"Подключите {self._noun_now()} кабелем.")
                return
            for key, app in chosen:
                if app is None:
                    errors.append("Приложение уже не в списке.")
                    continue
                try:
                    self._restore_one(udid, app)
                except Exception as exc:  # noqa: BLE001
                    self._relogin_if_store_mismatch(exc)
                    errors.append(f"{app.name}: {explain_user_error(str(exc))}")
                else:
                    ok = True
                    if operation_token is None:
                        self.appRestored.emit(key)
        finally:
            with self._lock:
                self._busy = False
                self._force = True
            if operation_token is None:
                self.restoreSettled.emit("\n".join(errors))
            else:
                self.operationSettled.emit(operation_token, chosen[0][0], ok, "\n".join(errors))

    def _restore_one(self, udid: str, app: OffloadedApp) -> None:
        # An ambiguous native Restore may still be running. The service owns
        # all safe fallback decisions, never retry based on its error text.
        self.service.restore_offloaded(udid, app, try_device_redownload=True)

    def _install_store(self, udid: str, store_id: str, acquire: bool = False,
                       expected_account: str = "", expected_bundle_id: str = "",
                       operation_token: object = None, expected_country: str = "") -> None:
        ok, text = False, ""
        try:
            if not udid:
                text = f"Подключите {self._noun_now()} кабелем."
                return
            if not self._ensure_keychain():
                text = explain_user_error("keychain passphrase is required")
                return
            self.installProgress.emit(-1, "Проверяем лицензию")
            self._output_tail = ""
            runner = self.service.core.tools.runner
            with self._tool_lock:
                previous = getattr(runner, "on_output", None)
                if hasattr(runner, "on_output"):
                    runner.on_output = self._on_tool_output
                try:
                    self._restore_store_gated(udid, store_id, acquire, expected_account, expected_bundle_id, expected_country)
                finally:
                    if hasattr(runner, "on_output"):
                        runner.on_output = previous
            ok = True
        except (LicenseDenied, StoreOperationError) as denied:
            self._relogin_if_store_mismatch(denied)
            text = str(denied)
        except Exception as exc:  # noqa: BLE001
            text = NOT_OWNED_TEXT if is_license_missing(str(exc)) else explain_user_error(str(exc))
            self._relogin_if_store_mismatch(exc)
        finally:
            with self._lock:
                self._busy = False
                self._force = True
            if operation_token is None:
                self.installSettled.emit(store_id, ok, text)
            else:
                self.operationSettled.emit(operation_token, store_id, ok, text)

    def _restore_store_gated(self, udid: str, store_id: str, acquire: bool,
                             expected_account: str = "", expected_bundle_id: str = "", expected_country: str = "") -> None:
        core = self.service.core
        attempts = 0
        purchase_started = False

        def attempt() -> object:
            nonlocal attempts
            attempts += 1
            return core.restore_by_store_id(udid, store_id, expected_bundle_id=expected_bundle_id)

        def notify(text: str) -> None:
            nonlocal purchase_started
            purchase_started = True  # the gate calls this immediately before purchase
            self.installProgress.emit(-1, text)

        try:
            run_with_free_license(
                store_id,
                attempt,
                tools=core.tools,
                acquire=acquire,
                expected_account=expected_account,
                expected_country=expected_country,
                expected_bundle_id=expected_bundle_id,
                notify=notify,
                mode="gui",
            )
        except LicenseDenied:
            raise
        except Exception as exc:
            # The same 2059 can come from download OR purchase. Record the
            # operation actually attempted instead of guessing from the text.
            country = ""
            try:
                country = str(core.tools.account_country() or "").strip().upper()
            except Exception:  # noqa: BLE001 - the original error still goes up
                country = ""
            if (attempts > 1 or purchase_started or is_license_missing(str(exc))
                    or classify_error(str(exc)) is ErrorCode.TEMPORARILY_UNAVAILABLE):
                phase = (
                    "licensed_download" if attempts > 1
                    else "license_request" if purchase_started else "download"
                )
                raise StoreOperationError(
                    explain_store_operation_error(str(exc), phase=phase, country=country)
                ) from exc
            raise

    def _download_copy_gated(self, app: InstalledApp) -> object:
        # Exporting a copy never enrolls a new app on the selected account.
        return self.service.download_to_library(app, acquire_license=False)

    def _emit_files_note(self) -> None:
        with self._lock:
            note = self._files_note
            busy = self._files_busy
        self.filesNoteChanged.emit(note, busy)

    def _set_files_note(self, note: str, *, busy: bool | None = None) -> None:
        with self._lock:
            self._files_note = note
            if busy is not None:
                self._files_busy = busy
        self._emit_files_note()

    def _set_phone_loading(self, loading: bool) -> None:
        with self._lock:
            self._phone_loading = loading
        self.phoneLoadingChanged.emit(loading)

    def _finish_files(self, note: str, *, ok_key: str = "", ok: bool = False) -> None:
        with self._lock:
            self._busy = False
            self._files_busy = False
            self._files_mode = False
            self._files_note = note
            self._force = True
        self._emit_files_note()
        self.copySettled.emit(ok_key, ok, note)

    def _load_library(self) -> None:
        try:
            entries = self.service.scan_local()
        except Exception as exc:  # noqa: BLE001
            self._set_files_note(explain_user_error(str(exc)))
            return
        rows = [library_card(entry) for entry in entries if isinstance(entry, IpaMetadata)]
        rows.sort(key=lambda row: str(row["name"]).casefold())
        with self._lock:
            self._library_rows = rows
            skipped = getattr(self.service, "skipped_ipa_count", 0)
            if not self._files_busy and (skipped or self._files_note.startswith("Пропущено файлов IPA")):
                self._files_note = f"Пропущено файлов IPA: {skipped}" if skipped else ""
        self._emit_files_note()
        self.filesChanged.emit()

    def _load_phone(self, udid: str, generation: int) -> None:
        try:
            if not udid:
                with self._lock:
                    if generation != self._device_generation:
                        return
                    self._phone_rows = []
                    self._phone_by_bundle = {}
                    self._phone_udid = ""
                    self._phone_loading = False
                    noun = self._noun or "iPhone"
                    missing = f"Подключите {noun} кабелем."
                    self._files_note = missing
                    busy = self._files_busy
                self.phoneLoadingChanged.emit(False)
                self.filesChanged.emit()
                self.filesNoteChanged.emit(missing, busy)
                return
            apps = self.service.installed_apps(udid)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                if generation != self._device_generation:
                    return
            self._set_phone_loading(False)
            self._set_files_note(explain_user_error(str(exc)))
            return
        rows = [phone_card(app) for app in apps]
        rows.sort(key=lambda row: str(row["name"]).casefold())
        with self._lock:
            if generation != self._device_generation:
                return
            self._phone_loading = False
            if self._udid != udid:
                note = self._files_note
            else:
                self._phone_by_bundle = {app.bundle_id: app for app in apps}
                self._phone_rows = rows
                self._phone_udid = udid
                noun = self._noun or "iPhone"
                note = (
                    f"{len(rows)} на {noun}"
                    if rows
                    else f"На {noun} нет установленных приложений"
                )
                self._files_note = note
            busy = self._files_busy
        self.phoneLoadingChanged.emit(False)
        self.filesChanged.emit()
        self.filesNoteChanged.emit(note, busy)

    def _save_copies(self, apps: list[InstalledApp]) -> None:
        errors: list[str] = []
        saved = 0
        message = ""
        ok = False
        runner = self.service.core.tools.runner
        previous = getattr(runner, "on_output", None)
        try:
            if not self._ensure_keychain():
                message = explain_user_error("keychain passphrase is required")
                return
            self._files_mode = True
            self._output_tail = ""
            if hasattr(runner, "on_output"):
                runner.on_output = self._on_tool_output
            for index, app in enumerate(apps, 1):
                self._set_files_note(f"{index} из {len(apps)} · {app.name}", busy=True)
                if not app.store_id:
                    errors.append(f"{app.name}: нет номера в App Store")
                    continue
                try:
                    with self._tool_lock:
                        self._download_copy_gated(app)
                except LicenseDenied as denied:
                    errors.append(f"{app.name}: {denied}")
                except Exception as exc:  # noqa: BLE001
                    self._relogin_if_store_mismatch(exc)
                    errors.append(f"{app.name}: {explain_user_error(str(exc))}")
                else:
                    saved += 1
            self._load_library()
            if errors:
                message = "\n".join(errors)
                if saved:
                    message = f"Сохранено: {saved}.\n{message}"
                return
            message = f"Сохранено: {saved}"
            ok = True
        except Exception as exc:  # noqa: BLE001
            message = explain_user_error(str(exc))
        finally:
            self._files_mode = False
            if hasattr(runner, "on_output"):
                runner.on_output = previous
            self._finish_files(message, ok=ok)

    def _install_saved(self, udid: str, path: str, expected_bundle_id: str = "",
                       operation_token: object = None) -> None:
        message = ""
        ok = False
        try:
            if not udid:
                message = f"Подключите {self._noun_now()} кабелем."
                return
            ipa = Path(path)
            if not ipa.is_file():
                message = "Файл копии не найден."
                return
            self.service.install_ipa(udid, ipa, expected_bundle_id=expected_bundle_id)
            ok = True
        except Exception as exc:  # noqa: BLE001
            message = explain_user_error(str(exc))
        finally:
            with self._lock:
                if ok:
                    for row in self._library_rows:
                        if row.get("path") == path:
                            row["placed"] = True
                self._busy = False
                self._files_busy = False
                self._files_note = "" if ok else message
                self._force = True
            self.filesChanged.emit()
            self._emit_files_note()
            if operation_token is None:
                self.copySettled.emit(path, ok, message)
            else:
                self.operationSettled.emit(operation_token, path, ok, message)

    def _note_device_install(self) -> None:
        """Download has finished. The phone install has no percent of its own."""

        self.installProgress.emit(-1, f"Ставим на {self._noun_now()}")

    def _on_tool_output(self, text: str) -> None:
        self._output_tail = (self._output_tail + text.casefold())[-180:]
        if "err error" in self._output_tail or "success=false" in self._output_tail:
            return
        match = None
        for match in _PROGRESS.finditer(self._output_tail):
            pass
        if match is None:
            return
        percent = int(match.group(1))
        if percent <= 0:
            return
        if self._files_mode:
            label = "Сохраняем файл" if percent >= 100 else f"Скачиваем {percent}%"
            self._set_files_note(label, busy=True)
            return
        label = f"Ставим на {self._noun_now()}" if percent >= 100 else f"Скачиваем {percent}%"
        self.installProgress.emit(percent, label)

    def _maybe_probe_shelf(self) -> None:
        if os.environ.get("APPRESTORE_PROBE_SHELF") != "1" or self._probe_started:
            return
        self._probe_started = True
        threading.Thread(target=self._probe_shelf, name="apprestore-shelf", daemon=True).start()

    def _probe_shelf(self) -> None:
        # Debug only (APPRESTORE_PROBE_SHELF=1) and read-only: probe_store never
        # sends --purchase; "license is required" is reported as not-owned.
        print("shelf probe waiting for session", flush=True)
        deadline = time.monotonic() + 900
        while time.monotonic() < deadline:
            if self.service.keychain_ready() or probe_keychain() == "in":
                break
            time.sleep(2)
        else:
            print("shelf probe: session closed", flush=True)
            return
        path = Path(tempfile.gettempdir()) / "apprestore-shelf-check.txt"
        lines: list[str] = []
        for app in POPULAR_APPS:
            with self._tool_lock:
                kind = probe_store(self.service.core.tools, app["storeId"])
            line = f"{kind}\t{app['name']}\t{app['storeId']}"
            lines.append(line)
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print("shelf", line, flush=True)
        print("shelf probe done", path, flush=True)
