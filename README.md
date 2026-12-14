<p align="center">
  <img src="packaging/icons/AppRestore-1024.png" width="112" alt="Иконка AppRestore">
</p>

<h1 align="center">AppRestore</h1>

> [!CAUTION]
> **До выяснения причин сообщения о блокировке избегайте нового входа в Apple Account.** Причина ограничения неизвестна. Прекратите попытки при запросе проверки личности, блокировке или повторяющихся запросах кода. Для установки сохранённого IPA локальный вход в AppRestore не нужен.
>
> **Windows 0.4.1 и старше.** Сохраните проверенную копию своих IPA и документов вне папки программы. Не запускайте встроенную замену папки. Распакуйте новый архив в отдельную пустую папку и сохраните прежнюю.
>
> **New Apple Account sign-ins are under review.** Avoid signing in again. On Windows, back up personal files outside the application directory before upgrading manually.

<p align="center">
  Возвращает на iPhone сгруженные и удалённые приложения.<br>
  Windows и macOS · iPhone по USB · ваш Apple ID
</p>

<p align="center">
  <a href="https://github.com/J3ckJ/AppRestore/actions/workflows/ci.yml"><img src="https://github.com/J3ckJ/AppRestore/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://github.com/J3ckJ/AppRestore/releases/latest"><img src="https://img.shields.io/github/v/release/J3ckJ/AppRestore" alt="Release"></a>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/License-GPLv3-blue.svg" alt="License: GPL v3"></a>
</p>

> **Статус:** beta · Версия 0.4.1. Windows и macOS · проект не связан с Apple Inc.

## Что это

Бывает, что iPhone сам выгрузил приложение, чтобы освободить место, а в
App Store кнопки «Загрузить» уже нет: приложение убрали из магазина или оно
недоступно в вашей стране. AppRestore помогает вернуть такое приложение.

- **Сгруженные** (ярлык на экране остался, а самого приложения нет):
  программа просит iPhone докачать их сам, а если не выходит, скачивает
  через ваш Apple ID и ставит.
- **Удалённые** (ярлыка уже нет): найдите приложение по имени, ссылке
  `apps.apple.com` или номеру в App Store, и программа его поставит.
- **Свои файлы IPA**: если у вас сохранён файл приложения, его можно
  поставить на телефон.

Программа запускается на вашем компьютере. Вход в Apple ID нужен для запросов к покупкам и загрузкам магазина. iOS проверяет право на установку и может отказать даже при наличии локального файла.

![Главный экран AppRestore](docs/screenshots/overview.png)

## Скачать

