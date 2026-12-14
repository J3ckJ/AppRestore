"""Which hero the 4b home screen shows, its texts and the phone tiles.

Pure function of the inputs; the QML only lays out what :func:`home_view`
returns.
"""

from __future__ import annotations

from html import escape
import math
from collections.abc import Sequence
from dataclasses import dataclass, field

from apprestore_gui.ui4b.catalog import (
    ACTION_STORE,
    GROUP_OFFLOADED,
    GROUP_REGION,
    GROUP_REMOVED,
    RestoreItem,
    short_name_of,
)
from apprestore_gui.ui4b.region import IPA_LINK, IPA_MORE
from apprestore_gui.ui4b.component import COMPONENT_NOTE, DETAILS_LINK, HOWTO_LINK, QUIET_LINE
from apprestore_gui.ui4b.formatting import (
    format_size,
    join_names,
    missing_a11y,
    missing_caption,
    plural,
)
from apprestore_gui.ui4b.queue import CURRENT, DONE, FAILED, LIMIT_ERROR, STAGE_INSTALL, WAIT, RestoreQueue
from apprestore_gui.ui4b.space import SPACE_OVER, DeviceSpace, plan_space

STATE_DISCONNECTED = "disconnected"
STATE_LOADING = "loading"
STATE_INVENTORY_ERROR = "inventory_error"
STATE_SIGNIN = "signin"
STATE_MISSING = "missing"  # few apps: the same explicit picker as for a large list
STATE_MANY = "many"  # many apps: «Выбрать и вернуть» opens the picker
STATE_REGION = "region"
STATE_INSTALLING = "installing"
STATE_DONE = "done"
STATE_EMPTY = "empty"
STATE_NEEDS_COMPONENT = "needs_component"  # ipatool without patch 0001 (variant of missing)
STATE_STORE_MISMATCH = "store_mismatch"  # -128, temporary look until Ника's part
#: error-apple-rejected (01 state table, 02 §6b п.4): ErrorCode.APPLE_REJECTED, not -128
STATE_APPLE_REJECTED = "apple_rejected"
APPLE_REJECTED_LEAD = "Apple не выдаёт это приложение вашему Apple ID. Остальные приложения можно вернуть как обычно."

#: Up to this many apps the home screen may use the compact explanatory copy.
#: The primary action always opens «Что вернуть»; it never starts a bulk restore.
#: Mirrors ``Theme.restoreAllMax`` (a test keeps them equal).
RESTORE_ALL_MAX = 8
DIRECT_LIMIT = RESTORE_ALL_MAX
PHONE_TILES = 16
#: Page dots on the phone: ceil(total / 24), at most 11.
PAGE_SIZE = 24
PAGES_MAX = 11
MINUTES_PER_APP = 1.25


@dataclass(frozen=True)
class PhoneApp:
    """An app that is on the phone (for the silhouette)."""

    name: str
    store_id: str = ""
    bundle_id: str = ""


@dataclass
class HomeInput:
    connected: bool = False
    loading: bool = False
    device_name: str = ""
    noun: str = "iPhone"
    signed_in: bool = False
    items: Sequence[RestoreItem] = ()
    space: DeviceSpace = field(default_factory=DeviceSpace)
    queue: RestoreQueue | None = None
    #: The user pressed «Готово» on the done screen.
    done_dismissed: bool = False
    phone_apps: Sequence[PhoneApp] = ()
    region_name: str = ""
    #: Apple wants the user again (expired session, session codes).
    relogin: bool = False
    #: -128: "" | "mismatch" | "unavailable" (again after signing in again)
    store_problem: str = ""
    store_problem_app: str = ""
    store_problem_name: str = ""
    #: «Лимит обновится завтра в 14:20» / «Общий лимит 15 исчерпан» / "".
    limit_note: str = ""
    #: The total limit (15) is used up (read_counts): no time, an explanation.
    limit_total: bool = False
    #: «Подробнее» pressed: the technical text instead of the quiet line.
    component_details: str = ""
    #: ipatool without AppRestore's patches: no new licenses (needs-component).
    component: bool = False
    inventory_failed: bool = False


