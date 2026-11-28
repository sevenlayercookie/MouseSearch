"""Roles, download policies and the capabilities they grant.

Deliberately small: one role and one download policy per account. MouseSearch
decides permissions; however someone signed in (password, proxy header) only
identifies them.

``ROLE_GUEST`` is not an account role: it describes a visitor who is not signed
in, when the administrator lets them browse (guest access, off by default).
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


def capabilities_for(role: str, policy: str, *, guest_sees_status: bool = False) -> set[str]:
    role = str(role or "").strip().lower()
    if role == ROLE_ADMIN:
        return set(CAPABILITIES)
    if role != ROLE_USER:  # a guest, or anything unrecognised
        return {CAP_BROWSE, CAP_STATUS} if guest_sees_status else {CAP_BROWSE}
    caps = {CAP_BROWSE, CAP_STATUS, CAP_ACCOUNT, CAP_REQUEST}
    if normalize_policy(policy) in (POLICY_UNRESTRICTED, POLICY_FREELEECH):
        caps.add(CAP_DOWNLOAD)
    return caps


def account_capabilities(user: dict | None) -> set[str]:
    if not user:
        return set()
    return capabilities_for(
        user.get("role"), user.get("download_policy"), guest_sees_status=bool(user.get("guest_sees_status"))
    )


def has_capability(user: dict | None, capability: str) -> bool:
    return capability in account_capabilities(user)


def direct_download_decision(user: dict, *, is_free: bool) -> tuple[bool, str]:
    """Whether ``user`` may send this torrent straight to the client.

    Returns ``(allowed, reason)``; ``reason`` explains a refusal to the user.
    """
    role = str(user.get("role") or "").strip().lower()
    if role == ROLE_ADMIN:
        return True, ""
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
