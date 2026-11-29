"""Sign in with an external account: any OpenID Connect or OAuth 2 provider.

Presets fill in Google, Microsoft, Apple, Facebook and GitHub; "OpenID
Connect" covers everything with a discovery document (Authentik, Keycloak,
Authelia, GitLab, …) and "OAuth 2" covers the rest with configurable
endpoints and field names.

The authorization-code flow is built from Authlib's protocol helpers (grant
URI, PKCE) and ID tokens are verified with joserfc (signature against the
provider's JWKS, issuer, audience, expiry and nonce). HTTP goes through
httpx like the rest of the app.

An external account signs in to the MouseSearch account it is linked to.
Users link one from their account menu while signed in; optionally an
administrator lets a provider create accounts automatically, but only for
verified email addresses on an allowlist.

Flow: ``start`` -> provider -> ``callback`` (GET, or POST for Apple's
form_post, so it skips the same-origin check) -> ``finish``. ``finish`` runs
as a top-level GET, where the SameSite=Lax browser-binding cookie set by
``start`` is always sent, and checks it so a sign-in can only complete in
the browser that began it.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx
from authlib.common.security import generate_token
from authlib.oauth2.rfc6749.parameters import prepare_grant_uri
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import ECKey, KeySet
from quart import Blueprint, current_app, jsonify, redirect, request

from . import core, store
from .permissions import ROLE_USER

oauth_bp = Blueprint("oauth", __name__)

PROVIDER_PREFIX = "oauth:"
BROWSER_COOKIE = "mousesearch_oauth"
FLOW_TTL_SECONDS = 600
RESULT_TTL_SECONDS = 120
METADATA_TTL_SECONDS = 3600
ID_TOKEN_ALGORITHMS = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
PROVIDER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None  # tests swap in a mock transport

PRESETS: dict[str, dict[str, Any]] = {
    "google": {
        "type": "oidc", "name": "Google", "icon": "google",
        "issuer": "https://accounts.google.com", "scopes": "openid email profile",
    },
    "microsoft": {
        "type": "oidc", "name": "Microsoft", "icon": "microsoft",
        "issuer": "https://login.microsoftonline.com/{tenant}/v2.0", "tenant": "common",
        "scopes": "openid email profile",
    },
    "apple": {
        # Apple signs its client secret with your key and posts the result back.
        "type": "oidc", "name": "Apple", "icon": "apple",
        "issuer": "https://appleid.apple.com", "scopes": "openid email",
        "response_mode": "form_post", "pkce": False,
    },
    "facebook": {
        "type": "oauth2", "name": "Facebook", "icon": "facebook",
        "authorize_url": "https://www.facebook.com/dialog/oauth",
        "token_url": "https://graph.facebook.com/oauth/access_token",
        "userinfo_url": "https://graph.facebook.com/me?fields=id,name,email",
        "scopes": "public_profile email", "subject_field": "id", "email_field": "email", "name_field": "name",
        "trust_email": True, "pkce": False,
    },
    "github": {
        "type": "oauth2", "name": "GitHub", "icon": "github",
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "userinfo_url": "https://api.github.com/user",
        "scopes": "read:user user:email", "subject_field": "id", "email_field": "email",
        "name_field": "name", "username_field": "login",
    },
    "oidc": {"type": "oidc", "name": "", "icon": "box-arrow-in-right", "issuer": "", "scopes": "openid email profile"},
    "oauth2": {
        "type": "oauth2", "name": "", "icon": "box-arrow-in-right", "scopes": "",
        "subject_field": "id", "email_field": "email", "name_field": "name",
    },
}
PROVIDER_DEFAULTS: dict[str, Any] = {
    "id": "", "preset": "oidc", "type": "oidc", "name": "", "icon": "box-arrow-in-right", "enabled": True,
    "client_id": "", "client_secret": "", "issuer": "", "tenant": "", "scopes": "",
    "authorize_url": "", "token_url": "", "userinfo_url": "",
    "subject_field": "sub", "email_field": "email", "email_verified_field": "", "name_field": "name",
    "username_field": "", "trust_email": False, "token_auth": "post", "pkce": True, "response_mode": "",
    "apple_team_id": "", "apple_key_id": "", "apple_private_key": "",
    "auto_create": False, "allowed_emails": "",
}
SECRET_FIELDS = ("client_secret", "apple_private_key")
ICON_RE = re.compile(r"^[a-z0-9-]{1,40}$")

_flows: dict[str, dict[str, Any]] = {}
_results: dict[str, dict[str, Any]] = {}
_metadata_cache: dict[str, tuple[float, dict]] = {}
_jwks_cache: dict[str, tuple[float, KeySet]] = {}


class OAuthError(Exception):
    """A sign-in could not complete; the message is safe to show."""


class ProviderConfigError(ValueError):
    """A provider definition is invalid (HTTP 400 in the admin API)."""


# --------------------------------------------------------------------------- configuration
def _raw_providers() -> list:
    value = current_app.config.get("AUTH_OAUTH_PROVIDERS") or []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            current_app.logger.error("[AUTH] AUTH_OAUTH_PROVIDERS is not valid JSON; ignoring it.")
            return []
    return value if isinstance(value, list) else []


def configured_providers() -> list[dict]:
    providers = []
    for raw in _raw_providers():
        try:
            providers.append(normalize_provider(raw))
        except ProviderConfigError as exc:
            current_app.logger.error(f"[AUTH] Ignoring sign-in provider {raw.get('id') if isinstance(raw, dict) else raw!r}: {exc}")
    return providers


def get_provider(provider_id: str, *, enabled_only: bool = True) -> dict | None:
    for provider in configured_providers():
        if provider["id"] == provider_id and (provider["enabled"] or not enabled_only):
            return provider
    return None


def _text(value, limit: int = 2048) -> str:
    return str(value or "").strip()[:limit]


def _check_url(value: str, label: str, *, required: bool = True) -> str:
    if not value:
        if required:
            raise ProviderConfigError(f"{label} is required.")
        return ""
    parsed = urlparse(value)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ProviderConfigError(f"{label} must be a full http(s) URL.")
    return value


def normalize_provider(raw: dict, existing: dict | None = None) -> dict:
    """Validate a provider definition, filling in its preset's defaults.

    Blank secrets keep ``existing``'s, so the admin UI never needs to read them back.
    """
    if not isinstance(raw, dict):
        raise ProviderConfigError("A provider must be an object.")
    preset_name = _text(raw.get("preset") or (existing or {}).get("preset") or "oidc", 32)
    if preset_name not in PRESETS:
        raise ProviderConfigError(f"Unknown provider type '{preset_name}'.")
    provider = {**PROVIDER_DEFAULTS, **PRESETS[preset_name], "preset": preset_name}
    for key in PROVIDER_DEFAULTS:
        if key in raw and raw[key] is not None and key not in ("preset", "type"):
            provider[key] = raw[key]
    if preset_name not in ("oidc", "oauth2"):
        # Presets pin their endpoints; only the credentials and options change.
        for key in ("type", "issuer", "authorize_url", "token_url", "userinfo_url", "subject_field", "email_field",
                    "name_field", "username_field", "trust_email", "response_mode", "pkce", "token_auth"):
            provider[key] = PRESETS[preset_name].get(key, PROVIDER_DEFAULTS[key])

    provider["id"] = _text(provider["id"], 32).lower()
    if not PROVIDER_ID_RE.match(provider["id"]):
        raise ProviderConfigError("The provider id must be 1-32 lowercase letters, numbers or dashes.")
    provider["name"] = _text(provider["name"], 60) or PRESETS[preset_name]["name"] or provider["id"]
    provider["icon"] = _text(provider["icon"], 40) if ICON_RE.match(_text(provider["icon"], 40)) else "box-arrow-in-right"
    for key in ("enabled", "trust_email", "pkce", "auto_create"):
        provider[key] = core._bool(provider[key])
    for key in ("client_id", "scopes", "subject_field", "email_field", "email_verified_field", "name_field",
                "username_field", "apple_team_id", "apple_key_id", "tenant", "allowed_emails"):
        provider[key] = _text(provider[key])
    provider["token_auth"] = "basic" if provider["token_auth"] == "basic" else "post"
    for secret in SECRET_FIELDS:
        provider[secret] = str(provider[secret] or "").strip() or str((existing or {}).get(secret) or "")

    if not provider["client_id"]:
        raise ProviderConfigError("The client ID is required.")
    if provider["type"] == "oidc":
        provider["issuer"] = _check_url(_text(provider["issuer"]).rstrip("/"), "The issuer URL")
        if "openid" not in provider["scopes"].split():
            provider["scopes"] = f"openid {provider['scopes']}".strip()
    else:
        provider["authorize_url"] = _check_url(_text(provider["authorize_url"]), "The authorization URL")
        provider["token_url"] = _check_url(_text(provider["token_url"]), "The token URL")
        provider["userinfo_url"] = _check_url(_text(provider["userinfo_url"]), "The user info URL")
        if not provider["subject_field"]:
            raise ProviderConfigError("Say which user-info field holds the account id.")
    if preset_name == "apple":
        if not (provider["apple_team_id"] and provider["apple_key_id"] and provider["apple_private_key"]):
            raise ProviderConfigError("Apple needs your Team ID, Key ID and the .p8 private key.")
        try:
            ECKey.import_key(provider["apple_private_key"])
        except Exception:
            raise ProviderConfigError("The Apple private key must be the contents of the .p8 file.")
    elif not provider["client_secret"]:
        raise ProviderConfigError("The client secret is required.")
    return provider


def admin_view(provider: dict) -> dict:
    view = {key: value for key, value in provider.items() if key not in SECRET_FIELDS}
    view["client_secret_set"] = bool(provider["client_secret"])
    view["apple_private_key_set"] = bool(provider["apple_private_key"])
    view["redirect_uri"] = redirect_uri(provider)
    return view


def login_view(provider: dict) -> dict:
    return {"id": provider["id"], "name": provider["name"], "icon": provider["icon"]}


def redirect_uri(provider: dict) -> str:
    return f"{core.public_base_url()}/auth/oauth/{provider['id']}/callback"


# --------------------------------------------------------------------------- provider metadata
def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=15.0, transport=HTTP_TRANSPORT, headers={"User-Agent": "MouseSearch"})


def _issuer_url(provider: dict) -> str:
    return provider["issuer"].replace("{tenant}", provider.get("tenant") or "common")


async def _get_json(url: str, **kwargs) -> Any:
    async with _http() as client:
        response = await client.get(url, **kwargs)
    if response.status_code >= 400:
        raise OAuthError(f"{urlparse(url).netloc} answered HTTP {response.status_code}.")
    try:
        return response.json()
    except ValueError:
        raise OAuthError(f"{urlparse(url).netloc} did not answer with JSON.")


async def provider_metadata(provider: dict) -> dict:
    """Endpoints for ``provider``: from OIDC discovery, or its configured URLs."""
    if provider["type"] != "oidc":
        return {
            "authorization_endpoint": provider["authorize_url"],
            "token_endpoint": provider["token_url"],
            "userinfo_endpoint": provider["userinfo_url"],
        }
    issuer = _issuer_url(provider)
    cached = _metadata_cache.get(issuer)
    if cached and time.monotonic() - cached[0] < METADATA_TTL_SECONDS:
        return cached[1]
    document = await _get_json(f"{issuer}/.well-known/openid-configuration")
    for key in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(document, dict) or not document.get(key):
            raise OAuthError(f"The provider's discovery document has no {key}.")
    _metadata_cache[issuer] = (time.monotonic(), document)
    return document


async def _jwks(uri: str, *, refresh: bool = False) -> KeySet:
    cached = _jwks_cache.get(uri)
    if cached and not refresh and time.monotonic() - cached[0] < METADATA_TTL_SECONDS:
        return cached[1]
    keys = KeySet.import_key_set(await _get_json(uri))
    _jwks_cache[uri] = (time.monotonic(), keys)
    return keys


def apple_client_secret(provider: dict) -> str:
    """Apple's client secret: a short-lived ES256 JWT signed with your .p8 key."""
    now = int(time.time())
    return jwt.encode(
        {"alg": "ES256", "kid": provider["apple_key_id"]},
        {"iss": provider["apple_team_id"], "iat": now, "exp": now + 300,
         "aud": "https://appleid.apple.com", "sub": provider["client_id"]},
        ECKey.import_key(provider["apple_private_key"]),
        algorithms=["ES256"],
    )


