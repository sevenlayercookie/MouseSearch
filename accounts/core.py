"""Glue between the account store and the Quart app.

* Resolves who is making each request (``current_account``): the implicit
  administrator while authentication is off, a trusted reverse-proxy header,
  a login session cookie managed by Quart-Auth, or (only when the
  administrator turns on guest access) an anonymous guest who can browse.
* ``gate`` (a ``before_request`` hook) enforces the capability each endpoint
  needs. Endpoints not listed in ``ENDPOINT_CAPABILITIES`` need an
  administrator, so a newly added route is never accidentally public.
* Cross-site request forgery: the session cookie is ``SameSite=Lax`` and every
  state-changing request must come from the app's own origin.
"""
from __future__ import annotations

import hmac
import ipaddress
import secrets
import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Any
from urllib.parse import quote, urlparse

from quart import current_app, g, has_request_context, jsonify, redirect, request
from quart_auth import AuthUser, QuartAuth, current_user, login_user, logout_user

from . import store
from .permissions import (
    CAP_ACCOUNT,
    CAP_ADMIN,
    CAP_BROWSE,
    CAP_REQUEST,
    CAP_STATUS,
    POLICY_APPROVAL,
    POLICY_FREELEECH,
    POLICY_UNRESTRICTED,
    ROLE_ADMIN,
    ROLE_GUEST,
    ROLE_USER,
    account_capabilities,
    has_capability,
    normalize_policy,
    normalize_role,
)

PROXY_PROVIDER = "proxy"
SESSION_COOKIE_NAME = "mousesearch_session"
WEBHOOK_TOKEN_HEADER = "X-MouseSearch-Token"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Defaults for the AUTH_* keys app.py merges into its FALLBACK_CONFIG.
CONFIG_DEFAULTS: dict[str, Any] = {
    "AUTH_ENABLED": False,
    "AUTH_SESSION_DAYS": 30,
    "AUTH_PROXY_ENABLED": False,
    "AUTH_PROXY_HEADER": "Remote-User",
    "AUTH_PROXY_TRUSTED_NETWORKS": "",
    "AUTH_PROXY_AUTO_CREATE": False,
    "AUTH_PROXY_LOGOUT_URL": "",
    "AUTH_DEFAULT_DOWNLOAD_POLICY": POLICY_APPROVAL,
    "AUTH_TRUSTED_ORIGINS": "",
    "AUTH_WEBHOOK_TOKEN": "",
    # The address people use to reach MouseSearch, e.g. https://books.example.com.
    # Blank = work it out from each request. Passkeys and OAuth redirects use it.
    "AUTH_PUBLIC_URL": "",
    "AUTH_PASSKEYS_ENABLED": True,
    # Sign-in providers (Google, Apple, any OpenID Connect or OAuth 2 server); see accounts/oauth.py.
    "AUTH_OAUTH_PROVIDERS": [],
    # Guest access: people who are not signed in may search and browse. Off by default.
    "AUTH_GUEST_ENABLED": False,
    # Searches all guests together may run per hour (0 = no limit); they use your MAM account.
    "AUTH_GUEST_SEARCHES_PER_HOUR": 30,
    # Whether guests see the torrent client's status and which books are already downloaded.
    "AUTH_GUEST_SHOW_STATUS": False,
    # Whether guests may send book requests for an administrator to approve, and how many per hour.
    "AUTH_GUEST_ALLOW_REQUESTS": False,
    "AUTH_GUEST_REQUESTS_PER_HOUR": 10,
    # Guest downloads: "" (none), "freeleech" (freeleech books only) or "unrestricted".
    "AUTH_GUEST_DOWNLOAD_POLICY": "",
    "AUTH_GUEST_DOWNLOADS_PER_HOUR": 5,
    # Requests and downloads each user may make in a rolling period (accounts/limits.py); {} = none.
    "AUTH_USER_LIMITS": {},
}
GUEST_LIMIT_MAX = 1000
GUEST_LIMIT_KEYS = ("AUTH_GUEST_SEARCHES_PER_HOUR", "AUTH_GUEST_REQUESTS_PER_HOUR", "AUTH_GUEST_DOWNLOADS_PER_HOUR")
GUEST_DOWNLOAD_POLICIES = ("", POLICY_FREELEECH, POLICY_UNRESTRICTED)

