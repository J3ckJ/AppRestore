"""Append-only license outcomes and corrections.

Each acquisition reserves a slot before the external call. The guard recovers
unfinished reservations on the next lock acquisition. A later download error
adds a status amendment to the original record, never a second purchase.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import license_guard
from .license_guard import Verdict, check_can_acquire, read_counts

__all__ = [
    "ACQUIRED",
    "ACQUIRED_DOWNLOAD_FAILED",
    "PURCHASE_UNCERTAIN",
    "PurchaseRefused",
    "Verdict",
    "acquire_and_record",
    "check_can_acquire",
    "read_counts",
    "record",
    "update_status",
]

ACQUIRED = "acquired"
ACQUIRED_DOWNLOAD_FAILED = "acquired_download_failed"
# purchase answered with a network error/timeout: Apple may have recorded it.
PURCHASE_UNCERTAIN = "purchase_uncertain"

_LOCK = threading.RLock()


def record(
    track_id: str,
    *,
    bundle_id: str = "",
    storefront: str = "",
    price: float | None = None,
    mode: str | None = "gui",
    status: str = ACQUIRED,
    journal_path: Path,
) -> dict[str, Any]:
    """``license_guard.record_acquire`` under the same lock as ``update_status``."""

    with _LOCK:
        entry = license_guard.record_acquire(
            track_id,
            bundle_id=bundle_id,
            storefront=storefront,
            price=price,
            mode=mode,
            status=status,
            journal_path=journal_path,
        )
    return entry


def update_status(
    target_id: str,
    status: str,
    *,
    track_id: str = "",
    reason: str = "",
    journal_path: Path,
) -> dict[str, Any] | None:
    """Append ``amends: <target_id>`` with the chain's new ``status``.

    ``target_id`` is the ``id`` of the line ``acquire_and_record`` returned.
    Delegates to Макс's ``license_guard.record_amend`` (same ``journal_lock``):
    earlier lines stay byte-for-byte unchanged, the file only grows. Returns
    the appended line, or ``None`` (nothing written) when ``target_id`` is
    empty or not in the journal.
    """

    if not target_id:
        return None
    path = Path(journal_path)
    with _LOCK:
        entry = license_guard.record_amend(target_id, status, reason, track_id=track_id, journal_path=path)
    return entry


class PurchaseRefused(Exception):
    """The purchase callback's signal: Apple (or ipatool before sending
    anything) clearly said no, so no transaction happened and nothing is
    journaled. Any other exception, a timeout included, is ``purchase_uncertain``.
    """


def acquire_and_record(
    track_id: str,
    price: float | None,
    purchase: Callable[[], object],
    *,
    bundle_id: str = "",
    storefront: str = "",
    mode: str | None = "gui",
    journal_path: Path,
    preflight: Callable[[], object] | None = None,
    **guard_extra: Any,
) -> tuple[Verdict, dict[str, Any] | None]:
    """Limit check → ``purchase()`` → journal line, as one locked step.

    Runs Макс's ``license_guard.acquire_and_record``, which holds
    ``<journal>.lock`` (flock / msvcrt) across all three. Returns
    ``(verdict, entry)``; ``entry is None`` means the limit/price said no and
    ``purchase`` was not called.

    Finalize the pending record before propagating the error to the caller.
    Only an explicit refusal or an already-owned result releases the slot.
    Transport errors and interrupted requests count as uncertain.
    """

    caught: list[BaseException] = []

    def callback() -> str:
        try:
            purchase()
        except PurchaseRefused as exc:
            caught.append(exc)
            return "refused"
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            caught.append(exc)
            return PURCHASE_UNCERTAIN
        return ACQUIRED

    result = license_guard.acquire_and_record(
        track_id,
        price,
        purchase=callback,
        preflight=preflight,  # Макс: checked before the journal lock (PREFLIGHT_BLOCKED)
        journal_path=journal_path,
        bundle_id=bundle_id,
        storefront=storefront,
        mode=mode,
        **guard_extra,
    )
    if caught:
        raise caught[0]
    verdict = Verdict(result.allowed, result.reason, result.used_today, result.used_total)
    if getattr(result, "code", None) == license_guard.PREFLIGHT_BLOCKED:
        raise PreflightBlocked(result.reason)
    if not result.allowed:
        return verdict, None
    if not result.recorded:  # pragma: no cover - callback only says refused via exception
        raise PurchaseRefused(result.reason)
    return verdict, result.entry


class PreflightBlocked(Exception):
    """license_guard said PREFLIGHT_BLOCKED: no lock, no purchase, no journal line."""