# --------------------------------------------------------------------------- the exchange
async def verify_id_token(provider: dict, metadata: dict, id_token: str, nonce: str) -> dict:
    algorithms = [a for a in metadata.get("id_token_signing_alg_values_supported") or ["RS256"]
                  if a in ID_TOKEN_ALGORITHMS] or ["RS256"]
    try:
        token = jwt.decode(id_token, await _jwks(metadata["jwks_uri"]), algorithms=algorithms)
    except JoseError:
        try:  # the provider may have rotated its keys
            token = jwt.decode(id_token, await _jwks(metadata["jwks_uri"], refresh=True), algorithms=algorithms)
        except JoseError as exc:
            raise OAuthError(f"The provider's ID token signature didn't verify ({exc.error}).")
    claims = token.claims
    issuer = metadata["issuer"]
    if "{tenantid}" in issuer:  # Microsoft's multi-tenant endpoints
        issuer = issuer.replace("{tenantid}", str(claims.get("tid") or ""))
    registry = jwt.JWTClaimsRegistry(
        leeway=120,
        iss={"essential": True, "value": issuer},
        sub={"essential": True},
        aud={"essential": True, "value": provider["client_id"]},
        exp={"essential": True},
        nonce={"essential": True, "value": nonce},
    )
    try:
        registry.validate(claims)
    except JoseError as exc:
        detail = f"{exc.error}: {exc.description}" if exc.description else exc.error
        raise OAuthError(f"The provider's ID token was rejected ({detail}).")
    audience = claims.get("aud")
    if isinstance(audience, list) and len(audience) > 1 and claims.get("azp") != provider["client_id"]:
        raise OAuthError("The provider's ID token was issued to a different application.")
    return claims


