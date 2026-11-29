"""Seeding watch: unsatisfied torrents that aren't seeding, before MyAnonaMouse counts them as hit & runs.

Every MAM download must seed for 72 hours within 30 days of finishing, or it's a hit &
run. MAM lists the account's unsatisfied torrents with its own seeding time for each
(``loadUserDetailsTorrents.php?type=unsat``); app.py fetches that list with the
account-health summary and hands it to ``set_unsatisfied``. The torrent client then only
says what it's doing with each one (seeding, paused, removed), through ``check``'s
arguments, so this module never imports app.py.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable

from . import store

log = logging.getLogger("app")

SEED_SECONDS_REQUIRED = 72 * 3600
WINDOW_DAYS = 30
CHECK_EVERY = timedelta(minutes=30)  # how often app.py runs ``check``
# Not in MouseSearch's torrent client: seeding somewhere else if MAM heard from a client this recently.
MAM_ACTIVE_WITHIN = timedelta(hours=3)
MISSING = "missing"

_STOPPED_WORDS = ("paused", "stopped", "error", "missingfiles")

# MAM's unsatisfied list (``rows`` is None until it has been read) and the client's state for each hash.
_unsat_state: dict = {"checked_at": None, "rows": None}
_client_state: dict = {"checked_at": None, "states": {}}


def is_stopped(state: str) -> bool:
    """Whether a client state means the torrent isn't seeding or downloading."""
    state = str(state or "").strip().lower()
    return state == MISSING or any(word in state for word in _STOPPED_WORDS)


def _int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _iso(epoch) -> str | None:
    seconds = _int(epoch)
    return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat() if seconds > 0 else None


def normalize_unsat_row(row: dict) -> dict | None:
    """One row of MAM's unsatisfied list, keeping what the watch needs (never the ``dl`` token)."""
    if not isinstance(row, dict) or not row.get("id"):
        return None
    finished = str(row.get("finished") or "").lower() == "yes" or _int(row.get("complete_unix")) > 0
    try:
        percent = float(row.get("percentDone") if row.get("percentDone") is not None else (100 if finished else 0))
    except (TypeError, ValueError):
        percent = 100.0 if finished else 0.0
    return {
        "torrent_id": str(row["id"]),
        "title": str(row.get("title") or ""),
        "hash": str(row.get("hash") or "").strip().lower(),
        "size": str(row.get("size") or ""),
        "seeded_seconds": max(0, _int(row.get("seedtime"))),
        "finished": finished,
        "percent_done": round(percent, 1),
        "started_at": _iso(row.get("start_unix")),
        "completed_at": _iso(row.get("complete_unix")),
        "last_action_at": _iso(row.get("last_action_unix")),
        "free": str(row.get("free") or "").lower() == "yes" or str(row.get("personalFree") or "").lower() == "yes",
        "vip": str(row.get("vip") or "").lower() == "yes",
    }


def set_unsatisfied(rows: list[dict] | None) -> None:
    """MAM's unsatisfied list, as app.py just read it (``None``: it couldn't be read)."""
    if rows is None:
        return
    normalized = [item for item in (normalize_unsat_row(row) for row in rows) if item]
    _unsat_state.update(checked_at=store.utc_now_iso(), rows=normalized)


def unsatisfied_loaded() -> bool:
    return _unsat_state["rows"] is not None


def needs_client_check() -> bool:
    """MAM's list is newer than the client's last answer about it."""
    if not unsatisfied_loaded():
        return False
    checked = store.parse_iso(_client_state["checked_at"])
    listed = store.parse_iso(_unsat_state["checked_at"])
    return checked is None or (listed is not None and checked < listed)


async def check(get_info: Callable[[list[str]], Awaitable[dict]],
                client_connected: Callable[[], Awaitable[bool]]) -> list[dict] | None:
    """Ask the client what it's doing with each unsatisfied torrent; returns the ones at risk.

    ``get_info(hashes)`` is the client's ``get_torrent_info_batch``. ``None`` means the
    client couldn't be asked, and the last answer stays.
    """
    rows = _unsat_state["rows"]
    if rows is None:
        return None
    hashes = [row["hash"] for row in rows if row["hash"]]
    if not hashes:
        _client_state.update(checked_at=store.utc_now_iso(), states={})
        return risks()
    try:
        response = await get_info(hashes)
    except Exception as exc:
        log.warning(f"[SEEDING] Couldn't ask the torrent client about unsatisfied torrents: {exc}")
        return None
    if not isinstance(response, dict) or response.get("error"):
        log.warning(f"[SEEDING] The torrent client didn't answer: {(response or {}).get('error')}")
        return None
    torrents = {str(key).lower(): value for key, value in (response.get("torrents") or {}).items()}
    # Nothing found at all could be a client that failed quietly: only believe it if it's connected.
    if not torrents and not await client_connected():
        return None
    states = {h: str((torrents[h] or {}).get("state") or "unknown") if h in torrents else MISSING for h in hashes}
    _client_state.update(checked_at=store.utc_now_iso(), states=states)
    return risks()


def _status(row: dict, client_state: str | None, mam_active: bool) -> tuple[str, str]:
    """(status, words) for one unsatisfied torrent, from the client when it knows it."""
    state = str(client_state or "").strip().lower()
    if state == MISSING:
        if mam_active:
            return "elsewhere", ("seeding" if row["finished"] else "downloading") + " in another torrent client"
        return "removed", "not in MouseSearch's torrent client"
    if state and state != "unknown":
        if "error" in state or "missingfiles" in state:
            return "errored", "errored in the torrent client"
        if is_stopped(state):
            return "paused", "paused in the torrent client"
        if state.startswith(("queued", "checking")):
            return "queued", "queued in the torrent client"
        return ("seeding", "seeding") if row["finished"] else ("downloading", "downloading")
    # The client hasn't said: go by when MAM last heard from a client.
    if mam_active:
        return ("seeding", "seeding") if row["finished"] else ("downloading", "downloading")
    return "inactive", "MyAnonaMouse hasn't heard from a client lately"


