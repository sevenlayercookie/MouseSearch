"""JSON API for watches, mounted at ``/api/watches``."""
from __future__ import annotations

from quart import Blueprint, jsonify, request

from accounts import core as accounts
from accounts import store as account_store

from . import runner, store

watches_bp = Blueprint("watches", __name__, url_prefix="/api/watches")


async def _json_body() -> dict:
    data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _error(message: str, status: int = 400):
    return jsonify({"error": message}), status


def _busy():
    return _error("A watch run is already in progress. Try again in a moment.", 409)


@watches_bp.before_request
async def _require_enabled():
    if not runner.setting("WATCHES_ENABLED"):
        return _error("Watches are disabled. Enable them under Settings → Watches.", 403)
    if not accounts.is_admin() and not runner.setting("WATCHES_ALLOW_USERS"):
        return _error("Your administrator hasn't turned on watches for users.", 403)


def _me() -> dict:
    return accounts.current_account()


def _visible(watch: dict | None) -> dict | None:
    """The watch if this person may see and change it: their own, or any for administrators."""
    if watch is None:
        return None
    if accounts.is_admin() or (watch.get("owner_id") and watch["owner_id"] == _me().get("id")):
        return watch
    return None


def _for_user(data: dict) -> dict:
    """What a user may set on their own watch: never how it pays or where downloads go."""
    data = dict(data)
    if not accounts.is_admin():
        data["cost"] = "free"
        data["torrent_category"] = ""
    return data


def _with_owner(watches: list[dict]) -> list[dict]:
    names = {}
    for watch in watches:
        owner_id = watch.get("owner_id")
        if owner_id and owner_id not in names:
            user = account_store.get_user(owner_id)
            names[owner_id] = (user.get("display_name") or user["username"]) if user else "(deleted user)"
        watch["owner_name"] = names.get(owner_id, "") if owner_id else ""
    return watches


@watches_bp.route("", methods=["GET"])
async def list_watches():
    admin = accounts.is_admin()
    watches = _with_owner(store.list_watches(owner_id=None if admin else _me().get("id")))
    return jsonify({
        "watches": watches,
        "is_admin": admin,
        "max_watches": None if admin else store.MAX_WATCHES_PER_USER,
        "grabs_last_24h": store.grabs_since(24),
        "daily_limit": runner.setting("WATCHES_DAILY_GRAB_LIMIT"),
        "allow_wedges": runner.setting("WATCHES_ALLOW_WEDGES"),
        "busy": runner.is_busy(),
    })


@watches_bp.route("", methods=["POST"])
async def create_watch():
    owner_id = None if accounts.is_admin() else _me().get("id")
    if owner_id and store.count_watches(owner_id) >= store.MAX_WATCHES_PER_USER:
        return _error(f"You can have up to {store.MAX_WATCHES_PER_USER} watches. Delete one first.")
    try:
        watch = store.create_watch(_for_user(await _json_body()), owner_id=owner_id)
    except store.WatchValidationError as exc:
        return _error(str(exc))
    return jsonify({"watch": watch, "message": f"Watch '{watch['name']}' saved."}), 201


@watches_bp.route("/preview", methods=["POST"])
async def preview_unsaved_watch():
    """Dry-run a watch definition from the form (saved or not)."""
    data = _for_user(await _json_body())
    existing = _visible(store.get_watch(int(data["id"]))) if str(data.get("id") or "").isdigit() else None
    try:
        watch = store.normalize_watch(data, existing=existing)
    except store.WatchValidationError as exc:
        return _error(str(exc))
    # Preview as whoever the watch acts for: its owner, or the person previewing a new one.
    watch["owner_id"] = existing.get("owner_id") if existing else (None if accounts.is_admin() else _me().get("id"))
    if existing:
        # Previewing edits to a saved watch: reuse what it has seen. A changed
        # search re-baselines on save, so preview it that way too.
        search_changed = any(watch[c] != existing[c] for c in store.SEARCH_DEFINING_COLUMNS)
        watch.update(id=existing["id"], baseline_done=existing["baseline_done"] and not search_changed)
    if runner.is_busy():
        return _busy()
    return jsonify(await runner.run_single(watch, dry_run=True))


@watches_bp.route("/<int:watch_id>", methods=["PUT"])
async def update_watch(watch_id: int):
    if _visible(store.get_watch(watch_id)) is None:
        return _error("Watch not found.", 404)
    try:
        watch = store.update_watch(watch_id, _for_user(await _json_body()))
    except store.WatchValidationError as exc:
        return _error(str(exc))
    if watch is None:
        return _error("Watch not found.", 404)
    return jsonify({"watch": watch, "message": f"Watch '{watch['name']}' updated."})


@watches_bp.route("/<int:watch_id>", methods=["DELETE"])
async def delete_watch(watch_id: int):
    if _visible(store.get_watch(watch_id)) is None or not store.delete_watch(watch_id):
        return _error("Watch not found.", 404)
    return jsonify({"message": "Watch deleted."})


@watches_bp.route("/<int:watch_id>/test", methods=["POST"])
async def test_watch(watch_id: int):
    watch = _visible(store.get_watch(watch_id))
    if watch is None:
        return _error("Watch not found.", 404)
    if runner.is_busy():
        return _busy()
    return jsonify(await runner.run_single(watch, dry_run=True))


@watches_bp.route("/<int:watch_id>/run", methods=["POST"])
async def run_watch_now(watch_id: int):
    watch = _visible(store.get_watch(watch_id))
    if watch is None:
        return _error("Watch not found.", 404)
    if runner.is_busy():
        return _busy()
    summary = await runner.run_single(watch, dry_run=False)
    summary["watch"] = store.get_watch(watch_id)
    return jsonify(summary)


@watches_bp.route("/<int:watch_id>/events", methods=["GET"])
async def watch_events(watch_id: int):
    if _visible(store.get_watch(watch_id)) is None:
        return _error("Watch not found.", 404)
    return jsonify({"events": store.events_for(watch_id, 50)})

