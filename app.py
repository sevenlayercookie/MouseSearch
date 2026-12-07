# app.py - Quart (async) version
from quart import Quart, request, render_template, Response, jsonify, send_file, g
import httpx
import json
import copy
import html
import argparse
import os
import posixpath
import time
import hashlib
import collections
import math
import shutil
import filecmp
import uuid
import sqlite3
import ipaddress
from difflib import SequenceMatcher
from typing import Any

from datetime import datetime, timedelta, timezone
from dotenv import load_dotenv, dotenv_values
from httpx import Limits, Timeout, AsyncHTTPTransport
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from urllib.parse import parse_qsl, unquote, urlparse

import re
from pathlib import Path

import logging # for hypercorn logging
import sys # for stderr logging

from static.language_dict import language_dict

import asyncio
try:
    from rapidfuzz import fuzz
except ImportError:
    fuzz = None
RAPIDFUZZ_AVAILABLE = fuzz is not None

from clients import get_torrent_client, get_client_display_name, get_available_clients
from hashing import calculate_torrent_hash_from_url, calculate_torrent_hash_from_bytes
from hardcover.client import HardcoverAPIError, HardcoverClient
import kindle
from hardcover.resolver import HardcoverBatchRunner, HardcoverEnrichmentConfig, HardcoverResolver, metadata_from_search_candidate
from watches import runner as watch_runner, store as watch_store
from watches.routes import watches_bp
from accounts import book_requests as account_requests, core as accounts, routes as account_routes, store as account_store
from accounts import oauth as account_oauth, passkeys as account_passkeys
from accounts import notifications as account_notifications
from accounts import limits as account_limits
from accounts import wishes as account_wishes
from accounts import seeding as account_seeding
from accounts.permissions import content_blocked, content_limits, has_content_limits
from accounts.permissions import CAP_ADMIN, CAP_DOWNLOAD, CAP_REQUEST, CAP_STATUS, POLICY_UNRESTRICTED, direct_download_decision, has_capability

# --- SCHEDULER AND STATE SETUP ---
app = Quart(__name__)

UPSTREAM_CLIENT: httpx.AsyncClient | None = None
MAM_PROXY_CLIENT: httpx.AsyncClient | None = None
HARDCOVER_CLIENT: HardcoverClient | None = None
# Clients for users' own linked Hardcover tokens, keyed by token. Each keeps
# its own library cache, so one person's statuses never show for another.
HARDCOVER_PERSONAL_CLIENTS: dict[str, HardcoverClient] = {}
HARDCOVER_USER_BOOK_PRELOADS_ACTIVE: set[int] = set()

torrent_client = None
mam_session_cookies = {}
mam_session_cookie_lock = asyncio.Lock()
MAM_PROXY_FALLBACK_STATUS_CODES = {407, 502, 503, 504}
mam_proxy_route_state = {
    "route": "direct",
    "message": "No MAM proxy configured. MAM requests are going direct.",
    "last_error": "",
}

# --- Monitoring & Caching Globals ---
monitoring_state = {} 
monitor_task = None
torrent_status_cache = {}
CACHE_TTL = 2.0
pending_mid_resolutions = {}  # Maps MID -> {"added_at": timestamp, "metadata": {...}}

# --- SSE Globals ---
connected_websockets = set() 
hardcover_enrichment_batches = {}
HARDCOVER_ENRICHMENT_BATCH_TTL_SECONDS = 10 * 60
hardcover_series_response_cache = {}
HARDCOVER_SERIES_CACHE_TTL_SECONDS = 6 * 60 * 60

# --- RATE LIMITING HELPER ---
class LeakyBucket:
    """
    Enforces a rate limit of `limit` requests per `period` seconds.
    """
    def __init__(self, limit, period):
        self.limit = limit
        self.period = period
        self.tokens = limit
        self.last_update = time.monotonic()
        self.lock = asyncio.Lock()

    async def acquire(self):
        async with self.lock:
            now = time.monotonic()
            elapsed = now - self.last_update
            self.last_update = now
            
            # Refill tokens
            new_tokens = elapsed * (self.limit / self.period)
            self.tokens = min(self.limit, self.tokens + new_tokens)
            
            if self.tokens >= 1:
                self.tokens -= 1
                return True
            
            # Calculate wait time if empty
            wait_time = (1 - self.tokens) * (self.period / self.limit)
            return wait_time

# 120 requests per 60 seconds (Shared limit)
mam_autosuggest_limiter = LeakyBucket(120, 60.0)
AUTOSUGGEST_RESPONSE_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60.0
AUTOSUGGEST_RESPONSE_CACHE_MAX_ENTRIES = 1000
autosuggest_cache_db_conn = None
autosuggest_cache_db_lock = asyncio.Lock()
AUTOSUGGEST_CACHE_DB_PATH = None

RESULT_DISPLAY_FIELDS = [
    "date_uploaded",
    "file_type",
    "file_size",
    "snatches",
    "seeders",
    "category",
    "language",
    "narrator",
    "series",
]
RESULTS_SORT_MODES = {
    "quality_desc",
    "date_uploaded_desc",
    "date_uploaded_asc",
    "author_asc",
    "author_desc",
    "title_asc",
    "title_desc",
    "seeders_desc",
    "seeders_asc",
    "snatches_desc",
    "snatches_asc",
    "size_desc",
    "size_asc",
}
DEFAULT_RESULTS_SORT_MODE = "quality_desc"
# Modes missing here (quality, author) have no MAM equivalent and are only sorted client-side.
MAM_SORT_TYPES_BY_RESULTS_SORT_MODE = {
    "date_uploaded_desc": "dateDesc",
    "date_uploaded_asc": "dateAsc",
    "title_asc": "titleAsc",
    "title_desc": "titleDesc",
    "seeders_desc": "seedersDesc",
    "seeders_asc": "seedersAsc",
    "snatches_desc": "snatchedDesc",
    "snatches_asc": "snatchedAsc",
    "size_desc": "sizeDesc",
    "size_asc": "sizeAsc",
}
LANGUAGE_BY_ID = {str(value): name for name, value in language_dict.items()}
DEFAULT_SEARCH_FILTER_DEFAULTS = {
    "searchType": "all",
    "search_scope": "torrents",
    "hide_downloaded": False,
    "search_in_title": True,
    "search_in_author": True,
    "search_in_series": True,
    "search_in_narrator": False,
    "search_in_description": False,
    "search_in_tags": False,
    "search_in_filenames": False,
    "language_ids": [str(language_dict.get("English", 1))],
    "main_cat": [],
    "category_ids": [],
    "flags_mode": "0",
    "flag_ids": [],
    "start_date": "",
    "end_date": "",
    "min_size": "",
    "max_size": "",
    "size_unit": "1048576",
    "min_seeders": "",
    "max_seeders": "",
    "min_leechers": "",
    "max_leechers": "",
    "min_snatched": "",
    "max_snatched": "",
}

LEGACY_CONFIG_ALIASES = {
    "LOCAL_TORRENT_DOWNLOAD_PATH": ("TORRENT_DOWNLOAD_PATH",),
}

def normalize_result_display_fields(value, fallback):
    allowed = set(RESULT_DISPLAY_FIELDS)
    if isinstance(value, list):
        items = [str(item).strip() for item in value if str(item).strip()]
        return [item for item in items if item in allowed]
    if isinstance(value, str):
        items = [item.strip() for item in value.split(",") if item.strip()]
        return [item for item in items if item in allowed] if items else fallback
    return fallback


def normalize_results_sort_mode(value):
    normalized = str(value or "").strip()
    if normalized in RESULTS_SORT_MODES:
        return normalized
    return DEFAULT_RESULTS_SORT_MODE


def mam_sort_type_for_results_sort_mode(value):
    return MAM_SORT_TYPES_BY_RESULTS_SORT_MODE.get(normalize_results_sort_mode(value), "default")


def coerce_bool(val, default: bool) -> bool:
    # Already a bool? Keep it.
    if isinstance(val, bool):
        return val

    # None / empty string => use default (don’t silently flip off)
    if val is None:
        return default
    if isinstance(val, str) and val.strip() == "":
        return default

    # Int-like values
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        if val == 1:
            return True
        if val == 0:
            return False
        return default

    # String values
    s = str(val).strip().lower()
    true_set = {"true", "1", "t", "yes", "y", "on"}
    false_set = {"false", "0", "f", "no", "n", "off"}

    if s in true_set:
        return True
    if s in false_set:
        return False

    # Unknown value => default
    return default


def parse_size_to_gb(size_value, default=0.0):
    """Parse a tracker-style size string into GiB-equivalent GB."""
    if size_value is None:
        return default

    if isinstance(size_value, (int, float)) and not isinstance(size_value, bool):
        return float(size_value)

    text = str(size_value).strip().replace(",", "")
    if not text:
        return default

    match = re.fullmatch(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+))\s*([KMGT]?i?B|[KMGT]?B)?", text, re.IGNORECASE)
    if not match:
        return default

    try:
        value = float(match.group(1))
    except (ValueError, TypeError):
        return default

    unit = (match.group(2) or "GB").upper()
    if unit in {"TIB", "TB"}:
        return value * 1024
    if unit in {"GIB", "GB"}:
        return value
    if unit in {"MIB", "MB"}:
        return value / 1024
    if unit in {"KIB", "KB"}:
        return value / (1024 * 1024)
    if unit == "B":
        return value / (1024 * 1024 * 1024)
    return value


def coerce_legacy_gb_to_mb(value, default=0.0):
    gb_value = parse_size_to_gb(value, default=None)
    if gb_value is None:
        return default
    return gb_value * 1024


def normalize_string_list(value):
    if isinstance(value, list):
        items = [str(item).strip() for item in value]
    elif isinstance(value, str):
        stripped = value.strip()
        items = [stripped] if stripped else []
    else:
        items = []

    unique = []
    seen = set()
    for item in items:
        if not item:
            continue
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique


def normalize_info_hash(value) -> str:
    return str(value or "").strip().lower()


def normalize_monitoring_state_keys():
    normalized_state = {}
    for raw_hash, state in list(monitoring_state.items()):
        normalized_hash = normalize_info_hash(raw_hash)
        if not normalized_hash:
            continue
        existing = normalized_state.get(normalized_hash, {})
        merged = dict(existing)
        merged.update(state or {})
        normalized_state[normalized_hash] = merged

    monitoring_state.clear()
    monitoring_state.update(normalized_state)


def make_autosuggest_cache_key(raw_query, query_candidates, lang_ids, main_cats, selected_fields, suggestion_limit):
    payload = {
        "schema": 2,
        "q": normalize_spaces(raw_query).lower(),
        "candidates": [str(item) for item in (query_candidates or [])],
        "lang_ids": sorted({str(item) for item in (lang_ids or [])}),
        "main_cats": sorted({str(item) for item in (main_cats or [])}),
        "fields": [str(item) for item in (selected_fields or [])],
        "limit": int(suggestion_limit),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


async def get_cached_autosuggest_response(cache_key):
    if not await ensure_autosuggest_cache_db():
        return None

    now = time.time()
    async with autosuggest_cache_db_lock:
        conn = autosuggest_cache_db_conn
        if conn is None:
            return None

        row = conn.execute(
            "SELECT payload, expires_at FROM autosuggest_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
        if not row:
            return None

        payload_text, expires_at = row
        if float(expires_at) <= now:
            conn.execute("DELETE FROM autosuggest_cache WHERE cache_key = ?", (cache_key,))
            conn.commit()
            return None

        conn.execute(
            "UPDATE autosuggest_cache SET updated_at = ? WHERE cache_key = ?",
            (now, cache_key),
        )
        conn.commit()

    try:
        payload = json.loads(payload_text)
    except (TypeError, json.JSONDecodeError):
        async with autosuggest_cache_db_lock:
            conn = autosuggest_cache_db_conn
            if conn is not None:
                conn.execute("DELETE FROM autosuggest_cache WHERE cache_key = ?", (cache_key,))
                conn.commit()
        return None

    return payload if isinstance(payload, list) else None


async def set_cached_autosuggest_response(cache_key, payload):
    if not await ensure_autosuggest_cache_db():
        return

    async with autosuggest_cache_db_lock:
        conn = autosuggest_cache_db_conn
        if conn is None:
            return

        if not isinstance(payload, list) or len(payload) == 0:
            conn.execute("DELETE FROM autosuggest_cache WHERE cache_key = ?", (cache_key,))
            conn.commit()
            return

        now = time.time()
        expires_at = now + AUTOSUGGEST_RESPONSE_CACHE_TTL_SECONDS
        payload_text = json.dumps(payload, separators=(",", ":"))

        conn.execute(
            """
            INSERT INTO autosuggest_cache (cache_key, payload, expires_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                payload = excluded.payload,
                expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
            """,
            (cache_key, payload_text, expires_at, now),
        )
        prune_autosuggest_cache_db_locked(conn, now)
        conn.commit()


def prune_autosuggest_cache_db_locked(conn, now_epoch):
    conn.execute("DELETE FROM autosuggest_cache WHERE expires_at <= ?", (now_epoch,))
    row = conn.execute("SELECT COUNT(*) FROM autosuggest_cache").fetchone()
    total = int(row[0]) if row else 0
    overflow = total - AUTOSUGGEST_RESPONSE_CACHE_MAX_ENTRIES
    if overflow > 0:
        conn.execute(
            """
            DELETE FROM autosuggest_cache
            WHERE cache_key IN (
                SELECT cache_key FROM autosuggest_cache
                ORDER BY updated_at ASC
                LIMIT ?
            )
            """,
            (overflow,),
        )


async def ensure_autosuggest_cache_db():
    global autosuggest_cache_db_conn
    async with autosuggest_cache_db_lock:
        if autosuggest_cache_db_conn is not None:
            return True

        db_path = AUTOSUGGEST_CACHE_DB_PATH
        if db_path is None:
            return False

        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS autosuggest_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_autosuggest_cache_expires_at ON autosuggest_cache(expires_at)"
            )
            prune_autosuggest_cache_db_locked(conn, time.time())
            conn.commit()
            autosuggest_cache_db_conn = conn
            return True
        except Exception as e:
            app.logger.error(f"Failed to initialize autosuggest sqlite cache: {e}")
            autosuggest_cache_db_conn = None
            return False


async def close_autosuggest_cache_db():
    global autosuggest_cache_db_conn
    async with autosuggest_cache_db_lock:
        if autosuggest_cache_db_conn is None:
            return
        autosuggest_cache_db_conn.close()
        autosuggest_cache_db_conn = None


def normalize_search_filter_defaults(value):
    defaults = copy.deepcopy(DEFAULT_SEARCH_FILTER_DEFAULTS)
    if not isinstance(value, dict):
        return defaults

    bool_fields = [
        "hide_downloaded",
        "search_in_title",
        "search_in_author",
        "search_in_series",
        "search_in_narrator",
        "search_in_description",
        "search_in_tags",
        "search_in_filenames",
    ]
    for field in bool_fields:
        defaults[field] = coerce_bool(value.get(field), defaults[field])

    for field in ["searchType", "search_scope"]:
        raw = value.get(field, defaults[field])
        text = str(raw).strip()
        defaults[field] = text if text else defaults[field]

    main_cats = normalize_string_list(value.get("main_cat", defaults["main_cat"]))
    if "all" in main_cats:
        main_cats = ["all"]
    defaults["main_cat"] = main_cats

    defaults["language_ids"] = normalize_string_list(value.get("language_ids", defaults["language_ids"]))
    defaults["category_ids"] = normalize_string_list(value.get("category_ids", defaults["category_ids"]))
    defaults["flag_ids"] = normalize_string_list(value.get("flag_ids", defaults["flag_ids"]))

    flags_mode = str(value.get("flags_mode", defaults["flags_mode"])).strip()
    defaults["flags_mode"] = flags_mode if flags_mode in {"0", "1"} else defaults["flags_mode"]

    text_fields = [
        "start_date",
        "end_date",
        "min_size",
        "max_size",
        "size_unit",
        "min_seeders",
        "max_seeders",
        "min_leechers",
        "max_leechers",
        "min_snatched",
        "max_snatched",
    ]
    for field in text_fields:
        raw = value.get(field, defaults[field])
        defaults[field] = str(raw).strip() if raw is not None else defaults[field]

    if not defaults["size_unit"]:
        defaults["size_unit"] = DEFAULT_SEARCH_FILTER_DEFAULTS["size_unit"]

    return defaults


AUTO_ORGANIZE_MEDIA_TYPES = [
    {"id": "13", "label": "Audiobooks"},
    {"id": "14", "label": "E-Books"},
    {"id": "15", "label": "Musicology"},
    {"id": "16", "label": "Radio"},
]
ALLOWED_AUTO_ORGANIZE_MAIN_CATS = {item["id"] for item in AUTO_ORGANIZE_MEDIA_TYPES}


def normalize_category_overrides(value):
    """
    Per-main-category overrides of the global auto-organize settings.

    A category only appears here if the user explicitly added a block for it, and
    every option inside a block is independently optional:

      root_path                      blank -> inherit the global organized path
      rel_path_template              None -> inherit the global template (switch off);
                                     blank -> no subfolder
      link_mode                      "" -> inherit AUTO_ORGANIZE_USE_COPY,
                                     otherwise "hardlink" or "copy". Useful when one
                                     library lives on a different filesystem, where
                                     hard links cannot work.
    """
    entries = []
    seen = set()

    for item in value if isinstance(value, list) else []:
        if not isinstance(item, dict):
            continue
        main_cat = str(item.get("main_cat") or "").strip()
        if main_cat not in ALLOWED_AUTO_ORGANIZE_MAIN_CATS or main_cat in seen:
            continue
        seen.add(main_cat)
        link_mode = str(item.get("link_mode") or "").strip().lower()
        if link_mode not in ("hardlink", "copy"):
            link_mode = ""
        entries.append({
            "main_cat": main_cat,
            "root_path": str(item.get("root_path") or "").strip(),
            # None (the switch is off) inherits the global template; "" means no subfolder.
            "rel_path_template": None if item.get("rel_path_template") is None
                                 else str(item.get("rel_path_template")).strip(),
            "link_mode": link_mode,
        })

    # Keep a stable order matching the media-type list rather than insertion order.
    order = [item["id"] for item in AUTO_ORGANIZE_MEDIA_TYPES]
    entries.sort(key=lambda entry: order.index(entry["main_cat"]))
    return entries


def migrate_type_specific_paths_to_overrides(config):
    """
    Fold legacy Type-Specific Paths into category overrides.

    Category overrides replace that section, so a DESTINATION_PATHS entry that was
    assigned to a media type becomes that media type's root_path override. Only
    fills gaps: an existing override for the same media type always wins, and the
    destination list itself is left untouched so nothing else breaks.
    """
    overrides = normalize_category_overrides(config.get("CATEGORY_OVERRIDES"))
    have_root = {e["main_cat"] for e in overrides if e["root_path"]}
    by_main_cat = {e["main_cat"]: e for e in overrides}
    migrated = 0

    for entry in config.get("DESTINATION_PATHS") or []:
        if not isinstance(entry, dict):
            continue
        main_cat = str(entry.get("default_main_cat") or "").strip()
        path = str(entry.get("path") or "").strip()
        if main_cat not in ALLOWED_AUTO_ORGANIZE_MAIN_CATS or not path or main_cat in have_root:
            continue

        existing = by_main_cat.get(main_cat)
        if existing:
            existing["root_path"] = path
        else:
            new_entry = {
                "main_cat": main_cat,
                "root_path": path,
                "rel_path_template": None,
                "link_mode": "",
            }
            overrides.append(new_entry)
            by_main_cat[main_cat] = new_entry
        have_root.add(main_cat)
        migrated += 1

    if migrated:
        logging.getLogger(__name__).info(
            f"Migrated {migrated} type-specific path(s) into category overrides."
        )
    return normalize_category_overrides(overrides)


def get_category_override(main_cat, overrides=None):
    """Return the override block for a main category, or None."""
    target = str(main_cat or "").strip()
    if not target:
        return None
    if overrides is None:
        overrides = app.config.get("CATEGORY_OVERRIDES") or []
    for entry in overrides:
        if entry.get("main_cat") == target:
            return entry
    return None


def normalize_destination_paths(value, fallback_path):
    fallback_root = str(fallback_path or "").strip()
    if not fallback_root:
        fallback_root = "/downloads/organized"

    entries = []

    if isinstance(value, list):
        for item in value:
            if isinstance(item, dict):
                raw_path = item.get("path") or item.get("root_path") or item.get("destination")
                raw_default = item.get("default_main_cat") or item.get("default_for") or item.get("media_type") or ""
                raw_torrent_category = (
                    item.get("default_torrent_category")
                    or item.get("default_client_category")
                    or item.get("torrent_category")
                    or item.get("client_category")
                    or ""
                )
            elif isinstance(item, str):
                raw_path = item
                raw_default = ""
                raw_torrent_category = ""
            else:
                continue

            path = str(raw_path or "").strip()
            if not path:
                continue

            default_main_cat = str(raw_default or "").strip()
            if default_main_cat not in ALLOWED_AUTO_ORGANIZE_MAIN_CATS:
                default_main_cat = ""
            default_torrent_category = str(raw_torrent_category or "").strip()

            entries.append({
                "path": path,
                "default_main_cat": default_main_cat,
                "default_torrent_category": default_torrent_category,
            })
    elif isinstance(value, str):
        path = value.strip()
        if path:
            entries.append({"path": path, "default_main_cat": "", "default_torrent_category": ""})

    if not entries:
        entries = [{"path": fallback_root, "default_main_cat": "", "default_torrent_category": ""}]

    seen_defaults = set()
    for entry in entries:
        default_main_cat = entry.get("default_main_cat", "")
        if not default_main_cat:
            continue
        if default_main_cat in seen_defaults:
            entry["default_main_cat"] = ""
            continue
        seen_defaults.add(default_main_cat)

    return entries


def normalize_type_specific_torrent_categories(value, fallback_destination_paths=None):
    entries = []

    if isinstance(value, list):
        for item in value:
            if not isinstance(item, dict):
                continue

            raw_default = item.get("default_main_cat") or item.get("default_for") or item.get("media_type") or ""
            raw_torrent_category = (
                item.get("default_torrent_category")
                or item.get("default_client_category")
                or item.get("torrent_category")
                or item.get("client_category")
                or ""
            )

            default_main_cat = str(raw_default or "").strip()
            if default_main_cat not in ALLOWED_AUTO_ORGANIZE_MAIN_CATS:
                continue

            default_torrent_category = str(raw_torrent_category or "").strip()
            if not default_torrent_category:
                continue

            entries.append({
                "default_main_cat": default_main_cat,
                "default_torrent_category": default_torrent_category,
            })

    if not entries and isinstance(fallback_destination_paths, list):
        for item in fallback_destination_paths:
            if not isinstance(item, dict):
                continue

            default_main_cat = str(item.get("default_main_cat") or "").strip()
            if default_main_cat not in ALLOWED_AUTO_ORGANIZE_MAIN_CATS:
                continue

            default_torrent_category = str(item.get("default_torrent_category") or "").strip()
            if not default_torrent_category:
                continue

            entries.append({
                "default_main_cat": default_main_cat,
                "default_torrent_category": default_torrent_category,
            })

    normalized = []
    seen_defaults = set()
    for entry in entries:
        default_main_cat = entry["default_main_cat"]
        if default_main_cat in seen_defaults:
            continue
        seen_defaults.add(default_main_cat)
        normalized.append(entry)

    return normalized


def apply_default_destination_path(default_path, destination_paths):
    default_root = str(default_path or "").strip() or FALLBACK_CONFIG["ORGANIZED_PATH"]
    normalized = normalize_destination_paths(destination_paths, default_root)

    extras = []
    for entry in normalized:
        path = str(entry.get("path") or "").strip()
        default_main_cat = str(entry.get("default_main_cat") or "").strip()
        has_type_specific_mapping = bool(default_main_cat)
        if not path:
            continue
        if path == default_root and not has_type_specific_mapping:
            continue
        extras.append({
            "path": path,
            "default_main_cat": default_main_cat,
            "default_torrent_category": "",
        })

    combined = [{"path": default_root, "default_main_cat": "", "default_torrent_category": ""}] + extras
    return default_root, combined


def get_organized_destination_root(torrent_meta: dict, config: dict | None = None) -> str:
    """Choose a per-book destination: explicit, category override, type-specific, then default."""
    active_config = config or app.config
    explicit_destination = str(torrent_meta.get("custom_destination_path") or "").strip()
    if explicit_destination:
        return explicit_destination

    main_cat = str(torrent_meta.get("main_cat") or "").strip()
    if main_cat:
        override = get_category_override(main_cat, active_config.get("CATEGORY_OVERRIDES") or [])
        override_root = str((override or {}).get("root_path") or "").strip()
        if override_root:
            return override_root

        destination_paths = normalize_destination_paths(
            active_config.get("DESTINATION_PATHS"),
            active_config.get("ORGANIZED_PATH") or FALLBACK_CONFIG["ORGANIZED_PATH"],
        )
        for destination in destination_paths:
            if str(destination.get("default_main_cat") or "").strip() == main_cat:
                mapped_path = str(destination.get("path") or "").strip()
                if mapped_path:
                    return mapped_path

    default_root = str(active_config.get("ORGANIZED_PATH") or "").strip()
    return default_root or FALLBACK_CONFIG["ORGANIZED_PATH"]


@app.before_serving
async def startup():
    # 1. Load the configuration FIRST
    await load_new_app_config()
    initialize_accounts()

    if await ensure_autosuggest_cache_db():
        app.logger.debug(f"Autosuggest sqlite cache ready at {AUTOSUGGEST_CACHE_DB_PATH}")
    else:
        app.logger.warning("Autosuggest sqlite cache unavailable; autosuggest cache disabled")

    if not RAPIDFUZZ_AVAILABLE:
        app.logger.warning(
            "rapidfuzz is not installed; autosuggest fuzzy scoring is using difflib fallback. "
            "Install requirements to enable rapidfuzz-based matching."
        )

    # 2. Use app.config (instead of initial_config) to check settings
    if app.config.get("ENABLE_FILESYSTEM_THUMBNAIL_CACHE", True):
        app.logger.debug("Cache cleanup task started")
        app.add_background_task(cleanup_cache_task)
        
    if app.config.get("AUTO_ORGANIZE_ON_SCHEDULE"):
        hours = int(app.config.get("AUTO_ORGANIZE_INTERVAL_HOURS", 1))
        misfire_grace_seconds = max(1, int(hours * 3600 * 0.8))
        scheduler.add_job(
            check_for_unorganized_torrents,
            'interval',
            hours=hours,
            id='organize_safety_net_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )

    
    if (app.config.get("AUTO_BUY_UPLOAD_ON_RATIO")
            or app.config.get("AUTO_BUY_UPLOAD_ON_BUFFER")
            or app.config.get("AUTO_BUY_UPLOAD_ON_BONUS")):
        interval_hours = int(app.config.get("AUTO_BUY_UPLOAD_CHECK_INTERVAL_HOURS", 6))
        misfire_grace_seconds = max(1, int(interval_hours * 3600 * 0.8))
        scheduler.add_job(
            check_and_buy_upload,
            'interval',
            hours=interval_hours,
            id='upload_check_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )
        scheduler.add_job(check_and_buy_upload, 'date', run_date=datetime.now() + timedelta(seconds=15), id='initial_upload_check_job')

    if app.config.get("ENABLE_DYNAMIC_IP_UPDATE"):
        interval_seconds = int(
            app.config.get(
                "DYNAMIC_IP_CHECK_INTERVAL_SECONDS",
                FALLBACK_CONFIG["DYNAMIC_IP_CHECK_INTERVAL_SECONDS"],
            )
        )
        misfire_grace_seconds = max(1, int(interval_seconds * 0.8))
        scheduler.add_job(
            check_and_update_ip,
            'interval',
            seconds=interval_seconds,
            id='ip_check_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )
        scheduler.add_job(check_and_update_ip, 'date', run_date=datetime.now() + timedelta(seconds=5), id='initial_ip_check_job')
    
    if app.config.get("AUTO_BUY_VIP"):
        interval_hours = int(app.config.get("AUTO_BUY_VIP_INTERVAL_HOURS", 24))
        misfire_grace_seconds = max(1, int(interval_hours * 3600 * 0.8))
        scheduler.add_job(
            auto_buy_vip,
            'interval',
            hours=interval_hours,
            id='vip_buy_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )
        scheduler.add_job(auto_buy_vip, 'date', run_date=datetime.now() + timedelta(seconds=10), id='initial_vip_buy_job')
        app.logger.info("AUTO_BUY_VIP started")

    sync_watches_scheduler_job()
    # Books people asked for that weren't on MAM: each is looked for every few hours.
    scheduler.add_job(
        account_health_watch_job,
        'interval',
        minutes=int(account_seeding.CHECK_EVERY.total_seconds() // 60),
        id='account_health_watch_job',
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    scheduler.add_job(account_health_watch_job, 'date', run_date=datetime.now() + timedelta(seconds=45),
                      id='initial_account_health_watch_job', replace_existing=True)
    scheduler.add_job(
        check_wishes_job,
        'interval',
        minutes=30,
        id='wishes_check_job',
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )

    if not scheduler.running:
        scheduler.start()
        app.logger.debug("AsyncIOScheduler started")

    global UPSTREAM_CLIENT
    UPSTREAM_CLIENT = build_shared_async_client()
    await rebuild_mam_proxy_client()
    app.logger.debug("Shared httpx AsyncClient initialized")
    
    # --- Initialize Active Monitoring on Startup ---
    metadata = load_database()
    pending = [h for h, m in metadata.items() if m.get('status') == 'pending']
    if pending:
        app.logger.info(f"Startup: Found {len(pending)} pending torrents. Starting active monitoring.")
        current_time = time.time()
        for h in pending:
            normalized_hash = normalize_info_hash(h)
            if normalized_hash:
                monitoring_state[normalized_hash] = {"added_at": current_time - 20}
        start_monitoring_loop()


@app.after_serving
async def shutdown():
    if scheduler.running:
        scheduler.shutdown()
        app.logger.info("AsyncIOScheduler shutdown")
    watch_store.close()
    account_store.close()

    global HARDCOVER_CLIENT
    if HARDCOVER_CLIENT is not None:
        await HARDCOVER_CLIENT.aclose()
        HARDCOVER_CLIENT = None
    await close_personal_hardcover_clients()

    global UPSTREAM_CLIENT
    if UPSTREAM_CLIENT is not None:
        await UPSTREAM_CLIENT.aclose()
        UPSTREAM_CLIENT = None
        app.logger.info("Shared httpx AsyncClient closed")

    global MAM_PROXY_CLIENT
    if MAM_PROXY_CLIENT is not None:
        await MAM_PROXY_CLIENT.aclose()
        MAM_PROXY_CLIENT = None
        app.logger.info("Shared MAM proxy AsyncClient closed")

    await close_autosuggest_cache_db()
    
    global monitor_task
    if monitor_task:
        monitor_task.cancel()


# --- LOGGING CONFIGURATION (NOISY LIBS SILENCED) ---
def parse_log_level(value, default=logging.DEBUG):
    """Parse a string/int log level with fallback."""
    if isinstance(value, int):
        return value
    if not value:
        return default
    level = getattr(logging, str(value).upper(), None)
    return level if isinstance(level, int) else default


def parse_bool_env(value, default=False):
    """Parse boolean environment values like true/false/1/0/on/off."""
    if value is None:
        return default
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default


APP_LOG_LEVEL = parse_log_level(os.getenv("APP_LOG_LEVEL", "INFO"), logging.INFO)
LOG_HTTP_REQUESTS = parse_bool_env(os.getenv("LOG_HTTP_REQUESTS"), False)
LOG_HTTP_REQUESTS_INCLUDE_STATIC = parse_bool_env(os.getenv("LOG_HTTP_REQUESTS_INCLUDE_STATIC"), False)
LOG_HTTP_REQUESTS_INCLUDE_EVENTS = parse_bool_env(os.getenv("LOG_HTTP_REQUESTS_INCLUDE_EVENTS"), False)
HTTP_LOG_REDACT_QUERY_KEYS = {"q", "query", "url", "torrent_url", "download_link"}
HTTP_LOG_MAX_QUERY_LENGTH = 240
HTTP_LOG_QUIET_PATHS = {"/events"}
HTTP_LOG_STATIC_PREFIXES = ("/static/",)


def _client_ip_from_headers():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.headers.get("X-Real-IP") or request.remote_addr or "-"


def _sanitize_query_args():
    if not request.args:
        return ""
    parts = []
    for key in sorted(request.args.keys()):
        key_lower = key.lower()
        values = request.args.getlist(key)
        cleaned_values = []
        for raw in values:
            value = str(raw).replace("\n", " ").replace("\r", " ")
            if key_lower in HTTP_LOG_REDACT_QUERY_KEYS:
                cleaned_values.append(f"<redacted:{len(value)}>")
            else:
                cleaned_values.append(value if len(value) <= 80 else f"{value[:77]}...")
        if not cleaned_values:
            continue
        if len(cleaned_values) == 1:
            parts.append(f"{key}={cleaned_values[0]}")
        else:
            parts.append(f"{key}=[{','.join(cleaned_values)}]")
    joined = ", ".join(parts)
    if len(joined) > HTTP_LOG_MAX_QUERY_LENGTH:
        joined = f"{joined[:HTTP_LOG_MAX_QUERY_LENGTH]}..."
    return joined


def _should_skip_http_log(path):
    if path in HTTP_LOG_QUIET_PATHS and not LOG_HTTP_REQUESTS_INCLUDE_EVENTS:
        return True
    if path.startswith(HTTP_LOG_STATIC_PREFIXES) and not LOG_HTTP_REQUESTS_INCLUDE_STATIC:
        return True
    if path in {"/favicon.ico", "/robots.txt"} and not LOG_HTTP_REQUESTS_INCLUDE_STATIC:
        return True
    return False


@app.before_request
async def _track_request_start():
    g.request_started_at = time.monotonic()
    incoming_request_id = (request.headers.get("X-Request-ID") or "").strip()
    g.request_id = incoming_request_id[:64] if incoming_request_id else uuid.uuid4().hex[:12]


@app.after_request
async def _log_http_request(response):
    request_id = getattr(g, "request_id", uuid.uuid4().hex[:12])
    response.headers["X-Request-ID"] = request_id

    if not LOG_HTTP_REQUESTS:
        return response

    path = request.path or "/"
    if _should_skip_http_log(path):
        return response

    started = getattr(g, "request_started_at", None)
    duration_ms = (time.monotonic() - started) * 1000 if started else 0.0
    status_code = int(response.status_code)

    log_msg = (
        f"[HTTP] req={request_id} ip={_client_ip_from_headers()} "
        f"{request.method} {path} status={status_code} duration_ms={duration_ms:.1f}"
    )
    query_summary = _sanitize_query_args()
    if query_summary:
        log_msg += f" query={query_summary}"

    if status_code >= 500:
        app.logger.error(log_msg)
    elif status_code >= 400:
        app.logger.warning(log_msg)
    else:
        app.logger.info(log_msg)

    return response


# Configure root logger
logging.basicConfig(
    level=APP_LOG_LEVEL,
    format='[%(asctime)s] [%(name)s] [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    stream=sys.stderr
)

# Silence noisy libraries
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("hpack").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("tzlocal").setLevel(logging.WARNING)
logging.getLogger("hypercorn.access").setLevel(logging.INFO)

if __name__ != '__main__':
    logger = logging.getLogger('hypercorn.error')
    app.logger.handlers = logger.handlers
    app.logger.setLevel(APP_LOG_LEVEL)
else:
    app.logger.setLevel(APP_LOG_LEVEL)

scheduler = AsyncIOScheduler()

load_dotenv()

DEFAULT_RELATIVE_PATH_TEMPLATE = os.getenv("DEFAULT_RELATIVE_PATH_TEMPLATE", "{Author}/{Title}")

# --- VERSIONING HELPER ---
def get_app_version():
    """Reads the version from version.txt in the root directory."""
    try:
        version_file = Path("version.txt")
        if version_file.exists():
            with open(version_file, "r") as f:
                return f.read().strip()
    except Exception as e:
        app.logger.warning(f"Could not read version.txt: {e}")
    return "dev" # Default fallback

def compute_static_asset_version() -> str:
    """Content hash of the app's own JS/CSS, appended to their URLs so browsers refetch them after an update."""
    digest = hashlib.sha1()
    static = Path(app.static_folder)
    # Every script in js/, so a new one can't be left out and stay cached for a year.
    for path in [*sorted((static / "js").glob("*.js")), static / "style.css"]:
        try:
            digest.update(path.read_bytes())
        except OSError:
            pass
    return digest.hexdigest()[:12]

STATIC_ASSET_VERSION = compute_static_asset_version()

# Inject APP_VERSION into all templates
@app.context_processor
def inject_version():
    return dict(APP_VERSION=get_app_version(), STATIC_ASSET_VERSION=STATIC_ASSET_VERSION)
    
# Define fallback values
FALLBACK_CONFIG = {
    "QUART_SECRET_KEY": os.urandom(24).hex(),
    "MAM_API_URL": "https://www.myanonamouse.net",
    "TORRENT_CLIENT_TYPE": "qbittorrent",
    "TORRENT_CLIENT_URL": "http://localhost:8080",
    "TORRENT_CLIENT_USERNAME": "admin",
    "TORRENT_CLIENT_PASSWORD": "",
    "TORRENT_CLIENT_CATEGORY": "",
    "QBITTORRENT_VERIFY_WEBUI_CERTIFICATE": True,
    "RTORRENT_DIGEST_AUTH": False,
    "MAM_ID": "",
    "MAM_PROXY_ENABLED": False,
    "MAM_PROXY_URL": "",
    "MAM_PROXY_ONLY": True,
    "MAM_PROXY_FALLBACK_DIRECT": True,
    "DATA_PATH": "./data",
    "ORGANIZED_PATH": "/downloads/organized",
    "DESTINATION_PATHS": [
        {"path": "/downloads/organized", "default_main_cat": "", "default_torrent_category": ""}
    ],
    "TYPE_SPECIFIC_TORRENT_CATEGORIES": [],
    "CATEGORY_OVERRIDES": [],
    # 2: a blank path template means no subfolder (before, it meant {Author}/{Title}).
    "PATH_TEMPLATE_VERSION": 2,
    "LOCAL_TORRENT_DOWNLOAD_PATH": "/downloads/torrents",
    "REMOTE_TORRENT_DOWNLOAD_PATH": "",
    "REL_PATH_TEMPLATE": DEFAULT_RELATIVE_PATH_TEMPLATE,
    "AUTO_ORGANIZE_ON_ADD": False,
    "AUTO_ORGANIZE_ON_SCHEDULE": False,
    "AUTO_ORGANIZE_INTERVAL_HOURS": 1,
    "AUTO_ORGANIZE_USE_COPY": False,
    "AUTO_ORGANIZE_SAVE_COVER": False,
    "HAPTICS_ENABLED": True,
    "ENABLE_DYNAMIC_IP_UPDATE": False,
    "DYNAMIC_IP_CHECK_INTERVAL_SECONDS": 300,
    "DYNAMIC_IP_STALE_RESPONSE_SECONDS": 86400,
    "DYNAMIC_IP_UPDATE_INTERVAL_HOURS": 3,
    "AUTO_BUY_VIP": False,
    "AUTO_BUY_VIP_INTERVAL_HOURS": 24,
    "AUTO_BUY_UPLOAD_ON_RATIO": False,
    "AUTO_BUY_UPLOAD_RATIO_THRESHOLD": 1.5,
    "AUTO_BUY_UPLOAD_RATIO_AMOUNT": 50,
    "AUTO_BUY_UPLOAD_ON_BUFFER": False,
    "AUTO_BUY_UPLOAD_BUFFER_THRESHOLD": 10,
    "AUTO_BUY_UPLOAD_BUFFER_AMOUNT": 50,
    "AUTO_BUY_UPLOAD_ON_BONUS": False,
    "AUTO_BUY_UPLOAD_BONUS_THRESHOLD": 5000,
    "AUTO_BUY_UPLOAD_BONUS_AMOUNT": 50,
    "AUTO_BUY_UPLOAD_CHECK_INTERVAL_HOURS": 6,
    "BLOCK_DOWNLOAD_ON_LOW_BUFFER": True,
    "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD": False,
    "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_ENABLED": False,
    "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB": 0,
    "ENABLE_FILESYSTEM_THUMBNAIL_CACHE": True,
    "THUMBNAIL_CACHE_MAX_SIZE_MB": 500,
    "MAX_SEARCH_RESULTS": 50,
    "MAX_AUTOCOMPLETE_RESULTS": 20,
    "WATCHES_ENABLED": False,
    "WATCHES_ALLOW_WEDGES": False,
    "WATCHES_WEDGE_RESERVE": 5,
    "WATCHES_UNSAT_RESERVE": 10,
    "WATCHES_MIN_RATIO": 2.0,
    "WATCHES_DAILY_GRAB_LIMIT": 10,
    "WATCHES_ALLOW_USERS": True,
    "HARDCOVER_ENRICHMENT_ENABLED": True,
    "HARDCOVER_API_TOKEN": "",
    "HARDCOVER_API_URL": "https://api.hardcover.app/v1/graphql",
    "HARDCOVER_USER_AGENT": "MouseSearch Hardcover Enrichment",
    "HARDCOVER_RATE_LIMIT": 60,
    "HARDCOVER_MATCH_THRESHOLD": 78.0,
    "HARDCOVER_CONCURRENCY": 6,
    "HARDCOVER_SEARCH_PER_PAGE": 5,
    "RESULTS_DISPLAY_FIELDS": ["narrator", "series", "file_size", "file_type", "seeders"],
    "RESULTS_SORT_MODE": DEFAULT_RESULTS_SORT_MODE,
    "SEARCH_FILTER_DEFAULTS": copy.deepcopy(DEFAULT_SEARCH_FILTER_DEFAULTS),
    "KINDLE_ENABLED": False,
    "KINDLE_AUTO_SEND": False,
    "KINDLE_EMAIL": "",
    "KINDLE_FROM_EMAIL": "",
    "KINDLE_SMTP_HOST": "",
    "KINDLE_SMTP_PORT": 587,
    "KINDLE_SMTP_SECURITY": "starttls",
    "KINDLE_SMTP_USERNAME": "",
    "KINDLE_SMTP_PASSWORD": "",
    **accounts.CONFIG_DEFAULTS,
}
ENV_ONLY_CONFIG_KEYS = {"QBITTORRENT_VERIFY_WEBUI_CERTIFICATE"}

# Set up data directory and paths
DATA_PATH = Path(os.getenv("DATA_PATH", FALLBACK_CONFIG["DATA_PATH"])).resolve()
DATA_PATH.mkdir(parents=True, exist_ok=True)
AUTOSUGGEST_CACHE_DB_PATH = DATA_PATH / "autosuggest_cache.sqlite3"

UPLOAD_CREDIT_COST_PER_GB = 500
UPLOAD_CREDIT_MIN_GB = 50
UPLOAD_MAX_AFFORDABLE_LITERAL = "Max Affordable "
VIP_COST_PER_WEEK = 1250
VIP_MAX_WEEKS = 12.85
VIP_MIN_WEEKS = 1
VALID_VIP_DURATIONS = {"4", "8", "12", "max"}

CONFIG_FILE = DATA_PATH / "config.json"
DATABASE_FILE = DATA_PATH / "database.json"
IP_STATE_FILE = DATA_PATH / "ip_state.json"
watch_store.configure(DATA_PATH / "watches.db")
app.register_blueprint(watches_bp)
account_store.configure(DATA_PATH / "users.db")
accounts.init_app(app)
app.register_blueprint(account_routes.accounts_bp)
app.register_blueprint(account_requests.book_requests_bp)
app.register_blueprint(account_passkeys.passkeys_bp)
app.register_blueprint(account_oauth.oauth_bp)
ENV_FILE = Path(".env")


# --- Setup:thumbnail cache ---
THUMB_CACHE_DIR = DATA_PATH / "cache/thumbnails"

# These will be set from config
ORGANIZED_PATH = None
LOCAL_TORRENT_DOWNLOAD_PATH = None
REMOTE_TORRENT_DOWNLOAD_PATH = None


def build_shared_async_client(*, proxy: str | None = None, timeout: Timeout | None = None) -> httpx.AsyncClient:
    transport = AsyncHTTPTransport(http2=True, retries=2)
    limits = Limits(max_connections=200, max_keepalive_connections=50, keepalive_expiry=120.0)
    resolved_timeout = timeout or Timeout(connect=5.0, read=15.0, write=15.0, pool=None)
    client_kwargs = {
        "transport": transport,
        "limits": limits,
        "timeout": resolved_timeout,
        "follow_redirects": True,
    }
    if proxy:
        client_kwargs["proxy"] = proxy
    return httpx.AsyncClient(**client_kwargs)


async def rebuild_mam_proxy_client():
    global MAM_PROXY_CLIENT

    if MAM_PROXY_CLIENT is not None:
        await MAM_PROXY_CLIENT.aclose()
        MAM_PROXY_CLIENT = None

    proxy_url = current_mam_proxy_url()
    if not proxy_url:
        reset_mam_proxy_route_state()
        return

    try:
        MAM_PROXY_CLIENT = build_shared_async_client(proxy=proxy_url)
        reset_mam_proxy_route_state()
        if proxy_url.lower().startswith("socks5://"):
            app.logger.warning(
                "[MAM-PROXY] Proxy URL uses socks5://. Prefer socks5h:// for remote DNS resolution."
            )
    except Exception as exc:
        MAM_PROXY_CLIENT = None
        update_mam_proxy_route_state(
            "error",
            "Proxy is configured for MyAnonamouse traffic, but the proxy client could not be initialized.",
            last_error=str(exc),
        )
        app.logger.error("[MAM-PROXY] Failed to initialize proxy client: %s", exc)


async def request_with_optional_proxy(
    method: str,
    url: str,
    *,
    track_proxy_status: bool = False,
    force_proxy: bool = False,
    force_direct: bool = False,
    allow_fallback: bool | None = None,
    **kwargs,
) -> httpx.Response:
    proxy_url = current_mam_proxy_url()
    proxy_only = coerce_bool(app.config.get("MAM_PROXY_ONLY"), FALLBACK_CONFIG["MAM_PROXY_ONLY"])
    fallback_direct = coerce_bool(
        app.config.get("MAM_PROXY_FALLBACK_DIRECT"),
        FALLBACK_CONFIG["MAM_PROXY_FALLBACK_DIRECT"],
    ) if allow_fallback is None else bool(allow_fallback)
    should_use_proxy = (not force_direct) and bool(proxy_url) and (force_proxy or track_proxy_status or not proxy_only)

    if force_proxy and not proxy_url:
        raise RuntimeError("Proxy route requested, but no proxy URL is configured.")

    async def perform_direct_request() -> httpx.Response:
        if UPSTREAM_CLIENT is not None:
            return await UPSTREAM_CLIENT.request(method, url, **kwargs)
        async with build_shared_async_client() as client:
            return await client.request(method, url, **kwargs)

    if not should_use_proxy:
        response = await perform_direct_request()
        if track_proxy_status:
            update_mam_proxy_route_state(
                "direct",
                "No MAM proxy configured. MAM requests are going direct.",
            )
        return response

    proxy_error: Exception | None = None
    proxy_response: httpx.Response | None = None

    if MAM_PROXY_CLIENT is None:
        proxy_error = RuntimeError("Configured proxy client is not available.")
    else:
        try:
            proxy_response = await MAM_PROXY_CLIENT.request(method, url, **kwargs)
            if proxy_response.status_code in MAM_PROXY_FALLBACK_STATUS_CODES:
                status_code = int(proxy_response.status_code)
                await proxy_response.aclose()
                proxy_response = None
                proxy_error = RuntimeError(f"Proxy request returned HTTP {status_code}.")
            else:
                if track_proxy_status:
                    update_mam_proxy_route_state(
                        "proxy",
                        "MAM requests are using the configured proxy.",
                    )
                return proxy_response
        except httpx.RequestError as exc:
            proxy_error = exc
        except Exception as exc:
            proxy_error = exc

    error_text = str(proxy_error or "Unknown proxy error")
    if fallback_direct:
        try:
            response = await perform_direct_request()
            if track_proxy_status:
                update_mam_proxy_route_state(
                    "direct_fallback",
                    "Proxy is configured for MyAnonamouse traffic, but it is not reachable. "
                    "Requests are currently falling back to direct connection.",
                    last_error=error_text,
                )
            app.logger.warning("[MAM-PROXY] Proxy request failed; falling back direct: %s", error_text)
            return response
        except Exception as direct_exc:
            combined_error = f"{error_text} Direct fallback also failed: {direct_exc}"
            if track_proxy_status:
                update_mam_proxy_route_state(
                    "error",
                    "Proxy is configured for MyAnonamouse traffic, but it is not reachable and direct fallback also failed.",
                    last_error=combined_error,
                )
            raise direct_exc

    if track_proxy_status:
        update_mam_proxy_route_state(
            "error",
            "Proxy is configured for MyAnonamouse traffic, but it is not reachable. Direct fallback is disabled.",
            last_error=error_text,
        )
    raise proxy_error or RuntimeError("Proxy request failed.")


async def request_mam(method: str, url: str, **kwargs) -> httpx.Response:
    return await request_with_optional_proxy(method, url, track_proxy_status=True, **kwargs)


async def send_mam_stream(
    method: str,
    url: str,
    *,
    track_proxy_status: bool = True,
    follow_redirects: bool = False,
    **kwargs,
) -> httpx.Response:
    proxy_url = current_mam_proxy_url()
    fallback_direct = coerce_bool(
        app.config.get("MAM_PROXY_FALLBACK_DIRECT"),
        FALLBACK_CONFIG["MAM_PROXY_FALLBACK_DIRECT"],
    )
    should_use_proxy = bool(proxy_url)

    async def perform_direct_send() -> httpx.Response:
        if UPSTREAM_CLIENT is None:
            raise RuntimeError("Shared upstream client is not initialized.")
        req = UPSTREAM_CLIENT.build_request(method, url, **kwargs)
        return await UPSTREAM_CLIENT.send(req, stream=True, follow_redirects=follow_redirects)

    if not should_use_proxy:
        response = await perform_direct_send()
        if track_proxy_status:
            update_mam_proxy_route_state(
                "direct",
                "No MAM proxy configured. MAM requests are going direct.",
            )
        return response

    proxy_error: Exception | None = None
    proxy_response: httpx.Response | None = None

    if MAM_PROXY_CLIENT is None:
        proxy_error = RuntimeError("Configured proxy client is not available.")
    else:
        try:
            req = MAM_PROXY_CLIENT.build_request(method, url, **kwargs)
            proxy_response = await MAM_PROXY_CLIENT.send(req, stream=True, follow_redirects=follow_redirects)
            if proxy_response.status_code in MAM_PROXY_FALLBACK_STATUS_CODES:
                status_code = int(proxy_response.status_code)
                await proxy_response.aclose()
                proxy_response = None
                proxy_error = RuntimeError(f"Proxy request returned HTTP {status_code}.")
            else:
                if track_proxy_status:
                    update_mam_proxy_route_state(
                        "proxy",
                        "MAM requests are using the configured proxy.",
                    )
                return proxy_response
        except httpx.RequestError as exc:
            proxy_error = exc
        except Exception as exc:
            proxy_error = exc

    error_text = str(proxy_error or "Unknown proxy error")
    if fallback_direct:
        response = await perform_direct_send()
        if track_proxy_status:
            update_mam_proxy_route_state(
                "direct_fallback",
                "Proxy is configured for MyAnonamouse traffic, but it is not reachable. "
                "Requests are currently falling back to direct connection.",
                last_error=error_text,
            )
        app.logger.warning("[MAM-PROXY] Proxy streaming request failed; falling back direct: %s", error_text)
        return response

    if track_proxy_status:
        update_mam_proxy_route_state(
            "error",
            "Proxy is configured for MyAnonamouse traffic, but it is not reachable. Direct fallback is disabled.",
            last_error=error_text,
        )
    raise proxy_error or RuntimeError("Proxy request failed.")


def apply_legacy_config_aliases(target: dict, source):
    for canonical_key, aliases in LEGACY_CONFIG_ALIASES.items():
        canonical_value = source.get(canonical_key)
        if canonical_value not in (None, ""):
            target[canonical_key] = canonical_value
            continue

        for alias in aliases:
            legacy_value = source.get(alias)
            if legacy_value not in (None, ""):
                target[canonical_key] = legacy_value
                break


def get_local_torrent_download_path(config: dict) -> str:
    value = (
        config.get("LOCAL_TORRENT_DOWNLOAD_PATH")
        or config.get("TORRENT_DOWNLOAD_PATH")
        or FALLBACK_CONFIG["LOCAL_TORRENT_DOWNLOAD_PATH"]
    )
    return str(value).strip()


def get_remote_torrent_download_path(config: dict) -> str:
    return str(config.get("REMOTE_TORRENT_DOWNLOAD_PATH") or "").strip()


def _is_relative_to_remote_base(remote_path: str, remote_base: str) -> str | None:
    normalized_remote_path = posixpath.normpath(str(remote_path or "").strip())
    normalized_remote_base = posixpath.normpath(str(remote_base or "").strip())
    if not normalized_remote_path or not normalized_remote_base:
        return None

    rel_path = posixpath.relpath(normalized_remote_path, normalized_remote_base)
    if rel_path in {".", ""}:
        return ""
    if rel_path == ".." or rel_path.startswith("../"):
        return None
    return rel_path


def resolve_local_save_path(config: dict, remote_save_path: str | None) -> Path | None:
    local_base = get_local_torrent_download_path(config)
    remote_base = get_remote_torrent_download_path(config)
    raw_save_path = str(remote_save_path or "").strip()

    if raw_save_path:
        candidate = Path(raw_save_path)
        if local_base:
            local_base_path = Path(local_base).resolve()
            try:
                candidate_resolved = candidate.resolve()
            except Exception:
                candidate_resolved = candidate

            try:
                candidate_resolved.relative_to(local_base_path)
                return candidate_resolved
            except Exception:
                pass

        if remote_base and local_base:
            rel_path = _is_relative_to_remote_base(raw_save_path, remote_base)
            if rel_path is not None:
                mapped = Path(local_base)
                if rel_path:
                    mapped = mapped / Path(rel_path)
                return mapped.resolve()

        if candidate.exists():
            return candidate.resolve()

    if local_base:
        return Path(local_base).resolve()

    if raw_save_path:
        return Path(raw_save_path).resolve()

    return None


def resolve_local_content_path(config: dict, torrent_info: dict) -> Path | None:
    name = str((torrent_info or {}).get("name") or "").strip()
    if not name:
        return None

    save_path = resolve_local_save_path(config, (torrent_info or {}).get("save_path"))
    if save_path is not None:
        return save_path / Path(name)

    return Path(name)


def normalize_mam_cookie_value(value) -> str:
    raw = str(value or "").strip()
    for part in raw.split(";"):
        name, sep, val = part.strip().partition("=")
        if sep and name.strip() == "mam_id":
            return val.strip()
    return raw


async def sync_mam_session_cookie_from_response(response: httpx.Response | None) -> bool:
    global mam_session_cookies

    if response is None:
        return False

    response_cookies = dict(response.cookies)
    if not response_cookies:
        return False

    async with mam_session_cookie_lock:
        current_cookie = normalize_mam_cookie_value(mam_session_cookies.get("mam_id"))
        mam_session_cookies.update(response_cookies)

        rotated_cookie = normalize_mam_cookie_value(response_cookies.get("mam_id"))
        if not rotated_cookie:
            return False

        changed = rotated_cookie != current_cookie
        mam_session_cookies["mam_id"] = rotated_cookie

        if not changed:
            return changed

        display_cookie = format_cookie_for_display(rotated_cookie)
        if app.config.get("MAM_ID") != rotated_cookie:
            app.config["MAM_ID"] = rotated_cookie
            save_config(app.config)
            app.logger.info("[MAM-COOKIE] Persisted rotated session cookie from API response: %s", display_cookie)
        else:
            app.logger.info("[MAM-COOKIE] Refreshed in-memory session cookie from API response: %s", display_cookie)
        return True


def normalize_proxy_url(value) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = f"http://{raw}"
    return raw


def sanitize_proxy_url(url: str | None) -> str:
    raw_url = str(url or "").strip()
    if not raw_url:
        return ""

    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return "<invalid-proxy-url>"

    hostname = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    if parsed.username or parsed.password:
        netloc = f"<redacted>@{hostname}{port}" if hostname else "<redacted>"
    else:
        netloc = parsed.netloc or hostname

    return parsed._replace(netloc=netloc, query="", fragment="").geturl() or raw_url


def current_mam_proxy_url() -> str:
    if not coerce_bool(app.config.get("MAM_PROXY_ENABLED"), FALLBACK_CONFIG["MAM_PROXY_ENABLED"]):
        return ""
    return normalize_proxy_url(app.config.get("MAM_PROXY_URL"))


def mam_proxy_is_configured() -> bool:
    return bool(current_mam_proxy_url())


def mam_proxy_is_enabled() -> bool:
    return coerce_bool(app.config.get("MAM_PROXY_ENABLED"), FALLBACK_CONFIG["MAM_PROXY_ENABLED"])


def reset_mam_proxy_route_state():
    if not mam_proxy_is_enabled():
        mam_proxy_route_state.update({
            "route": "direct",
            "message": "MAM proxy is disabled. MAM requests are going direct.",
            "last_error": "",
        })
    elif mam_proxy_is_configured():
        mam_proxy_route_state.update({
            "route": "configured",
            "message": "Proxy configured. Route status will update after the next MAM request.",
            "last_error": "",
        })
    else:
        mam_proxy_route_state.update({
            "route": "direct",
            "message": "No MAM proxy configured. MAM requests are going direct.",
            "last_error": "",
        })


def update_mam_proxy_route_state(route: str, message: str, *, last_error: str = ""):
    mam_proxy_route_state.update({
        "route": route,
        "message": str(message or "").strip(),
        "last_error": str(last_error or "").strip(),
    })


def build_mam_proxy_status_payload() -> dict[str, Any]:
    enabled = mam_proxy_is_enabled()
    raw_proxy_url = normalize_proxy_url(app.config.get("MAM_PROXY_URL"))
    proxy_url = current_mam_proxy_url()
    proxy_only = coerce_bool(app.config.get("MAM_PROXY_ONLY"), FALLBACK_CONFIG["MAM_PROXY_ONLY"])
    fallback_direct = coerce_bool(
        app.config.get("MAM_PROXY_FALLBACK_DIRECT"),
        FALLBACK_CONFIG["MAM_PROXY_FALLBACK_DIRECT"],
    )
    route = str(mam_proxy_route_state.get("route") or "direct")
    last_error = str(mam_proxy_route_state.get("last_error") or "").strip()
    message = str(mam_proxy_route_state.get("message") or "").strip()

    if not enabled:
        route = "direct"
        level = "secondary"
        message = "MAM proxy is disabled. MAM requests are going direct."
    elif not proxy_url:
        route = "direct"
        level = "info"
        message = "MAM proxy is enabled, but no proxy URL is configured. MAM requests are going direct."
    elif route == "proxy":
        level = "success"
        message = message or "MAM requests are using the configured proxy."
    elif route == "direct_fallback":
        level = "warning"
        message = message or (
            "Proxy is configured for MyAnonamouse traffic, but it is not reachable. "
            "Requests are currently falling back to direct connection."
        )
    elif route == "error":
        level = "danger"
        message = message or (
            "Proxy is configured for MyAnonamouse traffic, but it is not reachable. "
            "Direct fallback is disabled."
        )
    elif route == "configured":
        level = "secondary"
        message = message or "Proxy configured. Route status will update after the next MAM request."
    else:
        level = "secondary"
        message = message or "MAM route status is unknown."

    return {
        "enabled": enabled,
        "configured": bool(proxy_url),
        "proxy_url_display": sanitize_proxy_url(raw_proxy_url) or "Not configured",
        "proxy_only": proxy_only,
        "fallback_direct": fallback_direct,
        "route": route,
        "status_level": level,
        "message": message,
        "last_error": last_error,
    }


def load_config():
    # 1. Start with Hardcoded Defaults (Lowest Priority)
    config = copy.deepcopy(FALLBACK_CONFIG)
    
    # 2. Update with Environment Variables (Medium Priority)
    # These act as fallbacks if the key is missing in config.json
    env_config = {key: os.getenv(key) for key in FALLBACK_CONFIG.keys() if os.getenv(key) is not None}
    if (
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB" not in env_config
        and os.getenv("AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_GB") is not None
    ):
        env_config["AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB"] = coerce_legacy_gb_to_mb(
            os.getenv("AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_GB")
        )
    apply_legacy_config_aliases(env_config, os.environ)
    config.update(env_config)

    # 3. Update with config.json (Highest Priority - The Source of Truth)
    # If a value exists here, it overwrites whatever was in .env or defaults
    json_config = {}
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, "r") as f:
            try:
                json_config = json.load(f)
            except json.JSONDecodeError:
                pass # corrupted config, ignore

    json_overrides = dict(json_config)
    for key in ENV_ONLY_CONFIG_KEYS:
        json_overrides.pop(key, None)
    if (
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB" not in json_overrides
        and "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_GB" in json_overrides
    ):
        json_overrides["AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB"] = coerce_legacy_gb_to_mb(
            json_overrides.get("AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_GB")
        )
    apply_legacy_config_aliases(json_overrides, json_config)
    config.update(json_overrides)

    # --- TYPE CASTING BLOCK (Safety) ---
    # Now that we have the final values, we force them into the correct types
    
    # Integers
    for key in [
        "AUTO_ORGANIZE_INTERVAL_HOURS", 
        "DYNAMIC_IP_CHECK_INTERVAL_SECONDS",
        "DYNAMIC_IP_STALE_RESPONSE_SECONDS",
        "DYNAMIC_IP_UPDATE_INTERVAL_HOURS",
        "AUTO_BUY_VIP_INTERVAL_HOURS",
        "AUTO_BUY_UPLOAD_CHECK_INTERVAL_HOURS",
        "THUMBNAIL_CACHE_MAX_SIZE_MB",
        "MAX_SEARCH_RESULTS",
        "MAX_AUTOCOMPLETE_RESULTS",
        "HARDCOVER_RATE_LIMIT",
        "HARDCOVER_CONCURRENCY",
        "HARDCOVER_SEARCH_PER_PAGE",
        "WATCHES_WEDGE_RESERVE",
        "WATCHES_UNSAT_RESERVE",
        "WATCHES_DAILY_GRAB_LIMIT",
        "KINDLE_SMTP_PORT",
    ]:
        try:
            config[key] = int(config[key])
        except (ValueError, TypeError):
            config[key] = FALLBACK_CONFIG[key]

    has_dynamic_check_interval = (
        "DYNAMIC_IP_CHECK_INTERVAL_SECONDS" in env_config
        or "DYNAMIC_IP_CHECK_INTERVAL_SECONDS" in json_overrides
    )
    has_legacy_dynamic_interval = (
        "DYNAMIC_IP_UPDATE_INTERVAL_HOURS" in env_config
        or "DYNAMIC_IP_UPDATE_INTERVAL_HOURS" in json_overrides
    )
    if not has_dynamic_check_interval and has_legacy_dynamic_interval:
        config["DYNAMIC_IP_CHECK_INTERVAL_SECONDS"] = max(
            1,
            int(config["DYNAMIC_IP_UPDATE_INTERVAL_HOURS"]) * 3600,
        )
    
    if config["MAX_SEARCH_RESULTS"] <= 0:
        config["MAX_SEARCH_RESULTS"] = FALLBACK_CONFIG["MAX_SEARCH_RESULTS"]
    if config["MAX_AUTOCOMPLETE_RESULTS"] <= 0:
        config["MAX_AUTOCOMPLETE_RESULTS"] = FALLBACK_CONFIG["MAX_AUTOCOMPLETE_RESULTS"]
    if config["DYNAMIC_IP_CHECK_INTERVAL_SECONDS"] <= 0:
        config["DYNAMIC_IP_CHECK_INTERVAL_SECONDS"] = FALLBACK_CONFIG["DYNAMIC_IP_CHECK_INTERVAL_SECONDS"]
    if config["DYNAMIC_IP_STALE_RESPONSE_SECONDS"] <= 0:
        config["DYNAMIC_IP_STALE_RESPONSE_SECONDS"] = FALLBACK_CONFIG["DYNAMIC_IP_STALE_RESPONSE_SECONDS"]
    if config["HARDCOVER_RATE_LIMIT"] <= 0:
        config["HARDCOVER_RATE_LIMIT"] = FALLBACK_CONFIG["HARDCOVER_RATE_LIMIT"]
    if config["HARDCOVER_CONCURRENCY"] <= 0:
        config["HARDCOVER_CONCURRENCY"] = FALLBACK_CONFIG["HARDCOVER_CONCURRENCY"]
    if config["HARDCOVER_SEARCH_PER_PAGE"] <= 0:
        config["HARDCOVER_SEARCH_PER_PAGE"] = FALLBACK_CONFIG["HARDCOVER_SEARCH_PER_PAGE"]
    for key in ("WATCHES_WEDGE_RESERVE", "WATCHES_UNSAT_RESERVE", "WATCHES_DAILY_GRAB_LIMIT"):
        if config[key] < 0:
            config[key] = FALLBACK_CONFIG[key]

    # Floats
    for key in [
        "AUTO_BUY_UPLOAD_RATIO_THRESHOLD",
        "AUTO_BUY_UPLOAD_RATIO_AMOUNT",
        "AUTO_BUY_UPLOAD_BUFFER_THRESHOLD",
        "AUTO_BUY_UPLOAD_BUFFER_AMOUNT",
        "AUTO_BUY_UPLOAD_BONUS_THRESHOLD",
        "AUTO_BUY_UPLOAD_BONUS_AMOUNT",
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB",
        "HARDCOVER_MATCH_THRESHOLD",
        "WATCHES_MIN_RATIO",
    ]:
        try:
            config[key] = float(config[key])
        except (ValueError, TypeError):
            config[key] = FALLBACK_CONFIG[key]

    if (
        not math.isfinite(config["AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB"])
        or config["AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB"] < 0
    ):
        config["AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB"] = FALLBACK_CONFIG["AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB"]
    if not math.isfinite(config["WATCHES_MIN_RATIO"]) or config["WATCHES_MIN_RATIO"] < 1:
        config["WATCHES_MIN_RATIO"] = FALLBACK_CONFIG["WATCHES_MIN_RATIO"]

    for key in [
        "AUTO_BUY_UPLOAD_RATIO_AMOUNT",
        "AUTO_BUY_UPLOAD_BUFFER_AMOUNT",
        "AUTO_BUY_UPLOAD_BONUS_AMOUNT",
    ]:
        normalized_amount = normalize_upload_credit_amount(config.get(key))
        if normalized_amount is None:
            normalized_amount = FALLBACK_CONFIG[key]
        config[key] = normalized_amount

    # Booleans
    for key in [
        "AUTO_ORGANIZE_ON_ADD",
        "AUTO_ORGANIZE_ON_SCHEDULE",
        "AUTO_ORGANIZE_USE_COPY",
        "AUTO_ORGANIZE_SAVE_COVER",
        "HAPTICS_ENABLED",
        "ENABLE_DYNAMIC_IP_UPDATE",
        "MAM_PROXY_ENABLED",
        "MAM_PROXY_ONLY",
        "MAM_PROXY_FALLBACK_DIRECT",
        "AUTO_BUY_VIP",
        "AUTO_BUY_UPLOAD_ON_RATIO",
        "AUTO_BUY_UPLOAD_ON_BUFFER",
        "AUTO_BUY_UPLOAD_ON_BONUS",
        "BLOCK_DOWNLOAD_ON_LOW_BUFFER",
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD",
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_ENABLED",
        "ENABLE_FILESYSTEM_THUMBNAIL_CACHE",
        "RTORRENT_DIGEST_AUTH",
        "HARDCOVER_ENRICHMENT_ENABLED",
        "QBITTORRENT_VERIFY_WEBUI_CERTIFICATE",
        "WATCHES_ENABLED",
        "WATCHES_ALLOW_WEDGES",
        "WATCHES_ALLOW_USERS",
        "KINDLE_ENABLED",
        "KINDLE_AUTO_SEND",
    ]:
        config[key] = coerce_bool(config.get(key), FALLBACK_CONFIG[key])
        val = config[key]
        if not isinstance(val, bool):
            # Check against common string representations of True
            config[key] = str(val).lower() in ('true', '1', 't', 'yes', 'on')

    config["MAM_PROXY_URL"] = normalize_proxy_url(config.get("MAM_PROXY_URL"))
    config["KINDLE_SMTP_SECURITY"] = kindle.normalize_smtp_security(config.get("KINDLE_SMTP_SECURITY"))

    config["RESULTS_DISPLAY_FIELDS"] = normalize_result_display_fields(
        config.get("RESULTS_DISPLAY_FIELDS"),
        FALLBACK_CONFIG["RESULTS_DISPLAY_FIELDS"]
    )
    config["RESULTS_SORT_MODE"] = normalize_results_sort_mode(config.get("RESULTS_SORT_MODE"))
    config["SEARCH_FILTER_DEFAULTS"] = normalize_search_filter_defaults(
        config.get("SEARCH_FILTER_DEFAULTS")
    )

    raw_destination_paths = config.get("DESTINATION_PATHS")
    organized_path, destination_paths = apply_default_destination_path(
        config.get("ORGANIZED_PATH", FALLBACK_CONFIG["ORGANIZED_PATH"]),
        raw_destination_paths,
    )
    config["ORGANIZED_PATH"] = organized_path
    config["DESTINATION_PATHS"] = destination_paths
    config["TYPE_SPECIFIC_TORRENT_CATEGORIES"] = normalize_type_specific_torrent_categories(
        config.get("TYPE_SPECIFIC_TORRENT_CATEGORIES"),
        raw_destination_paths,
    )
    config["CATEGORY_OVERRIDES"] = migrate_type_specific_paths_to_overrides(config)
    config["LOCAL_TORRENT_DOWNLOAD_PATH"] = get_local_torrent_download_path(config)
    config["REMOTE_TORRENT_DOWNLOAD_PATH"] = get_remote_torrent_download_path(config)
    config["TORRENT_DOWNLOAD_PATH"] = config["LOCAL_TORRENT_DOWNLOAD_PATH"]

    return config

def save_config(config):
    config_to_save = {
        key: config.get(key)
        for key in FALLBACK_CONFIG.keys()
        if key not in ENV_ONLY_CONFIG_KEYS
    }
    with open(CONFIG_FILE, "w") as f:
        json.dump(config_to_save, f, indent=4)

def read_env_values():
    if not ENV_FILE.exists():
        return {}
    return dotenv_values(ENV_FILE)

def update_env_value(key: str, value: str):
    key = str(key)
    value = str(value)
    line = f"{key}={value}"

    if not ENV_FILE.exists():
        ENV_FILE.write_text(line + "\n")
        return

    lines = ENV_FILE.read_text().splitlines()
    updated = False
    new_lines = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and "=" in raw:
            current_key = raw.split("=", 1)[0].strip()
            if current_key == key:
                new_lines.append(line)
                updated = True
                continue
        new_lines.append(raw)

    if not updated:
        if new_lines and new_lines[-1] != "":
            new_lines.append("")
        new_lines.append(line)

    ENV_FILE.write_text("\n".join(new_lines) + "\n")

def migrate_blank_path_templates(raw: dict) -> bool:
    """Keep setups whose blank path template meant {Author}/{Title} working, now that blank means
    no subfolder. Runs once per config.json (PATH_TEMPLATE_VERSION); True when ``raw`` changed."""
    if raw.get("PATH_TEMPLATE_VERSION") == FALLBACK_CONFIG["PATH_TEMPLATE_VERSION"]:
        return False
    # A missing key falls back to DEFAULT_RELATIVE_PATH_TEMPLATE from .env, which may be blank too.
    if not str(raw.get("REL_PATH_TEMPLATE", DEFAULT_RELATIVE_PATH_TEMPLATE) or "").strip():
        raw["REL_PATH_TEMPLATE"] = "{Author}/{Title}"
    # Overrides stored "" both with the template switch off and on-but-empty; both used the global
    # template, which is what the switch being off means now.
    for item in raw.get("CATEGORY_OVERRIDES") or []:
        if isinstance(item, dict) and not str(item.get("rel_path_template") or "").strip():
            item["rel_path_template"] = None
    raw["PATH_TEMPLATE_VERSION"] = FALLBACK_CONFIG["PATH_TEMPLATE_VERSION"]
    return True


def initialize_config():
    if CONFIG_FILE.exists():
        try:
            raw = json.loads(CONFIG_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            raw = None
        before = raw.get("REL_PATH_TEMPLATE") if isinstance(raw, dict) else None
        if isinstance(raw, dict) and migrate_blank_path_templates(raw):
            CONFIG_FILE.write_text(json.dumps(raw, indent=4))
            if raw.get("REL_PATH_TEMPLATE") != before:
                print(f"Updated {CONFIG_FILE}: a blank path template now means no subfolder, so the "
                      f"blank default template was set to {{Author}}/{{Title}} to keep it as it was.")
    if not CONFIG_FILE.exists():
        initial_config = load_config()
        save_config(initial_config)
        print(f"Initialized {CONFIG_FILE} with default configuration.")
    else:
        # Check if QUART_SECRET_KEY is missing and needs to be generated
        existing_config = load_config()
        if not existing_config.get("QUART_SECRET_KEY") or existing_config.get("QUART_SECRET_KEY") == "":
            # Generate a new secret key and save it
            existing_config["QUART_SECRET_KEY"] = os.urandom(24).hex()
            save_config(existing_config)
            print(f"Generated and saved new QUART_SECRET_KEY to {CONFIG_FILE}.")

def parse_int_like(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return None
        return int(value)

    raw = str(value or "").strip()
    if not raw or not re.fullmatch(r"[+-]?\d+", raw):
        return None

    try:
        return int(raw)
    except (ValueError, TypeError):
        return None


def normalize_upload_credit_amount(value) -> int | None:
    parsed = parse_int_like(value)
    if parsed is None or parsed < UPLOAD_CREDIT_MIN_GB:
        return None
    return parsed


def coerce_bonus_store_amount(value, default: float | None = None) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_bonus_store_error(result) -> str:
    if isinstance(result, dict):
        return normalize_spaces(
            result.get("error")
            or result.get("message")
            or json.dumps(result, ensure_ascii=True)
        )
    return normalize_spaces(result)


async def request_bonus_store(params: dict[str, Any]) -> dict:
    epoch_ms = int(time.time() * 1000)
    api_url = f"{app.config.get('MAM_API_URL')}/json/bonusBuy.php/"
    request_params = dict(params)
    request_params["_"] = epoch_ms
    response = await request_mam(
        "GET",
        api_url,
        params=request_params,
        cookies=mam_session_cookies,
        timeout=10,
    )
    response.raise_for_status()
    return response.json()

initialize_config()

def calculate_vip_topup_weeks(user_data):
    if not user_data:
        return 0.0

    seedbonus = float(user_data.get('seedbonus', 0) or 0)
    weeks_affordable = seedbonus / VIP_COST_PER_WEEK

    current_weeks = 0.0
    vip_until = user_data.get('vip_until')
    if vip_until:
        try:
            vip_dt = datetime.fromisoformat(str(vip_until).strip().replace(' ', 'T'))
            now = datetime.utcnow()
            if vip_dt > now:
                current_weeks = (vip_dt - now).total_seconds() / (60 * 60 * 24 * 7)
        except Exception:
            pass

    weeks_to_cap = max(0.0, VIP_MAX_WEEKS - current_weeks)
    return min(weeks_affordable, weeks_to_cap)


class SafeFormatDict(dict):
    def __missing__(self, key):
        return ""


def _parse_auto_task_webhook_params(raw_value):
    raw = str(raw_value or "").strip()
    if not raw:
        return None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = dict(parse_qsl(raw, keep_blank_values=True))

    if isinstance(parsed, dict):
        return parsed

    app.logger.warning("[AUTO-WEBHOOK] AUTO_TASK_WEBHOOK_PARAMS must be a JSON object or query string; ignoring value")
    return None


def _parse_auto_task_webhook_body(raw_value):
    raw = str(raw_value or "").strip()
    if not raw:
        return None

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw_value


def _parse_auto_task_webhook_events(raw_value):
    raw = str(raw_value or "").strip()
    if not raw:
        return None

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        parsed = [item.strip() for item in raw.split(",")]

    if isinstance(parsed, str):
        parsed = [parsed]

    if isinstance(parsed, list):
        events = {str(item).strip() for item in parsed if str(item).strip()}
        return events or None

    app.logger.warning("[AUTO-WEBHOOK] AUTO_TASK_WEBHOOK_EVENTS must be a JSON array or comma-separated list; ignoring value")
    return None


def _render_auto_task_webhook_template(value, context):
    if isinstance(value, str):
        return value.format_map(SafeFormatDict(context))
    if isinstance(value, list):
        return [_render_auto_task_webhook_template(item, context) for item in value]
    if isinstance(value, dict):
        return {key: _render_auto_task_webhook_template(val, context) for key, val in value.items()}
    return value


def _filter_none_values(payload):
    if isinstance(payload, dict):
        return {key: value for key, value in payload.items() if value is not None}
    return payload


def _normalize_webhook_query_value(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _build_auto_task_summary(context):
    label_map = {
        "task": "Task",
        "reason": "Reason",
        "amount": "Amount",
        "purchase_size": "Purchase Size",
        "purchase_count": "Purchase Count",
        "threshold": "Threshold",
        "current_ratio": "Current Ratio",
        "current_buffer_gb": "Current Buffer GB",
        "starting_seedbonus": "Starting Seedbonus",
        "seedbonus": "Seedbonus",
        "previous_ip": "Previous IP",
        "detected_ip": "Detected IP",
        "updated_ip": "Updated IP",
        "title": "Title",
        "author": "Author",
        "hash": "Hash",
        "mid": "MID",
        "pending_count": "Pending",
        "organized_count": "Organized",
        "failed_count": "Failed",
        "requested_by": "Requested by",
        "reported_by": "Reported by",
        "media_type": "Type",
        "note": "Note",
        "message": "Message",
        "error": "Error",
    }
    ordered_keys = [
        "task",
        "reason",
        "amount",
        "purchase_size",
        "purchase_count",
        "threshold",
        "current_ratio",
        "current_buffer_gb",
        "starting_seedbonus",
        "seedbonus",
        "previous_ip",
        "detected_ip",
        "updated_ip",
        "title",
        "author",
        "hash",
        "mid",
        "pending_count",
        "organized_count",
        "failed_count",
        "requested_by",
        "reported_by",
        "media_type",
        "note",
        "message",
        "error",
    ]

    parts = []
    for key in ordered_keys:
        value = context.get(key)
        if value in (None, ""):
            continue
        parts.append(f"{label_map[key]}={value}")
    return ". ".join(parts)


def _get_torrent_metadata_summary(hash_val):
    torrent_meta = load_database().get(hash_val, {})
    return {
        "hash": hash_val,
        "title": torrent_meta.get("title"),
        "author": torrent_meta.get("author"),
        "mid": torrent_meta.get("mid"),
    }


async def send_auto_task_webhook_notification(event, success, **details):
    webhook_url = str(os.getenv("AUTO_TASK_WEBHOOK_URL") or "").strip()
    if not webhook_url:
        return

    enabled_events = _parse_auto_task_webhook_events(os.getenv("AUTO_TASK_WEBHOOK_EVENTS"))
    if enabled_events is not None and event not in enabled_events:
        return

    method = str(os.getenv("AUTO_TASK_WEBHOOK_METHOD", "POST") or "POST").strip().upper()
    if method not in {"GET", "POST"}:
        app.logger.warning(f"[AUTO-WEBHOOK] Unsupported AUTO_TASK_WEBHOOK_METHOD '{method}', falling back to POST")
        method = "POST"

    query_template = _parse_auto_task_webhook_params(os.getenv("AUTO_TASK_WEBHOOK_PARAMS"))
    body_template = _parse_auto_task_webhook_body(os.getenv("AUTO_TASK_WEBHOOK_BODY"))
    status = "success" if success else "failure"
    context = _filter_none_values({
        "event": event,
        "task": details.get("task"),
        "status": status,
        "success": success,
        "timestamp": datetime.utcnow().replace(microsecond=0).isoformat() + "Z",
        **details,
    })
    context["summary"] = _build_auto_task_summary(context)

    request_kwargs = {
        "params": None,
        "json": None,
        "content": None,
    }

    if query_template is None:
        if method == "GET":
            request_kwargs["params"] = {
                key: _normalize_webhook_query_value(value)
                for key, value in context.items()
            }
    else:
        rendered_params = _render_auto_task_webhook_template(query_template, context)
        request_kwargs["params"] = {
            str(key): _normalize_webhook_query_value(value)
            for key, value in rendered_params.items()
            if value is not None
        }

    if method == "POST":
        if body_template is None:
            request_kwargs["json"] = context
        else:
            rendered_body = _render_auto_task_webhook_template(body_template, context)
            if isinstance(rendered_body, (dict, list, int, float, bool)) or rendered_body is None:
                request_kwargs["json"] = rendered_body
            else:
                request_kwargs["content"] = str(rendered_body)

    try:
        async with httpx.AsyncClient() as client:
            response = await client.request(
                method,
                webhook_url,
                params=request_kwargs["params"],
                json=request_kwargs["json"],
                content=request_kwargs["content"],
                timeout=10,
            )
            response.raise_for_status()
        app.logger.info(f"[AUTO-WEBHOOK] Sent {event} {status} notification via {method}")
    except Exception as e:
        app.logger.warning(f"[AUTO-WEBHOOK] Failed to send {event} {status} notification: {e}")
    
def hardcover_client_config_signature(config) -> tuple:
    try:
        rate_limit = int(config.get("HARDCOVER_RATE_LIMIT", FALLBACK_CONFIG["HARDCOVER_RATE_LIMIT"]))
    except (TypeError, ValueError):
        rate_limit = FALLBACK_CONFIG["HARDCOVER_RATE_LIMIT"]
    return (
        bool(config.get("HARDCOVER_ENRICHMENT_ENABLED", True)),
        str(config.get("HARDCOVER_API_TOKEN") or "").strip(),
        str(config.get("HARDCOVER_API_URL") or FALLBACK_CONFIG["HARDCOVER_API_URL"]).strip(),
        str(config.get("HARDCOVER_USER_AGENT") or FALLBACK_CONFIG["HARDCOVER_USER_AGENT"]).strip(),
        rate_limit,
    )


async def load_new_app_config():
    global HARDCOVER_CLIENT

    old_hardcover_signature = hardcover_client_config_signature(app.config)
    new_config = load_config()

    raw_destination_paths = new_config.get("DESTINATION_PATHS")
    organized_path, destination_paths = apply_default_destination_path(
        new_config.get("ORGANIZED_PATH", FALLBACK_CONFIG["ORGANIZED_PATH"]),
        raw_destination_paths,
    )
    new_config["ORGANIZED_PATH"] = organized_path
    new_config["DESTINATION_PATHS"] = destination_paths
    new_config["TYPE_SPECIFIC_TORRENT_CATEGORIES"] = normalize_type_specific_torrent_categories(
        new_config.get("TYPE_SPECIFIC_TORRENT_CATEGORIES"),
        raw_destination_paths,
    )
    new_config["CATEGORY_OVERRIDES"] = migrate_type_specific_paths_to_overrides(new_config)
    new_config["LOCAL_TORRENT_DOWNLOAD_PATH"] = get_local_torrent_download_path(new_config)
    new_config["REMOTE_TORRENT_DOWNLOAD_PATH"] = get_remote_torrent_download_path(new_config)
    new_config["TORRENT_DOWNLOAD_PATH"] = new_config["LOCAL_TORRENT_DOWNLOAD_PATH"]

    app.secret_key = new_config["QUART_SECRET_KEY"]
    app.config.update(new_config)
    reset_mam_proxy_route_state()

    if (
        HARDCOVER_CLIENT is not None
        and old_hardcover_signature != hardcover_client_config_signature(app.config)
    ):
        await HARDCOVER_CLIENT.aclose()
        HARDCOVER_CLIENT = None
        await close_personal_hardcover_clients()
    
    # Update path globals
    global ORGANIZED_PATH, LOCAL_TORRENT_DOWNLOAD_PATH, REMOTE_TORRENT_DOWNLOAD_PATH
    ORGANIZED_PATH = Path(new_config.get("ORGANIZED_PATH", FALLBACK_CONFIG["ORGANIZED_PATH"])).resolve()
    LOCAL_TORRENT_DOWNLOAD_PATH = Path(
        new_config.get("LOCAL_TORRENT_DOWNLOAD_PATH", FALLBACK_CONFIG["LOCAL_TORRENT_DOWNLOAD_PATH"])
    ).resolve()
    REMOTE_TORRENT_DOWNLOAD_PATH = new_config.get("REMOTE_TORRENT_DOWNLOAD_PATH") or None
    
    global mam_session_cookies
    mam_session_cookies = {"mam_id": normalize_mam_cookie_value(app.config.get("MAM_ID"))}

    # --- CRITICAL FIX HERE ---
    global torrent_client 
    try:
        torrent_client = get_torrent_client(app.config)
        app.logger.info(f"Initialized torrent client: {app.config.get('TORRENT_CLIENT_TYPE', 'qbittorrent')}")
    except Exception as e:
        app.logger.error(f"Failed to initialize torrent client: {e}")
        torrent_client = None

    await rebuild_mam_proxy_client()

# --- ACTIVE MONITORING & CACHING LOGIC ---

def start_monitoring_loop():
    global monitor_task
    if monitor_task is None or monitor_task.done():
        monitor_task = asyncio.create_task(monitor_downloads_loop())
        app.logger.info("Active download monitoring loop started.")

async def monitor_downloads_loop():
    app.logger.info("Entered monitoring loop.")
    client_session_active = False
    
    while True:
        normalize_monitoring_state_keys()

        # First, check and process pending MID resolutions
        if pending_mid_resolutions and torrent_client:
            try:
                all_torrents = await torrent_client.get_torrents_with_metadata()
                mids_to_remove = []
                
                for mid, pending_data in pending_mid_resolutions.items():
                    # Look for this MID in the torrents list
                    for torrent in all_torrents:
                        comment = torrent.get('comment', '')
                        mid_match = re.search(r'MID=(\d+)', comment)
                        
                        if mid_match and mid_match.group(1) == mid:
                            # Found the torrent! Extract hash and move to monitoring_state
                            torrent_hash = normalize_info_hash(torrent.get('hash', ''))
                            if torrent_hash:
                                app.logger.info(f"Resolved MID {mid} to hash {torrent_hash}")
                                
                                try:
                                    account_store.set_download_hash(mid, torrent_hash)
                                except Exception as exc:
                                    app.logger.debug(f"[MONITOR] Couldn't update download history for MID {mid}: {exc}")
                                # Save metadata with hash
                                metadata = load_database()
                                metadata[torrent_hash] = pending_data["metadata"]
                                save_database(metadata)
                                
                                # Add to monitoring state
                                monitoring_state[torrent_hash] = {
                                    "added_at": pending_data["added_at"],
                                    "book": kindle_book_info(pending_data["metadata"]),
                                }
                                
                                mids_to_remove.append(mid)
                                break
                    
                    # Check timeout (e.g., 60 seconds)
                    if time.time() - pending_data["added_at"] > 60:
                        app.logger.warning(f"MID {mid} resolution timed out after 60s")
                        mids_to_remove.append(mid)
                
                # Clean up resolved/timed-out MIDs
                for mid in mids_to_remove:
                    del pending_mid_resolutions[mid]
                    
            except Exception as e:
                app.logger.warning(f"[MONITOR] Failed to resolve pending MIDs: {e}")
        
        if not monitoring_state:
            if client_session_active:
                app.logger.debug("[MONITOR] Queue empty. Going idle.")
            client_session_active = False 
            await asyncio.sleep(5)
            continue

        try:
            if not torrent_client:
                app.logger.warning("Monitor loop: Client not ready.")
                await asyncio.sleep(5)
                continue

            # OPTIMIZED LOGIN
            if not client_session_active:
                try:
                    await torrent_client.login()
                    client_session_active = True
                    app.logger.debug("[MONITOR] Session established with torrent client.")
                except Exception as e:
                    app.logger.error(f"[MONITOR] Login failed: {e}")
                    await asyncio.sleep(5)
                    continue

            active_hashes = [normalize_info_hash(h) for h in monitoring_state.keys() if normalize_info_hash(h)]
            torrents_info = {}
            
            # FETCH DATA
            try:
                if hasattr(torrent_client, 'get_torrent_info_batch'):
                    batch_res = await torrent_client.get_torrent_info_batch(active_hashes)
                    if 'torrents' in batch_res:
                        torrents_info = batch_res['torrents']
                else:
                    for h in active_hashes:
                        info = await torrent_client.get_torrent_info(h)
                        if info: torrents_info[h] = info
                
                if torrents_info:
                    status_summary = []
                    for h, info in torrents_info.items():
                        p = info.get('progress', 0) * 100
                        eta = info.get('eta', 8640000)
                        eta_str = f"{eta}s" if eta < 8640000 else "Unknown"
                        status_summary.append(f"{h[:6]}..: {p:.1f}% (ETA: {eta_str})")
                    
                    app.logger.debug(f"[MONITOR] Polled {len(torrents_info)} item(s): {', '.join(status_summary)}")
                    
                    # Broadcast torrent progress updates via SSE
                    await broadcast_payload({
                        "event": "torrent-progress",
                        "torrents": torrents_info
                    })
                    
                    # Broadcast client health status
                    await broadcast_payload({
                        "event": "client-status",
                        "status": "connected",
                        "display_name": get_client_display_name(app.config.get('TORRENT_CLIENT_TYPE', 'qbittorrent'))
                    })

            except Exception as e:
                app.logger.warning(f"[MONITOR] Fetch failed (session expired?): {e}")
                client_session_active = False
                # Broadcast client disconnected status
                await broadcast_payload({
                    "event": "client-status",
                    "status": "disconnected"
                })
                await asyncio.sleep(1)
                continue

            finished_hashes = []
            current_time = time.time()
            
            # Logic Flags
            force_high_freq = False
            valid_etas_for_sleep = []

            for h, info in torrents_info.items():
                # UPDATE CACHE
                torrent_status_cache[h] = {
                    "data": info,
                    "timestamp": current_time
                }

                # --- HISTORY & STABILITY LOGIC ---
                # 1. Lazy Init History in monitoring_state
                # This ensures we don't crash if the key is missing
                state_entry = monitoring_state.get(h)
                if not state_entry: continue 
                eta_history = state_entry.setdefault('eta_history', [])

                tracker_error = str(info.get('tracker_error') or '').strip()
                if tracker_error:
                    last_tracker_error = str(state_entry.get('last_tracker_error') or '').strip()
                    if tracker_error != last_tracker_error:
                        state_entry['last_tracker_error'] = tracker_error
                        torrent_name = str(info.get('name') or h[:8])
                        await broadcast_toast(f"Torrent client (Transmission) tracker error for '{torrent_name}': {tracker_error}", "warning", admins=True)
                elif state_entry.get('last_tracker_error'):
                    state_entry['last_tracker_error'] = ''

                state = info.get('state', 'unknown')
                progress = info.get('progress', 0)
                current_eta = info.get('eta', 8640000)
                
                # Check completion
                is_complete = state in ['uploading', 'stalledUP', 'forcedUP', 'pausedUP', 'checkingUP']
                if progress >= 1 and state not in ['error', 'missingFiles']:
                    is_complete = True

                if is_complete:
                    finished_hashes.append(h)
                    continue # Skip frequency logic for finished items

                # 2. Update Rolling History (Max 5 items)
                eta_history.append(current_eta)
                if len(eta_history) > 5:
                    eta_history.pop(0)

                # 3. Check "Initial Phase" (First 15s)
                added_at = state_entry.get('added_at', 0)
                if current_time - added_at < 15:
                    force_high_freq = True
                    continue # Must poll fast, ignore stability
                
                # 4. Check Stability (Rolling 5, min >= 80% of max)
                is_stable = False
                if len(eta_history) == 5:
                    min_eta = min(eta_history)
                    max_eta = max(eta_history)
                    # If max is 0, we are effectively finished, treat as stable
                    if max_eta == 0 or min_eta >= (0.8 * max_eta):
                        is_stable = True
                
                if not is_stable:
                    force_high_freq = True
                else:
                    # Stable: Allow this ETA to influence the sleep calculation
                    valid_etas_for_sleep.append(current_eta)

            # --- END LOOP OVER ITEMS ---

            for h in finished_hashes:
                app.logger.info(f"[MONITOR] Torrent {h} finished.")

                if h in torrents_info:
                    final_status = {h: torrents_info[h]}
                    await broadcast_payload({
                        "event": "torrent-progress",
                        "torrents": final_status
                    })

                if app.config.get("AUTO_ORGANIZE_ON_ADD"):
                    try:
                        org_details = _get_torrent_metadata_summary(h)
                        success, msg = await _perform_organization(h, require_stable_source=True)
                        if success:
                            app.logger.info(f"[MONITOR] Auto-organize succeeded for {h}: {msg}")
                        else:
                            app.logger.warning(f"[MONITOR] Auto-organize failed for {h}: {msg}")
                        await send_auto_task_webhook_notification(
                            "auto_organize_on_download",
                            success,
                            task="organize_on_download",
                            message=msg,
                            **org_details,
                        )
                    except Exception as e:
                        app.logger.error(f"[MONITOR] Exception during auto-organize for {h}: {e}", exc_info=True)
                        await send_auto_task_webhook_notification(
                            "auto_organize_on_download",
                            False,
                            task="organize_on_download",
                            error=str(e),
                            **_get_torrent_metadata_summary(h),
                        )
                schedule_kindle_auto_send(h, monitoring_state.get(h, {}).get("book"))
                notify_download_finished(monitoring_state.get(h, {}).get("book"))
                if h in monitoring_state:
                    del monitoring_state[h]
                
                # Push updated MAM stats when a torrent finishes
                await push_mam_stats()

            for h in active_hashes:
                if h not in torrents_info and h not in finished_hashes:
                    added_at = monitoring_state.get(h, {}).get('added_at', 0)
                    if current_time - added_at > 10:
                        app.logger.warning(f"[MONITOR] Torrent {h} disappeared. Stopping monitor.")
                        del monitoring_state[h]

            if not monitoring_state:
                app.logger.info("[MONITOR] All tracked downloads finished.")
                await asyncio.sleep(2) 
                continue

            # --- SLEEP CALCULATION ---
            sleep_reason = ""
            if force_high_freq:
                sleep_time = 1
                sleep_reason = "High Freq (Initial/Unstable)"
            elif valid_etas_for_sleep:
                lowest_eta = min(valid_etas_for_sleep)
                # ETA / 2 logic
                sleep_time = max(2, int(lowest_eta / 2))
                # Cap at 3 seconds for responsive SSE updates to frontend
                sleep_time = min(sleep_time, 3)
                sleep_reason = f"Stable Backoff (min ETA: {lowest_eta}s)"
            else:
                # Fallback if we have active downloads but none fell into valid buckets
                # (e.g. all < 5 history points but > 15s old? Treat as unstable)
                sleep_time = 1
                sleep_reason = "Fallback (Insufficient Data)"
            
            app.logger.debug(f"[MONITOR] Sleeping {sleep_time}s [{sleep_reason}]")
            await asyncio.sleep(sleep_time)

        except Exception as e:
            app.logger.error(f"[MONITOR] Error in loop: {e}")
            client_session_active = False
            await asyncio.sleep(5)


# --- IP STATE MANAGEMENT ---

def load_dynamic_ip_state() -> dict:
    if os.path.exists(IP_STATE_FILE):
        try:
            with open(IP_STATE_FILE, "r") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, FileNotFoundError):
            pass
    return {}


def save_dynamic_ip_state(state: dict):
    with open(IP_STATE_FILE, "w") as f:
        json.dump(state, f, indent=4)


def invalidate_dynamic_ip_state(reason: str):
    try:
        if IP_STATE_FILE.exists():
            IP_STATE_FILE.unlink()
        app.logger.info("Invalidated dynamic IP state: %s", reason)
    except FileNotFoundError:
        app.logger.info("Dynamic IP state already absent while invalidating: %s", reason)
    except Exception as exc:
        app.logger.warning("Failed to invalidate dynamic IP state (%s): %s", reason, exc)


def parse_dynamic_ip_state_datetime(value) -> datetime | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_dynamic_ip_host_info(host_info: dict | None) -> dict:
    payload = host_info if isinstance(host_info, dict) else {}
    asn_value = payload.get("asn")
    try:
        asn = int(asn_value) if asn_value not in (None, "") else None
    except (TypeError, ValueError):
        asn = None
    return {
        "ip": str(payload.get("ip") or "").strip(),
        "asn": asn,
        "as": str(payload.get("as") or "").strip(),
    }


def build_dynamic_ip_state(
    host_info: dict | None,
    last_mam: dict | None,
    *,
    mam_updated: bool,
    update_reason: str | None,
) -> dict:
    return {
        "version": 2,
        "host": normalize_dynamic_ip_host_info(host_info),
        "last_mam": last_mam,
        "last_update": {
            "at": datetime.now(timezone.utc).isoformat(),
            "mam_updated": bool(mam_updated),
            "mam_update_reason": update_reason,
        },
    }


def get_dynamic_ip_state_last_ip(state: dict) -> str | None:
    if not isinstance(state, dict):
        return None

    last_mam = state.get("last_mam")
    if isinstance(last_mam, dict):
        response = last_mam.get("response")
        if isinstance(response, dict):
            body = response.get("body")
            if isinstance(body, dict):
                value = str(body.get("ip") or "").strip()
                if value:
                    return value

    legacy_value = str(state.get("last_ip") or "").strip()
    return legacy_value or None


def get_dynamic_ip_update_reason(state: dict, host_info: dict) -> str | None:
    last_mam = state.get("last_mam") if isinstance(state, dict) else None
    if not isinstance(last_mam, dict):
        return "no-last-response"

    response = last_mam.get("response")
    if not isinstance(response, dict):
        return "no-last-response"

    status_code = response.get("http_status")
    if status_code != 200:
        return "last-response-error"

    body = response.get("body")
    if not isinstance(body, dict):
        return "last-response-error"

    if host_info.get("ip") != str(body.get("ip") or "").strip():
        return "ip-changed"

    try:
        last_asn = int(body.get("ASN")) if body.get("ASN") not in (None, "") else None
    except (TypeError, ValueError):
        last_asn = None
    if host_info.get("asn") != last_asn:
        return "asn-changed"

    request_info = last_mam.get("request")
    request_at = parse_dynamic_ip_state_datetime(request_info.get("at") if isinstance(request_info, dict) else None)
    if request_at is None:
        return "response-stale"

    stale_seconds = int(
        app.config.get(
            "DYNAMIC_IP_STALE_RESPONSE_SECONDS",
            FALLBACK_CONFIG["DYNAMIC_IP_STALE_RESPONSE_SECONDS"],
        )
    )
    if request_at + timedelta(seconds=stale_seconds) <= datetime.now(timezone.utc):
        return "response-stale"

    return None


async def fetch_current_dynamic_ip_host_info() -> dict:
    ip_check_url = f"{app.config.get('MAM_API_URL')}/json/jsonIp.php"
    response = await request_with_optional_proxy(
        "GET",
        ip_check_url,
        track_proxy_status=True,
        headers={"Accept": "application/json"},
        timeout=10,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise ValueError(f"jsonIp response was not a JSON object: {type(payload).__name__}")

    current_ip = str(payload.get("ip") or "").strip()
    current_as = str(payload.get("AS") or "").strip()
    try:
        current_asn = int(payload.get("ASN")) if payload.get("ASN") not in (None, "") else None
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid ASN in jsonIp response: {payload.get('ASN')}") from exc

    if not current_ip or current_asn is None:
        raise ValueError("jsonIp response did not include both ip and ASN")

    return {
        "ip": current_ip,
        "asn": current_asn,
        "as": current_as,
    }


async def force_update_ip(
    notify_event=False,
    previous_ip=None,
    detected_ip=None,
    update_reason: str = "forced",
    host_info: dict | None = None,
):
    async with app.app_context():
        app.logger.info("Updating dynamic seedbox because: %s", update_reason)
        state = load_dynamic_ip_state()
        if previous_ip is None:
            previous_ip = get_dynamic_ip_state_last_ip(state)

        normalized_host_info = normalize_dynamic_ip_host_info(host_info)
        if not normalized_host_info.get("ip"):
            try:
                normalized_host_info = await fetch_current_dynamic_ip_host_info()
            except Exception as exc:
                app.logger.warning("Could not fetch current host info before dynamic seedbox update: %s", exc)
                normalized_host_info = normalize_dynamic_ip_host_info({
                    "ip": detected_ip or previous_ip or "",
                    "asn": None,
                    "as": "",
                })

        if not await ensure_mam_session_cookie():
            if notify_event:
                await send_auto_task_webhook_notification(
                    "auto_update_ip",
                    False,
                    task="dynamic_ip_update",
                    error="MAM cookie is not configured",
                    previous_ip=previous_ip,
                    detected_ip=detected_ip,
                )
            return
        api_cookies = dict(mam_session_cookies)
        try:
            update_url = "https://t.myanonamouse.net/json/dynamicSeedbox.php"
            update_response = await request_mam("GET", update_url, cookies=api_cookies, timeout=15)
            await sync_mam_session_cookie_from_response(update_response)
            try:
                update_data = update_response.json()
            except ValueError as exc:
                update_data = {
                    "Success": False,
                    "msg": f"Invalid JSON response: {exc}",
                }
            if not isinstance(update_data, dict):
                update_data = {
                    "Success": False,
                    "msg": f"Unexpected JSON payload: {type(update_data).__name__}",
                }

            mam_record = {
                "request": {
                    "at": datetime.now(timezone.utc).isoformat(),
                },
                "response": {
                    "http_status": update_response.status_code,
                    "body": update_data,
                },
            }
            save_dynamic_ip_state(
                build_dynamic_ip_state(
                    normalized_host_info,
                    mam_record,
                    mam_updated=True,
                    update_reason=update_reason,
                )
            )

            detected_ip = detected_ip or normalized_host_info.get("ip")
            update_message = normalize_spaces(update_data.get("msg") or f"HTTP {update_response.status_code}")
            new_ip = str(update_data.get("ip") or "").strip()

            if update_response.status_code == 200 and new_ip:
                app.logger.info("Dynamic seedbox update completed.")
                if notify_event:
                    await send_auto_task_webhook_notification(
                        "auto_update_ip",
                        True,
                        task="dynamic_ip_update",
                        previous_ip=previous_ip,
                        detected_ip=detected_ip,
                        updated_ip=new_ip,
                    )
                return

            app.logger.error(
                "Error calling dynamic seedbox update: HTTP %s - %s",
                update_response.status_code,
                update_message,
            )
            if notify_event:
                await send_auto_task_webhook_notification(
                    "auto_update_ip",
                    False,
                    task="dynamic_ip_update",
                    previous_ip=previous_ip,
                    detected_ip=detected_ip,
                    error=update_message,
                )
        except Exception as e:
            app.logger.error(f"Error calling dynamic seedbox update: {e}")
            if notify_event:
                await send_auto_task_webhook_notification(
                    "auto_update_ip",
                    False,
                    task="dynamic_ip_update",
                    previous_ip=previous_ip,
                    detected_ip=detected_ip,
                    error=str(e),
                )

async def check_and_update_ip():
    async with app.app_context():
        try:
            host_info = await fetch_current_dynamic_ip_host_info()
        except Exception as e:
            await send_auto_task_webhook_notification(
                "auto_update_ip",
                False,
                task="dynamic_ip_update",
                error=f"Could not fetch current host info: {e}",
            )
            return

        state = load_dynamic_ip_state()
        update_reason = get_dynamic_ip_update_reason(state, host_info)
        if not update_reason:
            app.logger.info("No dynamic MAM update needed; current state is ok.")
            save_dynamic_ip_state(
                build_dynamic_ip_state(
                    host_info,
                    state.get("last_mam") if isinstance(state, dict) else None,
                    mam_updated=False,
                    update_reason=None,
                )
            )
            return

        await force_update_ip(
            notify_event=True,
            previous_ip=get_dynamic_ip_state_last_ip(state),
            detected_ip=host_info.get("ip"),
            update_reason=update_reason,
            host_info=host_info,
        )


# --- VIP AUTO-BUY SCHEDULER ---
async def auto_buy_vip():
    """Automatically purchase VIP credit to keep it topped up."""
    async with app.app_context():
        if not await ensure_mam_session_cookie():
            app.logger.warning("VIP auto-buy scheduled but MAM cookie not configured")
            await send_auto_task_webhook_notification(
                "auto_buy_vip",
                False,
                task="vip_topup",
                error="MAM cookie is not configured",
            )
            return
        
        if not await login_mam():
            app.logger.warning("VIP auto-buy failed: Could not log into MAM")
            await send_auto_task_webhook_notification(
                "auto_buy_vip",
                False,
                task="vip_topup",
                error="Could not log into MAM",
            )
            return

        user_data = await fetch_mam_json_load()
        if not user_data:
            app.logger.warning("[AUTO-VIP] Could not fetch user data")
            await send_auto_task_webhook_notification(
                "auto_buy_vip",
                False,
                task="vip_topup",
                error="Could not fetch user data",
            )
            return
        max_weeks = calculate_vip_topup_weeks(user_data)
        if max_weeks < VIP_MIN_WEEKS:
            app.logger.info(f"[AUTO-VIP] Skipping top-up: max purchase {max_weeks:.2f} weeks (< {VIP_MIN_WEEKS})")
            return
        
        try:
            result = await request_bonus_store({
                'spendtype': 'VIP',
                'duration': 'max',
            })

            if result.get('success'):
                app.logger.info(f"[AUTO-VIP] Purchase successful - {result.get('amount')} weeks added, Remaining bonus: {result.get('seedbonus')}")
                await broadcast_payload({
                    'event': 'vip_purchase',
                    'success': True,
                    'amount': result.get('amount'),
                    'seedbonus': result.get('seedbonus')
                })
                await send_auto_task_webhook_notification(
                    "auto_buy_vip",
                    True,
                    task="vip_topup",
                    amount=result.get('amount'),
                    seedbonus=result.get('seedbonus'),
                )
            else:
                app.logger.warning(f"[AUTO-VIP] Purchase failed: {result}")
                await send_auto_task_webhook_notification(
                    "auto_buy_vip",
                    False,
                    task="vip_topup",
                    amount=result.get('amount'),
                    seedbonus=result.get('seedbonus'),
                    error=normalize_spaces(
                        result.get('error')
                        or result.get('message')
                        or json.dumps(result, ensure_ascii=True)
                    ),
                )
        except Exception as e:
            app.logger.error(f"[AUTO-VIP] Error during scheduled VIP purchase: {e}")
            await send_auto_task_webhook_notification(
                "auto_buy_vip",
                False,
                task="vip_topup",
                error=str(e),
            )



# --- UPLOAD CREDIT AUTO-BUY SCHEDULER ---
async def check_and_buy_upload():
    """Check ratio, buffer, and bonus thresholds, auto-purchase upload credit if needed."""
    async with app.app_context():
        if not await ensure_mam_session_cookie():
            app.logger.warning("[AUTO-UPLOAD] MAM cookie not configured")
            return
        
        if not await login_mam():
            app.logger.warning("[AUTO-UPLOAD] Could not log into MAM")
            return
        
        # Get current user stats
        stats = await get_user_stats()
        if not stats:
            app.logger.warning("[AUTO-UPLOAD] Could not fetch user stats")
            return
        
        ratio_check_enabled = app.config.get("AUTO_BUY_UPLOAD_ON_RATIO", False)
        buffer_check_enabled = app.config.get("AUTO_BUY_UPLOAD_ON_BUFFER", False)
        bonus_check_enabled = app.config.get("AUTO_BUY_UPLOAD_ON_BONUS", False)
        
        purchased = False
        current_seedbonus = stats.get('seedbonus')

        async def purchase_upload(amount, reason):
            normalized_amount = normalize_upload_credit_amount(amount)
            if normalized_amount is None:
                error = f"Invalid amount: {amount} GB (whole numbers {UPLOAD_CREDIT_MIN_GB} or higher only)"
                app.logger.warning(f"[AUTO-UPLOAD-{reason.upper()}] {error}")
                return {
                    "success": False,
                    "amount": 0,
                    "seedbonus": None,
                    "error": error,
                    "reason": reason,
                }

            total_purchased = 0.0
            final_seedbonus = None

            try:
                result = await request_bonus_store({
                    'spendtype': 'upload',
                    'amount': normalized_amount,
                })
            except Exception as e:
                app.logger.error(f"[AUTO-UPLOAD-{reason.upper()}] Error: {e}")
                return {
                    "success": False,
                    "amount": total_purchased,
                    "seedbonus": final_seedbonus,
                    "error": str(e),
                    "reason": reason,
                }

            if result.get('success'):
                total_purchased = coerce_bonus_store_amount(result.get('amount'), float(normalized_amount)) or 0.0
                final_seedbonus = result.get('seedbonus')
            else:
                error = normalize_bonus_store_error(result)
                app.logger.warning(f"[AUTO-UPLOAD-{reason.upper()}] Purchase failed: {result}")
                return {
                    "success": False,
                    "amount": total_purchased,
                    "seedbonus": final_seedbonus,
                    "error": error,
                    "reason": reason,
                }

            if total_purchased <= 0:
                error = "Purchase failed: no upload credit added"
                app.logger.warning(f"[AUTO-UPLOAD-{reason.upper()}] {error}")
                return {
                    "success": False,
                    "amount": 0,
                    "seedbonus": final_seedbonus,
                    "error": error,
                    "reason": reason,
                }

            app.logger.info(f"[AUTO-UPLOAD-{reason.upper()}] Purchase successful - {total_purchased} GB added")
            await broadcast_payload({
                'event': 'upload_purchase',
                'success': True,
                'amount': total_purchased,
                'reason': reason,
                'seedbonus': final_seedbonus
            })
            return {
                "success": True,
                "amount": total_purchased,
                "seedbonus": final_seedbonus,
                "error": None,
                "reason": reason,
            }
        
        # Check ratio threshold
        if ratio_check_enabled:
            ratio_threshold = float(app.config.get("AUTO_BUY_UPLOAD_RATIO_THRESHOLD", 1.5))
            if stats['ratio'] < ratio_threshold:
                amount = float(app.config.get("AUTO_BUY_UPLOAD_RATIO_AMOUNT", 50))
                app.logger.info(f"[AUTO-UPLOAD] Ratio {stats['ratio']} below threshold {ratio_threshold}, purchasing {amount} GB")
                
                purchase_result = await purchase_upload(amount, "ratio")
                await send_auto_task_webhook_notification(
                    "auto_buy_upload_ratio",
                    purchase_result["success"],
                    task="upload_credit_ratio",
                    reason="ratio",
                    threshold=ratio_threshold,
                    current_ratio=stats.get("ratio"),
                    purchase_size=amount,
                    amount=round(float(purchase_result.get("amount") or 0), 2),
                    seedbonus=purchase_result.get("seedbonus"),
                    error=purchase_result.get("error"),
                )
                if purchase_result["success"]:
                    purchased = True
                    if purchase_result["seedbonus"] is not None:
                        current_seedbonus = purchase_result["seedbonus"]
        
        # Check buffer threshold (only if we didn't already purchase)
        if buffer_check_enabled and not purchased:
            buffer_threshold = float(app.config.get("AUTO_BUY_UPLOAD_BUFFER_THRESHOLD", 10))
            if stats['buffer_gb'] < buffer_threshold:
                amount = float(app.config.get("AUTO_BUY_UPLOAD_BUFFER_AMOUNT", 50))
                app.logger.info(f"[AUTO-UPLOAD] Buffer {stats['buffer_gb']:.2f} GB below threshold {buffer_threshold} GB, purchasing {amount} GB")
                
                purchase_result = await purchase_upload(amount, "buffer")
                await send_auto_task_webhook_notification(
                    "auto_buy_upload_buffer",
                    purchase_result["success"],
                    task="upload_credit_buffer",
                    reason="buffer",
                    threshold=buffer_threshold,
                    current_buffer_gb=stats.get("buffer_gb"),
                    purchase_size=amount,
                    amount=round(float(purchase_result.get("amount") or 0), 2),
                    seedbonus=purchase_result.get("seedbonus"),
                    error=purchase_result.get("error"),
                )
                if purchase_result["success"] and purchase_result["seedbonus"] is not None:
                    current_seedbonus = purchase_result["seedbonus"]

        if bonus_check_enabled:
            bonus_threshold = float(app.config.get("AUTO_BUY_UPLOAD_BONUS_THRESHOLD", 5000))
            amount = float(app.config.get("AUTO_BUY_UPLOAD_BONUS_AMOUNT", 50))
            seedbonus = current_seedbonus
            if seedbonus is None:
                refreshed = await get_user_stats()
                if not refreshed:
                    error = "Could not refresh user stats before bonus check"
                    app.logger.warning(f"[AUTO-UPLOAD-BONUS] {error}")
                    await send_auto_task_webhook_notification(
                        "auto_buy_upload_bonus",
                        False,
                        task="upload_credit_bonus",
                        reason="bonus",
                        threshold=bonus_threshold,
                        purchase_size=amount,
                        error=error,
                    )
                    return
                seedbonus = refreshed.get('seedbonus')

            starting_seedbonus = seedbonus
            purchase_count = 0
            total_purchased = 0.0
            failure_error = None

            while seedbonus is not None and seedbonus >= bonus_threshold:
                app.logger.info(f"[AUTO-UPLOAD] Bonus points {seedbonus} >= threshold {bonus_threshold}, purchasing {amount} GB")
                purchase_result = await purchase_upload(amount, "bonus")
                if not purchase_result["success"]:
                    failure_error = purchase_result.get("error") or "Purchase failed"
                    break
                purchase_count += 1
                total_purchased += float(purchase_result.get("amount") or 0)
                new_seedbonus = purchase_result.get("seedbonus")
                if new_seedbonus is None:
                    refreshed = await get_user_stats()
                    if not refreshed:
                        failure_error = "Could not refresh user stats after purchase"
                        app.logger.warning(f"[AUTO-UPLOAD-BONUS] {failure_error}")
                        break
                    new_seedbonus = refreshed.get('seedbonus')
                if new_seedbonus is None:
                    failure_error = "Could not determine remaining bonus points after purchase"
                    app.logger.warning(f"[AUTO-UPLOAD-BONUS] {failure_error}")
                    break
                if new_seedbonus >= seedbonus:
                    failure_error = "Bonus points did not decrease after purchase; stopping loop"
                    app.logger.warning(f"[AUTO-UPLOAD-BONUS] {failure_error}")
                    break
                seedbonus = new_seedbonus

            if purchase_count > 0 or failure_error:
                await send_auto_task_webhook_notification(
                    "auto_buy_upload_bonus",
                    failure_error is None and purchase_count > 0,
                    task="upload_credit_bonus",
                    reason="bonus",
                    threshold=bonus_threshold,
                    purchase_size=amount,
                    purchase_count=purchase_count,
                    amount=round(total_purchased, 2),
                    starting_seedbonus=starting_seedbonus,
                    seedbonus=seedbonus,
                    error=failure_error,
                )


# --- SESSION AND API HELPERS ---
async def ensure_mam_session_cookie() -> bool:
    if not mam_session_cookies.get("mam_id") and app.config.get("MAM_ID"):
        mam_session_cookies["mam_id"] = normalize_mam_cookie_value(app.config.get("MAM_ID"))
    return bool(mam_session_cookies.get("mam_id"))


def format_cookie_for_display(cookie_value: str | None) -> str:
    value = str(cookie_value or "").strip()
    if not value:
        return "Not synced"
    return value


async def login_mam():
    """Checks if the MAM session is valid by attempting to load user data."""
    result = await fetch_mam_json_load_result()
    return result["data"] is not None

MAM_MIN_RATIO = 1.0  # MyAnonaMouse's global ratio rule for every member
MAM_VIP_RATIO = 2.0  # the ratio needed to buy VIP in the bonus store


def mam_download_budget_bytes(user_data: dict, ratio: float = MAM_MIN_RATIO) -> int | None:
    """How much more can be downloaded (not freeleech) before the ratio falls to ``ratio``."""
    gib = 1024 ** 3
    try:
        uploaded = float(user_data["uploaded_bytes"]) if user_data.get("uploaded_bytes") is not None \
            else parse_size_to_gb(user_data.get("uploaded"), default=None) * gib
        downloaded = float(user_data["downloaded_bytes"]) if user_data.get("downloaded_bytes") is not None \
            else parse_size_to_gb(user_data.get("downloaded"), default=None) * gib
    except (TypeError, ValueError):
        return None
    return max(0, int(uploaded / ratio - downloaded))


def add_mam_download_budgets(user_data: dict) -> None:
    user_data["download_budget_bytes"] = mam_download_budget_bytes(user_data, MAM_MIN_RATIO)
    user_data["vip_budget_bytes"] = mam_download_budget_bytes(user_data, MAM_VIP_RATIO)
    user_data["min_ratio"] = MAM_MIN_RATIO
    user_data["vip_ratio"] = MAM_VIP_RATIO


async def push_mam_stats():
    """Fetch MAM user stats and broadcast them via SSE."""
    user_data = await fetch_mam_json_load()
    
    if not user_data:
        app.logger.debug("[MAM-STATS] Not logged in or fetch failed, skipping stats push")
        return

    # Format seedbonus for display
    if seedbonus := user_data.get("seedbonus"):
        user_data["seedbonus_formatted"] = f"{seedbonus:,}"
    add_mam_download_budgets(user_data)

    # Broadcast MAM stats via SSE
    await broadcast_payload({
        "event": "mam-stats",
        "data": user_data
    })
    app.logger.debug("[MAM-STATS] Successfully pushed MAM stats via SSE")


def normalize_spaces(text: str) -> str:
    if text is None:
        return ""
    return re.sub(r"\s+", " ", str(text).strip())


def build_wildcard_clause(text: str) -> str:
    words = [w.strip("*").strip() for w in normalize_spaces(text).split() if w.strip("*").strip()]
    meaningful_words = [w for w in words if len(re.sub(r"\W+", "", w, flags=re.UNICODE)) >= 2]
    words_for_query = meaningful_words if meaningful_words else words
    wildcard_words = [f"*{w}*" for w in words_for_query]
    return " ".join(wildcard_words)


def build_author_initials_variant(query: str) -> str | None:
    """
    Normalize likely author-initial patterns to MAM style:
    "jk rowling" -> "j k rowling", "j.k. rowling" -> "j k rowling", "rr martin" -> "r r martin".
    Returns None when no likely initials pattern is found or query seems advanced/operator-heavy.
    """
    if query is None:
        return None
    query = str(query)
    if not query.strip():
        return None
    if re.search(r'[|()"*]', query):
        return None

    raw_tokens = [token for token in normalize_spaces(query).split(" ") if token]
    if not raw_tokens:
        return None

    has_non_initial_word = any(len(re.sub(r"[^A-Za-z]", "", token)) >= 3 for token in raw_tokens)
    if not has_non_initial_word:
        return None

    normalized_tokens = []
    changed = False

    for raw in raw_tokens:
        token = raw.strip()
        if not token:
            continue

        stripped = token.strip(".,;:!?")
        if not stripped:
            continue

        # Dotted initials chunk like "j.k." or "j.r.r."
        dotted_letters = re.findall(r"[A-Za-z]", stripped)
        is_dotted_initials = "." in stripped and len(dotted_letters) >= 2 and re.fullmatch(r"[A-Za-z.]+", stripped)
        if is_dotted_initials:
            normalized_tokens.extend(dotted_letters)
            changed = True
            continue

        letters_only = re.sub(r"[^A-Za-z]", "", stripped)
        is_initial_cluster = (
            len(letters_only) == 2
            and letters_only.isalpha()
            and not re.search(r"[AEIOUaeiou]", letters_only)
        )
        if is_initial_cluster:
            normalized_tokens.extend(list(letters_only))
            changed = True
            continue

        normalized_tokens.append(stripped)

    if not changed:
        return None

    variant = normalize_spaces(" ".join(normalized_tokens))
    if not variant:
        return None
    if variant.lower() == normalize_spaces(query).lower():
        return None
    return variant

# --- QUART ROUTES ---
@app.route('/mam/autosuggest', methods=['GET'])
async def mam_autosuggest():
    def autosuggest_response(payload, cache_status="miss"):
        response = jsonify(payload)
        response.headers["X-Autosuggest-Cache"] = cache_status
        return response

    # 1. Capture and clean input
    raw_query = request.args.get('q', '').strip()
    
    # Basic length check on the raw input; no suggestions for guests, since
    # every keystroke would be a MyAnonaMouse request on the owner's account.
    if len(raw_query) < 3 or accounts.is_guest() or has_content_limits(accounts.current_account_or_none()):
        # (Suggestions are shared and unfiltered, so not for accounts with content limits either.)
        return autosuggest_response([])

    # 2. Prepare MAM Request
    if not await ensure_mam_session_cookie():
        return autosuggest_response([])

    url = f"{app.config['MAM_API_URL']}/tor/js/loadSearchJSONbasic.php"
    
    def get_nonempty_list(name):
        return [v for v in request.args.getlist(name) if v]

    lang_ids = get_nonempty_list("language_ids") or get_nonempty_list("language_ids[]")
    if not lang_ids:
        lang_value = request.args.get("language", "English")
        if lang_value.isdigit():
            lang_ids = [lang_value]
        else:
            lang_ids = [str(language_dict.get(lang_value, 1))]

    search_field_names = [
        "search_in_title",
        "search_in_author",
        "search_in_series",
        "search_in_narrator",
    ]
    has_search_param = any(request.args.get(name) is not None for name in search_field_names)
    default_search_fields = {
        "search_in_title": True,
        "search_in_author": True,
        "search_in_series": True,
        "search_in_narrator": False,
    }

    def checkbox_state(name):
        val = request.args.get(name)
        if val is None:
            return default_search_fields.get(name, False) if not has_search_param else False
        return val in ("true", "on", "1", "yes")

    def bool_arg(name, default=False):
        val = request.args.get(name)
        if val is None:
            return default
        return str(val).strip().lower() in {"true", "on", "1", "yes"}

    title_on = checkbox_state("search_in_title")
    author_on = checkbox_state("search_in_author")
    series_on = checkbox_state("search_in_series")
    narrator_on = checkbox_state("search_in_narrator")
    cache_only = bool_arg("cache_only", False)
    if author_on and not title_on:
        title_on = True

    base_wildcard_clause = build_wildcard_clause(raw_query)
    author_variant = build_author_initials_variant(raw_query) if author_on else None
    variant_wildcard_clause = build_wildcard_clause(author_variant) if author_variant else ""
    quoted_variant = author_variant.replace('"', '').strip() if author_variant else ""

    # Query fallback order for autosuggest (loadSearchJSONbasic.php):
    # 1) normalized author-friendly variant for initials (best recall)
    # 2) original wildcard query
    # 3) exact normalized phrase
    query_candidates = []
    if variant_wildcard_clause:
        query_candidates.append(variant_wildcard_clause)
    if base_wildcard_clause:
        query_candidates.append(base_wildcard_clause)
    if quoted_variant:
        query_candidates.append(f"\"{quoted_variant}\"")
    query_candidates = list(dict.fromkeys([clause for clause in query_candidates if clause]))

    if not query_candidates:
        return autosuggest_response([])

    suggestion_limit = app.config.get("MAX_AUTOCOMPLETE_RESULTS", FALLBACK_CONFIG["MAX_AUTOCOMPLETE_RESULTS"])
    try:
        suggestion_limit = int(suggestion_limit)
    except (TypeError, ValueError):
        suggestion_limit = FALLBACK_CONFIG["MAX_AUTOCOMPLETE_RESULTS"]
    if suggestion_limit <= 0:
        suggestion_limit = FALLBACK_CONFIG["MAX_AUTOCOMPLETE_RESULTS"]

    # Over-fetch to better fill the final deduped list.
    fetch_perpage = min(max(suggestion_limit * 3, suggestion_limit), 200)

    # Construct parameters to match the main search filters
    params = {
        "tor[text]": query_candidates[0],
        "tor[sortType]": "seeders",
        "perpage": fetch_perpage,
        "thumbnail": "true",

        # Dynamic Filters from URL params
        "tor[browse_lang][]": lang_ids,
        "tor[searchType]": "all"
    }
    for field, enabled in {"title": title_on, "author": author_on, "narrator": narrator_on, "series": series_on}.items():
        if enabled:
            params[f"tor[srchIn][{field}]"] = "true"

    # Apply Category Filter
    main_cats = [m for m in request.args.getlist("main_cat") if m]
    if not main_cats:
        main_cats = [m for m in request.args.getlist("media_type") if m]
    effective_main_cats = []
    if main_cats and "all" not in main_cats:
        effective_main_cats = list(dict.fromkeys(main_cats))
        params["tor[main_cat][]"] = effective_main_cats

    def fuzzy_score(query_text, candidate_text):
        query_norm = normalize_spaces(query_text)
        candidate_norm = normalize_spaces(candidate_text)
        if not query_norm or not candidate_norm:
            return 0.0
        if fuzz is not None:
            return float(fuzz.WRatio(query_norm, candidate_norm))
        return float(SequenceMatcher(None, query_norm.lower(), candidate_norm.lower()).ratio() * 100.0)

    selected_primary_fields = [
        name for name, enabled in (
            ("title", title_on),
            ("author", author_on),
            ("series", series_on),
            ("narrator", narrator_on),
        ) if enabled
    ]
    if not selected_primary_fields:
        selected_primary_fields = ["title"]
    field_priority = {"title": 0, "series": 1, "author": 2, "narrator": 3}
    seen_by_primary_type = {"title": set(), "author": set(), "series": set(), "narrator": set()}

    cache_key = make_autosuggest_cache_key(
        raw_query=raw_query,
        query_candidates=query_candidates,
        lang_ids=lang_ids,
        main_cats=effective_main_cats,
        selected_fields=selected_primary_fields,
        suggestion_limit=suggestion_limit,
    )
    cached_payload = await get_cached_autosuggest_response(cache_key)
    if cached_payload is not None:
        return autosuggest_response(cached_payload, "hit")
    if cache_only:
        return autosuggest_response([])

    # 3. Enforce Rate Limit before calling upstream
    wait_or_success = await mam_autosuggest_limiter.acquire()
    if wait_or_success is not True:
        await asyncio.sleep(wait_or_success)

    def normalize_dedupe_text(value):
        return normalize_spaces(value).lower()

    try:
        raw_results = []
        for query_text in query_candidates:
            params["tor[text]"] = query_text
            resp = await request_mam("GET", url, params=params, cookies=mam_session_cookies, timeout=5.0)
            if resp.status_code != 200:
                continue
            data = resp.json()
            raw_results = data.get('data', [])
            if raw_results:
                break

        if not raw_results:
            return autosuggest_response([])
        phrase_candidates = []

        for row_index, row in enumerate(raw_results):
                # -- Parse Author --
                author_str = "Unknown"
                try:
                    if row.get('author_info'):
                        auth_data = json.loads(row['author_info'])
                        author_str = ", ".join(str(v) for v in auth_data.values())
                except:
                    pass

                # -- Parse Narrator --
                narrator_str = ""
                try:
                    if row.get('narrator_info'):
                        narr_data = json.loads(row['narrator_info'])
                        narrator_str = ", ".join(str(v) for v in narr_data.values())
                except:
                    pass

                # -- Parse Series --
                series_str = ""
                try:
                    if row.get('series_info'):
                        ser_data = json.loads(row['series_info'])
                        if ser_data:
                            first_series = next(iter(ser_data.values()))
                            name = first_series[0]
                            series_str = str(name)
                except:
                    pass

                title_str = str(row.get('title', 'Unknown'))
                author_display = normalize_spaces(author_str)
                if author_display.lower() == "unknown":
                    author_display = ""
                candidate_texts = {
                    "title": title_str,
                    "author": author_str,
                    "series": series_str,
                    "narrator": narrator_str,
                }
                for field in selected_primary_fields:
                    primary_text = normalize_spaces(candidate_texts.get(field, ""))
                    dedupe_key = normalize_dedupe_text(primary_text)
                    if not dedupe_key:
                        continue
                    if dedupe_key in seen_by_primary_type[field]:
                        continue

                    seen_by_primary_type[field].add(dedupe_key)
                    try:
                        seeders = int(row.get("seeders", 0) or 0)
                    except (TypeError, ValueError):
                        seeders = 0

                    phrase_candidates.append({
                        "primary_type": field,
                        "primary_text": primary_text,
                        "author_text": author_display,
                        "seeders": seeders,
                        "score": fuzzy_score(raw_query, primary_text),
                        "row_index": row_index,
                        "field_priority": field_priority[field],
                    })

        phrase_candidates.sort(
            key=lambda item: (-item["score"], item["field_priority"], -item["seeders"], item["row_index"])
        )
        suggestions = [
            {
                "primary_type": item["primary_type"],
                "primary_text": item["primary_text"],
                "author_text": item.get("author_text", ""),
                "seeders": item["seeders"],
                "match_score": round(item["score"], 2),
            }
            for item in phrase_candidates[:suggestion_limit]
        ]

        await set_cached_autosuggest_response(cache_key, suggestions)
        return autosuggest_response(suggestions)

    except Exception as e:
        app.logger.error(f"MAM Autosuggest Error: {e}")
        return autosuggest_response([])
    
    
@app.route('/mam/status', methods=['GET'])
async def mam_status(): 
    result = await fetch_mam_json_load_result()
    if result["data"] is not None:
        return jsonify({
            'status': 'connected',
            'message': 'MyAnonaMouse is connected.',
            'proxy_status': build_mam_proxy_status_payload(),
        })

    status_code = result["status_code"] if result["status_code"] is not None else 401
    return jsonify({
        'status': 'not connected',
        'message': result["message"] or 'Not logged into MAM or failed to fetch data',
        'proxy_status': build_mam_proxy_status_payload(),
    }), status_code


@app.route('/mam/user_data', methods=['GET'])
async def mam_user_data():
    result = await fetch_mam_json_load_result()
    user_data = result["data"]
    current_cookie_display = format_cookie_for_display(mam_session_cookies.get("mam_id"))
    
    if not user_data:
        status_code = result["status_code"] if result["status_code"] is not None else 401
        return jsonify({
            'error': result["message"] or 'Not logged into MAM or failed to fetch data',
            'message': result["message"] or 'Not logged into MAM or failed to fetch data',
            'current_mam_cookie': current_cookie_display,
            'proxy_status': build_mam_proxy_status_payload(),
        }), status_code
        
    if seedbonus := user_data.get("seedbonus"):
        user_data["seedbonus_formatted"] = f"{seedbonus:,}"
    add_mam_download_budgets(user_data)

    user_data["message"] = "MyAnonaMouse is connected."
    user_data["current_mam_cookie"] = current_cookie_display
    user_data["proxy_status"] = build_mam_proxy_status_payload()
        
    return jsonify(user_data)

@app.route('/mam/buy_vip', methods=['POST'])
async def mam_buy_vip():
    """Buy VIP credit using bonus points. Accepts 'max' or specific weeks."""
    if not await login_mam():
        return jsonify({'success': False, 'error': 'Not logged into MAM'}), 401

    try:
        data = await request.get_json() or {}
        duration = normalize_spaces(data.get('duration', 'max')).lower()
        if duration not in VALID_VIP_DURATIONS:
            return jsonify({
                'success': False,
                'error': 'Invalid duration. Valid options are 4, 8, 12, or max.'
            }), 400

        if duration == 'max':
            user_data = await fetch_mam_json_load()
            max_weeks = calculate_vip_topup_weeks(user_data)
            if max_weeks < VIP_MIN_WEEKS:
                return jsonify({
                    'success': False,
                    'error': f"Minimum VIP purchase is {VIP_MIN_WEEKS} week."
                }), 400
        result = await request_bonus_store({
            'spendtype': 'VIP',
            'duration': duration,
        })

        if result.get('success'):
            app.logger.info(f"VIP purchase successful - Duration: {duration}, Amount added: {result.get('amount')} weeks, Remaining bonus: {result.get('seedbonus')}")
            await push_mam_stats()
        else:
            app.logger.warning(f"VIP purchase failed: {result}")

        if result.get('success'):
            return jsonify(result)
        return jsonify({
            **result,
            'success': False,
            'error': normalize_bonus_store_error(result),
        }), 400
    except Exception as e:
        app.logger.error(f"Error buying VIP credit: {e}")
        return jsonify({'success': False, 'error': 'Failed to purchase VIP'}), 503

@app.route('/mam/buy_upload', methods=['POST'])
async def mam_buy_upload():
    """
    Buy upload credit using the MAM bonus store.
    Accepts 'max' or a specific whole number of GB >= 50.
    """
    if not await login_mam():
        return jsonify({'success': False, 'error': 'Not logged into MAM'}), 401
    
    data = await request.get_json() or {}
    raw_amount = data.get('amount')
    use_max = str(raw_amount).strip().lower() == 'max'
    normalized_amount = None if use_max else normalize_upload_credit_amount(raw_amount)
    if not use_max and normalized_amount is None:
        return jsonify({
            'success': False,
            'error': f'Invalid amount: {raw_amount}. Use a whole number of GB that is {UPLOAD_CREDIT_MIN_GB} or higher, or max.'
        }), 400

    try:
        result = await request_bonus_store({
            'spendtype': 'upload',
            'amount': UPLOAD_MAX_AFFORDABLE_LITERAL if use_max else normalized_amount,
        })
    except Exception as e:
        app.logger.error(f"[BUY-UPLOAD] Exception: {e}")
        return jsonify({'success': False, 'error': 'Failed to purchase upload credit'}), 503

    if result.get('success'):
        app.logger.info(f"[BUY-UPLOAD] Success: {result}")
        await push_mam_stats()
        if result.get('amount') in (None, "") and normalized_amount is not None:
            result['amount'] = normalized_amount
        return jsonify(result)

    error = normalize_bonus_store_error(result)
    app.logger.warning(f"[BUY-UPLOAD] Purchase failed: {result}")
    return jsonify({
        **result,
        'success': False,
        'error': error,
    }), 400


@app.route('/mam/buy_wedge', methods=['POST'])
async def mam_buy_wedge():
    """Buy a personal Freeleech wedge using bonus points."""
    if not await login_mam():
        return jsonify({'success': False, 'error': 'Not logged into MAM'}), 401

    try:
        result = await request_bonus_store({
            'spendtype': 'wedges',
            'source': 'points',
        })
    except Exception as e:
        app.logger.error(f"Error buying wedge: {e}")
        return jsonify({'success': False, 'error': 'Failed to purchase wedge'}), 503

    if result.get('success'):
        app.logger.info(f"Wedge purchase successful - Remaining bonus: {result.get('seedbonus')}")
        await push_mam_stats()
        return jsonify(result)

    app.logger.warning(f"Wedge purchase failed: {result}")
    return jsonify({
        **result,
        'success': False,
        'error': normalize_bonus_store_error(result),
    }), 400
        

# Helper function to clean the specific MAM JSON format
def parse_mam_metadata(json_str, is_series=False):
    if not json_str:
        return ""
    try:
        data = json.loads(json_str)
        # Ranking may already have flattened author/narrator names. A name
        # such as "123" is valid JSON too, but is not a metadata mapping.
        if not isinstance(data, dict):
            if is_series and not data:
                return ""
            return html.unescape(str(json_str))
        if not data:
            return ""

        items = []
        # Series format: {"id": ["Series Name", "Book Number", Total]}
        if is_series:
            for val in data.values():
                if isinstance(val, list) and len(val) >= 2:
                    # Formats as "Artemis Fowl #05"
                    items.append(f"{val[0]} #{val[1]}")
        
        # Author/Narrator format: {"id": "Name"}
        else:
            for val in data.values():
                items.append(str(val))
                
        # Join multiple (e.g. multiple authors) and unescape HTML
        return html.unescape(", ".join(items))
    except (json.JSONDecodeError, TypeError):
        # Fallback if it's not JSON, just return unescaped string
        return html.unescape(str(json_str))

def sanitize_mam_api_url(url: str | None) -> str:
    raw_url = str(url or "").strip()
    if not raw_url:
        return "<missing>"

    try:
        parsed = urlparse(raw_url)
    except ValueError:
        return "<invalid-url>"

    hostname = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    if parsed.username or parsed.password:
        netloc = f"<redacted>@{hostname}{port}" if hostname else "<redacted>"
    else:
        netloc = parsed.netloc or hostname

    return parsed._replace(netloc=netloc, query="", fragment="").geturl() or raw_url


async def fetch_mam_json_load_result():
    """
    Unified helper to fetch data from jsonLoad.php with structured diagnostics.
    Returns a dict with keys: data, message, status_code.
    """
    url = app.config.get("MAM_API_URL")
    sanitized_url = sanitize_mam_api_url(url)
    await ensure_mam_session_cookie()
    mam_id_present = bool(mam_session_cookies.get("mam_id"))

    if not url:
        message = "MAM API URL is not configured."
        app.logger.warning("[MAM-API] %s url=%s mam_id_present=%s", message, sanitized_url, mam_id_present)
        return {"data": None, "message": message, "status_code": 500}

    if not mam_id_present:
        message = "MAM session ID is not configured."
        app.logger.warning("[MAM-API] %s url=%s mam_id_present=%s", message, sanitized_url, mam_id_present)
        return {"data": None, "message": message, "status_code": 401}

    api_url = f"{url}/jsonLoad.php"
    try:
        response = await request_mam("GET", api_url, cookies=mam_session_cookies, timeout=10)
        response.raise_for_status()
        data = response.json()
        return {"data": data, "message": "MyAnonaMouse is connected.", "status_code": response.status_code}
    except httpx.TimeoutException as exc:
        message = f"MAM API request timed out: {exc}" if str(exc).strip() else "MAM API request timed out."
        app.logger.warning(
            "[MAM-API] jsonLoad.php timeout: url=%s status=%s mam_id_present=%s error=%s",
            sanitized_url,
            "n/a",
            mam_id_present,
            str(exc),
        )
        return {"data": None, "message": message, "status_code": 504}
    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code if exc.response is not None else 502
        response_preview = ""
        if exc.response is not None:
            response_preview = (exc.response.text or "")[:200]
        message = f"MAM API request failed with HTTP {status_code}."
        app.logger.warning(
            "[MAM-API] jsonLoad.php HTTP error: url=%s status=%s mam_id_present=%s response=%r error=%s",
            sanitized_url,
            status_code,
            mam_id_present,
            response_preview,
            str(exc),
        )
        return {"data": None, "message": message, "status_code": status_code}
    except httpx.RequestError as exc:
        message = f"MAM API request error: {exc}"
        app.logger.warning(
            "[MAM-API] jsonLoad.php request error: url=%s status=%s mam_id_present=%s error=%s",
            sanitized_url,
            "n/a",
            mam_id_present,
            str(exc),
        )
        return {"data": None, "message": message, "status_code": 502}
    except ValueError as exc:
        message = f"MAM API returned invalid JSON: {exc}"
        app.logger.warning(
            "[MAM-API] jsonLoad.php invalid JSON: url=%s status=%s mam_id_present=%s error=%s",
            sanitized_url,
            200,
            mam_id_present,
            str(exc),
        )
        return {"data": None, "message": message, "status_code": 502}
    except Exception as exc:
        message = f"Unexpected MAM API error: {exc}"
        app.logger.warning(
            "[MAM-API] jsonLoad.php unexpected error: url=%s status=%s mam_id_present=%s error=%s",
            sanitized_url,
            "n/a",
            mam_id_present,
            str(exc),
        )
        return {"data": None, "message": message, "status_code": 502}


async def fetch_mam_json_load():
    """
    Backwards-compatible wrapper returning only the JSON dict on success.
    """
    result = await fetch_mam_json_load_result()
    return result["data"]
    
async def get_user_stats():
    """Helper to fetch current user stats (ratio, uploaded, downloaded, seedbonus)."""
    data = await fetch_mam_json_load()
    
    if not data:
        return None
        
    try:
        # --- ROBUST NUMBER PARSER ---
        def safe_float(val):
            """Safely converts strings to float, handling commas, Infinity, and NaN."""
            if val is None: return 0.0
            if isinstance(val, (int, float)): return float(val)
            
            # Clean string: remove commas, whitespace
            s = str(val).strip().replace(',', '')
            
            # Handle Infinity / NaN
            if '∞' in s or 'inf' in s.lower():
                return float('inf')
            if 'nan' in s.lower() or '---' in s:
                return 0.0
                
            try:
                return float(s)
            except (ValueError, TypeError):
                app.logger.warning(f"Could not parse stat '{val}', defaulting to 0.0")
                return 0.0

        uploaded_gb = parse_size_to_gb(data.get('uploaded', '0 GiB'))
        downloaded_gb = parse_size_to_gb(data.get('downloaded', '0 GiB'))
        
        # Now safe to use safe_float on these fields too
        ratio = safe_float(data.get('ratio', 0))
        seedbonus = safe_float(data.get('seedbonus', 0))
        
        return {
            'uploaded_gb': uploaded_gb,
            'downloaded_gb': downloaded_gb,
            'buffer_gb': uploaded_gb - downloaded_gb,
            'ratio': ratio,
            'seedbonus': seedbonus
        }
    except Exception as e:
        app.logger.error(f"Error parsing user stats: {e}")
        return None

async def fetch_torrent_file_from_mam(torrent_url: str) -> tuple[bytes | None, str | None]:
    """
    Downloads a .torrent file with MAM cookies so the app can upload raw bytes
    to qBittorrent instead of delegating URL fetch/authentication to qB.
    """
    if not torrent_url:
        return None, None

    await ensure_mam_session_cookie()

    try:
        cookies = mam_session_cookies if is_mam_host(torrent_url) else None
        response = await request_mam("GET", torrent_url, cookies=cookies, timeout=15.0)
        response.raise_for_status()

        torrent_bytes = response.content
        if not torrent_bytes:
            return None, None

        filename = "download.torrent"
        content_disposition = response.headers.get("Content-Disposition", "")
        filename_match = re.search(
            r"filename\*?=(?:UTF-8''|\"|)?([^\";]+)",
            content_disposition,
            flags=re.IGNORECASE
        )
        if filename_match:
            filename = unquote(filename_match.group(1)).strip()
        else:
            basename = os.path.basename(urlparse(str(response.url)).path)
            if basename:
                filename = basename

        if not filename.lower().endswith(".torrent"):
            filename = f"{filename}.torrent"

        return torrent_bytes, filename
    except Exception as e:
        app.logger.error(f"Failed to download torrent file from MAM URL '{torrent_url}': {e}")
        return None, None


def append_personal_freeleech_flag(torrent_url: str) -> str:
    """Appends the MAM freeleech flag to a download URL without disturbing other query params."""
    normalized_url = str(torrent_url or "").strip()
    if not normalized_url:
        return normalized_url

    parsed = urlparse(normalized_url)
    if any(key == "fl" for key, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        return normalized_url

    next_query = f"{parsed.query}&fl" if parsed.query else "fl"
    return parsed._replace(query=next_query).geturl()


def build_mam_download_link(base_download_url: str, dl_value: Any, torrent_id: Any) -> str:
    """Build a MAM download URL containing exactly one current ``tid`` parameter."""
    normalized_dl = str(dl_value or "").strip()
    normalized_tid = str(torrent_id or "").strip()
    if not normalized_dl or not normalized_tid:
        return ""

    parsed = urlparse(f"{base_download_url}{normalized_dl}")
    query_parts = []
    for part in parsed.query.split("&"):
        if not part:
            continue
        query_key = unquote(part.partition("=")[0]).strip().lower()
        if query_key != "tid":
            query_parts.append(part)

    query_parts.append(f"tid={normalized_tid}")
    return parsed._replace(query="&".join(query_parts)).geturl()

# --- GENERIC TORRENT CLIENT ROUTES ---
@app.route('/client/status', methods=['GET'])
async def client_status():
    if not torrent_client: return jsonify({"status": "error", "message": "Client not initialized"}), 500
    # Only login if needed (handled by client usually, but we force login in other places)
    try:
        return jsonify(await torrent_client.get_status())
    except Exception as exc:
        app.logger.warning(f"[CLIENT-STATUS] Initial status check failed; retrying login: {exc}")
        try:
            await torrent_client.login()
            status = await torrent_client.get_status()
            app.logger.info(
                f"[CLIENT-STATUS] Retry completed with status={status.get('status')} message={status.get('message', '')}"
            )
            return jsonify(status)
        except Exception as retry_exc:
            app.logger.error(f"[CLIENT-STATUS] Retry failed after login attempt: {retry_exc}")
            return jsonify({
                "status": "error",
                "message": f"Client status retry failed: {retry_exc}",
                "display_name": getattr(torrent_client, "display_name", "Torrent Client"),
            }), 502


def build_torrent_client_probe_config(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    probe_config = app.config.copy()
    if not isinstance(payload, dict):
        return probe_config

    for key in (
        "TORRENT_CLIENT_TYPE",
        "TORRENT_CLIENT_URL",
        "TORRENT_CLIENT_USERNAME",
        "TORRENT_CLIENT_PASSWORD",
    ):
        if key not in payload:
            continue
        probe_config[key] = str(payload.get(key) or "")

    return probe_config


async def get_torrent_client_probe_status(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    probe_config = build_torrent_client_probe_config(payload)
    try:
        probe_client = get_torrent_client(probe_config)
    except Exception as exc:
        return {
            "status": "error",
            "message": f"Unable to initialize torrent client: {exc}",
            "display_name": get_client_display_name(probe_config.get("TORRENT_CLIENT_TYPE")),
        }

    try:
        status = await probe_client.get_status()
    except Exception as exc:
        app.logger.warning(f"[CLIENT-PROBE] Initial status check failed; retrying login: {exc}")
        try:
            await probe_client.login()
            status = await probe_client.get_status()
        except Exception as retry_exc:
            app.logger.error(f"[CLIENT-PROBE] Retry failed after login attempt: {retry_exc}")
            status = {
                "status": "error",
                "message": f"Torrent client probe failed: {retry_exc}",
                "display_name": getattr(probe_client, "display_name", "Torrent Client"),
            }

    if not status.get("display_name"):
        status["display_name"] = getattr(probe_client, "display_name", "Torrent Client")
    return status


@app.route('/api/settings/test-torrent-client', methods=['POST'])
async def test_torrent_client_settings():
    payload = await request.get_json(silent=True) or {}
    status = await get_torrent_client_probe_status(payload)
    return jsonify(status)


def format_hardcover_probe_error(exc: Exception) -> tuple[str, int | None]:
    raw_message = str(exc or "").strip()
    if isinstance(exc, HardcoverAPIError):
        status_code = exc.status_code
        if status_code is not None:
            details = []
            if exc.code:
                details.append(exc.code)
            if exc.scope:
                details.append(f"required scope: {exc.scope}")
            suffix = f": {', '.join(details)}" if details else ""
            return f"HTTP {status_code}{suffix}", status_code

    if raw_message.startswith("http_"):
        try:
            status_code = int(raw_message.split("_", 1)[1].split(":", 1)[0])
        except (IndexError, ValueError):
            return raw_message or "Hardcover request failed.", None
        return f"HTTP {status_code}", status_code

    if raw_message.startswith("graphql_error:"):
        return raw_message.split(":", 1)[1].strip() or "GraphQL error", None

    if raw_message.startswith("request_error:"):
        return f"Request error: {raw_message.split(':', 1)[1].strip()}", None

    if raw_message.startswith("timeout:"):
        return f"Timeout: {raw_message.split(':', 1)[1].strip()}", None

    return raw_message or "Hardcover request failed.", None


@app.route('/api/settings/test-hardcover', methods=['POST'])
async def test_hardcover_settings():
    payload = await request.get_json(silent=True) or {}
    token = str(payload.get("HARDCOVER_API_TOKEN") or "").strip()
    if not token:
        return jsonify({
            "status": "idle",
            "message": "Enter a Hardcover API key to test the connection.",
        })

    endpoint = str(
        payload.get("HARDCOVER_API_URL")
        or app.config.get("HARDCOVER_API_URL")
        or FALLBACK_CONFIG["HARDCOVER_API_URL"]
    ).strip() or FALLBACK_CONFIG["HARDCOVER_API_URL"]
    user_agent = str(
        app.config.get("HARDCOVER_USER_AGENT")
        or FALLBACK_CONFIG["HARDCOVER_USER_AGENT"]
    ).strip() or FALLBACK_CONFIG["HARDCOVER_USER_AGENT"]
    try:
        rate_limit = int(app.config.get("HARDCOVER_RATE_LIMIT", FALLBACK_CONFIG["HARDCOVER_RATE_LIMIT"]))
    except (TypeError, ValueError):
        rate_limit = FALLBACK_CONFIG["HARDCOVER_RATE_LIMIT"]

    client = HardcoverClient(
        token,
        endpoint=endpoint,
        user_agent=user_agent,
        timeout_seconds=15.0,
        rate_limit=rate_limit,
    )
    try:
        async with client:
            # A single search validates the catalog scope and the operation that
            # enrichment depends on. Account identity is a separate optional
            # capability for library/status features.
            await client.search("MouseSearch connection test", "Book", 1)
            await client.resolve_identity()
    except HardcoverAPIError as exc:
        message, http_status = format_hardcover_probe_error(exc)
        return jsonify({
            "status": "error",
            "message": message,
            "http_status": http_status,
        })
    except Exception as exc:
        return jsonify({
            "status": "error",
            "message": str(exc) or "Hardcover request failed.",
            "http_status": None,
        })

    username = client.viewer_username or ""
    account_id = client.user_id
    if client.user_features_available:
        account_label = username or "Hardcover user"
        message = f"HTTP 200: Connected as {account_label} (ID {account_id})."
    elif client.identity_state == "unavailable":
        message = (
            "HTTP 200: Catalog access is working. This token cannot read the signed-in "
            "account, so library status display and changes will be disabled."
        )
    else:
        message = (
            "HTTP 200: Catalog access is working, but the account capability check "
            "could not be completed. Library status features will remain disabled."
        )

    return jsonify({
        "status": "success",
        "message": message,
        "http_status": 200,
        "user_actions_available": client.user_features_available,
        "me": ({"id": account_id, "username": username} if client.user_features_available else None),
    })

@app.route('/client/categories', methods=['GET'])
async def client_categories():
    if not torrent_client: return jsonify({'error': 'Not connected'}), 401
    # Try fetch, if fail login
    try:
        categories = await torrent_client.get_categories()
    except:
        await torrent_client.login()
        categories = await torrent_client.get_categories()
    # No categories (a fresh client, or Transmission before 4.0, which has no labels) is an empty
    # list, not an error: the category menus would otherwise list the error as a category.
    return jsonify(categories or {})

async def add_torrent_to_client(
    incoming_data: dict,
    *,
    allow_auto_personal_freeleech: bool = True,
    source: str = "direct",
) -> tuple[dict, int]:
    """``_add_torrent_to_client``, then remember the download and who it was for.

    ``source`` is how it happened: "direct", "request" (an approved request) or "watch".
    """
    result, status_code = await _add_torrent_to_client(
        incoming_data, allow_auto_personal_freeleech=allow_auto_personal_freeleech)
    if status_code == 200:
        try:
            recorded = record_download(incoming_data, result, source=source)
            note_download_added(int(recorded.get("size_bytes") or 0), free=bool(recorded.get("is_free")))
        except Exception as exc:  # the history must never fail a download that worked
            app.logger.warning(f"[DOWNLOAD] Couldn't record the download in the history: {exc}")
    return result, status_code


def record_download(incoming_data: dict, result: dict, *, source: str) -> dict:
    used_wedge = bool(result.get("personal_freeleech_applied"))
    is_free = used_wedge or any(
        coerce_bool(incoming_data.get(key), False) for key in ("free", "vip_freeleech", "personal_freeleech", "fl_vip"))
    return account_store.record_download(
        username=str(incoming_data.get("added_by") or ""),
        torrent_id=incoming_data.get("id") or "",
        torrent_hash=result.get("hash") or None,
        title=incoming_data.get("title") or "",
        author=incoming_data.get("author") or "",
        main_cat=incoming_data.get("main_cat") or "",
        size_bytes=int(parse_size_to_gb(incoming_data.get("size")) * 1024 ** 3),
        is_free=is_free,
        used_wedge=used_wedge,
        source=source,
        approved_by=str(incoming_data.get("approved_by") or ""),
    )


async def _add_torrent_to_client(
    incoming_data: dict,
    *,
    allow_auto_personal_freeleech: bool = True,
) -> tuple[dict, int]:
    """
    Add a torrent to the configured client and return ``(payload, http_status)``.

    Shared by the ``/client/add`` route and the Watches runner. Handles the
    buffer check, freeleech flags, fetching the ``.torrent`` bytes, storing
    organize metadata and starting completion monitoring.

    ``allow_auto_personal_freeleech=False`` ignores AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD
    so callers (Watches) decide on wedge use themselves via ``use_personal_freeleech``.
    """

    if not torrent_client:
        return {'error': 'Client not initialized'}, 500

    await torrent_client.login()
    
    # --- NEW: Extract custom path ---
    custom_relative_path = incoming_data.get('custom_relative_path')
    custom_destination_path = incoming_data.get('custom_destination_path')
    # --------------------------------
    
    torrent_url = incoming_data.get('torrent_url') or incoming_data.get('url')
    author = incoming_data.get('author', 'Unknown')
    title = incoming_data.get('title', 'Unknown')
    narrator = parse_mam_metadata(incoming_data.get("narrator", ""))
    # Kept for {Genre}/{Format}/{Category} when the path template is rendered server-side.
    catname = incoming_data.get('catname', '')
    filetype = incoming_data.get('filetype', '')
    # Publication year (from Hardcover enrichment) for the {Year} token.
    year = normalize_release_year(incoming_data.get('year'))
    # MAM's cover image type, so the organizer can save the cover next to the files.
    poster_type = str(incoming_data.get('poster_type') or '').strip()[:40]
    id = incoming_data.get('id', '0')
    category = incoming_data.get('category', app.config.get("TORRENT_CLIENT_CATEGORY", ""))
    torrent_size_str = incoming_data.get('size', '0 GiB')  # e.g., "1.5 GiB"
    use_personal_freeleech_requested = coerce_bool(incoming_data.get('use_personal_freeleech'), False)
    is_public_freeleech = False
    try:
        is_public_freeleech = int(incoming_data.get('free', 0) or 0) == 1
    except (ValueError, TypeError):
        is_public_freeleech = False
    is_vip_freeleech = coerce_bool(incoming_data.get('vip_freeleech'), False)
    is_personal_freeleech = False
    try:
        is_personal_freeleech = int(incoming_data.get('personal_freeleech', 0) or 0) == 1
    except (ValueError, TypeError):
        is_personal_freeleech = False
    should_use_personal_freeleech = False
    if is_public_freeleech:
        app.logger.info("[DOWNLOAD] Personal Freeleech flag skipped: torrent is already public freeleech.")
    elif is_vip_freeleech:
        app.logger.info("[DOWNLOAD] Personal Freeleech flag skipped: torrent is already VIP freeleech.")
    elif is_personal_freeleech:
        app.logger.info("[DOWNLOAD] Personal Freeleech flag skipped: torrent already has personal freeleech.")
    elif use_personal_freeleech_requested:
        should_use_personal_freeleech = True
        app.logger.info(f"[DOWNLOAD] Personal Freeleech will be requested via download URL for torrent {id}")
    elif allow_auto_personal_freeleech and app.config.get("AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD", False):
        torrent_id_for_fl = None
        try:
            if id not in (None, '', '0', 0):
                torrent_id_for_fl = int(id)
        except (ValueError, TypeError):
            torrent_id_for_fl = None

        if torrent_id_for_fl is not None:
            min_size_enabled = app.config.get("AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_ENABLED", False)
            min_size_mb = app.config.get("AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_MB", 0)
            torrent_size_gb = parse_size_to_gb(torrent_size_str, default=None)
            should_use_personal_freeleech = True

            if min_size_enabled:
                if torrent_size_gb is None:
                    should_use_personal_freeleech = False
                    app.logger.info(
                        f"[DOWNLOAD] Auto Freeleech flag skipped for torrent {torrent_id_for_fl}; "
                        f"could not parse torrent size '{torrent_size_str}' for threshold check."
                    )
                elif torrent_size_gb * 1024 <= min_size_mb:
                    should_use_personal_freeleech = False
                    app.logger.info(
                        f"[DOWNLOAD] Auto Freeleech flag skipped for torrent {torrent_id_for_fl}; "
                        f"size {torrent_size_gb * 1024:.2f} MB is not greater than threshold {min_size_mb:.2f} MB."
                    )

            if should_use_personal_freeleech:
                app.logger.info(
                    f"[DOWNLOAD] Auto Freeleech will be requested via download URL for torrent {torrent_id_for_fl}"
                )

    if should_use_personal_freeleech and torrent_url:
        torrent_url = append_personal_freeleech_flag(torrent_url)
    
    # Check if download should be blocked due to low buffer
    if app.config.get("BLOCK_DOWNLOAD_ON_LOW_BUFFER", True) and await login_mam():
        stats = await get_user_stats()
        if stats:
            torrent_size_gb = parse_size_to_gb(torrent_size_str)
            buffer_gb = stats['buffer_gb']
            
            if torrent_size_gb > buffer_gb:
                # Calculate how much upload credit needed
                needed_gb = torrent_size_gb - buffer_gb
                cost_per_gb = UPLOAD_CREDIT_COST_PER_GB  # bonus points
                
                recommended_amount = max(
                    UPLOAD_CREDIT_MIN_GB,
                    math.ceil(needed_gb)
                )
                
                return {
                    'status': 'insufficient_buffer',
                    'buffer_gb': round(buffer_gb, 2),
                    'torrent_size_gb': round(torrent_size_gb, 2),
                    'needed_gb': round(needed_gb, 2),
                    'recommended_amount': recommended_amount,
                    'recommended_cost': int(recommended_amount * cost_per_gb),
                    'seedbonus': stats['seedbonus'],
                    'message': f'Insufficient buffer: {round(buffer_gb, 2)} GB available, {round(torrent_size_gb, 2)} GB needed'
                }, 400
    
    # Never try to download past MyAnonaMouse's unsatisfied limit: the tracker blocks downloading for a day.
    blocked = await unsat_limit_message()
    if blocked:
        app.logger.warning(f"[DOWNLOAD] Refused torrent {id}: {blocked}")
        return {'status': 'unsat_limit', 'error': blocked}, 409

    auto_organize_warning = None
    hash_val = None
    client_type = app.config.get("TORRENT_CLIENT_TYPE", "qbittorrent").lower()
    client_add_kwargs = {}

    supports_binary_add = {"qbittorrent", "transmission"}
    if client_type in supports_binary_add and torrent_url and torrent_url.lower().startswith(("http://", "https://")):
        torrent_file_data, torrent_filename = await fetch_torrent_file_from_mam(torrent_url)
        if torrent_file_data is None:
            return {'error': f'Failed to download torrent file from MAM before sending to {client_type}'}, 400
        client_add_kwargs = {
            "torrent_data": torrent_file_data,
            "torrent_filename": torrent_filename
        }
        hash_val = calculate_torrent_hash_from_bytes(torrent_file_data)
    
    # Check if MID is present - if so, skip hash calculation and resolve hash via MID polling.
    if id and id != '0':
        app.logger.info(f"MID {id} detected - adding torrent without hash calculation")
        
        # Add torrent immediately
        result = await torrent_client.add_torrent(torrent_url, category, mid=id, **client_add_kwargs)
        
        if result['status'] == 'success':
            # Extract additional metadata from incoming_data
            series_info = parse_series_info(incoming_data.get('series_info', ''))
            main_cat = incoming_data.get('main_cat', '')
            download_link = incoming_data.get('download_link', '')
            resolved_hash = normalize_info_hash(result.get('hash') or hash_val or '')

            metadata_payload = {
                "mid": id,
                "author": author,
                "title": title,
                "added_on": datetime.now().isoformat(),
                "status": "pending",
                "retry_count": 0,
                "narrator": narrator,
                "series_info": series_info,
                "category": get_category_name(main_cat),
                "main_cat": main_cat,
                "catname": catname,
                "filetype": filetype,
                "year": year,
                "poster_type": poster_type,
                "download_link": download_link,
                "custom_relative_path": custom_relative_path,
                "custom_destination_path": custom_destination_path,
            }
            if incoming_data.get("added_by"):
                metadata_payload["added_by"] = incoming_data["added_by"]
            if incoming_data.get("approved_by"):
                metadata_payload["approved_by"] = incoming_data["approved_by"]

            if resolved_hash:
                if auto_organize_tracking_enabled():
                    metadata = load_database()
                    metadata_payload.update(organize_record(metadata.get(resolved_hash)))
                    metadata[resolved_hash] = metadata_payload
                    save_database(metadata)
                    app.logger.info(f"Saved metadata for torrent hash: {resolved_hash}")

                monitoring_state[normalize_info_hash(resolved_hash)] = {
                    "added_at": time.time(),
                    "book": kindle_book_info(metadata_payload),
                }
                start_monitoring_loop()

                response_data = {
                    'message': result['message'],
                    'hash': resolved_hash,
                    'personal_freeleech_applied': should_use_personal_freeleech,
                }
                if auto_organize_warning:
                    response_data['warning'] = auto_organize_warning
                return response_data, 200
            
            # Store in pending_mid_resolutions for later hash resolution
            pending_mid_resolutions[id] = {
                "added_at": time.time(),
                "metadata": metadata_payload
            }
            app.logger.info(f"Added MID {id} to pending_mid_resolutions for hash resolution")
            start_monitoring_loop()
            
            return {
                'message': result['message'],
                'personal_freeleech_applied': should_use_personal_freeleech,
            }, 200
        else:
            return {'error': result.get('message', 'Unknown error')}, 400
    
    # Fallback: No MID or auto-organize disabled - use old hash-based approach
    if not hash_val:
        app.logger.warning(f"WARNING: running hash calculation for torrent URL without MID: {torrent_url}")
        hash_val = await calculate_torrent_hash_from_url(torrent_url)
    
    if auto_organize_tracking_enabled():
        if not hash_val:
            auto_organize_warning = "Unable to calculate hash - auto-organization will not work."
        else:
            # Extract additional metadata from incoming_data
            series_info = parse_series_info(incoming_data.get('series_info', ''))
            main_cat = incoming_data.get('main_cat', '')
            download_link = incoming_data.get('download_link', '')
            
            metadata = load_database()
            normalized_hash = normalize_info_hash(hash_val)
            previous_entry = metadata.get(normalized_hash)
            metadata[normalized_hash] = {
                "mid": id, "author": author, "title": title,
                "added_on": datetime.now().isoformat(),
                "status": "pending", "retry_count": 0,
                "narrator": narrator,
                "series_info": series_info,
                "category": get_category_name(main_cat),
                "main_cat": main_cat,
                "catname": catname,
                "filetype": filetype,
                "year": year,
                "poster_type": poster_type,
                "download_link": download_link,
                "custom_relative_path": custom_relative_path,
                "custom_destination_path": custom_destination_path,
            }
            for attribution_key in ("added_by", "approved_by"):
                if incoming_data.get(attribution_key):
                    metadata[normalized_hash][attribution_key] = incoming_data[attribution_key]
            metadata[normalized_hash].update(organize_record(previous_entry))
            save_database(metadata)
            app.logger.info(f"Saved metadata for torrent hash: {normalized_hash}")
    
    result = await torrent_client.add_torrent(torrent_url, category, **client_add_kwargs)
    
    if result['status'] == 'success':
        resolved_hash = normalize_info_hash(result.get('hash') or hash_val or '')
        # Start progress monitoring regardless of auto-organize setting.
        if resolved_hash:
            monitoring_state[normalize_info_hash(resolved_hash)] = {
                "added_at": time.time(),
                "book": kindle_book_info({"author": author, "title": title, "main_cat": incoming_data.get('main_cat', ''),
                                          "added_by": incoming_data.get("added_by", "")}),
            }
            start_monitoring_loop()
            app.logger.info(f"Registered {resolved_hash} for active monitoring.")

        response_data = {
            'message': result['message'],
            'personal_freeleech_applied': should_use_personal_freeleech,
        }
        if resolved_hash:
            response_data['hash'] = resolved_hash
        if auto_organize_warning: response_data['warning'] = auto_organize_warning
        return response_data, 200
    else:
        return {'error': result.get('message', 'Unknown error')}, 400


@app.route('/client/add', methods=['POST'])
async def client_add_torrent():
    """
    Handles the addition of a new torrent to the torrent client, with support for buffer checks, custom download paths, and auto-organization.
    Thin wrapper around ``add_torrent_to_client``; see it for the workflow.
    Args:
        None (expects JSON data in the request body with keys such as 'torrent_url', 'author', 'title', 'id', 'category', 'size', 'series_info', 'main_cat', 'download_link', and optionally 'custom_relative_path').
    Returns:
        Flask Response: JSON response indicating success, error, or insufficient buffer, with appropriate HTTP status codes.
    """
    incoming_data = await request.get_json(silent=True) or {}
    account = accounts.current_account()
    if not (has_capability(account, CAP_DOWNLOAD) or has_capability(account, CAP_REQUEST)):
        return jsonify({"error": "Sign in to MouseSearch to do that."}), 403
    if has_capability(account, CAP_ADMIN):
        # The download is the administrator's own (their history, notifications and Kindle).
        incoming_data.pop("approved_by", None)
        if accounts.is_signed_in(account) and not account.get("implicit"):
            incoming_data["added_by"] = account["username"]
        else:
            incoming_data.pop("added_by", None)
        payload, status_code = await add_torrent_to_client(incoming_data)
    else:
        payload, status_code = await add_torrent_for_member(incoming_data, account)
    return jsonify(payload), status_code

@app.route('/client/resolve_mid', methods=['POST'])
async def client_resolve_mid():
    """Resolve a MID (MyAnonamouse ID) to a torrent hash by querying the client."""
    if not torrent_client:
        return jsonify({'error': 'Client not initialized'}), 500
    
    data = await request.get_json()
    mid = data.get('mid')
    
    if not mid:
        return jsonify({'error': 'MID required'}), 400
    
    try:
        # Fetch all torrents with metadata from the client
        all_torrents = await torrent_client.get_torrents_with_metadata()
        
        # Search for the MID in torrent comments
        for torrent in all_torrents:
            comment = torrent.get('comment', '')
            if comment:
                mid_match = re.search(r'MID=(\d+)', comment)
                if mid_match and mid_match.group(1) == str(mid):
                    torrent_hash = torrent.get('hash', '')
                    if torrent_hash:
                        app.logger.debug(f"Resolved MID {mid} to hash {torrent_hash}")
                        return jsonify({'hash': torrent_hash, 'mid': mid})
        
        # Fallback: search local metadata DB for MID->hash mapping (hash-first add flow)
        metadata = load_database()
        for hash_key, entry in metadata.items():
            if str(entry.get('mid', '')) == str(mid):
                return jsonify({'hash': str(hash_key).strip().lower(), 'mid': str(mid)})

        # MID not found in client nor local DB
        return jsonify({'error': 'MID not found in client'}), 404
        
    except Exception as e:
        app.logger.error(f"Error resolving MID {mid}: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/client/info/<hash_val>', methods=['GET'])
async def client_torrent_info(hash_val):
    if hash_val in torrent_status_cache:
        entry = torrent_status_cache[hash_val]
        if time.time() - entry['timestamp'] < CACHE_TTL:
            return jsonify(entry['data'])

    if not torrent_client: return jsonify({'error': 'Client not initialized'}), 500
    
    # Optimistic fetch, fallback to login
    try:
        info = await torrent_client.get_torrent_info(hash_val)
    except:
        await torrent_client.login()
        info = await torrent_client.get_torrent_info(hash_val)

    if info:
        torrent_status_cache[hash_val] = {"data": info, "timestamp": time.time()}
        return jsonify(info)
    return jsonify({'error': 'Not found'}), 404

@app.route('/client/info/batch', methods=['POST'])
async def client_torrent_info_batch():
    data = await request.get_json()
    hash_list = data.get('hashes', [])
    if not hash_list: return jsonify({'torrents': []})
    
    cached_response = {}
    hashes_to_fetch = []
    current_time = time.time()
    
    for h in hash_list:
        if h in torrent_status_cache and (current_time - torrent_status_cache[h]['timestamp'] < CACHE_TTL):
            cached_response[h] = torrent_status_cache[h]['data']
        else:
            hashes_to_fetch.append(h)
    
    if not hashes_to_fetch:
        return jsonify({'torrents': cached_response})

    if not torrent_client: return jsonify({'error': 'Client not initialized'}), 500
    
    try:
        fetched_results = {}
        if hasattr(torrent_client, 'get_torrent_info_batch'):
            result = await torrent_client.get_torrent_info_batch(hashes_to_fetch)
            fetched_results = result.get('torrents', {})
        else:
            for hash_val in hashes_to_fetch:
                info = await torrent_client.get_torrent_info(hash_val)
                if info: fetched_results[hash_val] = info
        
        for h, info in fetched_results.items():
            torrent_status_cache[h] = {"data": info, "timestamp": current_time}
            cached_response[h] = info
            
        return jsonify({'torrents': cached_response})
    except Exception as e:
        # Retry once with login
        try:
            await torrent_client.login()
            if hasattr(torrent_client, 'get_torrent_info_batch'):
                result = await torrent_client.get_torrent_info_batch(hashes_to_fetch)
                fetched_results = result.get('torrents', {})
            else:
                for hash_val in hashes_to_fetch:
                    info = await torrent_client.get_torrent_info(hash_val)
                    if info: fetched_results[hash_val] = info
            return jsonify({'torrents': fetched_results})
        except Exception as e2:
            return jsonify({'error': str(e2)}), 503
    
def auto_organize_tracking_enabled():
    """
    True when torrent metadata must be persisted for auto-organization.

    Metadata has to be written for BOTH auto-organize modes: the on-add path
    organizes as soon as the download finishes, while the scheduled safety net
    (check_for_unorganized_torrents) can only act on hashes that already have a
    'pending' record in the database. Gating the write on AUTO_ORGANIZE_ON_ADD
    alone left schedule-only users with an empty database and nothing to
    organize (issue #41).
    """
    return bool(
        app.config.get("AUTO_ORGANIZE_ON_ADD")
        or app.config.get("AUTO_ORGANIZE_ON_SCHEDULE")
    )


def load_database():
    if not os.path.exists(DATABASE_FILE): return {}
    try:
        with open(DATABASE_FILE, "r") as f: return json.load(f)
    except: return {}

def save_database(data):
    # Written to a temporary file and swapped in, so a read never sees half a file (load_database
    # would take that for an empty database, and the next save would drop every entry).
    temp_path = f"{DATABASE_FILE}.tmp"
    with open(temp_path, "w") as f:
        json.dump(data, f, indent=4)
    os.replace(temp_path, DATABASE_FILE)

def sanitize_filename(name: str) -> str:
    sanitized = re.sub(r'[<>:"/\\|?*]', '', name)
    return sanitized.strip('. ') if sanitized else "Untitled"

def get_category_name(category_num):
    """Convert MAM category number to text name."""
    category_map = {
        13: "audiobooks",
        14: "ebooks",
        15: "musicology",
        16: "radio"
    }
    try:
        return category_map.get(int(category_num), "unknown")
    except (ValueError, TypeError):
        return "unknown"

def parse_series_info(series_info_str):
    """Parse series_info from JSON string to object. Returns {} if empty or invalid."""
    if not series_info_str:
        return {}
    try:
        return json.loads(series_info_str)
    except (json.JSONDecodeError, TypeError):
        return {}


MAIN_CAT_DISPLAY_NAMES = {
    13: "Audiobooks",
    14: "Ebooks",
    15: "Musicology",
    16: "Radio",
}


def split_catname(catname, main_cat=""):
    """
    Split a MAM catname into its (category, genre) parts.

    MAM reports catname as "Audiobooks - Science Fiction". A few categories
    (e.g. "Music Book MP3") have no separator at all, in which case the whole
    string is treated as the genre and the category is derived from main_cat.
    """
    text = str(catname or "").strip()
    category, separator, genre = text.partition(" - ")
    if not separator:
        category, genre = "", text
    category, genre = category.strip(), genre.strip()
    if not category:
        try:
            category = MAIN_CAT_DISPLAY_NAMES.get(int(main_cat), "")
        except (ValueError, TypeError):
            category = ""
    return category, genre


def normalize_series_number(series_number):
    """Trim redundant decimals from a series position. Mirrors normalizeSeriesNumber() in main.js."""
    text = str(series_number if series_number is not None else "").strip()
    if not text:
        return ""
    try:
        parsed = float(text)
    except (TypeError, ValueError):
        return text
    if parsed < 0:
        return ""
    return str(int(parsed)) if parsed.is_integer() else re.sub(r"\.?0+$", "", text)


def format_filetype_token(filetype):
    """Normalize a MAM filetype ("epub mobi") into a path token ("EPUB MOBI")."""
    parts = [p for p in re.split(r"[\s,]+", str(filetype or "")) if p]
    return " ".join(p.upper() for p in parts)


def normalize_release_year(value):
    """Return a plausible four-digit year from a year/date value, or "". Mirrors normalizeReleaseYear() in main.js."""
    match = re.match(r"\s*(\d{4})", str(value if value is not None else ""))
    if not match:
        return ""
    year = int(match.group(1))
    return str(year) if 1000 <= year <= 2999 else ""


# Words that end a name rather than start a surname ("Kurt Vonnegut Jr.").
_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md"}
# Surname particles kept with the last name ("Ursula K. Le Guin" -> "Le Guin").
_NAME_PARTICLES = {"van", "von", "de", "der", "den", "del", "della", "des", "di", "da", "du", "la", "le", "ter", "ten", "dos", "das", "st", "st."}


def _name_key(word):
    return word.lower().rstrip(".,")


def split_author_names(author):
    """
    Split a joined author string ("Frank Herbert, Kevin J. Anderson") into names.

    Authors are stored joined with ", ", so a bare suffix after a comma
    ("Kurt Vonnegut, Jr.") is reattached to the name before it.
    Mirrors splitAuthorNames() in main.js.
    """
    names = []
    for part in re.split(r"\s*(?:,|;|\s&\s)\s*", str(author or "")):
        part = " ".join(part.split())
        if not part:
            continue
        if names and _name_key(part) in _NAME_SUFFIXES:
            names[-1] = f"{names[-1]} {part}"
        else:
            names.append(part)
    return names


def invert_author_name(name):
    """
    Turn "First Last" into "Last, First", keeping particles with the surname and
    suffixes at the end: "Kurt Vonnegut Jr." -> "Vonnegut, Kurt, Jr.".
    Single-word names are returned unchanged. Mirrors invertAuthorName() in main.js.
    """
    words = [word for word in (w.strip(",") for w in str(name or "").split()) if word]
    suffixes = []
    while len(words) > 1 and _name_key(words[-1]) in _NAME_SUFFIXES:
        suffixes.insert(0, words.pop())
    if len(words) < 2:
        return " ".join(words + suffixes)

    surname_start = len(words) - 1
    while surname_start > 1 and _name_key(words[surname_start - 1]) in _NAME_PARTICLES:
        surname_start -= 1

    given = " ".join(words[:surname_start])
    inverted = f"{' '.join(words[surname_start:])}, {given}"
    return ", ".join([inverted] + suffixes)


def author_token_values(author):
    """
    Raw (unsanitized) values for the author tokens of a joined author string.
    Mirrors authorTokenValues() in main.js.
    """
    names = split_author_names(author)
    return {
        "{Author}": str(author or "").strip(),
        "{AuthorLastFirst}": " & ".join(invert_author_name(name) for name in names),
        "{FirstAuthor}": names[0] if names else "",
        "{FirstAuthorLastFirst}": invert_author_name(names[0]) if names else "",
    }


# Longest names first so "SeriesNumber" is never read as "Series" + "Number".
RELATIVE_PATH_TOKEN_NAMES = (
    "FirstAuthorLastFirst", "AuthorLastFirst", "SeriesNumber", "FirstAuthor",
    "Category", "Author", "Narrator", "Series", "Format", "Genre", "Title", "Year",
)
_REL_PATH_GROUP_RE = re.compile(r"\{([^{}]*)\}")
_REL_PATH_TOKEN_NAME_RE = re.compile(
    r"(?<![A-Za-z])(" + "|".join(RELATIVE_PATH_TOKEN_NAMES) + r")(?![A-Za-z])"
)


# A per-download path of "." means no subfolder; it's how the Confirm Download dialog sends a
# blank template, since a blank per-download path means "use the configured template".
NO_SUBFOLDER_TEMPLATE = "."


def build_relative_path_from_template(template, values):
    """
    Render a relative path template ("{Author}/{Genre}/{Title}") from token values.
    A blank template means no subfolder; callers handle that before rendering.

    Values are expected to be pre-sanitized. A brace group may wrap literal text
    around a token name ("{ - Series}", "{ (Year)}"); the whole group renders only
    when that token has a value. SeriesNumber supports :02 through :010 padding
    of its integer part. Tokens that resolve to an empty string collapse
    away, so an unmatched {Series} does not leave an empty directory level behind.
    Mirrors buildRelativePathFromTemplate() in main.js.
    """
    text = str(template or "").replace("\\", "/")

    def render_group(match):
        content = match.group(1)
        token_match = _REL_PATH_TOKEN_NAME_RE.search(content)
        token = "{" + token_match.group(1) + "}" if token_match else None
        if token is None or token not in values:
            return match.group(0)
        value = str(values.get(token) or "")
        if not value:
            return ""
        suffix = content[token_match.end():]
        # Optional zero-padding applies only to the integer part of series numbers.
        # Bound the width so a mistyped template cannot allocate a huge filename.
        padding = re.match(r":0(10|[1-9])(?![0-9])", suffix) if token == "{SeriesNumber}" else None
        if padding:
            suffix = suffix[padding.end():]
            if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
                integer, dot, fraction = value.partition(".")
                value = integer.zfill(int(padding.group(1))) + dot + fraction
        return content[:token_match.start()] + value + suffix

    output = _REL_PATH_GROUP_RE.sub(render_group, text)
    segments = (segment.strip() for segment in output.split("/"))
    return "/".join(segment for segment in segments if segment)


def relative_path_tokens_from_metadata(torrent_meta):
    """Build the template token map for a stored torrent metadata record."""
    category, genre = split_catname(
        torrent_meta.get("catname"),
        torrent_meta.get("main_cat", ""),
    )

    # series_info is normally {"<id>": [name, number]}, but older records written by
    # the search-snatched path stored a plain display string instead.
    raw_series = torrent_meta.get("series_info")
    if isinstance(raw_series, str):
        raw_series = parse_series_info(raw_series)
    if not isinstance(raw_series, dict):
        raw_series = {}

    series_name, series_number = "", ""
    series_entries = list(raw_series.values())
    if series_entries and isinstance(series_entries[0], (list, tuple)) and series_entries[0]:
        first = series_entries[0]
        series_name = html.unescape(str(first[0] or "")).strip()
        series_number = normalize_series_number(first[1]) if len(first) > 1 else ""

    def clean(value):
        text = str(value or "").strip()
        return sanitize_filename(text) if text else ""

    author_values = author_token_values(torrent_meta.get("author"))
    return {
        **{token: clean(value) for token, value in author_values.items()},
        "{Narrator}": clean(parse_mam_metadata(torrent_meta.get("narrator", ""))),
        "{Series}": clean(series_name),
        "{SeriesNumber}": clean(series_number),
        "{Title}": clean(torrent_meta.get("title")),
        "{Genre}": clean(genre),
        "{Format}": clean(format_filetype_token(torrent_meta.get("filetype"))),
        "{Category}": clean(category),
        "{Year}": normalize_release_year(torrent_meta.get("year")),
    }

# --- ACCOUNTS: per-user views, verified downloads and book requests ---
# Config keys that hold credentials. Pages rendered for non-administrators get
# blanks instead, since they never see the settings panel that needs them.
SECRET_CONFIG_KEYS = (
    "QUART_SECRET_KEY", "MAM_ID", "MAM_PROXY_URL", "TORRENT_CLIENT_URL", "TORRENT_CLIENT_USERNAME",
    "TORRENT_CLIENT_PASSWORD", "HARDCOVER_API_TOKEN", "KINDLE_EMAIL", "KINDLE_FROM_EMAIL",
    "KINDLE_SMTP_HOST", "KINDLE_SMTP_USERNAME", "KINDLE_SMTP_PASSWORD", "AUTH_WEBHOOK_TOKEN",
)
# Display preferences that non-administrators keep per account. Administrators
# (and everyone while sign-in is off) still change the shared defaults.
# Display choices each signed-in person keeps for themselves. The values in
# app.config are the shared default for anyone who hasn't chosen (new users,
# guests, and everyone while sign-in is off).
USER_PREF_KEYS = ("RESULTS_DISPLAY_FIELDS", "RESULTS_SORT_MODE", "SEARCH_FILTER_DEFAULTS", "HAPTICS_ENABLED",
                  "MAX_SEARCH_RESULTS")
# Results per page offered in the Customize menu; MAX_SEARCH_RESULTS is the default.
RESULTS_PER_PAGE_CHOICES = (25, 50, 100, 200)
RESULTS_PER_PAGE_MAX = 1000
RESULTS_MAX_PAGE = 10000


def results_per_page(value) -> int:
    """A sane page size, falling back to the configured MAX_SEARCH_RESULTS."""
    try:
        size = int(value)
    except (TypeError, ValueError):
        size = 0
    if 1 <= size <= RESULTS_PER_PAGE_MAX:
        return size
    try:
        configured = int(app.config.get("MAX_SEARCH_RESULTS") or 0)
    except (TypeError, ValueError):
        configured = 0
    return configured if 1 <= configured <= RESULTS_PER_PAGE_MAX else FALLBACK_CONFIG["MAX_SEARCH_RESULTS"]


def results_page_number(value) -> int:
    try:
        return min(max(int(value), 1), RESULTS_MAX_PAGE)
    except (TypeError, ValueError):
        return 1


def results_pager(page: int, per_page: int, found: int | None, shown: int) -> dict:
    """What the results pager shows: which results these are, and the pages around this one."""
    first = (page - 1) * per_page + 1 if shown else 0
    total_pages = max(1, math.ceil(found / per_page)) if found else page + (1 if shown >= per_page else 0)
    total_pages = min(total_pages, RESULTS_MAX_PAGE)
    window = sorted({1, total_pages, *range(max(1, page - 2), min(total_pages, page + 2) + 1)})
    pages, previous = [], 0
    for number in window:
        if number - previous > 1:
            pages.append(None)  # a gap, shown as an ellipsis
        pages.append(number)
        previous = number
    return {
        "page": page, "per_page": per_page, "found": found, "first": first,
        "last": first + shown - 1 if shown else 0, "total_pages": total_pages, "pages": pages,
        "has_previous": page > 1, "has_next": page < total_pages,
    }
# SSE events about the shared MAM account's balance; only administrators get them.
ADMIN_ONLY_SSE_EVENTS = {"mam-stats", "vip_purchase", "upload_purchase"}
# The only events guests (visitors who aren't signed in) receive.
GUEST_SSE_EVENTS = {"hardcover-enrichment"}
GUEST_STATUS_SSE_EVENTS = {"torrent-progress", "client-status"}
MAM_COOKIE_HOST_SUFFIXES = ("myanonamouse.net",)
# MAM results MouseSearch fetched itself, so downloads by non-administrators can
# use a server-built link and server-read freeleech flags, never the browser's.
TRUSTED_RESULT_CACHE_TTL_SECONDS = 2 * 60 * 60
TRUSTED_RESULT_CACHE_MAX_ENTRIES = 5000
trusted_search_results: "collections.OrderedDict[str, dict]" = collections.OrderedDict()
sse_viewers: dict = {}


def initialize_accounts():
    """Create the first administrator from env vars and keep the webhook token ready."""
    accounts.bootstrap_admin_from_env(
        os.getenv("AUTH_ADMIN_USERNAME"), os.getenv("AUTH_ADMIN_PASSWORD"), app.logger
    )
    if not accounts.auth_enabled():
        return
    if not str(app.config.get("AUTH_WEBHOOK_TOKEN") or "").strip():
        config_to_update = app.config.copy()
        accounts.ensure_webhook_token(config_to_update)
        save_config(config_to_update)
        app.config["AUTH_WEBHOOK_TOKEN"] = config_to_update["AUTH_WEBHOOK_TOKEN"]
    if account_store.count_users() == 0:
        app.logger.warning(
            "[AUTH] Sign-in is on but there are no accounts yet. Open MouseSearch to create the "
            "first administrator, or set AUTH_ADMIN_USERNAME and AUTH_ADMIN_PASSWORD."
        )


async def save_account_settings(changes: dict) -> None:
    config_to_update = app.config.copy()
    config_to_update.update(changes)
    save_config(config_to_update)
    app.config.update(changes)


def _personal_account() -> dict | None:
    """Whoever is using MouseSearch, if their display choices are their own.

    Everyone signed in (administrators too) and guests; ``None`` while sign-in
    is off, when choices change the shared default.
    """
    account = accounts.current_account_or_none()
    if account is None or account.get("implicit"):
        return None
    return account


def display_pref(key: str):
    account = _personal_account()
    prefs = (account or {}).get("prefs") or {}
    if key in prefs:
        return prefs[key]
    return app.config.get(key, FALLBACK_CONFIG[key])


def save_display_pref(key: str, value) -> bool:
    """Save ``value`` for whoever is signed in; ``False`` means save the shared default."""
    account = _personal_account()
    if account is None:
        return False
    if account.get("guest"):
        return True  # guests' choices last for the page; never the shared default
    account_store.update_prefs(account["id"], {key: value})
    account.setdefault("prefs", {})[key] = value
    return True


def template_config() -> dict:
    """``app.config`` for page templates, without secrets for non-administrators."""
    config = dict(app.config)
    for key in accounts.CONFIG_DEFAULTS:
        config.pop(key, None)  # the accounts context processor supplies the parsed values
    if not accounts.is_admin():
        for key in SECRET_CONFIG_KEYS:
            config[key] = ""
    for key in USER_PREF_KEYS:
        config[key] = display_pref(key)
    # People add this sender to their Amazon approved list to use their own Kindle.
    config["KINDLE_SENDER"] = (
        str(app.config.get("KINDLE_FROM_EMAIL") or app.config.get("KINDLE_SMTP_USERNAME") or "").strip()
        if app.config.get("KINDLE_ENABLED") and accounts.is_signed_in() else ""
    )
    return config


def is_mam_host(url: str | None) -> bool:
    try:
        host = (urlparse(str(url or "")).hostname or "").lower()
        api_host = (urlparse(str(app.config.get("MAM_API_URL") or "")).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return host == api_host or any(host == suffix or host.endswith(f".{suffix}") for suffix in MAM_COOKIE_HOST_SUFFIXES)


def thumbnail_url_allowed_for_member(url: str | None) -> bool:
    """Non-administrators may only proxy images from public hosts, not the LAN."""
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in ("http", "https") or not host:
        return False
    if host == "localhost" or "." not in host or host.endswith((".local", ".lan", ".internal", ".home", ".localdomain")):
        return False
    try:
        return ipaddress.ip_address(host).is_global
    except ValueError:
        return True


def trusted_torrent_snapshot(item: dict, *, vip_active: bool) -> dict:
    """The fields a download or request needs, taken from a MAM result MouseSearch fetched."""
    flags = {key: item.get(key) for key in ("free", "personal_freeleech", "fl_vip")}
    watch_runner.annotate_cost(flags, vip_active=vip_active)
    return {
        "id": str(item.get("id") or "").strip(),
        "title": html.unescape(str(item.get("title") or "")),
        "author": parse_mam_metadata(item.get("author_info", "")),
        "narrator": parse_mam_metadata(item.get("narrator_info", "")),
        "size": str(item.get("size") or ""),
        "main_cat": str(item.get("main_cat") or ""),
        "catname": str(item.get("catname") or ""),
        "category": str(item.get("category") or ""),
        "browseflags": item.get("browseflags"),
        "filetype": str(item.get("filetype") or item.get("filetypes") or ""),
        "series_info": item.get("series_info") or "",
        "free": flags.get("free") or 0,
        "personal_freeleech": flags.get("personal_freeleech") or 0,
        "fl_vip": flags.get("fl_vip") or 0,
        "vip_freeleech": flags["vip_freeleech"],
        "is_free": bool(flags["is_free"]),
        "download_link": str(item.get("download_link") or ""),
        "seeders": item.get("seeders"),
    }


def viewer_can_download_directly(account: dict | None, torrent_id) -> bool:
    """Whether ``account`` may send this (recently searched) torrent straight to the client."""
    if account is None:
        return False
    if has_capability(account, CAP_ADMIN):
        return True
    cached = trusted_search_results.get(str(torrent_id or "").strip())
    if not cached:
        return False
    return direct_download_decision(account, is_free=cached["torrent"]["is_free"])[0]


def withhold_download_links(results: list[dict], account: dict | None) -> None:
    """Remove MAM download links the viewer may not use directly.

    A MAM ``dl`` link downloads the .torrent without signing in to MAM, so a
    user who has to request a book must not receive it in the page.
    """
    for item in results:
        item["has_download"] = bool(item.get("download_link"))
        item["can_download"] = item["has_download"] and viewer_can_download_directly(account, item.get("id"))
        if not item["can_download"]:
            item["download_link"] = ""
            item.pop("dl", None)


def remember_search_result(item: dict, *, vip_active: bool) -> None:
    snapshot = trusted_torrent_snapshot(item, vip_active=vip_active)
    if not snapshot["id"].isdigit() or not snapshot["download_link"]:
        return
    trusted_search_results[snapshot["id"]] = {"at": time.monotonic(), "torrent": snapshot}
    trusted_search_results.move_to_end(snapshot["id"])
    while len(trusted_search_results) > TRUSTED_RESULT_CACHE_MAX_ENTRIES:
        trusted_search_results.popitem(last=False)


# --- MAM account health (admin): the snatch summary, clients and wedge/gift history ---
MAM_HEALTH_TTL_SECONDS = 300
MAM_HEALTH_MIN_REFRESH_SECONDS = 60
_mam_health_cache: dict = {"at": 0.0, "data": None}
_mam_health_lock = asyncio.Lock()

# (key in snatch_summary, label, tone when there are any): "danger" ones risk a hit & run.
MAM_SNATCH_GROUPS = (
    ("sSat", "Seeding, satisfied", ""),
    ("seedUnsat", "Seeding, not yet satisfied", ""),
    ("leeching", "Downloading", ""),
    ("inactSat", "Not seeding, satisfied", ""),
    ("inactUnsat", "Not seeding, not yet satisfied", "danger"),
    ("seedHnr", "Hit & run, seeding again", "warning"),
    ("inactHnr", "Hit & run, not seeding", "danger"),
    ("upAct", "Your uploads, seeding", ""),
    ("upInact", "Your uploads, not seeding", "warning"),
)
MAM_BONUS_TYPES = ("wedgePF", "wedgeGFL", "giftWedge", "giftPoints", "torrentThanks", "millionaires")


def _count(entry) -> int:
    try:
        return int((entry or {}).get("count") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def _float(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _size(entry) -> int:
    try:
        return int((entry or {}).get("size") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def _iso_from_epoch(value) -> str | None:
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def summarize_mam_health(load: dict, history: list | None) -> dict:
    """What the account-health panel shows, from jsonLoad.php (snatch_summary, clientStats) and bonus history."""
    summary = load.get("snatch_summary") or {}
    groups = []
    for key, label, tone in MAM_SNATCH_GROUPS:
        entry = summary.get(key) or {}
        count = _count(entry)
        groups.append({"key": key, "label": label, "count": count, "size_bytes": _size(entry),
                       "tone": tone if count else ""})
    unsat = summary.get("unsat") or {}
    unsat_count, unsat_limit = _count(unsat), _count({"count": unsat.get("limit")})
    alerts = []
    for key, label, tone in MAM_SNATCH_GROUPS:
        count = _count(summary.get(key))
        if count and tone == "danger":
            alerts.append({"key": f"group:{key}", "tone": "danger",
                           "text": f"{label}: {count}. Each download needs 72 hours of seeding within 30 days, or MyAnonaMouse counts it as a hit & run."})
    if unsat_limit and unsat_count >= 0.8 * unsat_limit:
        alerts.append({"key": "unsat_near_limit", "tone": "warning", "text": f"{unsat_count} of your {unsat_limit} unsatisfied torrents are in use. "
                                                  "Trying to download past the limit blocks downloading for up to 24 hours."})
    tracker_errors = _count(summary.get("ite"))
    if tracker_errors:
        # Dismissible: an administrator may have dealt with them, and MAM keeps counting them for a while.
        alerts.append({"key": "tracker_errors", "tone": "warning", "dismissible": True,
                       "text": f"{tracker_errors} important tracker error(s). Check your client."})
    connectable = str(summary.get("connectable") or "").lower()
    if connectable and connectable != "yes":
        alerts.append({"key": "not_connectable", "tone": "warning", "text": "MyAnonaMouse can't connect to your torrent client."})
    floor_budget = mam_download_budget_bytes(load, MAM_MIN_RATIO)
    vip_budget = mam_download_budget_bytes(load, MAM_VIP_RATIO)
    if floor_budget == 0:
        alerts.append({"key": "below_min_ratio", "tone": "danger",
                       "text": f"Your ratio is at or below {MAM_MIN_RATIO:.1f}, MyAnonaMouse's minimum. "
                               "Only download freeleech until it recovers."})
    elif vip_budget == 0:
        alerts.append({"key": "below_vip_ratio", "tone": "warning",
                       "text": f"Your ratio is at or below {MAM_VIP_RATIO:.1f}, which VIP needs. "
                               "Downloads that aren't freeleech lower it further."})
    clients = []
    for client in load.get("clientStats") or []:
        if not isinstance(client, dict):
            continue
        clients.append({
            "agent": str(client.get("agent") or ""),
            "ip": str(client.get("ip") or ""),
            "port": client.get("port"),
            "connectable": str(client.get("connectable") or ""),
            "torrents": _count(client),
            "started_at": _iso_from_epoch(client.get("startTime")),
            "checked_at": _iso_from_epoch(client.get("lastcheck")),
        })
        if str(client.get("connectable") or "").lower() not in ("", "yes"):
            alerts.append({"key": f"client_not_connectable:{client.get('ip')}:{client.get('port')}", "tone": "warning",
                           "text": f"{client.get('agent') or 'A client'} isn't connectable."})

    events = [item for item in (history or []) if isinstance(item, dict)]
    wedge_ids = [str(item.get("tid")) for item in events if item.get("tid") and str(item.get("type", "")).startswith("wedge")]
    try:
        ours = account_store.wedge_downloads_for(wedge_ids)
    except Exception:
        ours = {}
    bonus = []
    for item in sorted(events, key=lambda i: float(i.get("timestamp") or 0), reverse=True):
        tid = str(item.get("tid") or "")
        mine = ours.get(tid)
        bonus.append({
            "at": _iso_from_epoch(item.get("timestamp")),
            "type": str(item.get("type") or ""),
            "amount": item.get("amount"),
            "torrent_id": tid,
            "title": html.unescape(str(item.get("title") or "")) if item.get("title") is not None else "",
            "other_name": str(item.get("other_name") or ""),
            # A wedge MouseSearch spent, and who that download was for.
            "via_mousesearch": bool(mine),
            "for_user": (mine or {}).get("username") or "",
        })
    return {
        "summary_at": _iso_from_epoch(summary.get("created")),
        "groups": groups,
        "unsat": {"count": unsat_count, "limit": unsat_limit, "size_bytes": _size(unsat)},
        "alerts": alerts,
        "connectable": connectable,
        "tracker_errors": tracker_errors,
        "tracker_errors_latest": _float((summary.get("ite") or {}).get("latest")),
        "duplicates": _count(summary.get("duplicates")),
        "reseed_requests": _count(summary.get("reseed")),
        "recently_deleted": _count({"count": summary.get("recently_deleted")}),
        "clients": clients,
        "wedges": load.get("wedges"),
        "download_budget_bytes": floor_budget,
        "vip_budget_bytes": vip_budget,
        "bonus": bonus,
        "bonus_available": history is not None,
    }


async def fetch_mam_account_health(*, force: bool = False) -> dict:
    now = time.time()
    cached = _mam_health_cache["data"]
    age = now - _mam_health_cache["at"]
    if cached and (age < MAM_HEALTH_TTL_SECONDS and not force or age < MAM_HEALTH_MIN_REFRESH_SECONDS):
        return cached
    async with _mam_health_lock:
        if _mam_health_cache["data"] is not cached:  # someone else just refreshed it
            return _mam_health_cache["data"]
        if not await ensure_mam_session_cookie():
            raise RuntimeError("MAM session ID is not configured.")
        base = app.config["MAM_API_URL"]
        response = await request_mam("GET", f"{base}/jsonLoad.php", params={"snatch_summary": "", "clientStats": ""},
                                     cookies=mam_session_cookies, timeout=15)
        response.raise_for_status()
        load = response.json() or {}
        history = None
        try:
            history_response = await request_mam(
                "GET", f"{base}/json/userBonusHistory.php",
                params=[("type[]", kind) for kind in MAM_BONUS_TYPES], cookies=mam_session_cookies, timeout=15)
            history_response.raise_for_status()
            payload = history_response.json()
            history = payload if isinstance(payload, list) else []
        except Exception as exc:
            app.logger.warning(f"[MAM-HEALTH] Couldn't load bonus history: {exc}")
        load = load if isinstance(load, dict) else {}
        data = summarize_mam_health(load, history)
        rows = await fetch_mam_unsatisfied(base, load)
        account_seeding.set_unsatisfied(rows)
        if rows is not None:
            # The per-torrent list says which ones and why, so the bare count isn't repeated.
            data["alerts"] = [alert for alert in data["alerts"] if alert.get("key") != "group:inactUnsat"]
        data["checked_at"] = datetime.now(timezone.utc).isoformat()
        _mam_health_cache.update(at=time.time(), data=data)
        return data


MAM_UNSAT_MAX_PAGES = 5


async def fetch_mam_unsatisfied(base: str, load: dict) -> list[dict] | None:
    """MAM's list of the account's unsatisfied torrents, with its seeding time for each; ``None`` if it can't be read.

    ``iteration`` pages through long lists: pages are only asked for while the list is
    shorter than MAM's unsatisfied count.
    """
    uid = load.get("uid")
    if not uid:
        return None
    expected = _count((load.get("snatch_summary") or {}).get("unsat"))
    rows: list[dict] = []
    seen: set[str] = set()
    try:
        for iteration in range(MAM_UNSAT_MAX_PAGES):
            response = await request_mam("GET", f"{base}/json/loadUserDetailsTorrents.php",
                                         params={"uid": uid, "iteration": iteration, "type": "unsat"},
                                         cookies=mam_session_cookies, timeout=15)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict) or not isinstance(payload.get("rows", []), list):
                return None if iteration == 0 else rows
            page = [row for row in (payload.get("rows") or []) if isinstance(row, dict) and str(row.get("id")) not in seen]
            rows.extend(page)
            seen.update(str(row.get("id")) for row in page)
            if not page or len(rows) >= expected:
                break
    except Exception as exc:
        app.logger.warning(f"[MAM-HEALTH] Couldn't load the unsatisfied torrents: {exc}")
        return None
    return rows


# --------------------------------------------------------------------------- download checks
# Unsatisfied slots and ratio room, for the Confirm Download dialog and for refusing a
# download past MyAnonaMouse's unsatisfied limit (which blocks downloading for up to 24 hours).
MAM_DOWNLOAD_CHECK_TTL_SECONDS = 60
MAM_UNSAT_WARN_SLOTS = 10  # the dialog mentions unsatisfied slots once this few are left
_mam_download_check_cache: dict[str, Any] = {"at": 0.0, "data": None}
_mam_download_check_lock = asyncio.Lock()


def summarize_download_check(load: dict) -> dict:
    unsat = (load.get("snatch_summary") or {}).get("unsat") or {}
    count, limit = _count(unsat), _count({"count": unsat.get("limit")})
    try:
        wedges = int(load.get("wedges") or 0)
    except (TypeError, ValueError):
        wedges = 0
    return {
        "unsat": {"count": count, "limit": limit, "free": max(0, limit - count)} if limit else None,
        "download_budget_bytes": mam_download_budget_bytes(load, MAM_MIN_RATIO),
        "vip_budget_bytes": mam_download_budget_bytes(load, MAM_VIP_RATIO),
        "min_ratio": MAM_MIN_RATIO,
        "vip_ratio": MAM_VIP_RATIO,
        "wedges": wedges,
        "unsat_warn_slots": MAM_UNSAT_WARN_SLOTS,
    }


async def fetch_mam_download_check(*, max_age: float = MAM_DOWNLOAD_CHECK_TTL_SECONDS) -> dict | None:
    """Unsatisfied slots, ratio budgets and wedges from jsonLoad.php, cached briefly; ``None`` if MAM can't say."""
    cached = _mam_download_check_cache["data"]
    if cached and time.time() - _mam_download_check_cache["at"] < max_age:
        return cached
    async with _mam_download_check_lock:
        if _mam_download_check_cache["data"] is not cached:
            return _mam_download_check_cache["data"]
        try:
            if not await ensure_mam_session_cookie():
                return None
            response = await request_mam("GET", f"{app.config['MAM_API_URL']}/jsonLoad.php",
                                         params={"snatch_summary": ""}, cookies=mam_session_cookies, timeout=10)
            response.raise_for_status()
            load = response.json() or {}
        except Exception as exc:
            app.logger.warning(f"[DOWNLOAD-CHECK] Couldn't read the MyAnonaMouse account: {exc}")
            return None
        data = summarize_download_check(load if isinstance(load, dict) else {})
        _mam_download_check_cache.update(at=time.time(), data=data)
        return data


def note_download_added(size_bytes: int, *, free: bool) -> None:
    """Keep the cached check honest until MAM is asked again: one more unsatisfied torrent, less ratio room."""
    data = _mam_download_check_cache["data"]
    if not data:
        return
    if data.get("unsat"):
        data["unsat"]["count"] += 1
        data["unsat"]["free"] = max(0, data["unsat"]["free"] - 1)
    if not free:
        for key in ("download_budget_bytes", "vip_budget_bytes"):
            if data.get(key) is not None:
                data[key] = max(0, data[key] - max(0, size_bytes))


async def unsat_limit_message() -> str:
    """Why a download must wait ("" when there's a free unsatisfied slot or MAM can't say)."""
    data = await fetch_mam_download_check()
    if (data or {}).get("unsat") and data["unsat"]["free"] <= 0:
        data = await fetch_mam_download_check(max_age=0)  # make sure before refusing
    unsat = (data or {}).get("unsat")
    if not unsat or unsat["free"] > 0:
        return ""
    return (f"MyAnonaMouse's unsatisfied limit is reached ({unsat['count']} of {unsat['limit']}). "
            "Trying to download past it blocks downloading for up to 24 hours, so MouseSearch didn't add this. "
            "Try again once some torrents have finished seeding.")


@app.route('/mam/download-check', methods=['GET'])
async def mam_download_check():
    """Administrators: what the Confirm Download dialog warns about (unsatisfied slots, ratio room, wedges)."""
    data = await fetch_mam_download_check(max_age=15)
    if data is None:
        return jsonify({"error": "Couldn't read your MyAnonaMouse account."}), 502
    return jsonify(data)


@app.route('/mam/account-health', methods=['GET'])
async def mam_account_health():
    """Administrators: snatch breakdown, hit & run risks, clients and wedge/gift history."""
    refresh = request.args.get("refresh") in ("1", "true")
    try:
        data = await fetch_mam_account_health(force=refresh)
    except Exception as exc:
        app.logger.warning(f"[MAM-HEALTH] {exc}")
        return jsonify({"error": f"Couldn't load your MyAnonaMouse account: {exc}"}), 502
    if refresh or account_seeding.needs_client_check():
        await check_seeding_job()  # the client is quick to ask; MAM's part stays rate-limited
    return jsonify(with_seeding_risks(data))


def tracker_errors_dismissed(data: dict) -> bool:
    """The tracker-error alert was dismissed and MAM hasn't recorded a newer error since
    (or, if MAM gives no time, there aren't more of them than then)."""
    saved = account_store.dismissed_health_alert("tracker_errors")
    if not saved:
        return False
    latest = data.get("tracker_errors_latest")
    if latest is not None and saved["latest"] is not None:
        return latest <= saved["latest"]
    return int(data.get("tracker_errors") or 0) <= saved["count"]


def shown_mam_alerts(data: dict) -> list[dict]:
    """The account-health alerts, less any an administrator dismissed that still stand as they were."""
    alerts = data.get("alerts") or []
    if any(alert.get("key") == "tracker_errors" for alert in alerts) and tracker_errors_dismissed(data):
        alerts = [alert for alert in alerts if alert.get("key") != "tracker_errors"]
    return alerts


@app.route('/api/mam-alerts/tracker_errors', methods=['DELETE'])
async def dismiss_tracker_errors_alert():
    """Administrators: stop warning about MAM's important tracker errors until a new one appears."""
    data = _mam_health_cache.get("data")
    if not data or not data.get("tracker_errors"):
        return jsonify({"error": "There are no tracker errors to dismiss."}), 409
    account_store.dismiss_health_alert("tracker_errors", data["tracker_errors"], data.get("tracker_errors_latest"))
    return jsonify({"ok": True})


@app.route('/api/seeding-risks/<torrent_hash>', methods=['DELETE'])
async def dismiss_seeding_risk(torrent_hash: str):
    """Administrators: stop warning that one unsatisfied torrent isn't seeding."""
    if not re.fullmatch(r"[0-9a-fA-F]{40}", torrent_hash or ""):
        return jsonify({"error": "That isn't a torrent hash."}), 400
    account_store.dismiss_seeding(torrent_hash)
    return jsonify({"ok": True})


def with_seeding_risks(data: dict) -> dict:
    """The health summary plus each unsatisfied torrent (MAM's seeding time, the client's status) and tracker problems."""
    return {**data,
            "unsatisfied": account_seeding.unsatisfied() if account_seeding.unsatisfied_loaded() else None,
            "client_checked_at": account_seeding.client_checked_at(),
            "seeding_risks": account_seeding.risks(), "tracker_messages": account_seeding.tracker_messages(),
            "deleted_torrents": account_seeding.deleted_torrents(),
            "recently_deleted_url": f"{app.config['MAM_API_URL'].rstrip('/')}/tor/recentlyDeleted.php",
            "alerts": [*shown_mam_alerts(data), *account_seeding.local_alerts()]}


@app.route('/api/deleted-torrents/<torrent_hash>/remove', methods=['POST'])
async def remove_deleted_torrent(torrent_hash: str):
    """Administrators: remove a torrent MyAnonaMouse deleted from the torrent client, and its files if asked.

    Only torrents on the deleted list can be removed this way, so this can't remove anything else.
    """
    torrent_hash = str(torrent_hash or "").lower()
    item = next((entry for entry in account_seeding.deleted_torrents() if entry["hash"] == torrent_hash), None)
    if item is None:
        return jsonify({"error": "That torrent isn't on the list of torrents deleted from MyAnonaMouse."}), 404
    if not torrent_client:
        return jsonify({"error": "No torrent client is set up."}), 400
    payload = await request.get_json(silent=True) or {}
    delete_files = bool(payload.get("delete_files"))
    try:
        await torrent_client.login()
        result = await torrent_client.remove_torrent(torrent_hash, delete_files=delete_files)
    except Exception as exc:
        result = {"error": f"The torrent client couldn't remove it: {exc}"}
    name = item["title"] or item["name"] or torrent_hash
    if result.get("error"):
        app.logger.warning(f"[DELETED] Couldn't remove '{name}' ({torrent_hash}): {result['error']}")
        return jsonify({"error": result["error"]}), 502
    account_seeding.forget_deleted(torrent_hash)
    who = (accounts.current_account_or_none() or {}).get("username") or ""
    app.logger.info(f"[DELETED] Removed '{name}' ({torrent_hash}) from the torrent client"
                    f"{' with its files' if delete_files else ''}{f' (by {who})' if who else ''}.")
    return jsonify({"ok": True, "deleted_files": delete_files})


async def mam_vip_active() -> bool:
    try:
        vip_until = ((await fetch_mam_json_load()) or {}).get("vip_until")
        if vip_until:
            return datetime.fromisoformat(str(vip_until).strip().replace(" ", "T")) > datetime.utcnow()
    except Exception:
        pass
    return False


async def lookup_mam_torrent(torrent_id) -> dict | None:
    """A trusted snapshot of MAM torrent ``torrent_id``, or ``None`` if it can't be confirmed.

    Uses the result MouseSearch returned from a recent search; failing that,
    asks MAM for that torrent id and only accepts a result with the same id.
    """
    tid = str(torrent_id or "").strip()
    if not tid.isdigit():
        return None
    cached = trusted_search_results.get(tid)
    if cached and time.monotonic() - cached["at"] < TRUSTED_RESULT_CACHE_TTL_SECONDS:
        return dict(cached["torrent"])
    try:
        items = await watch_mam_search({
            "tor[id]": tid,
            "tor[searchType]": "all",
            "tor[searchIn]": "torrents",
            "dlLink": "true",
            "perpage": 5,
        })
        vip_active = await mam_vip_active()
    except Exception as e:
        app.logger.warning(f"[ACCOUNTS] Could not look up torrent {tid} on MAM: {e}")
        return None
    for item in items:
        if str(item.get("id") or "").strip() == tid:
            remember_search_result(item, vip_active=vip_active)
            cached = trusted_search_results.get(tid)
            return dict(cached["torrent"]) if cached else None
    return None


async def build_member_download_payload(incoming: dict, torrent: dict, *, allow_wedge: bool, added_by: str,
                                        owner: dict | None = None) -> dict:
    """Download payload for a non-administrator: the book comes from MAM, the category and path from settings."""
    payload = {
        key: torrent[key]
        for key in ("id", "title", "author", "narrator", "size", "main_cat", "catname", "filetype",
                    "series_info", "free", "personal_freeleech", "fl_vip", "vip_freeleech")
    }
    payload["torrent_url"] = payload["download_link"] = torrent["download_link"]
    payload["year"] = incoming.get("year")
    payload["use_personal_freeleech"] = allow_wedge and coerce_bool(incoming.get("use_personal_freeleech"), False)
    payload["added_by"] = added_by
    # Only administrators choose where downloads go: no category or path from the browser,
    # but whatever an administrator set for this user, else the type's default.
    category, destination = user_download_target(owner, torrent["main_cat"])
    payload["category"] = category or default_client_category(torrent["main_cat"])
    if destination:
        payload["custom_destination_path"] = destination
    return payload


def request_required_response(account: dict, message: str, torrent_id) -> tuple[dict, int]:
    return {
        "status": "request_required",
        "message": message,
        "error": message,
        "torrent_id": str(torrent_id or ""),
        "can_request": has_capability(account, CAP_REQUEST),
    }, 403


async def add_torrent_for_member(incoming: dict, account: dict) -> tuple[dict, int]:
    """``/client/add`` for non-administrators: verify with MAM, then apply the download policy."""
    torrent = await lookup_mam_torrent(incoming.get("id"))
    if torrent is None:
        return {"error": "MouseSearch couldn't confirm this torrent with MyAnonaMouse. Search again and retry."}, 502
    if content_blocked(account, torrent):
        return {"error": "This book isn't available to your account."}, 403
    allowed, reason = direct_download_decision(account, is_free=torrent["is_free"])
    if not allowed:
        return request_required_response(account, reason, torrent["id"])
    guest = accounts.is_guest(account)
    blocked = "" if guest else account_limits.download_blocked(
        account, int(parse_size_to_gb(torrent.get("size")) * 1024 ** 3))
    if blocked:
        if has_capability(account, CAP_REQUEST):
            return request_required_response(account, f"{blocked} You can request it instead.", torrent["id"])
        return {"error": blocked, "status": "limit_reached"}, 429
    if guest:
        wait = accounts.guest_download_limit.take(accounts.guest_limit("AUTH_GUEST_DOWNLOADS_PER_HOUR"))
        if wait:
            return {"error": f"Guests have used this hour's downloads. Try again in about {accounts.wait_text(wait)}, "
                             "or sign in."}, 429
    # Only accounts trusted with everything may spend personal freeleech wedges; never guests.
    unrestricted = account.get("download_policy") == POLICY_UNRESTRICTED and not guest
    payload = await build_member_download_payload(
        incoming, torrent, allow_wedge=unrestricted, added_by=account["username"],
        owner=None if guest else account,
    )
    result, status_code = await add_torrent_to_client(payload, allow_auto_personal_freeleech=unrestricted)
    if result.get("status") == "insufficient_buffer":
        return request_required_response(
            account, "There isn't enough upload buffer on the shared account for this download.", torrent["id"]
        )
    if status_code == 200:
        app.logger.info(f"[DOWNLOAD] {account['username']} added torrent {torrent['id']} ('{torrent['title']}')")
    return result, status_code


async def torrent_progress_for(hashes: list[str]) -> dict:
    """``{hash: {"progress", "state"}}`` from the torrent client (cached like /client/info/batch)."""
    hashes = [h for h in dict.fromkeys(hashes) if h]
    if not hashes or not torrent_client:
        return {}
    now = time.time()
    found, missing = {}, []
    for h in hashes:
        cached = torrent_status_cache.get(h)
        if cached and now - cached["timestamp"] < CACHE_TTL:
            found[h] = cached["data"]
        else:
            missing.append(h)
    if missing:
        try:
            if hasattr(torrent_client, "get_torrent_info_batch"):
                fetched = (await torrent_client.get_torrent_info_batch(missing)).get("torrents", {}) or {}
            else:
                fetched = {}
                for h in missing:
                    info = await torrent_client.get_torrent_info(h)
                    if info:
                        fetched[h] = info
            for h, info in fetched.items():
                torrent_status_cache[h] = {"data": info, "timestamp": now}
                found[h] = info
        except Exception as exc:
            app.logger.debug(f"[DOWNLOADS] Couldn't read torrent status: {exc}")
    # Only what the history shows: never paths or tracker details.
    return {h: {"progress": float(info.get("progress") or 0), "state": str(info.get("state") or "")}
            for h, info in found.items() if isinstance(info, dict)}


def public_download(item: dict, *, for_admin: bool, status: dict | None) -> dict:
    payload = {key: item.get(key) for key in (
        "id", "torrent_id", "title", "author", "main_cat", "size_bytes", "is_free", "used_wedge", "source",
        "created_at")}
    payload["in_client"] = status is not None
    payload["progress"] = (status or {}).get("progress")
    payload["state"] = (status or {}).get("state") or ""
    if for_admin:
        payload["username"] = item.get("username") or ""
        payload["approved_by"] = item.get("approved_by") or ""
    return payload


DOWNLOAD_SHARE_DAYS = 30  # administrators see who downloaded how much over this many days


@app.route('/api/downloads', methods=['GET'])
async def downloads_history():
    """Your own downloads (approved requests and watches included); administrators can see everyone's."""
    account = accounts.current_account()
    admin = has_capability(account, CAP_ADMIN)
    who = (request.args.get("user") or ("all" if admin else "me")).strip().lower()
    try:
        before = int(request.args.get("before") or 0) or None
    except ValueError:
        before = None
    if who == "all" and admin:
        user_id = None
    elif admin and who.isdigit():
        user_id = int(who)
    elif account.get("implicit") or account.get("id") is None:
        return jsonify({"downloads": [], "is_admin": admin, "more": False})
    else:
        user_id = account["id"]
    limit = 50
    items = account_store.list_downloads(user_id=user_id, limit=limit + 1, before_id=before)
    more = len(items) > limit
    items = items[:limit]
    status = await torrent_progress_for([item.get("torrent_hash") for item in items])
    own = user_id is not None and user_id == account.get("id")
    share = None
    if admin and user_id is None and before is None:
        share = {"days": DOWNLOAD_SHARE_DAYS,
                 "people": account_store.download_share(account_store.utc_now() - timedelta(days=DOWNLOAD_SHARE_DAYS))}
    return jsonify({
        "share": share,
        "limits": account_limits.summary(account_store.get_user(user_id)) if own else None,
        "downloads": [public_download(item, for_admin=admin, status=status.get(item.get("torrent_hash") or ""))
                      for item in items],
        "is_admin": admin,
        "more": more,
    })


@app.route('/api/downloads/<int:download_id>', methods=['DELETE'])
async def delete_download_history(download_id: int):
    """Administrators: remove an entry from the history (the torrent itself is untouched)."""
    if not account_store.delete_download(download_id):
        return jsonify({"error": "Not found."}), 404
    return jsonify({"status": "success"})


def destination_roots() -> list[str]:
    """The organize destinations configured in Settings (the default first)."""
    _, combined = apply_default_destination_path(app.config.get("ORGANIZED_PATH"), app.config.get("DESTINATION_PATHS"))
    roots = []
    for entry in combined:
        path = str(entry.get("path") or "").strip()
        if path and path not in roots:
            roots.append(path)
    return roots


def user_download_target(user: dict | None, main_cat) -> tuple[str, str]:
    """``(category, destination)`` an administrator chose for this user's books of this type ("" = default)."""
    entry = ((user or {}).get("download_defaults") or {}).get(str(main_cat or "").strip()) or {}
    destination = str(entry.get("destination") or "").strip()
    if destination and destination not in destination_roots():
        destination = ""  # that destination was removed from Settings since
    return str(entry.get("category") or "").strip(), destination


def default_client_category(main_cat) -> str:
    """The torrent-client category a download of this MAM main category goes to by default."""
    for rule in app.config.get("TYPE_SPECIFIC_TORRENT_CATEGORIES") or []:
        if isinstance(rule, dict) and str(rule.get("default_main_cat") or "") == str(main_cat or ""):
            category = str(rule.get("default_torrent_category") or "").strip()
            if category:
                return category
    return str(app.config.get("TORRENT_CLIENT_CATEGORY") or "").strip()


async def download_requested_torrent(item: dict, *, approver: dict, use_personal_freeleech: bool, category: str,
                                     custom_relative_path: str = "", custom_destination_path: str = ""):
    """Approving a book request: download it as the approving administrator would.

    ``category`` is the administrator's choice; blank means the default for the book's type.
    ``custom_relative_path`` and ``custom_destination_path`` come from the Confirm Download
    dialog, as for an administrator's own download; blank means the configured defaults.
    """
    torrent = await lookup_mam_torrent(item["torrent_id"]) or dict(item.get("payload") or {})
    if not torrent.get("download_link"):
        return {"error": "MouseSearch couldn't confirm this torrent with MyAnonaMouse anymore."}, 502
    payload = {key: value for key, value in torrent.items() if key not in ("is_free", "download_link")}
    payload["torrent_url"] = payload["download_link"] = torrent["download_link"]
    payload["use_personal_freeleech"] = use_personal_freeleech
    payload["added_by"] = item.get("username") or ""
    payload["approved_by"] = approver.get("username") or ""
    # Blank = what the administrator set for the requester, else the type's default.
    requester = account_store.get_user(item["user_id"]) if item.get("user_id") else None
    user_category, user_destination = user_download_target(requester, item.get("main_cat"))
    payload["category"] = (str(category or "").strip()[:200] or user_category
                           or default_client_category(item.get("main_cat")))
    if str(custom_relative_path or "").strip():
        payload["custom_relative_path"] = str(custom_relative_path).strip()
    destination = str(custom_destination_path or "").strip() or user_destination
    if destination:
        payload["custom_destination_path"] = destination
    return await add_torrent_to_client(payload, source="request")


async def broadcast_payload(payload: dict, *, user_ids=None, admins: bool = False):
    """Send a payload to connected SSE clients.

    By default everyone gets it (MAM balance events only go to administrators).
    ``admins=True`` limits it to administrators; ``user_ids`` sends it to those
    accounts (plus administrators when ``admins`` is also set).
    """
    payload_json = json.dumps(payload)
    event_name = payload.get("event")
    admin_only = admins or event_name in ADMIN_ONLY_SSE_EVENTS
    targets = set(user_ids) if user_ids is not None else None
    # Fix for "Set changed size during iteration" error
    for queue in list(connected_websockets):
        viewer = sse_viewers.get(queue) or {"user_id": None, "admin": True}
        if viewer.get("guest"):
            # Guests only get what they need to browse; toasts and client events
            # would tell them what this MouseSearch is downloading.
            allowed = GUEST_SSE_EVENTS | (GUEST_STATUS_SSE_EVENTS if viewer.get("status") else set())
            if targets is not None or admin_only or event_name not in allowed:
                continue
        if targets is not None:
            if viewer["user_id"] not in targets and not (admins and viewer["admin"]):
                continue
        elif admin_only and not viewer["admin"]:
            continue
        try:
            await queue.put(payload_json)
        except Exception:
            # Remove immediately, safe because we are iterating a list copy
            connected_websockets.discard(queue)
            sse_viewers.pop(queue, None)

async def broadcast_toast(message: str, category: str = "primary", *, admins: bool = False, user_ids=None):
    """Broadcast a toast notification to connected SSE clients (``user_ids``: only those accounts, plus admins if set)."""
    await broadcast_payload({"event": "toast", "message": message, "type": category}, admins=admins, user_ids=user_ids)


account_routes.configure(save_settings=save_account_settings)
async def announce_book_request(event: str, item: dict) -> None:
    """New book requests and problem reports go to the automatic-task webhook too: ntfy, Gotify, …"""
    problem = event == "book_problem"
    await send_auto_task_webhook_notification(
        event,
        True,
        task="Book problem report" if problem else "Book request",
        title=item.get("title") or None,
        author=item.get("author") or None,
        mid=item.get("torrent_id") or None,
        media_type=MAM_MEDIA_TYPE_LABELS.get(str(item.get("main_cat") or "")),
        note=item.get("note") or None,
        **{"reported_by" if problem else "requested_by": item.get("username") or None},
    )
    who = item.get("username") or "Someone"
    book = item.get("title") or f"torrent {item.get('torrent_id')}"
    wish = item.get("kind") == "wish"
    if problem:
        message = f"{who} reported a problem with '{book}'."
    elif wish:
        message = f"{who} asked for '{book}', which isn't on MyAnonaMouse yet. MouseSearch will keep looking."
    else:
        message = f"{who} requested '{book}'."
    await account_notifications.notify_admins(
        "new_requests",
        title="Problem reported" if problem else "New book request",
        message=message
                + (f" Note: {item['note']}" if item.get("note") else ""),
        data={"request_id": item.get("id"), "torrent_id": item.get("torrent_id"), "kind": item.get("kind")},
    )


MAM_MEDIA_TYPE_LABELS = {"13": "Audiobook", "14": "E-book", "15": "Musicology", "16": "Radio"}

account_limits.configure(app.config)
async def hardcover_book_search(query: str, account: dict) -> list[dict] | None:
    """Books on Hardcover for "ask for a book that isn't on MAM" (``None`` = Hardcover isn't set up)."""
    client, _personal = viewer_hardcover_client(account)
    if client is None:
        return None
    try:
        candidates = await client.search(query, "Book", per_page=10)
    except Exception as exc:
        app.logger.warning(f"[REQUESTS] Hardcover search failed: {exc}")
        return []
    books = []
    for candidate in candidates:
        meta = metadata_from_search_candidate(candidate, "book")
        if not meta.get("title"):
            continue
        books.append({
            "book_id": meta.get("book_id"),
            "title": meta["title"],
            "authors": meta.get("authors") or [],
            "year": meta.get("release_year"),
            "cover": meta.get("cover_image") or "",
            "slug": meta.get("slug") or "",
            "series": ", ".join(meta.get("series_names") or [])[:200],
            "has_audiobook": meta.get("has_audiobook"),
            "has_ebook": meta.get("has_ebook"),
        })
    return books


async def torrent_client_connected() -> bool:
    try:
        # Clients report "success" when they answer (the base class says "connected").
        return bool(torrent_client) and (await torrent_client.get_status()).get("status") in ("success", "connected")
    except Exception:
        return False


async def check_seeding_job() -> list[dict] | None:
    """Ask the torrent client what it's doing with MAM's unsatisfied torrents, and what the tracker told it
    about each torrent (which finds torrents deleted from MAM)."""
    if not torrent_client:
        return None
    try:
        await torrent_client.login()
        risks = await account_seeding.check(torrent_client.get_torrent_info_batch, torrent_client_connected)
        await account_seeding.check_trackers(torrent_client.get_torrents_with_metadata, torrent_client.get_tracker_messages)
        return risks
    except Exception as exc:
        app.logger.warning(f"[SEEDING] Check failed: {exc}")
        return None


# --------------------------------------------------------------------------- health notifications
# Administrators hear when a MyAnonaMouse account problem first appears (not again while it lasts).
HEALTH_ALERTS_FILE = DATA_PATH / "health_alerts.json"
HEALTH_MAM_CHECK_EVERY = timedelta(hours=1)  # MAM is asked at most this often for notifications


def _load_health_alert_state() -> dict:
    try:
        state = json.loads(HEALTH_ALERTS_FILE.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_health_alert_state(state: dict) -> None:
    try:
        HEALTH_ALERTS_FILE.write_text(json.dumps(state))
    except OSError as exc:
        app.logger.warning(f"[HEALTH-ALERTS] Couldn't save what was announced: {exc}")


def seeding_risk_alerts(risks: list[dict]) -> dict[str, str]:
    alerts = {}
    for risk in risks:
        title = f"'{risk.get('title') or risk.get('torrent_id')}'"
        who = f" for {risk['username']}" if risk.get("username") else ""
        if risk.get("risk") == "stalled":
            text = (f"{title}{who} stopped downloading at {risk.get('percent_done', 0):g}% ({risk['status_text']}) "
                    "and is holding an unsatisfied slot.")
        else:
            deadline = store_date(risk.get("deadline"))
            text = (f"{title}{who} isn't seeding ({risk['status_text']}) after {risk['seeded_hours']:g} of 72 hours"
                    f"{f'; seed it by {deadline}' if deadline else ''}.")
        alerts[f"seeding:{risk.get('hash') or risk.get('torrent_id')}"] = text
    return alerts


def store_date(iso: str | None) -> str:
    parsed = account_store.parse_iso(iso) if iso else None
    return parsed.strftime("%b %-d") if parsed else ""


async def account_health_watch_job() -> int:
    """Check MyAnonaMouse (hourly) and the torrent client (every run); tell administrators about new problems."""
    if not app.config.get("MAM_ID"):
        return 0
    state = _load_health_alert_state()
    mam_alerts = state.get("mam") or {}
    last_mam = account_store.parse_iso(state.get("mam_checked_at"))
    if (last_mam is None or account_store.utc_now() - last_mam >= HEALTH_MAM_CHECK_EVERY
            or not account_seeding.unsatisfied_loaded()):
        try:
            health = await fetch_mam_account_health()
            mam_alerts = {f"mam:{alert['key']}": alert["text"] for alert in shown_mam_alerts(health) if alert.get("key")}
            state["mam_checked_at"] = account_store.utc_now_iso()
        except Exception as exc:
            app.logger.warning(f"[HEALTH-ALERTS] Couldn't check MyAnonaMouse: {exc}")
    await check_seeding_job()
    current = seeding_risk_alerts(account_seeding.risks())
    current.update({alert["key"]: alert["text"] for alert in account_seeding.local_alerts()
                    if alert["key"].startswith("tracker:")})
    current.update({f"deleted:{item['hash']}": (
        f"'{item['title'] or item['name']}' was deleted from MyAnonaMouse but is still in your torrent client "
        f"(the tracker says \u201c{item['message']}\u201d). Remove it, then acknowledge it on MyAnonaMouse.")
        for item in account_seeding.deleted_torrents()})
    current.update(mam_alerts)
    announced = set(state.get("announced") or [])
    new = {key: text for key, text in current.items() if key not in announced}
    state.update(mam=mam_alerts, announced=sorted(current))  # a problem that clears can be announced again
    _save_health_alert_state(state)
    if not new:
        return 0
    lines = list(new.values())
    message = lines[0] if len(lines) == 1 else "\n".join(f"• {line}" for line in lines)
    app.logger.info(f"[HEALTH-ALERTS] {len(lines)} new: {' | '.join(lines)}")
    await account_notifications.notify_admins("account_health", title="MyAnonaMouse account needs attention",
                                              message=message, data={"alerts": sorted(new)})
    await send_auto_task_webhook_notification("account_health", False, task="account_health", message=message,
                                              alerts=sorted(new))
    await broadcast_toast(f"MyAnonaMouse account needs attention: {lines[0]}"
                          + (f" (and {len(lines) - 1} more)" if len(lines) > 1 else ""), "warning", admins=True)
    return len(lines)


async def check_wishes_job() -> None:
    async with app.app_context():  # the scheduler runs outside one
        if not accounts.auth_enabled() or not app.config.get("MAM_ID"):
            return
        try:
            await account_wishes.check_due()
        except Exception as exc:
            app.logger.warning(f"[WISHES] Check failed: {exc}")


async def wish_search(params: dict) -> list[dict]:
    items = await watch_mam_search(params)
    vip_active = await mam_vip_active()
    for item in items:
        remember_search_result(item, vip_active=vip_active)
    return items


account_requests.configure(
    lookup_torrent=lookup_mam_torrent,
    download=download_requested_torrent,
    notify=broadcast_payload,
    announce=announce_book_request,
    hardcover_search=hardcover_book_search,
)
def wish_snapshot(item: dict) -> dict:
    """The trusted snapshot ``wish_search`` just stored for this result. Raw MAM results only have
    ``fl_vip``, so rebuilding it here couldn't tell whether the book is free for a VIP account."""
    cached = trusted_search_results.get(str(item.get("id") or "").strip())
    if cached:
        return dict(cached["torrent"])
    return trusted_torrent_snapshot(item, vip_active=False)


account_wishes.configure(
    search=wish_search,
    snapshot=wish_snapshot,
    found=lambda item: account_wishes.tell_found(item, broadcast=broadcast_payload),
)
    
@app.route('/calculate_hash', methods=['POST'])
async def get_torrent_hash():
    data = await request.get_json()
    url = data.get('url')
    if not url: return jsonify({'error': 'URL required'}), 400
    app.logger.warning(f"WARNING: running hash calculation for torrent URL: {url}")
    hash_val = await calculate_torrent_hash_from_url(url)
    return jsonify({'hash': hash_val}) if hash_val else (jsonify({'error': 'Failed'}), 500)

# --- SEARCH ROUTES & HELPERS ---
def parse_author_info(info):
    try: return ", ".join(json.loads(info).values())
    except: return "Unknown"

def format_date(date_string):
    try: return datetime.strptime(date_string, "%Y-%m-%d %H:%M:%S").strftime("%Y-%m-%d")
    except: return "Unknown"

def rank_results(results):
    if not results: return []
    max_seeders = max(r.get('seeders', 0) for r in results) if results else 1
    for r in results:
        r["author_info"] = parse_author_info(r.get("author_info", ""))
        r["narrator_info"] = parse_author_info(r.get("narrator_info", ""))
        try:
            series_json = json.loads(r.get("series_info", ""))
            series_name, book_number = next(iter(series_json.values()))
            r["series_display"] = f"{series_name}, Book {book_number}" if book_number else series_name
        except:
            r["series_display"] = ""
        r["added"] = format_date(r.get("added", "Unknown"))
        filetype_score = {'m4b': 50, 'mp3': 30}.get(r.get('filetype'), 10)
        seeders_score = (r.get('seeders', 0) / max_seeders * 30) if max_seeders > 0 else 0
        r['score'] = round(filetype_score + seeders_score, 1)
    return sorted(results, key=lambda x: x['score'], reverse=True)


def format_mam_search_error(exc: Exception) -> str:
    detail = str(exc).strip()

    if isinstance(exc, httpx.ConnectTimeout):
        return "MAM timed out while connecting to the server. Please try again."
    if isinstance(exc, httpx.ReadTimeout):
        return "MAM timed out while waiting for a response. Please try again."
    if isinstance(exc, httpx.TimeoutException):
        return "MAM search timed out. Please try again."
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code if exc.response is not None else "unknown"
        return f"MAM returned an HTTP {status_code} error."
    if isinstance(exc, httpx.RequestError):
        error_name = exc.__class__.__name__
        if detail:
            return f"MAM request failed ({error_name}: {detail})."
        return f"MAM request failed ({error_name})."

    if detail:
        return f"MAM search failed: {detail}"
    return "MAM search failed due to an unexpected error."


def global_hardcover_token() -> str:
    return str(app.config.get("HARDCOVER_API_TOKEN") or "").strip()


def personal_hardcover_token(account: dict | None) -> str:
    """The token whose Hardcover library ``account`` sees, or '' for none.

    Someone's own linked account wins. Without one, administrators (and
    everyone while sign-in is off) use the token from Settings, as before;
    other accounts get catalog data only.
    """
    if account is None:
        return ""
    own = str(account.get("hardcover_token") or "").strip()
    if own:
        return own
    if account.get("implicit") or has_capability(account, CAP_ADMIN):
        return global_hardcover_token()
    return ""


def viewer_hardcover_token(account: dict | None) -> tuple[str, bool]:
    """``(token, personal)`` to use for ``account``; ``personal`` means library data is theirs."""
    personal = personal_hardcover_token(account)
    if personal:
        return personal, True
    return global_hardcover_token(), False


def hardcover_enrichment_is_active() -> bool:
    if not coerce_bool(app.config.get("HARDCOVER_ENRICHMENT_ENABLED", True), True):
        return False
    token, _ = viewer_hardcover_token(accounts.current_account_or_none())
    return bool(token)


def _new_hardcover_client(token: str) -> HardcoverClient:
    endpoint = str(app.config.get("HARDCOVER_API_URL") or FALLBACK_CONFIG["HARDCOVER_API_URL"]).strip()
    user_agent = str(app.config.get("HARDCOVER_USER_AGENT") or FALLBACK_CONFIG["HARDCOVER_USER_AGENT"]).strip()
    rate_limit = int(app.config.get("HARDCOVER_RATE_LIMIT", FALLBACK_CONFIG["HARDCOVER_RATE_LIMIT"]))
    return HardcoverClient(
        token,
        endpoint=endpoint,
        user_agent=user_agent,
        timeout_seconds=30.0,
        rate_limit=rate_limit,
    )


def create_hardcover_client() -> HardcoverClient | None:
    """The client for the token in Settings (shared catalog lookups)."""
    global HARDCOVER_CLIENT
    token = global_hardcover_token()
    if not coerce_bool(app.config.get("HARDCOVER_ENRICHMENT_ENABLED", True), True) or not token:
        return None
    if HARDCOVER_CLIENT is None:
        HARDCOVER_CLIENT = _new_hardcover_client(token)
    return HARDCOVER_CLIENT


def hardcover_client_for_token(token: str) -> HardcoverClient | None:
    token = str(token or "").strip()
    if not token or not coerce_bool(app.config.get("HARDCOVER_ENRICHMENT_ENABLED", True), True):
        return None
    if token == global_hardcover_token():
        return create_hardcover_client()
    client = HARDCOVER_PERSONAL_CLIENTS.get(token)
    if client is None:
        client = HARDCOVER_PERSONAL_CLIENTS[token] = _new_hardcover_client(token)
    return client


def viewer_hardcover_client(account: dict | None = None) -> tuple[HardcoverClient | None, bool]:
    """``(client, personal)`` for the signed-in viewer (see ``viewer_hardcover_token``)."""
    if account is None:
        account = accounts.current_account_or_none()
    token, personal = viewer_hardcover_token(account)
    return hardcover_client_for_token(token), personal


async def close_personal_hardcover_clients(token: str | None = None) -> None:
    tokens = [token] if token else list(HARDCOVER_PERSONAL_CLIENTS)
    for key in tokens:
        client = HARDCOVER_PERSONAL_CLIENTS.pop(key, None)
        if client is not None:
            await client.aclose()


async def preload_hardcover_user_book_cache(client: HardcoverClient | None = None) -> None:
    client = client or create_hardcover_client()
    if client is None or id(client) in HARDCOVER_USER_BOOK_PRELOADS_ACTIVE:
        return
    await client.resolve_identity()
    if not client.user_features_available:
        return

    HARDCOVER_USER_BOOK_PRELOADS_ACTIVE.add(id(client))
    try:
        await client.user_book_map()
    except Exception as exc:
        app.logger.warning(f"[HARDCOVER] User book cache preload failed: {exc}")
    finally:
        HARDCOVER_USER_BOOK_PRELOADS_ACTIVE.discard(id(client))


def impersonal_hardcover_enrichment(enrichment: dict) -> dict:
    """Drop the token owner's library data for a viewer whose library it isn't."""
    cleaned = copy.deepcopy(enrichment)
    metadata = cleaned.get("hardcover")
    if isinstance(metadata, dict):
        metadata["user_book"] = None
        metadata["user_book_known"] = False
        metadata["user_actions_available"] = False
    return cleaned


def get_cached_hardcover_series_response(series_id: int) -> dict | None:
    entry = hardcover_series_response_cache.get(int(series_id))
    if not isinstance(entry, dict):
        return None

    fetched_at = float(entry.get("fetched_at") or 0)
    if (time.time() - fetched_at) > HARDCOVER_SERIES_CACHE_TTL_SECONDS:
        hardcover_series_response_cache.pop(int(series_id), None)
        return None

    payload = entry.get("payload")
    return copy.deepcopy(payload) if isinstance(payload, dict) else None


def set_cached_hardcover_series_response(series_id: int, payload: dict) -> None:
    hardcover_series_response_cache[int(series_id)] = {
        "fetched_at": time.time(),
        "payload": copy.deepcopy(payload),
    }


def serialize_hardcover_user_book(user_book: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(user_book, dict):
        return None

    try:
        user_book_id = int(user_book.get("id"))
        status_id = int(user_book.get("status_id"))
    except (TypeError, ValueError):
        return None
    if user_book_id <= 0 or status_id <= 0:
        return None

    def positive_int(value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if number >= 0 else None

    def non_negative_float(value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return number if number >= 0 else None

    status_obj = user_book.get("user_book_status") or {}
    status_label = str(status_obj.get("status") or "").strip() if isinstance(status_obj, dict) else ""
    return {
        "id": user_book_id,
        "book_id": positive_int(user_book.get("book_id")),
        "edition_id": positive_int(user_book.get("edition_id")),
        "user_id": positive_int(user_book.get("user_id")),
        "status_id": status_id,
        "status": status_label,
        "privacy_setting_id": positive_int(user_book.get("privacy_setting_id")) or 1,
        "rating": non_negative_float(user_book.get("rating")),
        "updated_at": str(user_book.get("updated_at") or "").strip(),
    }


def prune_hardcover_enrichment_batches() -> None:
    cutoff = time.time() - HARDCOVER_ENRICHMENT_BATCH_TTL_SECONDS
    expired = [
        search_id for search_id, batch in hardcover_enrichment_batches.items()
        if float(batch.get("updated_at") or batch.get("created_at") or 0) < cutoff
    ]
    for search_id in expired:
        hardcover_enrichment_batches.pop(search_id, None)


def initialize_hardcover_enrichment_batch(
    search_id: str,
    results: list[dict],
    *,
    token: str = "",
    personal: bool = True,
    owner_user_id: int | None = None,
) -> None:
    """Start tracking a search's enrichment.

    ``token`` is the Hardcover token to enrich with and ``owner_user_id`` the
    account that searched (``None`` while sign-in is off); only they see the
    results. Without ``personal``, the token's library data is stripped.
    """
    prune_hardcover_enrichment_batches()
    now = time.time()
    source_results: dict[str, dict[str, Any]] = {}
    for index, result in enumerate(results):
        torrent_id = str(result.get("id") or "")
        if not torrent_id:
            continue
        source_results[torrent_id] = {
            "index": index,
            "result": result,
        }
    hardcover_enrichment_batches[search_id] = {
        "created_at": now,
        "updated_at": now,
        "completed": True,
        "total": len(results),
        "results": {},
        "source_results": source_results,
        "queued_torrent_ids": set(),
        "shared_enrichments": {},
        "token": token,
        "personal": personal,
        "owner_user_id": owner_user_id,
    }


def hardcover_batch_visible(batch: dict) -> bool:
    owner = batch.get("owner_user_id")
    if owner is None:
        return True
    return (accounts.current_account_or_none() or {}).get("id") == owner


def store_hardcover_enrichment_result(search_id: str, index: int, torrent_id: str, enrichment: dict) -> None:
    batch = hardcover_enrichment_batches.get(search_id)
    if batch is None:
        initialize_hardcover_enrichment_batch(search_id, [])
        batch = hardcover_enrichment_batches[search_id]

    batch["updated_at"] = time.time()
    queued_torrent_ids = batch.get("queued_torrent_ids")
    if isinstance(queued_torrent_ids, set):
        queued_torrent_ids.discard(torrent_id)
    batch["results"][torrent_id] = {
        "index": index,
        "torrent_id": torrent_id,
        "enrichment": enrichment,
    }


def queue_hardcover_enrichment_results(search_id: str, torrent_ids: list[Any]) -> list[dict[str, Any]]:
    batch = hardcover_enrichment_batches.get(search_id)
    if batch is None:
        return []

    source_results = batch.get("source_results") or {}
    queued_torrent_ids = batch.setdefault("queued_torrent_ids", set())
    results_by_torrent = batch.get("results") or {}
    selected_entries: list[dict[str, Any]] = []
    seen_torrent_ids: set[str] = set()

    for raw_torrent_id in torrent_ids:
        torrent_id = str(raw_torrent_id or "").strip()
        if not torrent_id or torrent_id in seen_torrent_ids:
            continue
        seen_torrent_ids.add(torrent_id)
        if torrent_id in queued_torrent_ids or torrent_id in results_by_torrent:
            continue
        entry = source_results.get(torrent_id)
        if not isinstance(entry, dict):
            continue
        queued_torrent_ids.add(torrent_id)
        selected_entries.append(entry)

    batch["updated_at"] = time.time()
    if selected_entries:
        batch["completed"] = False
    return sorted(selected_entries, key=lambda item: int(item.get("index", 0)))


async def run_hardcover_enrichment_batch(search_id: str, results: list[dict]):
    batch = hardcover_enrichment_batches.get(search_id)
    if batch is None:
        return

    client = hardcover_client_for_token(batch.get("token") or global_hardcover_token())
    personal = bool(batch.get("personal", True))
    owner_user_id = batch.get("owner_user_id")
    if client is None:
        queued_torrent_ids = batch.get("queued_torrent_ids")
        if isinstance(queued_torrent_ids, set):
            for result in results:
                queued_torrent_ids.discard(str(result.get("id") or ""))
        batch["completed"] = not batch.get("queued_torrent_ids")
        batch["updated_at"] = time.time()
        return

    threshold = float(app.config.get("HARDCOVER_MATCH_THRESHOLD", FALLBACK_CONFIG["HARDCOVER_MATCH_THRESHOLD"]))
    concurrency = int(app.config.get("HARDCOVER_CONCURRENCY", FALLBACK_CONFIG["HARDCOVER_CONCURRENCY"]))
    per_page = int(app.config.get("HARDCOVER_SEARCH_PER_PAGE", FALLBACK_CONFIG["HARDCOVER_SEARCH_PER_PAGE"]))
    resolver = HardcoverResolver(
        client,
        HardcoverEnrichmentConfig(
            match_threshold=threshold,
            concurrency=concurrency,
            per_page=per_page,
        ),
    )
    runner = HardcoverBatchRunner(resolver, concurrency)
    shared_enrichments = batch.setdefault("shared_enrichments", {})

    async def publish(index: int, result: dict, enrichment: dict):
        torrent_id = str(result.get("id") or "")
        if not torrent_id:
            return
        if not personal:
            enrichment = impersonal_hardcover_enrichment(enrichment)
        store_hardcover_enrichment_result(search_id, index, torrent_id, enrichment)
        payload = {
            "event": "hardcover-enrichment",
            "search_id": search_id,
            "torrent_id": torrent_id,
            "index": index,
            "enrichment": enrichment,
        }
        await broadcast_payload(payload, user_ids={owner_user_id} if owner_user_id is not None else None)

    started = time.monotonic()
    try:
        await runner.run(results, publish, shared_cache=shared_enrichments)
        batch = hardcover_enrichment_batches.get(search_id)
        if batch is not None:
            batch["completed"] = not batch.get("queued_torrent_ids")
            batch["updated_at"] = time.time()
        hardcover_rpm = await client.rate_controller.current_requests_per_minute()
        app.logger.info(
            f"[HARDCOVER] search_id={search_id} enriched={len(results)} "
            f"duration_ms={(time.monotonic() - started) * 1000:.1f} "
            f"rpm={hardcover_rpm}"
        )
    except Exception as e:
        batch = hardcover_enrichment_batches.get(search_id)
        if batch is not None:
            queued_torrent_ids = batch.get("queued_torrent_ids")
            if isinstance(queued_torrent_ids, set):
                for result in results:
                    queued_torrent_ids.discard(str(result.get("id") or ""))
            batch["completed"] = not batch.get("queued_torrent_ids")
            batch["updated_at"] = time.time()
            batch["error"] = str(e)
        app.logger.error(f"[HARDCOVER] Batch failed search_id={search_id}: {e}", exc_info=True)


@app.route('/hardcover/enrichment/<search_id>', methods=['GET'])
async def hardcover_enrichment_status(search_id):
    prune_hardcover_enrichment_batches()
    batch = hardcover_enrichment_batches.get(str(search_id or ""))
    if batch and not hardcover_batch_visible(batch):
        batch = None
    if not batch:
        return jsonify({
            "search_id": search_id,
            "completed": False,
            "total": 0,
            "results": [],
        })

    results = sorted(
        batch.get("results", {}).values(),
        key=lambda item: int(item.get("index", 0)),
    )
    return jsonify({
        "search_id": search_id,
        "completed": bool(batch.get("completed")),
        "total": int(batch.get("total") or 0),
        "results": results,
        "error": batch.get("error", ""),
    })


@app.route('/hardcover/enrichment/<search_id>/queue', methods=['POST'])
async def hardcover_enrichment_queue(search_id):
    prune_hardcover_enrichment_batches()
    normalized_search_id = str(search_id or "")
    batch = hardcover_enrichment_batches.get(normalized_search_id)
    if batch and not hardcover_batch_visible(batch):
        batch = None
    if not batch:
        return jsonify({
            "status": "error",
            "message": "Hardcover enrichment batch not found.",
            "search_id": normalized_search_id,
        }), 404

    data = await request.get_json(silent=True) or {}
    torrent_ids = data.get("torrent_ids") or []
    if not isinstance(torrent_ids, list):
        return jsonify({
            "status": "error",
            "message": "torrent_ids must be an array.",
            "search_id": normalized_search_id,
        }), 400

    queued_entries = queue_hardcover_enrichment_results(normalized_search_id, torrent_ids)
    queued_results = [copy.deepcopy(entry.get("result") or {}) for entry in queued_entries if isinstance(entry.get("result"), dict)]
    if queued_results:
        app.add_background_task(
            run_hardcover_enrichment_batch,
            normalized_search_id,
            queued_results,
        )

    return jsonify({
        "status": "success",
        "search_id": normalized_search_id,
        "queued": len(queued_results),
        "completed": bool(batch.get("completed")),
    })


@app.route('/hardcover/series/<int:series_id>', methods=['GET'])
async def hardcover_series_details(series_id):
    client, _ = viewer_hardcover_client()
    if client is None or int(series_id) <= 0:
        return jsonify({"series": []})

    cached_payload = get_cached_hardcover_series_response(series_id)
    if cached_payload is not None:
        return jsonify(cached_payload)

    def extract_image_url(image):
        if not image:
            return ""
        if isinstance(image, str):
            return image
        if isinstance(image, dict):
            for key in ("url", "image_url", "large", "medium", "small", "original"):
                value = image.get(key)
                if isinstance(value, str) and value:
                    return value
        return ""

    def normalize_position(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    try:
        series = await client.series_details(series_id)
        if not isinstance(series, dict):
            return jsonify({"series": []})

        entries = []
        for entry in series.get("book_series") or []:
            if not isinstance(entry, dict):
                continue
            book = entry.get("book") or {}
            if not isinstance(book, dict):
                continue
            title = str(book.get("title") or "").strip()
            slug = str(book.get("slug") or "").strip()
            if not title or not slug:
                continue
            entries.append({
                "position": normalize_position(entry.get("position")),
                "book": {
                    "id": book.get("id"),
                    "slug": slug,
                    "title": title,
                    "release_year": book.get("release_year"),
                    "image_url": extract_image_url(book.get("image")),
                },
            })

        entries.sort(key=lambda item: (
            item.get("position") is None,
            item.get("position") if item.get("position") is not None else float("inf"),
            str(item.get("book", {}).get("title") or "").lower(),
        ))

        payload = {
            "series": [{
                "id": series.get("id"),
                "name": series.get("name") or "",
                "slug": series.get("slug") or "",
                "author": {
                    "name": str((series.get("author") or {}).get("name") or "").strip(),
                    "slug": str((series.get("author") or {}).get("slug") or "").strip(),
                },
                "books_count": int(series.get("books_count") or len(entries) or 0),
                "book_series": entries,
            }]
        }
        set_cached_hardcover_series_response(series_id, payload)
        return jsonify(payload)
    except Exception as exc:
        app.logger.error(f"[HARDCOVER] Series fetch failed series_id={series_id}: {exc}", exc_info=True)
        if cached_payload is not None:
            return jsonify(cached_payload)
        return jsonify({"series": [], "error": str(exc)}), 500


@app.route('/hardcover/user-book/<int:book_id>', methods=['GET'])
async def hardcover_get_user_book(book_id):
    client, personal = viewer_hardcover_client()
    if client is not None and not personal:
        return jsonify({"status": "error", "message": "Link your Hardcover account (account menu → Hardcover account) to see and change your reading status."}), 403
    if client is None:
        return jsonify({
            "status": "error",
            "message": "Hardcover integration is not configured.",
        }), 503

    if int(book_id) <= 0:
        return jsonify({
            "status": "error",
            "message": "A valid Hardcover book_id is required.",
        }), 400

    await client.resolve_identity()
    if not client.user_features_available:
        return jsonify({
            "status": "error",
            "message": "This Hardcover token cannot read the signed-in account, so library status actions are unavailable.",
        }), 403

    try:
        user_book = await client.user_book_for_book(book_id)
    except Exception as exc:
        app.logger.error(f"[HARDCOVER] User book lookup failed book_id={book_id}: {exc}", exc_info=True)
        return jsonify({
            "status": "error",
            "message": f"Hardcover status lookup failed: {exc}",
        }), 502

    return jsonify({
        "status": "success",
        "book_id": int(book_id),
        "user_book": serialize_hardcover_user_book(user_book),
    })


@app.route('/hardcover/user-book/status', methods=['POST'])
async def hardcover_update_user_book_status():
    client, personal = viewer_hardcover_client()
    if client is not None and not personal:
        return jsonify({"status": "error", "message": "Link your Hardcover account (account menu → Hardcover account) to see and change your reading status."}), 403
    if client is None:
        return jsonify({
            "status": "error",
            "message": "Hardcover integration is not configured.",
        }), 503

    await client.resolve_identity()
    if not client.user_features_available:
        return jsonify({
            "status": "error",
            "message": "This Hardcover token cannot read the signed-in account, so status changes are disabled.",
        }), 403

    payload = await request.get_json(silent=True) or {}
    action = str(payload.get("action") or "").strip().lower()
    try:
        book_id = int(payload.get("book_id") or 0)
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Invalid Hardcover status request."}), 400

    if book_id <= 0:
        return jsonify({"status": "error", "message": "Missing Hardcover book ID."}), 400

    status_id = None
    if action != "remove":
        try:
            status_id = int(payload.get("status_id") or 0)
        except (TypeError, ValueError):
            return jsonify({"status": "error", "message": "Invalid Hardcover status request."}), 400
        if status_id not in {1, 2, 3, 5}:
            return jsonify({"status": "error", "message": "Unsupported Hardcover status."}), 400

    try:
        current_user_book = await client.user_book_for_book(book_id)
        serialized_current = serialize_hardcover_user_book(current_user_book)
        if serialized_current is None:
            if action == "remove":
                return jsonify({
                    "status": "error",
                    "message": "This Hardcover title is not in your library yet, so there is no status to remove.",
                }), 404

            assert status_id is not None
            created_user_book = await client.create_user_book(
                book_id,
                status_id=status_id,
                privacy_setting_id=1,
            )
            serialized_created = serialize_hardcover_user_book(created_user_book)
            if serialized_created is None:
                return jsonify({
                    "status": "error",
                    "message": "Hardcover returned an invalid status create response.",
                }), 502
            return jsonify({
                "status": "success",
                "message": "Hardcover status added.",
                "book_id": book_id,
                "user_book": serialized_created,
            })

        if action == "remove":
            await client.delete_user_book(serialized_current["id"])
            return jsonify({
                "status": "success",
                "message": "Hardcover status removed.",
                "book_id": book_id,
                "user_book": None,
            })

        assert status_id is not None
        if serialized_current["status_id"] == status_id:
            return jsonify({
                "status": "success",
                "message": "Hardcover status is already set.",
                "book_id": book_id,
                "user_book": serialized_current,
            })

        updated_user_book = await client.update_user_book_status(
            serialized_current["id"],
            status_id,
            edition_id=serialized_current.get("edition_id"),
            privacy_setting_id=serialized_current.get("privacy_setting_id"),
            rating=serialized_current.get("rating"),
        )
    except HardcoverAPIError as exc:
        return jsonify({
            "status": "error",
            "message": f"Hardcover status update failed: {exc}",
        }), 502

    serialized_updated = serialize_hardcover_user_book(updated_user_book)
    if serialized_updated is None:
        return jsonify({
            "status": "error",
            "message": "Hardcover returned an invalid status update response.",
        }), 502

    return jsonify({
        "status": "success",
        "message": "Hardcover status updated.",
        "book_id": book_id,
        "user_book": serialized_updated,
    })


async def verify_personal_hardcover_token(token: str) -> tuple[str | None, str]:
    """``(username, "")`` if ``token`` can read its owner's Hardcover library, else ``(None, reason)``."""
    client = _new_hardcover_client(token)
    try:
        async with client:
            await client.resolve_identity()
    except HardcoverAPIError as exc:
        return None, format_hardcover_probe_error(exc)[0]
    except Exception as exc:
        return None, str(exc) or "Hardcover request failed."
    if not client.user_features_available:
        return None, client.identity_error or "That token can't read a Hardcover account."
    return client.viewer_username or f"Hardcover user {client.user_id}", ""


def account_hardcover_payload(account: dict) -> dict:
    own = bool(str(account.get("hardcover_token") or "").strip())
    uses_shared = not own and bool(personal_hardcover_token(account))
    return {
        "linked": own,
        "username": account.get("hardcover_username") or "",
        "uses_shared": uses_shared,
        "enrichment_enabled": coerce_bool(app.config.get("HARDCOVER_ENRICHMENT_ENABLED", True), True),
    }


@app.route('/api/account/hardcover', methods=['GET'])
async def account_hardcover_status():
    return jsonify(account_hardcover_payload(accounts.current_account()))


def normalize_hardcover_token(value) -> str:
    token = str(value or "").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


async def link_hardcover_account(user: dict, raw_token, *, by: str) -> tuple[str | None, str]:
    """Verify ``raw_token`` and link it to ``user``; ``(username, "")`` or ``(None, error)``."""
    token = normalize_hardcover_token(raw_token)
    if not token:
        return None, "Paste a Hardcover API token."
    username, reason = await verify_personal_hardcover_token(token)
    if username is None:
        return None, f"Hardcover didn't accept that token: {reason}"
    previous = str(user.get("hardcover_token") or "").strip()
    account_store.set_hardcover_link(user["id"], token, username)
    if previous and previous != token:
        await close_personal_hardcover_clients(previous)
    user.update(hardcover_token=token, hardcover_username=username)
    app.logger.info(f"[HARDCOVER] {by} linked '{user['username']}' to Hardcover account '{username}'")
    return username, ""


async def unlink_hardcover_account(user: dict) -> None:
    previous = str(user.get("hardcover_token") or "").strip()
    account_store.set_hardcover_link(user["id"], None)
    if previous:
        await close_personal_hardcover_clients(previous)
    user.update(hardcover_token=None, hardcover_username="")


@app.route('/api/account/hardcover', methods=['POST'])
async def account_hardcover_link():
    account = accounts.current_account()
    if account.get("implicit"):
        return jsonify({"status": "error", "message": "Sign-in is off; set the Hardcover token under Settings → Hardcover."}), 400
    data = await request.get_json(silent=True) or {}
    username, error = await link_hardcover_account(account, data.get("token"), by=account["username"])
    if username is None:
        return jsonify({"status": "error", "message": error}), 400
    return jsonify({"status": "success", "message": f"Linked Hardcover account {username}.",
                    **account_hardcover_payload(account)})


@app.route('/api/account/hardcover', methods=['DELETE'])
async def account_hardcover_unlink():
    account = accounts.current_account()
    if account.get("implicit"):
        return jsonify({"status": "error", "message": "Sign-in is off; nothing to unlink."}), 400
    await unlink_hardcover_account(account)
    return jsonify({"status": "success", "message": "Unlinked your Hardcover account.",
                    **account_hardcover_payload(account)})


# Administrators manage anyone's link from Settings -> Users (admin-only: not in the gate map).
@app.route('/api/users/<int:user_id>/hardcover', methods=['POST'])
async def admin_user_hardcover_link(user_id: int):
    user = account_store.get_user(user_id)
    if user is None:
        return jsonify({"status": "error", "message": "User not found."}), 404
    data = await request.get_json(silent=True) or {}
    username, error = await link_hardcover_account(user, data.get("token"), by=accounts.current_account()["username"])
    if username is None:
        return jsonify({"status": "error", "message": error}), 400
    return jsonify({"status": "success", "hardcover_username": username,
                    "message": f"Linked {user['username']} to Hardcover account {username}."})


@app.route('/api/users/<int:user_id>/hardcover', methods=['DELETE'])
async def admin_user_hardcover_unlink(user_id: int):
    user = account_store.get_user(user_id)
    if user is None:
        return jsonify({"status": "error", "message": "User not found."}), 404
    await unlink_hardcover_account(user)
    return jsonify({"status": "success", "message": f"Unlinked {user['username']}'s Hardcover account."})


INFO_HASH_RE = re.compile(r"[0-9a-f]{40}")


@app.route('/mam/search', methods=['GET'])
async def mam_search():
    if not await login_mam(): 
        return await render_template(
            "partials/results.html",
            error_message="Login failed",
            RESULTS_DISPLAY_FIELDS=display_pref("RESULTS_DISPLAY_FIELDS"),
        )
    query = request.args.get("query", "").strip()
    search_started_at = time.monotonic()
    search_id = uuid.uuid4().hex[:12]
    searcher_account = accounts.current_account_or_none()
    guest_without_status = accounts.is_guest(searcher_account) and not has_capability(searcher_account, CAP_STATUS)
    if accounts.is_guest(searcher_account):
        wait = accounts.guest_search_limit.take(accounts.guest_searches_per_hour())
        if wait:
            return await render_template(
                "partials/results.html",
                error_message=(
                    f"Guests have used this hour's searches. Try again in about {accounts.wait_text(wait)}, or sign in."
                ),
                RESULTS_DISPLAY_FIELDS=display_pref("RESULTS_DISPLAY_FIELDS"),
            )

    # Used by templates to decide whether VIP Freeleech applies (fl_vip).
    is_vip_active = False
    try:
        user_data = await fetch_mam_json_load()
        vip_until = (user_data or {}).get('vip_until')
        if vip_until:
            vip_dt = datetime.fromisoformat(str(vip_until).strip().replace(' ', 'T'))
            is_vip_active = vip_dt > datetime.utcnow()
    except Exception:
        is_vip_active = False

    def get_nonempty_list(name):
        return [v for v in request.args.getlist(name) if v]

    search_field_names = [
        "search_in_title",
        "search_in_author",
        "search_in_series",
        "search_in_narrator",
        "search_in_description",
        "search_in_tags",
        "search_in_filenames",
    ]
    has_search_param = any(request.args.get(name) is not None for name in search_field_names)
    default_search_fields = {
        "search_in_title": True,
        "search_in_author": True,
        "search_in_series": True,
        "search_in_narrator": False,
        "search_in_description": False,
        "search_in_tags": False,
        "search_in_filenames": False,
    }

    def checkbox_state(name):
        val = request.args.get(name)
        if val is None:
            return default_search_fields.get(name, False) if not has_search_param else False
        return val in ("true", "on", "1", "yes")

    title_on = checkbox_state("search_in_title")
    author_on = checkbox_state("search_in_author")
    series_on = checkbox_state("search_in_series")
    narrator_on = checkbox_state("search_in_narrator")
    description_on = checkbox_state("search_in_description")
    tags_on = checkbox_state("search_in_tags")
    filenames_on = checkbox_state("search_in_filenames")
    hide_downloaded = checkbox_state("hide_downloaded") and not guest_without_status
    if author_on and not title_on:
        title_on = True

    lang_ids = get_nonempty_list("language_ids") or get_nonempty_list("language_ids[]")
    if not lang_ids:
        lang_value = request.args.get("language", "English")
        if lang_value.isdigit():
            lang_ids = [lang_value]
        else:
            lang_ids = [str(language_dict.get(lang_value, 1))]

    results_sort_mode = request.args.get("sort_mode") or display_pref("RESULTS_SORT_MODE")
    per_page = results_per_page(request.args.get("per_page") or display_pref("MAX_SEARCH_RESULTS"))
    page = results_page_number(request.args.get("page"))
    params = {
        "tor[sortType]": mam_sort_type_for_results_sort_mode(results_sort_mode),
        "perpage": per_page,
        "thumbnail": "true",
        "dlLink": "true",
        "tor[browse_lang][]": lang_ids,
        "tor[searchType]": request.args.get("searchType", "all"),
        "isbn": "true", "description": "true", "mediaInfo": "true"
    }
    if page > 1:
        params["tor[startNumber]"] = (page - 1) * per_page  # MAM reads the offset inside tor[]
    srch_in_fields = {
        "title": title_on, "author": author_on, "narrator": narrator_on,
        "series": series_on, "description": description_on,
        "tags": tags_on, "filenames": filenames_on,
    }
    for field, enabled in srch_in_fields.items():
        if enabled:
            params[f"tor[srchIn][{field}]"] = "true"
    # One torrent by its info hash (e.g. opening an unsatisfied torrent): MAM's tor[hash]
    # finds exactly that torrent, whatever the other filters say, so the text is left out.
    torrent_hash = request.args.get("hash", "").strip().lower()
    if INFO_HASH_RE.fullmatch(torrent_hash):
        params["tor[hash]"] = torrent_hash
    elif query:
        search_text = query
        if author_on:
            author_variant = build_author_initials_variant(query)
            if author_variant:
                quoted_variant = author_variant.replace('"', '').strip()
                if quoted_variant:
                    search_text = f"({query} | \"{quoted_variant}\")"
        params["tor[text]"] = search_text
    main_cats = [m for m in request.args.getlist("main_cat") if m]
    if not main_cats:
        main_cats = [m for m in request.args.getlist("media_type") if m]
    if main_cats and "all" not in main_cats:
        params["tor[main_cat][]"] = list(dict.fromkeys(main_cats))

    if search_scope := request.args.get("search_scope"):
        params["tor[searchIn]"] = search_scope

    if category_ids := get_nonempty_list("category_ids") or get_nonempty_list("category_ids[]"):
        params["tor[cat][]"] = category_ids

    if flag_ids := get_nonempty_list("flag_ids") or get_nonempty_list("flag_ids[]"):
        params["tor[browseFlags][]"] = flag_ids
        params["tor[browseFlagsHideVsShow]"] = request.args.get("flags_mode", "0")
    if hidden_flags := content_limits(searcher_account)["hide_flags"]:
        # An administrator's content limits: MAM leaves those books out. MAM has one
        # hide-or-require mode, so a search requiring flags loses that filter here.
        wanted = params.get("tor[browseFlags][]") if params.get("tor[browseFlagsHideVsShow]") == "0" else []
        params["tor[browseFlags][]"] = sorted({str(f) for f in (wanted or [])} | {str(f) for f in hidden_flags}, key=int)
        params["tor[browseFlagsHideVsShow]"] = "0"

    if start_date := request.args.get("start_date"):
        params["tor[startDate]"] = start_date
    if end_date := request.args.get("end_date"):
        params["tor[endDate]"] = end_date

    min_size = request.args.get("min_size")
    max_size = request.args.get("max_size")
    if min_size:
        params["tor[minSize]"] = min_size
    if max_size:
        params["tor[maxSize]"] = max_size
    if (min_size or max_size) and (size_unit := request.args.get("size_unit")):
        params["tor[unit]"] = size_unit

    stat_mappings = {
        "min_seeders": "tor[minSeeders]",
        "max_seeders": "tor[maxSeeders]",
        "min_leechers": "tor[minLeechers]",
        "max_leechers": "tor[maxLeechers]",
        "min_snatched": "tor[minSnatched]",
        "max_snatched": "tor[maxSnatched]"
    }
    for arg_name, tor_name in stat_mappings.items():
        if value := request.args.get(arg_name):
            params[tor_name] = value

    headers = {"Cookie": "; ".join([f"{k}={v}" for k, v in mam_session_cookies.items()])}
    try:
        response = await request_mam(
            "GET",
            f"{app.config['MAM_API_URL']}/tor/js/loadSearchJSONbasic.php",
            params=params,
            headers=headers,
            # Sorting large result sets upstream can exceed the shared 15s
            # read timeout. Keep the longer wait limited to search requests.
            timeout=Timeout(connect=5.0, read=60.0, write=15.0, pool=None),
        )
        response.raise_for_status()
        json_data = response.json()
        results = json_data.get("data", [])
        # MAM's count of every match. "total" can be just this page's count, so it only
        # counts when it's bigger than the page; without either, the pager guesses.
        found = None
        for key in ("found", "total"):
            try:
                count = int(json_data.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if count > (0 if key == "found" else len(results)):
                found = count
                break

        # --- STEP 1: Rank Results FIRST ---
        # We must rank BEFORE cleaning because rank_results expects raw JSON strings
        ranked = rank_results(results)

        base_dl_url = f"{app.config['MAM_API_URL']}/tor/download.php/"

        # --- STEP 2: Clean Data for Display ---
        # Now we decode HTML entities and fix formatting on the sorted list
        for item in ranked:
            # 1. Handle Download Links
            # MAM rejects the link with "Invalid download link: missing tid"
            # unless the torrent id is passed as a query param.
            dl_hash = item.get('dl')
            torrent_id = item.get('id')
            item['download_link'] = build_mam_download_link(
                base_dl_url,
                dl_hash,
                torrent_id,
            )

            # 2. Handle Thumbnails
            if not item.get('thumbnail'):
                if item.get('id'):
                    item['thumbnail'] = f"https://cdn.myanonamouse.net/t/p/small/{item['id']}.webp"
                    item["has_mam_cover"] = True
                else:
                    cat = item.get('category', '')
                    item['thumbnail'] = f"https://static.myanonamouse.net/pic/cats/3/{cat}.png"
                    item["has_mam_cover"] = False
            else:
                item["has_mam_cover"] = True

            # 3. Decode Metadata (Author, Narrator, Series)
            # Note: rank_results may have already partially parsed these into strings.
            # parse_mam_metadata handles both JSON strings AND plain strings safely.
            item['author_info'] = parse_mam_metadata(item.get('author_info', ''))
            item['narrator_info'] = parse_mam_metadata(item.get('narrator_info', ''))

            # Overwrite series_display with our cleaner, HTML-decoded version
            item['series_display'] = parse_mam_metadata(item.get('series_info', ''), is_series=True)

            # Carry the server-evaluated VIP entitlement into the download payload so
            # the download route does not spend a wedge on VIP Freeleech torrents.
            item['vip_freeleech'] = int(
                coerce_bool(item.get('fl_vip'), False) and is_vip_active
            )

            language_id = str(item.get("language", "")).strip()
            language_name = LANGUAGE_BY_ID.get(language_id)
            if not language_name:
                language_name = item.get("lang_code") or item.get("language") or "Unknown"
            item["language_name"] = language_name
            remember_search_result(item, vip_active=is_vip_active)

        # ... Rest of your function ...
        client_status_data = await torrent_client.get_status() if torrent_client else {"status": "error"}
        client_connected = client_status_data.get("status") == "success"
        categories = await torrent_client.get_categories() if client_connected else {}

        mid_to_hash = {}
        if client_connected and torrent_client:
            try:
                all_torrents = await torrent_client.get_torrents_with_metadata()
                for torrent in all_torrents:
                    comment = torrent.get('comment', '')
                    if comment:
                        mid_match = re.search(r'MID=(\d+)', comment)
                        if mid_match:
                            mid = mid_match.group(1)
                            torrent_hash = torrent.get('hash', '')
                            if torrent_hash:
                                mid_to_hash[mid] = torrent_hash
            except Exception as e:
                app.logger.warning(f"Failed to fetch torrents with metadata: {e}")

        for item in ranked:
            item_id = str(item.get('id', ''))
            if item_id in mid_to_hash:
                item['my_snatched'] = 1

        metadata = load_database()
        for item in ranked:
            if item.get('my_snatched') == 1:
                item_id = str(item.get('id', ''))
                torrent_hash = mid_to_hash.get(item_id)
                if torrent_hash and torrent_hash not in metadata:
                    metadata[torrent_hash] = {
                        "mid": item_id,
                        "author": item.get('author_info', ''),
                        "title": item.get('title', ''),
                        "added_on": datetime.now().isoformat(),
                        "status": "unknown",
                        "retry_count": 0,
                        "narrator": item.get("narrator_info", ""),
                        "series_info": item.get('series_display', ''),
                        "category": get_category_name(item.get('main_cat', '')),
                        "download_link": item.get('download_link', '')
                    }

        if any(item.get('my_snatched') == 1 for item in ranked):
            save_database(metadata)

        display_results = ranked
        if hide_downloaded:
            display_results = [
                item for item in ranked
                if str(item.get('my_snatched', 0)) != "1"
            ]

        if has_content_limits(searcher_account):
            display_results = [item for item in display_results if not content_blocked(searcher_account, item)]
        if guest_without_status:
            # Don't tell guests what this account has already downloaded.
            display_results = [{**item, "my_snatched": 0} for item in display_results]
        withhold_download_links(display_results, accounts.current_account_or_none())

        search_duration_ms = (time.monotonic() - search_started_at) * 1000
        app.logger.info(
            f"[SEARCH] results={len(display_results)} query_len={len(query)} "
            f"scope={params.get('tor[searchIn]', 'torrents')} duration_ms={search_duration_ms:.1f}"
        )

        rendered_results = await render_template(
            "partials/results.html",
            results=display_results,
            search_id=search_id,
            search_query=query,
            pager=results_pager(page, per_page, found, len(ranked)),
            HARDCOVER_ENRICHMENT_ACTIVE=hardcover_enrichment_is_active(),
            CLIENT_STATUS="CONNECTED" if client_connected else "NOT CONNECTED",
            categories=categories,
            TORRENT_CLIENT_CATEGORY=app.config.get("TORRENT_CLIENT_CATEGORY", ""),
            DESTINATION_PATHS=app.config.get("DESTINATION_PATHS", FALLBACK_CONFIG["DESTINATION_PATHS"]),
            TYPE_SPECIFIC_TORRENT_CATEGORIES=app.config.get(
                "TYPE_SPECIFIC_TORRENT_CATEGORIES",
                FALLBACK_CONFIG["TYPE_SPECIFIC_TORRENT_CATEGORIES"],
            ),
            IS_VIP_ACTIVE=is_vip_active,
            RESULTS_DISPLAY_FIELDS=display_pref("RESULTS_DISPLAY_FIELDS"),
        )
        if display_results and hardcover_enrichment_is_active():
            searcher = accounts.current_account_or_none() or {}
            hardcover_token, hardcover_personal = viewer_hardcover_token(searcher)
            initialize_hardcover_enrichment_batch(
                search_id,
                copy.deepcopy(display_results),
                token=hardcover_token,
                personal=hardcover_personal,
                owner_user_id=searcher.get("id"),
            )
        return rendered_results
    except Exception as e:
        error_message = format_mam_search_error(e)
        app.logger.error(
            f"[SEARCH] Failed query_len={len(query)}: {error_message}",
            exc_info=True,
        )
        return await render_template(
            "partials/results.html",
            error_message=error_message,
            DESTINATION_PATHS=app.config.get("DESTINATION_PATHS", FALLBACK_CONFIG["DESTINATION_PATHS"]),
            TORRENT_CLIENT_CATEGORY=app.config.get("TORRENT_CLIENT_CATEGORY", ""),
            TYPE_SPECIFIC_TORRENT_CATEGORIES=app.config.get(
                "TYPE_SPECIFIC_TORRENT_CATEGORIES",
                FALLBACK_CONFIG["TYPE_SPECIFIC_TORRENT_CATEGORIES"],
            ),
            RESULTS_DISPLAY_FIELDS=display_pref("RESULTS_DISPLAY_FIELDS"),
        )

@app.route("/")
async def index():
    # Determine display name dynamically from the class
    c_type = app.config.get("TORRENT_CLIENT_TYPE", "qbittorrent")
    display_name = get_client_display_name(c_type)
    
    # NEW: Get list of all registered clients
    available_clients = get_available_clients()

    # Fetch categories for the modal
    categories = {}
    if torrent_client and has_capability(accounts.current_account_or_none(), CAP_STATUS):
        try:
            status = await torrent_client.get_status()
            if status.get("status") == "success":
                categories = await torrent_client.get_categories()
        except Exception:
            pass

    language_choices = sorted(language_dict.items(), key=lambda item: item[0].lower())
    hardcover_client, hardcover_personal = viewer_hardcover_client()
    if hardcover_client is not None and hardcover_personal:
        app.add_background_task(preload_hardcover_user_book_cache, hardcover_client)

    return await render_template(
        "index.html",
        CLIENT_DISPLAY_NAME=display_name,
        AVAILABLE_CLIENTS=available_clients,  # Pass the list here
        categories=categories,
        AUTO_ORGANIZE_MEDIA_TYPES=AUTO_ORGANIZE_MEDIA_TYPES,
        LANGUAGE_CHOICES=language_choices,
        LANGUAGE_MAP=language_dict,
        DEFAULT_LANGUAGE_ID=language_dict.get("English", 1),
        MAM_SORTED_RESULT_MODES=sorted(MAM_SORT_TYPES_BY_RESULTS_SORT_MODE),
        RESULTS_PER_PAGE_CHOICES=sorted({*RESULTS_PER_PAGE_CHOICES, results_per_page(display_pref("MAX_SEARCH_RESULTS"))}),
        **template_config()
    )
    

async def cleanup_cache_task():
    """Deletes files in the cache directory older than 30 days and enforces size limit."""
    max_age = 30 * 24 * 60 * 60  # 30 days in seconds
    
    while True:
        try:
            now = time.time()
            cutoff = now - max_age
            
            if os.path.exists(THUMB_CACHE_DIR):
                # Get all files with their stats
                file_stats = []
                for filename in os.listdir(THUMB_CACHE_DIR):
                    filepath = os.path.join(THUMB_CACHE_DIR, filename)
                    if os.path.isfile(filepath):
                        stat = os.stat(filepath)
                        file_stats.append({
                            'path': filepath,
                            'mtime': stat.st_mtime,
                            'size': stat.st_size
                        })
                
                # 1. Delete files older than 30 days
                files_deleted_age = 0
                for file_info in file_stats[:]:
                    if file_info['mtime'] < cutoff:
                        try:
                            os.remove(file_info['path'])
                            file_stats.remove(file_info)
                            files_deleted_age += 1
                        except Exception as e:
                            app.logger.warning(f"Failed to delete old cache file {file_info['path']}: {e}")
                
                if files_deleted_age > 0:
                    app.logger.info(f"[CACHE-CLEANUP] Deleted {files_deleted_age} files older than 30 days")
                
                # 2. Enforce size limit by deleting oldest files first
                # --- FIX START ---
                try:
                    limit_mb = int(app.config.get("THUMBNAIL_CACHE_MAX_SIZE_MB", 500))
                except ValueError:
                    limit_mb = 500 # Fallback if config is malformed
                
                max_size_bytes = limit_mb * 1024 * 1024
                # --- FIX END ---

                total_size = sum(f['size'] for f in file_stats)
                
                if total_size > max_size_bytes:
                    # Sort by modification time (oldest first)
                    file_stats.sort(key=lambda x: x['mtime'])
                    
                    files_deleted_size = 0
                    while total_size > max_size_bytes and file_stats:
                        oldest = file_stats.pop(0)
                        try:
                            os.remove(oldest['path'])
                            total_size -= oldest['size']
                            files_deleted_size += 1
                        except Exception as e:
                            app.logger.warning(f"Failed to delete cache file for size limit {oldest['path']}: {e}")
                    
                    if files_deleted_size > 0:
                        app.logger.info(f"[CACHE-CLEANUP] Deleted {files_deleted_size} oldest files to enforce {limit_mb}MB size limit (freed {(sum(f['size'] for f in file_stats[:files_deleted_size]) / 1024 / 1024):.2f} MB)")
                            
        except Exception as e:
            app.logger.error(f"Error during cache cleanup: {e}")
        
        # Sleep for 24 hours before checking again
        await asyncio.sleep(86400)

@app.route('/system/public_ip')
async def get_public_ip():
    """
    Fetches the backend's public IP address.
    """
    route_mode = str(request.args.get("route", "direct") or "direct").strip().lower()
    use_mam_route = route_mode == "mam"

    def extract_ip(raw_text):
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError:
            payload = None

        candidates = []
        if isinstance(payload, dict):
            candidates.extend(payload.get(key) for key in ("clientIp", "ip", "origin"))
        candidates.append(raw_text)

        for candidate in candidates:
            if not candidate:
                continue
            for token in re.split(r"[\s,]+", str(candidate).strip()):
                token = token.strip().strip("[]")
                if not token:
                    continue
                try:
                    return str(ipaddress.ip_address(token))
                except ValueError:
                    continue

        return None

    resolvers = [
        ("icanhazip.com", "https://icanhazip.com"),
        ("api.ipify.org", "https://api.ipify.org"),
        ("ifconfig.me", "https://ifconfig.me/ip"),
    ]
    resolver_errors: list[str] = []

    try:
        for resolver_name, resolver_url in resolvers:
            try:
                response = await request_with_optional_proxy(
                    "GET",
                    resolver_url,
                    force_proxy=use_mam_route,
                    force_direct=not use_mam_route,
                    allow_fallback=not use_mam_route,
                    headers={"Accept": "application/json, text/plain;q=0.9, */*;q=0.8"},
                    timeout=5.0,
                )
                response.raise_for_status()

                resolved_ip = extract_ip(response.text)
                if resolved_ip:
                    return jsonify({
                        'ip': resolved_ip,
                        'route': 'mam' if use_mam_route else 'direct',
                        'proxy_status': build_mam_proxy_status_payload(),
                    })

                app.logger.warning(
                    f"Public IP resolver {resolver_name} returned an unusable response"
                )
                resolver_errors.append(f"{resolver_name}: unusable response")
            except Exception as resolver_error:
                error_text = f"{resolver_name}: {resolver_error}"
                resolver_errors.append(error_text)
                app.logger.warning(
                    f"Public IP resolver {resolver_name} failed: {resolver_error}"
                )
    except Exception as e:
        app.logger.error(f"Failed to fetch public IP: {e}")

    app.logger.error("Failed to fetch public IP from all configured resolvers")
    return jsonify({
        'error': 'Could not fetch IP',
        'resolver_errors': resolver_errors,
        'route': 'mam' if use_mam_route else 'direct',
        'proxy_status': build_mam_proxy_status_payload(),
    }), 500
    
FETCH_SEMAPHORE = asyncio.Semaphore(200)

@app.route("/proxy_thumbnail")
async def proxy_thumbnail():
    url = request.args.get("url")
    if not url or UPSTREAM_CLIENT is None: return "Error", 400
    member_limits = not accounts.is_admin()
    if member_limits and not thumbnail_url_allowed_for_member(url):
        return "Error", 400
    
    cache_enabled = app.config.get("ENABLE_FILESYSTEM_THUMBNAIL_CACHE", True)
    
    # --- Cache Read ---
    # We cache based on the REQUESTED url (the one with the '0' timestamp).
    # The content stored will be the final image.
    cache_key = hashlib.md5(url.encode()).hexdigest()
    cache_path = os.path.join(THUMB_CACHE_DIR, cache_key)
    
    if cache_enabled:
        os.makedirs(THUMB_CACHE_DIR, exist_ok=True)
        if os.path.exists(cache_path):
            if time.time() - os.path.getmtime(cache_path) < 2592000:
                response = await send_file(cache_path)
                response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
                response.headers["X-mousesearch-Cache-Status"] = "HIT"
                return response
            
    # --- Upstream Fetch with Manual Redirect Handling ---
    await ensure_mam_session_cookie()
    fwd_headers = {h: request.headers.get(h) for h in ("If-None-Match", "If-Modified-Since", "Range") if request.headers.get(h)}
    
    async with FETCH_SEMAPHORE:
        # We allow up to 3 redirects manually to ensure we attach cookies every time
        redirect_count = 0
        current_url = url
        
        while redirect_count < 3:
            if member_limits and not thumbnail_url_allowed_for_member(current_url):
                return "Error", 400
            # Disable auto-follow so we can inspect the headers ourselves.
            # MAM cookies are only attached on MAM hosts, at every hop.
            r = await send_mam_stream(
                "GET",
                current_url,
                headers=fwd_headers,
                cookies=mam_session_cookies if is_mam_host(current_url) else None,
                follow_redirects=False,
            )
            
            if r.status_code in (301, 302, 303, 307, 308):
                await r.aclose() # Close the stream for the redirect response
                redirect_loc = r.headers.get('Location')
                if not redirect_loc:
                    break # Should not happen on valid redirect
                
                # Handle relative redirects if necessary (though MAM usually sends absolute)
                if redirect_loc.startswith('/'):
                    from urllib.parse import urljoin
                    current_url = urljoin(current_url, redirect_loc)
                else:
                    current_url = redirect_loc
                    
                redirect_count += 1
                continue # Loop again with new URL and FRESH cookies
            else:
                # We found the final destination (200 OK or 404, etc)
                break

        # --- Process Final Response (Standard Logic) ---
        passthrough = {h: r.headers.get(h) for h in ("Content-Type", "Content-Length", "Cache-Control", "ETag", "Last-Modified", "Accept-Ranges", "Content-Range") if r.headers.get(h)}
        passthrough.setdefault("Cache-Control", "public, max-age=31536000, immutable")
        
        if r.status_code == 304:
            await r.aclose()
            return Response(status=304, headers=passthrough)
            
        async def body():
            temp_path = cache_path + ".tmp"
            should_cache = cache_enabled and r.status_code == 200
            try:
                file_handle = open(temp_path, 'wb') if should_cache else None
                
                async for chunk in r.aiter_bytes(): 
                    if file_handle: file_handle.write(chunk)
                    yield chunk
                
                if file_handle:
                    file_handle.close()
                    os.rename(temp_path, cache_path)
            except Exception:
                if should_cache and os.path.exists(temp_path): 
                    os.remove(temp_path)
                raise
            finally: 
                await r.aclose()

        response = Response(body(), status=r.status_code, headers=passthrough)
        response.headers["X-mousesearch-Cache-Status"] = "MISS" if cache_enabled else "DISABLED"
        return response

@app.route("/api/settings", methods=["GET", "POST"])
async def api_settings():
    if request.method == "GET":
        env_values = read_env_values()
        default_template = env_values.get("DEFAULT_RELATIVE_PATH_TEMPLATE") or FALLBACK_CONFIG["REL_PATH_TEMPLATE"]
        return jsonify({
            "DEFAULT_RELATIVE_PATH_TEMPLATE": default_template,
            "REL_PATH_TEMPLATE": app.config.get("REL_PATH_TEMPLATE", FALLBACK_CONFIG["REL_PATH_TEMPLATE"])
        })

    payload = await request.get_json(silent=True) or {}
    # Blank is a real choice (no subfolder), so only a missing value is an error.
    template_value = payload.get("DEFAULT_RELATIVE_PATH_TEMPLATE")
    if template_value is None:
        template_value = payload.get("REL_PATH_TEMPLATE")
    if template_value is None:
        return jsonify({"status": "error", "message": "Missing DEFAULT_RELATIVE_PATH_TEMPLATE"}), 400

    update_env_value("DEFAULT_RELATIVE_PATH_TEMPLATE", template_value)
    os.environ["DEFAULT_RELATIVE_PATH_TEMPLATE"] = str(template_value)

    config_to_update = app.config.copy()
    config_to_update["REL_PATH_TEMPLATE"] = template_value
    save_config(config_to_update)
    await load_new_app_config()

    return jsonify({
        "status": "success",
        "DEFAULT_RELATIVE_PATH_TEMPLATE": template_value
    })

@app.route("/update_settings", methods=["POST"])
async def update_settings():
    form = await request.form
    config_to_update = app.config.copy()
    previous_mam_id = normalize_mam_cookie_value(app.config.get("MAM_ID"))
    boolean_fields = {
        "AUTO_ORGANIZE_ON_ADD",
        "AUTO_ORGANIZE_ON_SCHEDULE",
        "AUTO_ORGANIZE_USE_COPY",
        "AUTO_ORGANIZE_SAVE_COVER",
        "HAPTICS_ENABLED",
        "HARDCOVER_ENRICHMENT_ENABLED",
        "ENABLE_DYNAMIC_IP_UPDATE",
        "MAM_PROXY_ENABLED",
        "MAM_PROXY_ONLY",
        "MAM_PROXY_FALLBACK_DIRECT",
        "AUTO_BUY_VIP",
        "AUTO_BUY_UPLOAD_ON_RATIO",
        "AUTO_BUY_UPLOAD_ON_BUFFER",
        "AUTO_BUY_UPLOAD_ON_BONUS",
        "BLOCK_DOWNLOAD_ON_LOW_BUFFER",
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD",
        "AUTO_BUY_PERSONAL_FL_ON_DOWNLOAD_MIN_SIZE_ENABLED",
        "WATCHES_ENABLED",
        "WATCHES_ALLOW_WEDGES",
        "WATCHES_ALLOW_USERS",
        "KINDLE_ENABLED",
        "KINDLE_AUTO_SEND",
    }
    for key in FALLBACK_CONFIG.keys():
        if key in accounts.CONFIG_DEFAULTS:
            continue  # sign-in settings are saved through /api/auth/settings
        if key in USER_PREF_KEYS and accounts.auth_enabled():
            continue  # each person's own choice (Profile); the shared default is copied from there
        if key in boolean_fields: config_to_update[key] = key in form
        elif key in form: config_to_update[key] = form[key]

    raw_dest_paths = form.getlist("extra_dest_paths[]")
    raw_dest_defaults = form.getlist("extra_dest_defaults[]")
    destination_rows = []
    for i, raw_path in enumerate(raw_dest_paths):
        path = str(raw_path or "").strip()
        if not path:
            continue
        default_main_cat = str(raw_dest_defaults[i] if i < len(raw_dest_defaults) else "").strip()
        destination_rows.append({
            "path": path,
            "default_main_cat": default_main_cat,
            "default_torrent_category": "",
        })

    default_path = str(config_to_update.get("ORGANIZED_PATH", FALLBACK_CONFIG["ORGANIZED_PATH"]) or "").strip() or FALLBACK_CONFIG["ORGANIZED_PATH"]
    normalized_extras = normalize_destination_paths(destination_rows, default_path)
    normalized_destinations = [{"path": default_path, "default_main_cat": "", "default_torrent_category": ""}] + [
        row for row in normalized_extras
        if row.get("path") != default_path
        or row.get("default_main_cat")
    ]
    config_to_update["DESTINATION_PATHS"] = normalized_destinations
    config_to_update["ORGANIZED_PATH"] = normalized_destinations[0]["path"]

    raw_type_category_defaults = form.getlist("type_category_defaults[]")
    raw_type_category_values = form.getlist("type_category_values[]")
    type_category_rows = []
    for i, raw_default in enumerate(raw_type_category_defaults):
        default_main_cat = str(raw_default or "").strip()
        default_torrent_category = str(raw_type_category_values[i] if i < len(raw_type_category_values) else "").strip()
        if not default_main_cat or not default_torrent_category:
            continue
        type_category_rows.append({
            "default_main_cat": default_main_cat,
            "default_torrent_category": default_torrent_category,
        })

    config_to_update["TYPE_SPECIFIC_TORRENT_CATEGORIES"] = normalize_type_specific_torrent_categories(
        type_category_rows,
        normalized_destinations,
    )

    # One JSON blob per category block. A block has optional fields and a checkbox,
    # and unchecked checkboxes are simply absent from a form post -- parallel arrays
    # would silently misalign, so each block submits as a single value instead.
    category_override_rows = []
    for raw_block in form.getlist("category_override_blocks[]"):
        try:
            parsed = json.loads(raw_block)
        except (json.JSONDecodeError, TypeError):
            app.logger.warning("Ignoring malformed category override block in settings post.")
            continue
        if isinstance(parsed, dict):
            category_override_rows.append(parsed)
    config_to_update["CATEGORY_OVERRIDES"] = normalize_category_overrides(category_override_rows)

    if form.get("TORRENT_CLIENT_PASSWORD"): config_to_update["TORRENT_CLIENT_PASSWORD"] = form.get("TORRENT_CLIENT_PASSWORD")
    next_mam_id = normalize_mam_cookie_value(config_to_update.get("MAM_ID"))
    if next_mam_id != previous_mam_id:
        invalidate_dynamic_ip_state("MAM session cookie changed")
    save_config(config_to_update)
    await load_new_app_config()
    if app.config.get("ENABLE_DYNAMIC_IP_UPDATE"):
        interval_seconds = int(
            app.config.get(
                "DYNAMIC_IP_CHECK_INTERVAL_SECONDS",
                FALLBACK_CONFIG["DYNAMIC_IP_CHECK_INTERVAL_SECONDS"],
            )
        )
        misfire_grace_seconds = max(1, int(interval_seconds * 0.8))
        scheduler.add_job(
            check_and_update_ip,
            'interval',
            seconds=interval_seconds,
            id='ip_check_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )
        scheduler.add_job(
            id='manual_ip_update_job',
            func=check_and_update_ip,
            trigger='date',
            run_date=datetime.now() + timedelta(seconds=2),
            replace_existing=True,
        )
    else:
        for job_id in ('ip_check_job', 'initial_ip_check_job', 'manual_ip_update_job'):
            try:
                scheduler.remove_job(job_id)
            except:
                pass
    
    # Update VIP auto-buy scheduler based on new settings
    if app.config.get("AUTO_BUY_VIP"):
        interval_hours = int(app.config.get("AUTO_BUY_VIP_INTERVAL_HOURS", 24))
        misfire_grace_seconds = max(1, int(interval_hours * 3600 * 0.8))
        scheduler.add_job(
            auto_buy_vip,
            'interval',
            hours=interval_hours,
            id='vip_buy_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )
    else:
        # Remove the job if disabled
        try:
            scheduler.remove_job('vip_buy_job')
        except:
            pass
    
    # Update upload credit auto-buy scheduler based on new settings
    if (app.config.get("AUTO_BUY_UPLOAD_ON_RATIO")
            or app.config.get("AUTO_BUY_UPLOAD_ON_BUFFER")
            or app.config.get("AUTO_BUY_UPLOAD_ON_BONUS")):
        interval_hours = int(app.config.get("AUTO_BUY_UPLOAD_CHECK_INTERVAL_HOURS", 6))
        misfire_grace_seconds = max(1, int(interval_hours * 3600 * 0.8))
        scheduler.add_job(
            check_and_buy_upload,
            'interval',
            hours=interval_hours,
            id='upload_check_job',
            replace_existing=True,
            misfire_grace_time=misfire_grace_seconds,
        )
    else:
        # Remove the job if disabled
        try:
            scheduler.remove_job('upload_check_job')
        except:
            pass

    # Update the auto-organize safety net based on new settings. Without this the
    # job was only ever registered during startup(), so toggling the setting in the
    # UI did nothing until the app was restarted (issue #41).
    if app.config.get("AUTO_ORGANIZE_ON_SCHEDULE"):
        organize_hours = int(app.config.get("AUTO_ORGANIZE_INTERVAL_HOURS", 1) or 1)
        scheduler.add_job(
            check_for_unorganized_torrents,
            'interval',
            hours=organize_hours,
            id='organize_safety_net_job',
            replace_existing=True,
            misfire_grace_time=max(1, int(organize_hours * 3600 * 0.8)),
        )
        app.logger.info(f"Auto-organize safety net scheduled every {organize_hours}h.")
    else:
        try:
            scheduler.remove_job('organize_safety_net_job')
            app.logger.info("Auto-organize safety net disabled.")
        except:
            pass

    sync_watches_scheduler_job()

    # Get the new display name from the source of truth
    new_type = config_to_update.get("TORRENT_CLIENT_TYPE")
    display_name = get_client_display_name(new_type)

    return jsonify({
        "status": "success", 
        "message": "Settings updated!",
        "client_display_name": display_name,
        "proxy_status": build_mam_proxy_status_payload(),
    })

@app.route("/update_result_display_fields", methods=["POST"])
async def update_result_display_fields():
    payload = await request.get_json(silent=True) or {}
    fields = payload.get("fields")
    if fields is None:
        return jsonify({"status": "error", "message": "Missing fields."}), 400

    normalized = normalize_result_display_fields(fields, [])
    if save_display_pref("RESULTS_DISPLAY_FIELDS", normalized):
        return jsonify({"status": "success", "fields": normalized})
    config_to_update = app.config.copy()
    config_to_update["RESULTS_DISPLAY_FIELDS"] = normalized
    save_config(config_to_update)
    app.config["RESULTS_DISPLAY_FIELDS"] = normalized
    return jsonify({"status": "success", "fields": normalized})


@app.route("/update_results_sort_mode", methods=["POST"])
async def update_results_sort_mode():
    payload = await request.get_json(silent=True) or {}
    requested_sort_mode = str(payload.get("sort_mode") or "").strip()
    if requested_sort_mode not in RESULTS_SORT_MODES:
        return jsonify({"status": "error", "message": "Invalid results sort mode."}), 400

    if save_display_pref("RESULTS_SORT_MODE", requested_sort_mode):
        return jsonify({"status": "success", "sort_mode": requested_sort_mode})
    config_to_update = app.config.copy()
    config_to_update["RESULTS_SORT_MODE"] = requested_sort_mode
    save_config(config_to_update)
    app.config["RESULTS_SORT_MODE"] = requested_sort_mode
    return jsonify({"status": "success", "sort_mode": requested_sort_mode})


@app.route("/update_results_per_page", methods=["POST"])
async def update_results_per_page():
    payload = await request.get_json(silent=True) or {}
    try:
        per_page = int(payload.get("per_page"))
    except (TypeError, ValueError):
        per_page = 0
    if not 1 <= per_page <= RESULTS_PER_PAGE_MAX:
        return jsonify({"status": "error", "message": "Invalid number of results per page."}), 400
    if save_display_pref("MAX_SEARCH_RESULTS", per_page):
        return jsonify({"status": "success", "per_page": per_page})
    config_to_update = app.config.copy()
    config_to_update["MAX_SEARCH_RESULTS"] = per_page
    save_config(config_to_update)
    app.config["MAX_SEARCH_RESULTS"] = per_page
    return jsonify({"status": "success", "per_page": per_page})


@app.route("/update_default_search_filters", methods=["POST"])
async def update_default_search_filters():
    payload = await request.get_json(silent=True) or {}
    filters = payload.get("filters")
    if filters is None:
        return jsonify({"status": "error", "message": "Missing filters."}), 400

    normalized = normalize_search_filter_defaults(filters)
    if save_display_pref("SEARCH_FILTER_DEFAULTS", normalized):
        return jsonify({"status": "success", "message": "Default filters saved.", "filters": normalized})
    config_to_update = app.config.copy()
    config_to_update["SEARCH_FILTER_DEFAULTS"] = normalized
    save_config(config_to_update)
    app.config["SEARCH_FILTER_DEFAULTS"] = normalized

    return jsonify({
        "status": "success",
        "message": "Default filters saved.",
        "filters": normalized
    })


@app.route("/api/users/download-targets", methods=["GET"])
async def user_download_targets():
    """Choices for an administrator setting where a user's downloads go."""
    categories = []
    if torrent_client:
        try:
            categories = sorted(str(name) for name in (await torrent_client.get_categories() or {}))
        except Exception as e:
            app.logger.warning(f"[ACCOUNTS] Couldn't list torrent client categories: {e}")
    return jsonify({
        "categories": categories,
        "destinations": destination_roots(),
        "types": [
            {"id": main_cat, "label": label, "category": default_client_category(main_cat),
             "destination": get_organized_destination_root({"main_cat": main_cat})}
            for main_cat, label in MAM_MEDIA_TYPE_LABELS.items()
        ],
    })


@app.route("/api/users/<int:user_id>/download-defaults", methods=["PUT"])
async def set_user_download_defaults(user_id: int):
    payload = await request.get_json(silent=True) or {}
    try:
        defaults = account_store.set_download_defaults(user_id, payload.get("download_defaults") or {},
                                                       destinations=destination_roots())
    except account_store.AccountError as e:
        return jsonify({"status": "error", "message": str(e)}), 404 if "not found" in str(e) else 400
    return jsonify({"status": "success", "download_defaults": defaults})


@app.route("/api/account/prefs/default", methods=["POST"])
async def make_prefs_default():
    """An administrator's display choices become the default for everyone who hasn't chosen their own."""
    account = accounts.current_account()
    prefs = {key: value for key, value in (account.get("prefs") or {}).items() if key in USER_PREF_KEYS}
    if not prefs:
        return jsonify({"status": "error", "message": "You haven't changed any display choices yet."}), 400
    config_to_update = app.config.copy()
    config_to_update.update(prefs)
    save_config(config_to_update)
    app.config.update(prefs)
    app.logger.info(f"[ACCOUNTS] {account.get('username')} made their display choices the default: {sorted(prefs)}")
    return jsonify({"status": "success", "message": "Your display choices are now the default for everyone else.",
                    "keys": sorted(prefs)})


# --- ORGANIZE LOGIC ---

def build_source_tree_snapshot(content_path: Path) -> tuple[tuple[str, int], ...] | None:
    """Return a deterministic snapshot of the current source files."""
    try:
        if not content_path.exists():
            return None

        if content_path.is_file():
            stat_result = content_path.stat()
            return ((content_path.name, int(stat_result.st_size)),)

        if not content_path.is_dir():
            return tuple()

        entries = []
        source_files = sorted(
            (path for path in content_path.rglob('*') if path.is_file()),
            key=lambda path: path.as_posix().casefold(),
        )
        for source_file in source_files:
            try:
                stat_result = source_file.stat()
            except FileNotFoundError:
                return None
            rel_path = source_file.relative_to(content_path).as_posix()
            entries.append((rel_path, int(stat_result.st_size)))
        return tuple(entries)
    except FileNotFoundError:
        return None


async def wait_for_stable_source_tree(
    content_path: Path,
    *,
    poll_interval_seconds: int = 2,
    max_wait_seconds: int = 30,
    required_stable_count: int = 2,
) -> tuple[bool, tuple[tuple[str, int], ...] | None]:
    """Wait until the source tree stops changing across consecutive polls."""
    deadline = time.monotonic() + max_wait_seconds
    previous_snapshot = None
    last_snapshot = None
    stable_count = 0

    while True:
        snapshot = build_source_tree_snapshot(content_path)
        last_snapshot = snapshot

        if snapshot and snapshot == previous_snapshot:
            stable_count += 1
        else:
            stable_count = 0

        previous_snapshot = snapshot

        if snapshot and stable_count >= required_stable_count:
            return True, snapshot

        if time.monotonic() >= deadline:
            return False, last_snapshot

        await asyncio.sleep(poll_interval_seconds)

# --- Two books, one file name ---

def same_file(source: Path, dest: Path) -> bool:
    """True when ``dest`` is ``source`` (a hard link) or a copy of it.

    A copy is judged by size and modification time (organizing copies with copy2, which keeps
    the time): reading both files in full would take long for large audiobooks.
    """
    try:
        if not dest.is_file():
            return False
        if os.path.samefile(source, dest):
            return True
        source_stat, dest_stat = source.stat(), dest.stat()
        # Within 2 s: some filesystems (FAT) keep times to 2 s.
        return source_stat.st_size == dest_stat.st_size and abs(source_stat.st_mtime - dest_stat.st_mtime) < 2
    except OSError:
        return False


def find_destination_clashes(snapshot, source_base: Path, dest_path: Path) -> list[str]:
    """Files of this book whose destination already holds something else, e.g. another book's
    01.mp3 when books share a folder."""
    return [
        rel for rel, _ in snapshot or ()
        if (dest_path / Path(rel)).exists()
        and not same_file(source_base / Path(rel), dest_path / Path(rel))
    ]


def organize_record(previous_entry: dict | None) -> dict:
    """What a new database entry for the same torrent keeps from the old one: where it was
    organized to, so organizing it again there isn't taken for a clash with another book."""
    previous_entry = previous_entry or {}
    if previous_entry.get("organized_to"):
        return {"organized_to": previous_entry["organized_to"]}
    if previous_entry.get("status") == "organized" or previous_entry.get("organized_before"):
        return {"organized_before": True}  # organized before folders were recorded
    return {}


def organizing_into_own_folder(torrent_meta: dict, dest_path: Path) -> bool:
    """This book was organized into ``dest_path`` before, so files there are its own copies
    (which a library app may have rewritten since)."""
    organized_to = torrent_meta.get("organized_to")
    if organized_to:
        return organized_to == str(dest_path)
    return bool(torrent_meta.get("organized_before"))


# --- Covers saved next to organized books ---

COVER_IMAGE_EXTENSIONS = ("jpg", "jpeg", "png", "webp", "gif")
COVER_MAX_BYTES = 20 * 1024 * 1024
POSTER_TYPE_EXTENSIONS = {
    "image/jpeg": "jpeg", "image/jpg": "jpg", "image/png": "png", "image/gif": "gif", "image/webp": "webp",
}


def mam_cover_url(torrent_id, poster_type) -> str | None:
    """MAM's large cover for a torrent, as the book details dialog shows it."""
    tid = str(torrent_id or "").strip()
    if not tid.isdigit() or int(tid) <= 0:
        return None
    ext = POSTER_TYPE_EXTENSIONS.get(str(poster_type or "").strip().lower(), "jpeg")
    # A '0' timestamp redirects to the newest version of the cover.
    return f"https://cdn.myanonamouse.net/t/p/0/large/{tid}.{ext}"


def image_extension(data: bytes) -> str | None:
    """The file extension for image bytes, judged by their contents rather than any header."""
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return None


async def fetch_mam_image(url: str) -> tuple[bytes, str] | None:
    """An image from MAM's CDN as (bytes, extension), sharing the cover cache the pages use."""
    cache_enabled = app.config.get("ENABLE_FILESYSTEM_THUMBNAIL_CACHE", True)
    cache_path = os.path.join(THUMB_CACHE_DIR, hashlib.md5(url.encode()).hexdigest())
    if cache_enabled and os.path.exists(cache_path) and time.time() - os.path.getmtime(cache_path) < 2592000:
        data = await asyncio.to_thread(Path(cache_path).read_bytes)
        ext = image_extension(data)
        if ext:
            return data, ext

    if UPSTREAM_CLIENT is None:
        return None
    await ensure_mam_session_cookie()
    async with FETCH_SEMAPHORE:
        current_url = url
        for _ in range(4):
            response = await send_mam_stream(
                "GET",
                current_url,
                cookies=mam_session_cookies if is_mam_host(current_url) else None,
                follow_redirects=False,
            )
            try:
                if response.status_code in (301, 302, 303, 307, 308):
                    location = response.headers.get("Location")
                    if not location:
                        return None
                    from urllib.parse import urljoin
                    current_url = urljoin(current_url, location)
                    continue
                if response.status_code != 200:
                    app.logger.info(f"[ORGANIZE] Cover not available ({response.status_code}): {current_url}")
                    return None
                chunks, size = [], 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > COVER_MAX_BYTES:
                        app.logger.info(f"[ORGANIZE] Cover larger than {COVER_MAX_BYTES} bytes, skipped: {current_url}")
                        return None
                    chunks.append(chunk)
            finally:
                await response.aclose()
            data = b"".join(chunks)
            ext = image_extension(data)
            if not ext:
                return None
            if cache_enabled:
                try:
                    os.makedirs(THUMB_CACHE_DIR, exist_ok=True)
                    temp_path = f"{cache_path}.tmp"
                    await asyncio.to_thread(Path(temp_path).write_bytes, data)
                    os.replace(temp_path, cache_path)
                except OSError as exc:
                    app.logger.debug(f"[ORGANIZE] Couldn't cache cover {url}: {exc}")
            return data, ext
    return None


async def save_organized_cover(dest_path: Path, torrent_meta: dict) -> Path | None:
    """Save MAM's cover as cover.<ext> in an organized book's folder. Never fails the organize."""
    try:
        if any((dest_path / f"cover.{ext}").exists() for ext in COVER_IMAGE_EXTENSIONS):
            return None  # one saved earlier, or the user's own
        url = mam_cover_url(torrent_meta.get("mid"), torrent_meta.get("poster_type"))
        if not url:
            return None
        image = await fetch_mam_image(url)
        if not image:
            return None
        data, ext = image
        target = dest_path / f"cover.{ext}"
        temp_path = dest_path / f".cover.{ext}.tmp"
        await asyncio.to_thread(temp_path.write_bytes, data)
        os.replace(temp_path, target)
        app.logger.info(f"[ORGANIZE] Saved cover: {target}")
        return target
    except Exception as exc:
        app.logger.warning(f"[ORGANIZE] Couldn't save the cover for '{torrent_meta.get('title', 'Unknown')}': {exc}")
        return None


async def organize_toast(torrent_meta: dict, message: str, category: str, *, tell_owner: bool = False) -> None:
    """Organizing messages name server folders and other people's books, so they go to
    administrators; with ``tell_owner`` (it worked) also to whoever the book was for."""
    owner = download_owner(torrent_meta) if tell_owner else None
    await broadcast_toast(message, category, admins=True, user_ids={owner["id"]} if owner else None)


async def _perform_organization(hash_val: str, *, require_stable_source: bool = False) -> tuple[bool, str]:
    """
    Performs the file organization for a given torrent hash.

    Note:
        If the torrent metadata contains a 'custom_relative_path', it will be used as the destination path
        (relative to ORGANIZED_PATH), taking precedence over the default Author/Title folder generation.
        If 'custom_relative_path' is not set, the destination will default to ORGANIZED_PATH/Author/Title.
    """
    metadata = load_database()
    if hash_val not in metadata: return False, f"No metadata for hash {hash_val}."
    status = metadata[hash_val].get('status', 'pending')
    if status == 'organized': return True, f"Already organized: {hash_val}."
    if status == 'unknown': return True, f"Torrent {hash_val} is marked as unknown - skipping organization."
    
    if not torrent_client: return False, "Client not initialized."
    # Try to rely on session, fall back to explicit login
    try:
        info = await torrent_client.get_torrent_info(hash_val)
    except Exception as e:
        app.logger.warning(f"[ORGANIZE] Initial client fetch failed for {hash_val}: {e}. Attempting login.")
        await torrent_client.login()
        try:
            info = await torrent_client.get_torrent_info(hash_val)
        except Exception as e:
            app.logger.error(f"[ORGANIZE] Client fetch error for {hash_val}: {e}")
            return False, f"Client fetch error: {e}"

    if not info: return False, f"Torrent {hash_val} not found in client."
    
    content_path = resolve_local_content_path(app.config, info)
    if content_path is None:
        return False, f"Unable to resolve source path for torrent {hash_val}."
    torrent_meta = metadata[hash_val]

    # Optional per-media-type overrides of the global root / template / {Category} behaviour.
    override = get_category_override(torrent_meta.get('main_cat'))

    # Precedence: explicit per-download choice > category override > type path > global default.
    destination_root = get_organized_destination_root(torrent_meta)
    organized_path = Path(destination_root)

    # --- CHANGED LOGIC START ---
    if torrent_meta.get('custom_relative_path'):
        # Use user-defined path (strip leading slashes to ensure it stays relative)
        rel_path = torrent_meta['custom_relative_path'].strip('/\\')
        dest_path = organized_path / rel_path
    else:
        # No per-download path was chosen (the confirm modal only builds one when
        # AUTO_ORGANIZE_ON_ADD is on), so render the configured template here. An
        # override whose template switch is off (None) uses the global template.
        template = (override or {}).get('rel_path_template')
        if template is None:
            template = app.config.get("REL_PATH_TEMPLATE")
        if template is None:
            template = FALLBACK_CONFIG["REL_PATH_TEMPLATE"]
        template = str(template).strip()
        if template in ("", NO_SUBFOLDER_TEMPLATE):
            rel_path = ""  # a blank template: straight into the destination folder
        else:
            rel_path = build_relative_path_from_template(
                template, relative_path_tokens_from_metadata(torrent_meta)
            )
            # A template whose tokens are all empty for this book still gets a folder.
            if not rel_path:
                rel_path = str(Path(sanitize_filename(torrent_meta.get('author') or '')) / sanitize_filename(torrent_meta.get('title') or ''))
        dest_path = organized_path / rel_path
    # --- CHANGED LOGIC END ---

    # "." (a blank template chosen for one download) puts the files straight into the
    # destination folder, e.g. a Calibre auto-add folder.
    rel_parts = [part for part in str(rel_path).replace("\\", "/").split("/") if part not in ("", ".")]
    if ".." in rel_parts:
        app.logger.error(f"[ORGANIZE] Refusing a path that leaves the destination folder: {rel_path}")
        return False, f"Invalid relative path: {rel_path}"
    rel_path = "/".join(rel_parts)
    dest_path = organized_path / rel_path if rel_path else organized_path
    
    stable_snapshot = None
    if require_stable_source:
        source_ready, stable_snapshot = await wait_for_stable_source_tree(
            content_path,
            poll_interval_seconds=2,
            max_wait_seconds=30,
            required_stable_count=2,
        )

        if not content_path.exists():
            app.logger.debug(f"[ORGANIZE] Source path missing: {content_path}")
            await organize_toast(torrent_meta, f"Auto-organization failed for '{torrent_meta.get('title', 'Unknown')}': Source path missing", "danger")
            return False, f"Source missing: {content_path}"

        if not source_ready or not stable_snapshot:
            app.logger.warning(f"[ORGANIZE] Source tree did not stabilize within 30s: {content_path}")
            await organize_toast(torrent_meta,
                f"Auto-organization delayed for '{torrent_meta.get('title', 'Unknown')}': Source files still changing",
                "warning"
            )
            return False, f"Source tree did not stabilize within 30s: {content_path}"
    else:
        stable_snapshot = build_source_tree_snapshot(content_path)
        if not content_path.exists():
            app.logger.debug(f"[ORGANIZE] Source path missing: {content_path}")
            await organize_toast(torrent_meta, f"Auto-organization failed for '{torrent_meta.get('title', 'Unknown')}': Source path missing", "danger")
            return False, f"Source missing: {content_path}"
        if not stable_snapshot:
            await organize_toast(torrent_meta, f"Auto-organization delayed for '{torrent_meta.get('title', 'Unknown')}': No files linked", "warning")
            return False, "No files found."
    
    try: dest_path.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        app.logger.error(f"[ORGANIZE] Failed to create destination path {dest_path}: {e}")
        return False, f"Dest create failed: {e}"
    
    # A category override may force copy or hardlink, e.g. when its root lives on a
    # different filesystem where os.link cannot work.
    link_mode = str((override or {}).get('link_mode') or "").strip()
    if link_mode == "copy":
        use_copy = True
    elif link_mode == "hardlink":
        use_copy = False
    else:
        use_copy = bool(app.config.get("AUTO_ORGANIZE_USE_COPY", False))

    files_linked, files_exist = 0, 0
    failed_files = []
    source_base_path = content_path.parent if content_path.is_file() else content_path

    # Never mix books: if a file name is already taken by something else (another book in a
    # shared folder), link nothing and leave this book pending instead of half-organizing it.
    clashes = [] if organizing_into_own_folder(torrent_meta, dest_path) else \
        await asyncio.to_thread(find_destination_clashes, stable_snapshot, source_base_path, dest_path)
    if clashes:
        title = torrent_meta.get('title', 'Unknown')
        shown = ", ".join(clashes[:3]) + (f" and {len(clashes) - 3} more" if len(clashes) > 3 else "")
        app.logger.warning(f"[ORGANIZE] '{title}': {len(clashes)} file name(s) already used in {dest_path} by "
                           f"other files: {shown}. Nothing was linked or overwritten.")
        await organize_toast(torrent_meta,
            f"Auto-organization of '{title}' stopped: {len(clashes)} of its files have the same name as "
            f"files already in {dest_path} ({shown}). Nothing was overwritten; give books their own "
            f"folders in the path template.",
            "warning",
        )
        return False, f"File names already used in {dest_path}: {shown}"

    for rel_path_str, _ in stable_snapshot:
        source_file = source_base_path / Path(rel_path_str)
        dest_file = dest_path / Path(rel_path_str)
        try:
            dest_file.parent.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            failed_files.append((rel_path_str, f"Destination parent create failed: {e}"))
            continue

        if dest_file.exists():
            files_exist += 1
            app.logger.debug(f"[ORGANIZE] Exists: {dest_file}")
            continue

        try:
            if use_copy:
                # Run copy in a separate thread to prevent blocking
                await asyncio.to_thread(shutil.copy2, source_file, dest_file)
                files_linked += 1
                app.logger.debug(f"[ORGANIZE] Copied: {source_file} -> {dest_file}")
            else:
                os.link(source_file, dest_file)
                files_linked += 1
                app.logger.debug(f"[ORGANIZE] Linked: {source_file} -> {dest_file}")
        except Exception as e:
            operation = "Copy" if use_copy else "Link"
            app.logger.error(f"[ORGANIZE] {operation} error {source_file}: {e}")
            failed_files.append((rel_path_str, str(e)))

    total = files_linked + files_exist
    if total == 0:
        await organize_toast(torrent_meta, f"Auto-organization delayed for '{torrent_meta.get('title', 'Unknown')}': No files linked", "warning")
        return False, "No files found."

    final_snapshot = build_source_tree_snapshot(content_path)
    if require_stable_source and final_snapshot != stable_snapshot:
        app.logger.warning(f"[ORGANIZE] Source tree changed during organization for {hash_val}")
        await organize_toast(torrent_meta,
            f"Auto-organization delayed for '{torrent_meta.get('title', 'Unknown')}': Source files changed during linking",
            "warning"
        )
        return False, f"Source tree changed during organization: {content_path}"

    if failed_files:
        failed_count = len(failed_files)
        first_failed_path, first_error = failed_files[0]
        await organize_toast(torrent_meta,
            f"Auto-organization delayed for '{torrent_meta.get('title', 'Unknown')}': {failed_count} file operation(s) failed",
            "warning"
        )
        return False, (
            f"Organization incomplete: {failed_count} file operation(s) failed. "
            f"First failure: {first_failed_path} ({first_error})"
        )
    
    # Only into a book's own folder: with no subfolder every book would share one cover file.
    if app.config.get("AUTO_ORGANIZE_SAVE_COVER") and rel_path:
        await save_organized_cover(dest_path, torrent_meta)

    # Re-read: other downloads may have been added while the files were linked, and saving the
    # copy read at the start would drop them.
    metadata = load_database()
    entry = metadata.setdefault(hash_val, torrent_meta)
    entry['status'] = 'organized'
    entry['organized_to'] = str(dest_path)
    entry.pop('organized_before', None)
    save_database(metadata)
    
    # User-friendly success message
    title = torrent_meta.get('title', 'Unknown')
    author = torrent_meta.get('author', 'Unknown Author')
    await organize_toast(torrent_meta, f"Successfully auto-organized '{title}' by {author}", "success",
                         tell_owner=True)
    
    # Return detailed message with both user-friendly text and technical details
    details = (
        f"Successfully auto-organized '{title}' by {author}. "
        f"Files: {files_linked} linked, {files_exist} already existed. "
        f"Source: {content_path}, Destination: {dest_path}"
    )
    app.logger.info(f"[ORGANIZE] {details}")
    return True, details

# --- SEND TO KINDLE ---

KINDLE_CONFIG_KEYS = (
    "KINDLE_EMAIL",
    "KINDLE_FROM_EMAIL",
    "KINDLE_SMTP_HOST",
    "KINDLE_SMTP_PORT",
    "KINDLE_SMTP_SECURITY",
    "KINDLE_SMTP_USERNAME",
    "KINDLE_SMTP_PASSWORD",
)


def kindle_book_info(torrent_meta: dict | None) -> dict:
    """Extract book information for a manual Kindle send."""
    torrent_meta = torrent_meta or {}
    return {
        "author": torrent_meta.get("author", ""),
        "title": torrent_meta.get("title", ""),
        "main_cat": str(torrent_meta.get("main_cat", "") or ""),
        # Who downloaded or requested it: their own Kindle and notifications use this.
        "added_by": str(torrent_meta.get("added_by") or ""),
    }


def kindle_recipient_for(account: dict | None) -> str:
    """Where Send to Kindle emails for this person: their own address, else (administrators) the shared one."""
    if not account:
        return ""
    personal = str(account.get("kindle_email") or "").strip()
    if personal:
        return personal
    if has_capability(account, CAP_ADMIN):
        return str(app.config.get("KINDLE_EMAIL") or "").strip()
    return ""


async def send_torrent_to_kindle(
    hash_val: str,
    *,
    book_info: dict | None = None,
    wait_for_stable_source: bool = False,
    recipient: str = "",
) -> tuple[bool, str]:
    """
    Email the best Kindle-compatible file from a finished torrent to a Kindle address:
    ``recipient`` (someone's own), else the configured shared address.

    The caller reports SMTP acceptance; Kindle delivery is not confirmed here.
    """
    hash_val = normalize_info_hash(hash_val)
    if not app.config.get("KINDLE_ENABLED"):
        return False, "Send to Kindle is disabled."
    send_config = dict(app.config)
    if recipient:
        send_config["KINDLE_EMAIL"] = recipient
    problem = kindle.kindle_config_problem(send_config)
    if problem:
        return False, f"Send to Kindle is not configured: {problem}"
    if not torrent_client:
        return False, "Client not initialized."

    try:
        info = await torrent_client.get_torrent_info(hash_val)
    except Exception:
        await torrent_client.login()
        info = await torrent_client.get_torrent_info(hash_val)
    if not info:
        return False, f"Torrent {hash_val} not found in client."
    if float(info.get("progress", 0) or 0) < 1:
        return False, "Download has not finished yet."

    metadata = load_database()
    torrent_meta = metadata.get(hash_val) or {}
    book_info = book_info or kindle_book_info(torrent_meta)
    title = str(book_info.get("title") or info.get("name") or "").strip()
    author = str(book_info.get("author") or "").strip()

    content_path = resolve_local_content_path(app.config, info)
    if content_path is None:
        return False, f"Unable to resolve download path for torrent {hash_val}."
    if wait_for_stable_source:
        await wait_for_stable_source_tree(content_path, poll_interval_seconds=2, max_wait_seconds=30)
    if not content_path.exists():
        return False, f"Download path not found: {content_path}"

    book_file = await asyncio.to_thread(kindle.find_kindle_file, content_path)
    if book_file is None:
        message = (
            f"No Kindle-compatible file (EPUB, PDF, DOCX, ...) in '{title or hash_val}'. "
            "MOBI/AZW3 are no longer accepted by Send to Kindle."
        )
        return False, message

    subject = f"{title} - {author}" if title and author else (title or book_file.stem)
    try:
        message = await asyncio.to_thread(kindle.send_file_to_kindle, send_config, book_file, title=subject)
    except kindle.KindleSendError as e:
        app.logger.warning(f"[KINDLE] Send failed for {hash_val}: {e}")
        return False, str(e)

    app.logger.info(f"[KINDLE] {message}")
    return True, message


KINDLE_EBOOK_MAIN_CAT = "14"
_kindle_auto_send_tasks: set[asyncio.Task] = set()


def kindle_auto_send_enabled() -> bool:
    return bool(app.config.get("KINDLE_ENABLED") and app.config.get("KINDLE_AUTO_SEND"))


def download_owner(book_info: dict | None) -> dict | None:
    """The account a download was made for (downloaded or requested by), if it still exists."""
    username = str((book_info or {}).get("added_by") or "").strip()
    if not username or username == "guest":
        return None
    try:
        return account_store.get_user_by_username(username)
    except Exception:
        return None


def kindle_auto_send_target(book_info: dict | None) -> tuple[bool, str, dict | None]:
    """Whether a finished download goes to a Kindle, and where: ``(send, recipient, owner)``.

    A user's own downloads and requests go to their own Kindle when they turned
    that on. The shared auto-send setting covers the administrators' downloads
    only: never a guest's, or one for an account that has since been deleted.
    """
    if not app.config.get("KINDLE_ENABLED"):
        return False, "", None
    owner = download_owner(book_info)
    if owner and owner.get("kindle_email") and (owner.get("prefs") or {}).get("KINDLE_AUTO_SEND"):
        return True, owner["kindle_email"], owner
    added_by = str((book_info or {}).get("added_by") or "").strip()
    if added_by and not (owner and has_capability(owner, CAP_ADMIN)):
        return False, "", owner  # someone else's book: never to the shared Kindle
    return kindle_auto_send_enabled(), "", owner


_personal_notification_tasks: set[asyncio.Task] = set()


def notify_download_finished(book_info: dict | None) -> None:
    """Tell whoever a download was for that it finished (their own notifications, if they want them)."""
    owner = download_owner(book_info)
    if not owner:
        return
    title = str((book_info or {}).get("title") or "Your book").strip()
    task = asyncio.create_task(account_notifications.notify_user(
        owner["id"], "downloads", title="Download finished", message=f"'{title}' finished downloading.",
        data={"title": title, "author": (book_info or {}).get("author") or ""},
    ))
    _personal_notification_tasks.add(task)
    task.add_done_callback(_personal_notification_tasks.discard)


def schedule_kindle_auto_send(hash_val: str, book_info: dict | None) -> None:
    """Send in the background so SMTP never holds up the download monitor."""
    send, recipient, owner = kindle_auto_send_target(book_info)
    if not send:
        return
    task = asyncio.create_task(auto_send_to_kindle(hash_val, book_info, recipient=recipient, owner=owner))
    _kindle_auto_send_tasks.add(task)
    task.add_done_callback(_kindle_auto_send_tasks.discard)


async def auto_send_to_kindle(hash_val: str, book_info: dict | None = None, *, recipient: str = "",
                              owner: dict | None = None) -> bool:
    """Email a finished e-book download to Kindle once. Audiobooks and other media are skipped."""
    hash_val = normalize_info_hash(hash_val)
    torrent_meta = load_database().get(hash_val) or {}
    book_info = book_info or kindle_book_info(torrent_meta)
    if str(book_info.get("main_cat") or "").strip() != KINDLE_EBOOK_MAIN_CAT:
        return False
    if torrent_meta.get("kindle_sent_at"):
        app.logger.info(f"[KINDLE] Auto-send skipped for {hash_val}: already sent.")
        return False

    label = book_info.get("title") or hash_val
    try:
        success, message = await send_torrent_to_kindle(hash_val, book_info=book_info, wait_for_stable_source=True,
                                                        recipient=recipient)
    except Exception as e:
        app.logger.error(f"[KINDLE] Exception during auto-send for {hash_val}: {e}", exc_info=True)
        success, message = False, str(e)

    if success:
        # Remember the send so a restart re-checking this download cannot email it twice.
        metadata = load_database()
        if hash_val in metadata:
            metadata[hash_val]["kindle_sent_at"] = datetime.now().isoformat()
            save_database(metadata)
    # Tell whoever it was sent for (and administrators).
    audience = {"user_ids": {owner["id"]}, "admins": True} if recipient and owner else {"admins": True}
    if success:
        await broadcast_toast(f"Sent '{label}' to Kindle.", "success", **audience)
    else:
        await broadcast_toast(f"Auto Send to Kindle failed for '{label}': {message}", "warning", **audience)
    return success


async def mam_id_for_hash(hash_val: str) -> str:
    """The MAM torrent id of a torrent in the client: from database.json, else its comment."""
    for hash_key, entry in load_database().items():
        if normalize_info_hash(hash_key) == hash_val and str(entry.get("mid") or "").strip():
            return str(entry["mid"]).strip()
    if torrent_client:
        try:
            for torrent in await torrent_client.get_torrents_with_metadata():
                if normalize_info_hash(torrent.get("hash", "")) == hash_val:
                    match = re.search(r'MID=(\d+)', torrent.get("comment", "") or "")
                    return match.group(1) if match else ""
        except Exception as e:
            app.logger.warning(f"[KINDLE] Failed to look up the MAM id of {hash_val}: {e}")
    return ""


@app.route('/kindle/send', methods=['POST'])
async def kindle_send():
    payload = await request.get_json(silent=True) or {}
    hash_val = normalize_info_hash(payload.get("hash") or "")
    mid = str(payload.get("mid") or "").strip()
    if hash_val:
        mid = ""  # the hash decides which book this is; a separate id could name another

    if not hash_val and mid:
        metadata = load_database()
        for hash_key, entry in metadata.items():
            if str(entry.get("mid", "")) == mid:
                hash_val = normalize_info_hash(hash_key)
                break
        if not hash_val and torrent_client:
            try:
                for torrent in await torrent_client.get_torrents_with_metadata():
                    mid_match = re.search(r'MID=(\d+)', torrent.get('comment', '') or '')
                    if mid_match and mid_match.group(1) == mid:
                        hash_val = normalize_info_hash(torrent.get('hash', ''))
                        break
            except Exception as e:
                app.logger.warning(f"[KINDLE] Failed to resolve MID {mid}: {e}")

    if not hash_val:
        return jsonify({"status": "error", "message": "This book was not found in your torrent client."}), 404

    # Anyone can send any book in the shared client, so check it against an administrator's
    # content limits for this person, as searching and downloading do.
    account = accounts.current_account()
    if not accounts.is_admin(account) and has_content_limits(account):
        mid = mid or await mam_id_for_hash(hash_val)
        torrent = await lookup_mam_torrent(mid) if mid else None
        if mid and torrent is None:
            return jsonify({"status": "error", "message": "MouseSearch couldn't confirm this book with "
                                                          "MyAnonaMouse. Try again later."}), 502
        if torrent is None or content_blocked(account, torrent):
            return jsonify({"status": "error", "message": "This book isn't available to your account."}), 403

    recipient = kindle_recipient_for(account)
    if not recipient:
        return jsonify({"status": "error",
                        "message": "Add your Kindle address in Profile & preferences first."}), 400
    book_info = None
    if payload.get("title"):
        book_info = kindle_book_info({k: payload.get(k) for k in ("author", "title", "main_cat")})
    try:
        success, message = await send_torrent_to_kindle(hash_val, book_info=book_info, recipient=recipient)
    except Exception as e:
        app.logger.error(f"[KINDLE] Exception sending {hash_val}: {e}", exc_info=True)
        return jsonify({"status": "error", "message": f"Internal error: {e}"}), 500
    return jsonify({"status": "success" if success else "error", "message": message}), 200 if success else 400


@app.route('/api/settings/test-kindle', methods=['POST'])
async def test_kindle_settings():
    payload = await request.get_json(silent=True) or {}
    probe_config = dict(app.config)
    for key in KINDLE_CONFIG_KEYS:
        if key in payload and (key != "KINDLE_SMTP_PASSWORD" or payload[key]):
            probe_config[key] = payload[key]
    try:
        message = await asyncio.to_thread(kindle.test_connection, probe_config)
    except kindle.KindleSendError as e:
        return jsonify({"status": "error", "message": str(e)}), 400
    return jsonify({"status": "success", "message": message})


def refresh_sse_viewer(viewer: dict) -> bool:
    """Re-check an open event stream's account; ``False`` once it may no longer listen."""
    method = viewer.get("auth_method")
    if method == "guest":
        viewer["status"] = accounts.guest_sees_status()
        return accounts.guest_access_enabled()
    if method == "session":
        user = account_store.resolve_session(viewer.get("session_token"))
    elif method == "proxy":
        user = account_store.get_user(viewer.get("user_id"))
        user = user if user and user["enabled"] else None
    else:
        return True
    if user is None:
        return False
    viewer["admin"] = has_capability(user, CAP_ADMIN)
    viewer["status"] = has_capability(user, CAP_STATUS)
    return True


# How often an open event stream re-checks its account, busy or not.
SSE_RECHECK_SECONDS = 15.0


@app.route('/events')
async def events():
    """Server-Sent Events endpoint with heartbeat to prevent timeouts."""
    queue = asyncio.Queue()
    account = accounts.current_account_or_none() or {}
    viewer = {
        "user_id": account.get("id"),
        "admin": accounts.is_admin(account),
        "guest": bool(account.get("guest")),
        "status": has_capability(account, CAP_STATUS),
        "auth_method": getattr(g, "auth_method", None),
        "session_token": getattr(g, "session_token", None),
    }
    sse_viewers[queue] = viewer
    connected_websockets.add(queue)
    connected_at = time.monotonic()
    client_ip = _client_ip_from_headers()
    app.logger.debug(f"[SSE] Client connected ip={client_ip} active_clients={len(connected_websockets)}")

    async def event_stream():
        last_checked = time.monotonic()
        try:
            while True:
                # Wait for new data, but timeout every 15 seconds to send a heartbeat
                yield ": connected\n\n"
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    data = None
                # Re-check the account on a timer, not only when the stream is quiet: while
                # anything downloads, progress events arrive every few seconds.
                if data is None or time.monotonic() - last_checked >= SSE_RECHECK_SECONDS:
                    last_checked = time.monotonic()
                    if not refresh_sse_viewer(viewer):
                        break  # signed out, disabled or demoted to nothing: end the stream
                if data is None:
                    # A comment (heartbeat): starts with ':' and is ignored by EventSource.
                    yield ": keep-alive\n\n"
                else:
                    yield f"data: {data}\n\n"
        finally:
            connected_websockets.discard(queue)
            sse_viewers.pop(queue, None)
            connection_duration = time.monotonic() - connected_at
            app.logger.debug(
                f"[SSE] Client disconnected ip={client_ip} "
                f"duration_s={connection_duration:.1f} active_clients={len(connected_websockets)}"
            )

    response = Response(event_stream(), mimetype='text/event-stream', headers={
        'Cache-Control': 'no-cache',
        'X-Accel-Buffering': 'no' # Helpful for Nginx/proxies
    })
    # Quart's default response timeout closes even active streams after 60s.
    response.timeout = None
    return response

@app.route('/organize', methods=['POST'])
@app.route('/organize/<hash_val>', methods=['POST'])
async def organize_torrent_webhook(hash_val=None):
    async with app.app_context():
        if hash_val:
            try:
                success, msg = await _perform_organization(hash_val)
                return jsonify({'status': 'success' if success else 'error', 'message': msg}), 200 if success else 500
            except Exception as e:
                app.logger.error(f"[ORGANIZE] Exception during organization of {hash_val}: {e}", exc_info=True)
                return jsonify({'status': 'error', 'message': f'Internal error: {str(e)}'}), 500
        else:
            metadata = load_database()
            pending = [h for h, m in metadata.items() if m.get('status') == 'pending']
            results = {'succeeded': 0, 'failed': 0, 'errors': []}
            for h in pending:
                try:
                    s, m = await _perform_organization(h)
                    if s: results['succeeded'] += 1
                    else:
                        results['failed'] += 1
                        results['errors'].append({'hash': h[:8], 'message': m})
                except Exception as e:
                    results['failed'] += 1
                    error_msg = f"Exception: {str(e)}"
                    results['errors'].append({'hash': h[:8], 'message': error_msg})
                    app.logger.error(f"[ORGANIZE] Exception during organization of {h}: {e}", exc_info=True)
            
            # Determine overall status
            if results['failed'] > 0 and results['succeeded'] == 0:
                status_code = 500
                overall_status = 'error'
            elif results['failed'] > 0:
                status_code = 207  # Multi-Status (partial success)
                overall_status = 'partial'
            else:
                status_code = 200
                overall_status = 'success'
            
            return jsonify({'status': overall_status, 'results': results}), status_code

async def check_for_unorganized_torrents():
    """Safety net job."""
    async with app.app_context():
        app.logger.info("Running safety net organization job.")
        metadata = load_database()
        pending = [h for h, m in metadata.items() if m.get('status') == 'pending']
        if not pending:
            organized = sum(1 for m in metadata.values() if m.get('status') == 'organized')
            app.logger.info(
                f"[SAFETY NET] Nothing to organize: {len(metadata)} tracked torrent(s) "
                f"({organized} already organized, 0 pending). If downloads are missing here, "
                f"they were added while both AUTO_ORGANIZE_ON_ADD and AUTO_ORGANIZE_ON_SCHEDULE "
                f"were disabled and are not tracked."
            )
        succeeded = 0
        failed = 0
        last_error = None
        for h in pending:
            try:
                success, msg = await _perform_organization(h)
                if success:
                    succeeded += 1
                else:
                    failed += 1
                    last_error = msg
                    app.logger.warning(f"[SAFETY NET] Organization failed for {h}: {msg}")
            except Exception as e:
                failed += 1
                last_error = str(e)
                app.logger.error(f"[SAFETY NET] Exception during organization of {h}: {e}", exc_info=True)
        if pending:
            await send_auto_task_webhook_notification(
                "auto_organize_on_schedule",
                failed == 0 and succeeded > 0,
                task="organize_on_schedule",
                pending_count=len(pending),
                organized_count=succeeded,
                failed_count=failed,
                error=last_error,
            )


# --- WATCHES (beta) ---
# The runner lives in watches/; these adapters hand it the app's MAM, account
# and client plumbing without the runner importing app.py.
WATCHES_TICK_MINUTES = 5


def sync_watches_scheduler_job():
    """Register or remove the watches tick so it matches WATCHES_ENABLED."""
    if app.config.get("WATCHES_ENABLED"):
        scheduler.add_job(
            watch_runner.run_all_watches,
            'interval',
            minutes=WATCHES_TICK_MINUTES,
            id='watches_tick_job',
            replace_existing=True,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=WATCHES_TICK_MINUTES * 60,
        )
        app.logger.info(f"[WATCH] Watches (beta) enabled; checking every {WATCHES_TICK_MINUTES} min.")
    else:
        try:
            scheduler.remove_job('watches_tick_job')
        except Exception:
            pass


async def watch_mam_search(params: dict) -> list[dict]:
    if not await login_mam():
        raise RuntimeError("MAM login failed (check the mam_id cookie in Settings)")
    headers = {"Cookie": "; ".join([f"{k}={v}" for k, v in mam_session_cookies.items()])}
    response = await request_mam(
        "GET",
        f"{app.config['MAM_API_URL']}/tor/js/loadSearchJSONbasic.php",
        params=params,
        headers=headers,
        timeout=Timeout(connect=5.0, read=60.0, write=15.0, pool=None),
    )
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, dict) and payload.get("error") and not payload.get("data"):
        # MAM answers "Nothing returned, out of 0" as an error for empty searches.
        if "nothing returned" in str(payload["error"]).lower():
            return []
        raise RuntimeError(str(payload["error"]))
    base_dl_url = f"{app.config['MAM_API_URL']}/tor/download.php/"
    items = []
    for item in (payload or {}).get("data", []) or []:
        item["title"] = html.unescape(str(item.get("title") or ""))
        item["download_link"] = build_mam_download_link(base_dl_url, item.get("dl"), item.get("id"))
        item["author_info"] = parse_mam_metadata(item.get("author_info", ""))
        item["size_gb"] = parse_size_to_gb(item.get("size"), default=0.0)
        items.append(item)
    return items


async def watch_account_snapshot() -> dict | None:
    """Live MAM stats the watch guards need, or None if they cannot be read."""
    if not await login_mam():
        return None
    response = await request_mam(
        "GET",
        f"{app.config['MAM_API_URL']}/jsonLoad.php",
        params={"snatch_summary": "true"},
        cookies=mam_session_cookies,
        timeout=10,
    )
    response.raise_for_status()
    data = response.json() or {}
    unsat = (data.get("snatch_summary") or {}).get("unsat") or {}
    if "count" not in unsat or "limit" not in unsat:
        return None
    vip_active = False
    try:
        vip_until = data.get("vip_until")
        if vip_until:
            vip_active = datetime.fromisoformat(str(vip_until).strip().replace(' ', 'T')) > datetime.utcnow()
    except Exception:
        vip_active = False
    gib = 1024 ** 3
    uploaded_gb = float(data["uploaded_bytes"]) / gib if data.get("uploaded_bytes") is not None else parse_size_to_gb(data.get("uploaded"))
    downloaded_gb = float(data["downloaded_bytes"]) / gib if data.get("downloaded_bytes") is not None else parse_size_to_gb(data.get("downloaded"))
    return {
        "unsat_count": unsat["count"],
        "unsat_limit": unsat["limit"],
        "wedges": data.get("wedges") or 0,
        "uploaded_gb": uploaded_gb,
        "downloaded_gb": downloaded_gb,
        "vip_active": vip_active,
    }


async def watch_client_mids() -> set[str] | None:
    """MAM ids of torrents already in the client (from the MID= comment MouseSearch sets)."""
    if not torrent_client:
        return None
    status = await torrent_client.get_status()
    if status.get("status") != "success":
        return None
    mids = set()
    for torrent in await torrent_client.get_torrents_with_metadata():
        match = re.search(r'MID=(\d+)', torrent.get('comment', '') or '')
        if match:
            mids.add(match.group(1))
    return mids


def watch_owner(user_id) -> dict | None:
    try:
        return account_store.get_user(user_id)
    except Exception:
        return None


def watch_owner_action(owner: dict, item: dict) -> str | None:
    """What a user's watch does with a match: download it, request it, or skip it ("hidden")."""
    if content_blocked(owner, item):
        return "hidden"
    if item.get("is_free") and has_capability(owner, CAP_DOWNLOAD) and direct_download_decision(owner, is_free=True)[0] \
            and not account_limits.download_blocked(owner, int(parse_size_to_gb(item.get("size")) * 1024 ** 3)):
        return "download"  # over their download limit, it becomes a request instead
    if has_capability(owner, CAP_REQUEST):
        return "request"
    return None


def watch_owner_search_params(owner: dict) -> dict:
    hidden_flags = content_limits(owner)["hide_flags"]
    if not hidden_flags:
        return {}
    return {"tor[browseFlags][]": [str(flag) for flag in hidden_flags], "tor[browseFlagsHideVsShow]": "0"}


async def watch_request(owner: dict, item: dict, watch: dict) -> dict:
    """A user's watch found a book they can't download: request it for them."""
    torrent = trusted_torrent_snapshot(item, vip_active=bool(item.get("vip_freeleech")))
    if not torrent["id"].isdigit():
        return {"error": "MAM result without an id"}
    if account_store.find_open_request(owner["id"], torrent["id"]):
        return {"status": "exists"}
    blocked = account_limits.request_blocked(owner)
    if blocked:
        return {"waiting": "their request limit is reached"}
    created = account_store.create_request(owner, {**torrent, "payload": torrent},
                                           note=f"Found by their watch '{watch.get('name')}'.")
    await broadcast_payload({"event": "book-request", "action": "created", "request_id": created["id"]}, admins=True)
    await broadcast_toast(f"{owner['username']}'s watch requested '{created['title']}'.", "info", admins=True)
    await announce_book_request("book_request", created)
    return {"status": "requested", "request": created}


async def watch_owner_notify(owner: dict, watch: dict, title: str, message: str) -> None:
    await broadcast_toast(message, "success", user_ids={owner["id"]})
    await account_notifications.notify_user(owner["id"], "watches", title=f"Watch: {watch.get('name')}",
                                            message=message, data={"watch": watch.get("name"), "title": title})


async def watch_add_torrent(item: dict, *, category: str, use_wedge: bool, owner: dict | None = None) -> dict:
    owner_category, owner_destination = user_download_target(owner, item.get("main_cat")) if owner else ("", "")
    payload = {
        'torrent_url': item.get('download_link', ''),
        'download_link': item.get('download_link', ''),
        'category': (owner_category or default_client_category(item.get("main_cat"))) if owner
                    else (category or app.config.get("TORRENT_CLIENT_CATEGORY", "")),
        'id': str(item.get('id') or '0'),
        'author': item.get('author_info') or "Unknown",
        'title': item.get('title') or "Unknown",
        'size': item.get('size') or '0 GiB',
        'main_cat': str(item.get('main_cat') or ''),
        'narrator': parse_mam_metadata(item.get('narrator_info', '')),
        'series_info': item.get('series_info', ''),
        'catname': item.get('catname', '') or '',
        'filetype': item.get('filetype', '') or '',
        'poster_type': item.get('poster_type', '') or '',
        'free': item.get('free', 0) or 0,
        'vip_freeleech': item.get('vip_freeleech', 0) or 0,
        'personal_freeleech': item.get('personal_freeleech', 0) or 0,
        'use_personal_freeleech': bool(use_wedge) and not owner,
    }
    if owner:
        payload['added_by'] = owner['username']
        if owner_destination:
            payload['custom_destination_path'] = owner_destination
    result, _status = await add_torrent_to_client(payload, allow_auto_personal_freeleech=False, source="watch")
    return result


watch_runner.configure(
    search=watch_mam_search,
    account=watch_account_snapshot,
    client_mids=watch_client_mids,
    add=watch_add_torrent,
    owner=watch_owner,
    owner_action=watch_owner_action,
    owner_search_params=watch_owner_search_params,
    request=watch_request,
    owner_notify=watch_owner_notify,
    notify=send_auto_task_webhook_notification,
    toast=broadcast_toast,
    logger=app.logger,
    config=lambda key, default=None: app.config.get(key, default),
)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", default=None, type=int)
    args = parser.parse_args()
    
    # Priority: CLI arg > PORT env var > hardcoded default (5000)
    port = args.port or int(os.getenv("PORT", 5000))
    
    app.run(host=args.host, port=port, debug=True, use_reloader=False)
