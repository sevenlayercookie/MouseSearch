"""sqlite persistence for accounts, stored at ``<DATA_PATH>/users.db``.

Users, the external identities linked to them (e.g. a reverse-proxy username),
server-side login sessions, per-user preferences and book requests.

Like ``watches.store``, the connection is opened lazily and every access goes
through one lock so the small synchronous sqlite calls are safe from async code.
Password hashing is CPU-heavy, so it happens outside the lock and callers on
the event loop should run ``verify_credentials`` / ``hash_password`` in a thread.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from werkzeug.security import check_password_hash, generate_password_hash

from .permissions import (
    POLICY_APPROVAL,
    ROLE_ADMIN,
    ROLE_USER,
    normalize_policy,
    normalize_role,
)

USERNAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@+-]{0,63}$")
MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024
SESSION_TOUCH_INTERVAL_SECONDS = 300
REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled", "failed", "resolved")
# A "request" asks for a book; a "problem" reports something wrong with one
# (wrong book, missing chapters, bad audio) so the administrator can replace it.
# A "wish" asks for a book that isn't on MyAnonaMouse yet (found on Hardcover or typed in);
# MouseSearch keeps checking MAM and turns it into a "request" once it's there.
REQUEST_KINDS = ("request", "problem", "wish")
OPEN_REQUEST_STATUSES = ("pending",)

_lock = threading.RLock()
_conn: sqlite3.Connection | None = None
_db_path: Path | None = None
# Hash compared against when a username does not exist, so a failed login
# takes the same time whether or not the account exists.
_DUMMY_HASH = generate_password_hash(secrets.token_hex(16))


class AccountError(ValueError):
    """A request to change accounts was invalid (surfaces as HTTP 400/409)."""


# --------------------------------------------------------------------------- setup
def configure(db_path: str | Path | None) -> None:
    global _db_path
    with _lock:
        close()
        _db_path = Path(db_path) if db_path else None


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            try:
                _conn.close()
            except Exception:
                pass
            _conn = None


def _get_conn() -> sqlite3.Connection:
    global _conn
    with _lock:
        if _conn is not None:
            return _conn
        if _db_path is None:
            raise RuntimeError("account store is not configured")
        _db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(_db_path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                display_name TEXT NOT NULL DEFAULT '',
                password_hash TEXT,
                role TEXT NOT NULL DEFAULT 'user',
                download_policy TEXT NOT NULL DEFAULT 'approval',
                enabled INTEGER NOT NULL DEFAULT 1,
                prefs TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_login_at TEXT
            );
            CREATE TABLE IF NOT EXISTS user_identities (
                provider TEXT NOT NULL,
                subject TEXT NOT NULL COLLATE NOCASE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                last_used_at TEXT,
                PRIMARY KEY (provider, subject)
            );
            CREATE INDEX IF NOT EXISTS idx_identities_user ON user_identities(user_id);
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                last_seen_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                ip TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
            CREATE TABLE IF NOT EXISTS book_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                username TEXT NOT NULL,
                torrent_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                narrator TEXT NOT NULL DEFAULT '',
                size TEXT NOT NULL DEFAULT '',
                main_cat TEXT NOT NULL DEFAULT '',
                is_free INTEGER NOT NULL DEFAULT 0,
                payload TEXT NOT NULL DEFAULT '{}',
                note TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                decided_by TEXT,
                decided_at TEXT,
                decision_note TEXT NOT NULL DEFAULT '',
                torrent_hash TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_requests_status ON book_requests(status, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_requests_user ON book_requests(user_id, created_at DESC);
            CREATE TABLE IF NOT EXISTS passkeys (
                credential_id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                public_key BLOB NOT NULL,
                sign_count INTEGER NOT NULL DEFAULT 0,
                transports TEXT NOT NULL DEFAULT '[]',
                name TEXT NOT NULL DEFAULT '',
                backed_up INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                last_used_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_passkeys_user ON passkeys(user_id);
            CREATE TABLE IF NOT EXISTS avatars (
                user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
                content_type TEXT NOT NULL,
                data BLOB NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                username TEXT NOT NULL DEFAULT '',
                torrent_id TEXT NOT NULL DEFAULT '',
                torrent_hash TEXT,
                title TEXT NOT NULL DEFAULT '',
                author TEXT NOT NULL DEFAULT '',
                main_cat TEXT NOT NULL DEFAULT '',
                size_bytes INTEGER NOT NULL DEFAULT 0,
                is_free INTEGER NOT NULL DEFAULT 0,
                used_wedge INTEGER NOT NULL DEFAULT 0,
                source TEXT NOT NULL DEFAULT 'direct',
                approved_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_downloads_user ON downloads(user_id, created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at DESC);
            CREATE TABLE IF NOT EXISTS invites (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token_hash TEXT NOT NULL UNIQUE,
                label TEXT NOT NULL DEFAULT '',
                download_policy TEXT NOT NULL DEFAULT 'approval',
                max_uses INTEGER NOT NULL DEFAULT 1,
                uses INTEGER NOT NULL DEFAULT 0,
                joined TEXT NOT NULL DEFAULT '[]',
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE TABLE IF NOT EXISTS signin_links (
                token_hash TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                created_by TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                used_at TEXT
            );
            """
        )
        _migrate(conn)
        conn.commit()
        _conn = conn
        return conn


