from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from apprestore_core import __version__
from apprestore_core.command import CommandError, Runner
from apprestore_core.models import CommandResult, DeviceAppState
from apprestore_core.tools import IPATOOL_VERSION, AppRestoreTools, InstallRequestState, ToolUnavailable


class RecordingRunner:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], dict[str, object]]] = []
        self.returncode = 0
        self.stdout = ""
        self.stderr = ""

    def run(self, args: list[str], **kwargs: object) -> CommandResult:
        command = tuple(args)
        self.calls.append((command, kwargs))
        return CommandResult(
            command,
            self.returncode,
            self.stdout,
            self.stderr,
        )


class RunnerTests(unittest.TestCase):
    def test_metacharacters_are_passed_as_literal_argument(self) -> None:
        marker = "value;echo SHOULD_NOT_RUN"
        result = Runner().run(
            [sys.executable, "-c", "import sys; print(sys.argv[1])", marker],
            check=True,
        )
        self.assertEqual(result.stdout.strip(), marker)

    @patch("apprestore_core.command._parent_has_no_console", return_value=False)
    def test_machine_output_routes_child_stdout_to_stderr(self, _console: object) -> None:
        with tempfile.TemporaryFile(mode="w+", encoding="utf-8") as error_stream:
            with redirect_stderr(error_stream):
                result = Runner().run(
                    [sys.executable, "-c", "print('child progress')"],
                    capture=False,
                    output_to_stderr=True,
                    timeout=30,
                )
            error_stream.seek(0)
            rendered = error_stream.read()

        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")
        self.assertIn("child progress", rendered)

    def test_timeout_output_is_always_normalized_to_text(self) -> None:
        script = (
            "import sys, time; "
            "sys.stdout.buffer.write(b'partial-\\xff'); sys.stdout.flush(); "
            "sys.stderr.buffer.write(b'failure-\\xfe'); sys.stderr.flush(); "
            "time.sleep(60)"
        )
        with self.assertRaises(CommandError) as caught:
            Runner().run([sys.executable, "-c", script], timeout=0.5)

        self.assertIsInstance(caught.exception.result.stdout, str)
        self.assertIsInstance(caught.exception.result.stderr, str)
        self.assertIn("partial-", caught.exception.result.stdout)
        self.assertIn("failure-", caught.exception.result.stderr)

    @patch("apprestore_core.command._parent_has_no_console", return_value=True)
    def test_windowed_parent_keeps_output_and_closes_stdin(self, _windowed: object) -> None:
        result = Runner().run(
            [
                sys.executable,
                "-c",
                "import sys; print('visible'); print('eof' if sys.stdin.read() == '' else 'open')",
            ],
            capture=False,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("visible", result.stdout)
        self.assertIn("eof", result.stdout)

    def test_packaged_app_without_a_tty_has_no_console(self) -> None:
        from apprestore_core import command

        with patch.object(command.sys, "frozen", True, create=True):
            with patch("apprestore_core.command.os.isatty", return_value=False):
                self.assertTrue(command._frozen_app_without_tty())
            with patch("apprestore_core.command.os.isatty", return_value=True):
                self.assertFalse(command._frozen_app_without_tty())
        with patch.object(command.sys, "frozen", False, create=True):
            self.assertFalse(command._frozen_app_without_tty())


class ToolArgumentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = RecordingRunner()
        self.tools = AppRestoreTools(self.runner)  # type: ignore[arg-type]

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_login_delegates_all_secrets_to_interactive_ipatool(
        self,
        _resolve: object,
    ) -> None:
        self.tools.ipatool_login("owner@example.com")
        args = self.runner.calls[0][0]
        self.assertEqual(
            args,
            (
                "ipatool",
                "auth",
                "login",
                "--email",
                "owner@example.com",
            ),
        )
        self.assertNotIn("--password", args)
        self.assertNotIn("--auth-code", args)
        self.assertNotIn("--keychain-passphrase", args)
        self.assertEqual(self.runner.calls[0][1].get("capture"), False)

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_download_never_carries_purchase(
        self,
        _resolve: object,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "out.ipa"
            self.tools.download_ipa(output, store_id="123")
            store_args = self.runner.calls[-1][0]
            self.assertNotIn("--purchase", store_args)
            self.assertEqual(store_args[store_args.index("--platform") + 1], "iphone")
            self.assertEqual(self.runner.calls[-1][1].get("capture"), False)
            self.tools.download_ipa(output, bundle_id="com.example.alpha")
            self.assertNotIn("--purchase", self.runner.calls[-1][0])
            with self.assertRaises(TypeError):
                self.tools.download_ipa(output, store_id="123", purchase=True)  # type: ignore[call-arg]

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_purchase_is_its_own_json_command_and_needs_a_grant(self, _resolve: object) -> None:
        from apprestore_core.purchase_grant import PurchaseGrant, PurchaseNotAllowed, _mint

        self.runner.stdout = (
            '{"appId":1234567890,"purchaseAttempt":{"httpStatus":200,"outcome":"granted","pricingParameters":"STDQ"}}\n'
            '{"alreadyOwned":false,"appId":1234567890,"level":"info","success":true}\n'
        )
        payload = self.tools.purchase_license("1234567890", grant=_mint("1234567890", account="buyer@example.invalid", country="us", bundle_id="com.example.alpha"))
        args = self.runner.calls[-1][0]
        self.assertEqual(args[:4], ("ipatool", "--format", "json", "purchase"))
        self.assertIn("--expected-account-sha256", args)
        self.assertNotIn("buyer@example.invalid", args)
        self.assertEqual(args[-6:], ("--expected-country", "us", "--expected-bundle-id",
                                     "com.example.alpha", "--app-id", "1234567890"))
        self.assertNotIn("download", args)
        self.assertIs(payload["success"], True)
        calls = len(self.runner.calls)

        with self.assertRaises(PurchaseNotAllowed):
            self.tools.purchase_license("1234567890", grant=None)
        with self.assertRaises(PurchaseNotAllowed):
            self.tools.purchase_license("1234567890", grant=_mint("999", account="buyer@example.invalid", country="us", bundle_id="com.example.alpha"))
        with self.assertRaises(PurchaseNotAllowed):
            PurchaseGrant("1234567890", _key=object())
        grant = _mint("1234567890", account="buyer@example.invalid", country="us", bundle_id="com.example.alpha")
        self.tools.purchase_license("1234567890", grant=grant)
        with self.assertRaises(PurchaseNotAllowed):  # one-shot
            self.tools.purchase_license("1234567890", grant=grant)
        self.assertEqual(len(self.runner.calls), calls + 1)

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_purchase_failure_keeps_ipatool_error(self, _resolve: object) -> None:
        from apprestore_core.purchase_grant import _mint

        self.runner.returncode = 1
        self.runner.stdout = (
            '{"error":"failed to purchase item with param \'STDQ\': failed to purchase app",'
            '"level":"error","success":false}\n'
        )
        with self.assertRaises(ToolUnavailable) as caught:
            self.tools.purchase_license("1", grant=_mint("1", account="buyer@example.invalid", country="us", bundle_id="com.example.alpha"))
        self.assertIn("failed to purchase", str(caught.exception))

        self.runner.returncode = 0
        self.runner.stdout = '{"success":false,"error":"license is required"}'
        with self.assertRaises(ToolUnavailable):
            self.tools.purchase_license("1", grant=_mint("1", account="buyer@example.invalid", country="us", bundle_id="com.example.alpha"))

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_download_failure_keeps_the_tool_text(self, _resolve: object) -> None:
        self.runner.returncode = 1
        self.runner.stderr = (
            "failed to get item: keychain passphrase is required "
            "for owner@example.com"
        )
        with self.assertRaises(ToolUnavailable) as caught:
            self.tools.download_ipa(Path("out.ipa"), store_id="1406492297")
        message = str(caught.exception)
        self.assertIn("passphrase is required", message)
        self.assertNotIn("owner@example.com", message)

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_download_failure_keeps_the_error_at_the_end_of_a_long_log(self, _resolve: object) -> None:
        self.runner.returncode = 1
        self.runner.stderr = ("INF progress " * 80) + 'ERR error="failed to purchase app"'
        with self.assertRaises(ToolUnavailable) as caught:
            self.tools.download_ipa(Path("out.ipa"), store_id="481627348")
        self.assertIn("failed to purchase app", str(caught.exception))
        self.assertNotIn("INF progress", str(caught.exception))

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_download_failure_without_output_names_the_exit(self, _resolve: object) -> None:
        self.runner.returncode = 1
        self.runner.stderr = ""
        self.runner.stdout = ""
        with self.assertRaises(ToolUnavailable) as caught:
            self.tools.download_ipa(Path("out.ipa"), store_id="6817277802")
        self.assertIn("printed nothing", str(caught.exception))
        self.assertNotIn("ipatool failed", str(caught.exception))

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_login_marks_session_authenticated(self, _resolve: object) -> None:
        self.assertTrue(self.tools.ipatool_authenticated())
        self.assertEqual(
            self.runner.calls[-1][0],
            ("ipatool", "auth", "info"),
        )
        self.assertEqual(self.runner.calls[-1][1].get("capture"), False)

        self.tools._ipatool_session_authenticated = False
        self.runner.calls.clear()
        self.tools.ipatool_login("owner@example.com")
        self.assertTrue(self.tools._ipatool_session_authenticated)
        before = len(self.runner.calls)
        self.assertTrue(self.tools.ipatool_authenticated())
        self.assertEqual(len(self.runner.calls), before)

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_auth_info_captures_and_parses_json(self, _resolve: object) -> None:
        self.runner.stdout = '{"email":"owner@example.com","success":true}'

        payload = self.tools.ipatool_auth_info()

        self.assertEqual(
            payload,
            {"email": "owner@example.com", "success": True},
        )
        self.assertEqual(
            self.runner.calls[-1][0],
            ("ipatool", "--format", "json", "auth", "info"),
        )
        self.assertEqual(self.runner.calls[-1][1].get("capture"), True)
        self.assertEqual(self.runner.calls[-1][1].get("timeout"), 60)
        self.assertTrue(self.tools._ipatool_session_authenticated)

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_auth_info_rejects_malformed_or_unsuccessful_json(
        self,
        _resolve: object,
    ) -> None:
        for output in (
            "not-json",
            "[]",
            "{}",
            '{"success":false}',
            '{"success":false,"success":true}',
        ):
            with self.subTest(output=output):
                self.runner.stdout = output
                self.tools._ipatool_session_authenticated = False

                self.assertIsNone(self.tools.ipatool_auth_info())
                self.assertFalse(self.tools._ipatool_session_authenticated)

    def test_ipatool_version_requires_an_exact_version_token(self) -> None:
        for output in (
            "ipatool 12.3.10",
            "ipatool 2.3.10",
            f"ipatool {IPATOOL_VERSION}-beta",
        ):
            with self.subTest(output=output):
                self.runner.stdout = output
                ok, _detail = self.tools._ipatool_check("ipatool")
                self.assertFalse(ok)

        from apprestore_core.paths import IPATOOL_BUILD
        self.runner.stdout = f"ipatool version {IPATOOL_BUILD}"
        ok, _detail = self.tools._ipatool_check("ipatool")
        self.assertTrue(ok)

    @patch("apprestore_core.tools.resolve_windows_system_tool", return_value=None)
    def test_apple_service_never_falls_back_to_path_sc(self, _resolve: object) -> None:
        ok, detail = self.tools._apple_mobile_device_service()

        self.assertFalse(ok)
        self.assertIn("trusted System32", detail)
        self.assertEqual(self.runner.calls, [])

    @patch(
        "apprestore_core.tools.resolve_windows_system_tool",
        return_value=r"C:\Windows\System32\sc.exe",
    )
    def test_apple_service_uses_numeric_state_not_localized_word(
        self,
        _resolve: object,
    ) -> None:
        self.runner.stdout = "СОСТОЯНИЕ : 4  РАБОТАЕТ"

        ok, detail = self.tools._apple_mobile_device_service()

        self.assertTrue(ok)
        self.assertIn("running", detail)
        self.assertEqual(self.runner.calls[-1][1].get("timeout"), 15)

    @patch.dict(
        os.environ,
        {"APPRESTORE_IPATOOL_KEYCHAIN_PASSPHRASE": "must-not-leak"},
    )
    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_legacy_environment_passphrase_is_ignored(
        self,
        _resolve: object,
    ) -> None:
        tools = AppRestoreTools(self.runner)  # type: ignore[arg-type]

        tools.download_ipa(Path("out.ipa"), store_id="1")

        args = self.runner.calls[-1][0]
        self.assertNotIn("--keychain-passphrase", args)
        self.assertNotIn("must-not-leak", args)

    @patch(
        "apprestore_core.tools.resolve_windows_system_tool",
        return_value=r"C:\Users\owner\AppData\Local\Microsoft\WindowsApps\winget.exe",
    )
    def test_winget_is_never_retried_through_elevated_powershell(
        self,
        _resolve: object,
    ) -> None:
        self.runner.returncode = 23

        self.assertFalse(self.tools._winget_install_apple_bridge())

        self.assertEqual(len(self.runner.calls), 1)
        args = self.runner.calls[0][0]
        self.assertEqual(
            args[0],
            r"C:\Users\owner\AppData\Local\Microsoft\WindowsApps\winget.exe",
        )
        self.assertNotIn("Start-Process", " ".join(args))
        self.assertNotIn("RunAs", " ".join(args))

    @patch("apprestore_core.tools.importlib.util.find_spec", return_value=object())
    @patch("apprestore_core.tools.platform.system", return_value="Windows")
    def test_windows_uses_isolated_relocatable_pymobiledevice_command(
        self,
        _platform_system: object,
        _find_spec: object,
    ) -> None:
        self.runner.stdout = '["00008020-test"]\n'

        self.assertEqual(self.tools.list_udids(), ["00008020-test"])

        self.assertEqual(
            self.runner.calls[-1][0],
            (
                sys.executable,
                "-I",
                "-m",
                "pymobiledevice3",
                "usbmux",
                "list",
                "--simple",
                "--usb",
            ),
        )
        self.assertEqual(self.runner.calls[-1][1].get("timeout"), 60)

    @patch("apprestore_core.tools.importlib.util.find_spec", return_value=object())
    @patch("apprestore_core.tools.platform.system", return_value="Darwin")
    def test_macos_uses_isolated_relocatable_pymobiledevice_command(
        self,
        _platform_system: object,
        _find_spec: object,
    ) -> None:
        # install-macos.sh installs into a sibling ".venv-staging.*" directory
        # and moves it into place afterwards, which leaves the pip console
        # launcher pointing at the now-gone staging path. Invoking the
        # interpreter with -m sidesteps that broken launcher, same as Windows.
        self.runner.stdout = '["00008020-test"]\n'

        self.assertEqual(self.tools.list_udids(), ["00008020-test"])

        self.assertEqual(
            self.runner.calls[-1][0],
            (
                sys.executable,
                "-I",
                "-m",
                "pymobiledevice3",
                "usbmux",
                "list",
                "--simple",
                "--usb",
            ),
        )
        self.assertEqual(self.runner.calls[-1][1].get("timeout"), 60)

    def test_user_site_pymobiledevice3_is_queried_in_process(self) -> None:
        user_site = str(Path.home() / "user-site")
        spec = importlib.util.spec_from_file_location(
            "pymobiledevice3",
            str(Path(user_site) / "pymobiledevice3" / "__init__.py"),
        )
        with (
            patch("apprestore_core.tools.importlib.util.find_spec", return_value=spec),
            patch(
                "apprestore_core.tools.site.getusersitepackages",
                return_value=user_site,
            ),
            patch("apprestore_core.tools.platform.system", return_value="Windows"),
            patch.object(
                AppRestoreTools,
                "_list_udids_in_process",
                return_value=["00008020-test"],
            ) as listed,
            patch.object(
                AppRestoreTools,
                "_lockdown_values_in_process",
                return_value={"DeviceName": "iPhone", "ProductVersion": "18.2"},
            ) as info,
        ):
            self.assertEqual(self.tools.list_udids(), ["00008020-test"])
            device = self.tools.device_info("00008020-test")
            command = self.tools._pymobiledevice3_cmd("apps", "list")

        listed.assert_called_once_with()
        info.assert_called_once_with("00008020-test")
        self.assertEqual(device.name, "iPhone")
        self.assertEqual(device.ios_version, "18.2")
        self.assertEqual(self.runner.calls, [])
        self.assertNotIn("-I", command)
        self.assertEqual(command[:3], [sys.executable, "-m", "pymobiledevice3"])

    def test_device_info_removes_terminal_controls_and_newlines(self) -> None:
        self.runner.stdout = (
            '{"DeviceName":"\\u001b[31mWork\\nPhone\\u001b[0m",'
            '"ProductVersion":"17.5\\rspoofed",'
            '"ProductType":"iPad16,3","DeviceClass":"iPad"}'
        )
        with (
            patch.object(
                self.tools,
                "_pymobiledevice3_only_in_user_site",
                return_value=False,
            ),
            patch.object(
                self.tools,
                "_pymobiledevice3_cmd",
                return_value=["pymobiledevice3"],
            ),
        ):
            device = self.tools.device_info("UDID")

        self.assertEqual(device.name, "Work Phone")
        self.assertEqual(device.ios_version, "17.5 spoofed")
        self.assertEqual(device.product_type, "iPad16,3")
        self.assertEqual(device.device_class, "iPad")

    def test_device_app_state_distinguishes_absent_unknown_and_installed(self) -> None:
        with patch.object(
            self.tools,
            "_list_apps_with_metadata",
            side_effect=[
                {},
                RuntimeError("usb disconnected"),
                {
                    "com.example.app": {
                        "CFBundleIdentifier": "com.example.app",
                        "ApplicationType": "User",
                    }
                },
            ],
        ):
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.ABSENT,
            )
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.UNKNOWN,
            )
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.INSTALLED,
            )

    def test_device_app_state_distinguishes_offloaded_and_downloading(self) -> None:
        with patch.object(
            self.tools,
            "_list_apps_with_metadata",
            side_effect=[
                {
                    "com.example.app": {
                        "CFBundleIdentifier": "com.example.app",
                        "IsPlaceholder": True,
                    }
                },
                {
                    "com.example.app": {
                        "CFBundleIdentifier": "com.example.app",
                        "IsPlaceholder": True,
                        "DownloadState": "Downloading",
                    }
                },
            ],
        ):
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.OFFLOADED,
            )
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.DOWNLOADING,
            )

    def test_device_app_state_rejects_conflicts_and_uses_exact_states(self) -> None:
        with patch.object(
            self.tools,
            "_list_apps_with_metadata",
            side_effect=[
                {
                    "com.example.app": {
                        "CFBundleIdentifier": "com.example.other",
                        "ApplicationType": "User",
                    }
                },
                {
                    "com.example.app": {
                        "CFBundleIdentifier": "com.example.app",
                        "ApplicationType": "User",
                        "IsDownloading": True,
                    }
                },
                {
                    "com.example.app": {
                        "CFBundleIdentifier": "com.example.app",
                        "IsPlaceholder": True,
                        "InstallState": "NotInstalled",
                    }
                },
            ],
        ):
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.UNKNOWN,
            )
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.DOWNLOADING,
            )
            self.assertIs(
                self.tools.device_app_state("UDID", "com.example.app"),
                DeviceAppState.OFFLOADED,
            )

    def test_device_snapshot_requests_only_one_lightweight_record(self) -> None:
        with patch.object(
            self.tools,
            "_list_apps_with_metadata",
            return_value={
                "com.example.app": {
                    "CFBundleIdentifier": "com.example.app",
                    "CFBundleShortVersionString": "1.2.3",
                    "ApplicationType": "User",
                }
            },
        ) as lookup:
            snapshot = self.tools.device_app_snapshot("UDID", "com.example.app")

        self.assertEqual(snapshot, (DeviceAppState.INSTALLED, "1.2.3"))
        lookup.assert_called_once_with(
            "UDID",
            timeout=15,
            bundle_id="com.example.app",
            include_store_metadata=False,
        )

    def test_lightweight_lookup_omits_store_blobs_and_filters_bundle(self) -> None:
        observed: dict[str, object] = {}

        class AsyncContext:
            def __init__(self, value: object) -> None:
                self.value = value

            async def __aenter__(self) -> object:
                return self.value

            async def __aexit__(self, *_args: object) -> None:
                return None

        class FakeInstallationProxy:
            async def lookup(self, options: dict[str, object]) -> dict[str, object]:
                observed.update(options)
                return {}

        async def create_using_usbmux(**_kwargs: object) -> AsyncContext:
            return AsyncContext(object())

        lockdown = types.ModuleType("pymobiledevice3.lockdown")
        lockdown.create_using_usbmux = create_using_usbmux  # type: ignore[attr-defined]
        installation = types.ModuleType(
            "pymobiledevice3.services.installation_proxy"
        )
        installation.InstallationProxyService = (  # type: ignore[attr-defined]
            lambda _lockdown: AsyncContext(FakeInstallationProxy())
        )
        package = types.ModuleType("pymobiledevice3")
        package.__path__ = []  # type: ignore[attr-defined]
        services = types.ModuleType("pymobiledevice3.services")
        services.__path__ = []  # type: ignore[attr-defined]

        with patch.dict(
            sys.modules,
            {
                "pymobiledevice3": package,
                "pymobiledevice3.lockdown": lockdown,
                "pymobiledevice3.services": services,
                "pymobiledevice3.services.installation_proxy": installation,
            },
        ):
            self.tools._list_apps_with_metadata(
                "UDID",
                bundle_id="com.example.app",
                include_store_metadata=False,
            )

        self.assertEqual(observed["BundleIDs"], ["com.example.app"])
        attributes = observed["ReturnAttributes"]
        self.assertIsInstance(attributes, list)
        self.assertNotIn("iTunesMetadata", attributes)
        self.assertNotIn("ApplicationSINF", attributes)

    def test_direct_install_disables_library_progress_in_json_mode(self) -> None:
        observed: dict[str, object] = {}

        class AsyncContext:
            def __init__(self, value: object) -> None:
                self.value = value

            async def __aenter__(self) -> object:
                return self.value

            async def __aexit__(self, *_args: object) -> None:
                return None

        class FakeAfc:
            async def makedirs(self, _path: str) -> None:
                return None

            async def push(
                self,
                _source: str,
                _destination: str,
                *,
                progress_bar: bool,
            ) -> None:
                observed["progress_bar"] = progress_bar

            async def rm_single(self, _path: str, *, force: bool) -> None:
                observed["removed"] = force

        class FakeInstallationProxy:
            async def send_package(self, *_args: object) -> None:
                observed["installed"] = True

        async def create_using_usbmux(**_kwargs: object) -> AsyncContext:
            return AsyncContext(object())

        lockdown = types.ModuleType("pymobiledevice3.lockdown")
        lockdown.create_using_usbmux = create_using_usbmux  # type: ignore[attr-defined]
        afc = types.ModuleType("pymobiledevice3.services.afc")
        afc.AfcService = lambda _lockdown: AsyncContext(FakeAfc())  # type: ignore[attr-defined]
        installation = types.ModuleType(
            "pymobiledevice3.services.installation_proxy"
        )
        installation.InstallationProxyService = (  # type: ignore[attr-defined]
            lambda _lockdown: AsyncContext(FakeInstallationProxy())
        )
        package = types.ModuleType("pymobiledevice3")
        package.__path__ = []  # type: ignore[attr-defined]
        services = types.ModuleType("pymobiledevice3.services")
        services.__path__ = []  # type: ignore[attr-defined]

        tools = AppRestoreTools(self.runner, json_output=True)  # type: ignore[arg-type]
        with patch.dict(
            sys.modules,
            {
                "pymobiledevice3": package,
                "pymobiledevice3.lockdown": lockdown,
                "pymobiledevice3.services": services,
                "pymobiledevice3.services.afc": afc,
                "pymobiledevice3.services.installation_proxy": installation,
            },
        ):
            result = tools.install_ipa("UDID", Path("example.ipa"))

        self.assertIs(result, InstallRequestState.COMPLETED)
        self.assertIs(observed["progress_bar"], False)
        self.assertIs(observed["installed"], True)
        self.assertIs(observed["removed"], True)

    def test_direct_install_classifies_failures_around_request_boundary(self) -> None:
        def classify(failure: str) -> InstallRequestState:
            class AsyncContext:
                def __init__(self, value: object) -> None:
                    self.value = value

                async def __aenter__(self) -> object:
                    return self.value

                async def __aexit__(self, *_args: object) -> None:
                    return None

            class FakeAfc:
                async def makedirs(self, _path: str) -> None:
                    return None

                async def push(
                    self,
                    _source: str,
                    _destination: str,
                    *,
                    progress_bar: bool,
                ) -> None:
                    del progress_bar
                    if failure == "push":
                        raise RuntimeError("USB lost before upload")

                async def rm_single(self, _path: str, *, force: bool) -> None:
                    del force

            class FakeInstallationProxy:
                async def send_package(self, *_args: object) -> None:
                    if failure == "send":
                        raise RuntimeError("USB lost after send began")

            async def create_using_usbmux(**_kwargs: object) -> AsyncContext:
                return AsyncContext(object())

            lockdown = types.ModuleType("pymobiledevice3.lockdown")
            lockdown.create_using_usbmux = create_using_usbmux  # type: ignore[attr-defined]
            afc = types.ModuleType("pymobiledevice3.services.afc")
            afc.AfcService = lambda _lockdown: AsyncContext(FakeAfc())  # type: ignore[attr-defined]
            installation = types.ModuleType(
                "pymobiledevice3.services.installation_proxy"
            )
            installation.InstallationProxyService = (  # type: ignore[attr-defined]
                lambda _lockdown: AsyncContext(FakeInstallationProxy())
            )
            package = types.ModuleType("pymobiledevice3")
            package.__path__ = []  # type: ignore[attr-defined]
            services = types.ModuleType("pymobiledevice3.services")
            services.__path__ = []  # type: ignore[attr-defined]

            with patch.dict(
                sys.modules,
                {
                    "pymobiledevice3": package,
                    "pymobiledevice3.lockdown": lockdown,
                    "pymobiledevice3.services": services,
                    "pymobiledevice3.services.afc": afc,
                    "pymobiledevice3.services.installation_proxy": installation,
                },
            ):
                return self.tools.install_ipa("UDID", Path("example.ipa"))

        self.assertIs(
            classify("push"),
            InstallRequestState.FAILED_BEFORE_REQUEST,
        )
        self.assertIs(
            classify("send"),
            InstallRequestState.INDETERMINATE,
        )

    def test_runtime_doctor_detects_metadata_drift(self) -> None:
        distribution = Mock()
        distribution.version = "0.1.4"
        distribution.read_text.return_value = None
        with patch(
            "apprestore_core.tools.package_metadata.distribution",
            return_value=distribution,
        ):
            check = self.tools._runtime_provenance_check()

        self.assertFalse(check.ok)
        self.assertTrue(check.required)
        self.assertIn("metadata=0.1.4", check.detail)

    def test_runtime_doctor_marks_editable_checkout_as_warning(self) -> None:
        distribution = Mock()
        distribution.version = __version__
        distribution.read_text.return_value = (
            '{"url":"file:///source","dir_info":{"editable":true}}'
        )
        with patch(
            "apprestore_core.tools.package_metadata.distribution",
            return_value=distribution,
        ):
            check = self.tools._runtime_provenance_check()

        self.assertFalse(check.ok)
        self.assertFalse(check.required)
        self.assertIn("editable source=", check.detail)