def unsatisfied() -> list[dict]:
    """MAM's unsatisfied torrents with seeding time, deadline, client status and who downloaded each.

    ``risk`` is "not_seeding" for a finished torrent that isn't seeding (a hit & run once
    its deadline passes), "stalled" for an unfinished one that isn't downloading (it holds
    an unsatisfied slot), or None.
    """
    rows = _unsat_state["rows"] or []
    if not rows:
        return []
    now = store.utc_now()
    owners = store.download_owners([row["torrent_id"] for row in rows])
    dismissed = store.dismissed_seeding_hashes()
    states = _client_state["states"]
    items = []
    for row in rows:
        last = store.parse_iso(row["last_action_at"])
        mam_active = last is not None and now - last <= MAM_ACTIVE_WITHIN
        status, words = _status(row, states.get(row["hash"]), mam_active)
        completed = store.parse_iso(row["completed_at"])
        deadline = completed + timedelta(days=WINDOW_DAYS) if completed else None
        moving = status in ("seeding", "downloading", "queued", "elsewhere")
        risk = None if moving else ("not_seeding" if row["finished"] else "stalled")
        seconds = row["seeded_seconds"]
        items.append({
            **row,
            "seeded_hours": round(seconds / 3600, 1),
            "needed_hours": round(max(0, SEED_SECONDS_REQUIRED - seconds) / 3600, 1),
            "deadline": deadline.isoformat() if deadline else None,
            "status": status,
            "status_text": words,
            "risk": risk,
            "dismissed": row["hash"] in dismissed,
            "username": owners.get(row["torrent_id"], ""),
        })
    order = {"not_seeding": 0, "stalled": 1, None: 2}
    items.sort(key=lambda item: (item["dismissed"], order[item["risk"]], item["deadline"] or "9999", item["title"].lower()))
    return items


def risks() -> list[dict]:
    """Unsatisfied torrents that aren't seeding or downloading, unless an administrator dismissed them."""
    return [item for item in unsatisfied() if item["risk"] and not item["dismissed"]]


def client_checked_at() -> str | None:
    return _client_state["checked_at"]


def unsatisfied_checked_at() -> str | None:
    return _unsat_state["checked_at"]


# --------------------------------------------------------------------------- tracker messages
# What MyAnonaMouse's tracker told the torrent client ("Unauthorized Client" after a client
# update, an unregistered torrent...), from MouseSearch's most recent downloads.
TRACKER_SAMPLE = 20
_tracker_state: dict = {"checked_at": None, "messages": []}


async def check_trackers(get_messages: Callable[[list[str]], Awaitable[dict | None]]) -> list[dict] | None:
    """Ask the client for tracker problems on recent downloads; ``None`` if it couldn't say."""
    recent = store.recent_download_hashes(TRACKER_SAMPLE)
    if not recent:
        _tracker_state.update(checked_at=store.utc_now_iso(), messages=[])
        return []
    try:
        found = await get_messages([item["torrent_hash"] for item in recent])
    except Exception as exc:
        log.warning(f"[SEEDING] Couldn't read tracker messages: {exc}")
        return None
    if found is None:
        return None
    titles = {item["torrent_hash"]: item.get("title") or item.get("torrent_id") or "" for item in recent}
    grouped: dict[str, dict] = {}
    for hash_val, message in found.items():
        entry = grouped.setdefault(message, {"message": message, "count": 0, "titles": []})
        entry["count"] += 1
        if len(entry["titles"]) < 3 and titles.get(hash_val):
            entry["titles"].append(titles[hash_val])
    messages = sorted(grouped.values(), key=lambda entry: -entry["count"])
    _tracker_state.update(checked_at=store.utc_now_iso(), messages=messages)
    return messages


def tracker_messages() -> list[dict]:
    return list(_tracker_state["messages"])


def local_alerts() -> list[dict]:
    """Account-health alerts: unsatisfied torrents that aren't seeding or downloading, and tracker problems."""
    alerts = []
    found = risks()
    stopped = [item for item in found if item["risk"] == "not_seeding"]
    stalled = [item for item in found if item["risk"] == "stalled"]
    if stopped:
        alerts.append({
            "key": "seeding_risks", "tone": "danger",
            "text": (f"{len(stopped)} unsatisfied torrent{'s aren' if len(stopped) != 1 else ' isn'}'t seeding. "
                     "Seed each for 72 hours within 30 days of finishing, or MyAnonaMouse counts it as a hit & run."),
        })
    if stalled:
        alerts.append({
            "key": "stalled_unsat", "tone": "warning",
            "text": (f"{len(stalled)} unfinished download{'s aren' if len(stalled) != 1 else ' isn'}'t downloading "
                     f"and {'are' if len(stalled) != 1 else 'is'} holding {'unsatisfied slots' if len(stalled) != 1 else 'an unsatisfied slot'}."),
        })
    for entry in tracker_messages():
        count = entry["count"]
        alerts.append({
            "key": f"tracker:{entry['message'].strip().lower()[:120]}", "tone": "warning",
            "text": (f"The tracker told your torrent client \u201c{entry['message']}\u201d for {count} recent "
                     f"download{'s' if count != 1 else ''}" + (f" ({', '.join(entry['titles'])})" if entry["titles"] else "")
                     + "."),
        })
    return alerts