# Columns added after the first release; ``_migrate`` adds them to older databases.
ADDED_COLUMNS = {
    "users": {
        "hardcover_token": "TEXT",
        "hardcover_username": "TEXT NOT NULL DEFAULT ''",
        # Random WebAuthn user handle (base64url); never the numeric id.
        "webauthn_handle": "TEXT",
        # Profile picture version (a hash of the image, for cache-busting URLs); NULL = none.
        "avatar_version": "TEXT",
        # Personal Send to Kindle address (name@kindle.com); "" = none.
        "kindle_email": "TEXT NOT NULL DEFAULT ''",
        # Set by administrators: where this user's downloads go, per MAM main category
        # ({"13": {"category": "...", "destination": "..."}}); blank = the type's default.
        "download_defaults": "TEXT NOT NULL DEFAULT '{}'",
        # Set by administrators: what this user doesn't see ({"hide_flags": [8, 16], "hide_categories": ["46"]}).
        "content_limits": "TEXT NOT NULL DEFAULT '{}'",
        # Personal notifications (accounts/notifications.py): service, url, token, events.
        "notifications": "TEXT NOT NULL DEFAULT '{}'",
        # Set by administrators: this user's own request/download limits (accounts/limits.py);
        # {} or custom=false = the limits for every user.
        "usage_limits": "TEXT NOT NULL DEFAULT '{}'",
    },
    "user_identities": {
        # What to show for a linked sign-in, e.g. the provider's email address.
        "label": "TEXT NOT NULL DEFAULT ''",
    },
    "book_requests": {
        "kind": "TEXT NOT NULL DEFAULT 'request'",
        # Wishes: when MouseSearch last looked for it on MAM.
        "checked_at": "TEXT",
    },
    "downloads": {
        # Seeding watch (accounts/seeding.py): the longest seeding time the client reported (seconds),
        # the client's last state for it ('missing' once it's gone), when that was, and when it
        # reached MyAnonaMouse's 72 hours.
        "seeded_seconds": "INTEGER",
        "client_state": "TEXT NOT NULL DEFAULT ''",
        "client_checked_at": "TEXT",
        "satisfied_at": "TEXT",
        # An administrator said not to warn about this one any more.
        "seeding_dismissed_at": "TEXT",
    },
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, columns in ADDED_COLUMNS.items():
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        for column, definition in columns.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    # "Guest" used to be an account role; guest access is now for people without
    # an account. Former guest accounts keep their access to search and can
    # request books, which still needs an administrator's approval.
    conn.execute(
        "UPDATE users SET role = ?, download_policy = ? WHERE role NOT IN (?, ?)",
        (ROLE_USER, POLICY_APPROVAL, ROLE_ADMIN, ROLE_USER),
    )


# --------------------------------------------------------------------------- helpers
def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def utc_now_iso() -> str:
    return utc_now().isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def hash_password(password: str) -> str:
    return generate_password_hash(password)


def validate_username(value) -> str:
    username = str(value or "").strip()
    if not USERNAME_RE.match(username):
        raise AccountError(
            "Usernames are 1-64 characters: letters, numbers and . _ @ + - (starting with a letter or number)."
        )
    return username


def validate_password(value) -> str:
    password = str(value or "")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AccountError(f"Passwords must be at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise AccountError("That password is too long.")
    return password


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def _user_from_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    user = dict(row)
    user["enabled"] = bool(user["enabled"])
    user["has_password"] = bool(user.get("password_hash"))
    for key in ("prefs", "download_defaults", "content_limits", "notifications", "usage_limits"):
        try:
            value = json.loads(user.get(key) or "{}")
        except (TypeError, ValueError):
            value = {}
        user[key] = value if isinstance(value, dict) else {}
    return user


def public_user(user: dict | None) -> dict | None:
    """A user dict that is safe to send to a browser."""
    if user is None:
        return None
    return {
        "id": user["id"],
        "username": user["username"],
        "display_name": user.get("display_name") or "",
        "role": user["role"],
        "download_policy": user["download_policy"],
        "enabled": bool(user["enabled"]),
        "has_password": bool(user.get("has_password")),
        "created_at": user.get("created_at"),
        "last_login_at": user.get("last_login_at"),
        "passkey_count": user.get("passkey_count", 0),
        "hardcover_linked": bool(user.get("hardcover_token")),
        "hardcover_username": user.get("hardcover_username") or "",
        "avatar_version": user.get("avatar_version") or None,
        "download_defaults": user.get("download_defaults") or {},
        "content_limits": user.get("content_limits") or {},
        "usage_limits": user.get("usage_limits") or {},
    }


# --------------------------------------------------------------------------- users
def count_users() -> int:
    with _lock:
        return int(_get_conn().execute("SELECT COUNT(*) FROM users").fetchone()[0])


def count_enabled_admins(exclude_user_id: int | None = None) -> int:
    with _lock:
        sql = "SELECT COUNT(*) FROM users WHERE role = ? AND enabled = 1"
        args: list[Any] = [ROLE_ADMIN]
        if exclude_user_id is not None:
            sql += " AND id != ?"
            args.append(int(exclude_user_id))
        return int(_get_conn().execute(sql, args).fetchone()[0])


def list_users() -> list[dict]:
    with _lock:
        rows = _get_conn().execute("SELECT * FROM users ORDER BY username COLLATE NOCASE").fetchall()
        identities = _get_conn().execute(
            "SELECT user_id, provider, subject, label, last_used_at FROM user_identities ORDER BY provider, subject"
        ).fetchall()
        passkey_counts = dict(_get_conn().execute(
            "SELECT user_id, COUNT(*) FROM passkeys GROUP BY user_id"
        ).fetchall())
        session_counts = dict(_get_conn().execute(
            "SELECT user_id, COUNT(*) FROM sessions WHERE expires_at > ? GROUP BY user_id",
            (utc_now_iso(),),
        ).fetchall())
    by_user: dict[int, list[dict]] = {}
    for row in identities:
        by_user.setdefault(row["user_id"], []).append({
            "provider": row["provider"], "subject": row["subject"], "label": row["label"],
            "last_used_at": row["last_used_at"],
        })
    users = []
    for row in rows:
        user = _user_from_row(row)
        user["identities"] = by_user.get(user["id"], [])
        user["active_sessions"] = int(session_counts.get(user["id"], 0))
        user["passkey_count"] = int(passkey_counts.get(user["id"], 0))
        users.append(user)
    return users


def get_user(user_id) -> dict | None:
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    with _lock:
        row = _get_conn().execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _user_from_row(row)


def get_user_by_username(username) -> dict | None:
    with _lock:
        row = _get_conn().execute(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE", (str(username or "").strip(),)
        ).fetchone()
    return _user_from_row(row)


def create_user(
    username,
    *,
    password: str | None = None,
    password_hash: str | None = None,
    role=ROLE_USER,
    download_policy=POLICY_APPROVAL,
    display_name: str = "",
    enabled: bool = True,
) -> dict:
    username = validate_username(username)
    if password is not None:
        password_hash = hash_password(validate_password(password))
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        if conn.execute("SELECT 1 FROM users WHERE username = ? COLLATE NOCASE", (username,)).fetchone():
            raise AccountError(f"A user named '{username}' already exists.")
        cursor = conn.execute(
            "INSERT INTO users (username, display_name, password_hash, role, download_policy, enabled, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                username,
                str(display_name or "").strip()[:120],
                password_hash,
                normalize_role(role),
                normalize_policy(download_policy),
                1 if enabled else 0,
                now,
                now,
            ),
        )
        conn.commit()
        return get_user(cursor.lastrowid)


def update_user(user_id, changes: dict) -> dict:
    """Change role, download policy, display name, enabled state or username.

    Refuses changes that would leave no enabled administrator. Disabling a user
    or removing their admin role signs them out everywhere.
    """
    with _lock:
        user = get_user(user_id)
        if user is None:
            raise AccountError("User not found.")
        updates: dict[str, Any] = {}
        if "username" in changes and str(changes["username"] or "").strip() != user["username"]:
            new_name = validate_username(changes["username"])
            clash = get_user_by_username(new_name)
            if clash and clash["id"] != user["id"]:
                raise AccountError(f"A user named '{new_name}' already exists.")
            updates["username"] = new_name
        if "display_name" in changes:
            updates["display_name"] = str(changes["display_name"] or "").strip()[:120]
        if "role" in changes:
            updates["role"] = normalize_role(changes["role"], user["role"])
        if "download_policy" in changes:
            updates["download_policy"] = normalize_policy(changes["download_policy"], user["download_policy"])
        if "enabled" in changes:
            updates["enabled"] = 1 if bool(changes["enabled"]) else 0

        loses_admin = user["role"] == ROLE_ADMIN and user["enabled"] and (
            updates.get("role", user["role"]) != ROLE_ADMIN or updates.get("enabled", 1) == 0
        )
        if loses_admin and count_enabled_admins(exclude_user_id=user["id"]) == 0:
            raise AccountError("MouseSearch needs at least one enabled administrator.")
        if not updates:
            return user

        updates["updated_at"] = utc_now_iso()
        assignments = ", ".join(f"{column} = ?" for column in updates)
        conn = _get_conn()
        conn.execute(f"UPDATE users SET {assignments} WHERE id = ?", (*updates.values(), user["id"]))
        if updates.get("enabled") == 0:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (user["id"],))
        conn.commit()
        return get_user(user["id"])


