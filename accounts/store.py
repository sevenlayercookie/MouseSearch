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
REQUEST_STATUSES = ("pending", "approved", "rejected", "cancelled", "failed")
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
            """
        )
        _migrate(conn)
        conn.commit()
        _conn = conn
        return conn


# Columns added after the first release; ``_migrate`` adds them to older databases.
ADDED_USER_COLUMNS = {
    "hardcover_token": "TEXT",
    "hardcover_username": "TEXT NOT NULL DEFAULT ''",
}


def _migrate(conn: sqlite3.Connection) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
    for column, definition in ADDED_USER_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE users ADD COLUMN {column} {definition}")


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
    try:
        user["prefs"] = json.loads(user.get("prefs") or "{}")
    except (TypeError, ValueError):
        user["prefs"] = {}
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
        "hardcover_linked": bool(user.get("hardcover_token")),
        "hardcover_username": user.get("hardcover_username") or "",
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
            "SELECT user_id, provider, subject, last_used_at FROM user_identities ORDER BY provider, subject"
        ).fetchall()
        session_counts = dict(_get_conn().execute(
            "SELECT user_id, COUNT(*) FROM sessions WHERE expires_at > ? GROUP BY user_id",
            (utc_now_iso(),),
        ).fetchall())
    by_user: dict[int, list[dict]] = {}
    for row in identities:
        by_user.setdefault(row["user_id"], []).append(
            {"provider": row["provider"], "subject": row["subject"], "last_used_at": row["last_used_at"]}
        )
    users = []
    for row in rows:
        user = _user_from_row(row)
        user["identities"] = by_user.get(user["id"], [])
        user["active_sessions"] = int(session_counts.get(user["id"], 0))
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


def link_identity(user_id, provider: str, subject: str) -> None:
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
                "INSERT INTO user_identities (provider, subject, user_id, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (provider, subject, int(user_id), utc_now_iso(), utc_now_iso()),
            )
            conn.commit()


def list_identities_for(user_id) -> list[dict]:
    with _lock:
        rows = _get_conn().execute(
            "SELECT provider, subject, last_used_at FROM user_identities WHERE user_id = ?", (int(user_id),)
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


def create_request(user: dict, torrent: dict, *, note: str = "") -> dict:
    """Record a request for ``torrent`` (a server-verified MAM result) by ``user``.

    A user asking twice for the same torrent while it is still pending gets
    their existing request back instead of a duplicate.
    """
    torrent_id = str(torrent.get("id") or "").strip()
    if not torrent_id.isdigit():
        raise AccountError("A request needs a MyAnonaMouse torrent id.")
    existing = find_open_request(user["id"], torrent_id)
    if existing:
        return existing
    now = utc_now_iso()
    with _lock:
        conn = _get_conn()
        cursor = conn.execute(
            "INSERT INTO book_requests (user_id, username, torrent_id, title, author, narrator, size, main_cat, "
            "is_free, payload, note, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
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
                now,
                now,
            ),
        )
        conn.commit()
        return get_request(cursor.lastrowid)


def get_request(request_id) -> dict | None:
    try:
        request_id = int(request_id)
    except (TypeError, ValueError):
        return None
    with _lock:
        row = _get_conn().execute("SELECT * FROM book_requests WHERE id = ?", (request_id,)).fetchone()
    return _request_from_row(row)


def find_open_request(user_id, torrent_id) -> dict | None:
    with _lock:
        row = _get_conn().execute(
            "SELECT * FROM book_requests WHERE user_id = ? AND torrent_id = ? AND status = 'pending' "
            "ORDER BY id DESC LIMIT 1",
            (int(user_id), str(torrent_id)),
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
