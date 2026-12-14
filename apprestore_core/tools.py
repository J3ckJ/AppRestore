from __future__ import annotations

import asyncio
import hashlib
import stat
from importlib import metadata as package_metadata
import importlib.util
import json
import os
import platform
import re
import site
import socket
import sys
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, Mapping

from .account_state import active_email, live_dir, session_lock
from .catalog import CatalogError, UDID_RE, installation_in_progress, parse_json_output, parse_udids
from .command import CommandError, Runner
from .frozen import frozen_module_command, is_frozen
from . import __version__
from .models import Device, DeviceAppState, DoctorCheck, RedownloadRequestState
from .paths import (
    IPATOOL_BUILD,
    ipatool_sap_assets_dir,
    ipatool_sap_runtime_dir,
    macos_system_proxy,
    resolve_tool,
    resolve_windows_system_tool,
    windows_system_proxy,
)



PURCHASE_TIMEOUT_SECONDS = 90.0

class ToolUnavailable(RuntimeError):
    pass


def _public_tool_failure(*chunks: str) -> str:
    """One short line from a failed tool, without an email address.

    ipatool prints progress first and the ``error="..."`` line last. Keeping
    the start of a long log drops that line, and the window then has nothing
    it can explain.
    """

    from .ipatool_api import scrub_line

    text = " ".join(scrub_line(" ".join(chunks)).split()).replace("<email>", "[email]")
    if not text:
        return ""
    text = re.sub(r"[\w.+\-]+@[\w.\-]+", "[email]", text)
    errors = re.findall(r'error="([^"]*)"', text, flags=re.IGNORECASE)
    if errors:
        text = "; ".join(error.strip() for error in errors if error.strip())
    elif len(text) > 500:
        text = text[-500:]
    return text[:500]


def _path_is_inside(child: Path, parent: Path) -> bool:
    """True when ``child`` is ``parent`` or a path inside it."""

    try:
        child_text = os.path.normcase(os.path.abspath(child))
        parent_text = os.path.normcase(os.path.abspath(parent))
    except (OSError, ValueError):
        return False
    if child_text == parent_text:
        return True
    prefix = parent_text.rstrip("\\/") + os.sep
    return child_text.startswith(prefix)


class InstallRequestState(str, Enum):
    """How certain AppRestore is that iOS received an IPA install request."""

    COMPLETED = "completed"
    FAILED_BEFORE_REQUEST = "failed-before-request"
    INDETERMINATE = "indeterminate"
    REJECTED = "rejected"


def _device_refused(exc: Exception) -> bool:
    # In pymobiledevice3 10.1.0 only a terminal Error response carries
    # details. The same exception without args means Complete was missing.
    try:
        from pymobiledevice3.exceptions import AppInstallError
    except ImportError:
        return False
    return isinstance(exc, AppInstallError) and bool(exc.args)


