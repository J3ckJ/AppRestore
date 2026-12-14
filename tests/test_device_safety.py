"""Offline installation and queue invariants. Never start ipatool or attach a phone."""

from __future__ import annotations

import asyncio
import os
import plistlib
import stat
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from apprestore_core.catalog import load_imazing_app_records, parse_offloaded_apps
from apprestore_core.ipa import IpaError, read_ipa_metadata, scan_ipas, verify_store_metadata
from apprestore_core.ipa_index import IpaIndex, IpaIndexError
from apprestore_core.known_apps import KnownAppsLockError, remember_known_app
from apprestore_core.models import Device, DeviceAppState, OffloadedApp
from apprestore_core.service import (
    AppRestoreError,
    AppRestoreService,
    DeviceInstallPending,
    DownloadIdentityMismatch,
)
from apprestore_core.tools import AppRestoreTools, InstallRequestState, ToolUnavailable
from apprestore_gui.ui4b.catalog import ACTION_OFFLOADED, ACTION_STORE, GROUP_OFFLOADED, GROUP_REMOVED, RestoreItem
from apprestore_gui.ui4b.flow import RestoreFlow
from apprestore_gui.ui4b.home import HomeInput, home_view
from apprestore_gui.ui4b.queue import RestoreQueue
from apprestore_gui.ui4b.space import DeviceSpace
from tests.helpers import make_ipa

BUNDLE = "com.example.alpha"
STORE = "12345678"


def service(tmp_path: Path, tools: object) -> AppRestoreService:
    return AppRestoreService(tools=tools, library=tmp_path / "ipa", cache=tmp_path / "cache")


def test_bad_store_metadata_never_becomes_history(tmp_path, monkeypatch):
    record = Mock()
    monkeypatch.setattr("apprestore_core.service.remember_known_app", record)
    tools = Mock()
    tools.ipatool_authenticated.return_value = True

    def download(path, **kwargs):
        make_ipa(path)
        with zipfile.ZipFile(path, "a") as archive:
            archive.writestr("iTunesMetadata.plist", plistlib.dumps({
                "itemId": int(STORE), "softwareVersionBundleId": "org.example.other",
            }))
        return True

    tools.download_ipa.side_effect = download
    core = service(tmp_path, tools)
    with pytest.raises(DownloadIdentityMismatch):
        core.restore_by_store_id("phone", STORE, expected_bundle_id=BUNDLE, acquire_license=True)
    record.assert_not_called()
    tools.install_ipa.assert_not_called()
    tools.purchase_license.assert_not_called()
    assert len(tools.download_ipa.call_args_list) == 1


def test_ambiguous_store_metadata_is_not_a_confirmation(tmp_path):
    path = make_ipa(tmp_path / "app.ipa", store_id=STORE)
    with zipfile.ZipFile(path, "a") as archive:
        archive.writestr("./iTunesMetadata.plist", plistlib.dumps({"itemId": int(STORE)}))
    with pytest.raises(IpaError, match="ambiguous"):
        verify_store_metadata(path, STORE, BUNDLE)


def test_changed_library_copy_stops_before_the_phone(tmp_path):
    tools = Mock()
    core = service(tmp_path, tools)
    path = make_ipa(tmp_path / "app.ipa", store_id=STORE)
    digest = core._sha256(path)
    make_ipa(path, name="Renamed", store_id=STORE)
    with pytest.raises(DownloadIdentityMismatch):
        core.install("phone", path, expected_sha256=digest, expected_bundle_id=BUNDLE)
    tools.install_ipa.assert_not_called()


@pytest.mark.parametrize("state", [DeviceAppState.DOWNLOADING, DeviceAppState.UNKNOWN])
def test_no_install_over_an_active_or_indeterminate_download(tmp_path, state):
    tools = Mock()
    tools.device_app_snapshot.return_value = (state, None)
    core = service(tmp_path, tools)
    with pytest.raises(DeviceInstallPending):
        core.install("phone", make_ipa(tmp_path / "app.ipa"))
    tools.install_ipa.assert_not_called()