def _field(data: dict, path: str):
    value: Any = data
    for part in [p for p in (path or "").split(".") if p]:
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _truthy(value) -> bool:
    return value is True or str(value).strip().lower() in ("true", "1", "yes")


async def exchange_code(provider: dict, flow: dict, code: str) -> dict:
    """Trade the authorization code for the user's identity:
    ``{"subject", "email", "email_verified", "name", "username"}``."""
    metadata = await provider_metadata(provider)
    data = {"grant_type": "authorization_code", "code": code, "redirect_uri": flow["redirect_uri"]}
    if provider["pkce"]:
        data["code_verifier"] = flow["code_verifier"]
    secret = apple_client_secret(provider) if provider["preset"] == "apple" else provider["client_secret"]
    auth = None
    if provider["token_auth"] == "basic":
        auth = (provider["client_id"], secret)
    else:
        data.update(client_id=provider["client_id"], client_secret=secret)
    async with _http() as client:
        response = await client.post(metadata["token_endpoint"], data=data, auth=auth,
                                     headers={"Accept": "application/json"})
    try:
        token = response.json()
    except ValueError:
        token = {}
    if response.status_code >= 400 or not isinstance(token, dict) or token.get("error"):
        detail = (token or {}).get("error_description") or (token or {}).get("error") or f"HTTP {response.status_code}"
        raise OAuthError(f"The provider refused the sign-in: {detail}")
    access_token = token.get("access_token")

    if provider["type"] == "oidc":
        if not token.get("id_token"):
            raise OAuthError("The provider didn't return an ID token.")
        claims = await verify_id_token(provider, metadata, token["id_token"], flow["nonce"])
        identity = {
            "subject": str(claims["sub"]),
            "email": str(claims.get("email") or ""),
            "email_verified": _truthy(claims.get("email_verified")),
            "name": str(claims.get("name") or ""),
            "username": str(claims.get("preferred_username") or ""),
        }
        if not identity["email"] and access_token and metadata.get("userinfo_endpoint"):
            info = await _get_json(metadata["userinfo_endpoint"], headers={"Authorization": f"Bearer {access_token}"})
            if isinstance(info, dict) and str(info.get("sub")) == identity["subject"]:
                identity["email"] = str(info.get("email") or "")
                identity["email_verified"] = _truthy(info.get("email_verified"))
                identity["name"] = identity["name"] or str(info.get("name") or "")
        return identity

    if not access_token:
        raise OAuthError("The provider didn't return an access token.")
    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    info = await _get_json(metadata["userinfo_endpoint"], headers=headers)
    if not isinstance(info, dict):
        raise OAuthError("The provider's user info wasn't an object.")
    subject = _field(info, provider["subject_field"])
    if subject in (None, ""):
        raise OAuthError(f"The provider's user info has no '{provider['subject_field']}' field.")
    email = str(_field(info, provider["email_field"]) or "") if provider["email_field"] else ""
    if provider["trust_email"]:
        verified = bool(email)
    elif provider["email_verified_field"]:
        verified = bool(email) and _truthy(_field(info, provider["email_verified_field"]))
    else:
        verified = False
    if provider["preset"] == "github":
        # GitHub's /user email is just the public one; ask for the verified primary.
        emails = await _get_json("https://api.github.com/user/emails", headers=headers)
        primary = next((e for e in emails or [] if isinstance(e, dict) and e.get("primary") and e.get("verified")), None)
        email, verified = (str(primary["email"]), True) if primary else (email, False)
    return {
        "subject": str(subject),
        "email": email,
        "email_verified": verified,
        "name": str(_field(info, provider["name_field"]) or "") if provider["name_field"] else "",
        "username": str(_field(info, provider["username_field"]) or "") if provider["username_field"] else "",
    }


