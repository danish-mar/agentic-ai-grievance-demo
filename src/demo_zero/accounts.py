"""Officer account storage, 4-tier RBAC hierarchy, and pure-stdlib RFC 6238 TOTP."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import struct
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from werkzeug.security import check_password_hash, generate_password_hash

ROLE_OFFICER = "OFFICER"  # Level 0 — Duty Officer
ROLE_SUPERVISOR = "SUPERVISOR"  # Level 1
ROLE_SENIOR_OFFICER = "SENIOR_OFFICER"  # Level 2
ROLE_ADMIN = "ADMIN"

ROLE_RANK: dict[str, int] = {
    ROLE_OFFICER: 1,
    ROLE_SUPERVISOR: 2,
    ROLE_SENIOR_OFFICER: 3,
    ROLE_ADMIN: 4,
}
ROLE_LEVEL: dict[str, int | None] = {
    ROLE_OFFICER: 0,
    ROLE_SUPERVISOR: 1,
    ROLE_SENIOR_OFFICER: 2,
    ROLE_ADMIN: None,
}
VALID_ROLES: frozenset[str] = frozenset(ROLE_RANK.keys())

_USERNAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,47}$")
_TOTP_PERIOD_SECONDS = 30
_TOTP_DIGITS = 6
MIN_PASSWORD_LEN = 8


def normalize_username(raw: str) -> str:
    return (raw or "").strip().lower()


def validate_username(raw: str) -> str:
    username = normalize_username(raw)
    if not _USERNAME_RE.match(username):
        raise ValueError(
            "Username must be 2–48 lowercase characters (letters, digits, '.', '_', '-')."
        )
    return username


def validate_role(raw: str) -> str:
    role = (raw or "").strip().upper()
    if role not in VALID_ROLES:
        allowed = ", ".join(sorted(VALID_ROLES, key=lambda r: ROLE_RANK[r]))
        raise ValueError(f"Invalid role '{raw}'. Allowed: {allowed}.")
    return role


def has_min_role(role: str | None, required: str) -> bool:
    if not role:
        return False
    return ROLE_RANK.get(role.upper(), 0) >= ROLE_RANK.get(required.upper(), 999)


def generate_totp_secret() -> str:
    """Return a 160-bit Base32-encoded TOTP secret (no padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def build_otpauth_uri(username: str, secret: str, *, issuer: str = "AXIOM-ZERO") -> str:
    label = quote(f"{issuer}:{username}")
    return (
        f"otpauth://totp/{label}"
        f"?secret={quote(secret)}&issuer={quote(issuer)}&digits={_TOTP_DIGITS}&period={_TOTP_PERIOD_SECONDS}"
    )


def totp_code_at(secret: str, timestamp: float | None = None) -> str:
    """Compute the 6-digit RFC 6238 TOTP code for the given Unix timestamp."""
    cleaned = (secret or "").strip().upper().replace(" ", "")
    padding = "=" * ((8 - len(cleaned) % 8) % 8)
    key = base64.b32decode(cleaned + padding, casefold=True)
    ts = time.time() if timestamp is None else float(timestamp)
    counter = int(ts // _TOTP_PERIOD_SECONDS)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**_TOTP_DIGITS)
    return str(code_int).zfill(_TOTP_DIGITS)


def verify_totp_code(
    secret: str,
    code: str,
    *,
    timestamp: float | None = None,
    skew_steps: int = 1,
) -> bool:
    """Constant-time verification of a 6-digit TOTP code allowing +-skew_steps."""
    cleaned_code = (code or "").strip().replace(" ", "")
    if len(cleaned_code) != _TOTP_DIGITS or not cleaned_code.isdigit():
        return False
    if not secret:
        return False
    ts = time.time() if timestamp is None else float(timestamp)
    for delta in range(-skew_steps, skew_steps + 1):
        expected = totp_code_at(secret, ts + delta * _TOTP_PERIOD_SECONDS)
        if hmac.compare_digest(cleaned_code, expected):
            return True
    return False


def ensure_accounts_schema(conn: Any, is_postgres: bool = False) -> None:
    _ = is_postgres
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS officer_accounts (
            username TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL,
            department_id TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            totp_secret TEXT,
            totp_enabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_officer_accounts_role ON officer_accounts (role)")
    conn.commit()


def serialize_account(row: Any) -> dict[str, Any]:
    """Safe account representation — never exposes password_hash or totp_secret."""
    r = dict(row)
    role = str(r["role"]).upper()
    return {
        "username": r["username"],
        "display_name": r["display_name"],
        "role": role,
        "level": ROLE_LEVEL.get(role),
        "rank": ROLE_RANK.get(role, 0),
        "department_id": r.get("department_id") or None,
        "active": bool(r.get("active", 0)),
        "totp_enabled": bool(r.get("totp_enabled", 0)),
        "created_at": r["created_at"],
    }


class AccountStore:
    """Thin repository over officer_accounts (SQLite & PostgreSQL compatible)."""

    def __init__(self, db: Any) -> None:
        self.db = db
        ensure_accounts_schema(db.conn, is_postgres=(getattr(db, "backend", "sqlite") == "postgres"))

    def bootstrap_admin_from_env(self) -> bool:
        """Create initial ADMIN account from env vars if set and missing (never overwrites)."""
        raw_user = os.getenv("BOOTSTRAP_ADMIN_USER", "").strip()
        raw_pw = os.getenv("BOOTSTRAP_ADMIN_PASSWORD", "")
        if not raw_user or not raw_pw:
            return False
        username = normalize_username(raw_user)
        if self.get_raw(username) is not None:
            return False
        self.create_account(
            username=username,
            display_name=os.getenv("BOOTSTRAP_ADMIN_NAME", "System Admin").strip() or "System Admin",
            password=raw_pw,
            role=ROLE_ADMIN,
        )
        return True

    def get_raw(self, username: str) -> dict[str, Any] | None:
        row = self.db.conn.execute(
            "SELECT * FROM officer_accounts WHERE username = ?",
            (normalize_username(username),),
        ).fetchone()
        return dict(row) if row else None

    def get_public(self, username: str) -> dict[str, Any] | None:
        raw = self.get_raw(username)
        return serialize_account(raw) if raw else None

    def list_public(self) -> list[dict[str, Any]]:
        rows = self.db.conn.execute(
            "SELECT * FROM officer_accounts ORDER BY username ASC"
        ).fetchall()
        items = [serialize_account(r) for r in rows]
        items.sort(key=lambda a: (-a["rank"], a["username"]))
        return items

    def create_account(
        self,
        *,
        username: str,
        display_name: str,
        password: str,
        role: str,
        department_id: str | None = None,
    ) -> dict[str, Any]:
        uname = validate_username(username)
        clean_role = validate_role(role)
        if len(password or "") < MIN_PASSWORD_LEN:
            raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
        if self.get_raw(uname) is not None:
            raise ValueError(f"Account '{uname}' already exists.")
        name = (display_name or uname).strip()[:80]
        dept = (department_id or "").strip() or None
        pw_hash = generate_password_hash(password)
        created_at = datetime.now(timezone.utc).isoformat()
        self.db.conn.execute(
            """
            INSERT INTO officer_accounts (
                username, display_name, password_hash, role,
                department_id, active, totp_secret, totp_enabled, created_at
            ) VALUES (?, ?, ?, ?, ?, 1, NULL, 0, ?)
            """,
            (uname, name, pw_hash, clean_role, dept, created_at),
        )
        self.db.conn.commit()
        out = self.get_public(uname)
        assert out is not None
        return out

    def verify_password(self, username: str, password: str) -> dict[str, Any] | None:
        raw = self.get_raw(username)
        if not raw or not bool(raw.get("active")):
            return None
        if not check_password_hash(str(raw["password_hash"]), password or ""):
            return None
        return raw

    def begin_totp_setup(self, username: str) -> tuple[str, str]:
        uname = normalize_username(username)
        raw = self.get_raw(uname)
        if not raw:
            raise ValueError("Account not found.")
        secret = generate_totp_secret()
        self.db.conn.execute(
            "UPDATE officer_accounts SET totp_secret = ?, totp_enabled = 0 WHERE username = ?",
            (secret, uname),
        )
        self.db.conn.commit()
        return secret, build_otpauth_uri(uname, secret)

    def confirm_totp_setup(self, username: str, code: str) -> bool:
        raw = self.get_raw(username)
        if not raw or not raw.get("totp_secret"):
            return False
        if not verify_totp_code(str(raw["totp_secret"]), code):
            return False
        self.db.conn.execute(
            "UPDATE officer_accounts SET totp_enabled = 1 WHERE username = ?",
            (raw["username"],),
        )
        self.db.conn.commit()
        return True

    def verify_account_totp(self, username: str, code: str) -> bool:
        raw = self.get_raw(username)
        if not raw or not bool(raw.get("totp_enabled")) or not raw.get("totp_secret"):
            return False
        return verify_totp_code(str(raw["totp_secret"]), code)

    def update_account(
        self,
        username: str,
        *,
        display_name: str | None = None,
        role: str | None = None,
        department_id: str | None = ...,
        active: bool | None = None,
        reset_password: str | None = None,
        reset_totp: bool = False,
    ) -> dict[str, Any] | None:
        raw = self.get_raw(username)
        if not raw:
            return None
        uname = raw["username"]
        updates: list[str] = []
        params: list[Any] = []

        if display_name is not None:
            updates.append("display_name = ?")
            params.append(display_name.strip()[:80] or uname)
        if role is not None:
            updates.append("role = ?")
            params.append(validate_role(role))
        if department_id is not ...:
            updates.append("department_id = ?")
            params.append((department_id or "").strip() or None)
        if active is not None:
            updates.append("active = ?")
            params.append(1 if active else 0)
        if reset_password is not None:
            if len(reset_password) < MIN_PASSWORD_LEN:
                raise ValueError(f"Password must be at least {MIN_PASSWORD_LEN} characters.")
            updates.append("password_hash = ?")
            params.append(generate_password_hash(reset_password))
        if reset_totp:
            updates.append("totp_secret = NULL")
            updates.append("totp_enabled = 0")

        if updates:
            params.append(uname)
            self.db.conn.execute(
                f"UPDATE officer_accounts SET {', '.join(updates)} WHERE username = ?",
                params,
            )
            self.db.conn.commit()
        return self.get_public(uname)
