"""Fixed data for 4b screenshots and tests (no device, no network, no Apple ID).

Realistic public apps; the device is "iPhone Марины" — nobody's real data.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import Property, QObject, QUrl, Signal, Slot

from apprestore_gui.ui4b.catalog import (
    ACTION_OFFLOADED,
    ACTION_STORE,
    GROUP_OFFLOADED,
    GROUP_REGION,
    GROUP_REMOVED,
    RestoreItem,
)
from apprestore_gui.ui4b.home import PhoneApp
from apprestore_gui.ui4b.qt_bridge import SourceBase
from apprestore_gui.ui4b.space import DeviceSpace
from apprestore_gui.ui4b.store_labels import caption
from apprestore_core.region_probe import RegionStatus

MB = 1000 * 1000
GB = 1000 * MB

#: (store id, name, short, developer, size MB or None)
REMOVED = (
    ("492224193", "Сбербанк Онлайн", "Сбер", "Сбербанк", 351),
    ("455652438", "Тинькофф (Т-Банк)", "Т-Банк", "Тинькофф Банк", 302),
    ("472951966", "ВТБ Онлайн", "ВТБ", "ВТБ", None),
    ("353127685", "Альфа-Банк", "Альфа", "Альфа-Банк", 373),
)
REGION = (
    ("1229016807", "Brawl Stars", "Brawl", "Supercell", 2000),
    ("529479190", "Clash of Clans", "Clash", "Supercell", 794),
    ("1094591345", "Pokémon GO", "Pokémon", "Niantic", 430),
)
OFFLOADED = (
    ("835599320", "TikTok", "TikTok", "TIKTOK", 1100),
    ("313877526", "Яндекс Карты и Навигатор", "Карты", "Яндекс", 916),
    ("1500855883", "CapCut", "CapCut", "BYTEDANCE", 825),
    ("422689480", "Gmail", "Gmail", "Google", 756),
    ("1232780281", "Notion", "Notion", "Notion Labs", 751),
    ("597880187", "WILDBERRIES", "WB", "Wildberries", 721),
    ("472650686", "Яндекс Go", "Яндекс Go", "Яндекс", 624),
    ("570060128", "Duolingo", "Duolingo", "Duolingo, Inc", 515),
    ("284882215", "Facebook", "Facebook", "Meta Platforms", 514),
    ("585027354", "Google Maps", "Google Maps", "Google", 494),
    ("460177396", "Twitch", "Twitch", "Twitch Interactive", 493),
    ("507874739", "Google Drive", "Drive", "Google", 467),
    ("535886823", "Google Chrome", "Chrome", "Google", 428),
    ("544007664", "YouTube", "YouTube", "Google", 389),
    ("686449807", "Telegram Messenger", "Telegram", "Telegram FZ-LLC", 312),
    ("407804998", "OZON", "OZON", "Ozon", 298),
    ("6448311069", "ChatGPT", "ChatGPT", "OpenAI", 272),
    ("546505307", "Zoom Workplace", "Zoom", "Zoom", 260),
    ("429047995", "Pinterest", "Pinterest", "Pinterest", 240),
)
#: Phone order of the concept's "main500" screen (offloaded tiles around the slots).
MANY_PHONE_ORDER = (
    "313877526", "686449807", "597880187", "407804998", "544007664", "6448311069",
    "422689480", "535886823", "570060128", "546505307", "1232780281", "429047995",
)
#: Installed apps around the slots on the small "missing" screen.
PHONE = (
    ("313877526", "Карты"), ("686449807", "Telegram"), ("597880187", "WB"), ("407804998", "OZON"),
    ("472650686", "Яндекс Go"), ("389801252", "Instagram"), ("363590051", "Netflix"), ("1477376905", "GitHub"),
    ("529479190", "Clash"), ("324684580", "Spotify"), ("564177498", "ВК"), ("310633997", "WhatsApp"),
)
_FILLER = (
    "Авито", "2ГИС", "Кинопоиск", "Okko", "Литрес", "Самокат", "Купер", "Госуслуги", "Дзен",
    "Яндекс Музыка", "Звук", "HeadHunter", "Учи.ру", "Lamoda", "Афиша", "Туту", "Аэрофлот",
    "Пятёрочка", "Перекрёсток", "ВкусВилл", "Delivery Club", "Мегамаркет", "М.Видео", "DNS",
)


def removed_items() -> list[RestoreItem]:
    return [
        RestoreItem(
            key=f"store:{sid}", name=name, short_name=short, developer=dev, group=GROUP_REMOVED,
            action=ACTION_STORE, store_id=sid, size_bytes=size * MB if size else None,
        )
        for sid, name, short, dev, size in REMOVED
    ]


def region_items() -> list[RestoreItem]:
    return [
        RestoreItem(
            key=f"store:{sid}", name=name, short_name=short, developer=dev, group=GROUP_REGION,
            action=ACTION_STORE, store_id=sid, size_bytes=size * MB, note=caption(RegionStatus.NOT_IN_REGION),
            store_status=RegionStatus.NOT_IN_REGION.value,
        )
        for sid, name, short, dev, size in REGION
    ]


def offloaded_items(count: int = len(OFFLOADED)) -> list[RestoreItem]:
    items = [
        RestoreItem(
            key=f"bundle.{sid}", name=name, short_name=short, developer=dev, group=GROUP_OFFLOADED,
            action=ACTION_OFFLOADED, store_id=sid, bundle_id=f"bundle.{sid}", size_bytes=size * MB,
        )
        for sid, name, short, dev, size in OFFLOADED
    ]
    n = 0
    while len(items) < count:
        name = _FILLER[n % len(_FILLER)] + ("" if n < len(_FILLER) else f" {n // len(_FILLER) + 1}")
        size = (230 - (n % 180)) * MB
        items.append(
            RestoreItem(
                key=f"bundle.filler.{n}", name=name, developer="", group=GROUP_OFFLOADED,
                action=ACTION_OFFLOADED, bundle_id=f"bundle.filler.{n}", size_bytes=size,
            )
        )
        n += 1
    return items[:count]


class FakeSource(SourceBase):
    """Scenario-driven source; actions only record what would be called."""

    def __init__(self, scenario: str = "missing") -> None:
        super().__init__()
        self.calls: list[tuple[str, object]] = []
        self.lookups: list[list[str]] = []
        self.connected = True
        self.loading = False
        self.device_name = "iPhone Марины"
        self.noun = "iPhone"
        self.signed_in = True
        self.region_name = "Россия"
        self._items: list[RestoreItem] = []
        self._phone: list[PhoneApp] = []
        self._space = DeviceSpace(total_bytes=128 * GB, free_bytes=int(6.85 * GB))
        self._scan: tuple[int, int | None, bool] = (0, None, True)
        #: Purchase history (store ids); None = unknown. Default: everything is on the account.
        self.owned: set[str] | None = None
        self.prices: dict[str, float | None] = {}
        #: License journal for license_counts(); None = an empty one (never the real file).
        self.journal: Path | None = None
        #: ipatool patches the binary lacks (scenario "unpatched").
        self.patches: tuple[str, ...] = ()
        self.set_scenario(scenario)

    def set_scenario(self, scenario: str) -> None:
        self.scenario = scenario
        self.connected = scenario != "disconnected"
        self.signed_in = scenario != "signin"
        self.account_email = "demo@example.invalid" if self.signed_in else ""
        self.relogin = scenario == "relogin"
        self.online = scenario != "picker-offline"
        phone = [PhoneApp(name, store_id=sid) for sid, name in PHONE]
        self.patches = ("0001", "0003") if scenario == "unpatched" else ()
        if scenario in ("missing", "installing", "done", "disconnected", "signin", "relogin", "unpatched"):
            self._items = removed_items()
            self._phone = phone
        elif scenario == "region":
            alfa = removed_items()[3]
            self._items = removed_items()[:3] + [
                replace(alfa, group=GROUP_REGION, action=ACTION_STORE,
                        store_status=RegionStatus.NOT_IN_REGION.value, note=caption(RegionStatus.NOT_IN_REGION))
            ]
            self._phone = phone
        elif scenario in ("many", "picker", "picker-search", "picker-nospace", "picker-offline"):
            self._items = removed_items() + region_items() + offloaded_items(512)
            order = {sid: i for i, sid in enumerate(MANY_PHONE_ORDER)}
            self._items.sort(key=lambda it: (it.group != GROUP_OFFLOADED, order.get(it.store_id, 999)))
            self._phone = []
        elif scenario == "empty":
            self._items = []
            self._phone = phone
        elif scenario.startswith("onboarding"):
            self._items = removed_items()
            self._phone = phone
            step = scenario[-1]
            self.connected = step in "34"
            self.signed_in = step == "4"
            self._scan = (218, 640, False) if step == "4" else (0, None, False)
        if scenario in ("consent", "unpatched"):
            # Сбер and Т-Банк are not on the Apple ID (free in lookup), the rest are.
            self._items = removed_items()
            self._phone = phone
            self.owned = {i.store_id for i in self._items[2:]}
            self.prices = {i.store_id: 0.0 for i in self._items[:2]}
        else:
            self.owned = {i.store_id for i in self._items if i.store_id}
        self.changed.emit()

    def missing_patches(self) -> tuple[str, ...]:
        return tuple(self.patches)

    def owned_store_ids(self) -> set[str] | None:
        return None if self.owned is None else set(self.owned)

    def _account_country(self) -> str:
        return "us"

    def free_prices(self, store_ids: list[str], *, country: str = "") -> dict[str, float | None]:
        self.lookups.append(list(store_ids))  # read-only, kept apart from actions
        return {sid: self.prices.get(sid) for sid in store_ids}

    #: «Найти» (tests/screenshots): {id: {price, developer}} and region_probe answers.
    find_offers: dict[str, dict[str, object]] = {}
    find_statuses: dict[str, object] = {}
    find_store: list[dict[str, str]] = []

    def store_offers(self, store_ids: list[str]) -> dict[str, dict[str, object]]:
        self.lookups.append(list(store_ids))
        return {sid: dict(self.find_offers.get(sid) or {"price": None, "developer": ""}) for sid in store_ids}

    def store_statuses(self, store_ids: list[str]) -> dict[str, object]:
        return {sid: self.find_statuses[sid] for sid in store_ids if sid in self.find_statuses}

    def search_store(self, term: str, purchases: list[dict[str, object]]) -> list[dict[str, str]]:
        """No App Store here: canned rows whose name contains the words."""

        words = term.strip().casefold()
        return [dict(r) for r in self.find_store if words and words in str(r.get("name", "")).casefold()]

    def license_counts(self) -> tuple[int, int]:
        if self.journal is None:
            return (0, 0)
        from apprestore_core.license_guard import read_counts

        return read_counts(self.journal)

    def recheck(self) -> None:
        self.calls.append(("recheck", None))

    def go_online(self) -> None:
        """Network is back (tests): re-read only."""

        if not self.online:
            self.online = True
            self.recheck()
            self.changed.emit()

    def items(self) -> list[RestoreItem]:
        return list(self._items)

    def phone_apps(self) -> list[PhoneApp]:
        return list(self._phone)

    def space(self) -> DeviceSpace:
        return self._space

    def scan(self) -> tuple[int, int | None, bool]:
        return self._scan

    def login(self, email: str, password: str) -> None:
        self.calls.append(("login", email))
        self.account_email = email
        self.auth_phase = "need_code"
        self.auth_status = "Код отправлен на ваши устройства Apple."
        self.changed.emit()

    def submit_code(self, code: str) -> None:
        self.calls.append(("submit_code", "******"))
        self.auth_phase = "in"
        self.auth_status = "Сессия открыта."
        self.signed_in = True
        self.relogin = False
        self.changed.emit()

    def sign_out(self) -> None:
        self.calls.append(("sign_out", None))
        self.signed_in = False
        self.auth_phase = "out"
        self.account_email = ""
        self.changed.emit()

    def restore_offloaded(self, keys: list[str], **_context: object) -> None:
        self.calls.append(("restore_offloaded", list(keys)))

    def install_store(self, store_id: str, *, acquire: bool = False, expected_account: str = "",
                      expected_country: str = "",
                      expected_udid: str = "", expected_bundle_id: str = "") -> bool:
        self.calls.append(("install_store", store_id))
        return True

    def install_ipa(self, path: str, **_context: object) -> None:
        self.calls.append(("install_ipa", path))


class FakeIconBook(QObject):
    """iconBook for screenshots: icons from a folder (``<store id>.png|jpg``), pre-rounded."""

    changed = Signal()

    def __init__(self, folder: Path | None = None, cache: Path | None = None) -> None:
        super().__init__()
        self.folder = folder
        self.cache = cache
        self._paths: dict[str, str] = {}

    @Property(int, notify=changed)
    def revision(self) -> int:
        return 0

    @Slot(str, result=str)
    def pathFor(self, key: str) -> str:
        if not key or self.folder is None:
            return ""
        if key in self._paths:
            return self._paths[key]
        url = ""
        for ext in (".png", ".jpg"):
            path = self.folder / f"{key}{ext}"
            if path.is_file():
                url = QUrl.fromLocalFile(str(self._rounded(path))).toString()
                break
        self._paths[key] = url
        return url

    def _rounded(self, path: Path) -> Path:
        if self.cache is None:
            return path
        from PySide6.QtCore import QRectF, Qt
        from PySide6.QtGui import QImage, QPainter, QPainterPath

        self.cache.mkdir(parents=True, exist_ok=True)
        out = self.cache / (path.stem + ".png")
        if out.is_file():
            return out
        src = QImage(str(path))
        size = 256
        img = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(0, 0, size, size), size * 0.23, size * 0.23)
        painter.setClipPath(clip)
        painter.drawImage(QRectF(0, 0, size, size), src)
        painter.end()
        img.save(str(out), "PNG")
        return out
