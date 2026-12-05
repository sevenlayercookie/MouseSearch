"""Passkeys (WebAuthn), using py_webauthn for every ceremony.

Passkeys are discoverable credentials, so signing in needs no username: the
browser offers the passkeys it has for this site and the credential says
whose it is. User verification (biometrics or a PIN) is required, which is
what makes a passkey a complete sign-in on its own.

Challenges live server-side for five minutes and are used once. Browsers only
allow WebAuthn on HTTPS (or http://localhost), and a passkey belongs to the
host name it was created on (see ``core.webauthn_rp_id``).
"""
from __future__ import annotations

import json
import secrets
import time
from typing import Any

from quart import Blueprint, current_app, g, jsonify, request
from webauthn import (
    base64url_to_bytes,
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import bytes_to_base64url, parse_authentication_credential_json
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    AuthenticatorTransport,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from . import core, store

passkeys_bp = Blueprint("passkeys", __name__)

CEREMONY_TTL_SECONDS = 300
MAX_CEREMONIES = 1000
_ceremonies: dict[str, dict[str, Any]] = {}


def _error(message: str, status: int = 400):
    return jsonify({"status": "error", "error": message, "message": message}), status


def _start_ceremony(kind: str, challenge: bytes, **extra) -> str:
    now = time.monotonic()
    for key in [k for k, v in _ceremonies.items() if v["expires"] < now]:
        _ceremonies.pop(key, None)
    while len(_ceremonies) >= MAX_CEREMONIES:
        _ceremonies.pop(next(iter(_ceremonies)))
    ceremony_id = secrets.token_urlsafe(24)
    _ceremonies[ceremony_id] = {
        "kind": kind,
        "challenge": challenge,
        "rp_id": core.webauthn_rp_id(),
        "origin": core.public_origin(),
        "expires": now + CEREMONY_TTL_SECONDS,
        **extra,
    }
    return ceremony_id


def _take_ceremony(ceremony_id, kind: str) -> dict | None:
    ceremony = _ceremonies.pop(str(ceremony_id or ""), None)
    if ceremony is None or ceremony["kind"] != kind or ceremony["expires"] < time.monotonic():
        return None
    return ceremony


def _transports(values) -> list[AuthenticatorTransport]:
    result = []
    for value in values or []:
        try:
            result.append(AuthenticatorTransport(value))
        except ValueError:
            continue
    return result


def _options_response(options, ceremony_id: str):
    return current_app.response_class(
        json.dumps({"ceremony": ceremony_id, "options": json.loads(options_to_json(options))}),
        mimetype="application/json",
    )


def _disabled_response():
    if not core.passkeys_enabled():
        return _error("Passkeys are turned off.", 404)
    return None


def public_passkey(item: dict) -> dict:
    return {
        "id": item["credential_id"],
        "name": item["name"],
        "created_at": item["created_at"],
        "last_used_at": item["last_used_at"],
        "synced": item["backed_up"],
    }


# --------------------------------------------------------------------------- registration (signed in)
@passkeys_bp.route("/api/account/passkeys/register/options", methods=["POST"])
async def register_options():
    if (disabled := _disabled_response()) is not None:
        return disabled
    account = core.current_account()
    if account.get("implicit"):
        return _error("Turn on sign-in before adding passkeys.")
    options = generate_registration_options(
        rp_id=core.webauthn_rp_id(),
        rp_name="MouseSearch",
        user_id=store.webauthn_handle(account["id"]),
        user_name=account["username"],
        user_display_name=account.get("display_name") or account["username"],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        exclude_credentials=[
            PublicKeyCredentialDescriptor(
                id=base64url_to_bytes(item["credential_id"]), transports=_transports(item["transports"])
            )
            for item in store.list_passkeys(account["id"])
        ],
    )
    ceremony_id = _start_ceremony("register", options.challenge, user_id=account["id"])
    return _options_response(options, ceremony_id)


@passkeys_bp.route("/api/account/passkeys/register/verify", methods=["POST"])
async def register_verify():
    if (disabled := _disabled_response()) is not None:
        return disabled
    account = core.current_account()
    data = await request.get_json(silent=True) or {}
    ceremony = _take_ceremony(data.get("ceremony"), "register")
    if ceremony is None or ceremony["user_id"] != account.get("id"):
        return _error("That passkey request expired. Try again.")
    try:
        verified = verify_registration_response(
            credential=data.get("credential") or {},
            expected_challenge=ceremony["challenge"],
            expected_rp_id=ceremony["rp_id"],
            expected_origin=ceremony["origin"],
            require_user_verification=True,
        )
    except (InvalidRegistrationResponse, ValueError, KeyError, TypeError) as exc:
        current_app.logger.warning(f"[AUTH] Passkey registration failed for '{account['username']}': {exc}")
        return _error("Your browser's passkey response couldn't be verified.")
    transports = (data.get("credential") or {}).get("response", {}).get("transports") or []
    try:
        item = store.add_passkey(
            account["id"],
            credential_id=bytes_to_base64url(verified.credential_id),
            public_key=verified.credential_public_key,
            sign_count=verified.sign_count,
            transports=[t for t in transports if isinstance(t, str)],
            name=str(data.get("name") or "").strip() or _default_name(),
            backed_up=verified.credential_backed_up,
        )
    except store.AccountError as exc:
        return _error(str(exc), 409)
    current_app.logger.info(f"[AUTH] '{account['username']}' added passkey '{item['name']}'")
    return jsonify({"status": "success", "message": f"Added passkey '{item['name']}'.", "passkey": public_passkey(item)})


def _default_name() -> str:
    agent = request.headers.get("User-Agent", "")
    for marker, label in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Mac OS", "Mac"),
                          ("Windows", "Windows"), ("Linux", "Linux")):
        if marker in agent:
            return f"Passkey on {label}"
    return "Passkey"