# --------------------------------------------------------------------------- matching accounts
def email_allowed(provider: dict, email: str) -> bool:
    """Whether ``email`` may get an automatic account: exact addresses, ``@domain`` or ``*``."""
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False
    for entry in core.split_list(provider["allowed_emails"].lower()):
        if entry == "*" or entry == email or (entry.startswith("@") and email.endswith(entry)):
            return True
    return False


def _unique_username(identity: dict) -> str:
    candidates = [identity.get("username"), (identity.get("email") or "").split("@")[0], identity.get("name")]
    for candidate in candidates:
        base = re.sub(r"[^A-Za-z0-9._@+-]", "", str(candidate or "").replace(" ", "."))
        base = re.sub(r"^[^A-Za-z0-9]+", "", base)[:56]
        if not base:
            continue
        for suffix in [""] + [str(n) for n in range(2, 100)]:
            name = f"{base}{suffix}"
            if store.get_user_by_username(name) is None:
                return name
    return f"user{generate_token(6).lower()}"


def identity_label(identity: dict) -> str:
    return identity.get("email") or identity.get("username") or identity.get("name") or identity["subject"]


# --------------------------------------------------------------------------- the flow
def _prune(table: dict) -> None:
    now = time.monotonic()
    for key in [k for k, v in table.items() if v["expires"] < now]:
        table.pop(key, None)