def set_password_hash(user_id, password_hash: str | None, *, keep_session_token: str | None = None) -> None:
    """Store a new password hash (``None`` removes password login) and sign out other sessions."""
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
            (password_hash, utc_now_iso(), int(user_id)),
        )
        if cursor.rowcount == 0:
            raise AccountError("User not found.")
        _revoke_user_sessions_locked(conn, int(user_id), keep_session_token)
        conn.commit()


def set_password(user_id, password: str, *, keep_session_token: str | None = None) -> None:
    set_password_hash(user_id, hash_password(validate_password(password)), keep_session_token=keep_session_token)


def delete_user(user_id) -> None:
    with _lock:
        user = get_user(user_id)
        if user is None:
            raise AccountError("User not found.")
        if user["role"] == ROLE_ADMIN and user["enabled"] and count_enabled_admins(exclude_user_id=user["id"]) == 0:
            raise AccountError("MouseSearch needs at least one enabled administrator.")
        conn = _get_conn()
        conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))
        conn.commit()


def verify_credentials(username, password) -> dict | None:
    """Return the enabled user these credentials belong to, else ``None``.

    Always performs one hash check so response time does not reveal whether
    the username exists. Run it in a thread from async code.
    """
    user = get_user_by_username(username)
    stored_hash = user.get("password_hash") if user else None
    valid = check_password_hash(stored_hash or _DUMMY_HASH, str(password or ""))
    if not (user and stored_hash and valid and user["enabled"]):
        return None
    return user


def set_hardcover_link(user_id, token: str | None, username: str = "") -> None:
    """Link (or with ``token=None`` unlink) the user's own Hardcover account."""
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "UPDATE users SET hardcover_token = ?, hardcover_username = ?, updated_at = ? WHERE id = ?",
            (token or None, str(username or "")[:120] if token else "", utc_now_iso(), int(user_id)),
        )
        if cursor.rowcount == 0:
            raise AccountError("User not found.")
        conn.commit()


def record_login(user_id) -> None:
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (utc_now_iso(), int(user_id)))
        conn.commit()


def update_prefs(user_id, changes: dict) -> dict:
    with _lock:
        user = get_user(user_id)
        if user is None:
            raise AccountError("User not found.")
        prefs = dict(user["prefs"])
        for key, value in (changes or {}).items():
            if value is None:
                prefs.pop(key, None)
            else:
                prefs[key] = value
        conn = _get_conn()
        conn.execute("UPDATE users SET prefs = ? WHERE id = ?", (json.dumps(prefs), user["id"]))
        conn.commit()
        return prefs


# --------------------------------------------------------------------------- download locations
MEDIA_TYPES = ("13", "14", "15", "16")  # MAM main categories: audiobooks, e-books, musicology, radio


def set_download_defaults(user_id, mapping: dict, *, destinations: list[str]) -> dict:
    """Where a user's downloads go, per MAM main category. ``destinations`` are the allowed roots."""
    cleaned: dict[str, dict] = {}
    for main_cat, entry in (mapping or {}).items():
        main_cat = str(main_cat).strip()
        if main_cat not in MEDIA_TYPES or not isinstance(entry, dict):
            continue
        category = str(entry.get("category") or "").strip()[:200]
        destination = str(entry.get("destination") or "").strip()
        if destination and destination not in destinations:
            raise AccountError(f"'{destination}' isn't one of the destinations in Settings → Organize.")
        if category or destination:
            cleaned[main_cat] = {"category": category, "destination": destination}
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("UPDATE users SET download_defaults = ? WHERE id = ?", (json.dumps(cleaned), int(user_id)))
        conn.commit()
        if cursor.rowcount == 0:
            raise AccountError("User not found.")
    return cleaned


# --------------------------------------------------------------------------- notifications
def set_notifications(user_id, settings: dict) -> None:
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE users SET notifications = ? WHERE id = ?", (json.dumps(settings or {}), int(user_id)))
        conn.commit()


# --------------------------------------------------------------------------- content limits
def set_content_limits(user_id, data: dict) -> dict:
    from .permissions import content_limits

    cleaned = content_limits({"content_limits": data or {}})
    stored = {key: value for key, value in cleaned.items() if value}
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("UPDATE users SET content_limits = ? WHERE id = ?", (json.dumps(stored), int(user_id)))
        conn.commit()
        if cursor.rowcount == 0:
            raise AccountError("User not found.")
    return cleaned


# --------------------------------------------------------------------------- usage limits
def set_usage_limits(user_id, data: dict) -> None:
    """``data`` is already validated (``limits.normalize`` plus ``custom``)."""
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("UPDATE users SET usage_limits = ? WHERE id = ?", (json.dumps(data or {}), int(user_id)))
        conn.commit()
        if cursor.rowcount == 0:
            raise AccountError("User not found.")


