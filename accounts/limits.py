"""Usage limits for users: how many requests and downloads (and how much) in a rolling period.

Administrators set one rule for every user (``AUTH_USER_LIMITS``) and can give
someone their own (``users.usage_limits`` with ``custom: true``). Administrators
have no limits; guests have their own hourly ones (``core.GuestLimit``).

What counts:

* requests: book requests a user made (their watches' included), except ones
  they cancelled;
* downloads and gigabytes: what was downloaded directly for them, by them or by
  their watches. Requests an administrator approved don't count, since an
  administrator chose to download them.
"""
from __future__ import annotations

import json
from datetime import timedelta

from quart import current_app, has_app_context

from . import store
from .permissions import CAP_ADMIN, has_capability

PERIODS = {1: "day", 7: "week", 30: "month"}
DEFAULT_PERIOD = 7
MAX_COUNT = 10_000
MAX_GIGABYTES = 100_000
CONFIG_KEY = "AUTH_USER_LIMITS"


class LimitError(ValueError):
    pass


# Watches run from the scheduler, outside any app context: app.py hands over its config.
_config_source: dict | None = None


def configure(config) -> None:
    global _config_source
    _config_source = config


def _config():
    return current_app.config if has_app_context() else (_config_source or {})


def normalize(data: dict | None) -> dict:
    """Validated limits: ``{"days", "requests", "downloads", "gigabytes"}``; ``None`` means no limit."""
    data = data if isinstance(data, dict) else {}
    try:
        days = int(data.get("days") or DEFAULT_PERIOD)
    except (TypeError, ValueError):
        raise LimitError("Choose a day, a week or a month.")
    if days not in PERIODS:
        raise LimitError("Choose a day, a week or a month.")
    cleaned: dict = {"days": days}
    for key, what, cast, ceiling in (("requests", "Requests", int, MAX_COUNT),
                                     ("downloads", "Downloads", int, MAX_COUNT),
                                     ("gigabytes", "Gigabytes", float, MAX_GIGABYTES)):
        value = data.get(key)
        if value is None or str(value).strip() == "":
            cleaned[key] = None
            continue
        try:
            number = cast(float(value)) if cast is int else round(float(value), 2)
        except (TypeError, ValueError):
            raise LimitError(f"{what} must be a number, or blank for no limit.")
        if number < 0 or number > ceiling:
            raise LimitError(f"{what} must be between 0 and {ceiling}, or blank for no limit.")
        cleaned[key] = number
    return cleaned


def is_limited(limits: dict | None) -> bool:
    return bool(limits) and any(limits.get(key) is not None for key in ("requests", "downloads", "gigabytes"))


def default_limits() -> dict:
    value = _config().get(CONFIG_KEY) or {}
    if isinstance(value, str):  # from an environment variable
        try:
            value = json.loads(value)
        except ValueError:
            value = {}
    try:
        return normalize(value)
    except LimitError:
        return normalize({})


def user_setting(user: dict | None) -> dict:
    """What's stored on the user: ``{"custom": bool, ...limits}``."""
    stored = (user or {}).get("usage_limits") or {}
    if not stored.get("custom"):
        return {"custom": False, **normalize({})}
    try:
        return {"custom": True, **normalize(stored)}
    except LimitError:
        return {"custom": False, **normalize({})}


def effective(user: dict | None) -> dict | None:
    """The limits that apply to ``user`` right now, or ``None`` (administrators, guests, sign-in off)."""
    if not user or user.get("guest") or user.get("implicit") or user.get("id") is None:
        return None
    if has_capability(user, CAP_ADMIN):
        return None
    setting = user_setting(user)
    limits = {key: setting[key] for key in ("days", "requests", "downloads", "gigabytes")} if setting["custom"] \
        else default_limits()
    return limits if is_limited(limits) else None


def _period_text(days: int) -> str:
    return {1: "a day", 7: "a week", 30: "a month"}[days]


def _wait_text(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    if minutes < 90:
        return "a minute" if minutes == 1 else f"{minutes} minutes"
    hours = round(minutes / 60)
    if hours < 36:
        return f"{hours} hours"
    return f"{round(hours / 24)} days"


def usage(user: dict, limits: dict) -> dict:
    since = store.utc_now() - timedelta(days=limits["days"])
    requests = store.request_times(user["id"], since)
    downloads = store.download_usage(user["id"], since)
    return {"since": since, "requests": requests, "downloads": downloads}


def _seconds_until(created_iso: str, days: int) -> float:
    created = store.parse_iso(created_iso)
    if created is None:
        return 0
    return (created + timedelta(days=days) - store.utc_now()).total_seconds()


def request_blocked(user: dict) -> str:
    """Why ``user`` can't send another request now ("" if they can)."""
    limits = effective(user)
    if not limits or limits["requests"] is None:
        return ""
    times = usage(user, limits)["requests"]
    if len(times) < limits["requests"]:
        return ""
    if limits["requests"] == 0:
        return "Your account can't send requests."
    # The oldest one in the window has to age out first.
    wait = _seconds_until(times[len(times) - limits["requests"]], limits["days"])
    return (f"You've sent your {limits['requests']} request{'s' if limits['requests'] != 1 else ''} "
            f"for {_period_text(limits['days'])}. You can request again in about {_wait_text(wait)}.")


def download_blocked(user: dict, size_bytes: int = 0) -> str:
    """Why ``user`` can't download something this big now ("" if they can)."""
    limits = effective(user)
    if not limits or (limits["downloads"] is None and limits["gigabytes"] is None):
        return ""
    rows = usage(user, limits)["downloads"]  # oldest first: (created_at, size_bytes)
    period = _period_text(limits["days"])
    if limits["downloads"] is not None and len(rows) >= limits["downloads"]:
        if limits["downloads"] == 0:
            return "Your account can't download directly."
        wait = _seconds_until(rows[len(rows) - limits["downloads"]][0], limits["days"])
        return (f"You've used your {limits['downloads']} download{'s' if limits['downloads'] != 1 else ''} "
                f"for {period}. You can download again in about {_wait_text(wait)}.")
    if limits["gigabytes"] is not None:
        allowance = int(limits["gigabytes"] * 1024 ** 3)
        used = sum(size for _created, size in rows)
        if used + size_bytes > allowance:
            if size_bytes > allowance:
                return (f"This is bigger than your {format_gb(limits['gigabytes'])} GB of downloads for {period}.")
            # Wait until enough older downloads age out of the window.
            freed, wait = 0, 0.0
            for created, size in rows:
                freed += size
                wait = _seconds_until(created, limits["days"])
                if used - freed + size_bytes <= allowance:
                    break
            return (f"This would go over your {format_gb(limits['gigabytes'])} GB of downloads for {period} "
                    f"({format_gb(used / 1024 ** 3)} GB used). You'll have room in about {_wait_text(wait)}.")
    return ""


def format_gb(value: float) -> str:
    return f"{value:.1f}".rstrip("0").rstrip(".") if value < 100 else f"{value:.0f}"


def summary(user: dict | None) -> dict | None:
    """What someone can see about their own limits and how much they've used."""
    limits = effective(user)
    if not limits:
        return None
    used = usage(user, limits)
    return {
        "days": limits["days"],
        "period": PERIODS[limits["days"]],
        "requests": {"limit": limits["requests"], "used": len(used["requests"])},
        "downloads": {"limit": limits["downloads"], "used": len(used["downloads"])},
        "gigabytes": {"limit": limits["gigabytes"],
                      "used": round(sum(size for _c, size in used["downloads"]) / 1024 ** 3, 2)},
    }
