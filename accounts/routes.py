"""Sign-in pages, the signed-in account's own API, and user administration.

Mounted without a prefix: ``/login``, ``/logout``, ``/api/account/*``,
``/api/users/*`` and ``/api/auth/settings``. ``core.gate`` has already checked
the capability each endpoint needs before these handlers run.
"""
from __future__ import annotations

import asyncio
import re
from urllib.parse import urlparse
from typing import Awaitable, Callable

from quart import Blueprint, current_app, g, jsonify, redirect, render_template, request

from datetime import timedelta

from . import core, limits, notifications, oauth, store
from .permissions import (
    DOWNLOAD_POLICIES,
    POLICY_LABELS,
    ROLE_ADMIN,
    ROLE_LABELS,
    ROLES,
    normalize_policy,
    normalize_role,
)

accounts_bp = Blueprint("accounts", __name__)

HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]{1,64}$")

# async (changes: dict) -> None; persists AUTH_* keys into config.json and reloads.
_save_settings: Callable[[dict], Awaitable[None]] | None = None


def configure(*, save_settings: Callable[[dict], Awaitable[None]]) -> None:
    global _save_settings
    _save_settings = save_settings


async def save_settings_changes(changes: dict) -> None:
    if _save_settings is None:
        raise RuntimeError("settings storage is not configured")
    await _save_settings(changes)


SIGNIN_LINK_LIFETIME = timedelta(days=3)


async def _json_body() -> dict:
    data = await request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _error(message: str, status: int = 400):
    return jsonify({"error": message, "message": message, "status": "error"}), status


def _wants_json() -> bool:
    return request.is_json or "application/json" in request.headers.get("Accept", "")


# --------------------------------------------------------------------------- sign in
async def render_login_page(*, error: str = "", username: str = "", status: int = 200):
    setup_mode = store.count_users() == 0
    next_value = request.args.get("next")
    if next_value is None and request.method == "POST" and request.mimetype != "application/json":
        next_value = (await request.form).get("next")
    html = await render_template(
        "login.html",
        error=error,
        username=username,
        next_path=core.safe_next_path(next_value),
        setup_mode=setup_mode,
        proxy_enabled=core.proxy_enabled(),
        auth_error=getattr(g, "auth_error", None),
        oauth_providers=[oauth.login_view(p) for p in oauth.configured_providers() if p["enabled"]],
        passkeys_enabled=core.passkeys_enabled() and not setup_mode,
    )
    return html, status



@accounts_bp.route("/login", methods=["GET"])
async def login_page():
    if not core.auth_enabled():
        return redirect(f"{request.root_path}/")
    if core.is_signed_in():
        return redirect(f"{request.root_path}{core.safe_next_path(request.args.get('next'))}")
    return await render_login_page()


async def _credentials() -> tuple[str, str, bool, str]:
    if request.is_json:
        data = await _json_body()
        return (str(data.get("username") or "").strip(), str(data.get("password") or ""),
                bool(data.get("remember", True)), core.safe_next_path(data.get("next")))
    form = await request.form
    return (form.get("username", "").strip(), form.get("password", ""),
            form.get("remember") is not None, core.safe_next_path(form.get("next")))


@accounts_bp.route("/login", methods=["POST"])
async def login_submit():
    if not core.auth_enabled():
        return _error("Sign-in is turned off.", 400)
    username, password, remember, next_path = await _credentials()
    ip = request.remote_addr or ""
    retry_after = core.login_throttle.retry_after(ip, username)
    if retry_after:
        message = f"Too many failed sign-in attempts. Try again in {max(1, retry_after // 60)} minute(s)."
        if _wants_json():
            response = jsonify({"error": message, "status": "error"})
            response.status_code = 429
            response.headers["Retry-After"] = str(retry_after)
            return response
        return await render_login_page(error=message, username=username, status=429)

    user = await asyncio.to_thread(store.verify_credentials, username, password) if username else None
    if user is None:
        core.login_throttle.failed(ip, username)
        current_app.logger.warning(f"[AUTH] Failed sign-in for '{username[:64]}' from {ip}")
        message = "That username and password don't match an active account."
        if _wants_json():
            return _error(message, 401)
        return await render_login_page(error=message, username=username, status=401)

    core.login_throttle.succeeded(username)
    core.start_session(user, remember=remember)
    current_app.logger.info(f"[AUTH] '{user['username']}' signed in from {ip}")
    if _wants_json():
        return jsonify({"status": "success", "account": core.client_account_payload(user), "next": next_path})
    return redirect(f"{request.root_path}{next_path}")