def request_times(user_id, since: datetime) -> list[str]:
    """When ``user_id`` made requests since ``since`` (oldest first), not counting ones they cancelled."""
    with _lock:
        rows = _get_conn().execute(
            "SELECT created_at FROM book_requests WHERE user_id = ? AND kind IN ('request', 'wish') "
            "AND status != 'cancelled' "
            "AND created_at >= ? ORDER BY created_at",
            (int(user_id), since.isoformat()),
        ).fetchall()
    return [row[0] for row in rows]


def download_usage(user_id, since: datetime) -> list[tuple[str, int]]:
    """``(created_at, size_bytes)`` of downloads made directly for ``user_id`` since ``since``, oldest first.

    Approved requests aren't included: an administrator chose to download those.
    """
    with _lock:
        rows = _get_conn().execute(
            "SELECT created_at, size_bytes FROM downloads WHERE user_id = ? AND source IN ('direct', 'watch') "
            "AND created_at >= ? ORDER BY created_at",
            (int(user_id), since.isoformat()),
        ).fetchall()
    return [(row[0], int(row[1] or 0)) for row in rows]


# --------------------------------------------------------------------------- Send to Kindle
KINDLE_DOMAINS = ("kindle.com", "free.kindle.com", "kindle.cn")


def normalize_kindle_email(value) -> str:
    """A personal Send to Kindle address, or "" to clear it.

    Only Amazon's Kindle domains: MouseSearch emails these with the
    administrator's mail server, so it must not become a way to email anyone.
    """
    address = str(value or "").strip().lower()
    if not address:
        return ""
    local, _, domain = address.rpartition("@")
    if not local or domain not in KINDLE_DOMAINS or not re.fullmatch(r"[a-z0-9._+-]+", local):
        raise AccountError("Use your Send to Kindle address, ending in @kindle.com (find it in your Amazon account).")
    return address


def set_kindle_email(user_id, value) -> str:
    address = normalize_kindle_email(value)
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE users SET kindle_email = ? WHERE id = ?", (address, int(user_id)))
        conn.commit()
    return address


# --------------------------------------------------------------------------- profile pictures
AVATAR_TYPES = ("image/png", "image/jpeg", "image/webp")
AVATAR_MAX_BYTES = 512 * 1024


def avatar_type(data: bytes) -> str | None:
    """The image type of ``data`` from its signature, if it is one MouseSearch accepts."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def set_avatar(user_id, data: bytes) -> str:
    """Store ``data`` as this user's picture; returns its version (a hash of the image)."""
    if not data:
        raise AccountError("Choose a picture.")
    if len(data) > AVATAR_MAX_BYTES:
        raise AccountError("That picture is too large (512 KB at most).")
    content_type = avatar_type(data)
    if content_type is None:
        raise AccountError("Use a PNG, JPEG or WebP picture.")
    now = utc_now_iso()
    version = hashlib.sha256(data).hexdigest()[:16]
    with _lock:
        conn = _get_conn()
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (int(user_id),)).fetchone() is None:
            raise AccountError("User not found.")
        conn.execute(
            "INSERT INTO avatars (user_id, content_type, data, updated_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET content_type = excluded.content_type, data = excluded.data, "
            "updated_at = excluded.updated_at",
            (int(user_id), content_type, sqlite3.Binary(data), now),
        )
        conn.execute("UPDATE users SET avatar_version = ? WHERE id = ?", (version, int(user_id)))
        conn.commit()
    return version


def get_avatar(user_id) -> tuple[str, bytes, str] | None:
    """``(content_type, data, updated_at)`` for this user's picture, or ``None``."""
    try:
        user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    with _lock:
        row = _get_conn().execute(
            "SELECT content_type, data, updated_at FROM avatars WHERE user_id = ?", (user_id,)
        ).fetchone()
    return (row["content_type"], bytes(row["data"]), row["updated_at"]) if row else None


def delete_avatar(user_id) -> None:
    with _lock:
        conn = _get_conn()
        conn.execute("DELETE FROM avatars WHERE user_id = ?", (int(user_id),))
        conn.execute("UPDATE users SET avatar_version = NULL WHERE id = ?", (int(user_id),))
        conn.commit()


# --------------------------------------------------------------------------- identities
def find_identity_user(provider: str, subject: str) -> dict | None:
    with _lock:
        row = _get_conn().execute(
            "SELECT user_id FROM user_identities WHERE provider = ? AND subject = ? COLLATE NOCASE",
            (provider, str(subject)),
        ).fetchone()
        if row is None:
            return None
        _get_conn().execute(
            "UPDATE user_identities SET last_used_at = ? WHERE provider = ? AND subject = ? COLLATE NOCASE",
            (utc_now_iso(), provider, str(subject)),
        )
        _get_conn().commit()
        return get_user(row["user_id"])


def link_identity(user_id, provider: str, subject: str, label: str = "") -> None:
    subject = str(subject or "").strip()
    if not subject:
        raise AccountError("An identity needs a subject.")
    with _lock:
        conn = _get_conn()
        existing = conn.execute(
            "SELECT user_id FROM user_identities WHERE provider = ? AND subject = ? COLLATE NOCASE",
            (provider, subject),
        ).fetchone()
        if existing and existing["user_id"] != int(user_id):
            raise AccountError(f"'{subject}' is already linked to another user.")
        if existing is None:
            conn.execute(
                "INSERT INTO user_identities (provider, subject, user_id, created_at, last_used_at, label) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (provider, subject, int(user_id), utc_now_iso(), utc_now_iso(), str(label or "")[:255]),
            )
            conn.commit()
        elif label:
            conn.execute(
                "UPDATE user_identities SET label = ? WHERE provider = ? AND subject = ? COLLATE NOCASE",
                (str(label)[:255], provider, subject),
            )
            conn.commit()


def list_identities_for(user_id) -> list[dict]:
    with _lock:
        rows = _get_conn().execute(
            "SELECT provider, subject, label, last_used_at FROM user_identities WHERE user_id = ? "
            "ORDER BY provider, subject", (int(user_id),)
        ).fetchall()
    return [dict(row) for row in rows]


def unlink_identity(user_id, provider: str, subject: str) -> bool:
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "DELETE FROM user_identities WHERE user_id = ? AND provider = ? AND subject = ? COLLATE NOCASE",
            (int(user_id), provider, str(subject)),
        )
        conn.commit()
        return cursor.rowcount > 0