def _without_proxy_environment() -> Any:
    """Убрать прокси-переменные только на время теста, не портя процесс."""
    environment = {
        name: value
        for name, value in os.environ.items()
        if name.lower() not in {"https_proxy", "http_proxy"}
    }
    return patch.dict(os.environ, environment, clear=True)


class IpatoolProxyEnvironmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = RecordingRunner()
        self.tools = AppRestoreTools(self.runner)  # type: ignore[arg-type]

    @patch("apprestore_core.tools.windows_system_proxy")
    def test_explicit_environment_proxy_is_never_overridden(
        self,
        system_proxy: Mock,
    ) -> None:
        system_proxy.return_value = ("http://127.0.0.1:9", "localhost")
        with patch.dict(
            os.environ,
            {"HTTPS_PROXY": "http://proxy.example:3128"},
            clear=False,
        ):
            self.assertEqual(self.tools._resolve_ipatool_proxy_env(), {})
        system_proxy.assert_not_called()

    @patch("apprestore_core.tools.windows_system_proxy")
    def test_unreachable_system_proxy_still_applies(
        self,
        system_proxy: Mock,
    ) -> None:
        # Системный прокси часто указывает на выключенный VPN-клиент.
        system_proxy.return_value = ("http://127.0.0.1:10809", "localhost")
        with _without_proxy_environment():
            self.assertEqual(self.tools._resolve_ipatool_proxy_env()["HTTPS_PROXY"], "http://127.0.0.1:10809")

    @patch("apprestore_core.tools.windows_system_proxy")
    def test_reachable_system_proxy_reaches_ipatool(
        self,
        system_proxy: Mock,
    ) -> None:
        system_proxy.return_value = ("http://127.0.0.1:10809", "localhost,::1")
        with _without_proxy_environment():
            resolved = self.tools._resolve_ipatool_proxy_env()

        self.assertEqual(
            resolved,
            {
                "HTTP_PROXY": "http://127.0.0.1:10809",
                "HTTPS_PROXY": "http://127.0.0.1:10809",
                "NO_PROXY": "localhost,::1",
            },
        )

    @patch("apprestore_core.tools.windows_system_proxy", return_value=None)
    @patch("apprestore_core.tools.macos_system_proxy")
    def test_unreachable_macos_system_proxy_still_applies(
        self,
        system_proxy: Mock,
        _windows_system_proxy: Mock,
    ) -> None:
        # Системный прокси в Network preferences часто указывает на
        # выключенный VPN-клиент.
        system_proxy.return_value = ("http://127.0.0.1:10809", "localhost")
        with _without_proxy_environment():
            self.assertEqual(self.tools._resolve_ipatool_proxy_env()["HTTPS_PROXY"], "http://127.0.0.1:10809")

    @patch("apprestore_core.tools.windows_system_proxy", return_value=None)
    @patch("apprestore_core.tools.macos_system_proxy")
    def test_reachable_macos_system_proxy_reaches_ipatool(
        self,
        system_proxy: Mock,
        _windows_system_proxy: Mock,
    ) -> None:
        system_proxy.return_value = ("http://127.0.0.1:10809", "localhost,::1")
        with _without_proxy_environment():
            resolved = self.tools._resolve_ipatool_proxy_env()

        self.assertEqual(
            resolved,
            {
                "HTTP_PROXY": "http://127.0.0.1:10809",
                "HTTPS_PROXY": "http://127.0.0.1:10809",
                "NO_PROXY": "localhost,::1",
            },
        )

    @patch("apprestore_core.tools.resolve_tool", return_value="ipatool")
    def test_every_networked_ipatool_call_carries_the_proxy(
        self,
        _resolve: Mock,
    ) -> None:
        proxy = {"HTTPS_PROXY": "http://127.0.0.1:10809"}
        self.tools._resolve_ipatool_proxy_env = lambda: proxy

        self.tools.ipatool_login("owner@example.com")
        with tempfile.TemporaryDirectory() as directory:
            self.tools.download_ipa(
                Path(directory) / "out.ipa",
                bundle_id="com.example.alpha",
            )
        self.runner.stdout = "[]"
        self.tools.search_apps("alpha")

        self.assertTrue(self.runner.calls)
        for command, keywords in self.runner.calls:
            with self.subTest(command=command[:2]):
                self.assertEqual(keywords.get("env"), proxy)


if __name__ == "__main__":
    unittest.main()