def _browser_hash(value: str) -> str:
    return hashlib.sha256(str(value or "").encode()).hexdigest()


async def _login_error(message: str, status: int = 400):
    from .routes import render_login_page  # routes imports this module
    return await render_login_page(error=message, status=status)


def _notice_redirect(notice: str):
    return redirect(f"{request.root_path}/?notice={notice}")


@oauth_bp.route("/auth/oauth/<provider_id>/start", methods=["GET"])
async def start(provider_id: str):
    if not core.auth_enabled():
        return redirect(f"{request.root_path}/")
    provider = get_provider(provider_id)
    if provider is None:
        return await _login_error("That sign-in option isn't available.", 404)
    intent = "link" if request.args.get("intent") == "link" else "login"
    invite_token = str(request.args.get("invite") or "")
    if invite_token:
        if store.find_invite(invite_token) is None:
            return await _login_error("That invitation has expired or was already used. Ask for a new one.", 410)
        intent = "invite"
    account = core.current_account_or_none()
    if intent == "link" and (not core.is_signed_in(account) or account.get("implicit")):
        return redirect(core.login_url())
    try:
        metadata = await provider_metadata(provider)
    except OAuthError as exc:
        current_app.logger.error(f"[AUTH] {provider['name']} sign-in unavailable: {exc}")
        return await _login_error(f"{provider['name']} sign-in is unavailable right now: {exc}", 502)

    _prune(_flows)
    state, nonce, verifier = generate_token(40), generate_token(40), generate_token(64)
    browser_key = request.cookies.get(BROWSER_COOKIE) or generate_token(40)
    _flows[state] = {
        "provider": provider["id"],
        "intent": intent,
        "user_id": account["id"] if intent == "link" else None,
        "invite": invite_token if intent == "invite" else "",
        "next": core.safe_next_path(request.args.get("next")),
        "nonce": nonce,
        "code_verifier": verifier,
        "redirect_uri": redirect_uri(provider),
        "browser": _browser_hash(browser_key),
        "expires": time.monotonic() + FLOW_TTL_SECONDS,
    }
    extra: dict[str, str] = {}
    if provider["type"] == "oidc":
        extra["nonce"] = nonce
    if provider["pkce"]:
        extra.update(code_challenge=create_s256_code_challenge(verifier), code_challenge_method="S256")
    if provider["response_mode"]:
        extra["response_mode"] = provider["response_mode"]
    url = prepare_grant_uri(
        metadata["authorization_endpoint"], provider["client_id"], "code",
        redirect_uri=_flows[state]["redirect_uri"], scope=provider["scopes"] or None, state=state, **extra,
    )
    response = redirect(url)
    response.set_cookie(
        BROWSER_COOKIE, browser_key, max_age=FLOW_TTL_SECONDS, httponly=True, samesite="Lax",
        secure=core._request_is_https(), path="/",
    )
    return response