# --------------------------------------------------------------------------- sign-in methods
def sign_in_methods(user_id, *, proxy_enabled: bool = False, oauth_providers: set[str] | None = None) -> list[str]:
    """Ways ``user_id`` can currently sign in, e.g. ``["password", "passkey:2", "oauth:google"]``.

    Proxy identities only count while proxy sign-in is on, and OAuth links
    only for providers in ``oauth_providers`` (the enabled ones).
    """
    user = get_user(user_id)
    if user is None:
        return []
    methods = ["password"] if user["has_password"] else []
    passkeys = count_passkeys(user_id)
    if passkeys:
        methods.append(f"passkey:{passkeys}")
    for identity in list_identities_for(user_id):
        provider = identity["provider"]
        if provider == "proxy" and proxy_enabled:
            methods.append("proxy")
        elif provider.startswith("oauth:") and oauth_providers is not None and provider[6:] in oauth_providers:
            methods.append(provider)
    return methods


# --------------------------------------------------------------------------- passkeys
def webauthn_handle(user_id) -> bytes:
    """The user's WebAuthn user handle, created on first use."""
    import base64
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT webauthn_handle FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            raise AccountError("User not found.")
        handle = row["webauthn_handle"]
        if not handle:
            handle = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
            conn.execute("UPDATE users SET webauthn_handle = ? WHERE id = ?", (handle, int(user_id)))
            conn.commit()
    return base64.urlsafe_b64decode(handle + "=" * (-len(handle) % 4))


def user_by_webauthn_handle(handle: bytes) -> dict | None:
    import base64
    encoded = base64.urlsafe_b64encode(bytes(handle)).decode().rstrip("=")
    with _lock:
        row = _get_conn().execute("SELECT id FROM users WHERE webauthn_handle = ?", (encoded,)).fetchone()
    return get_user(row["id"]) if row else None


def _passkey_from_row(row) -> dict:
    item = dict(row)
    item["backed_up"] = bool(item["backed_up"])
    try:
        item["transports"] = json.loads(item.get("transports") or "[]")
    except (TypeError, ValueError):
        item["transports"] = []
    return item


def add_passkey(user_id, *, credential_id: str, public_key: bytes, sign_count: int, transports=None,
                name: str = "", backed_up: bool = False) -> dict:
    with _lock:
        conn = _get_conn()
        if conn.execute("SELECT 1 FROM passkeys WHERE credential_id = ?", (credential_id,)).fetchone():
            raise AccountError("That passkey is already registered.")
        conn.execute(
            "INSERT INTO passkeys (credential_id, user_id, public_key, sign_count, transports, name, backed_up, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (credential_id, int(user_id), bytes(public_key), int(sign_count), json.dumps(list(transports or [])),
             str(name or "").strip()[:80] or "Passkey", 1 if backed_up else 0, utc_now_iso()),
        )
        conn.commit()
        return get_passkey(credential_id)


def get_passkey(credential_id: str) -> dict | None:
    with _lock:
        row = _get_conn().execute("SELECT * FROM passkeys WHERE credential_id = ?", (str(credential_id),)).fetchone()
    return _passkey_from_row(row) if row else None


def list_passkeys(user_id) -> list[dict]:
    with _lock:
        rows = _get_conn().execute(
            "SELECT * FROM passkeys WHERE user_id = ? ORDER BY created_at", (int(user_id),)
        ).fetchall()
    return [_passkey_from_row(row) for row in rows]


def count_passkeys(user_id) -> int:
    with _lock:
        return int(_get_conn().execute("SELECT COUNT(*) FROM passkeys WHERE user_id = ?", (int(user_id),)).fetchone()[0])


def record_passkey_use(credential_id: str, sign_count: int) -> None:
    with _lock:
        conn = _get_conn()
        conn.execute(
            "UPDATE passkeys SET sign_count = ?, last_used_at = ? WHERE credential_id = ?",
            (int(sign_count), utc_now_iso(), str(credential_id)),
        )
        conn.commit()


def delete_passkey(user_id, credential_id: str) -> bool:
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "DELETE FROM passkeys WHERE user_id = ? AND credential_id = ?", (int(user_id), str(credential_id))
        )
        conn.commit()
        return cursor.rowcount > 0


def delete_all_passkeys(user_id) -> int:
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("DELETE FROM passkeys WHERE user_id = ?", (int(user_id),))
        conn.commit()
        return cursor.rowcount


# --------------------------------------------------------------------------- one-time sign-in links
def create_signin_link(user_id, *, lifetime: timedelta, created_by: str = "") -> str:
    """A single-use token that signs ``user_id`` in once (for setup or recovery)."""
    if get_user(user_id) is None:
        raise AccountError("User not found.")
    token = secrets.token_urlsafe(32)
    now = utc_now()
    with _lock:
        conn = _get_conn()
        conn.execute("DELETE FROM signin_links WHERE expires_at <= ? OR used_at IS NOT NULL", (now.isoformat(),))
        conn.execute(
            "INSERT INTO signin_links (token_hash, user_id, created_by, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            (_token_hash(token), int(user_id), str(created_by)[:64], now.isoformat(), (now + lifetime).isoformat()),
        )
        conn.commit()
    return token


def redeem_signin_link(token: str) -> dict | None:
    """Use up a sign-in link; returns its enabled user, or ``None`` if invalid, used or expired."""
    if not token:
        return None
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "UPDATE signin_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?",
            (now, _token_hash(token), now),
        )
        if cursor.rowcount == 0:
            conn.commit()
            return None
        row = conn.execute("SELECT user_id FROM signin_links WHERE token_hash = ?", (_token_hash(token),)).fetchone()
        conn.commit()
    user = get_user(row["user_id"]) if row else None
    return user if user and user["enabled"] else None


# --------------------------------------------------------------------------- invitations
MAX_INVITE_USES = 25


def _invite_from_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    invite = dict(row)
    invite.pop("token_hash", None)
    try:
        invite["joined"] = json.loads(invite.get("joined") or "[]")
    except (TypeError, ValueError):
        invite["joined"] = []
    expires = parse_iso(invite["expires_at"])
    invite["usable"] = (not invite["revoked_at"] and invite["uses"] < invite["max_uses"]
                        and expires is not None and expires > utc_now())
    return invite


def create_invite(*, lifetime: timedelta, download_policy=POLICY_APPROVAL, max_uses: int = 1, label: str = "",
                  created_by: str = "") -> tuple[str, dict]:
    """A link people use to create their own account (always a user, never an administrator)."""
    max_uses = max(1, min(int(max_uses or 1), MAX_INVITE_USES))
    token = secrets.token_urlsafe(32)
    now = utc_now()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "INSERT INTO invites (token_hash, label, download_policy, max_uses, created_by, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (_token_hash(token), str(label or "").strip()[:120], normalize_policy(download_policy), max_uses,
             str(created_by)[:64], now.isoformat(), (now + lifetime).isoformat()),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM invites WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return token, _invite_from_row(row)