# Endpoint -> capability. Anything missing here requires CAP_ADMIN.
PUBLIC = "public"
# Public, and exempt from the same-origin check: an identity provider posts
# here from its own site (Apple's form_post). The one-time OAuth state guards it.
PUBLIC_CALLBACK = "public_callback"
WEBHOOK = "webhook"  # administrator session, or the webhook token
ENDPOINT_CAPABILITIES: dict[str, str] = {
    "static": PUBLIC,
    "accounts.login_page": PUBLIC,
    "accounts.login_submit": PUBLIC,
    "accounts.setup_submit": PUBLIC,
    "accounts.logout": PUBLIC,
    "accounts.me": PUBLIC,
    "accounts.signin_link": PUBLIC,
    "accounts.invite_page": PUBLIC,
    "accounts.invite_submit": PUBLIC,
    "passkeys.login_options": PUBLIC,
    "passkeys.login_verify": PUBLIC,
    "oauth.start": PUBLIC,
    "oauth.finish": PUBLIC,
    "oauth.callback": PUBLIC_CALLBACK,
    # Signed-in pages and read-only data.
    "index": CAP_BROWSE,
    "events": CAP_BROWSE,
    "mam_search": CAP_BROWSE,
    "mam_autosuggest": CAP_BROWSE,
    "proxy_thumbnail": CAP_BROWSE,
    # What the torrent client holds: hidden from guests unless the administrator allows it.
    "client_status": CAP_STATUS,
    "client_categories": CAP_STATUS,
    "client_torrent_info": CAP_STATUS,
    "client_torrent_info_batch": CAP_STATUS,
    "client_resolve_mid": CAP_STATUS,
    "hardcover_enrichment_status": CAP_BROWSE,
    "hardcover_enrichment_queue": CAP_BROWSE,
    "hardcover_series_details": CAP_BROWSE,
    "hardcover_get_user_book": CAP_BROWSE,
    # Library status changes go to the viewer's own linked Hardcover account.
    "hardcover_update_user_book_status": CAP_ACCOUNT,
    "account_hardcover_status": CAP_ACCOUNT,
    "account_hardcover_link": CAP_ACCOUNT,
    "account_hardcover_unlink": CAP_ACCOUNT,
    # Saved per user for non-administrators, never for guests (see app.py).
    "update_result_display_fields": CAP_BROWSE,
    "update_results_sort_mode": CAP_BROWSE,
    "update_results_per_page": CAP_BROWSE,
    "update_default_search_filters": CAP_BROWSE,
    # The account's own profile.
    "accounts.change_password": CAP_ACCOUNT,
    # Watches: each route allows a user only their own (and checks WATCHES_ALLOW_USERS).
    **{f"watches.{name}": CAP_ACCOUNT for name in (
        "list_watches", "create_watch", "preview_unsaved_watch", "update_watch", "delete_watch",
        "test_watch", "run_watch_now", "watch_events")},
    # Send to Kindle: the route sends to the person's own address (administrators: the shared one too).
    "kindle_send": CAP_STATUS,
    "accounts.update_profile": CAP_ACCOUNT,
    "accounts.save_notifications": CAP_ACCOUNT,
    "accounts.test_notifications": CAP_ACCOUNT,
    "accounts.upload_avatar": CAP_ACCOUNT,
    "accounts.delete_avatar": CAP_ACCOUNT,
    "accounts.user_avatar": CAP_ACCOUNT,  # the route allows only your own unless you're an administrator
    "accounts.my_sessions": CAP_ACCOUNT,
    "accounts.revoke_my_sessions": CAP_ACCOUNT,
    "accounts.my_sign_in_methods": CAP_ACCOUNT,
    "passkeys.register_options": CAP_ACCOUNT,
    "passkeys.register_verify": CAP_ACCOUNT,
    "passkeys.delete_passkey": CAP_ACCOUNT,
    "oauth.unlink": CAP_ACCOUNT,
    # Downloads: the route checks for download or request, then applies the download policy.
    "client_add_torrent": CAP_BROWSE,
    # Book requests: each route checks ownership / admin itself.
    "book_requests.list_requests": CAP_ACCOUNT,
    "downloads_history": CAP_ACCOUNT,  # your own; administrators see everyone's
    "book_requests.create_request": CAP_REQUEST,
    "book_requests.cancel_request": CAP_REQUEST,
    "book_requests.hardcover_search": CAP_REQUEST,  # finding a book to ask for that isn't on MAM
    # Torrent-client "on completion" hooks.
    "organize_torrent_webhook": WEBHOOK,
}