@oauth_bp.route("/auth/oauth/<provider_id>/callback", methods=["GET", "POST"])
async def callback(provider_id: str):
    params = dict(request.args)
    if request.method == "POST":
        params.update((await request.form).to_dict())
    flow = _flows.pop(str(params.get("state") or ""), None)
    if flow is None or flow["expires"] < time.monotonic() or flow["provider"] != provider_id:
        return await _login_error("That sign-in took too long or was already used. Please try again.")
    provider = get_provider(provider_id)
    if provider is None:
        return await _login_error("That sign-in option isn't available.", 404)
    if params.get("error"):
        detail = params.get("error_description") or params.get("error")
        if params.get("error") in ("access_denied", "user_cancelled_authorize"):
            detail = "Sign-in was cancelled."
        return await _login_error(f"{provider['name']}: {detail}")
    if not params.get("code"):
        return await _login_error(f"{provider['name']} didn't send an authorization code.")
    try:
        identity = await exchange_code(provider, flow, str(params["code"]))
    except (OAuthError, httpx.HTTPError) as exc:
        current_app.logger.warning(f"[AUTH] {provider['name']} sign-in failed: {exc}")
        return await _login_error(f"{provider['name']} sign-in failed: {exc}", 502)
    if not identity["name"] and params.get("user"):
        try:  # Apple sends the name once, on first sign-in, beside the code
            name = json.loads(params["user"]).get("name") or {}
            identity["name"] = " ".join(filter(None, [name.get("firstName"), name.get("lastName")]))
        except (ValueError, AttributeError):
            pass

    _prune(_results)
    ticket = generate_token(40)
    _results[ticket] = {"flow": flow, "identity": identity, "expires": time.monotonic() + RESULT_TTL_SECONDS}
    return redirect(f"{request.root_path}/auth/oauth/finish?ticket={ticket}", 303)


