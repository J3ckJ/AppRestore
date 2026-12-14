"""Session-local availability hints for read-only downloads.

A prior price never authorizes a new acquisition. A known paid listing or
a delisted status may only block acquisition. All state expires on sign-out.
"""
from __future__ import annotations

import math
import threading
from collections.abc import Mapping

#: region_probe statuses (``RegionStatus.value``) that allow the attempt.
ATTEMPT_STATUSES = frozenset({"delisted", "not_in_region"})

_lock = threading.RLock()
_flags: dict[str, str] = {}
_paid_seen: set[str] = set()
_max_price: dict[str, float] = {}
_attempted: set[str] = set()
_account = ""


def status_value(status: object) -> str:
    raw = getattr(status, "value", status)
    return str(raw or "").strip().lower()


def is_attempt_status(status: object) -> bool:
    return status_value(status) in ATTEMPT_STATUSES


def record_region_probe(statuses: Mapping[str, object]) -> None:
    """region_probe answers (store id → RegionStatus). Other statuses clear the flag."""

    with _lock:
        for sid, status in statuses.items():
            key = str(sid)
            if is_attempt_status(status):
                _flags[key] = status_value(status)
            else:
                _flags.pop(key, None)


def flag_for(store_id: str) -> str:
    with _lock:
        return _flags.get(str(store_id), "")


def _finite(price: object) -> float | None:
    if isinstance(price, bool):
        return None
    try:
        value = float(price)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value


def record_prices(prices: Mapping[str, object]) -> None:
    """Every price any lookup showed (account storefront, or region_probe's
    ``RegionResult.known_price`` from the reference storefronts). The MAX is kept."""

    with _lock:
        for sid, price in prices.items():
            value = _finite(price)
            if value is None or value == 0:
                continue
            key = str(sid)
            _max_price[key] = max(value, _max_price.get(key, value))
            if value > 0:
                _paid_seen.add(key)


def max_known_price(store_id: str, account_price: object = None) -> float | None:
    """A read-only price hint. Never use a cached zero to authorize acquisition."""

    known = [p for p in (_finite(account_price), _max_price_of(store_id)) if p is not None]
    return max(known) if known else None


def _max_price_of(store_id: str) -> float | None:
    with _lock:
        return _max_price.get(str(store_id))


def paid_seen(store_id: str) -> bool:
    with _lock:
        return str(store_id) in _paid_seen


def mark_attempted(store_ids: object) -> None:
    with _lock:
        _attempted.update(str(s) for s in store_ids)  # type: ignore[union-attr]


def attempted(store_id: str) -> bool:
    with _lock:
        return str(store_id) in _attempted


def reset_session() -> None:
    """Drop availability and price hints at the end of an account session."""

    with _lock:
        _flags.clear()
        _paid_seen.clear()
        _max_price.clear()
        _attempted.clear()


def on_account(account: str | None) -> None:
    """Called with the signed-in Apple ID (or None): a switch resets the session."""

    global _account
    key = str(account or "").strip().casefold()
    with _lock:
        if key != _account:
            reset_session()
            _account = key


def forget_all() -> None:
    global _account
    with _lock:
        reset_session()
        _account = ""


def may_offer(store_id: str, status: object, price: object = None) -> bool:
    """Offer to try a read-only download when ownership history may be incomplete."""
    return (price is None and is_attempt_status(status)
            and not paid_seen(store_id) and not attempted(store_id))