# Implicit account used while authentication is off.
IMPLICIT_ADMIN: dict[str, Any] = {
    "id": None,
    "username": "admin",
    "display_name": "",
    "role": ROLE_ADMIN,
    "download_policy": "unrestricted",
    "enabled": True,
    "has_password": False,
    "prefs": {},
    "implicit": True,
}


def guest_account() -> dict[str, Any]:
    """The visitor who is not signed in, while guest access is on."""
    return {
        "id": None,
        "username": "guest",
        "display_name": "Guest",
        "role": ROLE_GUEST,
        "download_policy": guest_download_policy(),
        "enabled": True,
        "has_password": False,
        "prefs": {},
        "guest": True,
        "guest_sees_status": guest_sees_status(),
        "guest_can_request": guest_can_request(),
    }


# --------------------------------------------------------------------------- settings
def _bool(value, default=False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    return default


def _config(key: str):
    config = current_app.config if has_request_context() or _has_app() else {}
    value = config.get(key)
    return CONFIG_DEFAULTS.get(key) if value is None else value


def _has_app() -> bool:
    try:
        current_app._get_current_object()
        return True
    except RuntimeError:
        return False


def auth_enabled() -> bool:
    return _bool(_config("AUTH_ENABLED"))


def proxy_enabled() -> bool:
    return auth_enabled() and _bool(_config("AUTH_PROXY_ENABLED"))


def session_lifetime() -> timedelta:
    try:
        days = float(_config("AUTH_SESSION_DAYS"))
    except (TypeError, ValueError):
        days = CONFIG_DEFAULTS["AUTH_SESSION_DAYS"]
    return timedelta(days=min(max(days, 1 / 24), 400))


def default_download_policy() -> str:
    return normalize_policy(_config("AUTH_DEFAULT_DOWNLOAD_POLICY"))


def split_list(value) -> list[str]:
    if isinstance(value, (list, tuple, set)):
        items = value
    else:
        items = str(value or "").replace("\n", ",").split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def parse_networks(value) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Parse a comma-separated CIDR list; raises ValueError on a bad entry."""
    networks = []
    for item in split_list(value):
        try:
            networks.append(ipaddress.ip_network(item, strict=False))
        except ValueError as exc:
            raise ValueError(f"'{item}' is not an IP address or CIDR range.") from exc
    return networks


def trusted_proxy_networks():
    try:
        return parse_networks(_config("AUTH_PROXY_TRUSTED_NETWORKS"))
    except ValueError:
        current_app.logger.error("AUTH_PROXY_TRUSTED_NETWORKS is invalid; ignoring proxy headers.")
        return []


def enabled_oauth_provider_ids() -> set[str]:
    from . import oauth  # imported here: oauth builds on this module
    return {provider["id"] for provider in oauth.configured_providers() if provider["enabled"]}


def sign_in_methods_for(user_id) -> list[str]:
    """How this user can sign in right now (see ``store.sign_in_methods``)."""
    return store.sign_in_methods(
        user_id, proxy_enabled=proxy_enabled(), oauth_providers=enabled_oauth_provider_ids()
    )


def guest_access_enabled() -> bool:
    return auth_enabled() and _bool(_config("AUTH_GUEST_ENABLED"))


def guest_sees_status() -> bool:
    return _bool(_config("AUTH_GUEST_SHOW_STATUS"))


def guest_can_request() -> bool:
    return _bool(_config("AUTH_GUEST_ALLOW_REQUESTS"))


def guest_download_policy() -> str:
    """What guests may download: "" (nothing), "freeleech" or "unrestricted"."""
    value = str(_config("AUTH_GUEST_DOWNLOAD_POLICY") or "").strip().lower()
    return value if value in GUEST_DOWNLOAD_POLICIES else ""


def guest_limit(key: str) -> int:
    """One of the per-hour guest limits (``GUEST_LIMIT_KEYS``); 0 means no limit."""
    try:
        value = int(_config(key))
    except (TypeError, ValueError):
        value = CONFIG_DEFAULTS[key]
    return min(max(value, 0), GUEST_LIMIT_MAX)


def guest_searches_per_hour() -> int:
    return guest_limit("AUTH_GUEST_SEARCHES_PER_HOUR")


def is_signed_in(account: dict | None = None) -> bool:
    """Someone with an account (not a guest)."""
    account = current_account_or_none() if account is None else account
    return bool(account) and not account.get("guest")


def is_guest(account: dict | None = None) -> bool:
    account = current_account_or_none() if account is None else account
    return bool(account and account.get("guest"))


def passkeys_enabled() -> bool:
    return auth_enabled() and _bool(_config("AUTH_PASSKEYS_ENABLED"), True)


def public_base_url() -> str:
    """Where people reach MouseSearch, without a trailing slash (includes any subpath)."""
    configured = str(_config("AUTH_PUBLIC_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    scheme = "https" if _request_is_https() else "http"
    host = request.headers.get("X-Forwarded-Host", "").split(",")[0].strip() or request.host
    return f"{scheme}://{host}{request.root_path}".rstrip("/")


def public_origin() -> str:
    parsed = urlparse(public_base_url())
    return f"{parsed.scheme}://{parsed.netloc}"


def webauthn_rp_id() -> str:
    return (urlparse(public_base_url()).hostname or "").lower()


def ensure_webhook_token(config: dict) -> str:
    token = str(config.get("AUTH_WEBHOOK_TOKEN") or "").strip()
    if not token:
        token = secrets.token_urlsafe(24)
        config["AUTH_WEBHOOK_TOKEN"] = token
    return token


# --------------------------------------------------------------------------- Quart-Auth
def _request_is_https() -> bool:
    if not has_request_context():
        return False
    if request.scheme == "https":
        return True
    forwarded = request.headers.get("X-Forwarded-Proto", "")
    return forwarded.split(",")[0].strip().lower() == "https"


class MouseSearchAuth(QuartAuth):
    """Quart-Auth with settings that follow each request and the live config.

    The cookie is only marked ``Secure`` over HTTPS: many installs are reached
    as ``http://<lan-ip>:5000`` and browsers drop Secure cookies on plain HTTP.
    """

    @property
    def cookie_secure(self) -> bool:
        return _request_is_https()

    @cookie_secure.setter
    def cookie_secure(self, _value) -> None:
        pass

    @property
    def duration(self) -> int:
        if not _has_app():
            return int(CONFIG_DEFAULTS["AUTH_SESSION_DAYS"] * 86400)
        return int(session_lifetime().total_seconds())

    @duration.setter
    def duration(self, _value) -> None:
        pass


def init_app(app) -> MouseSearchAuth:
    app.config.setdefault("QUART_AUTH_COOKIE_NAME", SESSION_COOKIE_NAME)
    app.config.setdefault("QUART_AUTH_COOKIE_SAMESITE", "Lax")
    app.config.setdefault("QUART_AUTH_SALT", "mousesearch-session")
    auth = MouseSearchAuth(app)
    app.before_request(gate)

    @app.context_processor
    def _inject_account():
        account = current_account_or_none()
        return {
            "AUTH_ENABLED": auth_enabled(),
            "CURRENT_ACCOUNT": client_account_payload(account),
            "IS_ADMIN": has_capability(account, CAP_ADMIN),
        }

    return auth


# --------------------------------------------------------------------------- who is this?
def _client_ip() -> str:
    return request.remote_addr or ""


def _proxy_account() -> tuple[dict | None, str | None]:
    """``(user, error)`` from the trusted proxy header; ``(None, None)`` if not applicable."""
    if not proxy_enabled():
        return None, None
    header = str(_config("AUTH_PROXY_HEADER") or "Remote-User").strip()
    subject = (request.headers.get(header) or "").strip()
    if not subject:
        return None, None
    try:
        remote = ipaddress.ip_address(_client_ip())
    except ValueError:
        return None, None
    if not any(remote in network for network in trusted_proxy_networks()):
        current_app.logger.warning(
            f"[AUTH] Ignoring {header} header from untrusted address {remote}. "
            "Add your reverse proxy to AUTH_PROXY_TRUSTED_NETWORKS if this is it."
        )
        return None, None
    subject = subject[:255]
    user = store.find_identity_user(PROXY_PROVIDER, subject)
    if user is None:
        user = store.get_user_by_username(subject)
        if user is not None:
            store.link_identity(user["id"], PROXY_PROVIDER, subject)
    if user is None and _bool(_config("AUTH_PROXY_AUTO_CREATE")):
        try:
            user = store.create_user(subject, role=ROLE_USER, download_policy=default_download_policy())
            store.link_identity(user["id"], PROXY_PROVIDER, subject)
            current_app.logger.info(f"[AUTH] Created user '{subject}' on first sign-in through the proxy.")
        except store.AccountError as exc:
            return None, f"MouseSearch could not create an account for '{subject}': {exc}"
    if user is None:
        return None, (
            f"You are signed in as '{subject}', but MouseSearch has no account for you. "
            "Ask the administrator to add one."
        )
    if not user["enabled"]:
        return None, f"The MouseSearch account '{user['username']}' is disabled."
    return user, None


def _resolve_account() -> None:
    g._account_resolved = True
    g.account = None
    g.auth_method = None
    g.session_token = None
    g.auth_error = None
    if not auth_enabled():
        g.account = dict(IMPLICIT_ADMIN)
        g.auth_method = "disabled"
        return
    user, error = _proxy_account()
    if user is not None:
        g.account, g.auth_method = user, "proxy"
        return
    if error:
        g.auth_error = error
    token = current_user.auth_id
    if token:
        user = store.resolve_session(token)
        if user is not None:
            g.account, g.auth_method, g.session_token = user, "session", token
            return
    # A proxy user without an account sees why, rather than quietly becoming a guest.
    if error is None and guest_access_enabled():
        g.account, g.auth_method = guest_account(), "guest"


def current_account_or_none() -> dict | None:
    if not has_request_context():
        return None
    if not getattr(g, "_account_resolved", False):
        _resolve_account()
    return g.account


def current_account() -> dict:
    """The signed-in account; raises if there is none (the gate prevents that)."""
    account = current_account_or_none()
    if account is None:
        raise RuntimeError("no signed-in account")
    return account


def is_admin(account: dict | None = None) -> bool:
    account = current_account_or_none() if account is None else account
    return has_capability(account, CAP_ADMIN)


def client_account_payload(account: dict | None) -> dict | None:
    """What the browser learns about the signed-in account."""
    if account is None:
        return None
    method = getattr(g, "auth_method", None) if has_request_context() else None
    return {
        "id": account.get("id"),
        "username": account.get("username"),
        "display_name": account.get("display_name") or "",
        "role": account.get("role"),
        "download_policy": account.get("download_policy"),
        "capabilities": sorted(account_capabilities(account)),
        "guest": bool(account.get("guest")),
        "auth_method": method,
        "can_logout": method == "session",
        "proxy_logout_url": str(_config("AUTH_PROXY_LOGOUT_URL") or "") if method == "proxy" else "",
        "can_change_password": method == "session" or bool(account.get("has_password")),
        "has_password": bool(account.get("has_password")),
        "hardcover_linked": bool(account.get("hardcover_token")),
        "hardcover_username": account.get("hardcover_username") or "",
        "avatar_url": avatar_url(account),
        "theme": str((account.get("prefs") or {}).get("THEME") or ""),
        "kindle_email": account.get("kindle_email") or "",
        "kindle_auto_send": bool((account.get("prefs") or {}).get("KINDLE_AUTO_SEND")),
        "notifications": _public_notifications(account),
    }


def _public_notifications(account: dict) -> dict:
    from .notifications import public

    return public(account.get("notifications"))


def avatar_url(user: dict | None) -> str:
    """Where the browser loads this user's profile picture ("" for none)."""
    if not user or not user.get("id") or not user.get("avatar_version"):
        return ""
    root = request.root_path if has_request_context() else ""
    return f"{root}/api/users/{int(user['id'])}/avatar?v={quote(str(user['avatar_version']))}"


# --------------------------------------------------------------------------- sign in / out
def start_session(user: dict, *, remember: bool = True) -> str:
    token = store.create_session(
        user["id"],
        lifetime=session_lifetime(),
        ip=_client_ip(),
        user_agent=request.headers.get("User-Agent", ""),
    )
    login_user(AuthUser(token), remember=remember)
    store.record_login(user["id"])
    g.account, g.auth_method, g.session_token, g._account_resolved = user, "session", token, True
    return token


def end_session() -> None:
    store.revoke_session(current_user.auth_id)
    logout_user()


class GuestLimit:
    """How many times all guests together did something (search, request, download) in the last hour.

    Guests act through the administrator's MyAnonaMouse account, so each limit
    is shared rather than per visitor: it bounds what strangers can do with
    that account however many addresses they come from.
    """

    window = 3600

    def __init__(self):
        self._events: deque = deque()

    def _trim(self, now: float) -> None:
        while self._events and now - self._events[0] > self.window:
            self._events.popleft()

    def take(self, limit: int) -> int:
        """Count one use; returns 0 if allowed, else seconds until one is."""
        if limit <= 0:
            return 0
        now = time.monotonic()
        self._trim(now)
        if len(self._events) >= limit:
            return max(1, int(self.window - (now - self._events[0])))
        self._events.append(now)
        return 0

    def reset(self) -> None:
        self._events.clear()


guest_search_limit = GuestLimit()
guest_request_limit = GuestLimit()
guest_download_limit = GuestLimit()


def wait_text(seconds: int) -> str:
    minutes = max(1, round(seconds / 60))
    return "a minute" if minutes == 1 else f"{minutes} minutes"


class LoginThrottle:
    """Slows password guessing: too many failures per address or username lock it briefly."""

    def __init__(self, *, window_seconds=900, max_per_ip=20, max_per_user=8):
        self.window = window_seconds
        self.max_per_ip = max_per_ip
        self.max_per_user = max_per_user
        self._failures: dict[str, deque] = defaultdict(deque)

    def _recent(self, key: str, now: float) -> deque:
        bucket = self._failures[key]
        while bucket and now - bucket[0] > self.window:
            bucket.popleft()
        if not bucket:
            self._failures.pop(key, None)
            return deque()
        return bucket

    def retry_after(self, ip: str, username: str | None) -> int:
        """Seconds to wait; ``username`` None counts the address only (a passkey names no user)."""
        now = time.monotonic()
        keys = [(f"ip:{ip}", self.max_per_ip)]
        if username is not None:
            keys.append((f"user:{username.lower()}", self.max_per_user))
        for key, limit in keys:
            bucket = self._recent(key, now)
            if len(bucket) >= limit:
                return max(1, int(self.window - (now - bucket[0])))
        return 0

    def failed(self, ip: str, username: str | None) -> None:
        now = time.monotonic()
        self._failures[f"ip:{ip}"].append(now)
        if username is not None:
            self._failures[f"user:{username.lower()}"].append(now)

    def succeeded(self, username: str) -> None:
        self._failures.pop(f"user:{username.lower()}", None)

    def reset(self) -> None:
        self._failures.clear()


login_throttle = LoginThrottle()


# --------------------------------------------------------------------------- the gate
def safe_next_path(value) -> str:
    """A same-site path to return to after signing in (never another host)."""
    text = str(value or "").strip()
    if not text.startswith("/") or text.startswith("//") or "\\" in text:
        return "/"
    return text


def login_url(next_path: str | None = None) -> str:
    base = f"{request.root_path}/login"
    if next_path and next_path != "/":
        return f"{base}?next={quote(next_path, safe='/')}"
    return base


def _wants_html() -> bool:
    if request.method != "GET":
        return False
    if request.headers.get("X-Requested-With") or request.path.endswith("/events"):
        return False
    accept = request.headers.get("Accept", "")
    return "text/html" in accept


def _deny(status: int, message: str):
    response = jsonify({"error": message, "message": message, "status": "error"})
    response.status_code = status
    if status == 401:
        response.headers["X-MouseSearch-Auth"] = "login-required"
        response.headers["X-MouseSearch-Login-URL"] = login_url()
    return response


def _hostname(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    try:
        return (urlparse(value if "://" in value else f"//{value}").hostname or "").lower()
    except ValueError:
        return ""


def _allowed_origin_hosts() -> set[str]:
    candidates = [request.host, *request.headers.get("X-Forwarded-Host", "").split(",")]
    candidates += split_list(_config("AUTH_TRUSTED_ORIGINS"))
    return {host for host in (_hostname(item) for item in candidates) if host}


def origin_is_trusted() -> bool:
    """Same-origin check for state-changing requests (OWASP "verify origin").

    Browsers attach ``Origin`` (or at least ``Referer``) to cross-site POSTs, so
    a request carrying neither did not come from a page in a browser and cannot
    be riding a victim's cookie. Ports are ignored: they do not change the site.
    """
    origin = request.headers.get("Origin")
    if origin == "null":
        return False
    source = origin or request.headers.get("Referer") or ""
    if not source:
        return True
    hostname = _hostname(source)
    return bool(hostname) and hostname in _allowed_origin_hosts()


def _webhook_token_ok() -> bool:
    expected = str(_config("AUTH_WEBHOOK_TOKEN") or "")
    supplied = request.headers.get(WEBHOOK_TOKEN_HEADER) or request.args.get("token") or ""
    return bool(expected) and hmac.compare_digest(expected.encode(), str(supplied).encode())


async def gate():
    if not auth_enabled():
        return None
    endpoint = request.endpoint or ""
    required = ENDPOINT_CAPABILITIES.get(endpoint, CAP_ADMIN)
    if required == PUBLIC_CALLBACK:
        return None
    if endpoint.startswith("static") or required == PUBLIC:
        if request.method not in SAFE_METHODS and not origin_is_trusted():
            return _deny(403, _origin_message())
        return None

    if required == WEBHOOK and _webhook_token_ok():
        return None

    account = current_account_or_none()
    if account is None:
        if getattr(g, "auth_error", None):
            return _deny(403, g.auth_error)
        if _wants_html():
            return redirect(login_url(safe_next_path(request.full_path.rstrip("?"))))
        return _deny(401, "Sign in to MouseSearch to continue.")

    if request.method not in SAFE_METHODS and not origin_is_trusted():
        return _deny(403, _origin_message())

    capability = CAP_ADMIN if required == WEBHOOK else required
    if not has_capability(account, capability):
        if account.get("guest"):
            if _wants_html():
                return redirect(login_url(safe_next_path(request.full_path.rstrip("?"))))
            # 403, not 401: the page's fetch wrapper sends 401s to the sign-in page,
            # and a guest's background calls should just fail quietly.
            return _deny(403, "Sign in to MouseSearch to do that.")
        return _deny(403, _capability_message(capability))
    return None


def _origin_message() -> str:
    return (
        "This request came from a different site than MouseSearch, so it was blocked. "
        "If you use a reverse proxy, forward the Host or X-Forwarded-Host header, "
        "or add your MouseSearch address to AUTH_TRUSTED_ORIGINS."
    )


def _capability_message(capability: str) -> str:
    if capability == CAP_ADMIN:
        return "Only an administrator can do that."
    return "Your account cannot do that."


# --------------------------------------------------------------------------- bootstrap
def bootstrap_admin_from_env(username: str | None, password: str | None, logger=None) -> dict | None:
    """Create the first administrator from AUTH_ADMIN_USERNAME / AUTH_ADMIN_PASSWORD.

    Only runs while there are no users at all, so the variables can stay set.
    """
    if not username or not password or store.count_users() > 0:
        return None
    try:
        user = store.create_user(username, password=password, role=ROLE_ADMIN, download_policy="unrestricted")
    except store.AccountError as exc:
        if logger:
            logger.error(f"[AUTH] Could not create the administrator from AUTH_ADMIN_USERNAME: {exc}")
        return None
    if logger:
        logger.info(f"[AUTH] Created administrator '{user['username']}' from environment variables.")
    return user


__all__ = [
    "CONFIG_DEFAULTS",
    "ENDPOINT_CAPABILITIES",
    "IMPLICIT_ADMIN",
    "auth_enabled",
    "client_account_payload",
    "current_account",
    "current_account_or_none",
    "end_session",
    "guest_access_enabled",
    "init_app",
    "is_admin",
    "is_guest",
    "login_throttle",
    "normalize_role",
    "start_session",
]
