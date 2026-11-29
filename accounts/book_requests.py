"""Book requests: users ask, an administrator approves (downloads) or rejects.

Mounted at ``/api/requests``. Torrent details always come from MouseSearch's
own view of MyAnonaMouse (``lookup_torrent``), never from what the browser
sent, so a request cannot smuggle in a different download link or fake
freeleech flags. Approving reuses the normal download path.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any, Awaitable, Callable

from quart import Blueprint, current_app, jsonify, request

from . import core, limits, notifications, store, wishes
from .permissions import CAP_ADMIN, content_blocked, has_capability

book_requests_bp = Blueprint("book_requests", __name__, url_prefix="/api/requests")

LookupFn = Callable[[str], Awaitable[dict | None]]
DownloadFn = Callable[..., Awaitable[tuple[dict, int]]]
NotifyFn = Callable[..., Awaitable[None]]

_hooks: dict[str, Any] = {"lookup": None, "download": None, "notify": None, "announce": None, "hardcover_search": None}
_approval_locks: dict[int, asyncio.Lock] = {}


def configure(*, lookup_torrent: LookupFn, download: DownloadFn, notify: NotifyFn, announce: NotifyFn | None = None,
              hardcover_search: Callable[[str, dict], Awaitable[list[dict] | None]] | None = None) -> None:
    """``announce(event, item)`` tells the outside world (e.g. a webhook) about new requests.

    ``hardcover_search(query, account)`` finds books on Hardcover (``None`` = Hardcover isn't set up).
    """
    _hooks.update(lookup=lookup_torrent, download=download, notify=notify, announce=announce,
                  hardcover_search=hardcover_search)


def tell_requester(item: dict, title: str, message: str) -> None:
    """The requester's own notifications (ntfy, Gotify, …), after the response."""
    if item.get("user_id"):
        current_app.add_background_task(notifications.notify_user, item["user_id"], "requests",
                                        title=title, message=message,
                                        data={"request_id": item.get("id"), "torrent_id": item.get("torrent_id")})


def announce(event: str, item: dict) -> None:
    """Send ``event`` about ``item`` to the announce hook after the response."""
    hook = _hooks.get("announce")
    if hook is not None:
        current_app.add_background_task(hook, event, dict(item))


async def _json_body() -> dict:
    data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _error(message: str, status: int = 400, **extra):
    return jsonify({"error": message, "message": message, "status": "error", **extra}), status


def public_request(item: dict, *, for_admin: bool) -> dict:
    payload = {
        key: item.get(key)
        for key in (
            "id", "username", "torrent_id", "title", "author", "narrator", "size", "main_cat", "is_free",
            "note", "status", "decided_by", "decided_at", "decision_note", "torrent_hash", "created_at",
            "updated_at", "kind",
        )
    }
    account = core.current_account()
    if for_admin:
        # What the Confirm Download dialog needs to build a path and show freeleech status.
        stored = item.get("payload") or {}
        payload["details"] = {key: stored.get(key) for key in (
            "series_info", "catname", "filetype", "free", "personal_freeleech", "fl_vip", "vip_freeleech",
            "seeders")}
        # Where an administrator said this requester's books of this type go ("" = the type's default).
        requester = store.get_user(item["user_id"]) if item.get("user_id") else None
        target = ((requester or {}).get("download_defaults") or {}).get(str(item.get("main_cat") or "")) or {}
        payload["requester_category"] = str(target.get("category") or "")
        payload["requester_destination"] = str(target.get("destination") or "")
    if item.get("kind") == "wish" or (item.get("payload") or {}).get("wish"):
        # What was asked for (from Hardcover, or typed in): shown on the card.
        wish = item.get("payload") if item.get("kind") == "wish" else (item.get("payload") or {}).get("wish")
        payload["wish"] = {key: (wish or {}).get(key) for key in ("cover", "year", "hardcover_slug", "series")}
        payload["checked_at"] = item.get("checked_at")
    payload["mine"] = (core.is_guest(account) or item.get("user_id") is not None) and item.get("user_id") == account.get("id")
    if not for_admin:
        payload.pop("decided_by", None)
    return payload


async def _notify(payload: dict, *, user_ids=None, admins: bool = False) -> None:
    notify = _hooks.get("notify")
    if notify is None:
        return
    try:
        await notify(payload, user_ids=user_ids, admins=admins)
    except Exception as exc:  # notifications must never break the request itself
        current_app.logger.warning(f"[REQUESTS] Could not send notification: {exc}")


@book_requests_bp.route("", methods=["GET"])
async def list_requests():
    account = core.current_account()
    admin = has_capability(account, CAP_ADMIN)
    status = (request.args.get("status") or "").strip().lower()
    statuses = (status,) if status in store.REQUEST_STATUSES else None
    mine_only = not admin or request.args.get("mine") in ("1", "true")
    if account.get("implicit") and mine_only:
        items = []
    else:
        items = store.list_requests(user_id=account["id"] if mine_only else None, statuses=statuses)
    return jsonify({
        "requests": [public_request(item, for_admin=admin) for item in items],
        "pending_count": store.count_requests("pending") if admin else sum(1 for i in items if i["status"] == "pending"),
        "is_admin": admin,
    })


@book_requests_bp.route("", methods=["POST"])
async def create_request():
    account = core.current_account()
    if account.get("implicit"):
        return _error("Requests need sign-in to be turned on; download directly instead.")
    data = await _json_body()
    guest = core.is_guest(account)
    if data.get("kind") == "wish":
        if guest:
            return _error("Sign in to ask for a book that isn't on MyAnonaMouse.", 403)
        return await _create_wish(account, data)
    torrent_id = str(data.get("id") or data.get("torrent_id") or "").strip()
    if not torrent_id.isdigit():
        return _error("Choose a torrent to request.")
    if data.get("kind") == "problem":
        if guest:
            return _error("Sign in to report a problem with a book.", 403)
        return await _report_problem(account, torrent_id, str(data.get("note") or "").strip())

    existing = store.find_open_request(account["id"], torrent_id, username=account["username"])
    if existing:
        # Guests share one name, so this may be another guest's request for the same book.
        message = ("Someone already requested this; it's waiting for approval." if guest
                   else "You already requested this; it's waiting for approval.")
        return jsonify({"request": public_request(existing, for_admin=False), "message": message}), 200
    blocked = "" if guest else limits.request_blocked(account)
    if blocked:
        return _error(blocked, 429, reason="limit_reached")
    if guest:
        wait = core.guest_request_limit.take(core.guest_limit("AUTH_GUEST_REQUESTS_PER_HOUR"))
        if wait:
            return _error(f"Guests have sent this hour's requests. Try again in about {core.wait_text(wait)}, "
                          "or sign in.", 429)
    lookup = _hooks.get("lookup")
    torrent = await lookup(torrent_id) if lookup else None
    if torrent is None:
        return _error("MouseSearch couldn't confirm that torrent with MyAnonaMouse. Search for it again and retry.", 502)
    if content_blocked(account, torrent):
        return _error("This book isn't available to your account.", 403)

    item = store.create_request(account, {**torrent, "payload": torrent}, note=str(data.get("note") or ""))
    current_app.logger.info(f"[REQUESTS] {account['username']} requested torrent {torrent_id} ('{item['title']}')")
    await _notify({"event": "book-request", "action": "created", "request_id": item["id"]}, admins=True)
    await _notify({"event": "toast", "type": "info",
                   "message": f"{account['username']} requested '{item['title']}'."}, admins=True)
    announce("book_request", item)
    message = ("Request sent. The administrator will review it." if guest
               else "Request sent. You'll be notified when it's handled.")
    return jsonify({"request": public_request(item, for_admin=False), "message": message}), 201


def _clean_url(value) -> str:
    url = str(value or "").strip()[:500]
    return url if url.startswith("https://") else ""


async def _create_wish(account: dict, data: dict):
    """Ask for a book that isn't on MyAnonaMouse yet; MouseSearch keeps looking for it."""
    title = str(data.get("title") or "").strip()
    if not title:
        return _error("Say which book you'd like.")
    main_cat = str(data.get("main_cat") or "").strip()
    if main_cat not in ("", *wishes.FORMATS):
        return _error("Choose audiobook, e-book or either.")
    blocked = limits.request_blocked(account)
    if blocked:
        return _error(blocked, 429, reason="limit_reached")
    hardcover = data.get("hardcover") if isinstance(data.get("hardcover"), dict) else {}
    slug = str(hardcover.get("slug") or "").strip()
    try:
        year = int(hardcover.get("year")) if hardcover.get("year") else None
    except (TypeError, ValueError):
        year = None
    book = {
        "title": title,
        "author": str(data.get("author") or "").strip(),
        "main_cat": main_cat,
        "payload": {
            "hardcover_id": hardcover.get("book_id") if str(hardcover.get("book_id") or "").isdigit() else None,
            "hardcover_slug": slug if re.fullmatch(r"[a-z0-9-]{1,200}", slug) else "",
            "cover": _clean_url(hardcover.get("cover")),
            "year": year,
            "series": str(hardcover.get("series") or "").strip()[:200],
        },
    }
    try:
        item, created = store.create_wish(account, book, note=str(data.get("note") or ""))
    except store.AccountError as exc:
        return _error(str(exc))
    if not created:
        return jsonify({"request": public_request(item, for_admin=False),
                        "message": "You already asked for this; MouseSearch is still looking for it."}), 200
    current_app.logger.info(f"[REQUESTS] {account['username']} asked for '{item['title']}' (not on MAM)")
    await _notify({"event": "book-request", "action": "created", "request_id": item["id"]}, admins=True)
    await _notify({"event": "toast", "type": "info",
                   "message": f"{account['username']} asked for '{item['title']}' (not on MyAnonaMouse yet)."}, admins=True)
    announce("book_request", item)
    current_app.add_background_task(wishes.check_wish, item)  # maybe it's there already
    return jsonify({"request": public_request(item, for_admin=False),
                    "message": "Saved. MouseSearch will keep checking MyAnonaMouse and send it for approval when it's there."}), 201


@book_requests_bp.route("/hardcover", methods=["GET"])
async def hardcover_search():
    """Books on Hardcover matching ``q``, to ask for one that isn't on MyAnonaMouse."""
    account = core.current_account()
    if core.is_guest(account):
        return _error("Sign in to ask for a book that isn't on MyAnonaMouse.", 403)
    query = str(request.args.get("q") or "").strip()[:200]
    search = _hooks.get("hardcover_search")
    if not query:
        return jsonify({"available": search is not None, "books": []})
    books = await search(query, account) if search else None
    if books is None:
        return jsonify({"available": False, "books": []})
    return jsonify({"available": True, "books": books})


@book_requests_bp.route("/<int:request_id>/check", methods=["POST"])
async def check_wish_now(request_id: int):
    """Administrators: look for a wish on MyAnonaMouse right away."""
    item, error = _load_for_change(request_id)
    if error:
        return error
    if item.get("kind") != "wish" or item["status"] != "pending":
        return _error("Only books that aren't on MyAnonaMouse yet can be checked.", 409)
    found = await wishes.check_wish(item)
    if found:
        return jsonify({"request": public_request(found, for_admin=True),
                        "message": f"Found it: '{found['title']}' is waiting for your approval."})
    return jsonify({"request": public_request(store.get_request(request_id), for_admin=True),
                    "message": "It isn't on MyAnonaMouse yet."})


async def _report_problem(account: dict, torrent_id: str, note: str):
    """Someone says a book is wrong (wrong edition, missing chapters, bad audio…)."""
    if not note:
        return _error("Say what's wrong with this book, so the administrator knows what to fix.")
    lookup = _hooks.get("lookup")
    torrent = await lookup(torrent_id) if lookup else None
    if torrent is None:
        # A book they requested earlier: its details were stored with the request.
        earlier = next((item for item in store.list_requests(user_id=account["id"])
                        if item["torrent_id"] == torrent_id and item["kind"] == "request"), None)
        torrent = dict(earlier, id=torrent_id) if earlier else None
    if torrent is None:
        return _error("MouseSearch couldn't find that book. Search for it again and retry.", 502)
    existing = store.find_open_request(account["id"], torrent_id, kind="problem")
    item = store.create_request(account, {**torrent, "payload": {}}, note=note, kind="problem")
    if existing:
        return jsonify({"request": public_request(item, for_admin=False),
                        "message": "You already reported a problem with this book; it's waiting for the administrator."}), 200
    current_app.logger.info(f"[REQUESTS] {account['username']} reported a problem with torrent {torrent_id} ('{item['title']}')")
    await _notify({"event": "book-request", "action": "created", "request_id": item["id"]}, admins=True)
    await _notify({"event": "toast", "type": "warning",
                   "message": f"{account['username']} reported a problem with '{item['title']}'."}, admins=True)
    announce("book_problem", item)
    return jsonify({"request": public_request(item, for_admin=False),
                    "message": "Thanks — your administrator will take a look."}), 201


def _load_for_change(request_id: int):
    item = store.get_request(request_id)
    if item is None:
        return None, _error("Request not found.", 404)
    return item, None


@book_requests_bp.route("/<int:request_id>/cancel", methods=["POST"])
async def cancel_request(request_id: int):
    account = core.current_account()
    item, error = _load_for_change(request_id)
    if error:
        return error
    if core.is_guest(account) or (item["user_id"] != account.get("id") and not has_capability(account, CAP_ADMIN)):
        return _error("Request not found.", 404)
    updated = store.update_request(request_id, expected_status="pending", status="cancelled",
                                   decided_by=account["username"], decided_at=store.utc_now_iso())
    if updated is None:
        return _error("Only pending requests can be cancelled.", 409)
    await _notify({"event": "book-request", "action": "cancelled", "request_id": request_id}, admins=True)
    return jsonify({"request": public_request(updated, for_admin=False), "message": "Request cancelled."})


@book_requests_bp.route("/<int:request_id>/approve", methods=["POST"])
async def approve_request(request_id: int):
    account = core.current_account()
    data = await _json_body()
    lock = _approval_locks.setdefault(request_id, asyncio.Lock())
    if lock.locked():
        return _error("This request is already being approved.", 409)
    async with lock:
        try:
            item, error = _load_for_change(request_id)
            if error:
                return error
            if item["status"] != "pending":
                return _error(f"This request is already {item['status']}.", 409)
            if item.get("kind") == "problem":
                return _error("This is a problem report, not a request: mark it resolved instead.", 409)
            if item.get("kind") == "wish":
                return _error("This book isn't on MyAnonaMouse yet.", 409)

            download = _hooks.get("download")
            if download is None:
                return _error("Downloads are not available.", 500)
            result, status_code = await download(
                item,
                approver=account,
                use_personal_freeleech=bool(data.get("use_personal_freeleech")),
                category=str(data.get("category") or ""),
                # Chosen in the Confirm Download dialog; blank means the usual destination and template.
                custom_relative_path=str(data.get("custom_relative_path") or ""),
                custom_destination_path=str(data.get("custom_destination_path") or ""),
            )
            if status_code != 200 or not result.get("message"):
                message = result.get("message") or result.get("error") or "The torrent client refused the download."
                return _error(message, 409 if result.get("status") == "insufficient_buffer" else 502, result=result)

            updated = store.update_request(
                request_id,
                expected_status="pending",
                status="approved",
                decided_by=account["username"],
                decided_at=store.utc_now_iso(),
                decision_note=str(data.get("note") or "").strip()[:1000],
                torrent_hash=str(result.get("hash") or "") or None,
            )
            if updated is None:
                return _error("This request changed while it was being approved.", 409)
        finally:
            _approval_locks.pop(request_id, None)

    current_app.logger.info(f"[REQUESTS] {account['username']} approved request {request_id} ('{updated['title']}')")
    if updated.get("user_id"):
        await _notify({"event": "book-request", "action": "approved", "request_id": request_id,
                       "torrent_id": updated["torrent_id"], "hash": updated.get("torrent_hash")},
                      user_ids={updated["user_id"]})
        await _notify({"event": "toast", "type": "success",
                       "message": f"Your request for '{updated['title']}' was approved and is downloading."},
                      user_ids={updated["user_id"]})
        tell_requester(updated, "Request approved", f"'{updated['title']}' was approved and is downloading.")
    await _notify({"event": "book-request", "action": "approved", "request_id": request_id}, admins=True)
    return jsonify({"request": public_request(updated, for_admin=True), "result": result,
                    "message": f"Approved — '{updated['title']}' was sent to the torrent client."})


@book_requests_bp.route("/<int:request_id>/reject", methods=["POST"])
async def reject_request(request_id: int):
    account = core.current_account()
    data = await _json_body()
    note = str(data.get("note") or "").strip()[:1000]
    if (store.get_request(request_id) or {}).get("kind") == "problem":
        return _error("This is a problem report, not a request: mark it resolved instead.", 409)
    updated = store.update_request(request_id, expected_status="pending", status="rejected",
                                   decided_by=account["username"], decided_at=store.utc_now_iso(),
                                   decision_note=note)
    if updated is None:
        item, error = _load_for_change(request_id)
        return error or _error(f"This request is already {item['status']}.", 409)
    if updated.get("user_id"):
        reason = f" ({note})" if note else ""
        await _notify({"event": "book-request", "action": "rejected", "request_id": request_id},
                      user_ids={updated["user_id"]})
        await _notify({"event": "toast", "type": "warning",
                       "message": f"Your request for '{updated['title']}' was declined{reason}."},
                      user_ids={updated["user_id"]})
        tell_requester(updated, "Request declined", f"'{updated['title']}' was declined{reason}.")
    await _notify({"event": "book-request", "action": "rejected", "request_id": request_id}, admins=True)
    return jsonify({"request": public_request(updated, for_admin=True), "message": "Request declined."})


@book_requests_bp.route("/<int:request_id>/resolve", methods=["POST"])
async def resolve_problem(request_id: int):
    """Close a problem report, optionally telling the reporter what was done."""
    account = core.current_account()
    data = await _json_body()
    item, error = _load_for_change(request_id)
    if error:
        return error
    if item.get("kind") not in ("problem", "wish"):
        return _error("Only problem reports and books not on MyAnonaMouse can be marked resolved.", 409)
    note = str(data.get("note") or "").strip()[:1000]
    updated = store.update_request(request_id, expected_status="pending", status="resolved",
                                   decided_by=account["username"], decided_at=store.utc_now_iso(),
                                   decision_note=note)
    if updated is None:
        return _error(f"This is already {item['status']}.", 409)
    if updated.get("user_id"):
        reply = f": {note}" if note else "."
        if updated.get("kind") == "wish":  # e.g. the administrator got it some other way
            heading, message = "Request closed", f"Your request for '{updated['title']}' was closed{reply}"
        else:
            heading, message = "Problem resolved", f"Your report about '{updated['title']}' was resolved{reply}"
        await _notify({"event": "book-request", "action": "resolved", "request_id": request_id},
                      user_ids={updated["user_id"]})
        await _notify({"event": "toast", "type": "success", "message": message}, user_ids={updated["user_id"]})
        tell_requester(updated, heading, message)
    await _notify({"event": "book-request", "action": "resolved", "request_id": request_id}, admins=True)
    return jsonify({"request": public_request(updated, for_admin=True), "message": "Marked resolved."})


@book_requests_bp.route("/<int:request_id>", methods=["DELETE"])
async def delete_request(request_id: int):
    if not store.delete_request(request_id):
        return _error("Request not found.", 404)
    return jsonify({"status": "success", "message": "Request removed."})