IPATOOL_VERSION = "2.8.1"
# ipatool >= 2.4 подписывает запросы авторизации App Store через SAP, а сам
# подписчик исполняется в эмуляторе Unicorn. Его shared library не входит в
# релиз ipatool: она скачивается и кэшируется при первом входе в Apple ID.
# Держать в синхроне с internal/sap/unicorn/artifact.go апстрима.
IPATOOL_SAP_UNICORN_VERSION = "2.1.4"
# Приватные фреймворки Apple, которые SAP-подписчик достаёт из пакета
# обновления macOS. Держать в синхроне с internal/sap/assets апстрима.
IPATOOL_SAP_ASSET_FILES = (
    ("AppleMediaServices", 14813888),
    ("commerce", 2735088),
    ("adid", 3047808),
    ("CoreFP", 30764976),
    ("CoreFP.icxs", 7365344),
    ("fairplayd", 17389744),
    ("FairPlayIOKit", 2132320),
)
# Имена самой Unicorn-библиотеки по платформам — по ним видно, что загрузка
# дошла до конца, а не оставила пустой каталог под хеш.
IPATOOL_SAP_RUNTIME_LIBRARIES = (
    "libunicorn.dll",
    "libunicorn.2.dylib",
    "libunicorn.so.2",
)
# Первый вход = загрузка SAP-рантайма + ручной ввод пароля и 2FA.
IPATOOL_LOGIN_TIMEOUT_SECONDS = 1800
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))"
)
class AppRestoreTools:
    def __init__(
        self,
        runner: Runner | None = None,
        *,
        json_output: bool = False,
    ) -> None:
        self.runner = runner or Runner()
        self.staging_cache: Path | None = None
        self.staging_warning = ""
        self._pending_cleanup: dict[str, set[str]] = {}
        self.json_output = json_output
        self.expected_account = ""
        # После успешного login не запускаем лишний процесс `auth info`:
        # официальный ipatool хранит passphrase только в памяти одного
        # процесса и на Windows спросил бы его снова.
        self._ipatool_session_authenticated = False
        # auth info is a process spawn. The country does not change until
        # the next login or revoke, so Find must not ask for it per app.
        self._account_country: str | None = None

    def _ipatool_env(self) -> dict[str, str]:
        """Прокси-окружение для дочернего ipatool.

        ipatool написан на Go, а Go читает только HTTP_PROXY/HTTPS_PROXY и не
        видит настроек прокси Windows. Там, где DPI растягивает TLS-хендшейк к
        серверам Apple дольше десятисекундного таймаута Go, прямое соединение
        падает с `TLS handshake timeout`, а через системный прокси проходит.
        """
        # System proxy settings can change between commands.
        return self._resolve_ipatool_proxy_env()

    @staticmethod
    def _resolve_ipatool_proxy_env() -> dict[str, str]:
        # Явный выбор пользователя всегда важнее наших догадок.
        if any(
            os.environ.get(name)
            for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
        ):
            return {}
        system = windows_system_proxy() or macos_system_proxy()
        if not system:
            return {}
        url, bypass = system
        # Do not turn a stopped local proxy into an implicit direct connection.
        return {"HTTP_PROXY": url, "HTTPS_PROXY": url, "NO_PROXY": bypass}

    def _tool(self, name: str) -> str:
        executable = resolve_tool(name)
        if not executable:
            raise ToolUnavailable(f"{name} is not installed")
        return executable

    def _ipatool_cmd(self, *parts: str) -> list[str]:
        # Не проксируем password, 2FA или passphrase через argv/env. В
        # интерактивных вызовах ipatool сам читает их из унаследованной
        # консоли без отображения password/passphrase.
        return [self._tool("ipatool"), *parts]

    def _pymobiledevice3_cmd(self, *parts: str) -> list[str]:
        if platform.system() in ("Windows", "Darwin"):
            try:
                module_available = (
                    importlib.util.find_spec("pymobiledevice3") is not None
                )
            except (ImportError, ValueError):
                module_available = False
            if not module_available:
                raise ToolUnavailable("pymobiledevice3 is not installed")
            # Console launchers generated by pip embed the absolute venv path.
            # The Windows and macOS installers prepare their venv in a sibling
            # staging directory and then move it into place, so invoke the
            # relocatable interpreter and module instead -- the moved launcher
            # script still points at the now-gone staging path.
            if is_frozen():
                # In a PyInstaller bundle sys.executable is AppRestore itself;
                # "-m pymobiledevice3" would just start the GUI again.
                return frozen_module_command("pymobiledevice3", *parts)
            # -I hides user site-packages. A pip install --user copy is
            # importable here, but the isolated child reports
            # "No module named pymobiledevice3" and the GUI shows no iPhone.
            command = [sys.executable]
            if not self._pymobiledevice3_only_in_user_site():
                command.append("-I")
            command.extend(["-m", "pymobiledevice3", *parts])
            return command
        return [self._tool("pymobiledevice3"), *parts]

    def doctor(self) -> list[DoctorCheck]:
        try:
            pymobiledevice3_command = self._pymobiledevice3_cmd()
        except ToolUnavailable:
            pymobiledevice3_ok = False
            pymobiledevice3_detail = "not found"
        else:
            pymobiledevice3_ok = True
            pymobiledevice3_detail = " ".join(pymobiledevice3_command)
            if is_frozen():
                try:
                    bundled = package_metadata.version("pymobiledevice3")
                except package_metadata.PackageNotFoundError:
                    bundled = "unknown version"
                pymobiledevice3_detail = (
                    f"bundled pymobiledevice3 {bundled} (in-process) in "
                    f"{Path(sys.executable).resolve()}"
                )
        ipatool = resolve_tool("ipatool")
        ipatool_ok, ipatool_detail = self._ipatool_check(ipatool)
        checks = [
            DoctorCheck(
                "Python runtime",
                (3, 11) <= sys.version_info[:2] < (3, 14),
                (
                    f"{platform.python_version()} at "
                    f"{Path(sys.executable).resolve()} (supported: 3.11-3.13)"
                ),
            ),
            DoctorCheck(
                "pymobiledevice3",
                pymobiledevice3_ok,
                pymobiledevice3_detail,
            ),
            DoctorCheck(
                "ipatool",
                ipatool_ok,
                ipatool_detail,
            ),
        ]
        checks.append(self._ipatool_sap_runtime_check())
        checks.append(self._ipatool_sap_assets_check())
        checks.append(self._ipatool_proxy_check())
        checks.append(self._runtime_provenance_check())
        if platform.system() == "Windows":
            service_ok, service_detail = self._apple_mobile_device_service()
            checks.append(
                DoctorCheck(
                    "Apple Mobile Device Service",
                    service_ok,
                    service_detail,
                )
            )
            port_ok, port_detail = self._apple_usbmux_port()
            checks.append(DoctorCheck("Apple usbmux (127.0.0.1:27015)", port_ok, port_detail))
        from .ipatool_api import scrub_line

        # Support reports should never identify the home folder or include a
        # source URL (which can itself embed user information).
        home = str(Path.home())
        return [
            DoctorCheck(check.name, check.ok, scrub_line(check.detail.replace(home, "~")), check.required)
            for check in checks
        ]

    @staticmethod
    def _ipatool_sap_runtime_check() -> DoctorCheck:
        """Сообщить, готов ли SAP-рантайм ipatool к входу в Apple ID.

        Начиная с ipatool 2.4 вход подписывается через SAP, и подписчику нужна
        Unicorn-библиотека, которой нет в релизе ipatool. Первый вход тянет её
        из сети и кладёт в кэш; без интернета или при закрытом прокси вход
        падает ещё до запроса пароля, поэтому состояние кэша стоит видеть
        заранее.
        """
        root = ipatool_sap_runtime_dir(IPATOOL_SAP_UNICORN_VERSION)
        # Прерванная загрузка оставляет пустой каталог под хеш библиотеки и
        # временный `.unicorn-artifact-*`, поэтому наличие каталога ничего не
        # значит — искать надо саму библиотеку.
        try:
            cached = any(
                (candidate / name).is_file()
                for candidate in root.glob("*")
                if candidate.is_dir()
                for name in IPATOOL_SAP_RUNTIME_LIBRARIES
            )
        except OSError:
            cached = False
        if cached:
            return DoctorCheck(
                "ipatool SAP runtime",
                True,
                f"cached at {root}",
                required=False,
            )
        return DoctorCheck(
            "ipatool SAP runtime",
            False,
            (
                f"not cached at {root}; the first Apple ID login downloads the "
                f"Unicorn {IPATOOL_SAP_UNICORN_VERSION} runtime and can take "
                "several minutes (needs internet access)"
            ),
            required=False,
        )

    @staticmethod
    def _ipatool_sap_assets_check() -> DoctorCheck:
        """Сообщить, лежат ли в кэше ассеты Apple для SAP-подписчика.

        Подписчику мало Unicorn: он ещё вытягивает несколько приватных
        фреймворков из пакета обновления macOS на updates.cdn-apple.com. Это второй
        сетевой поход первого входа, и падает он отдельно от первого.
        """
        root = ipatool_sap_assets_dir()
        # ipatool сверяет размер и SHA-256 и перекачивает всё заново, если файл
        # не сошёлся. Размер здесь ловит обрыв загрузки, не читая 37 МБ.
        missing: list[str] = []
        for name, expected_size in IPATOOL_SAP_ASSET_FILES:
            asset = root / name
            try:
                if asset.stat().st_size != expected_size:
                    missing.append(f"{name} (truncated)")
            except OSError:
                missing.append(name)
        if not missing:
            return DoctorCheck(
                "ipatool SAP assets",
                True,
                f"cached at {root}",
                required=False,
            )
        return DoctorCheck(
            "ipatool SAP assets",
            False,
            (
                f"not cached at {root} (missing: {', '.join(missing)}); the "
                "first Apple ID login fetches them from updates.cdn-apple.com"
            ),
            required=False,
        )

    def _ipatool_proxy_check(self) -> DoctorCheck:
        """Показать, через что ipatool пойдёт в сеть.

        ipatool на Go, а Go смотрит только на HTTP_PROXY/HTTPS_PROXY и не
        читает системные настройки прокси Windows или macOS. Там, где DPI
        мешает прямому пути к Apple, а системный прокси спасает —
        поэтому важно видеть, какой именно путь будет выбран.
        """
        inherited = next(
            (
                name
                for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
                if os.environ.get(name)
            ),
            None,
        )
        if inherited:
            return DoctorCheck(
                "ipatool proxy",
                True,
                f"inherited from the environment ({inherited})",
                required=False,
            )
        injected = self._ipatool_env().get("HTTPS_PROXY")
        if injected:
            return DoctorCheck(
                "ipatool proxy",
                True,
                "system proxy configuration passed to ipatool",
                required=False,
            )
        return DoctorCheck(
            "ipatool proxy",
            True,
            "no proxy configured; ipatool connects directly",
            required=False,
        )

    @staticmethod
    def _runtime_provenance_check() -> DoctorCheck:
        runtime_path = Path(__file__).resolve().parent
        try:
            distribution = package_metadata.distribution("apprestore")
            installed_version = distribution.version
            direct_url_text = distribution.read_text("direct_url.json")
        except package_metadata.PackageNotFoundError:
            return DoctorCheck(
                "AppRestore runtime",
                False,
                f"package metadata missing; runtime={__version__} at {runtime_path}",
                required=False,
            )

        editable = False
        if direct_url_text:
            try:
                direct_url = json.loads(direct_url_text)
                editable = bool(
                    direct_url.get("dir_info", {}).get("editable")
                )
            except (AttributeError, json.JSONDecodeError):
                pass

        matches = installed_version == __version__
        detail = (
            f"runtime={__version__}; metadata={installed_version}; "
            f"python={Path(sys.executable).resolve()}; package={runtime_path}"
        )
        if editable:
            detail += "; editable source=<private>"
        return DoctorCheck(
            "AppRestore runtime",
            matches and not editable,
            detail,
            # A source checkout is useful for development, but a managed user
            # installation must never silently run an editable checkout.
            required=not editable,
        )

    def _ipatool_check(self, executable: str | None) -> tuple[bool, str]:
        if not executable:
            return False, f"AppRestore ipatool {IPATOOL_BUILD} missing or incompatible"
        path = Path(executable)
        try:
            result = self.runner.run([executable, "--version"], timeout=30)
        except CommandError:
            return False, f"{path} (version check timed out or failed)"
        version_text = f"{result.stdout} {result.stderr}".strip()
        if result.returncode != 0:
            return False, f"{path} (version check failed)"
        if version_text != f"ipatool version {IPATOOL_BUILD}":
            return False, f"{path} (expected AppRestore ipatool {IPATOOL_BUILD})"
        return True, f"{path} ({version_text})"

    def _apple_mobile_device_service(self) -> tuple[bool, str]:
        sc = resolve_windows_system_tool("sc")
        if not sc:
            return False, "trusted System32 sc.exe is unavailable"
        for service_name in ("Apple Mobile Device Service", "Apple Mobile Device"):
            try:
                result = self.runner.run(
                    [sc, "query", service_name],
                    capture=True,
                    timeout=15,
                )
            except CommandError:
                continue
            combined = f"{result.stdout}\n{result.stderr}"
            if result.returncode == 0:
                if re.search(r"(?m):\s*4\s+\S+", combined):
                    return True, f"{service_name}: running"
                return False, f"{service_name}: installed but not running"
        return (
            False,
            "not found; will try winget Apple.AppleMobileDeviceSupport via setup",
        )

    @staticmethod
    def _apple_usbmux_port() -> tuple[bool, str]:
        try:
            with socket.create_connection(("127.0.0.1", 27015), timeout=1):
                return True, "listening"
        except OSError as exc:
            return False, f"not reachable: {exc}"

    def windows_bridge_ready(self) -> bool:
        if platform.system() != "Windows":
            return True
        port_ok, _ = self._apple_usbmux_port()
        return port_ok

    def ensure_windows_bridge(self) -> list[str]:
        """Install/start Apple Mobile Device Support when missing (Windows only)."""
        notes: list[str] = []
        if platform.system() != "Windows":
            return notes
        if self.windows_bridge_ready():
            notes.append("Apple USB bridge already available")
            return notes

        sc = resolve_windows_system_tool("sc")
        if sc:
            for service_name in ("Apple Mobile Device Service", "Apple Mobile Device"):
                try:
                    queried = self.runner.run(
                        [sc, "query", service_name],
                        capture=True,
                        timeout=15,
                    )
                except CommandError:
                    continue
                if queried.returncode != 0:
                    continue
                notes.append(f"Starting {service_name}…")
                try:
                    self.runner.run(
                        [sc, "start", service_name],
                        capture=True,
                        timeout=30,
                    )
                except CommandError:
                    pass
                if self._wait_usbmux(timeout_sec=20):
                    notes.append("Apple usbmux is listening on 127.0.0.1:27015")
                    return notes

        notes.append(
            "Installing Apple Mobile Device Support via verified Microsoft winget…"
        )
        install_ok = self._winget_install_apple_bridge()
        if not install_ok:
            notes.append(
                "winget could not install Apple.AppleMobileDeviceSupport; "
                "install Apple Devices or iTunes from Microsoft Store, then reconnect the iPhone"
            )
            return notes

        if sc:
            for service_name in ("Apple Mobile Device Service", "Apple Mobile Device"):
                try:
                    self.runner.run(
                        [sc, "start", service_name],
                        capture=True,
                        timeout=30,
                    )
                except CommandError:
                    continue

        if self._wait_usbmux(timeout_sec=45):
            notes.append("Apple USB bridge is ready")
        else:
            notes.append(
                "Apple Mobile Device Support installed, but usbmux is not listening yet; "
                "reconnect the iPhone and unlock it"
            )
        return notes

    @staticmethod
    def _wait_usbmux(timeout_sec: int) -> bool:
        end = time.monotonic() + timeout_sec
        while time.monotonic() < end:
            try:
                with socket.create_connection(("127.0.0.1", 27015), timeout=1):
                    return True
            except OSError:
                time.sleep(1)
        return False

    def _winget_install_apple_bridge(self) -> bool:
        winget = resolve_windows_system_tool("winget")
        if not winget:
            return False

        success_codes = {
            0,
            (-1978335189) & 0xFFFFFFFF,
            (-1978334964) & 0xFFFFFFFF,
        }

        def succeeded(returncode: int) -> bool:
            return (returncode & 0xFFFFFFFF) in success_codes

        args = [
            winget,
            "install",
            "-e",
            "--id",
            "Apple.AppleMobileDeviceSupport",
            "--accept-package-agreements",
            "--accept-source-agreements",
            "--disable-interactivity",
        ]
        try:
            result = self.runner.run(args, capture=True, timeout=600)
        except CommandError:
            return False
        return succeeded(result.returncode) or "already installed" in (
            result.stdout + result.stderr
        ).lower()

    def _pymobiledevice3_only_in_user_site(self) -> bool:
        """True when pymobiledevice3 is installed only in the user site.

        ``python -I`` skips that directory, so device discovery has to stay
        in this process. A copy inside the interpreter prefix (the release
        venv) stays on the isolated ``-m`` command.
        """

        try:
            spec = importlib.util.find_spec("pymobiledevice3")
        except (ImportError, ValueError):
            return False
        origin = getattr(spec, "origin", None)
        if not isinstance(origin, str) or not origin:
            return False
        try:
            user_site = site.getusersitepackages()
        except (AttributeError, OSError, TypeError, ValueError):
            return False
        if not isinstance(user_site, str) or not user_site:
            return False
        return _path_is_inside(Path(origin), Path(user_site))

    def list_udids(self) -> list[str]:
        if is_frozen() or self._pymobiledevice3_only_in_user_site():
            return self._list_udids_in_process()
        command = self._pymobiledevice3_cmd(
            "usbmux",
            "list",
            "--simple",
            "--usb",
        )
        result = self.runner.run(command, check=True, timeout=60)
        return parse_udids(result.stdout)

    @staticmethod
    def _terminal_text(
        value: object,
        *,
        fallback: str,
        max_length: int,
    ) -> str:
        """Collapse untrusted device text into one terminal-safe line."""

        text = _ANSI_ESCAPE_RE.sub("", str(value or ""))
        printable = "".join(
            " " if character.isspace() else character
            for character in text
            if character.isspace() or character.isprintable()
        )
        collapsed = " ".join(printable.split())
        return collapsed[:max_length] or fallback

    @staticmethod
    def _list_udids_in_process(timeout: float = 60) -> list[str]:
        """USB UDIDs straight from usbmuxd via the bundled pymobiledevice3 API.

        Same result as ``pymobiledevice3 usbmux list --simple --usb`` without
        spawning a child process (a frozen bundle has no Python interpreter).
        """

        async def _run() -> list[str]:
            from pymobiledevice3 import usbmux

            devices = await usbmux.list_devices()
            result: list[str] = []
            for device in devices:
                if not getattr(device, "is_usb", False):
                    continue
                serial = str(getattr(device, "serial", "") or "").strip()
                if serial and not UDID_RE.fullmatch(serial):
                    raise CatalogError("invalid USB device identifier")
                if serial and serial not in result:
                    result.append(serial)
            return result

        return asyncio.run(asyncio.wait_for(_run(), timeout=timeout))

    @staticmethod
    def _lockdown_values_in_process(udid: str, timeout: float = 60) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            from pymobiledevice3.lockdown import create_using_usbmux

            async with await create_using_usbmux(
                serial=udid,
                connection_type="USB",
            ) as lockdown:
                values = lockdown.all_values
                return dict(values) if isinstance(values, Mapping) else {}

        return asyncio.run(asyncio.wait_for(_run(), timeout=timeout))

    def device_info(self, udid: str) -> Device:
        if is_frozen() or self._pymobiledevice3_only_in_user_site():
            payload: Any = self._lockdown_values_in_process(udid)
            return self._device_from_lockdown(udid, payload)
        result = self.runner.run(
            self._pymobiledevice3_cmd(
                "lockdown",
                "info",
                "--udid",
                udid,
            ),
            check=True,
            timeout=60,
        )
        payload = parse_json_output(result.stdout)
        return self._device_from_lockdown(udid, payload)

    def _device_from_lockdown(self, udid: str, payload: Any) -> Device:
        if not isinstance(payload, dict):
            raise CatalogError("unexpected lockdown info format")
        return Device(
            udid=udid,
            name=self._terminal_text(
                payload.get("DeviceName"),
                fallback="iPhone",
                max_length=128,
            ),
            ios_version=self._terminal_text(
                payload.get("ProductVersion"),
                fallback="?",
                max_length=64,
            ),
            product_type=self._terminal_text(
                payload.get("ProductType"),
                fallback="",
                max_length=32,
            ),
            device_class=self._terminal_text(
                payload.get("DeviceClass"),
                fallback="",
                max_length=32,
            ),
        )

    def list_apps(self, udid: str) -> Any:
        # Prefer a rich lookup with iTunesMetadata so we can recover adam/store IDs
        # for delisted apps (bundle lookup in ipatool would fail).
        try:
            return self._list_apps_with_metadata(udid)
        except Exception:
            result = self.runner.run(
                self._pymobiledevice3_cmd(
                    "apps",
                    "list",
                    "--type",
                    "User",
                    "--show-placeholders",
                    "--udid",
                    udid,
                ),
                check=True,
                timeout=120,
            )
            return parse_json_output(result.stdout)

    def _list_apps_with_metadata(
        self,
        udid: str,
        *,
        timeout: float = 120,
        bundle_id: str | None = None,
        include_store_metadata: bool = True,
    ) -> Any:
        async def _run() -> dict[str, Any]:
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.installation_proxy import (
                InstallationProxyService,
            )

            async with (
                await create_using_usbmux(
                    serial=udid,
                    connection_type="USB",
                ) as lockdown,
                InstallationProxyService(lockdown) as proxy,
            ):
                return_attributes = [
                    "CFBundleIdentifier",
                    "CFBundleDisplayName",
                    "CFBundleName",
                    "CFBundleShortVersionString",
                    "CFBundleVersion",
                    "StaticDiskUsage",
                    "DynamicDiskUsage",
                    "ApplicationType",
                    "IsPlaceholder",
                    "IsDemotedApp",
                    "DownloadState",
                    "InstallState",
                    "ApplicationState",
                    "PlaceholderState",
                    "IsInstalling",
                    "IsDownloading",
                ]
                if include_store_metadata:
                    return_attributes.append("iTunesMetadata")
                options: dict[str, Any] = {
                    "ApplicationType": "User",
                    "ShowPlaceholders": True,
                    "ReturnAttributes": return_attributes,
                }
                if bundle_id is not None:
                    # InstallationProxy accepts BundleIDs as a ClientOptions
                    # filter, avoiding a full application inventory on every
                    # post-install poll.
                    options["BundleIDs"] = [bundle_id]
                result = await proxy.lookup(options)
                if not isinstance(result, dict):
                    raise CatalogError("unexpected apps list format")
                return result

        return asyncio.run(asyncio.wait_for(_run(), timeout=max(timeout, 0.1)))

    def lookup_store_id_on_device(self, udid: str, bundle_id: str) -> str | None:
        from .catalog import enrich_app_record, find_store_id

        try:
            payload = self._list_apps_with_metadata(udid, timeout=15, bundle_id=bundle_id)
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        try:
            info = self._app_record(payload, bundle_id)
        except CatalogError:
            return None
        if not isinstance(info, Mapping):
            return None
        return find_store_id(enrich_app_record(info))

    def device_request_redownload(
        self,
        udid: str,
        bundle_id: str,
    ) -> RedownloadRequestState:
        """Ask iOS to restore an offloaded app without guessing after a timeout."""

        request_started = False

        async def _run() -> None:
            nonlocal request_started
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.installation_proxy import (
                InstallationProxyService,
            )

            async with (
                await create_using_usbmux(
                    serial=udid,
                    connection_type="USB",
                ) as lockdown,
                InstallationProxyService(lockdown) as proxy,
            ):
                # In pymobiledevice3 10.1.0 restore() waits for the terminal
                # protocol status.  From this point on, any timeout/transport
                # error is ambiguous: iOS may already be downloading.
                request_started = True
                await proxy.restore(bundle_id)

        try:
            asyncio.run(asyncio.wait_for(_run(), timeout=60))
            return RedownloadRequestState.COMPLETED
        except Exception as exc:
            if request_started and _device_refused(exc):
                return RedownloadRequestState.REJECTED
            return (
                RedownloadRequestState.INDETERMINATE
                if request_started
                else RedownloadRequestState.FAILED_BEFORE_REQUEST
            )

    @staticmethod
    def _app_record(payload: object, bundle_id: str) -> Mapping[str, Any] | None:
        if not isinstance(payload, dict):
            return None
        info = payload.get(bundle_id)
        if bundle_id in payload and not isinstance(info, Mapping):
            raise CatalogError("device app lookup returned a malformed record")
        if isinstance(info, Mapping):
            embedded_bundle_id = info.get("CFBundleIdentifier")
            if embedded_bundle_id is not None and embedded_bundle_id != bundle_id:
                raise CatalogError(
                    "device app lookup returned conflicting bundle identifiers"
                )
            return info
        for value in payload.values():
            if (
                isinstance(value, Mapping)
                and value.get("CFBundleIdentifier") == bundle_id
            ):
                return value
        return None

    @staticmethod
    def _app_state_from_record(info: Mapping[str, Any]) -> DeviceAppState:
        if installation_in_progress(info):
            return DeviceAppState.DOWNLOADING

        placeholder = bool(
            info.get("IsPlaceholder") is True
            or info.get("IsDemotedApp") is True
            or "placeholder" in str(info.get("ApplicationType") or "").casefold()
        )
        if placeholder:
            return DeviceAppState.OFFLOADED
        if (not info.get("CFBundleIdentifier")
                or str(info.get("ApplicationType") or "").casefold() != "user"
                or any(str(info.get(key, "")).casefold() in {"failed", "notinstalled", "error"}
                       for key in ("ApplicationState", "InstallState", "DownloadState"))):
            return DeviceAppState.UNKNOWN
        return DeviceAppState.INSTALLED

    def device_app_snapshot(
        self,
        udid: str,
        bundle_id: str,
        *,
        build_number_only: bool = False,
    ) -> tuple[DeviceAppState, str | None]:
        """Read one bundle and the same version field used by the IPA."""

        try:
            payload = self._list_apps_with_metadata(
                udid,
                timeout=15,
                bundle_id=bundle_id,
                include_store_metadata=False,
            )
            if not isinstance(payload, dict):
                return DeviceAppState.UNKNOWN, None
            info = self._app_record(payload, bundle_id)
        except Exception:
            return DeviceAppState.UNKNOWN, None
        if info is None:
            return DeviceAppState.ABSENT, None

        key = "CFBundleVersion" if build_number_only else "CFBundleShortVersionString"
        raw_version = info.get(key)
        version = None
        if isinstance(raw_version, str) and raw_version.isprintable() and len(raw_version) <= 128:
            version = raw_version.strip() or None
        return self._app_state_from_record(info), version

    def device_app_state(self, udid: str, bundle_id: str) -> DeviceAppState:
        """Return an explicit state; transport failures are never success."""

        state, _version = self.device_app_snapshot(udid, bundle_id)
        return state

    def app_still_offloaded(self, udid: str, bundle_id: str) -> bool:
        """Compatibility wrapper; absence/unknown can no longer mean success."""

        return self.device_app_state(udid, bundle_id) is not DeviceAppState.INSTALLED

    def _cleanup_directory(self, udid: str, *, create: bool = False) -> Path | None:
        """A private record of UUIDs, without raw serials or local IPA paths."""
        if self.staging_cache is None:
            return None
        directory = self.staging_cache / "device-staging" / hashlib.sha256(udid.encode()).hexdigest()
        for part in (self.staging_cache, directory.parent, directory):
            try:
                if create:
                    part.mkdir(mode=0o700, exist_ok=True)
                st = part.lstat()
            except OSError:
                return None
            if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
                return None
            if os.name == "posix" and (st.st_uid != os.getuid() or st.st_mode & 0o022):
                return None
        return directory

    def _staging_notice(self, message: str) -> None:
        self.staging_warning = message
        if sys.stderr is not None:
            print(message, file=sys.stderr)

    async def _remove_staged_ipa(self, afc: Any, udid: str, token: str) -> None:
        """Never enumerate the phone or delete unknown files or directories."""
        if not re.fullmatch(r"[0-9a-f]{32}", token):
            return
        remote_path = f"/PublicStaging/AppRestore/{token}.ipa"
        pending = self._pending_cleanup.setdefault(udid, set())
        try:
            removed = await asyncio.wait_for(afc.rm_single(remote_path, force=True), 10)
            if removed is False and callable(getattr(afc, "exists", None)):
                removed = not await asyncio.wait_for(afc.exists(remote_path), 5)
        except Exception:
            removed = False
        if removed is False:
            pending.add(token)
            self._staging_notice("Не удалось удалить временный IPA с устройства. "
                                 "Повторим очистку при следующей установке на него.")
        else:
            pending.discard(token)
        directory = self._cleanup_directory(udid, create=removed is False)
        if directory is not None:
            marker = directory / token
            try:
                if removed is False:
                    marker.touch(mode=0o600, exist_ok=False)
                else:
                    marker.unlink(missing_ok=True)
                    directory.rmdir()  # only if no other cleanup is pending
            except OSError:
                pass  # A cache error cannot change the install outcome.

    async def _retry_staged_cleanup(self, afc: Any, udid: str) -> None:
        pending = set(self._pending_cleanup.get(udid, ()))
        directory = self._cleanup_directory(udid)
        if directory is not None:
            try:
                for marker in directory.iterdir():
                    if re.fullmatch("[0-9a-f]{32}", marker.name) and stat.S_ISREG(marker.lstat().st_mode):
                        pending.add(marker.name)
            except OSError:
                pass
        for token in sorted(pending)[:8]:
            await self._remove_staged_ipa(afc, udid, token)

    @staticmethod
    async def _check_device_space(afc: Any, ipa: Path) -> None:
        try:
            info = await afc.get_device_info()
            free = int(str(info["FSFreeBytes"]))
        except (AttributeError, KeyError, TypeError, ValueError):
            return  # Some iOS versions do not report free bytes through AFC.
        if 0 <= free < (await asyncio.to_thread(ipa.stat)).st_size + 16 * 1024 * 1024:
            raise ToolUnavailable("Недостаточно места для временной копии IPA на устройстве.")

    def install_ipa(self, udid: str, ipa: Path) -> InstallRequestState:
        """Install an IPA without turning an ambiguous transport loss into a retry."""

        self.staging_warning = ""
        try:
            from pymobiledevice3.lockdown import create_using_usbmux
            from pymobiledevice3.services.afc import AfcService
            from pymobiledevice3.services.installation_proxy import (
                InstallationProxyService,
            )
        except ImportError:
            try:
                pymobile_command = self._pymobiledevice3_cmd(
                    "apps",
                    "install",
                    str(ipa),
                    "--udid",
                    udid,
                )
            except ToolUnavailable:
                pass
            else:
                try:
                    result = self.runner.run(
                        pymobile_command,
                        capture=False,
                        output_to_stderr=self.json_output,
                        timeout=1800,
                    )
                except CommandError as exc:
                    # FileNotFoundError is known to happen before a child can
                    # submit the request. A timeout is ambiguous.
                    if exc.result.returncode != 127:
                        return InstallRequestState.INDETERMINATE
                else:
                    if result.returncode == 0:
                        return InstallRequestState.COMPLETED
                    return InstallRequestState.INDETERMINATE
        else:
            request_started = False

            async def install_streaming() -> None:
                nonlocal request_started
                remote_dir = "/PublicStaging/AppRestore"
                token = uuid.uuid4().hex
                remote_path = f"{remote_dir}/{token}.ipa"
                async with (
                    await create_using_usbmux(
                        serial=udid,
                        connection_type="USB",
                    ) as lockdown,
                    AfcService(lockdown) as afc,
                    InstallationProxyService(lockdown) as installation_proxy,
                ):
                    await afc.makedirs(remote_dir)
                    await self._retry_staged_cleanup(afc, udid)
                    await self._check_device_space(afc, ipa)
                    terminal = False
                    try:
                        await afc.push(
                            str(ipa),
                            remote_path,
                            # Keep stdout reserved for the CLI's single JSON
                            # document in machine-readable mode.
                            progress_bar=not self.json_output,
                        )
                        # send_package waits for the terminal protocol status.
                        # From this line onward, a timeout or USB loss cannot
                        # prove whether iOS accepted the request.
                        request_started = True
                        await installation_proxy.send_package(
                            "Install",
                            {},
                            None,
                            remote_path,
                        )
                        terminal = True
                    except Exception as exc:
                        terminal = _device_refused(exc)
                        raise
                    finally:
                        if not request_started or terminal:
                            await self._remove_staged_ipa(afc, udid, token)
                        else:
                            # iOS might still be consuming the file. Never
                            # schedule deletion of an unconfirmed operation.
                            self._staging_notice("Установка не подтверждена. На устройстве мог остаться временный IPA.")

            try:
                asyncio.run(asyncio.wait_for(install_streaming(), timeout=1800))
                return InstallRequestState.COMPLETED
            except ToolUnavailable:
                raise
            except Exception as exc:
                if request_started and _device_refused(exc):
                    return InstallRequestState.REJECTED
                return (
                    InstallRequestState.INDETERMINATE
                    if request_started
                    else InstallRequestState.FAILED_BEFORE_REQUEST
                )

        ideviceinstaller = resolve_tool("ideviceinstaller")
        if ideviceinstaller:
            try:
                result = self.runner.run(
                    [ideviceinstaller, "-u", udid, "install", str(ipa)],
                    capture=False,
                    output_to_stderr=self.json_output,
                    timeout=1800,
                )
            except CommandError as exc:
                return (
                    InstallRequestState.FAILED_BEFORE_REQUEST
                    if exc.result.returncode == 127
                    else InstallRequestState.INDETERMINATE
                )
            return (
                InstallRequestState.COMPLETED
                if result.returncode == 0
                else InstallRequestState.INDETERMINATE
            )
        return InstallRequestState.FAILED_BEFORE_REQUEST

    def _require_current_profile(self) -> None:
        if self.expected_account and active_email().casefold() != self.expected_account.casefold():
            raise ToolUnavailable("Сессия Apple ID изменилась. Проверьте активный аккаунт и повторите.")

    @session_lock()
    def ipatool_authenticated(self) -> bool:
        if self._ipatool_session_authenticated:
            return True
        ipatool = resolve_tool("ipatool")
        if not ipatool:
            return False
        result = self.runner.run(
            self._ipatool_cmd("auth", "info"),
            capture=False,
            output_to_stderr=self.json_output,
            timeout=60,
            env=self._ipatool_env(),
        )
        if result.returncode == 0:
            self._ipatool_session_authenticated = True
            return True
        return False

    @session_lock()
    def ipatool_auth_info(self) -> dict[str, Any] | None:
        ipatool = resolve_tool("ipatool")
        if not ipatool:
            return None
        # Capturing both streams for JSON would also hide the file-keyring
        # prompt. GUI runners supply their passphrase privately over stdin.
        if type(self.runner) is Runner and sys.stdin and sys.stdin.isatty() and (live_dir() / "account").is_file():
            print("Введите пароль локальной связки ipatool для проверки Apple ID.", file=sys.stderr, flush=True)
        result = self.runner.run(
            self._ipatool_cmd("--format", "json", "auth", "info"),
            # stdout нужен вызывающему коду как JSON. Runner перенаправляет
            # только stdout/stderr; stdin остаётся унаследованным.
            capture=True,
            timeout=60,
            env=self._ipatool_env(),
        )
        if result.returncode != 0:
            return None
        try:
            payload = parse_json_output(result.stdout)
        except CatalogError:
            return None
        if not isinstance(payload, dict) or not payload:
            return None
        explicitly_authenticated = payload.get("authenticated") is True
        successful = payload.get("success") is True
        has_identity = any(
            isinstance(payload.get(key), str) and bool(payload[key].strip())
            for key in ("account", "appleId", "appleID", "email")
        )
        if not (explicitly_authenticated or successful or has_identity):
            return None
        if payload.get("authenticated") is False or payload.get("success") is False:
            return None
        self._ipatool_session_authenticated = True
        # GUI login/account switching uses a PTY, not ipatool_login(). Refresh
        # the country whenever its saved identity is read; never retain the
        # previous account's country when this response lacks a storefront.
        from .storefronts import account_country as country_of

        country = str(country_of(payload) or "").strip().lower()
        self._account_country = country or None
        return payload

    @session_lock()
    def ipatool_login(self, email: str | None) -> None:
        self._account_country = None
        result = self.runner.run(
            self._ipatool_cmd("auth", "login", *(("--email", email) if email else ())),
            capture=False,
            output_to_stderr=self.json_output,
            # ipatool >= 2.4 сначала поднимает SAP-подписчик: на первом входе он
            # качает и распаковывает Unicorn-рантайм, и только потом спрашивает
            # пароль и 2FA. Прежних 10 минут на всё это уже не хватает.
            timeout=IPATOOL_LOGIN_TIMEOUT_SECONDS,
            env=self._ipatool_env(),
        )
        if result.returncode != 0:
            self._ipatool_session_authenticated = False
            raise ToolUnavailable("ipatool authentication failed")
        self._ipatool_session_authenticated = True

    @session_lock()
    def ipatool_revoke(self) -> None:
        self._account_country = None
        self._ipatool_session_authenticated = False
        self.expected_account = ""
        result = self.runner.run(
            self._ipatool_cmd("auth", "revoke"),
            capture=False,
            output_to_stderr=self.json_output,
            timeout=60,
            env=self._ipatool_env(),
        )
        self._ipatool_session_authenticated = False
        if result.returncode != 0:
            raise ToolUnavailable("ipatool revoke failed")

    @session_lock()
    def download_ipa(
        self,
        output: Path,
        *,
        bundle_id: str | None = None,
        store_id: str | None = None,
    ) -> bool:
        """``ipatool download``. Never carries ``--purchase`` (LEGAL.md R2).

        A license is a separate ``purchase_license`` step that the caller
        takes first.
        """
        self._require_current_profile()
        if bool(bundle_id) == bool(store_id):
            raise ValueError("provide exactly one of bundle_id or store_id")
        args = self._ipatool_cmd("download")
        if store_id:
            if not store_id.isdigit() or int(store_id) <= 0:
                raise ValueError("store_id must be a positive integer")
            args.extend(["--app-id", store_id])
        else:
            args.extend(["--bundle-identifier", str(bundle_id)])
        # AppRestore restores iOS/iPadOS, not the tvOS/macOS build of a
        # universal app. Let ipatool validate the package's iPhoneOS platform.
        args.extend(["--platform", "iphone", "--output", str(output)])
        if "--purchase" in args:  # pragma: no cover - R2 tripwire
            raise ValueError("download must never carry --purchase")
        result = self.runner.run(
            args,
            capture=False,
            output_to_stderr=self.json_output,
            timeout=1800,
            env=self._ipatool_env(),
        )
        if result.returncode != 0:
            detail = _public_tool_failure(result.stderr, result.stdout)
            if not detail:
                # Empty output is itself the bug the window used to hide:
                # a macOS .app inherited stderr into nowhere and reported
                # only «ipatool failed».
                detail = f"ipatool exited {result.returncode} and printed nothing"
            raise ToolUnavailable(detail)
        return True

    @session_lock()
    def probe_download(self, store_id: str, *, version_id: str = "") -> dict[str, object]:
        """Read product metadata only; no purchase, package download or install."""
        self._require_current_profile()
        from .download_probe import positive_id, sanitize_download_probe

        store_id = positive_id(store_id)
        args = self._ipatool_cmd("--format", "json", "--non-interactive", "probe-download", "--app-id", store_id)
        if version_id:
            args.extend(["--external-version-id", positive_id(version_id)])
        result = self.runner.run(args, capture=True, timeout=90, env=self._ipatool_env())
        if result.returncode != 0:
            # Do not echo error output: only the allowlisted JSON is a report.
            raise ToolUnavailable("Не удалось проверить каналы загрузки; откройте связку в приложении.")
        try:
            payload = parse_json_output(result.stdout)
            if not isinstance(payload, dict) or payload.get("success") is not True:
                raise ValueError("probe did not complete")
            return sanitize_download_probe(payload.get("probe"), store_id)
        except (CatalogError, ValueError, TypeError) as exc:
            raise ToolUnavailable("Проверка загрузки вернула некорректный ответ.") from exc

    @session_lock()
    def purchase_license(self, store_id: str, *, grant: object) -> dict[str, Any]:
        """``ipatool --format json purchase --app-id N``: take a free license.

        This is an App Store transaction that cannot be undone. It runs only
        with a one-shot ``PurchaseGrant`` for this exact ID, which only
        ``apprestore_core.license_gate`` issues after the price==0 check in
        the account's country and the shared 5/day + 15 total limit. Returns
        ipatool's JSON line; raises ``ToolUnavailable`` with ipatool's error.
        """

        from .purchase_grant import require_grant

        store_id = str(store_id or "").strip()
        if not store_id.isdigit() or int(store_id) <= 0:
            raise ValueError("store_id must be a positive integer")
        binding = require_grant(grant, store_id)
        self.last_purchase_diagnostic = {"appId": store_id, "attempts": []}
        args = self._ipatool_cmd(
            "--format", "json", "purchase",
            "--expected-account-sha256", binding.account_hash,
            "--expected-country", binding.country,
            "--expected-bundle-id", binding.bundle_id,
            "--app-id", store_id,
        )
        result = self.runner.run(
            args,
            capture=True,
            # Hard cap: the runner kills ipatool's process tree on expiry, so a
            # hung purchase cannot hold the journal lock (→ purchase_uncertain).
            timeout=PURCHASE_TIMEOUT_SECONDS,
            env=self._ipatool_env(),
        )
        from .purchase_diagnostics import purchase_diagnostics

        self.last_purchase_diagnostic = purchase_diagnostics(
            (result.stdout or "") + "\n" + (result.stderr or ""), store_id
        )
        payload: dict[str, Any] = {}
        for line in reversed((result.stdout or "").splitlines()):
            line = line.strip()
            if not line.startswith("{"):
                continue
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                payload = parsed
                break
        if result.returncode != 0 or payload.get("success") is not True:
            if (result.returncode != 0 and payload.get("success") is False
                    and payload.get("notSubmitted") is True and not self.last_purchase_diagnostic["attempts"]):
                from .license_gate import LicenseDenied

                raise LicenseDenied("Проверка аккаунта или цены не пройдена. Лицензия не запрашивалась.")
            error = payload.get("error")
            detail = (
                _public_tool_failure(f'error="{error}"')
                if isinstance(error, str) and error
                else _public_tool_failure(result.stderr, result.stdout)
            )
            raise ToolUnavailable(detail or "ipatool purchase failed")
        attempts = self.last_purchase_diagnostic["attempts"]
        owned = payload.get("alreadyOwned")
        if (str(payload.get("appId")) != store_id or type(owned) is not bool or len(attempts) != 1
                or attempts[0].get("outcome") != ("already_owned" if owned else "granted")
                or attempts[0].get("httpStatus") != 200):
            raise ToolUnavailable("purchase response unconfirmed")
        return payload

    #: Макс's IpatoolClient per binary path: its capability probes are cached on it.
    _caps_clients: dict[str, Any] = {}

    def ipatool_client(self):
        """Макс's ``IpatoolClient`` for offline capability probes (no passphrase)."""

        from .ipatool_api import IpatoolClient

        binary = resolve_tool("ipatool")
        if not binary:
            return None
        client = AppRestoreTools._caps_clients.get(binary)
        if client is None:
            client = IpatoolClient(binary, keychain_passphrase="")
            AppRestoreTools._caps_clients[binary] = client
        return client

    def license_preflight(self) -> str | None:
        """``client.license_preflight()``: None = a new license may be taken, else
        the Russian reason (NEEDS_PATCHED_BUILD). No binary = not allowed."""

        from .ipatool_api import MESSAGES_RU, ErrorCode

        client = self.ipatool_client()
        if client is None or not client.supports_purchase_binding():
            return MESSAGES_RU[ErrorCode.NEEDS_PATCHED_BUILD]
        return client.license_preflight()

    def ipatool_capabilities(self):
        """``client.capabilities()`` (cached) or None without a binary."""

        client = self.ipatool_client()
        return None if client is None else client.capabilities()

    def account_country(self) -> str:
        """Country of the signed-in Apple ID from ``auth info``; ``""`` = unknown.

        ``countryCode`` first, else the raw ``storeFront`` via ``storefronts``.
        No session, an old ipatool without either field, or any error: ``""``.
        Purchase paths refuse on ``""``; only read-only paths may fall back.
        A known country is remembered until login or revoke.
        """

        from .storefronts import account_country as country_of

        cached = self._account_country
        if cached:
            return cached
        try:
            country = str(country_of(self.ipatool_auth_info()) or "").strip().lower()
        except Exception:  # noqa: BLE001 - unknown country
            return ""
        if country:
            self._account_country = country
        return country

    @session_lock()
    def search_apps(self, term: str, *, limit: int = 10) -> list[dict[str, str]]:
        """Search App Store via ipatool; may prompt for keychain passphrase."""
        query = term.strip()
        if not query:
            raise ValueError("search term is empty")
        if limit < 1 or limit > 50:
            raise ValueError("limit must be between 1 and 50")
        result = self.runner.run(
            self._ipatool_cmd(
                "search",
                query,
                "--limit",
                str(limit),
                "--format",
                "json",
            ),
            capture=True,
            timeout=120,
            env=self._ipatool_env(),
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise ToolUnavailable(
                detail or "ipatool search failed"
            )
        try:
            payload = parse_json_output(result.stdout or "")
        except CatalogError as exc:
            raise ToolUnavailable("ipatool search returned invalid JSON") from exc

        rows: list[Any]
        if isinstance(payload, list):
            rows = payload
        elif isinstance(payload, dict):
            for key in ("apps", "results", "data"):
                value = payload.get(key)
                if isinstance(value, list):
                    rows = value
                    break
            else:
                rows = [payload]
        else:
            rows = []

        apps: list[dict[str, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            store_id = (
                row.get("id")
                or row.get("appId")
                or row.get("trackId")
                or row.get("adamId")
            )
            bundle_id = (
                row.get("bundleId")
                or row.get("bundleIdentifier")
                or row.get("bundleID")
            )
            name = row.get("name") or row.get("trackName") or row.get("title")
            if store_id is None:
                continue
            store_text = str(store_id).strip()
            if not store_text.isdigit():
                continue
            apps.append(
                {
                    "storeId": store_text,
                    "bundleId": str(bundle_id).strip() if bundle_id else "",
                    "name": str(name).strip() if name else store_text,
                }
            )
        return apps
