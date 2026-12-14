# Сборка комплектного ipatool

Коммит `3e84853e2e5d60540a5022b64895d496910144eb` проекта majd/ipatool, патчи 0001–0009 и 0015 из [манифеста сборки](build-ipatool.sh), Go 1.26.12. Маркер исполнения `ipatool version 2.8.1-apprestore.2`. Имя архива сохраняет базовую версию 2.8.1. Старые архивы этой версии не подходят.

На macOS и Linux из корня проекта запустите `bash packaging/bootstrap-ipatool.sh` для установки в `bin`. Для выпуска на Windows используется `bash packaging/build-ipatool.sh windows-amd64`, для macOS — аргумент `macos-arm64` или `macos-amd64` на соответствующем хосте. Для проверки Go на Linux есть `linux-amd64`. Linux не является поддерживаемой сборкой приложения.

Сценарий проверяет коммит, SHA‑256 каждого патча и целостность модулей. После генерации тестовых объектов выполняются тесты. В `dist/ipatool` ожидается архив с одним исполняемым файлом в `bin`. Используйте его при упаковке GUI и CLI. Установщики получают хеш именно этого архива через `packaging/pin_helpers.py` в сборочном процессе. Не заменяйте его бинарником из PATH. Локальная версия подтверждает совместимость, происхождение проверяется отдельно.

Перед сменой версии синхронизируйте `paths.IPATOOL_BUILD`, `packaging/fetch_ipatool.py`, сценарии сборки, установщики и workflow. Обновите тесты совместимости. [Описание изменений и проверок](../docs/IPATOOL-AUDIT.md).

### Windows x64 из исходников

Установите Git for Windows, Python и Go 1.26.12. В Git Bash из корня проекта соберите helper, затем извлеките ровно тот файл, который прошёл проверки.

```bash
bash packaging/build-ipatool.sh windows-amd64
mkdir -p bin
tar -xOzf dist/ipatool/ipatool-2.8.1-windows-amd64.tar.gz bin/ipatool-2.8.1-windows-amd64.exe > bin/ipatool.exe
cp packaging/ipatool-LICENSE.txt bin/
python -I packaging/check_helper.py bin/ipatool.exe
```