@accounts_bp.route("/login/link/<token>", methods=["GET"])
async def signin_link(token: str):
    """A one-time link from an administrator: signs that user in once."""
    if not core.auth_enabled():
        return redirect(f"{request.root_path}/")
    user = store.redeem_signin_link(token)
    if user is None:
        return await render_login_page(
            error="That sign-in link has expired or was already used. Ask your administrator for a new one.",
            status=400,
        )
    core.start_session(user)
    current_app.logger.info(f"[AUTH] '{user['username']}' signed in with a one-time link from {request.remote_addr}")
    return redirect(f"{request.root_path}/?notice=welcome")


INVITE_LIFETIMES = (1, 7, 30)  # days
INVITE_POLICY_TEXT = {
    "unrestricted": "Your account can download books directly.",
    "freeleech": "Your account can download freeleech books and request the rest.",
    "approval": "Your account can request books for the administrator to approve.",
}


async def render_invite_page(token: str, *, error: str = "", username: str = "", display_name: str = "",
                             status: int = 200):
    invite = store.find_invite(token)
    html = await render_template(
        "invite.html",
        invite=invite,
        token=token,
        error=error,
        username=username,
        display_name=display_name,
        policy_text=INVITE_POLICY_TEXT.get((invite or {}).get("download_policy"), ""),
        oauth_providers=[oauth.login_view(p) for p in oauth.configured_providers() if p["enabled"]] if invite else [],
    )
    response = await current_app.make_response((html, status if invite else 410))
    # The token is in the address: never send it to other sites. ("no-referrer" would make
    # browsers send "Origin: null" with the form, which the same-site check rightly refuses.)
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["Cache-Control"] = "no-store"
    return response


@accounts_bp.route("/invite/<token>", methods=["GET"])
async def invite_page(token: str):
    if not core.auth_enabled():
        return redirect(f"{request.root_path}/")
    return await render_invite_page(token)


@accounts_bp.route("/invite/<token>", methods=["POST"])
async def invite_submit(token: str):
    """Someone creates their own account from an invitation."""
    if not core.auth_enabled():
        return redirect(f"{request.root_path}/")
    form = await request.form
    username = form.get("username", "").strip()
    display_name = form.get("display_name", "").strip()[:120]
    password = form.get("password", "")

    async def again(message: str, status: int = 400):
        return await render_invite_page(token, error=message, username=username, display_name=display_name,
                                        status=status)

    if store.find_invite(token) is None:
        return await render_invite_page(token)
    if password != form.get("password_confirm", ""):
        return await again("The passwords don't match.")
    try:
        store.validate_username(username)
        password_hash = await asyncio.to_thread(store.hash_password, store.validate_password(password))
        user = store.join_with_invite(token, username, password_hash=password_hash, display_name=display_name)
    except store.AccountError as exc:
        return await again(str(exc))
    core.start_session(user)
    current_app.logger.info(f"[AUTH] '{user['username']}' joined with an invitation from {request.remote_addr}")
    return redirect(f"{request.root_path}/?notice=joined")


@accounts_bp.route("/setup", methods=["POST"])
async def setup_submit():
    """First-run: create the first administrator when sign-in is on but no accounts exist."""
    if not core.auth_enabled() or store.count_users() > 0:
        return _error("MouseSearch is already set up.", 409)
    form = await request.form
    username = form.get("username", "").strip()
    password = form.get("password", "")
    if password != form.get("password_confirm", ""):
        return await render_login_page(error="The passwords don't match.", username=username, status=400)
    try:
        password_hash = await asyncio.to_thread(store.hash_password, store.validate_password(password))
        user = store.create_user(username, password_hash=password_hash, role=ROLE_ADMIN,
                                 download_policy="unrestricted")
    except store.AccountError as exc:
        return await render_login_page(error=str(exc), username=username, status=400)
    core.start_session(user)
    current_app.logger.info(f"[AUTH] First administrator '{user['username']}' created from the setup page")
    return redirect(f"{request.root_path}/")


@accounts_bp.route("/logout", methods=["POST"])
async def logout():
    if core.auth_enabled():
        core.end_session()
    if _wants_json():
        return jsonify({"status": "success", "login_url": f"{request.root_path}/login"})
    return redirect(f"{request.root_path}/login")


# --------------------------------------------------------------------------- my account
@accounts_bp.route("/api/account/me", methods=["GET"])
async def me():
    account = core.current_account_or_none()
    return jsonify({
        "auth_enabled": core.auth_enabled(),
        "account": core.client_account_payload(account),
    })


# --------------------------------------------------------------------------- profile (signed-in user)
THEMES = ("light", "dark", "auto")


