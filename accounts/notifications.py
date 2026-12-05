"""Personal notifications: each person's own ntfy, Gotify or webhook.

Settings live on the user (``users.notifications``, JSON). Only fixed,
MouseSearch-written text is sent, and nothing about the reply is shown to
the user beyond "it worked" or the error, so a URL someone enters can't be
used to read other services. Only administrators may send to this machine or the
local network: otherwise anyone signed in could make the server post to, say, the
torrent client's API on localhost.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from urllib.parse import urlparse

import httpx

from . import store

log = logging.getLogger("app")

SERVICES = {"ntfy": "ntfy", "gotify": "Gotify", "webhook": "Webhook (JSON)"}
EVENTS = {
    "requests": "Decisions on my requests and problem reports",
    "downloads": "My downloads finishing",
    "watches": "My watches finding books",
    "new_requests": "New requests and problem reports waiting for me",
    "account_health": "The MyAnonaMouse account needing attention",
}
# Events only administrators can choose.
ADMIN_EVENTS = {"new_requests", "account_health"}
TIMEOUT = 10.0


class NotificationError(ValueError):
    pass


LOCAL_ADDRESS_ERROR = "Only administrators can send notifications to this server or the local network."
LOCAL_SUFFIXES = (".local", ".lan", ".internal", ".home", ".localdomain", ".home.arpa", ".localhost")


def _public_ip(address: str) -> bool:
    try:
        return ipaddress.ip_address(address.split("%", 1)[0]).is_global
    except ValueError:
        return False


def _public_name(url: str) -> bool:
    """The address names a public host, judged from the name alone (no lookup)."""
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(LOCAL_SUFFIXES):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return "." in host  # a single word is a local machine's name


async def _resolve(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


async def check_public_address(url: str) -> None:
    """Raise unless ``url`` is a public host and every address its name has is public."""
    if not _public_name(url):
        raise NotificationError(LOCAL_ADDRESS_ERROR)
    parsed = urlparse(url)
    try:
        addresses = await _resolve(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except OSError as exc:
        raise NotificationError(f"Couldn't find {parsed.hostname}.") from exc
    if not addresses or not all(_public_ip(address) for address in addresses):
        raise NotificationError(LOCAL_ADDRESS_ERROR)


def normalize(data: dict, existing: dict | None = None, *, admin: bool = False) -> dict:
    """Validated settings from the profile form. A blank token keeps the saved one."""
    existing = existing or {}
    service = str(data.get("service") or "").strip().lower()
    url = str(data.get("url") or "").strip()
    if not url:
        return {}  # turned off
    if service not in SERVICES:
        raise NotificationError("Choose ntfy, Gotify or Webhook.")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise NotificationError("The address must start with http:// or https://.")
    if len(url) > 500:
        raise NotificationError("That address is too long.")
    if not admin and not _public_name(url):
        raise NotificationError(LOCAL_ADDRESS_ERROR)
    token = str(data.get("token") or "").strip()[:300]
    if data.get("clear_token"):
        token = ""
    elif not token and existing.get("url"):
        token = existing.get("token") or ""
    if service == "gotify" and not token:
        raise NotificationError("Gotify needs an application token.")
    events = [event for event in (data.get("events") or [])
              if event in EVENTS and (admin or event not in ADMIN_EVENTS)]
    return {"service": service, "url": url, "token": token, "events": events}


def public(settings: dict | None) -> dict:
    """Settings for the browser: never the token itself."""
    settings = settings or {}
    return {
        "service": settings.get("service") or "ntfy",
        "url": settings.get("url") or "",
        "has_token": bool(settings.get("token")),
        "events": list(settings.get("events") or []),
    }


async def send(settings: dict, *, title: str, message: str, event: str = "", data: dict | None = None,
               allow_local: bool = False) -> None:
    """Deliver one notification; raises ``NotificationError`` if the service refuses it.

    ``allow_local`` is for administrators: anyone else may only reach public hosts.
    """
    service, url, token = settings.get("service"), settings.get("url"), settings.get("token") or ""
    if not allow_local:
        await check_public_address(url)
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
            if service == "ntfy":
                # Title as a query parameter: headers can't carry every book title's characters.
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                response = await client.post(url, content=message.encode("utf-8"), headers=headers,
                                             params={"title": title, "tags": "books"})
            elif service == "gotify":
                target = url.rstrip("/")
                if not target.endswith("/message"):
                    target += "/message"
                response = await client.post(target, json={"title": title, "message": message, "priority": 5},
                                             headers={"X-Gotify-Key": token})
            else:
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                response = await client.post(url, json={"source": "MouseSearch", "event": event, "title": title,
                                                        "message": message, "details": data or {}}, headers=headers)
    except httpx.HTTPError as exc:
        raise NotificationError(f"Couldn't reach {urlparse(url).netloc}: {exc.__class__.__name__}.") from exc
    if response.status_code >= 400:
        raise NotificationError(f"{urlparse(url).netloc} answered {response.status_code}.")


async def notify_user(user_id, event: str, *, title: str, message: str, data: dict | None = None) -> bool:
    """Send ``event`` to this user if they set up notifications and chose it. Never raises."""
    if not user_id or event not in EVENTS:
        return False
    try:
        user = store.get_user(user_id)
    except Exception:
        return False
    settings = (user or {}).get("notifications") or {}
    if not user or not user.get("enabled") or not settings.get("url") or event not in (settings.get("events") or []):
        return False
    if event in ADMIN_EVENTS and user.get("role") != "admin":
        return False  # chosen while they were an administrator
    try:
        await send(settings, title=title, message=message, event=event, data=data,
                   allow_local=user.get("role") == "admin")
    except Exception as exc:
        log.warning(f"[NOTIFY] Couldn't notify {user.get('username')} ({event}): {exc}")
        return False
    return True


async def notify_admins(event: str, *, title: str, message: str, data: dict | None = None) -> int:
    """Send ``event`` to every enabled administrator who chose it. Never raises."""
    try:
        admins = [user for user in store.list_users() if user.get("role") == "admin" and user.get("enabled")]
    except Exception:
        return 0
    sent = 0
    for admin in admins:
        if await notify_user(admin["id"], event, title=title, message=message, data=data):
            sent += 1
    return sent
