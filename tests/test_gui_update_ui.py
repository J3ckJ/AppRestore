from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("pytestqt")

from PySide6.QtWidgets import QApplication

from apprestore_gui import updater
from apprestore_gui.update_dialog import UpdateDialog


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def _info(installable=True, latest="0.3.0"):
    return updater.UpdateInfo(
        current="0.2.4",
        latest=latest,
        tag="v" + latest,
        notes="## Что нового\n* Окно",
        immutable=True,
        asset_name="AppRestore-GUI-Windows-safe.zip" if installable else None,
        asset_digest="sha256:" + "a"*64,
        asset_size=5 * 1024 * 1024,
        checksums_size=128, checksums_digest="sha256:" + "b"*64,
    )


def test_dialog_does_nothing_without_consent(qapp, qtbot):
    prepared = []
    dialog = UpdateDialog(_info(), frozen=True, prepare=lambda *a: prepared.append(a),
                          confirm=lambda *_: False)
    qtbot.addWidget(dialog)
    assert "Окно" in dialog.notes.toPlainText()
    dialog.update_button.click()
    assert prepared == []
    assert dialog.update_button.isEnabled()


def test_dialog_only_saves_archive_and_opens_folder_on_click(qapp, qtbot, tmp_path, monkeypatch):
    opened = []
    monkeypatch.setattr("apprestore_gui.update_dialog.QDesktopServices.openUrl", opened.append)

    def prepare(info, progress):
        progress(1, 2)
        return tmp_path / "archive.zip"

    dialog = UpdateDialog(_info(), frozen=True, prepare=prepare, confirm=lambda *_: True)
    qtbot.addWidget(dialog)
    dialog.show()
    dialog.update_button.click()
    qtbot.waitUntil(lambda: dialog.update_button.text() == "Открыть папку")
    assert not opened and dialog.isVisible()
    assert "новую пустую папку" in dialog.status.text()
    dialog.update_button.click()
    assert Path(opened.pop().toLocalFile()) == tmp_path


def test_release_notes_are_plain_text(qapp, qtbot):
    from dataclasses import replace

    notes = "[link](file:///test) <img src=https://example.org>"
    dialog = UpdateDialog(replace(_info(), notes=notes), frozen=True)
    qtbot.addWidget(dialog)
    assert dialog.notes.toPlainText() == notes
    assert not dialog.notes.openExternalLinks() and not dialog.notes.openLinks()


def test_dialog_can_cancel_in_flight_download(qapp, qtbot):
    resume = threading.Event()

    def prepare(info, progress):
        resume.wait(5)
        progress(1, 2)
        return Path("unused")

    dialog = UpdateDialog(_info(), frozen=True, prepare=prepare, confirm=lambda *_: True)
    qtbot.addWidget(dialog)
    dialog.update_button.click()
    assert dialog.later_button.text() == "Отменить"
    dialog.later_button.click()
    resume.set()
    qtbot.waitUntil(lambda: "Загрузка отменена" in dialog.status.text())
    assert dialog.later_button.isEnabled() and dialog.update_button.isEnabled()
    assert dialog.update_button.text() == "Скачать и проверить"


def test_dialog_reports_failure_and_keeps_current_version(qapp, qtbot):
    def prepare(info, progress):
        raise updater.UpdateError("контрольная сумма не совпала")

    dialog = UpdateDialog(_info(), frozen=True, prepare=prepare, confirm=lambda *_: True)
    qtbot.addWidget(dialog)
    dialog.update_button.click()
    qtbot.waitUntil(lambda: "Не получилось" in dialog.status.text(), timeout=5000)
    assert "Текущая версия не тронута" in dialog.status.text()
    assert dialog.update_button.isEnabled()


@pytest.mark.parametrize("installable,frozen", [(False, True), (True, False)])
def test_update_button_disabled_when_not_possible(qapp, qtbot, installable, frozen):
    dialog = UpdateDialog(_info(installable=installable), frozen=frozen)
    qtbot.addWidget(dialog)
    assert not dialog.update_button.isEnabled()
    assert dialog.status.text()


def test_no_long_dashes_in_update_strings():
    root = Path(__file__).resolve().parents[1] / "apprestore_gui"
    for name in ("update_dialog.py", "updater.py"):
        assert "\u2014" not in (root / name).read_text(encoding="utf-8")


def test_settings_button_checks_and_reports_latest(qapp, qtbot, monkeypatch):
    from apprestore_gui.icons_cache import ArtworkCache
    from apprestore_gui.main_window import MainWindow
    from apprestore_gui.service_adapter import GuiService

    monkeypatch.setattr(updater, "check_for_update", lambda *a, **k: _info(latest="0.2.4"))
    window = MainWindow(GuiService(demo_mode=True), ArtworkCache())
    qtbot.addWidget(window)
    window.update_check_button.click()
    qtbot.waitUntil(lambda: "последняя версия" in window.update_status.text(), timeout=5000)
    assert window.update_check_button.isEnabled()

    shown = []
    monkeypatch.setattr(updater, "check_for_update", lambda *a, **k: _info())
    monkeypatch.setattr(window, "show_update_dialog", shown.append)
    window.update_check_button.click()
    qtbot.waitUntil(lambda: bool(shown), timeout=5000)
    assert shown[0].latest == "0.3.0"


def test_check_delayed_during_login_and_install(qapp, qtbot):
    from apprestore_gui.ui4b.fake_data import FakeSource
    from apprestore_gui.ui4b.qt_bridge import Restore4b

    source = FakeSource("missing")
    calls = []
    controller = Restore4b(source, update_check=lambda: calls.append(True))
    source.auth_phase = "need_code"
    controller.checkUpdates()
    assert not controller.settings["updateBusy"] and not calls
    source.auth_phase = "out"
    controller._checking_space = True
    controller.checkUpdates()
    assert not controller.settings["updateBusy"] and not calls
    shown = []
    controller.updateAvailable.connect(shown.append)
    controller._on_update_checked(_info())
    assert not shown
    controller._checking_space = False
    controller._on_update_checked(_info())
    assert shown