def test_no_false_confirmation_from_incomplete_or_wrong_version_field(tmp_path, monkeypatch):
    tools = AppRestoreTools()
    lookup = Mock(return_value={BUNDLE: {}})
    monkeypatch.setattr(tools, "_list_apps_with_metadata", lookup)
    assert tools.device_app_state("phone", BUNDLE) == DeviceAppState.UNKNOWN
    lookup.return_value = {BUNDLE: {
        "CFBundleIdentifier": BUNDLE, "ApplicationType": "User", "CFBundleVersion": "2",
    }}
    core = service(tmp_path, tools)
    with pytest.raises(AppRestoreError, match="did not confirm"):
        core._wait_until_installed("phone", BUNDLE, expected_version="2", timeout=0)
    assert core._wait_until_installed(
        "phone", BUNDLE, expected_version="2", build_number_only=True, timeout=0,
    ) is DeviceAppState.INSTALLED


def test_rejected_install_is_terminal_even_if_old_version_present(tmp_path):
    tools = Mock()
    tools.device_app_snapshot.return_value = (DeviceAppState.INSTALLED, "1.0")
    tools.install_ipa.return_value = InstallRequestState.REJECTED
    with pytest.raises(AppRestoreError, match="отказала"):
        service(tmp_path, tools).install("phone", make_ipa(tmp_path / "app.ipa"))
    assert tools.device_app_snapshot.call_count == 1


def test_downloads_ambiguous_copies_and_different_versions_need_explicit_choice(tmp_path, monkeypatch):
    core = service(tmp_path, Mock())
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    preferred = make_ipa(core.library / "right.ipa", version="2")
    downloads = make_ipa(tmp_path / "Downloads" / "newer.ipa", version="1")
    assert core.find_local(BUNDLE) == preferred
    assert downloads in [item.path for item in core.scan_local()[0]]
    payload = {BUNDLE: {"IsPlaceholder": True, "CFBundleShortVersionString": "3"}}
    assert parse_offloaded_apps(payload, [read_ipa_metadata(preferred)])[0].local_ipa is None
    make_ipa(core.library / "second.ipa", version="3")
    core.scan_local(refresh=True)
    assert core.find_local(BUNDLE) is None
    payload[BUNDLE]["IsDownloading"] = True
    assert parse_offloaded_apps(payload, []) == []


def test_truncated_xml_does_not_cancel_scan_and_staging_is_excluded(tmp_path):
    valid = make_ipa(tmp_path / "valid.ipa")
    make_ipa(tmp_path / ".apprestore-download-42" / "part.ipa")
    with zipfile.ZipFile(tmp_path / "bad.ipa", "w") as archive:
        archive.writestr("Payload/Bad.app/Info.plist", b"<?xml version='1.0'?><plist><dict>")
    entries, errors = scan_ipas([tmp_path])
    assert [entry.path for entry in entries] == [valid]
    assert [path.name for path, _ in errors] == ["bad.ipa"]
    bad = tmp_path / "Apps.plist"
    bad.write_bytes(b"<?xml version='1.0'?><plist><dict>")
    assert load_imazing_app_records([bad]) == {}


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_existing_roots_are_not_chmoded_and_links_are_not_followed(tmp_path):
    root = tmp_path / "ipa"
    root.mkdir()
    root.chmod(0o750)
    core = service(tmp_path, Mock())
    assert stat.S_IMODE(core.library.stat().st_mode) == 0o750
    target = tmp_path / "existing"
    target.write_bytes(b"retained")
    target.chmod(0o640)
    linked = tmp_path / "index.sqlite"
    linked.symlink_to(target)
    with pytest.raises(IpaIndexError):
        IpaIndex(linked)
    (tmp_path / ".history.json.lock").symlink_to(target)
    with pytest.raises(KnownAppsLockError):
        remember_known_app(path=tmp_path / "history.json", bundle_id=BUNDLE)
    assert target.read_bytes() == b"retained" and stat.S_IMODE(target.stat().st_mode) == 0o640