def find_invite(token: str) -> dict | None:
    """The invitation for ``token`` if it can still be used."""
    if not token:
        return None
    with _lock:
        row = _get_conn().execute("SELECT * FROM invites WHERE token_hash = ?", (_token_hash(token),)).fetchone()
    invite = _invite_from_row(row)
    return invite if invite and invite["usable"] else None


def list_invites(*, limit: int = 50) -> list[dict]:
    with _lock:
        rows = _get_conn().execute("SELECT * FROM invites ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [_invite_from_row(row) for row in rows]


def revoke_invite(invite_id) -> bool:
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("UPDATE invites SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
                              (utc_now_iso(), int(invite_id)))
        conn.commit()
        return cursor.rowcount > 0


def join_with_invite(token: str, username, *, password_hash: str | None = None, display_name: str = "") -> dict:
    """Use up one place on an invitation and create the account it's for, in one step."""
    with _lock:
        invite = find_invite(token)
        if invite is None:
            raise AccountError("This invitation has expired or was already used. Ask for a new one.")
        user = create_user(username, password_hash=password_hash, role=ROLE_USER,
                           download_policy=invite["download_policy"], display_name=display_name)
        conn = _get_conn()
        conn.execute(
            "UPDATE invites SET uses = uses + 1, joined = ? WHERE id = ?",
            (json.dumps((invite["joined"] + [user["username"]])[-MAX_INVITE_USES:]), invite["id"]),
        )
        conn.commit()
    return user


# --------------------------------------------------------------------------- sessions
def create_session(user_id, *, lifetime: timedelta, ip: str = "", user_agent: str = "") -> str:
    """Start a login session and return its token (only its hash is stored)."""
    token = secrets.token_urlsafe(32)
    now = utc_now()
    with _lock:
        conn = _get_conn()
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, created_at, last_seen_at, expires_at, ip, user_agent) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                _token_hash(token),
                int(user_id),
                now.isoformat(),
                now.isoformat(),
                (now + lifetime).isoformat(),
                str(ip or "")[:64],
                str(user_agent or "")[:255],
            ),
        )
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now.isoformat(),))
        conn.commit()
    return token


def resolve_session(token: str | None) -> dict | None:
    """The enabled user owning an unexpired session token, else ``None``."""
    if not token:
        return None
    token_hash = _token_hash(token)
    now = utc_now()
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT * FROM sessions WHERE token_hash = ?", (token_hash,)).fetchone()
        if row is None:
            return None
        expires_at = parse_iso(row["expires_at"])
        if expires_at is None or expires_at <= now:
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
            conn.commit()
            return None
        user = get_user(row["user_id"])
        if user is None or not user["enabled"]:
            return None
        last_seen = parse_iso(row["last_seen_at"])
        if last_seen is None or (now - last_seen).total_seconds() > SESSION_TOUCH_INTERVAL_SECONDS:
            conn.execute("UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?", (now.isoformat(), token_hash))
            conn.commit()
        return user


def revoke_session(token: str | None) -> None:
    if not token:
        return
    with _lock:
        conn = _get_conn()
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        conn.commit()


def _revoke_user_sessions_locked(conn, user_id: int, keep_session_token: str | None) -> int:
    if keep_session_token:
        cursor = conn.execute(
            "DELETE FROM sessions WHERE user_id = ? AND token_hash != ?",
            (user_id, _token_hash(keep_session_token)),
        )
    else:
        cursor = conn.execute("DELETE FROM sessions WHERE user_id = ?", (user_id,))
    return cursor.rowcount


def revoke_user_sessions(user_id, *, keep_session_token: str | None = None) -> int:
    with _lock:
        conn = _get_conn()
        removed = _revoke_user_sessions_locked(conn, int(user_id), keep_session_token)
        conn.commit()
        return removed


def list_sessions(user_id, *, current_token: str | None = None) -> list[dict]:
    current_hash = _token_hash(current_token) if current_token else None
    with _lock:
        rows = _get_conn().execute(
            "SELECT * FROM sessions WHERE user_id = ? AND expires_at > ? ORDER BY last_seen_at DESC",
            (int(user_id), utc_now_iso()),
        ).fetchall()
    return [
        {
            "id": row["token_hash"][:16],
            "created_at": row["created_at"],
            "last_seen_at": row["last_seen_at"],
            "expires_at": row["expires_at"],
            "ip": row["ip"],
            "user_agent": row["user_agent"],
            "current": row["token_hash"] == current_hash,
        }
        for row in rows
    ]


# --------------------------------------------------------------------------- book requests
def _request_from_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    item["is_free"] = bool(item["is_free"])
    try:
        item["payload"] = json.loads(item.get("payload") or "{}")
    except (TypeError, ValueError):
        item["payload"] = {}
    return item


def create_request(user: dict, torrent: dict, *, note: str = "", kind: str = "request") -> dict:
    """Record a request (or problem report) for ``torrent`` (a server-verified MAM result) by ``user``.

    A user asking twice for the same torrent while it is still pending gets
    their existing request back instead of a duplicate.
    """
    torrent_id = str(torrent.get("id") or "").strip()
    if not torrent_id.isdigit():
        raise AccountError("A request needs a MyAnonaMouse torrent id.")
    if kind not in REQUEST_KINDS:
        raise AccountError("Unknown kind of request.")
    existing = find_open_request(user["id"], torrent_id, kind=kind, username=user["username"])
    if existing:
        return existing
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "INSERT INTO book_requests (user_id, username, torrent_id, title, author, narrator, size, main_cat, "
            "is_free, payload, note, kind, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (
                user["id"],
                user["username"],
                torrent_id,
                str(torrent.get("title") or "")[:500],
                str(torrent.get("author") or "")[:500],
                str(torrent.get("narrator") or "")[:500],
                str(torrent.get("size") or "")[:40],
                str(torrent.get("main_cat") or "")[:10],
                1 if torrent.get("is_free") else 0,
                json.dumps(torrent.get("payload") or {}),
                str(note or "").strip()[:1000],
                kind,
                now,
                now,
            ),
        )
        conn.commit()
        return get_request(cursor.lastrowid)


