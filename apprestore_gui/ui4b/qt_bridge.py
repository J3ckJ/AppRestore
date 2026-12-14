"""Qt side of 4b: list model for «Что вернуть» and the window controller.

Thin on purpose: every decision is in ``selection``, ``space``, ``home``,
``flow``, ``scan`` and ``onboarding``. Sources:

* :class:`SessionSource` — the live :class:`QuickSession` (USB poll,
  offloaded apps, purchases, sign-in) plus the missing-apps list and the
  device's free space;
* ``fake_data.FakeSource`` — fixed data for screenshots and tests.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from PySide6.QtCore import (
    Property,
    QAbstractListModel,
    QByteArray,
    QModelIndex,
    QObject,
    QTimer,
    Qt,
    Signal,
    Slot,
)

from apprestore_gui.ui4b.catalog import ACTION_IPA, ACTION_NONE, ACTION_OFFLOADED, ACTION_STORE, GROUP_REGION, GROUP_REMOVED, RestoreItem, build_items
from apprestore_gui.ui4b.flow import APPLE_REJECTED_NOTE, RestoreFlow
from apprestore_gui.ui4b.formatting import format_size
from apprestore_gui.ui4b.licenses import (
    CANCEL,
    CONTINUE,
    OWNED_ONLY,
    LicensePlan,
    consent_view,
    next_slot,
    plan_licenses,
    slot_text,
)
from apprestore_gui.ui4b.licenses import candidates as license_candidates
from apprestore_gui.ui4b.home import STATE_APPLE_REJECTED, STATE_DONE, STATE_INVENTORY_ERROR, STATE_STORE_MISMATCH, HomeInput, PhoneApp, home_view, link_action
from apprestore_gui.ui4b.history import ID_BAD, history_view, name_for_store_id, parse_store_id
from apprestore_gui.ui4b.journal import journal_view
from apprestore_gui.ui4b.region import apply_statuses, load_classifier
from apprestore_gui.ui4b.region import classify as classify_region_ids
from apprestore_gui.ui4b import component
from apprestore_gui.ui4b.onboarding import Onboarding


def _rows(value: object) -> list[dict[str, object]]:
    """A Qt list property, or nothing when the session does not have one."""

    if callable(value) or not value:
        return []
    try:
        items = list(value)  # type: ignore[arg-type]
    except TypeError:
        return []
    return [dict(row) for row in items if isinstance(row, dict)]


def _active_device_name(rows: list[dict[str, object]]) -> str:
    """The selected phone's name, once there is more than one phone to choose."""

    if len(rows) < 2:
        return ""
    for row in rows:
        if row.get("active"):
            return str(row.get("name") or "").strip()
    return ""
from apprestore_core.account_state import LOGIN_NOTICE
from apprestore_core.license_gate import is_store_mismatch
from apprestore_core.license_guard import DEFAULT_TOTAL_LIMIT
from apprestore_gui.ui4b.queue import LIMIT_ERROR
from apprestore_gui.ui4b.onboarding import illustration_tiles, scanning_count, scanning_tiles
from apprestore_gui.ui4b.scan import ScanCounter
from apprestore_gui.ui4b.search import search_store
from apprestore_gui.ui4b.selection import CHECK_ON, OFFLINE_FOOTER, Selection
from apprestore_core.delisted_attempt import on_account as attempt_account
from apprestore_core.delisted_attempt import reset_session as reset_attempt_session
from apprestore_core.catalog import lookup_itunes_offers
from apprestore_core.delisted_attempt import record_prices
from apprestore_gui.ui4b.find import offers_from
from apprestore_gui.ui4b.find_qt import Find4b
from apprestore_gui.ui4b.network import REPROBE_S, any_host_answers, is_offline
from apprestore_gui.ui4b.names import builtin_names, purchase_names
from apprestore_gui.ui4b.names import FALLBACK as NAME_FALLBACK
from apprestore_gui.ui4b.names import resolve as resolve_name
from apprestore_gui.ui4b.names_lookup import DEADLINE_S as NAMES_DEADLINE_S
from apprestore_gui.ui4b.names_lookup import NameLookup, device_locale, vendored_display_names
from apprestore_gui.ui4b.settings import ARCHIVE_DEFAULT, UPDATE_BUSY, settings_view, update_status
from apprestore_gui.ui4b.space import UNKNOWN_SPACE, DeviceSpace, plan_space, query_device_space

ROLES: tuple[str, ...] = (
    "kind",
    "key",
    "group",
    "title",
    "countText",
    "check",
    "action",
    "name",
    "shortName",
    "ipaHint",
    "unverified",
    "nameHtml",
    "developer",
    "storeId",
    "bundleId",
    "sizeText",
    "sizeKnown",
    "note",
    "hasIpaHint",
    "selected",
    "selectable",
)


class PickerModel(QAbstractListModel):
    """Rows of :meth:`Selection.rows`. Same keys → dataChanged, so the list keeps its scroll."""

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._rows: list[dict[str, object]] = []
        self._headers: list[int] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._rows)

    def roleNames(self) -> dict[int, QByteArray]:
        return {Qt.ItemDataRole.UserRole + 1 + i: QByteArray(name.encode()) for i, name in enumerate(ROLES)}

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        offset = role - Qt.ItemDataRole.UserRole - 1
        if not 0 <= offset < len(ROLES):
            return None
        return self._rows[index.row()].get(ROLES[offset], "")

    def rows(self) -> list[dict[str, object]]:
        return list(self._rows)

    def set_rows(self, rows: list[dict[str, object]]) -> None:
        if rows == self._rows:
            return
        header = -1
        headers = []
        for i, row in enumerate(rows):
            if row.get("kind") == "header":
                header = i
            headers.append(header)
        self._headers = headers
        same = len(rows) == len(self._rows) and all(
            a.get("key") == b.get("key") for a, b in zip(rows, self._rows, strict=True)
        )
        if not same:
            self.beginResetModel()
            self._rows = list(rows)
            self.endResetModel()
            return
        old = self._rows
        self._rows = list(rows)
        for i, (a, b) in enumerate(zip(old, rows, strict=True)):
            if a != b:
                self.dataChanged.emit(self.index(i), self.index(i))

    def header_at(self, index: int) -> dict[str, object]:
        if not 0 <= index < len(self._headers):
            return {}
        header = self._headers[index]
        return dict(self._rows[header]) if header >= 0 else {}


class SourceBase(QObject):
    """What the controller reads. Subclasses fill the fields and emit ``changed``."""

    changed = Signal()
    progress = Signal(int, str)
    appRestored = Signal(str)
    restoreSettled = Signal(str)
    installSettled = Signal(str, bool, str)
    copySettled = Signal(str, bool, str)
    #: The saved ipatool session is encrypted with a separate local password.
    keychainPrompt = Signal(str)
    #: This phone's saved Apple ID has no open session: ask for that login.
    loginPrompt = Signal(str)

    connected = False
    loading = False
    inventory_failed = False
    inventory_pending = False
    device_name = ""
    noun = "iPhone"
    signed_in = False
    region_name = ""
    #: QuickSession.authPhase ("out" | "running" | "need_code" | "in" …).
    auth_phase = ""
    #: Apple wants the user again (QuickSession.sessionRelogin).
    relogin = False
    auth_status = ""
    account_email = ""
    #: False while there is no connection to Apple (QuickSession.sessionState "offline").
    online = True

    def items(self) -> list[RestoreItem]:
        return []

    # -- licenses (worker thread) --------------------------------------------------

    def owned_store_ids(self) -> set[str] | None:
        """Store ids in the purchase history (list-purchases); None = not known."""

        return None

    def _account_country(self) -> str:
        return ""

    def free_prices(self, store_ids: list[str], *, country: str = "") -> dict[str, float | None]:
        """iTunes lookup price in the account's country; None = unknown."""

        return {}

    def store_offers(self, store_ids: list[str]) -> dict[str, dict[str, object]]:
        """«Найти» (worker thread): {id: {price, developer}} from the public lookup
        in the account's country; price None = unknown."""

        return {}

    def store_statuses(self, store_ids: list[str]) -> dict[str, object]:
        """«Найти» (worker thread): region_probe for found removed apps; {} = not checked."""

        return {}

    def license_counts(self) -> tuple[int, int]:
        """(today, total) from license_guard.read_counts — the gate's own journal."""

        from apprestore_core.license_gate import journal_path
        from apprestore_core.license_guard import read_counts

        return read_counts(journal_path())

    def recheck(self) -> None:
        """The network is back: read again (lookup, list-purchases), buy nothing."""

    def reload_device(self) -> None:
        """A restore run ended: read the device again (offloaded, missing, installed, space)."""

    # «Файлы IPA» (QuickSession library / saveCopies)
    def library_files(self) -> list[dict[str, object]]:
        return []

    def load_library(self) -> None:
        pass

    def export_apps(self) -> list[dict[str, object]]:
        return [{"bundleId": a.bundle_id, "storeId": a.store_id, "name": a.name, "detail": ""}
                for a in self.phone_apps()]

    def save_copies(self, bundle_ids: list[str]) -> None:
        pass

    def load_phone(self) -> None:
        pass

    def library_roots(self) -> list[Any]:
        """The folders the IPA scan really uses (service.scan_local → ipa_search_roots)."""

        from apprestore_core.paths import ipa_search_roots

        return list(ipa_search_roots())

    def files_note(self) -> tuple[str, bool]:
        return ("", False)

    def purchase_rows(self) -> list[dict[str, object]]:
        return []

    def missing_patches(self) -> tuple[str, ...]:
        """() when Макс's ``can_acquire_license()``; else the patches that are
        missing (for «Подробнее»; may be ("?",) when it cannot say which)."""

        return ()

    def search_store(self, term: str, purchases: list[dict[str, object]]) -> list[dict[str, str]]:
        """Worker thread: App Store + purchases (ui4b.search), no IPA catalogues."""

        return search_store(term, purchases)

    def limit_slot_text(self) -> str:
        """For «не хватило лимита»: next_daily_slot + read_counts, local time."""

        from apprestore_core.license_gate import journal_path

        path = journal_path()
        return slot_text(next_slot(path), self.license_counts()[1])

    def phone_apps(self) -> list[PhoneApp]:
        return []

    def space(self) -> DeviceSpace:
        return UNKNOWN_SPACE

    def fresh_space(self) -> DeviceSpace:
        """Blocking device query (worker thread); default: the last known."""

        return self.space()

    def scan(self) -> tuple[int, int | None, bool]:
        """(checked, total, done) for the onboarding counter."""

        return (0, None, not self.loading)

    # Backend for RestoreFlow
    def restore_offloaded(self, keys: list[str]) -> None:
        raise NotImplementedError

    def install_store(self, store_id: str, *, acquire: bool = False, expected_account: str = "",
                      expected_country: str = "",
                      expected_udid: str = "", expected_bundle_id: str = "") -> bool:
        raise NotImplementedError

    def install_ipa(self, path: str) -> None:
        raise NotImplementedError

    def start_scan(self) -> None:
        """Onboarding step 4 began: start reading the purchase history."""

    # Sign-in (QuickSession.login / submitCode)
    def login(self, email: str, password: str) -> None:
        pass

    def submit_code(self, code: str) -> None:
        pass

    def unlock(self, passphrase: str) -> None:
        pass

    def cancel_login(self) -> None:
        pass

    def sign_out(self) -> None:
        """QuickSession.signOut → AppRestoreService.sign_out (revoke, session copy
        and purchases-cache.json deleted; license journal and icon cache stay)."""

    def devices(self) -> list[dict[str, object]]:
        return []

    def accounts(self) -> list[dict[str, object]]:
        return []

    def select_device(self, udid: str) -> None:
        """Switch the USB device. The bound Apple ID is opened with that phone."""

    def use_account(self, email: str) -> None:
        """Open a saved Apple ID session, or ask for its login."""


