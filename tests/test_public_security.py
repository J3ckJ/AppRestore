"""Offline checks of the public catalog boundary and helper compatibility."""

import gzip
import io
import json
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from apprestore_core import catalog, cli, delisted_search, paths, public_http as http

URL = "https://itunes.apple.com/lookup?id=361309726&country=us"
SID = "361309726"
ROW = {"trackId": int(SID), "kind": "software", "wrapperType": "software",
       "bundleId": "com.apple.Pages", "currency": "USD", "price": 0.0}


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(http, "budget", http.RequestBudget())
    catalog._HTTP_JSON_CACHE.clear()
    yield
    catalog._HTTP_JSON_CACHE.clear()


def fetch(url=URL, **headers):
    return http.open_public(urllib.request.Request(url, headers=headers), timeout=5, hosts=(http.ITUNES,))


class Response(io.BytesIO):
    status = 200
    headers = {"Content-Type": "text/javascript; charset=utf-8"}

    def geturl(self):
        return URL


def payload(rows):
    return Response(json.dumps({"resultCount": len(rows), "results": rows}).encode())


@pytest.mark.parametrize("bad", [
    "http://itunes.apple.com/lookup", "https://itunes.apple.com.other.test/",
    "https://example.test@itunes.apple.com/", "https://itunes.apple.com:8443/",
    "https://itunes.apple.com/\\example.org", "file:///tmp/file",
])
def test_rejects_initial_url_and_redirect_without_contact(monkeypatch, bad):
    body = Mock()
    body.read.side_effect = AssertionError("do not read redirect body")
    opener = Mock()
    opener.open.side_effect = urllib.error.HTTPError(URL, 302, "", {"Location": bad}, body)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(ValueError):
        fetch(bad)
    opener.open.assert_not_called()
    with pytest.raises(ValueError):
        fetch()
    opener.open.assert_called_once()
    body.close.assert_called_once()


@pytest.mark.parametrize("header", ["Cookie", "Authorization", "X-Apple-Store-Front", "Proxy-Authorization"])
def test_account_headers_never_enter_public_transport(header):
    with pytest.raises(ValueError):
        fetch(**{header: "untrusted"})


def test_no_unbounded_redirect_or_credentials(monkeypatch):
    def redirect(req, timeout):
        assert req.data is None and not req.has_header("Cookie")
        raise urllib.error.HTTPError(URL, 307, "", {"Location": "/other", "Set-Cookie": "a=b"}, Response())

    opener = Mock()
    opener.open.side_effect = redirect
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(urllib.error.HTTPError):
        fetch()
    assert opener.open.call_count == 4


@pytest.mark.parametrize("code", [429, 503])
def test_retry_after_shared_across_requests(monkeypatch, code):
    now = [100.0]
    monkeypatch.setattr(http, "budget", http.RequestBudget(clock=lambda: now[0]))
    opener = Mock()
    opener.open.side_effect = [
        urllib.error.HTTPError(URL, code, "", {"Retry-After": "135"}, Response()),
        payload([]),
    ]
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: opener)
    with pytest.raises(urllib.error.HTTPError):
        fetch()
    now[0] += 134
    with pytest.raises(urllib.error.URLError, match="rate limited"):
        fetch(URL + "&x=y")
    opener.open.assert_called_once()
    now[0] += 2
    fetch().close()
    assert opener.open.call_count == 2


def test_concurrent_budget_has_one_limit():
    budget = http.RequestBudget(clock=lambda: 0)
    def attempt(_):
        try:
            budget.acquire()
            return 1
        except urllib.error.URLError:
            return 0
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(100))) == 18


def test_fresh_offer_never_uses_cached_price(monkeypatch):
    responses = Mock(side_effect=[payload([ROW]), payload([dict(ROW, price=7.0)])])
    monkeypatch.setattr(http, "open_public", responses)
    assert catalog._http_json(URL)["results"][0]["price"] == 0
    assert catalog.lookup_itunes_offer(SID, countries=("US",))["price"] == 7
    assert responses.call_count == 2


@pytest.mark.parametrize("rows", [[ROW, dict(ROW, price=7)], [dict(ROW, price=7), ROW]])
def test_conflicting_rows_block_single_and_batch(monkeypatch, rows):
    monkeypatch.setattr(http, "open_public", lambda *a, **kw: payload(rows))
    assert catalog.lookup_itunes_offer(SID, countries=("us",)) is None
    assert catalog.lookup_itunes_offers([SID], "us")[SID] is None


@pytest.mark.parametrize("change", [{"trackId": 361304891}, {"wrapperType": "track"},
                                     {"kind": "song"}, {"bundleId": ""}, {"currency": ""}])
