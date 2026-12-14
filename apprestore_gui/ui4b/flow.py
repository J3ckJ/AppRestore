"""Runs the restore queue through the existing services, one app at a time.

Order of a run: free space is checked on the device first (blocked when the
known sizes alone do not fit), then every chosen app goes through the path the
old window uses:

* offloaded → ``QuickSession.restore`` (iOS redownload, IPA fallback);
* removed from the App Store → ``QuickSession.installStore`` → license gate
  (``apprestore_core.license_gate.run_with_free_license``: read-only attempt,
  price 0 in the account's country, 5/day + 15 total, journal);
* local IPA → ``QuickSession.installSaved``.

When Apple wants the user again (expired session, any ipatool session code)
the run stops and is dropped: nothing waits to resume.

-128 «Account Not In This Store» (``ErrorCode.STORE_MISMATCH``) is not a
session problem: the run is dropped too and the home screen shows «Магазин
не совпал» with «На главный» / «Войти заново». Whether the user already signed
in again with this account after a -128 is kept only in memory; a second -128
then says the app is not available in that country (no sign-in button).
After «Войти заново» / a fresh sign-in the user lands on the home screen and
presses «Вернуть» again (Ника/Лена: no auto-continue, no «продолжим
автоматически»).

No Qt here: :class:`Backend` is whatever performs those calls.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Protocol

from apprestore_core.ipatool_api import MESSAGES_RU, SESSION_CODES, ErrorCode, classify_error
from apprestore_core.license_gate import is_limit_refusal, is_needs_patched, is_store_mismatch, is_store_refusal

from apprestore_gui.ui4b.catalog import ACTION_IPA, ACTION_OFFLOADED, ACTION_STORE, RestoreItem
from apprestore_gui.ui4b.queue import LIMIT_ERROR, RestoreQueue
from apprestore_gui.ui4b.component import COMPONENT_NOTE
from apprestore_gui.ui4b.space import DeviceSpace, SpacePlan, plan_space


_SESSION_TEXTS = tuple(MESSAGES_RU[code].casefold() for code in SESSION_CODES if code in MESSAGES_RU)


def needs_signin(text: str) -> bool:
    """The failure means «sign in again», not «this app did not work»."""

    if not text or is_store_mismatch(text):
        return False  # -128 has its own screen
    if classify_error(text) in SESSION_CODES:
        return True
    folded = text.casefold()
    return any(message in folded for message in _SESSION_TEXTS) or "войдите заново" in folded


#: Session-only row mark (memory, never on disk): «Что вернуть» and «Найти».
APPLE_REJECTED_NOTE = "Apple отказала в выдаче"


def is_apple_rejected(text: str) -> bool:
    """ErrorCode.APPLE_REJECTED (2040 and other explicit refusals) — not -128,
    which has its own two-step path (STORE_MISMATCH)."""

    if not text or is_store_mismatch(text) or is_limit_refusal(text) or is_needs_patched(text):
        return False
    from apprestore_gui.errors import STORE_REFUSED_TEXT

    folded = text.casefold()
    return (
        STORE_REFUSED_TEXT.casefold() in folded
        or MESSAGES_RU[ErrorCode.APPLE_REJECTED].casefold() in folded
        or classify_error(text) is ErrorCode.APPLE_REJECTED
        or is_store_refusal(text)
    )


class Backend(Protocol):
    def restore_offloaded(self, keys: list[str], **context: object) -> bool | None: ...

    def install_store(self, store_id: str, **context: object) -> bool | None: ...

    def install_ipa(self, path: str, **context: object) -> bool | None: ...


class RestoreFlow:
    def __init__(self, backend: Backend, on_change: Callable[[], None] = lambda: None) -> None:
        self.backend = backend
        self.queue = RestoreQueue()
        self.on_change = on_change
        self.last_plan: SpacePlan | None = None
        self._offloaded_ok = False
        self._started: set[str] = set()
        #: The run was dropped because Apple wants the user to sign in again.
        self.needs_signin = False
        self._account: tuple[bool, str, bool] | None = None
        self.account_email = ""
        #: "" | "mismatch" (first -128) | "unavailable" (-128 again after signing in again)
        self.store_problem = ""
        #: NEEDS_PATCHED_BUILD / PREFLIGHT_BLOCKED seen in this program run (sticky).
        self.component_blocked = False
        self.store_problem_app = ""
        #: full name for «{Полное имя}» (error-apple-rejected)
        self.store_problem_name = ""
        #: store ids Apple refused in this program run (memory only; «Apple отказала в выдаче»)
        self.apple_rejected: set[str] = set()
        self._relogin_for_store: str | None = None
        self._relogged_for_store: set[str] = set()

    @property
    def running(self) -> bool:
        return self.queue.active

    def begin(
        self, items: Iterable[RestoreItem], space: DeviceSpace, skipped: dict[str, list[str]] | None = None
    ) -> SpacePlan:
        """Check space with fresh numbers; start only when it is not over."""

        unique: dict[str, RestoreItem] = {}
        for item in items:
            if item.selectable and item.key:
                unique.setdefault(item.key, item)
        chosen = list(unique.values())
        plan = plan_space(chosen, space)
        self.last_plan = plan
        if plan.blocked or self.queue.active:
            self.on_change()
            return plan
        self._offloaded_ok = False
        self._started = set()
        self.needs_signin = False
        self.queue.start(chosen, skipped)
        self._kick()
        self.on_change()
        return plan

    def _kick(self) -> None:
        entry = self.queue.current()
        if entry is None or self.queue.stopped:
            return
        item = entry.item
        if item.key in self._started:
            return
        self._started.add(item.key)
        context: dict[str, object] = {}
        if item.expected_udid:
            context["expected_udid"] = item.expected_udid
        if item.expected_account:
            context["expected_account"] = item.expected_account
        if item.action == ACTION_OFFLOADED:
            # One worker per item. Stop can take effect before the next dispatch.
            self._offloaded_ok = False
            accepted = self.backend.restore_offloaded([item.key], **context)
        elif item.action == ACTION_STORE:
            if item.expected_country:
                context["expected_country"] = item.expected_country
            if item.bundle_id:
                context["expected_bundle_id"] = item.bundle_id
            if item.license_allowed:
                context["acquire"] = True
            accepted = self.backend.install_store(item.store_id, **context)
        elif item.action == ACTION_IPA:
            if item.bundle_id:
                context["expected_bundle_id"] = item.bundle_id
            accepted = self.backend.install_ipa(item.ipa_path, **context)
        else:
            accepted = False
        if accepted is False and self.queue.current() is entry:
            self.queue.stop()
            self.queue.settle(item.key, False, "Устройство или аккаунт изменились либо идёт другая операция.")

    def on_progress(self, percent: int, text: str) -> None:
        self.queue.progress(percent, text)
        self.on_change()

    def on_app_restored(self, key: str) -> None:
        entry = self.queue.current()
        if entry and entry.item.action == ACTION_OFFLOADED and entry.item.key == key:
            # Wait for restoreSettled, which releases the worker's busy flag.
            self._offloaded_ok = True

    def on_restore_settled(self, errors: str) -> None:
        entry = self.queue.current()
        if entry is None or entry.item.action != ACTION_OFFLOADED:
            return
        if needs_signin(errors):
            self.interrupt_for_signin()
            return
        ok = self._offloaded_ok and not errors
        self.queue.settle(entry.item.key, ok, errors or "Установка не подтвердилась")
        self._kick()
        self.on_change()

    def on_install_settled(self, store_id: str, ok: bool, text: str) -> None:
        entry = self.queue.current()
        if not entry or not store_id or entry.item.action not in (ACTION_STORE, ACTION_IPA):
            return
        expected = entry.item.ipa_path if entry.item.action == ACTION_IPA else entry.item.store_id
        if store_id != expected:
            return
        if not ok and self.queue.entries and is_store_mismatch(text):
            self.interrupt_for_store_mismatch(entry.item.label if entry else "")
            return
        if not ok and self.queue.entries and is_apple_rejected(text):
            self.interrupt_for_apple_rejected(store_id, entry.item if entry else None)
            return
        if not ok and self.queue.entries and needs_signin(text):
            self.interrupt_for_signin()
            return
        if not ok and is_limit_refusal(text):
            # acquire_and_record said no: the app goes to «не хватило лимита»,
            # the others continue (already bought ones still install).
            text = LIMIT_ERROR
        if not ok and is_needs_patched(text):
            # NEEDS_PATCHED_BUILD / PREFLIGHT_BLOCKED mid-run: no error screen;
            # the controller switches home to needs-component, others go on.
            self.component_blocked = True
            text = COMPONENT_NOTE
        self.queue.settle(store_id, ok, text)
        self._kick()
        self.on_change()

    def on_signed_out(self) -> None:
        """«Выйти»: forget everything about the account kept in memory, incl.
        the -128 «already signed in again» mark (Лена: memory only)."""

        self._relogin_for_store = None
        self._relogged_for_store.clear()
        self.apple_rejected.clear()
        self.store_problem = ""
        self.store_problem_app = ""
        self.account_email = ""

    def stop(self) -> None:
        self.queue.stop()
        self.on_change()

    def interrupt_for_signin(self) -> None:
        """Drop the run: no queue, no done screen, nothing kept to resume."""

        self.queue = RestoreQueue()
        self._offloaded_ok = False
        self._started = set()
        self.needs_signin = True
        self.on_change()

    def on_signed_in(self) -> None:
        """Back on the home screen; the user presses «Вернуть» again."""

        changed = self.needs_signin or bool(self.store_problem)
        if self._relogin_for_store is not None:
            if not self._relogin_for_store or self._relogin_for_store == self.account_email.casefold():
                self._relogged_for_store.add(self.account_email.casefold())
            self._relogin_for_store = None
        self.needs_signin = False
        self.store_problem = ""
        self.store_problem_app = ""
        if changed:
            self.on_change()

    def interrupt_for_store_mismatch(self, app: str = "") -> None:
        """-128: drop the run; nothing is retried by itself."""

        self.queue = RestoreQueue()
        self._offloaded_ok = False
        self._started = set()
        relogged = self.account_email.casefold() in self._relogged_for_store
        self.store_problem = "unavailable" if relogged else "mismatch"
        self.store_problem_app = app
        self.on_change()

    def interrupt_for_apple_rejected(self, store_id: str, item: RestoreItem | None) -> None:
        """Apple refused (2040…): drop the run, no retry, no sign-in offer; the app
        is marked for this session only. Not a region problem: no group change."""

        self.queue = RestoreQueue()
        self._offloaded_ok = False
        self._started = set()
        if store_id:
            self.apple_rejected.add(str(store_id))
        self.store_problem = "rejected"
        self.store_problem_app = item.label if item else ""
        self.store_problem_name = item.name if item else ""
        self.on_change()

    def store_relogin_requested(self) -> None:
        """«Войти заново» on the -128 screen: remember for whom (memory only)."""

        self._relogin_for_store = self.account_email.casefold()

    def dismiss_store_problem(self) -> None:
        """«На главный»."""

        self.store_problem = ""
        self.store_problem_app = ""
        self._relogin_for_store = None
        self.on_change()

    def observe_account(self, signed_in: bool, auth_phase: str = "", relogin: bool = False, email: str = "") -> None:
        """Follow QuickSession's account state.

        ``relogin`` (expired session) during a run drops it; a fresh sign-in
        (signed out → in, auth phase → ``in``, or relogin cleared) only clears
        the flag. Nothing is started from here.
        """

        before = self._account
        self._account = (bool(signed_in), auth_phase, bool(relogin))
        if email:
            if self.account_email and self.account_email.casefold() != email.casefold():
                self.apple_rejected.clear()
                self.store_problem = ""
                self.store_problem_name = ""
                self.store_problem_app = ""
            self.account_email = email
        if relogin and self.queue.active:
            self.interrupt_for_signin()
        if before is None:
            return
        was_signed, was_phase, was_relogin = before
        fresh = (
            (signed_in and not was_signed)
            or (auth_phase == "in" and was_phase not in ("", "in"))
            or (was_relogin and not relogin and signed_in)
        )
        if fresh and not relogin:
            self.on_signed_in()