class SessionSource(SourceBase):
    """Live data from :class:`QuickSession`; installs go through its gated calls."""

    _missingReady = Signal(str, int, object, object)
    _spaceReady = Signal(str, int, object)
    _hostsReady = Signal(bool)
    _namesReady = Signal()

    def __init__(self, session: Any) -> None:
        super().__init__()
        self.session = session
        self._missing: list[Any] = []
        self._inventory_profile = ("", "")
        self._missing_generation = 0
        self._awaiting_purchases = False
        self._missing_failed = False
        self._space_generation = 0
        self._missing_udid = ""
        self._space = UNKNOWN_SPACE
        self._space_udid = ""
        session.changed.connect(self._on_session)
        session.purchasesChanged.connect(self._on_purchases)
        if hasattr(session, "sessionChanged"):
            session.sessionChanged.connect(self._on_session)
        session.installProgress.connect(self.progress)
        self._operation: tuple[object, str, str] | None = None
        self._tagged = hasattr(session, "operationSettled")
        if self._tagged:
            session.operationSettled.connect(self._on_operation)
        else:
            session.appRestored.connect(self.appRestored)
            session.restoreSettled.connect(self.restoreSettled)
            session.installSettled.connect(self.installSettled)
            session.copySettled.connect(self.copySettled)
        if hasattr(session, "keychainPrompt"):
            session.keychainPrompt.connect(self.keychainPrompt)
        if hasattr(session, "loginPrompt"):
            session.loginPrompt.connect(self.loginPrompt)
        if hasattr(session, "filesChanged"):
            session.filesChanged.connect(self.changed)  # phoneApps (installed apps, pymobiledevice3)
        if hasattr(session, "filesNoteChanged"):
            session.filesNoteChanged.connect(lambda *_a: self.changed.emit())  # «Файлы IPA» note/busy
        if hasattr(session, "copySettled"):
            session.copySettled.connect(lambda *_a: self.load_library())  # a saved copy → re-scan
        self._phone_udid = ""
        self._devices: list[dict[str, object]] = []
        self._accounts: list[dict[str, object]] = []
        self._statuses: dict[str, object] = {}
        self._builtin_names: dict[str, str] | None = None
        self._purchase_name_book: dict[str, str] | None = None
        #: app_names.display_names in the background (names_lookup); results → changed
        self._names = NameLookup(vendored_display_names(), notify=self._namesReady.emit)
        self._namesReady.connect(self.changed)
        self._missingReady.connect(self._on_missing)
        self._spaceReady.connect(self._on_space)
        self._hostsReady.connect(self._on_hosts)
        #: anonymous TCP probe (ui4b.network): None = not asked / no answer yet
        self._hosts_answer: bool | None = None
        self._hosts_busy = False
        self._hosts_at = 0.0
        self._probe_hosts: Callable[[], bool] = any_host_answers

    # -- reading ---------------------------------------------------------------

    def _on_purchases(self) -> None:
        self._awaiting_purchases = False
        self._purchase_name_book = None
        self.changed.emit()

    def _on_session(self) -> None:
        s = self.session
        self.connected = bool(s.connected)
        self.loading = bool(s.loading)
        self.device_name = str(s.deviceName or "")
        self.noun = str(s.deviceNoun or "iPhone")
        self.signed_in = bool(s.signedIn)
        self.auth_phase = str(getattr(s, "authPhase", "") or "")
        # QuickSession puts -128 into the same «sign in again» state as an expired
        # session (old window). 4b has its own -128 screen: not a relogin here.
        note = str(getattr(s, "sessionNote", "") or "")
        self.relogin = bool(getattr(s, "sessionRelogin", False)) and not is_store_mismatch(note)
        self.auth_status = str(getattr(s, "authStatus", "") or "")
        self.account_email = str(getattr(s, "accountEmail", "") or getattr(s, "boundEmail", "") or "")
        self._devices = _rows(getattr(s, "devices", None))
        self._accounts = _rows(getattr(s, "accounts", None))
        # «offline» from the session probe is not «no internet» by itself (no account,
        # an unfinished sign-in, an unknown ipatool answer…): ask public hosts too
        state = str(getattr(s, "sessionState", "") or "")
        if state == "offline":
            self._ask_hosts()
        else:
            self._hosts_answer = None
        self._set_online(not is_offline(state, self._hosts_answer))
        udid = s.current_udid()
        profile = (udid if self.connected else "", self.account_email.strip().casefold())
        if profile != self._inventory_profile:
            self._inventory_profile = profile
            self._missing_generation += 1
            self._space_generation += 1
            self._missing = []
            self._missing_failed = False
            self.inventory_pending = False
            self._statuses = {}
            self._space = UNKNOWN_SPACE
            self._space_udid = self._missing_udid = self._phone_udid = ""
        if self.connected and udid and not self.loading and udid != self._missing_udid:
            self._missing_udid = udid
            self.inventory_pending = True
            self._missing_generation += 1
            threading.Thread(target=self._load_missing, args=(udid, self._missing_generation),
                             daemon=True, name="ui4b-missing").start()
        if self.connected and udid and udid != self._space_udid:
            self._space_udid = udid
            self._space_generation += 1
            threading.Thread(target=self._load_space, args=(udid, self._space_generation),
                             daemon=True, name="ui4b-space").start()
        if self.connected and udid and udid != self._phone_udid and hasattr(s, "loadPhone"):
            self._phone_udid = udid
            s.loadPhone()
        if not self.connected:
            self._phone_udid = ""
            self._missing_udid = ""
            self._space_udid = ""
            self._space = UNKNOWN_SPACE
        self.inventory_failed = self._missing_failed or bool(getattr(s, "note", ""))
        self.changed.emit()

    def devices(self) -> list[dict[str, object]]:
        return list(self._devices)

    def accounts(self) -> list[dict[str, object]]:
        return list(self._accounts)

    def select_device(self, udid: str) -> None:
        choose = getattr(self.session, "selectDevice", None)
        if callable(choose):
            choose(udid)

    def use_account(self, email: str) -> None:
        choose = getattr(self.session, "useAccount", None)
        if callable(choose):
            choose(email)

    def _load_missing(self, udid: str, generation: int) -> None:
        try:
            apps = self.session.service.missing(udid)
        except Exception:  # noqa: BLE001 - distinguish a failed read from a successful empty list
            self._missingReady.emit(udid, generation, None, {})
            return
        if generation != self._missing_generation:
            return
        statuses = self._classify(apps)
        self._missingReady.emit(udid, generation, apps, statuses)

    def _classify(self, apps: object) -> dict[str, object]:
        """region_probe for the user's apps not on the phone (worker thread, only online)."""

        if not self.online:
            return {}
        if self.missing_patches():
            return {}  # needs-component: region_probe is off
        try:
            country = str(self.session.service.core.tools.account_country() or "").strip().upper()
        except Exception:  # noqa: BLE001
            country = ""
        ids = [str(getattr(app, "store_id", "") or "") for app in apps or []]  # type: ignore[union-attr]
        return classify_region_ids(load_classifier(), ids, country or None, online=self.online)

    def _on_missing(self, udid: str, generation: int, apps: object, statuses: object) -> None:
        if generation == self._missing_generation and udid == self.session.current_udid():
            self.inventory_pending = False
            self._missing_failed = apps is None
            self.inventory_failed = self._missing_failed or bool(getattr(self.session, "note", ""))
            self._statuses = statuses if isinstance(statuses, dict) else {}
            self._missing = list(apps or [])  # type: ignore[call-overload]
            self.changed.emit()

    def library_files(self) -> list[dict[str, object]]:
        return list(getattr(self.session, "libraryFiles", []) or [])

    def load_library(self) -> None:
        if hasattr(self.session, "loadLibrary"):
            self.session.loadLibrary()

    def export_apps(self) -> list[dict[str, object]]:
        rows = list(getattr(self.session, "phoneApps", []) or [])
        names = {(a.bundle_id or a.store_id): a.name for a in self.phone_apps()}
        return [dict(r, name=names.get(str(r.get("bundleId") or r.get("storeId") or ""), r.get("name"))) for r in rows]

    def library_roots(self) -> list[Any]:
        from apprestore_core.paths import ipa_search_roots

        library = getattr(getattr(self.session, "service", None), "library", None)
        return list(ipa_search_roots(library if library else None))

    def load_phone(self) -> None:
        if hasattr(self.session, "loadPhone"):
            self.session.loadPhone()

    def save_copies(self, bundle_ids: list[str]) -> None:
        if hasattr(self.session, "saveCopies"):
            self.session.saveCopies(list(bundle_ids))

    def files_note(self) -> tuple[str, bool]:
        note = str(getattr(self.session, "filesNote", "") or "")
        core = getattr(getattr(self.session, "service", None), "core", None)
        warning = getattr(getattr(core, "tools", None), "staging_warning", "")
        if warning:
            note = f"{note} {warning}".strip()
        return note, bool(getattr(self.session, "filesBusy", False))

    def reload_device(self) -> None:
        self._missing_udid = ""
        self._phone_udid = ""
        self._space_udid = ""
        invalidate = getattr(getattr(self.session, "service", None), "invalidate_device_apps", None)
        if callable(invalidate):
            invalidate()
        refresh = getattr(self.session, "refresh", None)
        if callable(refresh):
            refresh()  # QuickSession re-reads the offloaded list (its loop, _force)
        self._on_session()

    def _set_online(self, online: bool) -> None:
        was_online = self.online
        self.online = online
        if online and not was_online:
            self.recheck()

    def _ask_hosts(self) -> None:
        if self._hosts_busy or time.monotonic() - self._hosts_at < REPROBE_S:
            return
        self._hosts_busy = True
        probe = self._probe_hosts

        def work() -> None:
            try:
                ok = bool(probe())
            except Exception:  # noqa: BLE001
                ok = True  # cannot tell: never claim «offline»
            self._hostsReady.emit(ok)

        threading.Thread(target=work, daemon=True, name="ui4b-hosts").start()

    def _on_hosts(self, ok: bool) -> None:
        self._hosts_busy = False
        self._hosts_at = time.monotonic()
        self._hosts_answer = ok
        state = str(getattr(self.session, "sessionState", "") or "")
        self._set_online(not is_offline(state, ok))
        self.changed.emit()

    def _load_space(self, udid: str, generation: int) -> None:
        try:
            space = query_device_space(self.session.service.core.tools, udid)
        except Exception:  # noqa: BLE001 - no service yet: «не удалось проверить»
            space = UNKNOWN_SPACE
        self._spaceReady.emit(udid, generation, space)

    def _on_space(self, udid: str, generation: int, space: object) -> None:
        if (generation == self._space_generation and udid == self.session.current_udid()
                and isinstance(space, DeviceSpace)):
            self._space = space
            self.changed.emit()

    def _name_books(self) -> tuple[dict[str, str], dict[str, str]]:
        if self._builtin_names is None:
            self._builtin_names = builtin_names()
        if self._purchase_name_book is None:
            self._purchase_name_book = purchase_names(self.session.purchases or [])
        return self._purchase_name_book, self._builtin_names

    def _named(self, apps: list[Any], nameless: list[tuple[str, str]] | None = None) -> list[Any]:
        """device CFBundleDisplayName/CFBundleName/iTunesMetadata → purchases cache →
        app_names.display_names (background) → built-in list → «Приложение»."""

        bought, builtin = self._name_books()
        looked = self._names.found
        out = []
        for app in apps:
            bid = str(getattr(app, "bundle_id", "") or "")
            sid = str(getattr(app, "store_id", "") or "")
            name = resolve_name(getattr(app, "name", ""), bundle_id=bid, store_id=sid, purchases=bought,
                                builtin=builtin, looked_up=looked)
            if name == NAME_FALLBACK and nameless is not None:
                nameless.append((sid, bid))
            try:
                out.append(replace(app, name=name) if name != getattr(app, "name", None) else app)
            except TypeError:  # not a dataclass (tests): keep it
                out.append(app)
        return out

    def _look_up_names(self, nameless: list[tuple[str, str]]) -> None:
        """Nameless tiles → display_names in a worker (missing first: they are the
        tiles on screen). Online only; the account country only after sign-in."""

        if not nameless or not self.online:
            return
        ids = [sid for sid, _ in nameless if sid]
        bids = [bid for _, bid in nameless if bid]
        udid = str(self.session.current_udid() or "") if hasattr(self.session, "current_udid") else ""
        signed_in = bool(self.signed_in)

        def country() -> str | None:
            return self._account_country().upper() or None if signed_in else None

        if self._names.request(ids, bids, account_country=country, locale=lambda: device_locale(udid)):
            QTimer.singleShot(int(NAMES_DEADLINE_S * 1000) + 50, self.changed.emit)  # → «Приложение»

    def items(self) -> list[RestoreItem]:
        nameless: list[tuple[str, str]] = []
        missing = self._named(list(self._missing), nameless)
        offloaded = self._named(list(self.session.offloaded_snapshot()), nameless)
        self._look_up_names(nameless)
        items = apply_statuses(build_items(offloaded, missing), self._statuses)
        return [replace(item, name_pending=True)
                if item.name == NAME_FALLBACK and self._names.pending(item.store_id, item.bundle_id) else item
                for item in items]

    def phone_apps(self) -> list[PhoneApp]:
        rows = list(getattr(self.session, "phoneApps", []) or [])
        bought, builtin = self._name_books()
        out = []
        for r in rows:
            sid, bid = str(r.get("storeId") or ""), str(r.get("bundleId") or "")
            name = resolve_name(r.get("name"), bundle_id=bid, store_id=sid, purchases=bought, builtin=builtin)
            out.append(PhoneApp(name, store_id=sid, bundle_id=bid))
        return out

    def space(self) -> DeviceSpace:
        return self._space

    def purchase_rows(self) -> list[dict[str, object]]:
        return list(self.session.purchases or [])

    def missing_patches(self) -> tuple[str, ...]:
        # ipatoolCaps.canAcquireLicense = client.can_acquire_license() (cached probes)
        try:
            tools = self.session.service.core.tools
            if tools.license_preflight() is None:
                return ()
            caps = tools.ipatool_capabilities()
        except Exception:  # noqa: BLE001 - cannot tell: like the gate, not safe
            return ("?",)
        if caps is None:
            return ("0001", "0002", "0003")
        missing = tuple(
            name for name, ok in (
                ("0001", caps.auth_info_country is not False),
                ("0002", caps.list_purchases_all),
                ("0003", caps.passphrase_stdin),
            ) if not ok
        )
        return missing or ("?",)

    def owned_store_ids(self) -> set[str] | None:
        # QuickSession.purchases = purchases.py's list-purchases cache
        # (ipatool_api.all_purchases / iter_purchases).
        rows = list(self.session.purchases or [])
        if not rows:
            return None
        return {str(row.get("trackId") or "") for row in rows} - {""}

    def free_prices(self, store_ids: list[str], *, country: str = "") -> dict[str, float | None]:
        country = country or self._account_country()
        out: dict[str, float | None] = {str(sid): None for sid in store_ids}
        ids = [sid for sid in out if sid.isdigit() and int(sid) > 0]
        if not country or not ids:
            return out
        try:
            offers = lookup_itunes_offers(ids, country)
        except Exception:  # noqa: BLE001 - missing prices stay unknown
            return out
        for sid in ids:
            price = (offers.get(sid) or {}).get("price")
            if isinstance(price, (int, float)) and not isinstance(price, bool) and math.isfinite(price) and price >= 0:
                out[sid] = float(price)
        return out

    def _account_country(self) -> str:
        try:
            return str(self.session.service.core.tools.account_country() or "").strip().lower()
        except Exception:  # noqa: BLE001
            return ""

    def store_offers(self, store_ids: list[str]) -> dict[str, dict[str, object]]:
        country = self._account_country()
        found: dict[str, dict[str, object] | None] = {str(store_id): None for store_id in store_ids}
        if country:
            try:
                found.update(lookup_itunes_offers([str(store_id) for store_id in store_ids], country))
            except Exception:  # noqa: BLE001 - unknown price: «Не удалось проверить»
                pass
        return offers_from(found)

    def store_statuses(self, store_ids: list[str]) -> dict[str, object]:
        if not self.online or self.missing_patches():
            return {}
        country = self._account_country().upper()
        return classify_region_ids(load_classifier(), list(store_ids), country or None, online=self.online)

    def recheck(self) -> None:
        # Read-only: purchase history and the missing list (lookup). No purchase.
        if self.session.signedIn:
            self.session.loadPurchases()
        udid = self.session.current_udid()
        if self.connected and udid:
            invalidate = getattr(self.session.service, "invalidate_device_apps", None)
            if callable(invalidate):
                invalidate()
            self._missing_udid = udid
            self.inventory_pending = True
            self._missing_generation += 1
            threading.Thread(target=self._load_missing, args=(udid, self._missing_generation),
                             daemon=True, name="ui4b-missing").start()

    def fresh_space(self) -> DeviceSpace:
        generation = self._space_generation
        udid = self.session.current_udid()
        space = query_device_space(self.session.service.core.tools, udid)
        self._spaceReady.emit(udid, generation, space)
        return space

    def scan(self) -> tuple[int, int | None, bool]:
        rows = self.session.purchases
        busy = bool(self.session.purchasesBusy)
        progress = str(self.session.purchasesProgress or "")
        total = None
        if " из " in progress:
            try:
                total = int(progress.split(" из ", 1)[1])
            except ValueError:
                total = None
        checked = progress.split(" из ", 1)[0]
        # Cache hits are visible immediately but do not represent fresh progress.
        count = int(checked) if checked.isdecimal() else (0 if busy else len(rows))
        done = not (self._awaiting_purchases or busy or self.loading or self.inventory_pending)
        return count, total, done

    # -- actions ---------------------------------------------------------------

    def _dispatch(self, action: str, key: str, start: Callable[..., bool | None]) -> bool:
        if not self._tagged:
            return start() is not False
        token = object()
        self._operation = (token, action, key)
        if start(operation_token=token) is False:
            self._operation = None
            return False
        return True

    @Slot(object, str, bool, str)
    def _on_operation(self, token: object, key: str, ok: bool, text: str) -> None:
        operation = self._operation
        if operation is None or token is not operation[0] or key != operation[2]:
            return
        self._operation = None
        if operation[1] == ACTION_OFFLOADED:
            if ok:
                self.appRestored.emit(key)
            self.restoreSettled.emit(text)
        elif operation[1] == ACTION_IPA:
            self.copySettled.emit(key, ok, text)
        else:
            self.installSettled.emit(key, ok, text)

    def restore_offloaded(self, keys: list[str], **context: object) -> bool:
        if len(keys) != 1:
            return False
        return self._dispatch(ACTION_OFFLOADED, keys[0], lambda **tag: self.session.restore(keys, **context, **tag))

    def install_store(self, store_id: str, *, acquire: bool = False, expected_account: str = "",
                      expected_country: str = "",
                      expected_udid: str = "", expected_bundle_id: str = "") -> bool:
        return self._dispatch(ACTION_STORE, store_id, lambda **tag: self.session.installStore(
            store_id, acquire=acquire, expected_account=expected_account, expected_country=expected_country,
            expected_udid=expected_udid, expected_bundle_id=expected_bundle_id, **tag,
        ))

    def install_ipa(self, path: str, **context: object) -> bool:
        return self._dispatch(ACTION_IPA, path, lambda **tag: self.session.installSaved(path, **context, **tag))

    def start_scan(self) -> None:
        self._awaiting_purchases = bool(self.session.signedIn)
        if self._awaiting_purchases:
            self.session.loadPurchases()

    def login(self, email: str, password: str) -> None:
        self.session.login(email, password)

    def submit_code(self, code: str) -> None:
        self.session.submitCode(code)

    def unlock(self, passphrase: str) -> None:
        self.session.unlock(passphrase)

    def cancel_login(self) -> None:
        if hasattr(self.session, "cancelLogin"):
            self.session.cancelLogin()

    def sign_out(self) -> None:
        self._names.clear()  # names looked up for this Apple ID's storefront
        self.session.signOut()