def test_temporary_file_cleanup_retries_only_this_devices_failed_operation(tmp_path, capsys):
    tools = AppRestoreTools()
    tools.staging_cache = tmp_path
    token = "a" * 32
    afc = SimpleNamespace(rm_single=AsyncMock(return_value=False))
    asyncio.run(tools._remove_staged_ipa(afc, "A-serial", token))
    assert tools.staging_warning and "A-serial" not in capsys.readouterr().err
    reboot = AppRestoreTools()
    reboot.staging_cache = tmp_path
    other = SimpleNamespace(rm_single=AsyncMock(return_value=True))
    asyncio.run(reboot._retry_staged_cleanup(other, "B-serial"))
    other.rm_single.assert_not_called()
    asyncio.run(reboot._retry_staged_cleanup(other, "A-serial"))
    asyncio.run(reboot._retry_staged_cleanup(other, "A-serial"))
    other.rm_single.assert_awaited_once_with(f"/PublicStaging/AppRestore/{token}.ipa", force=True)


def test_fresh_space_before_staging_on_phone_and_computer(tmp_path, monkeypatch):
    path = make_ipa(tmp_path / "app.ipa")
    afc = SimpleNamespace(get_device_info=AsyncMock(return_value={"FSFreeBytes": str(path.stat().st_size)}))
    with pytest.raises(ToolUnavailable, match="места"):
        asyncio.run(AppRestoreTools._check_device_space(afc, path))
    core = service(tmp_path, Mock())
    monkeypatch.setattr("apprestore_core.service.shutil.disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(AppRestoreError):
        core.install("phone", path)
    core.tools.install_ipa.assert_not_called()


def test_offloaded_queue_waits_for_current_worker_and_never_dispatches_after_stop():
    start = Mock(return_value=True)
    flow = RestoreFlow(SimpleNamespace(restore_offloaded=start))
    items = [RestoreItem(key, key, GROUP_OFFLOADED, ACTION_OFFLOADED, expected_udid="A") for key in ("a", "b")]
    flow.begin(items, DeviceSpace())
    flow.on_app_restored("a")
    flow.stop()
    assert flow.running
    flow.on_restore_settled("")
    start.assert_called_once_with(["a"], expected_udid="A")
    assert flow.queue.finished and flow.queue.done_keys() == {"a"}
    assert flow.queue.rows()[1]["right"] == "Остановлено"


def test_busy_refusal_and_foreign_settlements_never_advance_other_items():
    start = Mock(side_effect=[True, False])
    flow = RestoreFlow(SimpleNamespace(install_store=start))
    items = [RestoreItem(k, k, GROUP_REMOVED, ACTION_STORE, store_id=k, bundle_id=BUNDLE)
             for k in ("12345678", "87654321")]
    flow.begin(items, DeviceSpace())
    flow.on_install_settled("87654321", True, "")
    flow.on_install_settled("", True, "")
    start.assert_called_once_with("12345678", expected_bundle_id=BUNDLE)
    assert flow.running and flow.queue.done_count == 0
    flow.on_install_settled("12345678", True, "")
    assert flow.queue.finished and flow.queue.done_count == len(flow.queue.failed) == 1


def test_styled_home_escapes_names_and_reasons():
    queue = RestoreQueue()
    queue.start([RestoreItem("test", "A&B", GROUP_OFFLOADED, ACTION_OFFLOADED)])
    queue.settle("test", False, "<error>")
    lead = home_view(HomeInput(connected=True, signed_in=True, queue=queue))["lead"]
    assert "A&amp;B" in lead and "&lt;error&gt;" in lead


@pytest.fixture
def qt_session(tmp_path, monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    qt = pytest.importorskip("PySide6.QtWidgets")
    from apprestore_gui import quick_session as qs

    app = qt.QApplication.instance() or qt.QApplication([])
    monkeypatch.setenv("APPRESTORE_IPA_DIR", str(tmp_path / "ipa"))
    monkeypatch.setenv("APPRESTORE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(qs, "load_bindings", lambda: {})
    session = qs.QuickSession()
    session._udid = session._phone_udid = "A"
    session._phone_rows = [{"bundleId": BUNDLE}]
    session._device_cache["B"] = Device(udid="B")
    return app, session


def test_automatic_switch_clears_phone_and_rejects_stale_dispatch(qt_session, monkeypatch):
    _, session = qt_session
    monkeypatch.setattr(session.service, "connected_udids", lambda: ["B"])
    monkeypatch.setattr(session.service, "offloaded", lambda udid: [])
    session._poll_once()
    assert session.current_udid() == "B" and not session.phoneApps
    assert not session.restore([BUNDLE], expected_udid="A")
    assert not session.installSaved("x.ipa", expected_udid="A")
    assert not session.installStore(STORE, expected_udid="A")


def test_quick_native_timeout_never_starts_an_ipa_retry(qt_session, monkeypatch):
    _, session = qt_session
    failure = Mock(side_effect=DeviceInstallPending("refusing a competing IPA install"))
    monkeypatch.setattr(session.service, "restore_offloaded", failure)
    item = OffloadedApp(BUNDLE, "Alpha", "1")
    with pytest.raises(DeviceInstallPending):
        session._restore_one("A", item)
    failure.assert_called_once_with("A", item, try_device_redownload=True)


def test_late_callback_for_same_identity_cannot_confirm_new_operation(qt_session, monkeypatch):
    from apprestore_gui.ui4b.qt_bridge import SessionSource

    _, session = qt_session
    tokens = []

    def start(store_id, **kwargs):
        tokens.append(kwargs["operation_token"])
        return True

    monkeypatch.setattr(session, "installStore", start)
    source = SessionSource(session)
    settled = []
    source.installSettled.connect(lambda *a: settled.append(a))
    for _ in range(2):
        assert source.install_store(STORE)
    session.operationSettled.emit(tokens[0], STORE, True, "")
    session.operationSettled.emit(tokens[1], "87654321", True, "")
    assert not settled
    session.operationSettled.emit(tokens[1], STORE, True, "")
    assert settled == [(STORE, True, "")]


def test_partial_confirmation_cannot_promote_catalogue_identity(tmp_path):
    from apprestore_core.known_apps import load_known_apps

    path = tmp_path / "history.json"
    remember_known_app(path=path, store_id=STORE, bundle_id=BUNDLE, status="candidate")
    remember_known_app(path=path, bundle_id=BUNDLE, status="restored")
    apps = load_known_apps(path)
    assert len(apps) == 1
    assert apps[0]["bundleId"] == BUNDLE and apps[0]["storeId"] is None


def test_stale_offloaded_list_cannot_send_a_second_restore(tmp_path):
    tools = Mock()
    tools.device_app_state.return_value = DeviceAppState.DOWNLOADING
    with pytest.raises(DeviceInstallPending):
        service(tmp_path, tools).restore_offloaded("phone", OffloadedApp(BUNDLE, "Alpha", "1"))
    tools.device_request_redownload.assert_not_called()
    tools.install_ipa.assert_not_called()


def test_real_qt_worker_releases_busy_before_the_next_offloaded_item(qt_session, monkeypatch):
    import time
    from apprestore_gui.ui4b.qt_bridge import SessionSource

    app, session = qt_session
    keys = ["com.example.one", "com.example.two"]
    session._by_key = {key: OffloadedApp(key, key, "1") for key in keys}
    calls = []
    monkeypatch.setattr(session.service, "restore_offloaded",
                        lambda phone, item, **kwargs: calls.append((phone, item.bundle_id)))
    source = SessionSource(session)
    flow = RestoreFlow(source)
    source.appRestored.connect(flow.on_app_restored)
    source.restoreSettled.connect(flow.on_restore_settled)
    items = [RestoreItem(key, key, GROUP_OFFLOADED, ACTION_OFFLOADED, expected_udid="A") for key in keys]
    flow.begin(items, DeviceSpace())
    deadline = time.monotonic() + 2
    while flow.running and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert calls == [("A", keys[0]), ("A", keys[1])]
    assert flow.queue.done_count == 2 and not session._busy


def test_finder_forwards_independent_bundle_for_store_download(qt_session, monkeypatch):
    from apprestore_gui.ui4b.fake_data import FakeSource
    from apprestore_gui.ui4b.qt_bridge import Restore4b
    from apprestore_gui.ui4b.search import search_store

    controller = Restore4b(FakeSource("missing"))
    controller.finder.state.store = search_store(
        "Alpha",
        itunes_search=lambda *a, **kw: [{"name": "Alpha", "bundleId": BUNDLE, "storeId": STORE}],
        itunes_lookup=lambda sid: None,
    )
    started = []
    monkeypatch.setattr(controller, "_start", started.extend)
    controller.installFound(STORE, "Alpha")
    assert started[0].bundle_id == BUNDLE