@accounts_bp.route("/api/account/profile", methods=["PATCH"])
async def update_profile():
    """The signed-in person's own name and appearance choices."""
    account = core.current_account()
    data = await _json_body()
    try:
        if "display_name" in data:
            store.update_user(account["id"], {"display_name": data["display_name"]})
        prefs = {}
        if "theme" in data:
            theme = str(data["theme"] or "").strip().lower()
            if theme and theme not in THEMES:
                return _error("Theme must be light, dark or auto.")
            prefs["THEME"] = theme or None
        if "haptics" in data:
            prefs["HAPTICS_ENABLED"] = None if data["haptics"] is None else bool(data["haptics"])
        if "kindle_email" in data:
            store.set_kindle_email(account["id"], data["kindle_email"])
        if "kindle_auto_send" in data:
            prefs["KINDLE_AUTO_SEND"] = bool(data["kindle_auto_send"]) or None
        if prefs:
            store.update_prefs(account["id"], prefs)
    except store.AccountError as exc:
        return _error(str(exc))
    return jsonify({"status": "success", "account": core.client_account_payload(store.get_user(account["id"]))})


@accounts_bp.route("/api/account/notifications", methods=["PUT"])
async def save_notifications():
    """The signed-in person's own ntfy / Gotify / webhook (empty address = off)."""
    account = core.current_account()
    data = await _json_body()
    user = store.get_user(account["id"]) or {}
    try:
        settings = notifications.normalize(data, user.get("notifications"),
                                           admin=account.get("role") == ROLE_ADMIN)
    except notifications.NotificationError as exc:
        return _error(str(exc))
    store.set_notifications(account["id"], settings)
    return jsonify({"status": "success", "account": core.client_account_payload(store.get_user(account["id"]))})


@accounts_bp.route("/api/account/notifications/test", methods=["POST"])
async def test_notifications():
    account = core.current_account()
    data = await _json_body()
    user = store.get_user(account["id"]) or {}
    is_admin = account.get("role") == ROLE_ADMIN
    try:
        settings = notifications.normalize(data, user.get("notifications"), admin=is_admin)
        if not settings:
            return _error("Enter an address first.")
        await notifications.send(settings, title="MouseSearch", event="test", allow_local=is_admin,
                                 message=f"Notifications for {account.get('display_name') or account['username']} work.")
    except notifications.NotificationError as exc:
        return _error(str(exc), 502)
    return jsonify({"status": "success", "message": "Sent a test notification."})


@accounts_bp.route("/api/account/avatar", methods=["POST"])
async def upload_avatar():
    """A new profile picture: the browser crops and shrinks it, the server checks it is a small image."""
    account = core.current_account()
    if (request.content_length or 0) > store.AVATAR_MAX_BYTES + 64 * 1024:
        return _error("That picture is too large (512 KB at most).", 413)
    files = await request.files
    upload = files.get("avatar")
    if upload is None:
        return _error("Choose a picture.")
    data = upload.read(store.AVATAR_MAX_BYTES + 1)
    try:
        store.set_avatar(account["id"], data)
    except store.AccountError as exc:
        return _error(str(exc))
    return jsonify({"status": "success", "account": core.client_account_payload(store.get_user(account["id"]))})


@accounts_bp.route("/api/account/avatar", methods=["DELETE"])
async def delete_avatar():
    account = core.current_account()
    store.delete_avatar(account["id"])
    return jsonify({"status": "success", "account": core.client_account_payload(store.get_user(account["id"]))})


@accounts_bp.route("/api/users/<int:user_id>/avatar", methods=["GET"])
async def user_avatar(user_id: int):
    """A profile picture: your own, or anyone's for administrators."""
    account = core.current_account()
    if account.get("id") != user_id and not core.is_admin():
        return _error("Not found.", 404)
    avatar = store.get_avatar(user_id)
    if avatar is None:
        return _error("Not found.", 404)
    content_type, data, _updated = avatar
    response = await current_app.make_response(data)
    response.headers["Content-Type"] = content_type
    # Only ever an image: never sniffed or run as anything else.
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    response.headers["Content-Disposition"] = "inline; filename=avatar"
    # The URL carries the version (?v=), so it can be cached until the picture changes.
    response.headers["Cache-Control"] = "private, max-age=31536000, immutable" if request.args.get("v") else "private, no-cache"
    return response


@accounts_bp.route("/api/users/<int:user_id>/avatar", methods=["DELETE"])
async def remove_user_avatar(user_id: int):
    """Administrators can remove anyone's picture."""
    if store.get_user(user_id) is None:
        return _error("User not found.", 404)
    store.delete_avatar(user_id)
    return jsonify({"status": "success", "message": "Picture removed."})