В этой ветке описана подготовка следующего выпуска. В опубликованной 0.4.1 этих изменений нет. Проверяйте номер версии и имена файлов на странице
[последнего выпуска](https://github.com/J3ckJ/AppRestore/releases/latest).
Есть две версии, выберите одну.

### Графическая версия (для всех, без командной строки)

Обычная программа с окном и кнопками. Python и терминал не нужны, всё нужное
уже внутри.

| Система | Файл |
|---|---|
| Windows 10/11 (64 бит) | [AppRestore-GUI-Windows-safe.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-GUI-Windows-safe.zip) |
| macOS на Apple Silicon (M1 и новее) | [AppRestore-GUI-macOS.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-GUI-macOS.zip) |
| macOS на Intel | [AppRestore-GUI-macOS-Intel.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-GUI-macOS-Intel.zip) |

Для Mac с процессором Intel выберите отдельную сборку
`AppRestore-GUI-macOS-Intel.zip`; сборка без `Intel` предназначена для Apple Silicon.

### Терминальная версия

Меню в окне терминала. Подходит, если вам удобна командная строка или вы
хотите запускать команды из скриптов. Работает и на Mac с Intel. Ставится одной командой.

| Система | Файл |
|---|---|
| Windows 10/11 | [install.ps1](https://github.com/J3ckJ/AppRestore/releases/latest/download/install.ps1) |
| macOS (Apple Silicon и Intel) | [install.sh](https://github.com/J3ckJ/AppRestore/releases/latest/download/install.sh) |

Как поставить, написано ниже, в разделе
[Установка терминальной версии](#установка-терминальной-версии).

Готовая терминальная версия без установки Python — распакуйте архив и
запустите `apprestore` из папки `AppRestore-CLI` (подробности в `README.txt`
внутри архива):

| Система | Файл |
|---|---|
| Windows 10/11 (x64) | [AppRestore-CLI-Windows.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-CLI-Windows.zip) |
| macOS на Apple Silicon | [AppRestore-CLI-macOS.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-CLI-macOS.zip) |
| macOS на Intel | [AppRestore-CLI-macOS-Intel.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-CLI-macOS-Intel.zip) |

Сборка для macOS имеет локальную подпись ad hoc. Подписи Developer ID и нотариального заверения пока нет. При предупреждении ОС проверьте происхождение архива до запуска.

Контрольные суммы SHA-256 всех файлов лежат в
[SHA256SUMS.txt](https://github.com/J3ckJ/AppRestore/releases/latest/download/SHA256SUMS.txt).

## Что нужно

- компьютер с **Windows 10/11 (64 бит)** или **macOS**;
- iPhone и кабель **USB**. Экран телефона разблокирован, на вопрос «Доверять
  этому компьютеру?» ответьте **Доверять**;
- интернет;
- Apple ID, на котором это приложение уже было (покупалось или скачивалось),
  либо свой файл IPA. Бесплатное приложение можно получить на Apple ID прямо
  из программы.

## Графическая версия

### Windows

1. Скачайте `AppRestore-GUI-Windows-safe.zip` из выпуска с исправлениями.
2. Выполните `Get-FileHash -Algorithm SHA256 .\AppRestore-GUI-Windows-safe.zip`. Сверьте результат с `SHA256SUMS.txt` из того же выпуска. Дополнительно проверьте происхождение архива по инструкции ниже.
3. Распакуйте проверенный файл в отдельную пустую папку, например `%USERPROFILE%\Apps\AppRestore`. Оставьте библиотеку `%USERPROFILE%\AppRestore\ipas` и прежнюю папку на месте.
4. Откройте `AppRestore.exe`. При несовпадении суммы или источника остановитесь.

### macOS

1. Скачайте [AppRestore-GUI-macOS.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-GUI-macOS.zip)
   для Apple Silicon или [AppRestore-GUI-macOS-Intel.zip](https://github.com/J3ckJ/AppRestore/releases/latest/download/AppRestore-GUI-macOS-Intel.zip)
   для Intel.
2. Проверьте, что архив не подменён. Сборка не подписана и не нотаризована
   Apple, поэтому macOS её не знает и проверить её можете только вы. В
   «Терминале» выполните `shasum -a 256 ~/Downloads/AppRestore-GUI-macOS.zip`
   (для Intel подставьте имя `AppRestore-GUI-macOS-Intel.zip`) и сравните результат со строкой этого файла в
   [SHA256SUMS.txt](https://github.com/J3ckJ/AppRestore/releases/latest/download/SHA256SUMS.txt).
   Если не совпадает, не открывайте программу.
3. Распакуйте архив в новую папку, оставьте прежнюю копию до проверки новой. При предупреждении Gatekeeper проверьте происхождение загрузки.

### Как пользоваться

1. Подключите iPhone кабелем, разблокируйте и подтвердите доверие своему компьютеру.
2. Проверьте выбранное устройство. Откройте **Файлы IPA** для локальной установки.
3. Для сгруженных приложений отметьте нужные строки вручную. При неопределённом результате проверьте состояние приложения на iPhone до следующего запуска.
4. Действие **Найти другое приложение** открывает поиск. Для ручного ввода ID используйте **Восстановить из истории**. Сверьте название, ID и аккаунт перед подтверждением.

![Поиск и установка приложения](docs/screenshots/install.png)

В разделе **Файлы IPA** (в классическом окне — **Библиотека IPA**) действие
**Скачать IPA из App Store** берёт список приложений с телефона и скачивает
доступные для вашего Apple ID IPA из магазина. Это не извлечение установленной
версии: скачанная версия может отличаться, а данные приложения с телефона
не копируются.

Файл IPA может содержать email Apple ID и данные лицензии. Не отправляйте его в поддержку и не публикуйте.

По умолчанию новые лицензии не запрашиваются. Добавление бесплатного приложения на аккаунт является отдельной транзакцией. Оно требует вашего явного разрешения и подтверждённой нулевой цены для магазина активного аккаунта. При неопределённом ответе сначала проверьте покупки в App Store. Экспорт IPA не даёт согласия на новую лицензию.

### Обновление

Откройте **Настройки → Проверить обновления**. Кнопка **Скачать и проверить** сохраняет проверенный архив в новой подпапке «Загрузок». При отсутствии признака неизменяемости выпуска или нужных хешей доступна ссылка на страницу выпуска. Программа не заменяет свои файлы и не удаляет старую папку. Завершите текущие задачи и установите новую копию отдельно.

SHA‑256 проверяет совпадение байтов. Если хеш и архив взяты из одного места, этого недостаточно для проверки издателя. Для новых сборок с GitHub Artifact Attestations можно проверить подпись сборочного процесса. Замените имя файла на скачанное.

```bash
gh attestation verify AppRestore-GUI-Windows-safe.zip --repo J3ckJ/AppRestore --signer-workflow J3ckJ/AppRestore/.github/workflows/release.yml
```
Проверьте, что указанный в результате тег соответствует нужному выпуску. Доверие к репозиторию и его workflow остаётся необходимым.

## Установка терминальной версии

Установщик скачивает архив с исходным кодом нужной версии, сверяет его
контрольную сумму SHA-256 и ставит AppRestore только для вашего пользователя,
без прав администратора. В подготовленном выпуске используется ipatool 2.8.1-apprestore.2.

Сначала скачайте установщик и `SHA256SUMS.txt` из одного выпуска. Сверьте хеш, проверьте сборку через `gh attestation verify`, прочитайте скрипт и только затем запустите скачанный файл.

#### Windows

```powershell
Get-FileHash -Algorithm SHA256 .\install.ps1
gh attestation verify install.ps1 --repo J3ckJ/AppRestore --signer-workflow J3ckJ/AppRestore/.github/workflows/release.yml
```

После проверки выполните `.\install.ps1`, затем `apprestore`.

#### macOS

```bash
shasum -a 256 install.sh
gh attestation verify install.sh --repo J3ckJ/AppRestore --signer-workflow J3ckJ/AppRestore/.github/workflows/release.yml
```

После проверки выполните `/bin/bash install.sh`, затем `export PATH="$HOME/.local/bin:$PATH"` и `apprestore`.

### Из исходного кода выпуска

Используйте именно проверенный `AppRestore-<версия>-source.zip` с заполненными хешами ipatool. Для разработки из Git см. [запуск из исходников](docs/RUN-FROM-SOURCE.md). Поддерживаемые версии Python для CLI — 3.11–3.13.

```powershell
.\install-windows.ps1
apprestore
```

```bash
./install-macos.sh && export PATH="$HOME/.local/bin:$PATH"
apprestore
```

**Обновление терминальной версии:** выполните ту же команду установки ещё раз.
Установщик сначала собирает новую версию отдельно и только потом заменяет
старую.

### Как пользоваться терминальной версией

1. Подключите iPhone по USB, разблокируйте его и нажмите **Доверять**.
2. Запустите `apprestore` без параметров: откроется меню.
3. **A**: вход в Apple ID. **B**: проверка и установка нужных компонентов
   (`doctor` и `setup`).
4. **1**: сгруженные приложения (ярлык остался на экране).
5. **2**: удалённые приложения без ярлыка (поиск по имени, номеру в App Store
   или ссылке).

Команды:

```text
apprestore --version
apprestore doctor
apprestore devices
apprestore offloaded
apprestore missing
apprestore search "название"
apprestore download com.example.app
apprestore download --store-id 1234567890
apprestore install path\to\app.ipa
apprestore restore
apprestore restore-missing
apprestore restore-missing --store-id 1234567890
```

Флаг `--acquire-license` означает явное согласие получить бесплатное приложение на конкретный Apple ID. Используйте его только для выбранных приложений после проверки аккаунта. Для обычной загрузки своих покупок этот флаг не нужен. Значение явного `--email` может попасть в историю оболочки. По умолчанию при входе адрес запрашивается интерактивно.

На Windows драйвер Apple для USB ставится командой `apprestore setup`, если
`apprestore doctor` его не находит.

## Частые вопросы

**Телефон не виден.** Проверьте кабель, разблокируйте экран и нажмите
«Доверять этому компьютеру». В графической версии откройте раздел «Проверки»,
в терминальной выполните `apprestore devices` и `apprestore doctor`. На
Windows нужен драйвер Apple для USB: поставьте приложение «Устройства Apple»
(Apple Devices) или iTunes, либо выполните `apprestore setup`.

**Apple просит код.** Подтверждайте только собственный запрос. При неожиданном запросе, отклонённом коде или ограничении аккаунта остановитесь. Узнайте статус в штатном интерфейсе Apple.

**Пароль связки ключей** защищает локальное хранилище ipatool. Для файловой связки используется один пароль на компьютерный профиль. Служебное состояние устройства сохраняется после выхода. При смене аккаунта используйте прежний пароль связки и не вводите вместо него пароль Apple ID.

При первом входе ipatool может скачать библиотеку Unicorn и системные компоненты Apple. Повторять попытку при задержке не нужно.

**Приложения больше нет в App Store.** Если оно было на вашем Apple ID, часто
помогает поиск по номеру приложения или по ссылке на его страницу. Иначе
нужен свой сохранённый файл IPA.

**Поиск в архиве** отключён по умолчанию. Переключатель «Искать в архиве» разрешает передачу преобразованного текста запроса и страны в Internet Archive. Отдельно разработчики могут включить поиск через IPA Filezone и веб-поисковики переменной `APPRESTORE_EXTERNAL_SEARCH=1`. Для запроса значка сайта у Google используется `APPRESTORE_EXTERNAL_ICONS=1`. Не вставляйте личные данные в поиск.

**Сеть.** Указывайте явный `HTTPS_PROXY` для обязательного HTTPS-прокси. Проверяйте исключения `NO_PROXY`. ipatool учитывает поддерживаемые настройки системного прокси. Не все сценарии автоматической настройки ОС доступны дочерним процессам.

## Безопасность и приватность

- Вход выполняет комплектный ipatool. В GUI секреты проходят через память приложения и псевдотерминал. Сеанс и cookies хранятся в связке ключей. Переход старых записей происходит при их открытии. Неоткрытые старые резервные копии могут всё ещё содержать сохранённый пароль.
- Проверка текущей сессии и чтение истории могут обращаться к Apple. Новый вход требует действий пользователя. История может быть неполной. Отсутствие приложения в списке не доказывает отсутствие лицензии.
- Каталог и значки запрашиваются по сети. Локально могут остаться метаданные аккаунтов и устройств, кэш покупок, журнал получения лицензий и личные IPA.
- Выход очищает локальную сессию. Он не отзывает все сеансы Apple на других устройствах. Подробнее см. [SECURITY.md](SECURITY.md).
- Не прикладывайте к сообщениям об ошибке IPA, UDID, email, пароли и полные журналы.

При удалении Windows CLI данные сохраняются по умолчанию. `uninstall-windows.ps1` принимает отдельные ключи `-PurgeUserData` для профиля AppRestore, `-PurgeIpas` для штатной библиотеки и `-PurgeIpaToolData` для общих данных ipatool. Сначала используйте `-WhatIf`. Пользовательские каталоги проверьте отдельно.

## Ограничения

- только законный путь: ваш Apple ID и ваши файлы IPA;
- защита приложений (DRM) не обходится, пиратские IPA не поддерживаются;
- графическая версия для macOS собирается отдельно для Apple Silicon и Intel
  и не подписана в Apple;
- сборки для Windows не подписаны, поэтому SmartScreen показывает
  предупреждение;
- Linux не поддерживается;
- вернуть приложение, которое убрали из магазина, получится, только если Apple
  ещё отдаёт его вашему Apple ID;
- это beta: смотрите последний выпуск и [список изменений](./CHANGELOG.md).

## Лицензия и сторонние компоненты

AppRestore распространяется по лицензии [GNU GPL v3](./LICENSE).

Главные компоненты:

- **ipatool 2.8.1** (MIT): вход в Apple ID и загрузка IPA;
- **pymobiledevice3**: связь с iPhone по USB;
- **PySide6 (Qt)**: окно графической версии;
- **Unicorn 2.1.4**: служебный компонент, который ipatool скачивает сам при
  первом входе.

Полный список и суммы SHA-256: [THIRD_PARTY_NOTICES.md](./THIRD_PARTY_NOTICES.md).

## Участие и выпуск

- как помочь проекту: [CONTRIBUTING.md](./CONTRIBUTING.md);
- как выпускать новую версию: [docs/RELEASING.md](./docs/RELEASING.md);
- история изменений: [CHANGELOG.md](./CHANGELOG.md).

В новом формате выпуска к архивам, установщикам и контрольным суммам добавлены три архива ipatool. Процесс описан в [инструкции по выпуску](docs/RELEASING.md).

## English summary

AppRestore restores apps on your iPhone over USB from eligible App Store downloads or your own IPA files. Avoid a new Apple Account sign-in while the lockout report is under review. Check the exact release tag, SHA-256 and build attestation before running any download. Keep personal IPAs and your previous installation until you have verified the upgrade. IPA files may contain your email address and license information.