@oauth_bp.route("/auth/oauth/finish", methods=["GET"])
async def finish():
    result = _results.pop(str(request.args.get("ticket") or ""), None)
    if result is None or result["expires"] < time.monotonic():
        return await _login_error("That sign-in took too long or was already used. Please try again.")
    flow, identity = result["flow"], result["identity"]
    if not hmac.compare_digest(_browser_hash(request.cookies.get(BROWSER_COOKIE, "")), flow["browser"]):
        return await _login_error("Finish signing in in the same browser you started in.", 403)
    provider = get_provider(flow["provider"])
    if provider is None:
        return await _login_error("That sign-in option isn't available.", 404)
    provider_key = PROVIDER_PREFIX + provider["id"]
    label = identity_label(identity)

    if flow["intent"] == "link":
        account = core.current_account_or_none()
        if not core.is_signed_in(account) or account.get("id") != flow["user_id"]:
            return await _login_error("Sign in again, then link your account from the account menu.", 403)
        owner = store.find_identity_user(provider_key, identity["subject"])
        if owner is not None and owner["id"] != account["id"]:
            return _notice_redirect("oauth-taken")
        store.link_identity(account["id"], provider_key, identity["subject"], label)
        current_app.logger.info(f"[AUTH] '{account['username']}' linked {provider['name']} ({label})")
        return _notice_redirect("oauth-linked")

    user = store.find_identity_user(provider_key, identity["subject"])
    if flow["intent"] == "invite" and user is None:
        # A new account from an invitation, signed in with this provider from now on.
        try:
            user = store.join_with_invite(flow["invite"], _unique_username(identity), display_name=identity["name"])
        except store.AccountError as exc:
            return await _login_error(str(exc), 410)
        store.link_identity(user["id"], provider_key, identity["subject"], label)
        current_app.logger.info(f"[AUTH] '{user['username']}' joined with an invitation and {provider['name']} ({label})")
        core.start_session(user)
        return redirect(f"{request.root_path}/?notice=joined")
    if user is not None:
        # Already has an account (an invitation isn't used up for that): just sign them in.
        store.link_identity(user["id"], provider_key, identity["subject"], label)  # refresh the label
    elif provider["auto_create"] and identity["email_verified"] and email_allowed(provider, identity["email"]):
        user = store.create_user(
            _unique_username(identity), role=ROLE_USER, download_policy=core.default_download_policy(),
            display_name=identity["name"],
        )
        store.link_identity(user["id"], provider_key, identity["subject"], label)
        current_app.logger.info(f"[AUTH] Created '{user['username']}' on first {provider['name']} sign-in ({label})")
    else:
        current_app.logger.warning(f"[AUTH] {provider['name']} account {label} isn't linked to a MouseSearch account")
        return await _login_error(
            f"Your {provider['name']} account ({label}) isn't linked to a MouseSearch account. Sign in another "
            f"way and link it from the account menu, or ask the administrator for access.", 403,
        )
    if not user["enabled"]:
        return await _login_error(f"The MouseSearch account '{user['username']}' is disabled.", 403)
    core.start_session(user)
    current_app.logger.info(f"[AUTH] '{user['username']}' signed in with {provider['name']} from {request.remote_addr}")
    return redirect(f"{request.root_path}{flow['next']}")