@accounts_bp.route("/api/account/password", methods=["POST"])
async def change_password():
    account = core.current_account()
    if account.get("implicit"):
        return _error("Turn on sign-in before setting a password.", 400)
    data = await _json_body()
    new_password = str(data.get("new_password") or "")
    try:
        store.validate_password(new_password)
    except store.AccountError as exc:
        return _error(str(exc))
    if account.get("has_password"):
        verified = await asyncio.to_thread(store.verify_credentials, account["username"], data.get("current_password"))
        if verified is None or verified["id"] != account["id"]:
            return _error("Your current password is incorrect.", 403)
    password_hash = await asyncio.to_thread(store.hash_password, new_password)
    store.set_password_hash(account["id"], password_hash, keep_session_token=g.session_token)
    return jsonify({"status": "success", "message": "Password changed. Other devices have been signed out."})


@accounts_bp.route("/api/account/sign-in-methods", methods=["GET"])
async def my_sign_in_methods():
    from .passkeys import public_passkey
    account = core.current_account()
    if account.get("implicit"):
        return jsonify({"available": False})
    identities = store.list_identities_for(account["id"])
    providers = []
    for provider in oauth.configured_providers():
        if not provider["enabled"]:
            continue
        links = [i for i in identities if i["provider"] == oauth.PROVIDER_PREFIX + provider["id"]]
        providers.append({**oauth.login_view(provider), "linked": bool(links),
                          "label": links[0]["label"] if links else ""})
    return jsonify({
        "available": True,
        "has_password": bool(store.get_user(account["id"])["has_password"]),
        "passkeys_enabled": core.passkeys_enabled(),
        "passkeys": [public_passkey(item) for item in store.list_passkeys(account["id"])],
        "providers": providers,
        "methods": core.sign_in_methods_for(account["id"]),
    })


@accounts_bp.route("/api/account/sessions", methods=["GET"])
async def my_sessions():
    account = core.current_account()
    if account.get("implicit"):
        return jsonify({"sessions": []})
    return jsonify({"sessions": store.list_sessions(account["id"], current_token=g.session_token)})


@accounts_bp.route("/api/account/sessions/revoke", methods=["POST"])
async def revoke_my_sessions():
    account = core.current_account()
    if account.get("implicit"):
        return jsonify({"status": "success", "revoked": 0})
    revoked = store.revoke_user_sessions(account["id"], keep_session_token=g.session_token)
    return jsonify({"status": "success", "revoked": revoked, "message": f"Signed out {revoked} other session(s)."})


# --------------------------------------------------------------------------- users (admin)
def _user_payload(user: dict) -> dict:
    payload = store.public_user(user)
    payload["identities"] = user.get("identities", [])
    payload["active_sessions"] = user.get("active_sessions", 0)
    payload["avatar_url"] = core.avatar_url(user)
    payload["usage_limits"] = limits.user_setting(user)
    payload["usage"] = limits.summary(user)
    return payload


@accounts_bp.route("/api/users", methods=["GET"])
async def list_users():
    account = core.current_account()
    return jsonify({
        "users": [_user_payload(user) for user in store.list_users()],
        "current_user_id": account.get("id"),
        "roles": [{"id": role, "label": ROLE_LABELS[role]} for role in ROLES],
        "download_policies": [{"id": policy, "label": POLICY_LABELS[policy]} for policy in DOWNLOAD_POLICIES],
    })


@accounts_bp.route("/api/users", methods=["POST"])
async def create_user():
    data = await _json_body()
    password = str(data.get("password") or "")
    proxy_subject = str(data.get("proxy_subject") or "").strip()
    try:
        password_hash = None
        if password:
            password_hash = await asyncio.to_thread(store.hash_password, store.validate_password(password))
        user = store.create_user(
            data.get("username"),
            password_hash=password_hash,
            role=normalize_role(data.get("role")),
            download_policy=normalize_policy(data.get("download_policy"), core.default_download_policy()),
            display_name=data.get("display_name") or "",
        )
        if proxy_subject:
            store.link_identity(user["id"], core.PROXY_PROVIDER, proxy_subject)
    except store.AccountError as exc:
        return _error(str(exc), 409 if "already" in str(exc) else 400)
    user = next((item for item in store.list_users() if item["id"] == user["id"]), user)
    return jsonify({"user": _user_payload(user), "message": f"Added {user['username']}."}), 201


@accounts_bp.route("/api/users/<int:user_id>", methods=["PATCH"])
async def update_user(user_id: int):
    data = await _json_body()
    changes = {key: data[key] for key in ("username", "display_name", "role", "download_policy", "enabled") if key in data}
    account = core.current_account()
    if account.get("id") == user_id and changes.get("enabled") is False:
        return _error("You can't disable your own account.")
    try:
        user = store.update_user(user_id, changes)
    except store.AccountError as exc:
        return _error(str(exc), 404 if "not found" in str(exc) else 400)
    if "role" in changes or "download_policy" in changes:
        current_app.logger.info(
            f"[AUTH] {account.get('username')} set '{user['username']}' to role={user['role']} "
            f"policy={user['download_policy']} enabled={user['enabled']}"
        )
    return jsonify({"user": store.public_user(user), "message": f"Saved {user['username']}."})


