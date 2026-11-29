"""Seeding watch: MouseSearch's own downloads that stop before MyAnonaMouse's seeding rule is met.

Every MAM download must seed for 72 hours within 30 days of finishing, or it's a
hit & run. MAM's snatch summary only gives counts, but MouseSearch knows which
torrents it added (the download history) and can ask the torrent client how each
is doing: paused, errored or removed before 72 hours of seeding means trouble.

The torrent client comes from app.py through ``check``'s arguments, so this module
never imports app.py.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Awaitable, Callable

from . import store

log = logging.getLogger("app")

SEED_SECONDS_REQUIRED = 72 * 3600
WINDOW_DAYS = 30
CHECK_EVERY = timedelta(minutes=30)  # how often app.py runs ``check``
MISSING = "missing"

_STOPPED_WORDS = ("paused", "stopped", "error", "missingfiles")


def is_stopped(state: str) -> bool:
    """Whether a client state means the torrent isn't seeding or downloading."""
    state = str(state or "").strip().lower()
    return state == MISSING or any(word in state for word in _STOPPED_WORDS)


def state_text(state: str) -> str:
    state = str(state or "").strip().lower()
    if state == MISSING:
        return "removed from the torrent client"
    if "error" in state or "missingfiles" in state:
        return "errored in the torrent client"
    return "paused in the torrent client"


async def check(get_info: Callable[[list[str]], Awaitable[dict]],
                client_connected: Callable[[], Awaitable[bool]]) -> list[dict] | None:
    """Ask the client about every download still short of 72 hours; returns the ones at risk.

    ``get_info(hashes)`` is the client's ``get_torrent_info_batch``. ``None`` means the
    client couldn't be asked, and nothing was changed.
    """
    watched = store.downloads_to_watch(store.utc_now() - timedelta(days=WINDOW_DAYS))
    if not watched:
        return []
    hashes = [item["torrent_hash"] for item in watched]
    try:
        response = await get_info(hashes)
    except Exception as exc:
        log.warning(f"[SEEDING] Couldn't ask the torrent client about recent downloads: {exc}")
        return None
    if not isinstance(response, dict) or response.get("error"):
        log.warning(f"[SEEDING] The torrent client didn't answer: {(response or {}).get('error')}")
        return None
    torrents = response.get("torrents") or {}
    # Nothing found at all could be a client that failed quietly: only believe it if it's connected.
    if not torrents and not await client_connected():
        return None
    for item in watched:
        info = torrents.get(item["torrent_hash"])
        if info is None:
            store.update_download_seeding(item["torrent_hash"], state=MISSING)
            continue
        seconds = info.get("seeding_seconds")
        if seconds is None:
            seconds = _estimated_seconds(item, info.get("state"))
        satisfied = seconds is not None and seconds >= SEED_SECONDS_REQUIRED
        store.update_download_seeding(item["torrent_hash"], state=info.get("state") or "unknown",
                                      seeded_seconds=seconds, satisfied=satisfied)
    return risks()


def is_seeding(state: str) -> bool:
    state = str(state or "").strip().lower()
    return not is_stopped(state) and (state in ("uploading", "seeding") or state.endswith("up")) \
        and not state.startswith(("queued", "checking"))


def _estimated_seconds(item: dict, state: str) -> int | None:
    """For clients that don't report seeding time (rTorrent): add the time since the last check
    when it was seeding then and now, at most two check intervals."""
    previous = item.get("seeded_seconds")
    last = store.parse_iso(item.get("client_checked_at"))
    if not is_seeding(state):
        return previous
    if last is None or not is_seeding(item.get("client_state")):
        return previous if previous is not None else 0
    elapsed = (store.utc_now() - last).total_seconds()
    return int((previous or 0) + max(0, min(elapsed, 2 * CHECK_EVERY.total_seconds())))


def risks() -> list[dict]:
    """Downloads from the last 30 days that stopped before seeding 72 hours, from the last check."""
    now = store.utc_now()
    found = []
    for item in store.downloads_to_watch(now - timedelta(days=WINDOW_DAYS)):
        if not item.get("client_checked_at") or not is_stopped(item.get("client_state")):
            continue
        created = store.parse_iso(item.get("created_at"))
        deadline = created + timedelta(days=WINDOW_DAYS) if created else None
        seconds = item.get("seeded_seconds")
        found.append({
            "download_id": item["id"],
            "torrent_id": item.get("torrent_id") or "",
            "title": item.get("title") or "",
            "username": item.get("username") or "",
            "state": item.get("client_state"),
            "state_text": state_text(item.get("client_state")),
            "seeded_hours": round(seconds / 3600, 1) if seconds is not None else None,
            "needed_hours": round(max(0, SEED_SECONDS_REQUIRED - (seconds or 0)) / 3600, 1),
            "deadline": deadline.isoformat() if deadline else None,
            "checked_at": item.get("client_checked_at"),
        })
    return found