@passkeys_bp.route("/api/account/passkeys/<path:credential_id>", methods=["DELETE"])
async def delete_passkey(credential_id: str):
    account = core.current_account()
    if account.get("implicit"):
        return _error("Turn on sign-in first.")
    if store.get_passkey(credential_id) is None or store.get_passkey(credential_id)["user_id"] != account["id"]:
        return _error("Passkey not found.", 404)
    remaining = [m for m in core.sign_in_methods_for(account["id"]) if not m.startswith("passkey:")]
    if not remaining and store.count_passkeys(account["id"]) <= 1:
        return _error("That's your only way to sign in. Add a password or another passkey first.", 409)
    store.delete_passkey(account["id"], credential_id)
    return jsonify({"status": "success", "message": "Passkey removed."})


# --------------------------------------------------------------------------- sign in (public)
@passkeys_bp.route("/passkey/login/options", methods=["POST"])
async def login_options():
    if (disabled := _disabled_response()) is not None:
        return disabled
    options = generate_authentication_options(
        rp_id=core.webauthn_rp_id(),
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return _options_response(options, _start_ceremony("login", options.challenge))


@passkeys_bp.route("/passkey/login/verify", methods=["POST"])
async def login_verify():
    if (disabled := _disabled_response()) is not None:
        return disabled
    ip = request.remote_addr or ""
    # Throttled by address only: a bad passkey names no user, and one shared name would let
    # anyone lock everybody out of passkey sign-in.
    if core.login_throttle.retry_after(ip, None):
        return _error("Too many failed sign-in attempts. Try again later.", 429)
    data = await request.get_json(silent=True) or {}
    ceremony = _take_ceremony(data.get("ceremony"), "login")
    failure = _error("That passkey isn't registered with MouseSearch, or the request expired. Try again.", 401)
    if ceremony is None:
        return failure
    try:
        credential = parse_authentication_credential_json(data.get("credential") or {})
    except Exception:
        core.login_throttle.failed(ip, None)
        return failure
    passkey = store.get_passkey(bytes_to_base64url(credential.raw_id))
    user = store.get_user(passkey["user_id"]) if passkey else None
    # A discoverable credential also names its user; it must be the passkey's owner.
    handle = credential.response.user_handle
    handle_owner = store.user_by_webauthn_handle(handle) if handle else user
    if user is None or handle_owner is None or handle_owner["id"] != user["id"]:
        core.login_throttle.failed(ip, None)
        return failure
    if not user["enabled"]:
        return _error(f"The MouseSearch account '{user['username']}' is disabled.", 403)
    try:
        verified = verify_authentication_response(
            credential=credential,
            expected_challenge=ceremony["challenge"],
            expected_rp_id=ceremony["rp_id"],
            expected_origin=ceremony["origin"],
            credential_public_key=passkey["public_key"],
            credential_current_sign_count=passkey["sign_count"],
            require_user_verification=True,
        )
    except InvalidAuthenticationResponse as exc:
        core.login_throttle.failed(ip, None)
        current_app.logger.warning(f"[AUTH] Passkey sign-in failed for '{user['username']}' from {ip}: {exc}")
        return failure
    store.record_passkey_use(passkey["credential_id"], verified.new_sign_count)
    core.start_session(user)
    current_app.logger.info(f"[AUTH] '{user['username']}' signed in with a passkey from {ip}")
    return jsonify({"status": "success", "next": core.safe_next_path(data.get("next")),
                    "account": core.client_account_payload(user)})