@accounts_bp.route("/api/users/<int:user_id>/content-limits", methods=["PUT"])
async def set_user_content_limits(user_id: int):
    """What a user doesn't see in searches and can't download or request (administrators)."""
    data = await _json_body()
    try:
        limits = store.set_content_limits(user_id, data.get("content_limits") or {})
    except store.AccountError as exc:
        return _error(str(exc), 404)
    return jsonify({"status": "success", "content_limits": limits})


@accounts_bp.route("/api/users/<int:user_id>/usage-limits", methods=["PUT"])
async def set_user_usage_limits(user_id: int):
    """This user's own request/download limits, or (``custom: false``) the limits for every user."""
    data = await _json_body()
    raw = data.get("usage_limits") if isinstance(data.get("usage_limits"), dict) else data
    try:
        setting = {"custom": True, **limits.normalize(raw)} if raw.get("custom") else {}
        store.set_usage_limits(user_id, setting)
    except (limits.LimitError, store.AccountError) as exc:
        return _error(str(exc), 404 if "not found" in str(exc) else 400)
    user = store.get_user(user_id)
    return jsonify({"usage_limits": limits.user_setting(user), "usage": limits.summary(user)})


@accounts_bp.route("/api/users/<int:user_id>/password", methods=["POST"])
async def set_user_password(user_id: int):
    data = await _json_body()
    user = store.get_user(user_id)
    if user is None:
        return _error("User not found.", 404)
    try:
        if data.get("remove"):
            if core.sign_in_methods_for(user_id) == ["password"]:
                raise store.AccountError(
                    "That's this user's only way to sign in. Send them a sign-in link to set up a passkey first."
                )
            store.set_password_hash(user_id, None)
            message = f"Removed {user['username']}'s password."
        else:
            password = store.validate_password(data.get("password"))
            password_hash = await asyncio.to_thread(store.hash_password, password)
            keep = g.session_token if core.current_account().get("id") == user_id else None
            store.set_password_hash(user_id, password_hash, keep_session_token=keep)
            message = f"Set a new password for {user['username']} and signed them out elsewhere."
    except store.AccountError as exc:
        return _error(str(exc))
    return jsonify({"status": "success", "message": message})


@accounts_bp.route("/api/users/<int:user_id>/sessions/revoke", methods=["POST"])
async def revoke_user_sessions(user_id: int):
    keep = g.session_token if core.current_account().get("id") == user_id else None
    revoked = store.revoke_user_sessions(user_id, keep_session_token=keep)
    return jsonify({"status": "success", "revoked": revoked, "message": f"Signed out {revoked} session(s)."})


@accounts_bp.route("/api/users/<int:user_id>/identities", methods=["POST"])
async def link_user_identity(user_id: int):
    data = await _json_body()
    if store.get_user(user_id) is None:
        return _error("User not found.", 404)
    try:
        store.link_identity(user_id, core.PROXY_PROVIDER, str(data.get("subject") or "").strip()[:255])
    except store.AccountError as exc:
        return _error(str(exc), 409)
    return jsonify({"status": "success"})


@accounts_bp.route("/api/users/<int:user_id>/identities", methods=["DELETE"])
async def unlink_user_identity(user_id: int):
    data = await _json_body()
    provider = str(data.get("provider") or core.PROXY_PROVIDER)
    removed = store.unlink_identity(user_id, provider, str(data.get("subject") or ""))
    return jsonify({"status": "success" if removed else "error"}), 200 if removed else 404


@accounts_bp.route("/api/users/<int:user_id>/passkeys", methods=["DELETE"])
async def remove_user_passkeys(user_id: int):
    user = store.get_user(user_id)
    if user is None:
        return _error("User not found.", 404)
    removed = store.delete_all_passkeys(user_id)
    current_app.logger.info(f"[AUTH] {core.current_account()['username']} removed {removed} passkey(s) of '{user['username']}'")
    return jsonify({"status": "success", "message": f"Removed {removed} passkey(s) from {user['username']}."})


