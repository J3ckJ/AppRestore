"""The App Store may still serve an owned copy when a public listing has disappeared."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from apprestore_core import delisted_attempt  # noqa: E402
from apprestore_core.license_gate import LicenseDenied, run_with_free_license  # noqa: E402
from apprestore_core.region_probe import RegionStatus  # noqa: E402
from apprestore_gui.ui4b import home, licenses, region, selection  # noqa: E402
from apprestore_gui.ui4b.catalog import (  # noqa: E402
    ACTION_STORE,
    GROUP_REGION,
    GROUP_REMOVED,
    RestoreItem,
)
from tests.test_license_gate import STORE, Download, Lookup, Tools  # noqa: E402


class PTools(Tools):
    """Patched ipatool: preflight says «ok» (None). §1.14 requires a preflight."""

    def license_preflight(self):
        return None


CONSENT_LINE = "Если приложение окажется платным, Apple откажет в выдаче. Отказ лимит не тратит"


@pytest.fixture(autouse=True)
def _clean():
    delisted_attempt.forget_all()
    yield
    delisted_attempt.forget_all()


def item(sid: str, group: str = GROUP_REMOVED) -> RestoreItem:
    return RestoreItem(key=f"store:{sid}", name=f"App {sid}", group=group, action=ACTION_STORE, store_id=sid)


def flagged(status=RegionStatus.DELISTED, sid: str = STORE) -> None:
    delisted_attempt.record_region_probe({sid: status})


# -- switch ---------------------------------------------------------------------------

def test_only_region_probe_sets_the_flag() -> None:
    out = region.apply_statuses([item("1"), item("2"), item("3"), item("4")],
                                {"1": RegionStatus.DELISTED, "2": RegionStatus.NOT_IN_REGION,
                                 "3": RegionStatus.UNKNOWN, "4": RegionStatus.AVAILABLE})
    assert [(i.group, i.store_status, i.attemptable) for i in out] == [
        (GROUP_REMOVED, "delisted", True), (GROUP_REGION, "not_in_region", True),
        (GROUP_REMOVED, "", False), (GROUP_REMOVED, "", False)]
    assert not item("9").attemptable  # builtin list / a GUI guess never sets it


def test_plan_keeps_delisted_rows_read_only() -> None:
    items = region.apply_statuses([item("1"), item("2"), item("3"), item("4"), item("5")],
                                  {"1": RegionStatus.DELISTED, "2": RegionStatus.NOT_IN_REGION,
                                   "4": RegionStatus.DELISTED})
    plan = licenses.plan_licenses(items, owned=set(), prices={"4": 2.99, "5": 0.0})
    assert [i.store_id for i in plan.need] == ["5"]
    assert [i.store_id for i in plan.paid] == []
    assert [i.store_id for i in plan.rest] == ["1", "2", "3", "4"]
    assert licenses.plan_licenses(items[:1], owned={"1"}, prices={}).k == 0  # on the account


def test_picker_region_row_is_counted_as_a_download_candidate() -> None:
    items = region.apply_statuses([item("1"), item("2"), item("3")], {"3": RegionStatus.NOT_IN_REGION})
    sel = selection.Selection(items)
    if "store:3" in {i.key for i in sel.selected_items()}:
        sel.toggle("store:3")
    assert sel.toggle("store:3") and "3" in {i.store_id for i in sel.selected_items()}
    assert {r["key"]: r for r in sel.rail_rows()}[GROUP_REGION]["sub"] == "выбрано 1"
    v = home.home_view(home.HomeInput(connected=True, signed_in=True, items=items))
    assert v["state"] == "region" and v["cta"] == "Выбрать и вернуть"
    assert v["number"] == 3  # no public card does not prove a download is unavailable
    assert "Apple не отдаёт" not in v["lead"]


def test_catalog_label_never_blocks_paid_purchase_or_local_ipa() -> None:
    from dataclasses import replace

    from apprestore_gui.ui4b.catalog import ACTION_IPA

    app = region.apply_statuses([item(STORE)], {STORE: RegionStatus.NOT_IN_REGION})[0]
    delisted_attempt.record_prices({STORE: 6.99})
    assert not app.attemptable  # cannot request a new paid license
    assert app.selectable  # existing license must still get a read-only download
    assert licenses.plan_licenses([app], owned={STORE}, prices={STORE: 6.99}).rest == (app,)
    assert replace(app, action=ACTION_IPA, ipa_path="saved.ipa").selectable
    delisted_attempt.mark_attempted([STORE])
    assert app.selectable  # a previous acquisition attempt is not a license verdict


def test_gate_without_flag_still_refuses_unknown_price(tmp_path) -> None:
    tools = Tools()
    with pytest.raises(LicenseDenied, match="не показывает его цену") as denied:
        run_with_free_license(STORE, Download(tools), tools=tools, acquire=True, lookup=Lookup(found=False), journal=tmp_path / "j")
    assert "Страна аккаунта: US" in str(denied.value)
    assert tools.purchases == [] and not (tmp_path / "j").exists()
    flagged(RegionStatus.UNKNOWN)
    with pytest.raises(LicenseDenied):
        run_with_free_license(STORE, Download(tools), tools=tools, acquire=True, lookup=Lookup(found=False), journal=tmp_path / "j")
    assert tools.purchases == []



@pytest.mark.parametrize("status", [RegionStatus.DELISTED, RegionStatus.NOT_IN_REGION])
@pytest.mark.parametrize("price", [None, 0, -1, 1, "0"])
def test_unavailable_listing_is_read_only(tmp_path, status, price):
    flagged(status)
    tools = PTools()
    with pytest.raises(LicenseDenied):
        run_with_free_license(STORE, Download(tools), tools=tools, acquire=True, lookup=Lookup(price), journal=tmp_path / "j")
    assert tools.purchases == [] and not (tmp_path / "j").exists()
    assert run_with_free_license(STORE, Download(tools, owned=True), tools=tools, acquire=True, lookup=Lookup(price)) == "installed"


@pytest.mark.parametrize("switch", [False, True])
def test_stale_zero_never_authorizes_a_purchase(tmp_path, switch):
    delisted_attempt.on_account("a@example.invalid")
    delisted_attempt.record_prices({STORE: 0})
    if switch:
        delisted_attempt.on_account("b@example.invalid")
    tools = PTools()
    with pytest.raises(LicenseDenied):
        run_with_free_license(STORE, Download(tools), tools=tools, acquire=True, lookup=Lookup(found=False), journal=tmp_path / "j")
    assert not tools.purchases


def test_switch_discards_previous_store_hints():
    delisted_attempt.on_account("a@example.invalid")
    flagged()
    delisted_attempt.record_prices({STORE: 1.0})
    delisted_attempt.on_account("b@example.invalid")
    assert not delisted_attempt.flag_for(STORE)
    assert not delisted_attempt.paid_seen(STORE)


def test_any_paid_lookup_blocks_offer() -> None:
    it = region.apply_statuses([item("1"), item("2")], {"1": RegionStatus.DELISTED, "2": RegionStatus.DELISTED})
    delisted_attempt.record_prices({"1": 0.99, "2": None})
    assert not it[0].attemptable and it[1].attemptable
    assert licenses.plan_licenses(it, owned=set(), prices={}).k == 0


def test_consent_line_only_when_k_has_flagged_apps() -> None:
    fl = region.apply_statuses([item("1")], {"1": RegionStatus.DELISTED})
    v = licenses.consent_view(licenses.plan_licenses(fl + [item("2")], set(), {"2": 0.0}), (0, 0))
    assert v["attempt"] == ""
    assert "бесплатн" not in (v["lead"] + v["attempt"]).casefold()
    v = licenses.consent_view(licenses.plan_licenses([item("2")], set(), {"2": 0.0}), (0, 0))
    assert v["attempt"] == ""


# -- region_probe known reference price (Макс §1.14 п.2) ------------------------------

def _detailed(status, known):
    from apprestore_core.region_probe import RegionResult

    return RegionResult(status=status, known_price=known,
                        known_prices={} if known is None else {"US": known})


def test_reference_price_above_zero_means_no_attempt(tmp_path) -> None:
    fake = lambda ids, country: {int(STORE): _detailed(RegionStatus.NOT_IN_REGION, 0.99)}  # noqa: E731
    statuses = region.classify(fake, [STORE], "RU", online=True)
    assert statuses == {STORE: RegionStatus.NOT_IN_REGION}
    it = region.apply_statuses([item(STORE)], statuses)[0]
    assert it.store_status == "not_in_region" and not it.attemptable  # no «Поставить»
    assert delisted_attempt.max_known_price(STORE, None) == 0.99
    assert delisted_attempt.max_known_price(STORE, 0.0) == 0.99  # MAX of all known
    delisted_attempt.record_region_probe(statuses)
    tools = PTools()
    with pytest.raises(LicenseDenied, match="платное"):  # guard gets max price, refuses
        run_with_free_license(STORE, Download(tools), tools=tools, acquire=True, lookup=Lookup(found=False),
                              journal=tmp_path / "j")
    assert tools.purchases == [] and not (tmp_path / "j").exists()


def test_unknown_everywhere_keeps_the_attempt_and_garbage_prices_ignored() -> None:
    fake = lambda ids, country: {int(STORE): _detailed(RegionStatus.DELISTED, None)}  # noqa: E731
    statuses = region.classify(fake, [STORE], "RU", online=True)
    assert region.apply_statuses([item(STORE)], statuses)[0].attemptable
    delisted_attempt.record_prices({STORE: float("nan"), "x": True, "y": -1, "z": "abc"})
    assert delisted_attempt.max_known_price(STORE) is None
    assert region.apply_statuses([item(STORE)], statuses)[0].attemptable


def test_classifier_uses_detailed_api() -> None:
    from apprestore_core import region_probe

    assert region.load_classifier() is region_probe.classify_region_detailed