class Restore4b(QObject):
    """Everything the 4b QML reads. One ``changed`` signal; QML re-reads properties."""

    changed = Signal()
    #: «Войти» / «Войти заново»: QML opens the sign-in sheet (2FA inside).
    signInRequested = Signal()
    _spaceChecked = Signal(object)  # (generation, space, chosen, owned, prices, counts)

    #: the archive switch in «Настройки» (window.py stores it in QSettings).
    archiveSearchChanged = Signal(bool)
    #: «Проверить обновления» found a newer version: window.py shows the old UpdateDialog.
    updateAvailable = Signal(object)
    _updateChecked = Signal(object)

    def __init__(self, source: SourceBase, *, onboarded: bool = True, mark_color: str = "#f6ebe4",
                 archive_search: bool = ARCHIVE_DEFAULT, update_check: Any = None,
                 find_options: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.source = source
        self._archive_search = bool(archive_search)
        self._update_check = update_check
        self._settings_open = False
        self._update_text = ""
        self._update_busy = False
        self.finder = Find4b(
            source,
            archive_enabled=lambda: self._archive_search,
            install=self.installFound,
            open_settings=self.openSettings,
            sign_in=self.openSignIn,
            component_missing=lambda: bool(self._patches_missing),
            rejected=lambda: set(self.flow.apple_rejected),
            **(find_options or {}),
        )
        self.finder.changed.connect(self.changed)
        self._updateChecked.connect(self._on_update_checked)
        self.selection = Selection(mark_color=mark_color)
        self.picker = PickerModel(self)
        self._run_reread = False
        self._files_open = False
        self._files_mode = "list"
        self._files_chosen: set[str] = set()
        self._selected_profile: tuple[str, str] | None = None
        self._history_open = False
        self._history_query = ""
        self._history_id_note = ""
        self._history_account = ""
        self.flow = RestoreFlow(source, self._refresh)
        self.scan = ScanCounter()
        self.onboarding = Onboarding(started=onboarded, apple_id_skipped=onboarded, finished=onboarded)
        self._picker_open = False
        self._done_dismissed = False
        self._checking_space = False
        self._check_generation = 0
        self._check_profile: tuple[str, str, bool, bool, bool] | None = None
        self._home: dict[str, object] = {}
        self._step = 0
        self._revision = 0
        self._scan_started = False
        self._signin_open = False
        self._keychain_mode = False
        self._forced_email = ""
        self._adding_account = False
        self._journal_open = False
        self._consent: dict[str, object] = {}
        self._limit_note: tuple[object, object] = (None, ("", False))
        self._account_open = False
        self._signout_confirm = False
        self._patches_missing: tuple[str, ...] = ()
        self._component_details = False
        self._rejected_seen: set[str] = set()
        self._consent_plan: LicensePlan | None = None
        self._consent_space: DeviceSpace = UNKNOWN_SPACE
        source.changed.connect(self._on_source)
        source.progress.connect(self.flow.on_progress)
        source.appRestored.connect(self.flow.on_app_restored)
        source.restoreSettled.connect(self.flow.on_restore_settled)
        source.installSettled.connect(self.flow.on_install_settled)
        source.copySettled.connect(self._on_copy_settled)
        source.keychainPrompt.connect(self.openKeychain)
        source.loginPrompt.connect(self.openLoginFor)
        self._spaceChecked.connect(self._start_after_space)
        self._on_source()

    # -- updates ---------------------------------------------------------------

    def _load_history(self, *, force: bool = False) -> None:
        """Refresh list-purchases while the history sheet is open.

        Opening the sheet always reloads. Signing in with the sheet already
        open reloads once for that Apple ID. Later purchase pages do not.
        """

        if not self._history_open:
            return
        if not self.source.signed_in:
            self._history_account = ""
            return
        email = str(self.source.account_email or "").strip().lower()
        if not force and email == self._history_account:
            return
        self._history_account = email
        session = getattr(self.source, "session", None)
        load = getattr(session, "loadPurchases", None)
        if callable(load):
            load()

    def _profile(self) -> tuple[str, str, bool, bool, bool]:
        src = self.source
        session = getattr(src, "session", None)
        udid = session.current_udid() if session is not None else ""
        return (str(udid or ""), str(src.account_email or "").strip().lower(),
                bool(src.connected), bool(src.signed_in), bool(src.relogin))

    def _cancel_preflight(self) -> None:
        self._check_generation += 1
        self._check_profile = None
        self._checking_space = False
        self._consent_plan = None
        self._consent = {}

    def _on_source(self) -> None:
        src = self.source
        if self._check_profile is not None and self._profile() != self._check_profile:
            self._cancel_preflight()
        self._load_history()
        self.flow.observe_account(src.signed_in, src.auth_phase, src.relogin, src.account_email)
        if src.signed_in and src.account_email:
            attempt_account(src.account_email)  # another Apple ID → new §1.14 session
        if self._signin_open and not self._adding_account and src.signed_in and src.auth_phase == "in" and not src.relogin:
            self._signin_open = False
            self._keychain_mode = False
            self._forced_email = ""
        elif self._keychain_mode and src.auth_phase in ("out", "need_code", "checking_code"):
            # A passphrase can be accepted even when there is no saved Apple ID
            # session yet.  Keep the sheet open, but move on to Apple ID login.
            self._keychain_mode = False
        self._patches_missing = tuple(self.source.missing_patches()) or (
            ("?",) if self.flow.component_blocked else ()
        )
        items = self.source.items()
        if self._patches_missing:
            items = component.mark(items, self.source.owned_store_ids(), self._patches_missing)
        if self.flow.apple_rejected:
            # session-only mark, the group stays (not a region problem)
            items = [
                replace(it, action=ACTION_NONE, note=APPLE_REJECTED_NOTE)
                if it.store_id and it.store_id in self.flow.apple_rejected and it.action == ACTION_STORE else it
                for it in items
            ]
        profile = self._profile()[:2]
        switched = self._selected_profile is not None and profile != self._selected_profile
        if switched:
            self._files_chosen.clear()
            self.selection.set_query("")
            self.selection.set_rail("all")
            if self._selected_profile[1]:
                self._history_open = False
                self._history_account = self._history_id_note = self._history_query = ""
            if self.flow.running:
                self.flow.queue.stop()
            else:
                # A previous phone's successful rows must not hide apps on this phone.
                self.flow.queue.entries.clear()
            self._scan_started = False
            self.scan = ScanCounter()
        self._selected_profile = profile
        self.selection.set_items(items, selected=() if switched else None)
        self.selection.set_space(self.source.space())
        self.selection.set_offline(not src.online)
        self._refresh()

    def _advance_onboarding(self) -> int:
        src = self.source
        step = self.onboarding.step(connected=src.connected, signed_in=src.signed_in, scan_done=False)
        if step != 4:
            self._scan_started = False
            return step
        if not self._scan_started:
            self._scan_started = True
            self.scan.start()
            src.start_scan()
        checked, total, done = src.scan()
        self.scan.update(checked, total)
        if not done:
            return 4
        self.scan.finish()
        return self.onboarding.step(connected=src.connected, signed_in=src.signed_in, scan_done=True)

    def _refresh(self) -> None:
        finished = self.flow.queue.finished
        if finished and not self._run_reread:
            # a run just ended: read the phone again (offloaded, missing, installed
            # apps, free space) so the home screen counts what is really left
            self._run_reread = True
            self.source.reload_device()
        elif not finished:
            self._run_reread = False
        if self.flow.apple_rejected != self._rejected_seen:
            self._rejected_seen = set(self.flow.apple_rejected)
            self._on_source()  # re-mark «Apple отказала в выдаче» (memory only)
            return
        if self.flow.component_blocked and not self._patches_missing:
            self._on_source()  # NEEDS_PATCHED_BUILD mid-run: re-mark the list (needs-component)
            return
        src = self.source
        self._step = self._advance_onboarding()
        queue = self.flow.queue if self.flow.queue.entries else None
        limit_note, limit_total = self._limit_note_for_queue(queue)
        self._home = home_view(
            HomeInput(
                connected=src.connected,
                loading=src.loading or src.inventory_pending,
                inventory_failed=src.inventory_failed,
                device_name=src.device_name,
                noun=src.noun,
                signed_in=src.signed_in,
                items=self.selection.items,
                space=src.space(),
                queue=queue,
                done_dismissed=self._done_dismissed,
                phone_apps=src.phone_apps(),
                region_name=src.region_name,
                relogin=bool(src.relogin or self.flow.needs_signin),
                store_problem=self.flow.store_problem,
                store_problem_app=self.flow.store_problem_app,
                store_problem_name=self.flow.store_problem_name,
                limit_note=limit_note,
                limit_total=limit_total,
                component_details=component.details_text(self._patches_missing)
                if self._component_details and self._patches_missing else "",
                component=bool(self._patches_missing),
            )
        )
        picker_key = self.selection.view_key
        if picker_key != getattr(self, "_picker_key", None):
            self.picker.set_rows(self.selection.rows())
            self._picker_key = picker_key
        self._revision += 1
        self.changed.emit()

    def _on_copy_settled(self, key: str, ok: bool, text: str) -> None:
        entry = self.flow.queue.current()
        if entry is not None and entry.item.action == ACTION_IPA and key and key == entry.item.ipa_path:
            self.flow.on_install_settled(key, ok, text)

    # -- properties --------------------------------------------------------------

    @Property("QVariantMap", notify=changed)
    def ipatoolCaps(self) -> dict[str, object]:
        return {"canAcquireLicense": not self._patches_missing, "missing": list(self._patches_missing)}

    @Property("QVariantMap", notify=changed)
    def home(self) -> dict[str, object]:
        view = dict(self._home)
        label = _active_device_name(self.source.devices())
        if label:
            view["pill"] = label
        if self._step == 1:
            view["tiles"] = illustration_tiles()
        elif self._step == 4 and not self.scan.done:
            view["tiles"] = scanning_tiles(list(view.get("tiles") or []), self.scan.fraction)
        return view

    @Property("QVariantList", notify=changed)
    def devices(self) -> list[dict[str, object]]:
        return self.source.devices()

    @Slot(str)
    def selectDevice(self, udid: str) -> None:
        self.source.select_device(udid)

    @Slot(str)
    def useAccount(self, email: str) -> None:
        if self.flow.running:
            return
        self.source.use_account(email)

    @Property(str, notify=changed)
    def screen(self) -> str:
        return "onboarding" if self._step else "home"

    @Property(int, notify=changed)
    def onboardingStep(self) -> int:
        return self._step

    @Property("QVariantList", notify=changed)
    def stepper(self) -> list[dict[str, object]]:
        return self.onboarding.stepper(self._step)

    @Property(str, notify=changed)
    def scanCaption(self) -> str:
        return self.scan.caption()

    @Property(str, notify=changed)
    def scanEta(self) -> str:
        return self.scan.eta()

    @Property(float, notify=changed)
    def scanFraction(self) -> float:
        return self.scan.fraction

    @Property("QVariantList", notify=changed)
    def scanFound(self) -> list[dict[str, object]]:
        items = self.selection.items
        offloaded = sum(1 for item in items if item.group == "offloaded")
        removed = sum(1 for item in items if item.group == "removed")
        frac, done = self.scan.fraction, self.scan.done
        return [
            {"count": scanning_count(offloaded, frac, done), "label": "сгруженных"},
            {"count": scanning_count(removed, frac, done), "label": "нет на устройстве"},
        ]

    @Property(int, notify=changed)
    def revision(self) -> int:
        """Bumped on every refresh; lets QML re-run function bindings."""

        return self._revision

    @Property(str, notify=changed)
    def searchNote(self) -> str:
        return self.selection.search_note()

    @Slot(int, int, result="QVariantMap")
    def headerAt(self, index: int, _revision: int = 0) -> dict[str, object]:
        """Header row of the group that list row ``index`` belongs to (sticky header)."""

        return self.picker.header_at(index)

    @Slot(str, str)
    def installFound(self, store_id: str, name: str, store_status: str = "") -> None:
        """A found app: the same path as «Вернуть» (fresh space, consent if needed, gate).
        ``store_status`` comes from region_probe only (Find4b passes its answer)."""

        # A bare numeric ID may have no bundle. Preserve an available
        # independent identity from purchase history or a public search.
        bundle_id = ""
        for row in (*self.source.purchase_rows(), *self.finder.state.store):
            sid = row.get("trackId") or row.get("track_id") or row.get("storeId")
            if str(sid or "") == store_id:
                bundle_id = str(row.get("bundleId") or row.get("bundle_id") or "")
                if bundle_id:
                    break
        item = RestoreItem(key=f"store:{store_id}", name=name or store_id, group=GROUP_REMOVED,
                           action=ACTION_STORE, store_id=store_id, store_status=store_status,
                           bundle_id=bundle_id)
        self._start([item])

    @Property(bool, notify=changed)
    def pickerOpen(self) -> bool:
        return self._picker_open

    @Property(QObject, constant=True)
    def pickerModel(self) -> QObject:
        return self.picker

    @Property("QVariantList", notify=changed)
    def rail(self) -> list[dict[str, object]]:
        return self.selection.rail_rows()

    @Property(str, notify=changed)
    def sort(self) -> str:
        return self.selection.sort

    @Property(str, notify=changed)
    def query(self) -> str:
        return self.selection.query

    @Property(str, notify=changed)
    def pickerSubtitle(self) -> str:
        src = self.source
        name = src.device_name or src.noun
        space = src.space()
        if space.free_bytes is None:
            return f"{name} · свободное место не удалось проверить"
        total = f" из {format_size(space.total_bytes, floor=True)}" if space.total_bytes else ""
        return f"{name} · свободно {format_size(space.free_bytes, floor=True)}{total}"

    @Property("QVariantMap", notify=changed)
    def footer(self) -> dict[str, object]:
        plan = self.selection.plan()
        bold, rest = plan.warning(self.source.noun)
        if self._checking_space:
            bold, rest = "", "Проверяем место на телефоне…"
        if not self.source.online:
            bold, rest = "", OFFLINE_FOOTER
        return {
            "filtered": self.selection.rail != "all" or bool(self.query.strip()),
            "hidden": self.selection.hidden_selected(),
            "total": plan.total_text(),
            "free": plan.free_text(),
            "ratio": plan.ratio,
            "over": plan.verdict == "over",
            "known": plan.free_bytes is not None,
            "warnBold": bold,
            "warnText": rest,
            "go": f"Вернуть {plan.count}" if plan.count else "Вернуть",
            "goEnabled": bool(plan.count) and not plan.blocked and not self._checking_space and not self.flow.running,
        }

    # -- picker slots ------------------------------------------------------------

    @Slot()
    def openPicker(self) -> None:
        self._picker_open = True
        self._refresh()

    @Slot()
    def closePicker(self) -> None:
        self._cancel_preflight()
        self._picker_open = False
        self.selection.set_query("")
        self._refresh()

    @Slot(str)
    def toggle(self, key: str) -> None:
        self._cancel_preflight()
        if self.selection.toggle(key):
            self._refresh()

    @Slot(str)
    def toggleGroup(self, group: str) -> None:
        self._cancel_preflight()
        if group == GROUP_REGION and not any(i.selectable for i in self.selection.items if i.group == group):
            return
        self.selection.toggle_group(group)
        self._refresh()

    @Slot()
    def selectAll(self) -> None:
        self._cancel_preflight()
        self.selection.select_visible(True)
        self._refresh()

    @Slot()
    def clearAll(self) -> None:
        self._cancel_preflight()
        self.selection.clear_all()
        self._refresh()

    @Slot(str)
    def setSort(self, sort: str) -> None:
        self.selection.set_sort(sort)
        self._refresh()

    @Slot(str)
    def setRail(self, rail: str) -> None:
        self.selection.set_rail(rail)
        self._refresh()

    @Slot(str)
    def setQuery(self, query: str) -> None:
        self.selection.set_query(query)
        self._refresh()

    def _limit_note_for_queue(self, queue: object) -> tuple[str, bool]:
        """(slot text, total used up): read once per finished queue with limit refusals."""

        if queue is None or not getattr(queue, "finished", False):
            return ("", False)
        if not any(e.error == LIMIT_ERROR for e in queue.entries):  # type: ignore[attr-defined]
            return ("", False)
        if self._limit_note[0] is not queue:
            try:
                total = self.source.license_counts()[1] >= DEFAULT_TOTAL_LIMIT
                text = "" if total else self.source.limit_slot_text()
            except Exception:  # noqa: BLE001
                total, text = False, ""
            self._limit_note = (queue, (text, total))
        return self._limit_note[1]  # type: ignore[return-value]

    # -- restore -----------------------------------------------------------------

    @Slot()
    def primaryAction(self) -> None:
        """The big button of the home screen."""

        state = str(self._home.get("state", ""))
        if state == STATE_INVENTORY_ERROR:
            self.source.reload_device()
        elif state == STATE_DONE:
            self.dismissDone()
        elif state in (STATE_STORE_MISMATCH, STATE_APPLE_REJECTED):
            self.flow.dismiss_store_problem()  # «На главный»
        elif state == "signin":
            self.openSignIn()
        elif state in ("many", "missing", "region", "needs_component"):
            # Restoring is always an explicit two-step action.  In particular,
            # do not auto-select every offloaded app on a small list or while an
            # old ipatool limits the store-backed rows.
            self.openPicker()

    @Slot()
    def restoreSelected(self) -> None:
        """Fresh free-space check, the license count, then the queue (or a sheet)."""

        if self._checking_space or self.flow.running or self._consent:
            return
        if not self.source.online and not self.selection.selected_items():
            return  # offline: only offloaded ones can go (the rest are not selectable)
        self._start(self.selection.selected_items())

    def _start(self, chosen: list[RestoreItem]) -> None:
        if self._checking_space or self.flow.running or self._consent or not chosen:
            return
        profile = self._profile()
        # The poll thread can change devices before its queued changed signal
        # reaches this controller. Never bind the old selection to that phone.
        if isinstance(self.source, SessionSource) and (
            not profile[0] or not profile[2] or profile[:2] != self._selected_profile
            or self.source._inventory_profile != profile[:2]
        ):
            return
        self._checking_space = True
        self._check_generation += 1
        self._check_profile = profile
        udid, email, _, signed, _ = self._check_profile
        chosen = [replace(i, expected_udid=udid, expected_account=email if signed else "",
                          license_allowed=False) for i in chosen]
        self._refresh()
        threading.Thread(target=self._check_space, args=(self._check_generation, chosen),
                         daemon=True, name="ui4b-space-check").start()

    def _check_space(self, generation: int, chosen: list[RestoreItem]) -> None:
        try:
            space = self.source.fresh_space()
        except Exception:  # noqa: BLE001
            space = UNKNOWN_SPACE
        if generation != self._check_generation:
            return
        owned, prices, counts = None, {}, (0, 0)
        if self.source.online and any(i.action == ACTION_STORE for i in chosen):
            try:
                owned = self.source.owned_store_ids()
                ids = license_candidates(chosen, owned)
                if ids:
                    country = self.source._account_country()
                    prices = self.source.free_prices(ids, country=country) if country else {}
                    chosen = [replace(i, expected_country=country) if i.action == ACTION_STORE else i for i in chosen]
                    if generation != self._check_generation:
                        return
                    if any(p == 0 for p in prices.values()):
                        counts = self.source.license_counts()
            except Exception:  # A missing price or unreadable journal permits downloads only.
                prices = {}
        self._spaceChecked.emit((generation, space, chosen, owned, prices, counts))

    def _start_after_space(self, payload: object) -> None:
        generation, space, chosen, owned, prices, counts = payload  # type: ignore[misc]
        if generation != self._check_generation or not self._checking_space:
            return
        if self._profile() != self._check_profile:
            self._cancel_preflight()
            self._refresh()
            return
        self._checking_space = False
        record_prices(prices)
        fresh = space if isinstance(space, DeviceSpace) else UNKNOWN_SPACE
        self.selection.set_space(fresh)
        if plan_space([i for i in chosen if i.selectable], fresh).blocked:
            self._check_profile = None
            self.flow.begin(chosen, fresh)  # records the warning, starts nothing
            self._refresh()
            return
        if self._patches_missing:
            self._check_profile = None
            # No free licenses on this ipatool: no consent sheet; what needs one
            # is listed in the summary, the rest goes as usual (gate refuses anyway).
            owned_ids = None if owned is None else {str(s) for s in owned}
            blocked = [i for i in chosen if component.needs_component(i, owned_ids) or i.note == component.COMPONENT_NOTE]
            rest = [i for i in chosen if i not in blocked]
            skipped = {"component": [i.label for i in blocked]} if blocked else {}
            result = self.flow.begin(rest, fresh, skipped)
            if not result.blocked:
                self._picker_open = False
                self._done_dismissed = False
            self._refresh()
            return
        plan = plan_licenses(chosen, owned, prices)
        if plan.k or (plan.paid and not plan.rest):
            self._consent_plan = plan
            self._consent_space = fresh
            self._consent = consent_view(plan, counts, account=chosen[0].expected_account)
            self._refresh()
            return
        self._begin(plan, OWNED_ONLY, fresh)

    def _begin(self, plan: LicensePlan, choice: str, space: DeviceSpace) -> None:
        self._check_profile = None
        skipped = {"paid": [i.label for i in plan.paid]}
        if choice == OWNED_ONLY:
            skipped["no_license"] = [i.label for i in plan.need]
        result = self.flow.begin(plan.items_for(choice), space, skipped)
        if not result.blocked:
            self._picker_open = False
            self._done_dismissed = False
        self._refresh()

    def _consent_choice(self, choice: str) -> None:
        plan, space = self._consent_plan, self._consent_space
        if choice == CONTINUE and not self._consent.get("canAcquire"):
            return
        stale = self._profile() != self._check_profile or self.flow.running
        self._cancel_preflight()
        if stale or plan is None or choice == CANCEL:
            self._refresh()
            return
        self._begin(plan, choice, space)

    @Property("QVariantMap", notify=changed)
    def consent(self) -> dict[str, object]:
        return dict(self._consent) if self._consent else {"open": False}

    @Slot()
    def consentContinue(self) -> None:
        self._consent_choice(CONTINUE)

    @Slot()
    def consentOwnedOnly(self) -> None:
        if self._consent_plan is not None and self._consent_plan.rest:
            self._consent_choice(OWNED_ONLY)

    @Slot()
    def consentCancel(self) -> None:
        self._consent_choice(CANCEL)

    @Slot()
    def stop(self) -> None:
        self._cancel_preflight()
        self.flow.stop()

    @Slot()
    def dismissDone(self) -> None:
        if self.flow.running:
            return
        self._done_dismissed = True
        self.flow.queue.entries = []
        self._refresh()

    # -- onboarding & sign-in ----------------------------------------------------

    @Slot()
    def onboardingStart(self) -> None:
        self.onboarding.started = True
        self._refresh()

    @Slot()
    def onboardingLater(self) -> None:
        self.onboarding.apple_id_skipped = True
        self._refresh()

    @Slot()
    def secondaryAction(self) -> None:
        """Second button next to the main one («Войти заново» on -128,
        «Как установить» when nothing can be returned without the component)."""

        if str(self._home.get("cta2", "")) == component.HOWTO_LINK:
            self.link(component.HOWTO_LINK)
            return
        if str(self._home.get("state", "")) == STATE_STORE_MISMATCH:
            self.flow.store_relogin_requested()
            self.openSignIn()

    @Slot()
    def openSignIn(self) -> None:
        self._adding_account = False
        self._forced_email = ""
        self._signin_open = True
        self._keychain_mode = self.source.auth_phase in ("locked", "need_passphrase")
        self.signInRequested.emit()
        self._refresh()

    @Slot(str)
    def openKeychain(self, _email: str = "") -> None:
        """Show the local keychain password field when QuickSession asks for it."""

        self._account_open = False
        self._adding_account = False
        self._signin_open = True
        self._keychain_mode = True
        self._refresh()

    @Slot(str)
    def openLoginFor(self, email: str) -> None:
        """Sign-in for one saved Apple ID. The address is filled in; nothing starts."""

        self._forced_email = str(email or "").strip()
        self._adding_account = True
        self._account_open = False
        self._signout_confirm = False
        self._signin_open = True
        self._keychain_mode = False
        self._refresh()

    @Slot()
    def addAccount(self) -> None:
        if not self.flow.running:
            self.openLoginFor("")

    pickIpaRequested = Signal()
    #: «Как установить»: a local file (BUILD-ipatool.md / RUN-FROM-SOURCE.md) to open.
    openDocRequested = Signal(str)

    @Slot(str)
    def link(self, name: str) -> None:
        action = link_action(name)
        if action == "stop":
            self.stop()
        elif action == "ipa":
            self.pickIpaRequested.emit()  # Local file picker: only a file already on this computer
        elif action == "files":
            self.openFiles()
        elif action == "signin":
            src = self.source
            if src.signed_in and src.auth_phase == "in" and not src.relogin:
                self.openAccount()  # «Apple ID» when signed in: who, and «Выйти»
            else:
                self.openSignIn()
        elif action == "picker":
            self.openPicker()
        elif action == "find":
            self.openFind("")
        elif action == "history":
            self.openHistory()
        elif action == "settings":
            self.openSettings()
        elif action == "howto":
            path = component.howto_path()
            if path is not None:
                self.openDocRequested.emit(str(path))
            else:
                self._component_details = True
                self._refresh()
        elif action == "details":
            self._component_details = not self._component_details
            self._refresh()
        elif action == "journal":
            self.openJournal()

    @Property("QVariantMap", notify=changed)
    def history(self) -> dict[str, object]:
        if not self._history_open:
            return {
                "open": False, "rows": [], "title": "", "close": "", "placeholder": "",
                "lead": "", "spinner": "", "empty": "", "emptyLink": "", "query": "",
            }
        session = getattr(self.source, "session", None)
        busy = bool(getattr(session, "purchasesBusy", False)) if session is not None else False
        note = str(getattr(session, "purchasesNote", "") or "") if session is not None else ""
        failed = bool(note) and not busy and "обновлён" not in note
        view = history_view(
            self.source.purchase_rows(),
            signed_in=bool(self.source.signed_in),
            busy=busy,
            failed=failed,
            query=self._history_query,
            id_note=self._history_id_note,
        )
        view["open"] = self._history_open
        view["query"] = self._history_query
        return view

    @Slot(str)
    def openFind(self, query: str) -> None:
        if self.flow.running:
            return
        self._cancel_preflight()
        self.finder.openWith(query)

    @Slot()
    def openHistory(self) -> None:
        if self.flow.running:
            return
        self._cancel_preflight()
        self._history_open = True
        self._history_query = ""
        self._history_id_note = ""
        self._load_history(force=True)
        self._refresh()

    @Slot()
    def closeHistory(self) -> None:
        self._history_open = False
        self._history_query = ""
        self._history_id_note = ""
        self._refresh()

    @Slot(str)
    def setHistoryQuery(self, query: str) -> None:
        self._history_query = query
        self._refresh()

    @Slot(str, str)
    def restoreFromHistory(self, store_id: str, name: str) -> None:
        if self.flow.running or not str(store_id or "").strip():
            return
        self._history_open = False
        self._history_query = ""
        self._history_id_note = ""
        self.installFound(store_id, name)

    @Slot(str, result=str)
    def historyTarget(self, text: str) -> str:
        """Preview only local data before the user submits a pasted ID."""
        store_id = parse_store_id(text)
        if not self.source.signed_in or not store_id:
            return ""
        name = name_for_store_id(self.source.purchase_rows(), store_id)
        return f"ID {store_id} · {name or 'нет в загруженной истории'}"

    @Slot(str)
    def restoreByStoreId(self, text: str) -> None:
        """Try the usual restore for an App Store id that the history list omitted."""

        if not self.source.signed_in:
            return
        store_id = parse_store_id(text)
        if not store_id:
            self._history_id_note = ID_BAD
            self._refresh()
            return
        name = name_for_store_id(self.source.purchase_rows(), store_id) or store_id
        self.restoreFromHistory(store_id, name)

    @Property("QVariantMap", notify=changed)
    def journal(self) -> dict[str, object]:
        noun = self.source.noun or "iPhone"
        rows = self.flow.queue.rows(noun) if self._journal_open else []
        return journal_view(open_=self._journal_open, queue_rows=rows)

    @Slot()
    def openJournal(self) -> None:
        self._journal_open = True
        self._refresh()

    @Slot()
    def closeJournal(self) -> None:
        self._journal_open = False
        self._refresh()

    # -- «Файлы IPA» (0.3.2's library, 4b sheet) --------------------------------------

    @Property("QVariantMap", notify=changed)
    def files(self) -> dict[str, object]:
        from apprestore_gui.ui4b.files import export_rows, files_view, labelled_roots, library_rows, where_line

        note, busy = self.source.files_note()
        library = library_rows(self.source.library_files()) if self._files_open else []
        try:
            where = where_line([r["path"] for r in library], labelled_roots(self.source.library_roots()))
        except Exception:  # noqa: BLE001 - no line rather than a wrong one
            where = ""
        return files_view(where=where,
            open_=self._files_open, mode=self._files_mode,
            library=library,
            export=export_rows(self.source.export_apps(), self._files_chosen) if self._files_mode == "export" else [],
            note=note if self._files_open else "", busy=busy, connected=bool(self.source.connected),
        )

    @Slot()
    def openFiles(self) -> None:
        self._files_open, self._files_mode = True, "list"
        self._files_chosen = set()
        self.source.load_library()
        self._refresh()

    @Slot()
    def closeFiles(self) -> None:
        self._files_open = False
        self._files_chosen = set()
        self._refresh()

    @Slot()
    def filesExport(self) -> None:
        """Pick installed apps to download their IPA files from the App Store."""

        self._files_mode = "export"
        self._files_chosen = set()
        self.source.load_phone()
        self._refresh()

    @Slot()
    def filesBack(self) -> None:
        self._files_mode = "list"
        self._files_chosen = set()
        self._refresh()

    @Slot(str)
    def filesToggle(self, bundle_id: str) -> None:
        if bundle_id in self._files_chosen:
            self._files_chosen.discard(bundle_id)
        elif bundle_id:
            self._files_chosen.add(bundle_id)
        self._refresh()

    @Slot()
    def filesSave(self) -> None:
        if self._files_chosen:
            self.source.save_copies(sorted(self._files_chosen))
            self._files_chosen = set()
            self._files_mode = "list"
            self._refresh()

    @Slot()
    def filesPick(self) -> None:
        """«Выбрать на ПК»: the file dialog; the chosen file goes the usual IPA path."""

        self._files_open = False
        self._refresh()
        self.pickIpaRequested.emit()

    @Slot(str)
    def filesInstall(self, path: str) -> None:
        self._files_open = False
        self.installIpaFile(path)
        self._refresh()

    @Slot(str)
    def installIpaFile(self, url_or_path: str) -> None:
        """Install a local .ipa chosen by the user (QuickSession.installSaved)."""

        from pathlib import Path

        from PySide6.QtCore import QUrl

        text = str(url_or_path or "")
        path = QUrl(text).toLocalFile() if text.startswith("file:") else text
        if not path or not path.lower().endswith(".ipa") or self.flow.running:
            return
        known = next((r for r in self.source.library_files() if r.get("path") == path), {})
        try:
            size = Path(path).stat().st_size
        except OSError:
            size = None
        item = RestoreItem(
            key=f"ipa:{path}", name=str(known.get("name") or Path(path).stem),
            group=GROUP_REMOVED, action=ACTION_IPA, ipa_path=path, size_bytes=size,
            bundle_id=str(known.get("bundleId") or ""),
        )
        self._start([item])

    @Slot()
    def cancelLogin(self) -> None:
        """«Отмена»/Esc in the sheet: stop a running sign-in, then close the sheet."""

        if self.source.auth_phase in ("running", "need_code", "checking_code", "need_passphrase"):
            self.source.cancel_login()
        self.closeSignIn()

    @Slot()
    def closeSignIn(self) -> None:
        self._adding_account = False
        self._signin_open = False
        self._keychain_mode = False
        self._forced_email = ""
        self._refresh()

    # -- «Найти» and «Настройки» (02-picker §6b) ------------------------------------

    @Property(QObject, constant=True)
    def find(self) -> QObject:
        return self.finder

    @Slot()
    def openSettings(self) -> None:
        self._settings_open = True
        self._refresh()

    @Slot()
    def closeSettings(self) -> None:
        self._settings_open = False
        self._refresh()

    @Slot(bool)
    def setArchiveSearch(self, on: bool) -> None:
        """Applied at once; off = no request to the Internet Archive at all."""

        if bool(on) == self._archive_search:
            return
        self._archive_search = bool(on)
        self.archiveSearchChanged.emit(self._archive_search)
        if self.finder.open and self.finder.query:
            self.finder.search(self.finder.query)
        self._refresh()

    def _update_blocked(self) -> bool:
        return bool(
            self.flow.running or self._checking_space or self._consent
            or self.source.files_note()[1]
            or self.source.auth_phase in ("running", "checking", "need_code", "checking_code", "need_passphrase")
        )

    @Slot()
    def checkUpdates(self) -> None:
        """The old window's check (updater.check_for_update) in a worker."""

        if self._update_busy:
            return
        if self._update_blocked():
            self._update_text = "Сначала завершите текущую операцию."
            self._refresh()
            return
        self._update_busy = True
        self._update_text = UPDATE_BUSY
        check = self._update_check
        if check is None:
            from apprestore_gui import updater

            check = updater.check_for_update

        def work() -> None:
            try:
                info = check()
            except Exception:  # noqa: BLE001 - shown as «Не удалось проверить…»
                info = None
            self._updateChecked.emit(info)

        threading.Thread(target=work, daemon=True, name="ui4b-update").start()
        self._refresh()

    def _on_update_checked(self, info: object) -> None:
        self._update_busy = False
        self._update_text = update_status(info)
        self._refresh()
        if info is not None and getattr(info, "newer", False) and not self._update_blocked():
            self.updateAvailable.emit(info)

    @Property("QVariantMap", notify=changed)
    def settings(self) -> dict[str, object]:
        return settings_view(open_=self._settings_open, archive=self._archive_search,
                             update_text=self._update_text, update_busy=self._update_busy)

    # -- «Apple ID» sheet (04-auth §2a): who is signed in, «Выйти» -------------------

    @Slot()
    def openAccount(self) -> None:
        self._account_open = True
        self._signout_confirm = False
        self._refresh()

    @Slot()
    def closeAccount(self) -> None:
        self._account_open = False
        self._signout_confirm = False
        self._refresh()

    @Slot()
    def askSignOut(self) -> None:
        if self.flow.running:
            return  # inactive during installation
        self._signout_confirm = True
        self._refresh()

    @Slot()
    def cancelSignOut(self) -> None:
        self._signout_confirm = False
        self._refresh()

    @Slot()
    def confirmSignOut(self) -> None:
        self._cancel_preflight()
        if self.flow.running:
            return
        self._signout_confirm = False
        self._account_open = False
        self._signin_open = False
        self.source.sign_out()
        if self.source.signed_in:
            self._account_open = True
        else:
            self.flow.on_signed_out()
            reset_attempt_session()  # §1.14: one attempt per Apple ID session
            if self.source.auth_status.startswith("Выход выполнен не полностью"):
                self._signin_open = True
                self._adding_account = self._keychain_mode = False
        self._refresh()

    @Property("QVariantMap", notify=changed)
    def account(self) -> dict[str, object]:
        view = account_view(
            open_=self._account_open,
            confirm=self._signout_confirm,
            email=self.source.account_email,
            running=self.flow.running,
            accounts=self.source.accounts(),
        )

        if self.source.auth_status.startswith(("Дождитесь", "Не удалось открыть хранилище")):
            view["signOutHint"] = self.source.auth_status
        return view

    @Property("QVariantMap", notify=changed)
    def signIn(self) -> dict[str, object]:
        """Sign-in sheet: phase "out" (email + password) or "need_code" (2FA).

        After a successful sign-in the sheet closes and the home screen shows
        «Выбрать и вернуть» again; nothing restarts by itself.
        """

        return signin_view(
            open_=self._signin_open,
            phase="out" if self._adding_account else self.source.auth_phase or "out",
            status="" if self._adding_account else self.source.auth_status,
            email=self._forced_email if self._adding_account else self._forced_email or self.source.account_email,
            relogin=not self._adding_account and bool(self.source.relogin or self.flow.needs_signin or self.flow._relogin_for_store is not None),
            keychain=self._keychain_mode,
        )

    @Slot(str, str)
    def login(self, email: str, password: str) -> None:
        self._keychain_mode = False
        self._adding_account = False
        self.source.login(email, password)

    @Slot(str)
    def unlock(self, passphrase: str) -> None:
        """Forward the separate local keychain password; never store it in QML."""

        if not passphrase:
            return
        self._keychain_mode = True
        self.source.unlock(passphrase)

    @Slot(str, result=str)
    def codeDigits(self, text: str) -> str:
        return code_digits(text)

    @Slot(result=str)
    def clipboardText(self) -> str:
        from PySide6.QtGui import QGuiApplication

        board = QGuiApplication.clipboard()
        return board.text() if board is not None else ""

    @Slot(str)
    def submitCode(self, code: str) -> None:
        self.source.submit_code(code)


WRONG_PASSWORD_PREFIX = "Apple не приняла пароль"


def signin_view(
    *, open_: bool, phase: str, status: str, email: str, relogin: bool, keychain: bool = False
) -> dict[str, object]:
    """Texts of the sign-in sheet (Ника, часть 4 §2). Pure: tested without Qt."""

    from apprestore_gui.auth_pty import CODE_HINT, WRONG_CODE_TEXT

    # auth-code: the prompt is up (need_code) or the code was sent and Apple is
    # answering (checking_code: button busy «Проверяем…», field locked)
    checking = phase == "checking_code"
    code = phase == "need_code" or checking
    wrong_code = status == WRONG_CODE_TEXT  # auth-code-wrong → the password form
    error = status if (
        status.startswith((WRONG_PASSWORD_PREFIX, "Выход выполнен не полностью", "Не удалось подтвердить")) or wrong_code
    ) else ""
    if keychain:
        title = "Открыть связку ключей"
        sub = (
            "Введите локальный пароль связки. Это <b>не пароль Apple ID</b>: "
            "при первом входе задайте надёжный пароль связки. После выхода или смены аккаунта используйте прежний."
        )
    elif code:
        title = "Код подтверждения"
        sub = "Apple отправила код на ваши устройства: iPhone, iPad или Mac. Введите 6 цифр."
    elif relogin:
        title = "Войдите заново"
        sub = "Apple закрыла сессию. Так бывает раз в несколько недель, с аккаунтом всё в порядке."
    else:
        title = "Вход в Apple ID"
        sub = "Нужен для удалённых из App Store приложений: они скачиваются на <b>ваш</b> Apple ID."
    return {
        "open": open_,
        "phase": phase,
        "busy": phase in ("running", "checking") or checking,
        "code": code,
        "keychain": bool(keychain),
        "status": "" if (error or code) else status,
        "error": error,
        "email": email,
        # in the re-login sheet the address is fixed: same account (Ника #5)
        "emailReadOnly": bool(relogin and email),
        "title": title,
        "sub": sub,
        "codeHint": CODE_HINT,
        # the same quiet hint under the field and under the auth-code-wrong error
        "hint": CODE_HINT if (code or wrong_code) else "",
        "codePlaceholder": "Код из 6 цифр",  # Windows: one plain field instead of cells
        "fine": (
            "Пароль связки нужен только на этом компьютере. Он остаётся в памяти до выхода или закрытия AppRestore."
            if keychain else LOGIN_NOTICE
        ),
        "go": (
            "Открываем…" if phase == "running" else "Открыть"
        ) if keychain else (("Проверяем…" if checking else "Подтвердить") if code else "Войти"),
    }


def account_view(
    *, open_: bool, confirm: bool, email: str, running: bool,
    accounts: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    """«Apple ID» sheet and the «Выйти из Apple ID?» confirmation (04-auth §2a).
    The address is shown in full (ElideMiddle in QML when it does not fit).
    Other saved Apple IDs are listed here; the home screen does not offer a switch."""

    rows = list(accounts or [])
    active = next((row for row in rows if row.get("active")), None)
    others = [
        {
            "email": str(row.get("email") or ""),
            "devices": str(row.get("devices") or ""),
            "saved": bool(row.get("saved")),
        }
        for row in rows
        if row.get("email") and not row.get("active")
    ]
    return {
        "open": bool(open_),
        "title": "Apple ID",
        "close": "Закрыть",
        "label": "Вошли как",
        "email": email,
        "devices": str((active or {}).get("devices") or ""),
        "others": others,
        "addAccount": "Добавить Apple ID",
        "switchEnabled": not running,
        "fine": "Пароль для входа отправляется в Apple. В связке ключей сохраняются токен сессии и данные аккаунта.",
        "signOut": "Выйти",
        "signOutEnabled": not running,
        "signOutHint": "Дождитесь конца установки" if running else "",
        "confirm": bool(confirm and open_ and not running),
        "confirmTitle": "Выйти из Apple ID?",
        "confirmText": "Локальная сессия этого Apple ID, привязки устройств и список покупок будут удалены. Приложения на iPhone, файлы IPA и другие аккаунты останутся.",
        "confirmGo": "Выйти",
        "confirmCancel": "Отмена",
    }


def code_digits(text: str) -> str:
    """Pasted 2FA code: digits only, at most 6 («482 913», «482-913» → 482913)."""

    return "".join(ch for ch in str(text or "") if ch.isdigit())[:6]


def is_on(check: str) -> bool:
    return check == CHECK_ON
