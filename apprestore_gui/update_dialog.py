"""Check GitHub releases, save a verified ZIP, leave installation to the user."""

from __future__ import annotations

import threading
import time
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QStandardPaths, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from apprestore_core.frozen import is_frozen
from apprestore_gui import updater
from apprestore_gui.errors import explain_update_error

_DOWNLOADING = threading.Lock()


def prepare_update(info: updater.UpdateInfo, progress: updater.Progress | None = None) -> Path:
    folder = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
    if not folder or not Path(folder).is_absolute():
        raise updater.UpdateError("папка загрузок недоступна")
    return updater.download_update(info, Path(folder), progress=progress)


def _mb(value: int) -> str:
    return f"{value / (1024 * 1024):.1f} МБ"


class UpdateDialog(QDialog):
    _progress = Signal(int, int)
    _ready = Signal(object)
    _failed = Signal(str)

    def __init__(
        self,
        info: updater.UpdateInfo,
        parent: QWidget | None = None,
        *,
        frozen: bool | None = None,
        prepare: Callable[..., Path] = prepare_update,
        confirm: Callable[[QWidget, str], bool] | None = None,
    ) -> None:
        super().__init__(parent)
        self.info = info
        self._frozen = is_frozen() if frozen is None else frozen
        self._prepare = prepare
        self._confirm = confirm or _ask_yes_no
        self._progress.connect(self._on_progress)
        self._ready.connect(self._on_ready)
        self._failed.connect(self._on_failed)
        self._busy = False
        self._cancel = threading.Event()
        self._saved: Path | None = None
        self.setWindowTitle("Обновление AppRestore")
        self.setMinimumSize(520, 420)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(10)
        title = QLabel(f"Доступна версия {info.latest}")
        title.setStyleSheet("font-size:18px;font-weight:600;border:none;")
        layout.addWidget(title)
        layout.addWidget(QLabel(f"Сейчас установлена {info.current}. Что нового"))

        self.notes = QTextBrowser()
        self.notes.setOpenLinks(False)
        self.notes.setOpenExternalLinks(False)
        self.notes.setPlainText(info.notes or "Описание изменений не указано.")
        layout.addWidget(self.notes, 1)

        self.status = QLabel("")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        buttons = QHBoxLayout()
        self.page_button = QPushButton("Страница релиза")
        self.page_button.clicked.connect(self._open_page)
        buttons.addWidget(self.page_button)
        buttons.addStretch(1)
        self.later_button = QPushButton("Закрыть")
        self.later_button.clicked.connect(self.reject)
        buttons.addWidget(self.later_button)
        self.update_button = QPushButton("Скачать и проверить")
        self.update_button.setObjectName("primary")
        self.update_button.clicked.connect(self.start_update)
        buttons.addWidget(self.update_button)
        layout.addLayout(buttons)

        if not info.installable:
            self.update_button.setEnabled(False)
            self.status.setText(
                "GitHub не подтвердил неизменяемый выпуск с проверяемым архивом для вашей системы. "
                "Загрузка в программе отключена. Подробности на странице релиза."
            )
        elif not self._frozen:
            self.update_button.setEnabled(False)
            self.status.setText("Программа запущена из исходников. Выберите нужный тег в Git.")
        else:
            self.status.setText(
                f"{info.asset_name} ({_mb(info.asset_size)}). Архив сохранится в «Загрузках». "
                "Проверка SHA-256 подтверждает совпадение с публикацией GitHub. "
                "Установите обновление вручную в отдельную пустую папку."
            )

    def _open_page(self) -> None:
        QDesktopServices.openUrl(QUrl(updater.release_page(self.info.tag)))

    def start_update(self) -> None:
        if self._saved is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._saved.parent)))
            return
        if self._busy or not (self.info.installable and self._frozen):
            return
        if not self._confirm(self, f"Скачать и проверить версию {self.info.latest}? Текущая папка останется прежней."):
            return
        if not _DOWNLOADING.acquire(blocking=False):
            self.status.setText("Уже идёт загрузка. Дождитесь её завершения.")
            return
        self._busy = True
        self._cancel.clear()
        self.update_button.setEnabled(False)
        self.later_button.setText("Отменить")
        self.progress.setVisible(True)
        self.progress.setRange(0, 0)
        self.status.setText("Скачиваю обновление…")

        last_signal = 0.0

        def progress(done: int, total: int) -> None:
            nonlocal last_signal
            if self._cancel.is_set():
                raise updater.UpdateError("загрузка отменена")
            now = time.monotonic()
            if now - last_signal >= 0.1 or done == total:
                self._progress.emit(done, total)
                last_signal = now

        def work() -> None:
            try:
                try:
                    path = self._prepare(self.info, progress)
                except updater.UpdateError as exc:
                    self._failed.emit(str(exc))
                except Exception:
                    self._failed.emit("загрузка прервалась")
                else:
                    self._ready.emit(path)
            finally:
                _DOWNLOADING.release()

        try:
            threading.Thread(target=work, name="apprestore-update-download", daemon=True).start()
        except RuntimeError:
            _DOWNLOADING.release()
            self._on_failed("не удалось начать загрузку")

    def reject(self) -> None:
        if self._busy:
            self._cancel.set()
            self.later_button.setEnabled(False)
            self.status.setText("Отменяю загрузку…")
            return
        super().reject()

    def _on_progress(self, done: int, total: int) -> None:
        if total > 0 and not self._cancel.is_set():
            self.progress.setRange(0, 1000)
            self.progress.setValue(min(1000, int(done * 1000 / total)))
            self.status.setText(f"Скачиваю обновление… {_mb(done)} из {_mb(total)}")

    def _finish(self) -> None:
        self._busy = False
        self.progress.setVisible(False)
        self.later_button.setText("Закрыть")
        self.later_button.setEnabled(True)
        self.update_button.setEnabled(True)

    def _on_failed(self, message: str) -> None:
        self._finish()
        if self._cancel.is_set():
            self.status.setText("Загрузка отменена. Текущая версия не тронута.")
            return
        self.status.setText(explain_update_error(message) + " Текущая версия не тронута.")

    def _on_ready(self, path: Path) -> None:
        self._finish()
        self._saved = path
        self.update_button.setText("Открыть папку")
        self.status.setText(
            f"Размер и SHA-256 совпали. Файл сохранён в {path}\n"
            "Дождитесь окончания текущих операций. Распакуйте архив в новую пустую папку. "
            "Сохраните старую папку и свои IPA."
        )


def _ask_yes_no(parent: QWidget, text: str) -> bool:
    answer = QMessageBox.question(
        parent, "Обновление AppRestore", text,
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes
