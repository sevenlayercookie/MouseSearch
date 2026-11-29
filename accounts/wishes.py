"""Wishes: books someone asked for that aren't on MyAnonaMouse yet.

A wish comes from a Hardcover search (or a typed title and author). MouseSearch
looks for it on MAM now and then (``check_due``); when a torrent shows up that
matches the title and an author, the wish turns into an ordinary book request
for that torrent, waiting for an administrator's approval like any other.

The MAM search and the app's notifications come from app.py through
``configure``, so this module never imports app.py.
"""
from __future__ import annotations

import asyncio
import logging
import re
import unicodedata
from datetime import timedelta
from typing import Any, Awaitable, Callable

from . import notifications, store
from .permissions import content_blocked

log = logging.getLogger("app")

CHECK_EVERY = timedelta(hours=6)  # how often each wish is looked for on MAM
CHECKS_PER_RUN = 10
PAUSE_BETWEEN_SEARCHES = 2.0  # seconds; be gentle with MAM
FORMATS = {"13": "Audiobook", "14": "E-book"}  # "" = either

_hooks: dict[str, Any] = {"search": None, "snapshot": None, "found": None}
_check_lock = asyncio.Lock()

SearchFn = Callable[[dict], Awaitable[list[dict]]]


def configure(*, search: SearchFn, snapshot: Callable[[dict], dict],
              found: Callable[[dict], Awaitable[None]] | None = None) -> None:
    """``search(params)`` runs a MAM search; ``snapshot(item)`` makes a trusted torrent from a result;
    ``found(request)`` tells people a wish is now a request."""
    _hooks.update(search=search, snapshot=snapshot, found=found)


# --------------------------------------------------------------------------- matching
_ARTICLES = re.compile(r"^(the|a|an)\s+")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode("ascii").lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9]+", " ", text).strip()
    return _ARTICLES.sub("", text)


def _main_title(title: str) -> str:
    """Without a subtitle or a bracketed series note: "Dune: Deluxe Edition (Dune #1)" -> "dune"."""
    title = re.split(r"\s*[:(\[]|\s+-\s+", str(title or ""), maxsplit=1)[0]
    return normalize(title)


def _surnames(authors: str) -> list[str]:
    names = [name.strip() for name in re.split(r",|&|\band\b|;", str(authors or "")) if name.strip()]
    surnames = []
    for name in names:
        parts = normalize(name).split()
        if parts:
            surnames.append(parts[-1])
    return surnames


def matches(wish: dict, item: dict) -> bool:
    """Whether MAM result ``item`` looks like the book ``wish`` asks for."""
    wanted = _main_title(wish.get("title"))
    if not wanted:
        return False
    found_title = normalize(item.get("title"))
    found_main = _main_title(item.get("title"))
    # The same title, ignoring subtitles and bracketed notes ("Dune" isn't "Dune Messiah").
    if not (found_main == wanted or found_title == normalize(wish.get("title"))):
        return False
    surnames = _surnames(wish.get("author"))
    if not surnames:
        return True
    found_authors = f" {normalize(item.get('author_info') or item.get('author'))} "
    return any(f" {surname} " in found_authors for surname in surnames)


def _seeders(item: dict) -> int:
    try:
        return int(item.get("seeders") or 0)
    except (TypeError, ValueError):
        return 0


def best_match(wish: dict, items: list[dict], owner: dict | None) -> dict | None:
    """The torrent to offer: the wanted format, freeleech first, then the best seeded."""
    wanted_format = str(wish.get("main_cat") or "")
    candidates = [
        item for item in items
        if matches(wish, item)
        and (not wanted_format or str(item.get("main_cat") or "") == wanted_format)
        and not (owner and content_blocked(owner, item))
    ]
    if not candidates:
        return None
    return max(candidates, key=lambda item: (bool(str(item.get("free") or "0") not in ("0", "", "False")),
                                             _seeders(item)))


def search_params(wish: dict) -> dict:
    params: dict[str, Any] = {
        "tor[text]": _main_title(wish.get("title")) or wish.get("title"),
        "tor[searchType]": "all",
        "tor[searchIn]": "torrents",
        "tor[srchIn][title]": "true",
        "tor[sortType]": "seedersDesc",
        "perpage": 25,
        "dlLink": "true",
    }
    if wish.get("main_cat") in FORMATS:
        params["tor[main_cat][]"] = [wish["main_cat"]]
    else:
        params["tor[main_cat][]"] = list(FORMATS)
    return params


# --------------------------------------------------------------------------- checking
async def check_wish(wish: dict) -> dict | None:
    """Look for one wish on MAM; returns the request it became, or ``None``."""
    search, snapshot = _hooks.get("search"), _hooks.get("snapshot")
    if search is None or snapshot is None:
        return None
    owner = store.get_user(wish["user_id"]) if wish.get("user_id") else None
    if wish.get("user_id") and (owner is None or not owner.get("enabled")):
        store.mark_wish_checked(wish["id"])
        return None
    try:
        items = await search(search_params(wish))
    except Exception as exc:
        log.warning(f"[WISHES] Couldn't search MAM for '{wish.get('title')}': {exc}")
        return None
    store.mark_wish_checked(wish["id"])
    match = best_match(wish, items or [], owner)
    if match is None:
        return None
    torrent = snapshot(match)
    if not torrent.get("id", "").isdigit():
        return None
    if owner and store.find_open_request(owner["id"], torrent["id"]):
        # They already asked for that torrent: the wish is answered.
        store.update_request(wish["id"], expected_status="pending", status="resolved",
                             decided_by="MouseSearch", decided_at=store.utc_now_iso(),
                             decision_note="It's on MyAnonaMouse now and already requested.")
        return None
    fulfilled = store.fulfil_wish(wish["id"], {**torrent, "payload": torrent})
    if fulfilled is None:
        return None
    log.info(f"[WISHES] '{wish.get('title')}' ({wish.get('username')}) is on MAM now: torrent {torrent['id']}")
    found = _hooks.get("found")
    if found is not None:
        try:
            await found(fulfilled)
        except Exception as exc:  # pragma: no cover - notifications must not break checking
            log.warning(f"[WISHES] Couldn't announce '{wish.get('title')}': {exc}")
    return fulfilled


async def check_due(*, limit: int = CHECKS_PER_RUN) -> int:
    """Look for wishes not checked recently. Returns how many became requests."""
    if _check_lock.locked():
        return 0
    async with _check_lock:
        due = store.wishes_to_check(checked_before=store.utc_now() - CHECK_EVERY, limit=limit)
        fulfilled = 0
        for index, wish in enumerate(due):
            if index:
                await asyncio.sleep(PAUSE_BETWEEN_SEARCHES)
            if await check_wish(wish):
                fulfilled += 1
        return fulfilled


async def tell_found(item: dict, *, broadcast) -> None:
    """Default announcement: the requester and administrators hear the book is on MAM now."""
    title = item.get("title") or "A book"
    if item.get("user_id"):
        await broadcast({"event": "book-request", "action": "found", "request_id": item["id"]},
                        user_ids={item["user_id"]})
        await broadcast({"event": "toast", "type": "success",
                         "message": f"'{title}' is on MyAnonaMouse now; your request is waiting for approval."},
                        user_ids={item["user_id"]})
        await notifications.notify_user(item["user_id"], "requests", title="Your book is on MyAnonaMouse",
                                        message=f"'{title}' is on MyAnonaMouse now; your request is waiting for approval.",
                                        data={"request_id": item["id"], "torrent_id": item.get("torrent_id")})
    await broadcast({"event": "book-request", "action": "found", "request_id": item["id"]}, admins=True)
    await broadcast({"event": "toast", "type": "info",
                     "message": f"'{title}', which {item.get('username')} asked for, is on MyAnonaMouse now."}, admins=True)
    await notifications.notify_admins("new_requests", title="Requested book is on MyAnonaMouse",
                                      message=f"'{title}', which {item.get('username')} asked for, is on MyAnonaMouse now "
                                              "and waiting for approval.",
                                      data={"request_id": item["id"], "torrent_id": item.get("torrent_id")})