# --------------------------------------------------------------------------- linked accounts (signed in)
@oauth_bp.route("/api/account/oauth/<provider_id>", methods=["DELETE"])
async def unlink(provider_id: str):
    account = core.current_account()
    if account.get("implicit"):
        return jsonify({"status": "error", "message": "Turn on sign-in first."}), 400
    provider_key = PROVIDER_PREFIX + provider_id
    linked = [i for i in store.list_identities_for(account["id"]) if i["provider"] == provider_key]
    if not linked:
        return jsonify({"status": "error", "message": "That account isn't linked."}), 404
    if core.sign_in_methods_for(account["id"]) == [provider_key]:
        return jsonify({"status": "error",
                        "message": "That's your only way to sign in. Add a password or a passkey first."}), 409
    for identity in linked:
        store.unlink_identity(account["id"], provider_key, identity["subject"])
    return jsonify({"status": "success", "message": "Unlinked."})


# --------------------------------------------------------------------------- provider admin (administrators)
async def _save_providers(providers: list[dict]) -> None:
    from . import routes
    await routes.save_settings_changes({"AUTH_OAUTH_PROVIDERS": providers})


def _stored_providers() -> list[dict]:
    """Providers as saved (including ones that fail validation, so they can be fixed)."""
    return [copy.deepcopy(p) for p in _raw_providers() if isinstance(p, dict)]


@oauth_bp.route("/api/auth/oauth/providers", methods=["GET"])
async def list_providers():
    return jsonify({
        "providers": [admin_view(p) for p in configured_providers()],
        "presets": {name: {k: v for k, v in preset.items()} for name, preset in PRESETS.items()},
        "callback_base": f"{core.public_base_url()}/auth/oauth/",
    })


@oauth_bp.route("/api/auth/oauth/providers", methods=["POST"])
async def save_provider():
    data = await request.get_json(silent=True) or {}
    stored = _stored_providers()
    original_id = _text(data.get("original_id"), 32).lower()
    existing = next((p for p in stored if str(p.get("id")) == original_id), None) if original_id else None
    if original_id and existing is None:
        return jsonify({"status": "error", "message": "Provider not found."}), 404
    if existing is not None:
        data["id"] = original_id  # ids are permanent: linked accounts refer to them
        data.setdefault("preset", existing.get("preset"))
    try:
        provider = normalize_provider(data, existing)
    except ProviderConfigError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    if existing is None and any(str(p.get("id")) == provider["id"] for p in stored):
        return jsonify({"status": "error", "message": f"A provider with id '{provider['id']}' already exists."}), 409
    if existing is None:
        stored.append(provider)
    else:
        stored = [provider if str(p.get("id")) == original_id else p for p in stored]
    if provider["type"] == "oidc":
        _metadata_cache.pop(_issuer_url(provider), None)  # re-read discovery for changed settings
    await _save_providers(stored)
    return jsonify({"status": "success", "message": f"Saved {provider['name']}.", "provider": admin_view(provider)})


@oauth_bp.route("/api/auth/oauth/providers/<provider_id>", methods=["DELETE"])
async def delete_provider(provider_id: str):
    stored = _stored_providers()
    remaining = [p for p in stored if str(p.get("id")) != provider_id]
    if len(remaining) == len(stored):
        return jsonify({"status": "error", "message": "Provider not found."}), 404
    await _save_providers(remaining)
    return jsonify({"status": "success",
                    "message": "Removed. Accounts linked to it keep the link in case you add it back with the same id."})


@oauth_bp.route("/api/auth/oauth/providers/<provider_id>/test", methods=["POST"])
async def test_provider(provider_id: str):
    provider = get_provider(provider_id, enabled_only=False)
    if provider is None:
        return jsonify({"status": "error", "message": "Save the provider first."}), 404
    try:
        metadata = await provider_metadata(provider)
        if provider["preset"] == "apple":
            apple_client_secret(provider)
    except (OAuthError, httpx.HTTPError, JoseError, ValueError) as exc:
        return jsonify({"status": "error", "message": f"{provider['name']}: {exc}"}), 200
    host = urlparse(metadata["authorization_endpoint"]).netloc
    return jsonify({"status": "success",
                    "message": f"{provider['name']} looks reachable (sign-in page at {host}). "
                               f"Make sure {redirect_uri(provider)} is registered as a redirect URI."})
