"""Open the 4b window (default of ``--ui quick``; old one: ``--ui quick-legacy``)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QSettings, QUrl
from PySide6.QtQml import QQmlApplicationEngine

QML_DIR = Path(__file__).resolve().parent.parent / "qml4b"
ONBOARDED_KEY = "ui4b/onboarded"


def qml_path() -> Path:
    return QML_DIR / "Main.qml"


def load(engine: QQmlApplicationEngine, controller: QObject, icon_book: QObject) -> bool:
    context = engine.rootContext()
    context.setContextProperty("ui", controller)
    context.setContextProperty("iconBook", icon_book)
    engine.load(QUrl.fromLocalFile(str(qml_path())))
    return bool(engine.rootObjects())


def _open_ipa_picker(controller: Any, keep: list[Any]) -> None:
    """Use a native asynchronous picker without the Qt Quick Fusion sizing loop."""
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QFileDialog

    if any(isinstance(d, QFileDialog) and d.isVisible() for d in keep):
        return
    profile = controller._profile()
    dialog = QFileDialog(None, "Файл IPA на этом компьютере")
    dialog.setFileMode(QFileDialog.FileMode.ExistingFile)
    dialog.setNameFilter("Файлы IPA (*.ipa)")
    dialog.setWindowModality(Qt.WindowModality.ApplicationModal)

    def selected(path: str) -> None:
        if controller._profile() == profile:
            controller.installIpaFile(path)

    def finished(_result: int) -> None:
        if dialog in keep:
            keep.remove(dialog)
        dialog.deleteLater()

    dialog.fileSelected.connect(selected)
    dialog.finished.connect(finished)
    keep.append(dialog)
    dialog.show()


def build(settings: QSettings) -> tuple[QQmlApplicationEngine | None, list[Any]]:
    """The real window: QuickSession (pymobiledevice3, ipatool_api, purchases cache,
    license_gate/license_guard), IconBook (icons_cache), region_probe. No fakes here:
    FakeSource lives only in tests, ``selftest`` and ``scripts/ui4b_screenshots.py``."""

    from apprestore_gui.icons_cache import IconBook
    from apprestore_gui.popular_apps import ICON_SITES
    from apprestore_gui.quick_session import QuickSession
    from apprestore_gui.ui4b.qt_bridge import Restore4b, SessionSource
    from apprestore_gui.ui4b.settings import ARCHIVE_DEFAULT, ARCHIVE_KEY

    session = QuickSession()
    icon_book = IconBook()
    source = SessionSource(session)
    controller = Restore4b(
        source,
        onboarded=bool(settings.value(ONBOARDED_KEY, False, type=bool)),
        archive_search=bool(settings.value(ARCHIVE_KEY, ARCHIVE_DEFAULT, type=bool)),
    )

    def remember_onboarding() -> None:
        if controller.onboarding.finished and not settings.value(ONBOARDED_KEY, False, type=bool):
            settings.setValue(ONBOARDED_KEY, True)

    def queue_icons() -> None:
        home: list[tuple[str, ...]] = []
        for item in controller.selection.items:
            home.append((item.store_id, item.bundle_id, ""))
        # phone tiles too: artwork from icons_cache, otherwise a Theme.iconPlaceholder square
        for app in source.phone_apps():
            home.append((app.store_id, app.bundle_id, ""))
        # «Найти», including «Часто ищут». Apple artwork first; a direct icon
        # URL or the public site mark when the listing no longer has artwork.
        # These go ahead of the home queue: the sheet is what the user is looking at.
        find: list[tuple[str, ...]] = []
        if controller.finder.open:
            for row in controller.finder.view.get("rows", []):
                store_id = str(row.get("storeId") or "")
                if row.get("kind") == "app" and store_id.isdigit():
                    find.append((store_id, "", ICON_SITES.get(store_id, ""), str(row.get("iconUrl") or "")))
        if find:
            icon_book.consider_async(find, front=True)
        history: list[tuple[str, ...]] = []
        if controller._history_open:
            for row in controller.history.get("rows", []):
                store_id = str(row.get("storeId") or "")
                if row.get("kind") == "app" and store_id.isdigit():
                    history.append((
                        store_id,
                        str(row.get("bundleId") or ""),
                        ICON_SITES.get(store_id, ""),
                    ))
        if history:
            icon_book.consider_async(history, front=True)
        icon_book.consider_async(home)

    def open_doc(path: str) -> None:
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def show_update(info: Any) -> None:
        # The shared download dialog needs QApplication.
        from PySide6.QtWidgets import QApplication

        if QApplication.instance() is None or not isinstance(QApplication.instance(), QApplication):
            return
        from apprestore_gui.update_dialog import UpdateDialog

        dialog = UpdateDialog(info, None)
        keep.append(dialog)
        dialog.open()

    controller.changed.connect(remember_onboarding)
    controller.archiveSearchChanged.connect(lambda on: settings.setValue(ARCHIVE_KEY, bool(on)))
    controller.updateAvailable.connect(show_update)
    controller.pickIpaRequested.connect(lambda: _open_ipa_picker(controller, keep))
    controller.openDocRequested.connect(open_doc)
    source.changed.connect(queue_icons)
    controller.finder.changed.connect(queue_icons)
    from PySide6.QtCore import QTimer

    # icons that were not found yet (network came up later) are retried by IconBook
    retry = QTimer()
    retry.setInterval(int(IconBook.RETRY_S * 1000))
    retry.timeout.connect(queue_icons)
    retry.start()
    engine = QQmlApplicationEngine()
    keep: list[Any] = [session, source, controller, icon_book, engine, retry]
    if not load(engine, controller, icon_book):
        return None, keep
    session.refresh()
    return engine, keep


def main(*, diagnostic_targets: list[tuple[str, str]] | None = None, diagnostic_output: Path | None = None,
         diagnostic_country: str = "", diagnostic_owned_control: bool = False) -> int:
    from PySide6.QtQuickControls2 import QQuickStyle
    from PySide6.QtWidgets import QApplication

    from apprestore_gui.ui_icons import app_icon

    QQuickStyle.setStyle("Basic")
    # QApplication (not QGuiApplication): «Проверить обновления» reuses the old UpdateDialog
    app = QApplication([sys.argv[0]])
    app.setApplicationName("AppRestore")
    app.setWindowIcon(app_icon())
    engine, keep = build(QSettings("AppRestore", "AppRestore"))
    if engine is None:
        return 1
    if diagnostic_targets and diagnostic_output is not None:
        from apprestore_gui.download_diagnostics import DownloadDiagnostics
        keep.append(DownloadDiagnostics(keep[0], diagnostic_targets, diagnostic_output,
                                        expected_country=diagnostic_country, owned_control=diagnostic_owned_control))
    app.exec()
    del keep
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
