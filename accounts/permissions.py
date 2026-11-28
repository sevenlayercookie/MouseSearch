"""Roles, download policies and the capabilities they grant.

Deliberately small: one role and one download policy per account. MouseSearch
decides permissions; however someone signed in (password, proxy header) only
identifies them.

``ROLE_GUEST`` is not an account role: it describes a visitor who is not signed
in, when the administrator lets them in (guest access, off by default). What
guests may do beyond browsing is set by the administrator, one switch each.
"""
from __future__ import annotations

ROLE_ADMIN = "admin"
ROLE_USER = "user"
ROLE_GUEST = "guest"  # visitors who are not signed in (guest access)
ROLES = (ROLE_ADMIN, ROLE_USER)  # what an account can be

POLICY_UNRESTRICTED = "unrestricted"
POLICY_FREELEECH = "freeleech"
POLICY_APPROVAL = "approval"
DOWNLOAD_POLICIES = (POLICY_UNRESTRICTED, POLICY_FREELEECH, POLICY_APPROVAL)

ROLE_LABELS = {
    ROLE_ADMIN: "Administrator",
    ROLE_USER: "User",
}
POLICY_LABELS = {
    POLICY_UNRESTRICTED: "Download anything",
    POLICY_FREELEECH: "Freeleech only, request the rest",
    POLICY_APPROVAL: "Request everything",
}

# Capabilities, from least to most privileged.
CAP_BROWSE = "browse"      # search and view results (guests too)
CAP_STATUS = "status"      # see the torrent client's status and what is already downloaded
CAP_ACCOUNT = "account"    # a signed-in account: profile, requests list, personal settings
CAP_REQUEST = "request"    # submit book requests
CAP_DOWNLOAD = "download"  # send torrents to the client (subject to policy)
CAP_ADMIN = "admin"        # settings, users, MAM credit spending, approvals
CAPABILITIES = (CAP_BROWSE, CAP_STATUS, CAP_ACCOUNT, CAP_REQUEST, CAP_DOWNLOAD, CAP_ADMIN)


def normalize_role(value, default: str = ROLE_USER) -> str:
    value = str(value or "").strip().lower()
    return value if value in ROLES else default


def normalize_policy(value, default: str = POLICY_APPROVAL) -> str:
    value = str(value or "").strip().lower()
    return value if value in DOWNLOAD_POLICIES else default


def capabilities_for(role: str, policy: str) -> set[str]:
    role = str(role or "").strip().lower()
    if role == ROLE_ADMIN:
        return set(CAPABILITIES)
    if role != ROLE_USER:  # anything unrecognised
        return {CAP_BROWSE}
    caps = {CAP_BROWSE, CAP_STATUS, CAP_ACCOUNT, CAP_REQUEST}
    if normalize_policy(policy) in (POLICY_UNRESTRICTED, POLICY_FREELEECH):
        caps.add(CAP_DOWNLOAD)
    return caps


def account_capabilities(user: dict | None) -> set[str]:
    if not user:
        return set()
    if user.get("guest"):
        return guest_capabilities(user)
    return capabilities_for(user.get("role"), user.get("download_policy"))


def guest_capabilities(guest: dict) -> set[str]:
    """What a visitor who isn't signed in may do: browse, plus whatever the administrator allows."""
    caps = {CAP_BROWSE}
    if guest.get("guest_sees_status"):
        caps.add(CAP_STATUS)
    if guest.get("guest_can_request"):
        caps.add(CAP_REQUEST)
    if normalize_policy(guest.get("download_policy"), "") in (POLICY_UNRESTRICTED, POLICY_FREELEECH):
        caps.add(CAP_DOWNLOAD)
    return caps


# MAM content flags (browseflags bits) an administrator can hide from a user.
CONTENT_FLAGS = {2: "Crude language", 4: "Violence", 8: "Some explicit sexual content", 16: "Explicit sexual content"}


def content_limits(user: dict | None) -> dict:
    """``{"hide_flags": [...], "hide_categories": [...]}`` an administrator set for this user."""
    limits = (user or {}).get("content_limits") or {}
    return {
        "hide_flags": sorted({int(f) for f in limits.get("hide_flags") or [] if str(f).isdigit() and int(f) in CONTENT_FLAGS}),
        "hide_categories": sorted({str(c) for c in limits.get("hide_categories") or [] if str(c).isdigit()}, key=int),
    }


def has_content_limits(user: dict | None) -> bool:
    limits = content_limits(user)
    return bool(limits["hide_flags"] or limits["hide_categories"])


def content_blocked(user: dict | None, torrent: dict | None) -> bool:
    """Whether a MAM result is hidden from this user by their content limits.

    Uses the result's ``category`` id and ``browseflags`` bits; a result without
    flags can only be judged by category (searches also ask MAM to leave flagged
    books out).
    """
    limits = content_limits(user)
    if not (limits["hide_flags"] or limits["hide_categories"]) or not torrent:
        return False
    if str(torrent.get("category") or "").strip() in limits["hide_categories"]:
        return True
    try:
        flags = int(torrent.get("browseflags") or 0)
    except (TypeError, ValueError):
        flags = 0
    return any(flags & bit for bit in limits["hide_flags"])


def has_capability(user: dict | None, capability: str) -> bool:
    return capability in account_capabilities(user)


def direct_download_decision(user: dict, *, is_free: bool) -> tuple[bool, str]:
    """Whether ``user`` may send this torrent straight to the client.

    Returns ``(allowed, reason)``; ``reason`` explains a refusal to the user.
    """
    role = str(user.get("role") or "").strip().lower()
    if role == ROLE_ADMIN:
        return True, ""
    if user.get("guest"):
        return _guest_download_decision(user, is_free=is_free)
    if role != ROLE_USER:
        return False, "Sign in to download or request books."
    policy = normalize_policy(user.get("download_policy"))
    if policy == POLICY_UNRESTRICTED:
        return True, ""
    if policy == POLICY_FREELEECH:
        if is_free:
            return True, ""
        return False, "This torrent is not freeleech, so it needs an administrator's approval."
    return False, "Downloads on your account need an administrator's approval."


def _guest_download_decision(guest: dict, *, is_free: bool) -> tuple[bool, str]:
    policy = normalize_policy(guest.get("download_policy"), "")
    if policy == POLICY_UNRESTRICTED or (policy == POLICY_FREELEECH and is_free):
        return True, ""
    can_request = bool(guest.get("guest_can_request"))
    if policy == POLICY_FREELEECH:
        if can_request:
            return False, "Guests can only download freeleech books. Request this one, or sign in."
        return False, "Guests can only download freeleech books. Sign in to get this one."
    if can_request:
        return False, "Guests can request books; the administrator will review your request."
    return False, "Sign in to download or request books."
