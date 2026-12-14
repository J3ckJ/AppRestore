# Сторонние компоненты

AppRestore использует или устанавливает следующие сторонние проекты. Их собственные лицензии и уведомления сохраняют силу.

## pymobiledevice3 10.1.0

- Назначение: обнаружение iOS-устройств и установка IPA через протоколы Apple Mobile Device.
- Проект: <https://github.com/doronz88/pymobiledevice3>
- Лицензия upstream: GNU General Public License 3.0.
- Текст лицензии: <https://github.com/doronz88/pymobiledevice3/blob/v10.1.0/LICENSE>

Пакет и его транзитивные зависимости устанавливаются по hash-locked файлу
`requirements/runtime.lock`.

## hexdump 3.3

- Назначение: транзитивная зависимость `pymobiledevice3`;
- Проект: <https://bitbucket.org/techtonik/hexdump/>;
- Лицензия upstream: Public Domain.

PyPI публикует только source ZIP, поэтому репозиторий содержит его проверенную
копию `requirements/sources/hexdump-3.3.zip` и воспроизводимо собранный
universal wheel `requirements/wheels/hexdump-3.3-py3-none-any.whl`. Их SHA-256
и рецепт зафиксированы в `requirements/README.md` и
`requirements/runtime.lock`.

## ipatool 2.8.1

- Назначение: авторизация и загрузка IPA, доступных учётной записи App Store.
- Проект: <https://github.com/majd/ipatool>
- Лицензия upstream: MIT.
- Текст лицензии: <https://github.com/majd/ipatool/blob/3e84853e2e5d60540a5022b64895d496910144eb/LICENSE>
- Сборка: v2.8.1, коммит `3e84853e2e5d60540a5022b64895d496910144eb`, плюс патчи AppRestore из `packaging/patches/`. Архивы собираются вместе с AppRestore. SHA‑256 каждой платформы включается в установщик выпуска и в `SHA256SUMS.txt`. Маркер исправленной сборки — `2.8.1-apprestore.2`. Лицензия находится в `packaging/ipatool-LICENSE.txt` в репозитории.

## cryptography 50.0.0

Для macOS Intel сборка использует исходный архив [cryptography](https://pypi.org/project/cryptography/50.0.0/) с проверкой SHA‑256 и статическую библиотеку [OpenSSL 3](https://www.openssl.org/). Лицензии cryptography — Apache 2.0 или BSD, OpenSSL 3 — Apache 2.0.

## Unicorn Engine 2.1.4

- Назначение: `ipatool` 2.4+ подписывает авторизацию App Store через SAP, и
  подписчик исполняется в эмуляторе Unicorn.
- Проект: <https://github.com/unicorn-engine/unicorn>
- Лицензия upstream: GNU General Public License 2.0.

AppRestore не распространяет Unicorn. Библиотеку скачивает сам `ipatool` при
первом входе в Apple ID, сверяет по своим SHA-256 и кладёт в пользовательский
кэш (`%LOCALAPPDATA%\ipatool\unicorn` / `~/Library/Caches/ipatool/unicorn`).

## Apple

Apple, iPhone, iOS, App Store и iTunes — товарные знаки Apple Inc. AppRestore не является продуктом Apple и не аффилирован с Apple Inc.