def create_wish(user: dict, book: dict, *, note: str = "") -> tuple[dict, bool]:
    """Ask for a book that isn't on MAM. ``book``: title, author, main_cat ("" = any format), payload.

    Returns ``(request, created)``; asking again for a pending wish returns the existing one.
    """
    title = str(book.get("title") or "").strip()[:500]
    if not title:
        raise AccountError("Say which book you'd like.")
    author = str(book.get("author") or "").strip()[:500]
    for item in list_requests(user_id=user["id"], statuses=("pending",)) if user.get("id") is not None else []:
        if item["kind"] == "wish" and item["title"].lower() == title.lower() and item["author"].lower() == author.lower():
            return item, False
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "INSERT INTO book_requests (user_id, username, torrent_id, title, author, main_cat, payload, note, kind, "
            "status, created_at, updated_at) VALUES (?, ?, '', ?, ?, ?, ?, ?, 'wish', 'pending', ?, ?)",
            (user["id"], user["username"], title, author, str(book.get("main_cat") or "")[:10],
             json.dumps(book.get("payload") or {}), str(note or "").strip()[:1000], now, now),
        )
        conn.commit()
        return get_request(cursor.lastrowid), True


def wishes_to_check(*, checked_before: datetime, limit: int = 10) -> list[dict]:
    """Pending wishes not looked for since ``checked_before``, least recently checked first."""
    with _lock:
        rows = _get_conn().execute(
            "SELECT * FROM book_requests WHERE kind = 'wish' AND status = 'pending' "
            "AND (checked_at IS NULL OR checked_at < ?) ORDER BY COALESCE(checked_at, '') , id LIMIT ?",
            (checked_before.isoformat(), max(1, int(limit))),
        ).fetchall()
    return [_request_from_row(row) for row in rows]


def mark_wish_checked(request_id) -> None:
    with _lock:
        conn = _get_conn()
        conn.execute("UPDATE book_requests SET checked_at = ? WHERE id = ?", (utc_now_iso(), int(request_id)))
        conn.commit()


def fulfil_wish(request_id, torrent: dict) -> dict | None:
    """A wish's book is on MAM now: it becomes an ordinary pending request for that torrent."""
    item = get_request(request_id)
    if item is None or item["kind"] != "wish" or item["status"] != "pending":
        return None
    payload = dict(torrent.get("payload") or {})
    payload["wish"] = {"title": item["title"], "author": item["author"], **(item.get("payload") or {})}
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "UPDATE book_requests SET kind = 'request', torrent_id = ?, title = ?, author = ?, narrator = ?, size = ?, "
            "main_cat = ?, is_free = ?, payload = ?, checked_at = ?, updated_at = ? "
            "WHERE id = ? AND kind = 'wish' AND status = 'pending'",
            (
                str(torrent.get("id") or "").strip(),
                str(torrent.get("title") or item["title"])[:500],
                str(torrent.get("author") or item["author"])[:500],
                str(torrent.get("narrator") or "")[:500],
                str(torrent.get("size") or "")[:40],
                str(torrent.get("main_cat") or "")[:10],
                1 if torrent.get("is_free") else 0,
                json.dumps(payload),
                now,
                now,
                int(request_id),
            ),
        )
        conn.commit()
        if cursor.rowcount == 0:
            return None
    return get_request(request_id)


def get_request(request_id) -> dict | None:
    try:
        request_id = int(request_id)
    except (TypeError, ValueError):
        return None
    with _lock:
        row = _get_conn().execute("SELECT * FROM book_requests WHERE id = ?", (request_id,)).fetchone()
    return _request_from_row(row)


def find_open_request(user_id, torrent_id, *, kind: str = "request", username: str = "guest") -> dict | None:
    """The pending request ``user_id`` made for this torrent.

    ``user_id=None`` means guests (who share one name, ``username``), so a book
    two guests asked for is one request.
    """
    if user_id is None:
        who, args = "user_id IS NULL AND username = ?", [str(username)]
    else:
        who, args = "user_id = ?", [int(user_id)]
    with _lock:
        row = _get_conn().execute(
            f"SELECT * FROM book_requests WHERE {who} AND torrent_id = ? AND kind = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (*args, str(torrent_id), kind),
        ).fetchone()
    return _request_from_row(row)


def list_requests(*, user_id=None, statuses: tuple[str, ...] | None = None, limit: int = 200) -> list[dict]:
    sql = "SELECT * FROM book_requests"
    clauses, args = [], []
    if user_id is not None:
        clauses.append("user_id = ?")
        args.append(int(user_id))
    if statuses:
        clauses.append(f"status IN ({', '.join('?' for _ in statuses)})")
        args.extend(statuses)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END, created_at DESC, id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    with _lock:
        rows = _get_conn().execute(sql, args).fetchall()
    return [_request_from_row(row) for row in rows]


def count_requests(status: str = "pending") -> int:
    with _lock:
        return int(_get_conn().execute(
            "SELECT COUNT(*) FROM book_requests WHERE status = ?", (status,)
        ).fetchone()[0])


def update_request(request_id, *, expected_status: str | None = None, **fields) -> dict | None:
    """Update a request; with ``expected_status`` only if it is still in that state.

    Returns the updated request, or ``None`` if it does not exist or its status
    had already moved on (so two admins cannot both approve one request).
    """
    allowed = {"status", "decided_by", "decided_at", "decision_note", "torrent_hash"}
    updates = {key: value for key, value in fields.items() if key in allowed}
    if "status" in updates and updates["status"] not in REQUEST_STATUSES:
        raise AccountError("Unknown request status.")
    updates["updated_at"] = utc_now_iso()
    assignments = ", ".join(f"{column} = ?" for column in updates)
    sql = f"UPDATE book_requests SET {assignments} WHERE id = ?"
    args: list[Any] = [*updates.values(), int(request_id)]
    if expected_status is not None:
        sql += " AND status = ?"
        args.append(expected_status)
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(sql, args)
        conn.commit()
        if cursor.rowcount == 0:
            return None
    return get_request(request_id)


def delete_request(request_id) -> bool:
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("DELETE FROM book_requests WHERE id = ?", (int(request_id),))
        conn.commit()
        return cursor.rowcount > 0


# --------------------------------------------------------------------------- download history
# How a download happened: someone's own download, an approved request, or a watch.
DOWNLOAD_SOURCES = ("direct", "request", "watch")


def _download_from_row(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    item = dict(row)
    item["is_free"] = bool(item["is_free"])
    item["used_wedge"] = bool(item["used_wedge"])
    return item


def record_download(*, username: str = "", torrent_id="", torrent_hash: str | None = None, title: str = "",
                    author: str = "", main_cat="", size_bytes: int = 0, is_free: bool = False,
                    used_wedge: bool = False, source: str = "direct", approved_by: str = "") -> dict:
    """Remember a download that reached the torrent client, and who it was for."""
    username = str(username or "").strip()
    user = get_user_by_username(username) if username and username != "guest" else None
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "INSERT INTO downloads (user_id, username, torrent_id, torrent_hash, title, author, main_cat, size_bytes, "
            "is_free, used_wedge, source, approved_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                user["id"] if user else None,
                username[:64],
                str(torrent_id or "").strip()[:20],
                (str(torrent_hash).strip().lower()[:64] or None) if torrent_hash else None,
                str(title or "")[:500],
                str(author or "")[:500],
                str(main_cat or "")[:10],
                max(0, int(size_bytes or 0)),
                1 if is_free else 0,
                1 if used_wedge else 0,
                source if source in DOWNLOAD_SOURCES else "direct",
                str(approved_by or "")[:64],
                utc_now_iso(),
            ),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM downloads WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return _download_from_row(row)


