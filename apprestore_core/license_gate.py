"""Shared license decision for explicit, account-bound free acquisitions.

Downloads always run without a purchase. Only a clear missing-license
response can proceed to a fresh price and account check. An unknown or
nonzero price, conflicting app identity, or stale account stops the request.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

from .account_state import session_lock
from .command import CommandError
from .error_signal import (
    _AUTH,
    _LICENSE,
    _NETWORK,
    _REGION,
    _UNAVAILABLE,
    is_license_missing,
)
from .ipa import validate_bundle_id
from .ipatool_api import MESSAGES_RU, ErrorCode, classify_error
from .license_guard import (
    DEFAULT_DAILY_LIMIT,
    DEFAULT_TOTAL_LIMIT,
    default_journal_path,
)
from .license_journal import (
    ACQUIRED_DOWNLOAD_FAILED,
    PreflightBlocked,
    PurchaseRefused,
    Verdict,
    acquire_and_record,
    update_status,
)
from .purchase_grant import _mint
from .service import AppRestoreError, DownloadLicenseMissing
from .storefronts import account_country, country_from_storefront

T = TypeVar("T")

#: Ника 01 §… / 02 §5.3 (Лена): one notice for every license; no «бесплатно» on the license path.
LICENSE_NOTICE = "Приложение будет добавлено на ваш Apple ID, если Apple его выдаст."
REGION_NOTICE = LICENSE_NOTICE  # §1.14 path: the same text
_NOT_OWNED = "Этого приложения нет на вашем Apple ID (нет лицензии)"
UNKNOWN_COUNTRY_TEXT = (
    f"{_NOT_OWNED}. Не удалось определить страну аккаунта Apple ID, поэтому "
    "цену проверить нельзя и лицензию не берём. Обновите ipatool "
    "(или AppRestore): нужна сборка, где «auth info» показывает страну."
)

# Apple (or ipatool before sending anything) said no: no transaction happened.
_EXPLICIT_REFUSAL = _AUTH + _REGION + _UNAVAILABLE + _LICENSE + (
    "failed to purchase app: paid app",
    "purchasing paid apps",
    "paid app",
    "app not found",
    "failed to find",
    "is not installed",
    "command not found",
    "subscription",
)


#: Apple answered and said no (casefolded substrings / regex).
_STORE_REFUSAL = (
    "purchase of this item is not currently available",
    "not currently available",
)
#: failureType / FailureType with a numeric code, or a customerMessage field:
#: only Apple's own answer carries these.
_STORE_REFUSAL_FIELD = re.compile(r"failuretype\W{0,4}-?\d+|customermessage")
#: The app is not sold in the Apple ID's store (failureType -128).
_STORE_MISMATCH = ("account not in this store",)
#: A bare 2040 counts only inside ipatool's purchase failure line.
_BARE_2040 = re.compile(r"\b2040\b")


#: Short text (Макс's MESSAGES_RU); the 4b screen shows it as its lead.
STORE_MISMATCH_SHORT = MESSAGES_RU[ErrorCode.STORE_MISMATCH]
#: Shown for "Account Not In This Store" in the CLI and the old window: the
#: sign-in's store differs from the Apple ID's country (no VPN/region advice).
STORE_MISMATCH_TEXT = f"{STORE_MISMATCH_SHORT} Выйдите из аккаунта и войдите заново."
STORE_MISMATCH_CLI_HINT = (
    "Подсказка: apprestore auth --revoke, затем apprestore auth --email <ваш Apple ID>"
)
#: The gate's preflight refusal on an ipatool without AppRestore's patches.
NEEDS_PATCHED_IPATOOL_TEXT = MESSAGES_RU[ErrorCode.NEEDS_PATCHED_BUILD]


def is_needs_patched(message: str) -> bool:
    """NEEDS_PATCHED_BUILD / PREFLIGHT_BLOCKED text (the GUI → needs-component)."""

    return NEEDS_PATCHED_IPATOOL_TEXT.casefold() in (message or "").casefold()
#: Start of refusal_text() for the limit: front ends match it to list the app
#: under «не хватило лимита».
LIMIT_REFUSAL_TEXT = "Лимит лицензий исчерпан"
_OLD_LIMIT_REFUSAL_TEXT = "Лимит бесплатных лицензий исчерпан"  # still recognised


def is_limit_refusal(message: str) -> bool:
    """The gate refused because the 5/24 h or 15 total limit is used up."""

    folded = (message or "").casefold()
    return LIMIT_REFUSAL_TEXT.casefold() in folded or _OLD_LIMIT_REFUSAL_TEXT.casefold() in folded


def is_store_mismatch(message: str) -> bool:
    """Apple's -128 «Account Not In This Store» (Макс: ErrorCode.STORE_MISMATCH).

    Not a session problem and not a transport one: the storefront of the saved
    sign-in differs from the Apple ID's country. A refusal: no journal line.
    """

    text = (message or "").casefold()
    if STORE_MISMATCH_SHORT.casefold() in text or any(hint in text for hint in _STORE_MISMATCH):
        return True
    return classify_error(message or "") is ErrorCode.STORE_MISMATCH


def is_store_refusal(message: str) -> bool:
    """True when Apple explicitly refused the purchase (case-insensitive)."""

    text = (message or "").casefold()
    if any(hint in text for hint in _STORE_REFUSAL) or is_store_mismatch(message):
        return True
    if _STORE_REFUSAL_FIELD.search(text):
        return True
    return "failed to purchase" in text and bool(_BARE_2040.search(text))


class LicenseDenied(AppRestoreError):
    """The gate refused before anything was sent to Apple."""

    def __init__(self, message: str, verdict: Verdict | None = None) -> None:
        super().__init__(message)
        self.verdict = verdict


def journal_path() -> Path:
    """Shared with bench: ``license_guard.default_journal_path()``."""

    return default_journal_path()


def lookup_offer(store_id: str, countries: tuple[str, ...]) -> dict[str, object] | None:
    """Price lookup in the given countries only: no fallback list for prices."""

    from .catalog import OfferUnavailable, lookup_itunes_offer

    if not countries:
        return None
    try:
        return lookup_itunes_offer(store_id, countries=tuple(countries), explain=True)
    except OfferUnavailable as exc:
        raise LicenseDenied(str(exc)) from None


def refusal_text(verdict: Verdict) -> str:
    reason = verdict.reason.casefold()
    if "платное" in reason:
        return f"{_NOT_OWNED}. Это платное приложение: на платные AppRestore лицензию не берёт."
    if "цена" in reason:
        return (
            f"{_NOT_OWNED}. Apple не показывает его цену "
            "(возможно, оно снято), поэтому лицензию не берём."
        )
    if "лимит" in reason:
        return (
            f"{LIMIT_REFUSAL_TEXT}: "
            f"за сутки {verdict.used_today}/{DEFAULT_DAILY_LIMIT}, "
            f"всего {verdict.used_total}/{DEFAULT_TOTAL_LIMIT}. "
            "Это приложение пока не добавляем."
        )
    return f"{_NOT_OWNED}. Лицензию не берём: {verdict.reason}."


def purchase_outcome(exc: BaseException) -> str:
    """``refused`` (Apple clearly said no) or ``uncertain`` (may have gone through)."""

    if isinstance(exc, LicenseDenied):
        return "refused"
    text = str(exc).casefold()
    if any(fragment in text for fragment in ("purchase response unconfirmed", "eof", "connection reset", "broken pipe", "request failed")):
        return "uncertain"
    if isinstance(exc, CommandError) and "command not found" in text:
        return "refused"
    if isinstance(exc, CommandError):
        return "uncertain"  # timeout or a broken run: the answer was lost
    # Apple's own "no" (HTTP 200 with failureType/customerMessage, e.g. 2040
    # "Purchase of this item is not currently available"). ipatool spells the
    # field FailureType in some places, so everything is matched casefolded.
    if is_store_refusal(text):
        return "refused"
    # ipatool wraps every purchase error, network ones included, in
    # "failed to purchase item ...": a transport failure means the answer was
    # lost, so it is uncertain even with that prefix.
    if any(hint in text for hint in _NETWORK):
        return "uncertain"
    if any(hint in text for hint in _EXPLICIT_REFUSAL if not hint.isdigit()) or re.search(r"\b(?:2059|9610)\b", text):
        return "refused"
    return "uncertain"


class _AlreadyOwned(PurchaseRefused):
    """No new acquisition, retry the read-only download without charging a slot."""


def _live_profile(tools: Any, expected: str) -> tuple[str, str]:
    try:
        info = tools.ipatool_auth_info() or {}
        country = account_country(info)
        raw_storefront = info.get("storeFront")
        storefront = country_from_storefront(raw_storefront)
        raw_email = info.get("email")
        email = raw_email.strip().lower() if isinstance(raw_email, str) else ""
    except Exception as exc:
        raise LicenseDenied("Не удалось проверить активный Apple ID.") from exc
    if not country or (raw_storefront and country != storefront):
        raise LicenseDenied(UNKNOWN_COUNTRY_TEXT)
    if not email or (expected and email != expected):
        raise LicenseDenied("Не удалось подтвердить выбранный Apple ID. Войдите заново.")
    return email, country


def run_with_free_license(
    store_id: str,
    attempt: Callable[[], T],
    *,
    tools: Any,
    acquire: bool = False,
    expected_bundle_id: str = "",
    expected_account: str = "",
    expected_country: str = "",
    lookup: Callable[[str, tuple[str, ...] | None], dict[str, object] | None] | None = None,
    journal: Path | None = None,
    notify: Callable[[str], None] | None = None,
    mode: str | None = "gui",
) -> T:
    """Run a download. Only the caller can opt in to an additional acquisition."""

    try:
        return attempt()
    except DownloadLicenseMissing as exc:
        if acquire is not True or not is_license_missing(str(exc), store_id=store_id):
            raise
        missing = exc

    store_id = str(store_id or "").strip()
    if not re.fullmatch(r"[1-9][0-9]{0,11}", store_id):
        raise LicenseDenied("Не удалось подтвердить номер приложения.") from missing
    preflight = getattr(tools, "license_preflight", None)
    result = preflight() if callable(preflight) else False
    if result is not None and result is not True:
        raise LicenseDenied(NEEDS_PATCHED_IPATOOL_TEXT) from missing
    expected = (expected_account or getattr(tools, "expected_account", "") or "").strip().lower()
    account, country = _live_profile(tools, expected)
    if expected_country and country != expected_country.lower():
        raise LicenseDenied("Изменился магазин аккаунта. Подтвердите действие заново.")
    try:
        offer = (lookup or lookup_offer)(store_id, (country,))
    except LicenseDenied:
        raise
    except Exception:  # noqa: BLE001 - no verified offer, no license
        offer = None
    price = offer.get("price") if offer else None
    bundle_id = ""
    if offer and price is not None:
        if str(offer.get("storeId") or "") != store_id or str(offer.get("country") or "").lower() != country:
            raise LicenseDenied("Карточка приложения не совпадает с номером или магазином аккаунта.")
        try:
            candidate = offer.get("bundleId")
            bundle_id = validate_bundle_id(candidate if isinstance(candidate, str) else "")
        except ValueError as exc:
            raise LicenseDenied("Не удалось проверить идентификатор приложения.") from exc
        if expected_bundle_id and expected_bundle_id != bundle_id:
            raise LicenseDenied("Идентификатор приложения отличается от выбранного. Лицензию не берём.")

    from .delisted_attempt import flag_for, paid_seen

    if paid_seen(store_id):
        raise LicenseDenied(f"{_NOT_OWNED}. Это платное приложение.")
    if flag_for(store_id):
        raise LicenseDenied("Приложение недоступно в магазине аккаунта. Лицензию не берём.")
    path = journal or journal_path()

    def purchase() -> None:
        with session_lock():
            try:
                if _live_profile(tools, account) != (account, country):
                    raise LicenseDenied("Изменился магазин аккаунта. Подтвердите действие заново.")
                if notify is not None:
                    notify(LICENSE_NOTICE)
                response = tools.purchase_license(
                    store_id, grant=_mint(store_id, account=account, country=country, bundle_id=bundle_id)
                )
            except Exception as exc:
                if isinstance(exc, PurchaseRefused):
                    raise
                report = getattr(tools, "last_purchase_diagnostic", None) or {}
                attempts = report.get("attempts") if str(report.get("appId")) == store_id else None
                outcome = attempts[0].get("outcome") if attempts and len(attempts) == 1 else ""
                if isinstance(exc, LicenseDenied) or outcome in {
                    "refused", "authentication_required", "subscription_required"
                } or (not attempts and purchase_outcome(exc) == "refused"):
                    raise PurchaseRefused(str(exc)) from exc
                raise
            if not isinstance(response, dict) or response.get("success") is not True:
                raise AppRestoreError("purchase response unconfirmed")
            if response.get("alreadyOwned") is True:
                raise _AlreadyOwned()

    try:
        verdict, entry = acquire_and_record(
            store_id, price, purchase, bundle_id=bundle_id, storefront=country,
            mode=mode, journal_path=path, preflight=preflight,
        )
    except _AlreadyOwned:
        return attempt()
    except PurchaseRefused as refused:
        if refused.__cause__ is not None:
            raise refused.__cause__ from None
        raise
    except PreflightBlocked:
        raise LicenseDenied(NEEDS_PATCHED_IPATOOL_TEXT) from missing
    if entry is None:
        text = refusal_text(verdict)
        text = f"{text} Страна аккаунта: {country.upper()}."
        raise LicenseDenied(text, verdict) from missing
    # The download runs outside the lock; the status update takes it again.
    try:
        return attempt()
    except BaseException:
        # Append-only: an `amends` line pointing at the purchase line's id.
        update_status(
            str(entry.get("id") or ""),
            ACQUIRED_DOWNLOAD_FAILED,
            track_id=str(entry.get("track_id") or store_id),
            reason="download failed after purchase",
            journal_path=path,
        )
        raise
