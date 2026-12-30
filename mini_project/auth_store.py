"""SQLite-backed unique user registration, scrypt password hashing, invites, and signed sessions."""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HANDLE_PATTERN = re.compile(r"^[a-zA-Z0-9_.-]{3,24}$")
RESERVED_HANDLES = frozenset({"everyone", "room", "all", "system", "bot", "guest", "anonymous"})
SESSION_TTL_SECONDS = 7 * 24 * 3600
MAX_AUTH_FAILURES = 8
RATE_LIMIT_WINDOW_SECONDS = 60.0

AVATAR_COLORS = (
    "#38bdf8",
    "#34d399",
    "#f472b6",
    "#a78bfa",
    "#fbbf24",
    "#fb7185",
    "#2dd4bf",
    "#60a5fa",
)


class AuthError(Exception):
    """Authentication or registration error carrying an HTTP status code."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


def _utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return f"scrypt${salt.hex()}${derived.hex()}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, salt_hex, expected_hex = stored_hash.split("$", 2)
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    salt = bytes.fromhex(salt_hex)
    expected = bytes.fromhex(expected_hex)
    actual = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return hmac.compare_digest(actual, expected)


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _color_for_uid(uid: str) -> str:
    idx = int(hashlib.sha1(uid.encode("utf-8")).hexdigest()[:8], 16) % len(AVATAR_COLORS)
    return AVATAR_COLORS[idx]


def normalize_handle(raw: str) -> str:
    cleaned = raw.strip().lstrip("@")
    if not HANDLE_PATTERN.match(cleaned):
        raise AuthError(
            "Handle must be 3-24 characters using only letters, numbers, '.', '_' or '-'.",
            400,
        )
    lowered = cleaned.lower()
    if lowered in RESERVED_HANDLES:
        raise AuthError(f"Handle @{lowered} is reserved.", 400)
    return f"@{lowered}"


def detect_device_label(raw_label: str, user_agent: str) -> str:
    cleaned = raw_label.strip()[:32]
    if cleaned:
        return cleaned
    ua = user_agent.lower()
    if "android" in ua:
        return "Android"
    if "iphone" in ua or "ipad" in ua:
        return "iOS"
    if "windows" in ua:
        return "Windows Browser"
    if "mac os" in ua or "macintosh" in ua:
        return "macOS Browser"
    if "linux" in ua:
        return "Linux Browser"
    return "Web Client"


class AuthStore:
    """Thread-safe SQLite store for unique user registration and session auth."""

    def __init__(self, db_path: Path, registration_mode: str = "invite") -> None:
        if registration_mode not in ("invite", "open"):
            raise ValueError("registration_mode must be 'invite' or 'open'")
        self.db_path = Path(db_path)
        self.registration_mode = registration_mode
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = defaultdict(list)

        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON;")
        self._conn.execute("PRAGMA journal_mode = WAL;")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_uid TEXT NOT NULL UNIQUE,
                    handle TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    display_name TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'member',
                    password_hash TEXT NOT NULL,
                    color TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS invites (
                    code TEXT PRIMARY KEY,
                    created_by_uid TEXT,
                    max_uses INTEGER NOT NULL DEFAULT 1,
                    used_count INTEGER NOT NULL DEFAULT 0,
                    expires_at REAL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    session_id TEXT NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    device_label TEXT NOT NULL,
                    client_ip TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_seen_at REAL NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _check_rate_limit(self, client_ip: str) -> None:
        now = time.monotonic()
        recent = [
            ts for ts in self._failures[client_ip] if now - ts < RATE_LIMIT_WINDOW_SECONDS
        ]
        self._failures[client_ip] = recent
        if len(recent) >= MAX_AUTH_FAILURES:
            raise AuthError("Too many failed attempts. Please wait 60 seconds and try again.", 429)

    def _record_failure(self, client_ip: str) -> None:
        self._failures[client_ip].append(time.monotonic())

    def _clear_failures(self, client_ip: str) -> None:
        self._failures.pop(client_ip, None)

    def has_users(self) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return bool(row and row["cnt"] > 0)

    def registration_status(self) -> dict[str, Any]:
        has_any = self.has_users()
        invite_required = has_any and self.registration_mode == "invite"
        return {
            "has_users": has_any,
            "registration_mode": self.registration_mode,
            "invite_required": invite_required,
        }

    def _issue_session_locked(
        self,
        user_row: sqlite3.Row,
        device_label: str,
        client_ip: str,
    ) -> tuple[dict[str, Any], str]:
        raw_token = secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)
        session_id = f"#{secrets.token_hex(2)}"
        while self._conn.execute(
            "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone():
            session_id = f"#{secrets.token_hex(2)}"

        now = time.time()
        expires_at = now + SESSION_TTL_SECONDS
        self._conn.execute(
            """
            INSERT INTO sessions (
                token_hash, session_id, user_id, device_label, client_ip,
                expires_at, revoked, created_at, last_seen_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
            """,
            (
                token_hash,
                session_id,
                user_row["id"],
                device_label,
                client_ip,
                expires_at,
                _utc_iso(),
                now,
            ),
        )
        self._conn.commit()
        profile = {
            "user_uid": user_row["user_uid"],
            "handle": user_row["handle"],
            "display_name": user_row["display_name"],
            "role": user_row["role"],
            "color": user_row["color"],
            "session_id": session_id,
            "device_label": device_label,
            "client_ip": client_ip,
        }
        return profile, raw_token

    def register(
        self,
        handle: str,
        password: str,
        display_name: str = "",
        device_label: str = "",
        invite_code: str = "",
        client_ip: str = "127.0.0.1",
        user_agent: str = "",
    ) -> tuple[dict[str, Any], str]:
        with self._lock:
            self._check_rate_limit(client_ip)

        norm_handle = normalize_handle(handle)
        if len(password) < 6 or len(password) > 128:
            raise AuthError("Password must be between 6 and 128 characters.", 400)

        clean_name = display_name.strip()[:32] or norm_handle.lstrip("@")
        clean_device = detect_device_label(device_label, user_agent)
        pw_hash = _hash_password(password)

        with self._lock:
            count_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            is_first_user = (count_row["cnt"] == 0) if count_row else True
            role = "admin" if is_first_user else "member"

            norm_invite = invite_code.strip().upper()
            if not is_first_user and self.registration_mode == "invite":
                if not norm_invite:
                    self._record_failure(client_ip)
                    raise AuthError(
                        "An invite code from an admin is required to register a new user.",
                        403,
                    )
                inv = self._conn.execute(
                    "SELECT * FROM invites WHERE code = ?", (norm_invite,)
                ).fetchone()
                now = time.time()
                if (
                    inv is None
                    or inv["revoked"]
                    or inv["used_count"] >= inv["max_uses"]
                    or (inv["expires_at"] is not None and inv["expires_at"] < now)
                ):
                    self._record_failure(client_ip)
                    raise AuthError("Invalid, expired, or already-used invite code.", 403)

            existing = self._conn.execute(
                "SELECT 1 FROM users WHERE handle = ?", (norm_handle,)
            ).fetchone()
            if existing is not None:
                self._record_failure(client_ip)
                raise AuthError(f"Handle {norm_handle} is already registered.", 409)

            user_uid = f"usr_{secrets.token_hex(8)}"
            color = _color_for_uid(user_uid)
            try:
                self._conn.execute(
                    """
                    INSERT INTO users (
                        user_uid, handle, display_name, role, password_hash,
                        color, is_active, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                    """,
                    (user_uid, norm_handle, clean_name, role, pw_hash, color, _utc_iso()),
                )
            except sqlite3.IntegrityError as exc:
                self._conn.rollback()
                raise AuthError(f"Handle {norm_handle} is already registered.", 409) from exc

            if not is_first_user and self.registration_mode == "invite" and norm_invite:
                self._conn.execute(
                    "UPDATE invites SET used_count = used_count + 1 WHERE code = ?",
                    (norm_invite,),
                )

            user_row = self._conn.execute(
                "SELECT * FROM users WHERE user_uid = ?", (user_uid,)
            ).fetchone()
            assert user_row is not None
            self._clear_failures(client_ip)
            return self._issue_session_locked(user_row, clean_device, client_ip)

    def login(
        self,
        handle: str,
        password: str,
        device_label: str = "",
        client_ip: str = "127.0.0.1",
        user_agent: str = "",
    ) -> tuple[dict[str, Any], str]:
        with self._lock:
            self._check_rate_limit(client_ip)

        norm_handle = normalize_handle(handle)
        clean_device = detect_device_label(device_label, user_agent)

        with self._lock:
            user_row = self._conn.execute(
                "SELECT * FROM users WHERE handle = ?", (norm_handle,)
            ).fetchone()
            if user_row is None or not _verify_password(password, user_row["password_hash"]):
                self._record_failure(client_ip)
                raise AuthError("Invalid handle or password.", 401)
            if not user_row["is_active"]:
                raise AuthError("This account has been deactivated by an admin.", 403)

            self._clear_failures(client_ip)
            return self._issue_session_locked(user_row, clean_device, client_ip)

    def authenticate(self, raw_token: str | None) -> dict[str, Any] | None:
        if not raw_token:
            return None
        token_hash = _hash_token(raw_token.strip())
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    s.session_id, s.device_label, s.client_ip, s.expires_at, s.revoked,
                    u.user_uid, u.handle, u.display_name, u.role, u.color, u.is_active
                FROM sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_hash = ?
                """,
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            if row["revoked"] or not row["is_active"] or row["expires_at"] < now:
                return None

            self._conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token_hash = ?",
                (now, token_hash),
            )
            self._conn.commit()
            return {
                "user_uid": row["user_uid"],
                "handle": row["handle"],
                "display_name": row["display_name"],
                "role": row["role"],
                "color": row["color"],
                "session_id": row["session_id"],
                "device_label": row["device_label"],
                "client_ip": row["client_ip"],
            }

    def logout(self, raw_token: str | None) -> str | None:
        if not raw_token:
            return None
        token_hash = _hash_token(raw_token.strip())
        with self._lock:
            row = self._conn.execute(
                "SELECT session_id FROM sessions WHERE token_hash = ?", (token_hash,)
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE sessions SET revoked = 1 WHERE token_hash = ?", (token_hash,)
            )
            self._conn.commit()
            return row["session_id"]

    def create_invite(
        self,
        admin_uid: str | None,
        max_uses: int = 1,
        expires_hours: float | None = 24.0,
    ) -> dict[str, Any]:
        if max_uses < 1 or max_uses > 100:
            raise AuthError("max_uses must be between 1 and 100.", 400)

        code = f"INV-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"
        expires_at = (time.time() + expires_hours * 3600.0) if expires_hours else None
        created_at = _utc_iso()

        with self._lock:
            while self._conn.execute(
                "SELECT 1 FROM invites WHERE code = ?", (code,)
            ).fetchone():
                code = f"INV-{secrets.token_hex(2).upper()}-{secrets.token_hex(2).upper()}"

            self._conn.execute(
                """
                INSERT INTO invites (
                    code, created_by_uid, max_uses, used_count, expires_at, revoked, created_at
                ) VALUES (?, ?, ?, 0, ?, 0, ?)
                """,
                (code, admin_uid, max_uses, expires_at, created_at),
            )
            self._conn.commit()

        return {
            "code": code,
            "max_uses": max_uses,
            "used_count": 0,
            "expires_at": expires_at,
            "revoked": False,
            "created_at": created_at,
        }

    def list_invites(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM invites ORDER BY created_at DESC LIMIT 50"
            ).fetchall()
            return [
                {
                    "code": r["code"],
                    "max_uses": r["max_uses"],
                    "used_count": r["used_count"],
                    "expired": bool(r["expires_at"] is not None and r["expires_at"] < now),
                    "revoked": bool(r["revoked"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def revoke_invite(self, code: str) -> None:
        norm = code.strip().upper()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE invites SET revoked = 1 WHERE code = ?", (norm,)
            )
            self._conn.commit()
            if cur.rowcount == 0:
                raise AuthError(f"Invite code {norm} not found.", 404)

    def list_users(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT user_uid, handle, display_name, role, color, is_active, created_at
                FROM users
                ORDER BY id ASC
                """
            ).fetchall()
            return [
                {
                    "user_uid": r["user_uid"],
                    "handle": r["handle"],
                    "display_name": r["display_name"],
                    "role": r["role"],
                    "color": r["color"],
                    "is_active": bool(r["is_active"]),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def set_user_active(
        self, admin_uid: str, target_user_uid: str, is_active: bool
    ) -> list[str]:
        if admin_uid == target_user_uid and not is_active:
            raise AuthError("You cannot deactivate your own admin account.", 400)

        with self._lock:
            target = self._conn.execute(
                "SELECT id FROM users WHERE user_uid = ?", (target_user_uid,)
            ).fetchone()
            if target is None:
                raise AuthError("User not found.", 404)

            self._conn.execute(
                "UPDATE users SET is_active = ? WHERE id = ?",
                (1 if is_active else 0, target["id"]),
            )

            revoked_session_ids: list[str] = []
            if not is_active:
                rows = self._conn.execute(
                    "SELECT session_id FROM sessions WHERE user_id = ? AND revoked = 0",
                    (target["id"],),
                ).fetchall()
                revoked_session_ids = [r["session_id"] for r in rows]
                self._conn.execute(
                    "UPDATE sessions SET revoked = 1 WHERE user_id = ?",
                    (target["id"],),
                )

            self._conn.commit()
            return revoked_session_ids

    def resolve_user_by_uid(self, user_uid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT user_uid, handle, display_name, role, color FROM users WHERE user_uid = ?",
                (user_uid,),
            ).fetchone()
            if row is None:
                return None
            return {
                "user_uid": row["user_uid"],
                "handle": row["handle"],
                "display_name": row["display_name"],
                "role": row["role"],
                "color": row["color"],
            }

    def reset_password(self, handle: str, new_password: str) -> dict[str, Any]:
        """Reset a user's password locally and revoke existing sessions."""
        norm_handle = normalize_handle(handle)
        if len(new_password) < 6 or len(new_password) > 128:
            raise AuthError("Password must be between 6 and 128 characters.", 400)

        pw_hash = _hash_password(new_password)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, user_uid, handle, role FROM users WHERE handle = ?",
                (norm_handle,),
            ).fetchone()
            if row is None:
                raise AuthError(f"User {norm_handle} not found.", 404)

            revoked_rows = self._conn.execute(
                "SELECT session_id FROM sessions WHERE user_id = ? AND revoked = 0",
                (row["id"],),
            ).fetchall()
            revoked_sids = [r["session_id"] for r in revoked_rows]

            self._conn.execute(
                "UPDATE users SET password_hash = ?, is_active = 1 WHERE id = ?",
                (pw_hash, row["id"]),
            )
            self._conn.execute(
                "UPDATE sessions SET revoked = 1 WHERE user_id = ?",
                (row["id"],),
            )
            self._conn.commit()
            return {
                "user_uid": row["user_uid"],
                "handle": row["handle"],
                "role": row["role"],
                "revoked_sessions": revoked_sids,
            }

    def change_password(
        self,
        user_uid: str,
        current_password: str,
        new_password: str,
        keep_session_id: str | None = None,
    ) -> list[str]:
        """Verify current password, set a new password, and revoke other sessions."""
        if len(new_password) < 6 or len(new_password) > 128:
            raise AuthError("New password must be between 6 and 128 characters.", 400)

        with self._lock:
            row = self._conn.execute(
                "SELECT id, password_hash, is_active FROM users WHERE user_uid = ?",
                (user_uid,),
            ).fetchone()
            if row is None or not row["is_active"]:
                raise AuthError("Account not found or deactivated.", 404)
            if not _verify_password(current_password, row["password_hash"]):
                raise AuthError("Current password is incorrect.", 401)

            pw_hash = _hash_password(new_password)
            if keep_session_id:
                revoked_rows = self._conn.execute(
                    "SELECT session_id FROM sessions WHERE user_id = ? AND revoked = 0 AND session_id != ?",
                    (row["id"], keep_session_id),
                ).fetchall()
                self._conn.execute(
                    "UPDATE sessions SET revoked = 1 WHERE user_id = ? AND session_id != ?",
                    (row["id"], keep_session_id),
                )
            else:
                revoked_rows = self._conn.execute(
                    "SELECT session_id FROM sessions WHERE user_id = ? AND revoked = 0",
                    (row["id"],),
                ).fetchall()
                self._conn.execute(
                    "UPDATE sessions SET revoked = 1 WHERE user_id = ?",
                    (row["id"],),
                )

            self._conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (pw_hash, row["id"]),
            )
            self._conn.commit()
            return [r["session_id"] for r in revoked_rows]
