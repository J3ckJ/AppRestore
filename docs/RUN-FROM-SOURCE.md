# Разработка и проверка AppRestore

Используйте полный checkout нужного коммита Git. Вложение выпуска `AppRestore-<версия>-source.zip` предназначено для установки CLI. Автоматические архивы GitHub и исходный checkout не содержат хешей нативных файлов будущего выпуска. Сценарий публикации вставляет их перед упаковкой.

Нужны 64-разрядный Python 3.11–3.13, Git и Bash. Для сборки GUI используется Python 3.12. На Windows подойдёт Git Bash, на macOS нужны инструменты командной строки Xcode. Для связи с iPhone на Windows нужен драйвер Apple Devices или iTunes. Для автономных тестов устройство не требуется.

## Окружение

На Intel Mac сначала в отдельном окружении Python 3.11 с Rust, OpenSSL 3 из Homebrew и инструментами Xcode выполните `python packaging/intel_crypto.py build`. Сценарий соберёт колесо и изменит локальный `requirements/runtime.lock`. Не отправляйте локальный хеш и колесо в Git. В подготовленном исходном архиве CLI этот шаг уже выполнен сборщиком.

В корне полного checkout создайте окружение и активируйте его в Bash.

```bash
python -m venv .venv
if [ -f .venv/Scripts/activate ]; then source .venv/Scripts/activate; else source .venv/bin/activate; fi
python -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements/build.lock -r requirements/test.lock
python -m pip install --require-hashes --only-binary=:all: --no-deps --find-links requirements/wheels -r requirements/runtime.lock
python -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements/gui-build.txt
python -m pip install --no-deps --no-build-isolation .
python -m pip check
QT_QPA_PLATFORM=offscreen QT_QUICK_BACKEND=software QT_QUICK_CONTROLS_STYLE=Basic python -m pytest -q
```

## Клиент магазина

Для работы магазина в полном checkout соберите проверяемый вариант из Git. Сценарий для macOS и Linux использует Go 1.26.12 и может скачать его локально. На Windows вместо первой команды выполните действия из [инструкции по сборке](../packaging/BUILD-ipatool.md). Путь поиска и проверка версии описаны в [инструкции ipatool](../packaging/BUILD-ipatool.md).

```bash
bash packaging/bootstrap-ipatool.sh
python apprestore.py doctor
python -m apprestore_gui --ui quick
```

Для демонстрации без рабочего профиля используйте `python -m apprestore_gui --ui widgets --demo`. Параметры `--demo` и `--screenshot-dir` для Quick отклоняются до создания реальной сессии. Не вводите реальный пароль для теста. Без установленного ipatool проверяйте только локальные сценарии. См. [границы доступа к Apple](IPATOOL-AUDIT.md).