def _styled_names(names: Sequence[str], limit: int = 4) -> str:
    return escape(join_names(names, limit=limit), quote=False)


def _minutes(count: int) -> str:
    minutes = max(1, int(round(count * MINUTES_PER_APP)))
    return f"Около {minutes} {plural(minutes, 'минуты', 'минут', 'минут')}"


def _tile(name: str, store_id: str, bundle_id: str, kind: str, label: str = "", progress: float = -1,
          pending: bool = False) -> dict[str, object]:
    return {
        "name": label or name,
        #: the title is still being looked up (app_names): empty label, no skeleton
        "namePending": bool(pending),
        "app": name,
        "storeId": store_id,
        "bundleId": bundle_id,
        # спека §2.4: app | slot | offloaded | waiting | downloading | installing | new | unavailable
        "kind": kind,
        "progress": progress,
    }


def phone_tiles(inp: HomeInput, state: str) -> list[dict[str, object]]:
    """16 icons: apps on the phone around, the missing ones as slots in row 3.

    Follows the queue: slot → waiting → downloading(p) → installing → new;
    a failed app goes back to slot. No icons of other apps are invented:
    without ``phone_apps`` only slots / offloaded are shown.
    """

    entries = {}
    if inp.queue is not None:
        entries = {entry.item.key: entry for entry in inp.queue.entries}
    targets: list[dict[str, object]] = []
    others: list[dict[str, object]] = []
    for item in inp.items:
        entry = entries.get(item.key)
        if item.group == GROUP_OFFLOADED and entry is None:
            others.append(_tile(item.label, item.store_id, item.bundle_id, "offloaded", pending=item.name_pending))
            continue
        label = item.label
        progress = -1.0
        if item.group == GROUP_REGION and not item.selectable:
            kind, label = "unavailable", "Недоступна"
        elif entry is None or entry.state == FAILED:
            kind = "slot"
        elif entry.state == DONE:
            kind = "new"
        elif entry.state == CURRENT:
            if entry.stage == STAGE_INSTALL:
                kind = "installing"
            else:
                kind = "downloading"
                progress = entry.percent / 100 if entry.percent >= 0 else -1.0
        elif entry.state == WAIT and state == STATE_INSTALLING:
            kind, label = "waiting", "Ожидание"
        else:
            kind = "slot"
        targets.append(_tile(item.label, item.store_id, item.bundle_id, kind, label, progress,
                             pending=item.name_pending and label == item.label))
    installed = [_tile(app.name, app.store_id, app.bundle_id, "app") for app in inp.phone_apps]
    around = installed + others
    head = around[:8]
    row = targets[:4]
    tail = around[8 : 8 + (PHONE_TILES - len(head) - len(row))]
    tiles = head + row + tail
    if len(tiles) < PHONE_TILES and len(targets) > 4:
        tiles += targets[4 : 4 + PHONE_TILES - len(tiles)]
    return tiles[:PHONE_TILES]


def phone_pages(total: int) -> int:
    return min(PAGES_MAX, max(1, math.ceil(total / PAGE_SIZE))) if total > 0 else 0


def link_action(name: str) -> str:
    """What a home-screen link does, or "" (then it is not shown)."""

    if name == "Остановить":
        return "stop"
    if name == "Файлы IPA":
        return "files"  # the «Файлы IPA» sheet (as in 0.3.2): library, export, pick a file
    if name == IPA_LINK:
        return "ipa"  # «Есть файл IPA для …»: a file already on this computer → install
    if name == "Apple ID":
        return "signin"
    if name == "Найти другое приложение":
        return "find"
    if name == "Восстановить из истории":
        return "history"
    if name == "Настройки":
        return "settings"  # Windows only, last after «Apple ID» (01 §2.2)
    if name == HOWTO_LINK:
        return "howto"  # BUILD-ipatool.md / RUN-FROM-SOURCE.md
    if name == DETAILS_LINK:
        return "details"  # technical details of the missing component
    if name == "Журнал":
        return "journal"  # this run and the license journal, in plain language
    return ""


def home_view(inp: HomeInput) -> dict[str, object]:
    noun = inp.noun or "iPhone"
    over = inp.device_name or noun
    items = list(inp.items)
    queue = inp.queue
    # BUG (Eugene, 1f34c49): after one install the screen said «Всё на месте» with
    # 500+ offloaded left. What came back in a finished run is no longer missing,
    # even before the device is read again; the rest stays counted.
    returned = queue.done_keys() if queue is not None and queue.finished else set()
    items = [item for item in items if item.key not in returned]
    removed = [item for item in items if item.group == GROUP_REMOVED]
    offloaded = [item for item in items if item.group == GROUP_OFFLOADED]
    region = [item for item in items if item.group == GROUP_REGION]
    selectable = [item for item in items if item.selectable]
    #: the run's summary is the final screen only when nothing is left, or when it
    #: has something to say (failures, «не хватило лимита», skipped); otherwise the
    #: home screen with the fresh count
    run_notes = queue is not None and (queue.stopped or bool(queue.failed) or any(queue.skipped.values()))
    view: dict[str, object] = {
        "over": over,
        "number": 0,
        "word": "",
        "word2": "",
        "title": "",
        "lead": "",
        "cta": "",
        "cta2": "",
        "ctaSecondary": False,
        "hint": "",
        "fine": "",
        "links": [],
        "steps": [],
        "queue": [],
        "a11y": "",
        "pages": 0,
        "pill": f"{noun} подключён" if inp.connected else f"{noun} не подключён",
        "pillOn": inp.connected,
    }

    if not inp.connected:
        state = STATE_DISCONNECTED
        view.update(
            over=f"{noun} не найден",
            title=f"Подключите\n{noun}",
            steps=[
                "Соедините телефон с компьютером кабелем",
                f"Разблокируйте {noun}",
                "Нажмите «Доверять» и введите код телефона",
            ],
            links=["Не получается подключить"],
        )
    elif inp.store_problem == "rejected" and not (queue is not None and queue.active):
        state = STATE_APPLE_REJECTED
        short = inp.store_problem_app or "Приложение"
        view.update(
            over=inp.store_problem_name or short,
            title=f"{short}\nнедоступна",
            lead=APPLE_REJECTED_LEAD,
            cta="На главный",  # no sign-in, no retry
            links=[IPA_LINK],
        )
    elif inp.store_problem and not (queue is not None and queue.active):
        state = STATE_STORE_MISMATCH
        app = inp.store_problem_app
        over = f"{app} не скачалось" if app else "Приложение не скачалось"
        if inp.store_problem == "unavailable":
            view.update(
                over=over,
                title="Недоступно\nв магазине",
                lead="Приложение недоступно в магазине страны вашего Apple ID.",
                cta="На главный",
            )
        else:
            view.update(
                over=over,
                title="Магазин\nне совпал",
                lead="Магазин в текущем входе не совпадает со страной вашего Apple ID.",
                cta="На главный",
                cta2="Войти заново",
                hint="После входа ничего не начнётся само: нажмите «Выбрать и вернуть» ещё раз.",
            )
    elif inp.relogin and not (queue is not None and queue.active):
        # No promise to continue: after signing in the user is back on the
        # home screen and presses «Выбрать и вернуть» again.
        state = STATE_SIGNIN
        view.update(
            over="Сессия Apple ID истекла",
            title="Войдите\nзаново",
            lead="Apple попросил войти ещё раз. После входа вернётесь сюда "
            "и снова нажмёте «Выбрать и вернуть».",
            cta="Войти заново",
            fine="Вход хранится только на этом компьютере, в связке ключей под вашим паролем. "
            "Код подтверждения придёт на ваши устройства Apple.",
            links=[IPA_LINK, "Почему это безопасно"],
        )
    elif queue is not None and queue.active:
        state = STATE_INSTALLING
        total = len(queue.entries)
        view.update(
            over="Завершаем текущее приложение" if queue.stopped else "Возвращаю",
            number=queue.done_count,
            word=f"из {total}",
            word2=f"уже на {noun}",
            a11y=f"Уже на {noun}: {queue.done_count} из {total}",
            queue=queue.rows(noun),
            fine="Иконка на телефоне может появиться на минуту позже. "
            "Это нормально: ошибки нет, просто подождите.",
            links=["Журнал"] if queue.stopped else ["Остановить", "Журнал"],
        )
    elif queue is not None and queue.finished and not inp.done_dismissed and (not items or run_notes):
        state = STATE_DONE
        ok = [entry.item.label for entry in queue.entries if entry.state == DONE]
        bad = queue.failed
        if queue.stopped:
            title = "Очередь остановлена"
        elif not ok and not bad and queue.skipped:
            title = "Ничего\nне вернули"
        elif bad and not ok:
            title = "Не получилось"
        elif items:
            title = "Вернули\nне всё"  # never «на месте» while something is still missing
        elif bad:
            title = "Почти всё\nна месте"
        else:
            title = "Всё\nна месте"
        lead = ""
        if ok:
            lead = f"<b>{_styled_names(ok)}</b> снова на телефоне. Вернувшиеся приложения отмечены синей точкой, как обычно в iOS."
        limit = [entry for entry in bad if entry.error == LIMIT_ERROR]
        other = [entry for entry in bad if entry.error != LIMIT_ERROR]
        if other:
            names = _styled_names([entry.item.label for entry in other])
            reason = other[0].error if len(other) == 1 and other[0].error else "подробности в журнале"
            lead = (lead + " " if lead else "") + f"Не вернулись: <b>{names}</b> ({escape(reason, quote=False)})."
        if limit:
            names = _styled_names([entry.item.label for entry in limit], limit=8)
            if inp.limit_total:
                lead = (lead + " " if lead else "") + f"Для {names} лицензий больше нет."
                view["fine"] = (
                    "На этом компьютере AppRestore уже взял 15 лицензий — это общий предел, "
                    "новых он больше не берёт. Приложения, которые уже есть на вашем Apple ID, "
                    "и сгруженные возвращаются как обычно."
                )
            else:
                lead = (lead + " " if lead else "") + f"На {names} не хватило лимита лицензий."
                if inp.limit_note:
                    lead += f" {inp.limit_note}."
                lead += " Сами на завтра не ставим."
        for reason, label in (
            ("no_license", "Без новой лицензии не возвращали"),
            ("paid", "Платные не возвращаем"),
            ("component", COMPONENT_NOTE),
        ):
            names_skipped = queue.skipped.get(reason) or []
            if names_skipped:
                lead = (lead + " " if lead else "") + f"{label}: <b>{_styled_names(names_skipped)}</b>."
        view.update(
            title=title,
            lead=lead,
            cta="Готово",
            ctaSecondary=True,
            queue=queue.rows(noun),
            links=["Восстановить из истории", "Файлы IPA", "Apple ID"],
        )
    elif inp.loading and not items:
        # a re-read after a run keeps the last count on screen (no flash of «Смотрю…»)
        state = STATE_LOADING
        view.update(title="Смотрю,\nчего не хватает", hint="Телефоном можно пользоваться, только не отключайте кабель.")
    elif inp.inventory_failed and not items:
        state = STATE_INVENTORY_ERROR
        view.update(
            title="Не удалось\nпроверить",
            lead="Разблокируйте устройство, проверьте подключение и повторите проверку.",
            cta="Проверить снова",
            links=["Восстановить из истории", "Файлы IPA", "Apple ID"],
        )
    elif not items:
        state = STATE_EMPTY
        view.update(
            title="Всё\nна месте",
            lead="Сгруженных и отсутствующих приложений в проверенных списках не найдено.",
            links=["Восстановить из истории", "Файлы IPA", "Apple ID"],
        )
    elif not selectable and not region and not inp.component:
        state = STATE_MISSING
        view.update(
            title="Нет доступных\nприложений",
            lead="Откройте список, чтобы узнать причины для каждого приложения.",
            cta="Посмотреть список",
            links=["Восстановить из истории", "Файлы IPA", "Apple ID"],
        )
    elif removed and any(item.action == ACTION_STORE for item in removed) and not inp.signed_in and not offloaded:
        state = STATE_SIGNIN
        view.update(
            over="Остался один шаг",
            title="Войдите\nв Apple ID",
            lead=f"{_styled_names([item.label for item in removed])} нет на устройстве. "
            "Скачать их можно на <b>ваш</b> Apple ID, поэтому нужен вход.",
            cta="Войти",
            fine="Вход хранится только на этом компьютере, в связке ключей под вашим паролем. "
            "Код подтверждения придёт на ваши устройства Apple.",
            links=[IPA_LINK, "Почему это безопасно"],
        )
    elif inp.component and any(item.note == COMPONENT_NOTE for item in items):
        # 01 §3.2 needs-component: ordinary main screen, «Вернуть M» = what really goes
        state = STATE_NEEDS_COMPONENT
        marked = [item for item in items if item.note == COMPONENT_NOTE]
        n_all = len(offloaded) + len(removed)
        m = len(selectable)
        parts = []
        off_ok = [item for item in selectable if item.group == GROUP_OFFLOADED]
        own_ok = [item for item in selectable if item.group != GROUP_OFFLOADED]
        if off_ok:
            parts.append(
                f"<b>{_styled_names([i.label for i in off_ok])}</b> "
                + ("сгружено, его можно вернуть сейчас." if len(off_ok) == 1 else "сгружены, их можно вернуть сейчас.")
            )
        if own_ok:
            parts.append(
                f"<b>{_styled_names([i.label for i in own_ok])}</b> "
                + ("уже на вашем Apple ID, его можно вернуть." if len(own_ok) == 1 else "уже на вашем Apple ID, их можно вернуть.")
            )
        parts.append(
            f"<b>{_styled_names([i.label for i in marked])}</b> "
            + "пока нельзя вернуть."
        )
        line1, line2 = missing_caption(n_all, noun)
        view.update(
            number=n_all,
            word=line1,
            word2=line2,
            a11y=missing_a11y(n_all),
            lead=" ".join(parts),
            cta="Выбрать и вернуть" if m else "",
            cta2="" if m else HOWTO_LINK,
            hint="Сначала покажем список, отметите нужные." if m else "",
            fine=inp.component_details or QUIET_LINE,
            links=["Восстановить из истории", DETAILS_LINK],
            pages=phone_pages(n_all),
        )
    elif region and len(selectable) <= RESTORE_ALL_MAX:
        state = STATE_REGION
        names_ok = _styled_names([item.label for item in selectable if item.group != GROUP_REGION])
        names_na = join_names([item.label for item in region])
        # full names in the body and the link (Ника #7): «Альфа-Банк», not «Альфа»
        full_na = _styled_names([f"«{short_name_of(item.name)}»" for item in region])
        where = inp.region_name or "вашего региона"
        view.update(
            over=f"{names_na}: нет карточки в магазине",
            number=len(selectable),
            word=f"из {len(items)}",
            word2="можно попробовать вернуть",
            lead=(f"<b>{names_ok}</b> можно вернуть. " if names_ok else "")
            + f"{full_na} нет в App Store региона вашего Apple ID ({escape(where, quote=False)}), "
            "но сервер Apple может выдать ранее полученное приложение. Проверим при возврате.",
            cta="Выбрать и вернуть" if selectable else "",
            hint="Сначала покажем список, отметите нужные." if selectable else "",
            # «Войти с другим Apple ID» — отложено (Лена)
            links=[IPA_LINK],
            fine=IPA_MORE,
        )
    else:
        plan = plan_space(selectable, inp.space)
        count = len(items)
        # The threshold only chooses between compact and large-list copy.  Both
        # variants open the picker: the home screen must never silently restore
        # every app merely because the list happens to be short.
        many = len(selectable) > RESTORE_ALL_MAX or plan.verdict == SPACE_OVER
        links = ["Восстановить из истории", "Файлы IPA", "Apple ID"]
        if many:
            state = STATE_MANY
            parts = []
            if offloaded:
                parts.append(f"<b>{len(offloaded)} {plural(len(offloaded), 'сгруженное', 'сгруженных', 'сгруженных')}</b>")
            if removed:
                parts.append(f"{len(removed)} {plural(len(removed), 'приложение', 'приложения', 'приложений')} вне устройства")
            if region:
                parts.append(f"{len(region)} без карточки в магазине страны Apple ID")
            lead = (", ".join(parts[:-1]) + " и " + parts[-1]) if len(parts) > 1 else (parts[0] if parts else "")
            lead += "."
            if plan.verdict == SPACE_OVER:
                lead += f" Все сразу не поместятся: на {noun} свободно {format_size(inp.space.free_bytes, floor=True)}."
            line1, line2 = missing_caption(count, noun)
            view.update(
                number=count,
                word=line1,
                word2=line2,
                a11y=missing_a11y(count),
                lead=lead,
                cta="Выбрать и вернуть",
                hint="Сначала покажем список, отметите нужные.",
                links=links,
                pages=phone_pages(count),
            )
        else:
            state = STATE_MISSING
            n = len(selectable)
            names = _styled_names([item.label for item in selectable])
            if removed and not offloaded:
                if n == 1:
                    lead = f"<b>{names}</b> пропало с телефона. Можно попробовать вернуть его."
                else:
                    lead = f"<b>{names}</b> пропали с телефона. Можно попробовать вернуть их."
            elif offloaded and not removed:
                if n == 1:
                    lead = f"<b>{names}</b> сгружено: иконка на месте, а самого приложения нет. Его можно вернуть."
                else:
                    lead = f"<b>{names}</b> сгружены: иконки на месте, а самих приложений нет. Их можно вернуть."
            else:
                lead = f"<b>{names}</b> пропали с телефона или сгружены. Их можно вернуть."
            if plan.unknown_count:
                note = "Телефон не отключайте. Размер части приложений узнаем при скачивании."
            else:
                note = f"{_minutes(n)}. Телефон не отключайте."
            line1, line2 = missing_caption(n, noun)
            view.update(
                number=n,
                word=line1,
                word2=line2,
                a11y=missing_a11y(n),
                lead=lead,
                cta="Выбрать и вернуть",
                hint="Сначала покажем список, отметите нужные.",
                fine=note,
                links=links,
            )
    if inp.inventory_failed and state in (STATE_MANY, STATE_MISSING, STATE_SIGNIN, STATE_REGION, STATE_NEEDS_COMPONENT):
        view["hint"] = "Не все списки удалось прочитать. Подключите устройство заново."
    view["state"] = state
    view["tiles"] = phone_tiles(inp, state) if inp.connected else []
    slots = sum(1 for tile in view["tiles"] if tile["kind"] == "slot")
    view["phoneA11y"] = (
        f"Экран {noun}: {slots} {plural(slots, 'пустое место', 'пустых места', 'пустых мест')}"
        if inp.connected
        else f"Экран {noun} выключен"
    )
    # Only links that lead to something that exists (Евгений); the rest are hidden.
    view["links"] = [name for name in view.get("links") or [] if link_action(str(name))]
    if state in (STATE_EMPTY, STATE_DONE, STATE_MANY, STATE_MISSING, STATE_NEEDS_COMPONENT,
                 STATE_REGION, STATE_SIGNIN, STATE_INVENTORY_ERROR):
        view["links"].append("Найти другое приложение")
    return view