def test_offer_requires_one_matching_software_product(monkeypatch, change):
    monkeypatch.setattr(http, "open_public", lambda *a, **kw: payload([dict(ROW, **change)]))
    assert catalog.lookup_itunes_offer(SID, countries=("US",)) is None


@pytest.mark.parametrize("value", [True, -0.01, "0", 10**360, float("inf"), float("nan")])
def test_invalid_price_never_becomes_zero(value):
    assert http.price(value) is None


def test_strict_public_json():
    for raw in [b'{"price":7,"price":0}', b'{"price":NaN}', b'log line\n{"price":0}']:
        with pytest.raises(ValueError):
            http.parse_json(raw)
    with pytest.raises(ValueError):
        http.result_rows({"resultCount": 1, "results": []})


def test_oversized_and_truncated_data():
    with pytest.raises(ValueError):
        http.read_limited(Response(b"1234"), 3)
    short = Response(b"1")
    short.headers = {"Content-Length": "20"}
    with pytest.raises(ValueError):
        http.read_limited(short, 100)
    with pytest.raises(delisted_search.WaybackError):
        delisted_search._decode(gzip.compress(b" " * (4 * 1024 * 1024 + 1)))


def test_default_search_stays_on_apple_and_coalesces(monkeypatch):
    monkeypatch.delenv("APPRESTORE_EXTERNAL_SEARCH", raising=False)
    urls = []
    def empty(req, **kwargs):
        urls.append(req.full_url)
        return payload([])
    monkeypatch.setattr(http, "open_public", empty)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(catalog.search_app_catalogs, ["isolation-check"] * 2))
    assert 1 <= len(urls) <= 2
    assert all(url.startswith("https://itunes.apple.com/search?") for url in urls)


def test_frozen_no_path_fallback_or_legacy_helper(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "AppRestore"))
    monkeypatch.setattr(paths.shutil, "which", lambda name: pytest.fail("unmanaged PATH helper"))
    runner = Mock(return_value=subprocess.CompletedProcess([], 0, b"ipatool version 2.8.1\n"))
    monkeypatch.setattr(paths.subprocess, "run", runner)
    assert paths.resolve_tool("ipatool") is None
    runner.assert_not_called()
    tool = tmp_path / ("ipatool.exe" if sys.platform == "win32" else "ipatool")
    tool.write_bytes(b"fixture")
    assert paths.resolve_tool("ipatool") is None
    tool.write_bytes(b"replacement")
    runner.return_value.stdout = f"ipatool version {paths.IPATOOL_BUILD}\n".encode()
    assert paths.resolve_tool("ipatool") == str(tool.resolve())
    assert runner.call_args.args[0] == [str(tool.resolve()), "--version"]


@pytest.mark.parametrize("flags", [["--bundle-id", ""], ["--store-id", " "],
                                    ["--bundle-id", "com.example.a", "--select", "1"]])
def test_invalid_json_selection_stops_before_prompt_or_device(flags, monkeypatch):
    monkeypatch.setattr(cli, "_pick_device", lambda *a, **kw: pytest.fail("device queried"))
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("interactive prompt"))
    assert cli.main(["--json", "restore-missing", *flags]) == 1


def test_macos_standalone_python_needs_installer_marker(tmp_path, monkeypatch):
    from pathlib import Path

    venv = tmp_path / "Library/Application Support/AppRestore/venv"
    binary = venv / "bin/ipatool"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"fixture")
    marker = venv / ".apprestore-managed"
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "prefix", str(venv))
    monkeypatch.setattr(sys, "base_prefix", str(venv))
    monkeypatch.setattr(paths.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(paths, "_compatible_ipatool", lambda *args: True)
    assert paths.resolve_tool("ipatool") is None
    marker.write_bytes(b"AppRestore managed venv v1")
    assert paths.resolve_tool("ipatool") == str(binary)
    marker.write_bytes(b"unmanaged")
    assert paths.resolve_tool("ipatool") is None


def test_offer_error_states_are_distinct_and_never_leak_server_body(monkeypatch):
    from apprestore_core import license_gate

    get = Mock(side_effect=[
        http.RateLimited("secret"),
        OSError("secret"),
        Response(b'{"secret":1}'),
        payload([]),
        Response(b'{"price":1e-999}'),
    ])
    monkeypatch.setattr(http, "open_public", get)
    reasons = []
    for _ in range(5):
        with pytest.raises(license_gate.LicenseDenied) as exc:
            license_gate.lookup_offer(SID, ("us",))
        assert "secret" not in str(exc.value)
        reasons.append(str(exc.value))
    assert len(set(reasons)) == 4
    assert reasons[-1] == reasons[2]
