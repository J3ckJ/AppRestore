"""Free licenses before a run: who needs one, and the consent sheet.

Before «Вернуть» starts, the apps that will need a new free license on the
Apple ID are counted once:

* «нет на аккаунте» — the store id is not in the purchase history
  (``list-purchases`` through ``ipatool_api.all_purchases`` /
  ``iter_purchases``, the same list ``purchases.py`` keeps);
* «цена 0» — price 0 in iTunes lookup in the account's country (user texts never say «бесплатно»).

K = apps that are both. Paid apps that are not on the account never enter the
run. If every selected item is paid, a message explains why no task starts.

The remaining limit on the sheet comes from ``license_guard.read_counts`` —
the journal the gate itself reads — and is read again every time the sheet is
shown; the GUI does not count anything. Each app still goes through
``license_gate`` one by one and ``acquire_and_record`` has the last word: a
limit refusal puts the app into «не хватило лимита» in the summary. Nothing is
retried later by itself.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from apprestore_core.license_guard import DEFAULT_DAILY_LIMIT, DEFAULT_TOTAL_LIMIT

from .catalog import ACTION_STORE, RestoreItem
from .formatting import join_names, plural

ABOUT = (
    "Новые приложения останутся в истории покупок. Получим только те, "
    "для которых Apple подтвердит нулевую цену в магазине вашего аккаунта."
)

CONTINUE = "continue"
OWNED_ONLY = "owned_only"
CANCEL = "cancel"


@dataclass(frozen=True)
class LicensePlan:
    #: Free and not on the account: a license will be taken (K).
    need: tuple[RestoreItem, ...] = ()
    #: Not on the account and paid: left out of the run.
    paid: tuple[RestoreItem, ...] = ()
    #: Everything else (on the account, offloaded, IPA files, price unknown —
    #: the gate refuses those itself, nothing is bought blindly).
    rest: tuple[RestoreItem, ...] = ()

    @property
    def k(self) -> int:
        return len(self.need)

    def items_for(self, choice: str) -> list[RestoreItem]:
        read_only = [replace(i, license_allowed=False) for i in self.rest]
        if choice == CONTINUE:
            return read_only + [replace(i, license_allowed=True) for i in self.need]
        if choice == OWNED_ONLY:
            return read_only
        return []


def _price(value: object) -> float | None:
    return value if type(value) in (float, int) and value >= 0 else None


def plan_licenses(
    items: Iterable[RestoreItem],
    owned: Iterable[str] | None,
    prices: Mapping[str, object],
) -> LicensePlan:
    """Split the chosen items. ``owned`` None = history unknown: treat as not on it.

    The order of ``items`` is kept inside each group.
    """

    owned_ids = {str(sid) for sid in (owned or ()) if str(sid)}
    need: list[RestoreItem] = []
    paid: list[RestoreItem] = []
    rest: list[RestoreItem] = []
    for item in items:
        if item.action != ACTION_STORE or not item.store_id or item.store_id in owned_ids:
            rest.append(item)
            continue
        price = _price(prices.get(item.store_id))
        if price is None or item.store_status in ("not_in_region", "delisted"):
            rest.append(item)
        elif price == 0:
            need.append(item)
        else:
            paid.append(item)
    return LicensePlan(tuple(need), tuple(paid), tuple(rest))


def candidates(items: Iterable[RestoreItem], owned: Iterable[str] | None) -> list[str]:
    """Store ids whose price must be looked up (not on the account)."""

    owned_ids = {str(sid) for sid in (owned or ())}
    return [i.store_id for i in items if i.action == ACTION_STORE and i.store_id and i.store_id not in owned_ids]


def consent_view(
    plan: LicensePlan,
    counts: tuple[int, int],
    *,
    daily_limit: int = DEFAULT_DAILY_LIMIT,
    total_limit: int = DEFAULT_TOTAL_LIMIT,
    account: str = "",
) -> dict[str, object]:
    """Texts of the consent sheet. ``counts`` = ``license_guard.read_counts()``."""

    used_today, used_total = (max(0, int(counts[0])), max(0, int(counts[1])))
    left_today = max(0, daily_limit - used_today)
    left_total = max(0, total_limit - used_total)
    k = plan.k
    if not k and plan.paid and not plan.rest:
        return {
            "open": True, "title": "Установка не началась", "cancel": "Закрыть",
            "lead": "В магазине выбраны платные приложения. AppRestore не покупает их.",
            "about": "Если вы уже покупали их, проверьте Apple ID и обновите историю покупок.",
            "names": "\n".join(f"{i.name} · ID {i.store_id}" for i in plan.paid),
            "infoOnly": True, "k": 0, "canAcquire": False, "ownedEnabled": False,
        }
    fits = min(left_today, left_total)
    user, _, domain = account.partition("@")
    masked = (user[:1] + "•••@" + domain) if user and domain else ""
    # Ника 02 §5.2: K inside the sentence (genitive plural), never «бесплатную» (Лена)
    lead = f"Для {k} {plural(k, 'приложения', 'приложений', 'приложений')} программа возьмёт лицензию на ваш Apple ID."
    base_fine = "Уже купленные и сгруженные в лимит не входят."
    warn = ""
    if fits == 0:
        fine = "Сегодня лицензий больше нет. Поставим только то, что не требует лицензии."
        warn = fine
    elif k > fits:
        fine = f"Сегодня хватит на {fits} из {k}. Остальные не тронем и покажем в итоге, сами на завтра не ставим. {base_fine}"
        warn = fine
    else:
        fine = base_fine
    paid = ""
    if plan.paid:
        paid = f"Платные не возвращаем: {join_names([i.label for i in plan.paid])}."
    return {
        "open": True,
        "title": "Перед началом",
        "about": ABOUT,
        "fine": fine,
        "k": k,
        "lead": lead,
        "names": "\n".join(f"{i.name} · ID {i.store_id}" for i in plan.need),
        "account": masked,
        "country": plan.need[0].expected_country.upper() if plan.need else "",
        "canAcquire": bool(masked and fits > 0),
        "limit": f"Осталось сегодня — {left_today} из {daily_limit} · Осталось всего — {left_total} из {total_limit}",
        "leftToday": left_today,
        "leftTotal": left_total,
        "usedToday": used_today,
        "usedTotal": used_total,
        "warn": warn,
        "paid": paid,
        "attempt": "",
        "go": "Получить и установить",
        "owned": "Только уже купленные",
        "ownedEnabled": bool(plan.rest),
        "cancel": "Отмена",
    }


def slot_text(
    when: object,
    used_total: int,
    *,
    total_limit: int = DEFAULT_TOTAL_LIMIT,
    now_local: datetime | None = None,
) -> str:
    """«Место освободится в 14:20» for the limit summary, in local time.

    ``when`` = ``license_guard.next_daily_slot()``: None (a slot is free now),
    an aware UTC moment, or ``NEVER`` (never shown as a date). With the total
    limit used up the daily slot means nothing: «Общий лимит 15 исчерпан».
    """

    from apprestore_core.license_guard import NEVER

    if used_total >= total_limit:
        return f"Общий лимит {total_limit} исчерпан"
    if when is None:
        return "Место уже освободилось"  # Ника §5.4 [предл.]; the queue still does not restart
    if not isinstance(when, datetime) or when == NEVER or when.tzinfo is None:
        return ""
    local = when.astimezone()  # the user's zone (box/desktop local)
    today = (now_local or datetime.now().astimezone()).date()
    hhmm = local.strftime("%H:%M")
    if local.date() == today:
        return f"Место освободится в {hhmm}"
    if local.date() == today + timedelta(days=1):
        return f"Место освободится завтра в {hhmm}"
    return f"Место освободится {local.strftime('%d.%m')} в {hhmm}"


def next_slot(journal_path: object = None) -> object:
    """``license_guard.next_daily_slot`` with a fallback for an older guard (None)."""

    from apprestore_core import license_guard

    func = getattr(license_guard, "next_daily_slot", None)
    if func is None:
        return None
    try:
        return func(journal_path=journal_path)
    except Exception:  # noqa: BLE001 - no time rather than a wrong one
        return None