def downloads_to_watch(since: datetime) -> list[dict]:
    """Downloads since ``since`` with a known hash that haven't seeded their 72 hours yet.

    Only the newest download of each torrent counts: downloading it again replaces the old copy.
    """
    with _lock:
        rows = _get_conn().execute(
            "SELECT * FROM downloads WHERE torrent_hash IS NOT NULL AND satisfied_at IS NULL "
            "AND seeding_dismissed_at IS NULL AND created_at >= ? ORDER BY id DESC",
            (since.isoformat(),),
        ).fetchall()
        newest = {row["torrent_id"]: row["id"] for row in _get_conn().execute(
            "SELECT torrent_id, MAX(id) AS id FROM downloads WHERE torrent_id != '' AND created_at >= ? "
            "GROUP BY torrent_id", (since.isoformat(),)).fetchall()}
    seen: set[str] = set()
    items = []
    for row in rows:
        if row["torrent_hash"] in seen or (row["torrent_id"] and newest.get(row["torrent_id"], row["id"]) != row["id"]):
            continue
        seen.add(row["torrent_hash"])
        items.append(_download_from_row(row))
    return items


def recent_download_hashes(limit: int = 20) -> list[dict]:
    """The newest downloads with a known hash, one per torrent: ``{"torrent_hash", "torrent_id", "title"}``."""
    with _lock:
        rows = _get_conn().execute(
            "SELECT torrent_hash, torrent_id, title, MAX(id) AS id FROM downloads WHERE torrent_hash IS NOT NULL "
            "GROUP BY torrent_hash ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [{"torrent_hash": row["torrent_hash"], "torrent_id": row["torrent_id"], "title": row["title"]} for row in rows]


def dismiss_seeding_warning(download_id) -> bool:
    """Stop warning about a download's seeding (every row for its torrent)."""
    with _lock:
        conn = _get_conn()
        row = conn.execute("SELECT torrent_hash FROM downloads WHERE id = ?", (int(download_id),)).fetchone()
        if row is None or not row["torrent_hash"]:
            return False
        conn.execute("UPDATE downloads SET seeding_dismissed_at = ? WHERE torrent_hash = ? AND seeding_dismissed_at IS NULL",
                     (utc_now_iso(), row["torrent_hash"]))
        conn.commit()
        return True


def update_download_seeding(torrent_hash: str, *, state: str, seeded_seconds: int | None = None,
                            satisfied: bool = False) -> int:
    """Record what the torrent client says about a download (every row for that hash)."""
    torrent_hash = str(torrent_hash or "").strip().lower()
    if not torrent_hash:
        return 0
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "UPDATE downloads SET client_state = ?, client_checked_at = ?, "
            "seeded_seconds = CASE WHEN ? IS NULL THEN seeded_seconds "
            "  ELSE MAX(COALESCE(seeded_seconds, 0), ?) END, "
            "satisfied_at = CASE WHEN ? THEN COALESCE(satisfied_at, ?) ELSE satisfied_at END "
            "WHERE torrent_hash = ? AND satisfied_at IS NULL",
            (str(state or "")[:40], now, seeded_seconds, seeded_seconds, 1 if satisfied else 0, now, torrent_hash),
        )
        conn.commit()
        return cursor.rowcount


def set_download_hash(torrent_id, torrent_hash: str) -> int:
    """Fill in the hash of recent downloads of ``torrent_id`` once the torrent client reports it."""
    torrent_id = str(torrent_id or "").strip()
    torrent_hash = str(torrent_hash or "").strip().lower()
    if not torrent_id or not torrent_hash:
        return 0
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "UPDATE downloads SET torrent_hash = ? WHERE torrent_id = ? AND torrent_hash IS NULL",
            (torrent_hash, torrent_id),
        )
        conn.commit()
        return cursor.rowcount


def download_share(since: datetime) -> list[dict]:
    """How much each person downloaded since ``since``, and how much of it cost ratio (wasn't freeleech)."""
    with _lock:
        rows = _get_conn().execute(
            "SELECT username, COUNT(*) AS count, COALESCE(SUM(size_bytes), 0) AS bytes, "
            "COALESCE(SUM(CASE WHEN is_free = 0 THEN size_bytes ELSE 0 END), 0) AS ratio_bytes "
            "FROM downloads WHERE created_at >= ? GROUP BY username ORDER BY ratio_bytes DESC, bytes DESC, username",
            (since.isoformat(),),
        ).fetchall()
    return [{"username": row["username"], "count": row["count"], "bytes": row["bytes"],
             "ratio_bytes": row["ratio_bytes"]} for row in rows]


def list_downloads(*, user_id=None, limit: int = 100, before_id: int | None = None) -> list[dict]:
    """Newest first; ``user_id`` limits it to one person's."""
    clauses, args = [], []
    if user_id is not None:
        clauses.append("user_id = ?")
        args.append(int(user_id))
    if before_id:
        clauses.append("id < ?")
        args.append(int(before_id))
    sql = "SELECT * FROM downloads"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 500)))
    with _lock:
        rows = _get_conn().execute(sql, args).fetchall()
    return [_download_from_row(row) for row in rows]


def wedge_downloads_for(torrent_ids) -> dict[str, dict]:
    """The most recent wedge-using download recorded for each of these torrents (who it was for)."""
    ids = [str(tid) for tid in dict.fromkeys(torrent_ids or []) if str(tid or "").strip()]
    if not ids:
        return {}
    with _lock:
        rows = _get_conn().execute(
            f"SELECT * FROM downloads WHERE used_wedge = 1 AND torrent_id IN ({', '.join('?' for _ in ids)}) "
            "ORDER BY id",
            ids,
        ).fetchall()
    return {row["torrent_id"]: _download_from_row(row) for row in rows}


def delete_download(download_id) -> bool:
    with _lock:
        conn = _get_conn()
        cursor = conn.execute("DELETE FROM downloads WHERE id = ?", (int(download_id),))
        conn.commit()
        return cursor.rowcount > 0
