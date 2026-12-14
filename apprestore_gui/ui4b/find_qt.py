"""The «Найти» sheet controller (QObject over :class:`ui4b.find.FindState`).

Order (02-picker §6b): the built-in list answers at once (no network); App
Store + purchases run in a worker; the Internet Archive runs only after them,
only if all of that is empty, only when «Искать в архиве» is on, in its own
thread with a spinner. A new query drops late answers of the old one.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot

from .frequent import load as load_frequent
from .find import (
    ARCHIVE_TIMEOUT_S, PLACEHOLDER, TITLE, FindState, banner as banner_view, Hit, hit_from, load_module, min_confidence, run_delisted,
)
from apprestore_core.delisted_attempt import is_attempt_status, record_prices, status_value

from .search import SEARCH_HINT, search_store


def _thread(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="ui4b-find").start()


class Find4b(QObject):
    changed = Signal()
    #: only the banner (network / sign-in): the rows are not re-read, so the
    #: list keeps its scroll position when the user signs in
    bannerChanged = Signal()
    _storeDone = Signal(int, object, object, object)  # gen, rows, offers, statuses
    _storeRowsReady = Signal(int, object)  # show results before slower metadata
    _archiveDone = Signal(int, object, bool, object, object)  # gen, hits, down, statuses, offers

    def __init__(
        self,
        source: Any,
        *,
        archive_enabled: Callable[[], bool],
        install: Callable[[str, str, str], None],
        open_settings: Callable[[], None],
        sign_in: Callable[[], None] = lambda: None,
        component_missing: Callable[[], bool] = lambda: False,
        rejected: Callable[[], set[str]] = set,
        delisted: Callable[[str, bool], tuple[list[Any], bool]] | None = None,
        spawn: Callable[[Callable[[], None]], None] = _thread,
        module: Any | None = None,
        timeout_s: float = ARCHIVE_TIMEOUT_S,
        frequent: Callable[[], list[dict[str, str]]] | None = None,
    ) -> None:
        super().__init__()
        self.source = source
        self._archive_enabled = archive_enabled
        self._install = install
        self._open_settings = open_settings
        self._sign_in = sign_in
        source_changed = getattr(source, "changed", None)
        if source_changed is not None and hasattr(source_changed, "connect"):
            source_changed.connect(self._on_source_changed)
        self._was_offline: bool | None = None
        self._component_missing = component_missing
        self._rejected = rejected
        self._module = module if module is not None else (None if delisted else load_module())
        self.set_delisted(delisted or (lambda q, net: run_delisted(q, net, self._module)))
        #: no delisted_search vendored → no built-in list and no archive
        self._has_delisted = delisted is not None or self._module is not None
        self._frequent = frequent if frequent is not None else load_frequent
        self._spawn = spawn
        self._timeout_ms = int(timeout_s * 1000)
        self.state = FindState(min_confidence=min_confidence(self._module))
        self._open = False
        self._account = self._signed_in_account()
        self._gen = 0
        self._storeDone.connect(self._on_store)
        self._storeRowsReady.connect(self._on_store_rows)
        self._archiveDone.connect(self._on_archive)

    def set_delisted(self, raw: Callable[[str, bool], tuple[list[Any], bool]]) -> None:
        """The search_delisted adapter (tests and screenshots pass a fake)."""

        def normalised(query: str, net: bool) -> tuple[list[Hit], bool]:
            hits, down = raw(query, net)
            out = [h if isinstance(h, Hit) else hit_from(h) for h in hits or []]
            return [h for h in out if h is not None], bool(down)

        self._delisted = normalised
        self._has_delisted = True

    # -- QML -----------------------------------------------------------------------

    @Property(bool, notify=changed)
    def open(self) -> bool:
        return self._open

    @Property(str, notify=changed)
    def query(self) -> str:
        return self.state.query

    def signed_in(self) -> bool:
        """A usable session: signed in and Apple did not ask to sign in again."""

        return bool(getattr(self.source, "signed_in", False)) and not bool(getattr(self.source, "relogin", False))

    @Property("QVariantMap", notify=bannerChanged)
    def banner(self) -> dict[str, str]:
        return banner_view(online=bool(self.source.online), signed_in=self.signed_in())

    def _signed_in_account(self) -> str:
        if not bool(getattr(self.source, "signed_in", False)):
            return ""
        return str(getattr(self.source, "account_email", "") or "").strip().casefold()

    def _on_source_changed(self) -> None:
        previous, self._account = self._account, self._signed_in_account()
        if previous and self._account != previous:
            # Drop prior purchases, bundle IDs and in-flight replies, including
            # when a different Apple ID becomes active without a sign-out.
            self.state = FindState(min_confidence=self.state.min_confidence)
            self.close()
        self.bannerChanged.emit()
        offline = not self.source.online
        if self._open and self._was_offline is not None and offline != self._was_offline:
            self.state.offline = offline  # rows enabled/disabled follow the network
            self.changed.emit()
        self._was_offline = offline

    @Property("QVariantMap", notify=changed)
    def view(self) -> dict[str, object]:
        v = self.state.view()
        v.update(title=TITLE, hint=SEARCH_HINT, placeholder=PLACEHOLDER, close="Закрыть")
        return v

    @Slot(str)
    def openWith(self, query: str) -> None:
        self._open = True
        self.search(query)

    @Slot()
    def close(self) -> None:
        self._open = False
        self._gen += 1  # late answers are dropped
        self.changed.emit()

    @Slot(str)
    def search(self, query: str) -> None:
        """QML calls this after a 250 ms pause in typing."""

        self._gen += 1
        gen = self._gen
        st = self.state
        st.reset(query)
        st.offline = not self.source.online
        self._was_offline = st.offline
        st.archive_enabled = bool(self._archive_enabled())
        st.archive_available = self._has_delisted
        st.component_missing = bool(self._component_missing())
        st.rejected = set(self._rejected())
        st.owned = self.source.owned_store_ids() if self.signed_in() else None
        if ("@" in query or "://" in query) and st.words:
            # Never forward an unrelated URL (including its query parameters)
            # or pasted email to public search or to the archive.
            st.invalid_query = st.store_done = st.offers_done = True
            self.changed.emit()
            return
        if not query.strip():
            # «Часто ищут»: the vetted list; the usual status button needs the owned
            # set, region_probe and the public lookup — read in the background
            st.frequent = self._frequent()
            st.store_done = True
            self.changed.emit()
            ids = [r["storeId"] for r in st.frequent]
            if ids and not st.offline:
                source = self.source
                owned_now = set(st.owned or ())

                def lookups() -> None:
                    if gen != self._gen:
                        return
                    statuses = source.store_statuses(ids)
                    if gen != self._gen:
                        return
                    offers = source.store_offers([i for i in ids if i not in owned_now])
                    if gen != self._gen:
                        return
                    record_prices({k: (v or {}).get("price") for k, v in dict(offers or {}).items()})
                    self._storeDone.emit(gen, [], offers, statuses)

                self._spawn(lookups)
            else:
                st.offers_done = True
            return
        st.builtin = [h for h in self._delisted(query, False)[0] if h.origin != "wayback"]  # instant
        purchases = self.source.purchase_rows() if self.signed_in() else []
        # Cached purchases are available immediately, even on a slow connection.
        st.store = search_store(query, purchases, itunes_search=lambda *a, **k: [],
                                itunes_lookup=lambda *a, **k: None)
        self.changed.emit()
        source, offline = self.source, st.offline
        owned = set(st.owned or ())
        builtin_ids = [h.store_id for h in st.builtin]

        def work() -> None:
            if gen != self._gen:
                return
            if offline:  # purchases from the cache only, no App Store
                rows = search_store(query, purchases, itunes_search=lambda *a, **k: [],
                                    itunes_lookup=lambda *a, **k: None)
                self._storeDone.emit(gen, rows, {}, {})
                return
            rows = source.search_store(query, purchases)
            if gen != self._gen:
                return
            self._storeRowsReady.emit(gen, rows)
            statuses = source.store_statuses(builtin_ids) if builtin_ids else {}
            if gen != self._gen:
                return
            ids = [str(r.get("storeId")) for r in rows] + builtin_ids
            offers = source.store_offers([i for i in dict.fromkeys(ids) if i not in owned])
            if gen != self._gen:
                return
            record_prices({k: (v or {}).get("price") for k, v in dict(offers or {}).items()})
            self._storeDone.emit(gen, rows, offers, statuses)

        self._spawn(work)

    @Slot(str, str)
    def install(self, store_id: str, name: str) -> None:
        if not self.source.online or not store_id:
            return
        if not self.signed_in():
            # 02-picker §6b, Лена R3: open the sign-in sheet over these results; after
            # signing in nothing continues by itself — the user presses «Поставить» again
            self._sign_in()
            return
        self._open = False
        self._gen += 1
        self.changed.emit()
        status = self.state.statuses.get(store_id)
        flag = status_value(status) if is_attempt_status(status) else ""
        self._install(store_id, name, flag)

    @Slot()
    def signIn(self) -> None:
        """«Войти» in the banner."""

        self._sign_in()

    @Slot()
    def openSettings(self) -> None:
        self._open_settings()

    # -- answers ---------------------------------------------------------------------

    def _on_store_rows(self, gen: int, rows: object) -> None:
        if gen != self._gen:
            return
        self.state.store = list(rows or [])
        self.state.store_done = True
        self.changed.emit()

    def _on_store(self, gen: int, rows: object, offers: object, statuses: object) -> None:
        if gen != self._gen:
            return
        st = self.state
        st.store = list(rows or [])  # type: ignore[call-overload]
        st.offers.update(dict(offers or {}))  # type: ignore[call-overload]
        st.statuses.update(dict(statuses or {}))  # type: ignore[call-overload]
        st.store_done = st.offers_done = True
        if st.wants_archive():
            self._start_archive(gen)
        self.changed.emit()

    def _start_archive(self, gen: int) -> None:
        st = self.state
        st.archive_state, st.archive_asked = "busy", True
        query, source = st.query, self.source
        owned = set(st.owned or ())

        def work() -> None:
            if gen != self._gen:
                return
            hits, down = self._delisted(query, True)
            if gen != self._gen:
                return
            ids = [h.store_id for h in hits]
            statuses = source.store_statuses(ids) if ids else {}
            if gen != self._gen:
                return
            offers = source.store_offers([i for i in ids if i not in owned]) if ids else {}
            if gen != self._gen:
                return
            record_prices({k: (v or {}).get("price") for k, v in dict(offers or {}).items()})
            self._archiveDone.emit(gen, hits, bool(down), statuses, offers)

        QTimer.singleShot(self._timeout_ms, lambda: self._archive_timeout(gen))
        self._spawn(work)

    def _archive_timeout(self, gen: int) -> None:
        if gen == self._gen and self.state.archive_state == "busy":
            self.state.archive_state = "down"
            self.changed.emit()

    def _on_archive(self, gen: int, hits: object, down: bool, statuses: object, offers: object) -> None:
        st = self.state
        if gen != self._gen or st.archive_state != "busy":
            return  # a newer query, or the spinner already gave up
        st.archive = [h for h in (hits or []) if h.origin == "wayback"]  # type: ignore[union-attr]
        st.statuses.update(dict(statuses or {}))  # type: ignore[call-overload]
        st.offers.update(dict(offers or {}))  # type: ignore[call-overload]
        st.archive_state = "down" if down else "done"
        self.changed.emit()
