# Выпуск AppRestore

Релиз AppRestore публикует только GitHub Actions из неизменяемого
semver-тега вида `vMAJOR.MINOR.PATCH`. Вручную загружать `install.ps1`,
`install.sh` или source ZIP в GitHub Release не нужно.

## 1. Подготовить версию

Работайте в отдельной ветке. Обновите одну и ту же версию без префикса `v` в:

- `pyproject.toml`;
- `apprestore_core/__init__.py`;
- `install-windows.ps1`;
- `install-macos.sh`;
- `scripts/build-release.py`.

Добавьте датированную запись в `CHANGELOG.md`. Не заявляйте в changelog о
функции, которую не проверяет код или тест.

Builder сам отвергает рассинхронизацию этих версий:

```powershell
python scripts\build-release.py
```

## 2. Проверить до слияния

Минимальный локальный gate на Windows:

Команды воспроизведения wheel выполняются в отдельном окружении CPython
3.12.13; остальные проверки поддерживают Python 3.11–3.13.

```powershell
python -m pytest -q
python -m compileall -q apprestore.py apprestore_core scripts tests
python -m pip install --require-hashes --only-binary=:all: --no-deps -r requirements\wheel-build.lock
python scripts\rebuild-vendored-wheel.py --check
python scripts\build-release.py
Get-Content dist\SHA256SUMS.txt
```

На macOS дополнительно:

```bash
/bin/bash -n apprestore.sh install-macos.sh scripts/install.sh.in
python -m pytest -q
python scripts/build-release.py
(cd dist && shasum -a 256 -c SHA256SUMS.txt)
```

Перед слиянием должны пройти все jobs обычного `CI`. Каталог `dist/` в commit
не включается: release-workflow собирает assets заново из tagged source.

## 3. Создать тег

После слияния убедитесь, что локальный `main` совпадает с `origin/main` и
рабочее дерево чистое:

```powershell
git switch main
git pull --ff-only origin main
git status --short
python apprestore.py --version
```

Если команда печатает, например, `0.2.0`, создайте аннотированный тег на этом
же commit:

```powershell
git tag -a v0.2.0 -m "AppRestore 0.2.0"
git push origin v0.2.0
```

Не используйте `--force` и не переносите уже отправленный release-тег на другой
commit.

## 4. Проверки выпуска

Перед созданием тега убедитесь, что в настройках репозитория включены неизменяемые выпуски, есть разрешения GitHub Artifact Attestations и проверены права на публикацию. Без признака `immutable` GUI предлагает только переход на страницу выпуска. Для перехода с 0.4.1 имя Windows GUI должно остаться `AppRestore-GUI-Windows-safe.zip`. Не добавляйте архив под прежним именем.

1. Сценарий сверяет тег и версию, проверяет принадлежность коммита основной ветке, тесты Windows и macOS, воспроизводимость vendored wheel и синтаксис сценариев.
2. На каждой платформе собирается ipatool. Проверки включают справку реального файла и совместимость с Python. Оба варианта приложения комплектуются одной и той же сборкой. Для Intel macOS создаётся проверяемое колесо cryptography из исходников. Его хеш добавляется в локальный lock и исходный архив.
3. Все три архива помощника передаются в `packaging/pin_helpers.py`. Сценарий проверяет состав и маркеры, затем в рабочей копии CI вставляет SHA‑256 в нативные установщики. Без этого шага исходные установщики из Git не принимают загрузку. Локальный запуск `scripts/build-release.py` без нативных артефактов годится только для проверки структуры.
4. Сборщик дважды пакует исходную версию CLI, пересобирает её из распакованного ZIP, сравнивает байты. Отдельно прикладываются GUI и CLI для трёх платформ и три архива ipatool. Итого 13 файлов, включая установщики и список SHA‑256.
5. Перед публикацией GitHub Actions сверяет суммы и создаёт подтверждения происхождения артефактов. Используется черновик выпуска. Существующий тег не перезаписывается. Проверьте `gh attestation verify <файл> --repo J3ckJ/AppRestore --signer-workflow J3ckJ/AppRestore/.github/workflows/release.yml` и тег в результате.
6. В чистых профилях обеих ОС проверьте первый запуск, установку из исходного ZIP, сохранность прежней библиотеки, отмену скачивания и ручной переход на новую сборку. Для macOS нужны обе архитектуры. Отдельно нужны USB-проверки с реальным устройством. Не используйте реальные логины для автоматических тестов.

В случае ошибки остановите распространение проблемного файла, сохраните журнал проверок и выпустите исправление отдельной версией. Не переносите уже опубликованный тег. Подпись GitHub workflow не является подписью Developer ID, нотариальным заверением Apple или Authenticode.