@accounts_bp.route("/api/users/<int:user_id>/signin-link", methods=["POST"])
async def create_signin_link(user_id: int):
    """A one-time link that signs this user in, to set up a passkey or password, or to recover access."""
    user = store.get_user(user_id)
    if user is None:
        return _error("User not found.", 404)
    if not user["enabled"]:
        return _error("Enable the account first.")
    token = store.create_signin_link(user_id, lifetime=SIGNIN_LINK_LIFETIME,
                                     created_by=core.current_account()["username"])
    current_app.logger.info(f"[AUTH] {core.current_account()['username']} created a sign-in link for '{user['username']}'")
    return jsonify({
        "status": "success",
        "url": f"{core.public_base_url()}/login/link/{token}",
        "expires_in_hours": int(SIGNIN_LINK_LIFETIME.total_seconds() // 3600),
        "message": f"Sign-in link for {user['username']} created. It works once, for 3 days.",
    })


def _invite_payload(invite: dict) -> dict:
    return {key: invite.get(key) for key in ("id", "label", "download_policy", "max_uses", "uses", "joined",
                                             "created_by", "created_at", "expires_at", "revoked_at", "usable")}


@accounts_bp.route("/api/invites", methods=["GET"])
async def list_invites():
    return jsonify({"invites": [_invite_payload(invite) for invite in store.list_invites()],
                    "lifetimes": list(INVITE_LIFETIMES), "max_uses": store.MAX_INVITE_USES})


@accounts_bp.route("/api/invites", methods=["POST"])
async def create_invite():
    """An invitation link: whoever opens it can create a user account (never an administrator)."""
    data = await _json_body()
    try:
        days = int(data.get("days", 7))
        uses = int(data.get("max_uses", 1))
    except (TypeError, ValueError):
        return _error("Choose how long the link works and how many people can use it.")
    if days not in INVITE_LIFETIMES:
        return _error("Invitations work for a day, a week or a month.")
    if not 1 <= uses <= store.MAX_INVITE_USES:
        return _error(f"An invitation can be used by 1 to {store.MAX_INVITE_USES} people.")
    policy = normalize_policy(data.get("download_policy") or core.default_download_policy())
    actor = core.current_account()["username"]
    token, invite = store.create_invite(lifetime=timedelta(days=days), download_policy=policy, max_uses=uses,
                                        label=str(data.get("label") or ""), created_by=actor)
    current_app.logger.info(f"[AUTH] {actor} created an invitation ({uses} use(s), {days} day(s), {policy})")
    return jsonify({"status": "success", "url": f"{core.public_base_url()}/invite/{token}",
                    "invite": _invite_payload(invite),
                    "message": "Invitation created. Copy the link now: it isn't shown again."}), 201


@accounts_bp.route("/api/invites/<int:invite_id>", methods=["DELETE"])
async def revoke_invite(invite_id: int):
    if not store.revoke_invite(invite_id):
        return _error("Invitation not found or already withdrawn.", 404)
    return jsonify({"status": "success", "message": "Invitation withdrawn."})


@accounts_bp.route("/api/users/<int:user_id>", methods=["DELETE"])
async def delete_user(user_id: int):
    if core.current_account().get("id") == user_id:
        return _error("You can't delete your own account.")
    try:
        user = store.get_user(user_id)
        store.delete_user(user_id)
    except store.AccountError as exc:
        return _error(str(exc), 404 if "not found" in str(exc) else 400)
    return jsonify({"status": "success", "message": f"Deleted {user['username']}."})


# --------------------------------------------------------------------------- auth settings (admin)
# Providers have their own API (accounts/oauth.py) that never returns secrets.
SETTING_KEYS = tuple(key for key in core.CONFIG_DEFAULTS if key != "AUTH_OAUTH_PROVIDERS")


def _settings_payload() -> dict:
    config = current_app.config
    payload = {key: config.get(key, core.CONFIG_DEFAULTS[key]) for key in SETTING_KEYS}
    payload["AUTH_ENABLED"] = core.auth_enabled()
    payload["AUTH_PROXY_ENABLED"] = core._bool(payload["AUTH_PROXY_ENABLED"])
    payload["AUTH_PROXY_AUTO_CREATE"] = core._bool(payload["AUTH_PROXY_AUTO_CREATE"])
    payload["AUTH_DEFAULT_DOWNLOAD_POLICY"] = core.default_download_policy()
    payload["AUTH_PASSKEYS_ENABLED"] = core._bool(payload["AUTH_PASSKEYS_ENABLED"], True)
    payload["AUTH_GUEST_ENABLED"] = core._bool(payload["AUTH_GUEST_ENABLED"])
    payload["AUTH_GUEST_SHOW_STATUS"] = core.guest_sees_status()
    payload["AUTH_GUEST_ALLOW_REQUESTS"] = core.guest_can_request()
    payload["AUTH_GUEST_DOWNLOAD_POLICY"] = core.guest_download_policy()
    for key in core.GUEST_LIMIT_KEYS:
        payload[key] = core.guest_limit(key)
    payload["AUTH_USER_LIMITS"] = limits.default_limits()
    return {
        "detected_public_url": _detected_public_url(),
        "settings": payload,
        "user_count": store.count_users(),
        "admin_count": store.count_enabled_admins(),
        "pending_requests": store.count_requests("pending"),
        "your_address": request.remote_addr or "",
        "webhook_header": core.WEBHOOK_TOKEN_HEADER,
        "download_policies": [{"id": policy, "label": POLICY_LABELS[policy]} for policy in DOWNLOAD_POLICIES],
    }


@accounts_bp.route("/api/auth/settings", methods=["GET"])
async def get_auth_settings():
    return jsonify(_settings_payload())


def _detected_public_url() -> str:
    scheme = "https" if core._request_is_https() else "http"
    host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip() or request.host
    return f"{scheme}://{host}{request.root_path}"


def _validate_settings(data: dict) -> dict:
    changes: dict = {}
    if "AUTH_PASSKEYS_ENABLED" in data:
        changes["AUTH_PASSKEYS_ENABLED"] = bool(data["AUTH_PASSKEYS_ENABLED"])
    if "AUTH_PUBLIC_URL" in data:
        url = str(data["AUTH_PUBLIC_URL"] or "").strip().rstrip("/")
        parsed = urlparse(url) if url else None
        if url and (parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment):
            raise store.AccountError("The MouseSearch address must look like https://books.example.com (with any subpath).")
        changes["AUTH_PUBLIC_URL"] = url
    if "AUTH_SESSION_DAYS" in data:
        try:
            days = int(data["AUTH_SESSION_DAYS"])
        except (TypeError, ValueError):
            raise store.AccountError("Session length must be a whole number of days.")
        if not 1 <= days <= 400:
            raise store.AccountError("Session length must be between 1 and 400 days.")
        changes["AUTH_SESSION_DAYS"] = days
    for key in ("AUTH_PROXY_ENABLED", "AUTH_PROXY_AUTO_CREATE"):
        if key in data:
            changes[key] = bool(data[key])
    if "AUTH_PROXY_HEADER" in data:
        header = str(data["AUTH_PROXY_HEADER"] or "").strip()
        if not HEADER_NAME_RE.match(header):
            raise store.AccountError("The proxy header must be a plain header name such as Remote-User.")
        changes["AUTH_PROXY_HEADER"] = header
    if "AUTH_PROXY_TRUSTED_NETWORKS" in data:
        networks = core.split_list(data["AUTH_PROXY_TRUSTED_NETWORKS"])
        try:
            core.parse_networks(networks)
        except ValueError as exc:
            raise store.AccountError(str(exc))
        changes["AUTH_PROXY_TRUSTED_NETWORKS"] = ", ".join(networks)
    if "AUTH_PROXY_LOGOUT_URL" in data:
        url = str(data["AUTH_PROXY_LOGOUT_URL"] or "").strip()
        if url and not re.match(r"^https?://", url, re.IGNORECASE):
            raise store.AccountError("The proxy sign-out URL must start with http:// or https://.")
        changes["AUTH_PROXY_LOGOUT_URL"] = url
    if "AUTH_TRUSTED_ORIGINS" in data:
        changes["AUTH_TRUSTED_ORIGINS"] = ", ".join(core.split_list(data["AUTH_TRUSTED_ORIGINS"]))
    if "AUTH_DEFAULT_DOWNLOAD_POLICY" in data:
        changes["AUTH_DEFAULT_DOWNLOAD_POLICY"] = normalize_policy(data["AUTH_DEFAULT_DOWNLOAD_POLICY"])
    for key in ("AUTH_GUEST_ENABLED", "AUTH_GUEST_SHOW_STATUS", "AUTH_GUEST_ALLOW_REQUESTS"):
        if key in data:
            changes[key] = bool(data[key])
    if "AUTH_GUEST_DOWNLOAD_POLICY" in data:
        policy = str(data["AUTH_GUEST_DOWNLOAD_POLICY"] or "").strip().lower()
        if policy not in core.GUEST_DOWNLOAD_POLICIES:
            raise store.AccountError("Guest downloads must be off, freeleech only, or unrestricted.")
        changes["AUTH_GUEST_DOWNLOAD_POLICY"] = policy
    for key, what in zip(core.GUEST_LIMIT_KEYS, ("searches", "requests", "downloads")):
        if key not in data:
            continue
        try:
            limit = int(data[key])
        except (TypeError, ValueError):
            raise store.AccountError(f"Guest {what} per hour must be a whole number (0 for no limit).")
        if not 0 <= limit <= core.GUEST_LIMIT_MAX:
            raise store.AccountError(f"Guest {what} per hour must be between 0 and {core.GUEST_LIMIT_MAX}.")
        changes[key] = limit

    if "AUTH_USER_LIMITS" in data:
        try:
            changes["AUTH_USER_LIMITS"] = limits.normalize(data["AUTH_USER_LIMITS"])
        except limits.LimitError as exc:
            raise store.AccountError(f"Limits for users: {exc}")
    proxy_on = changes.get("AUTH_PROXY_ENABLED", core._bool(current_app.config.get("AUTH_PROXY_ENABLED")))
    networks = changes.get("AUTH_PROXY_TRUSTED_NETWORKS", current_app.config.get("AUTH_PROXY_TRUSTED_NETWORKS"))
    if proxy_on and not core.split_list(networks):
        raise store.AccountError(
            "List your reverse proxy's address under trusted proxies, otherwise anyone could send the header."
        )
    return changes


@accounts_bp.route("/api/auth/settings", methods=["POST"])
async def save_auth_settings():
    """Change sign-in settings. Turning sign-in on needs an administrator to sign in as.

    ``admin_username`` / ``admin_password`` either create that administrator or
    must match an existing one; the browser making the change is then signed
    in as them, so turning sign-in on never locks out the person doing it.
    """
    if _save_settings is None:
        return _error("Settings storage is not available.", 500)
    data = await _json_body()
    try:
        changes = _validate_settings(data)
    except store.AccountError as exc:
        return _error(str(exc))

    sign_in_as = None
    if "AUTH_ENABLED" in data:
        enable = bool(data["AUTH_ENABLED"])
        if enable and not core.auth_enabled():
            username = str(data.get("admin_username") or "").strip()
            password = str(data.get("admin_password") or "")
            if not username or not password:
                return _error("Enter the administrator username and password you'll sign in with.")
            existing = store.get_user_by_username(username)
            if existing is None:
                try:
                    password_hash = await asyncio.to_thread(store.hash_password, store.validate_password(password))
                    sign_in_as = store.create_user(username, password_hash=password_hash, role=ROLE_ADMIN,
                                                   download_policy="unrestricted")
                except store.AccountError as exc:
                    return _error(str(exc))
            else:
                sign_in_as = await asyncio.to_thread(store.verify_credentials, username, password)
                if sign_in_as is None or sign_in_as["role"] != ROLE_ADMIN:
                    return _error(f"'{username}' already exists; enter its password (it must be an administrator).", 403)
        elif not enable and core.auth_enabled():
            current_app.logger.warning(f"[AUTH] Sign-in turned off by {core.current_account().get('username')}")
        changes["AUTH_ENABLED"] = enable
        if enable:
            changes["AUTH_WEBHOOK_TOKEN"] = core.ensure_webhook_token(dict(current_app.config))

    auth_on = changes.get("AUTH_ENABLED", core.auth_enabled())
    if changes.get("AUTH_GUEST_ENABLED") and not auth_on:
        return _error("Turn on sign-in first: guest access is for people who aren't signed in.")
    if changes.get("AUTH_GUEST_ENABLED") and not core._bool(current_app.config.get("AUTH_GUEST_ENABLED")):
        current_app.logger.warning(
            f"[AUTH] Guest access turned on by {core.current_account().get('username')}: "
            "anyone who can reach MouseSearch can now search MyAnonaMouse through this account."
        )
    actor = core.current_account().get("username")
    if changes.get("AUTH_GUEST_ALLOW_REQUESTS") and not core.guest_can_request():
        current_app.logger.warning(f"[AUTH] Guest requests turned on by {actor}.")
    if changes.get("AUTH_GUEST_DOWNLOAD_POLICY") and changes["AUTH_GUEST_DOWNLOAD_POLICY"] != core.guest_download_policy():
        current_app.logger.warning(
            f"[AUTH] Guest downloads ({changes['AUTH_GUEST_DOWNLOAD_POLICY']}) turned on by {actor}: "
            "anyone who can reach MouseSearch can now add torrents to the torrent client."
        )

    if data.get("regenerate_webhook_token"):
        changes["AUTH_WEBHOOK_TOKEN"] = core.ensure_webhook_token({})

    await _save_settings(changes)
    if sign_in_as is not None:
        core.start_session(sign_in_as)
        current_app.logger.info(f"[AUTH] Sign-in turned on; '{sign_in_as['username']}' signed in")
    payload = _settings_payload()
    payload["status"] = "success"
    payload["message"] = "Sign-in settings saved."
    payload["account"] = core.client_account_payload(core.current_account_or_none() if sign_in_as is None else sign_in_as)
    return jsonify(payload)
