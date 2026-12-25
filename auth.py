import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("DATA_DIR", BASE_DIR / "data")).resolve()
DB_PATH = DATA_DIR / "app.db"
SESSION_DAYS = 30
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class UserExists(Exception):
    pass


@contextmanager
def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as c:
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
        CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            pw_hash TEXT NOT NULL,
            created_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS sessions(
            token_hash TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            expires_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS projects(
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL DEFAULT 'Untitled project',
            preview_token TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS idx_projects_user ON projects(user_id, updated_at DESC);
        """)


# ---------- passwords ----------
def _scrypt(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    return f"scrypt${salt.hex()}${_scrypt(password, salt).hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_hex, hash_hex = stored.split("$")
        calc = _scrypt(password, bytes.fromhex(salt_hex)).hex()
        return hmac.compare_digest(calc, hash_hex)
    except Exception:
        return False


_DUMMY_HASH = hash_password("dummy-password-for-timing")


def valid_email(email: str) -> bool:
    return bool(EMAIL_RE.match(email)) and len(email) <= 254


# ---------- users ----------
def create_user(email: str, password: str) -> int:
    with db() as c:
        try:
            cur = c.execute(
                "INSERT INTO users(email, pw_hash, created_at) VALUES(?,?,?)",
                (email, hash_password(password), time.time()),
            )
        except sqlite3.IntegrityError:
            raise UserExists()
        return cur.lastrowid


def check_login(email: str, password: str):
    """Return the user id if the credentials are right, else None."""
    with db() as c:
        row = c.execute("SELECT id, pw_hash FROM users WHERE email=?", (email,)).fetchone()
    if not row:
        verify_password(password, _DUMMY_HASH)  # keep timing similar for unknown emails
        return None
    return row["id"] if verify_password(password, row["pw_hash"]) else None


# ---------- sessions ----------
def _th(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    with db() as c:
        c.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        c.execute(
            "INSERT INTO sessions(token_hash, user_id, expires_at) VALUES(?,?,?)",
            (_th(token), user_id, now + SESSION_DAYS * 86400),
        )
    return token


def user_for_token(token: str):
    with db() as c:
        row = c.execute(
            "SELECT u.id, u.email FROM sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.token_hash=? AND s.expires_at > ?",
            (_th(token), time.time()),
        ).fetchone()
    return dict(row) if row else None


def delete_session(token: str) -> None:
    with db() as c:
        c.execute("DELETE FROM sessions WHERE token_hash=?", (_th(token),))


# ---------- projects ----------
def create_project(user_id: int, pid: str) -> None:
    now = time.time()
    with db() as c:
        c.execute(
            "INSERT INTO projects(id, user_id, preview_token, created_at, updated_at) VALUES(?,?,?,?,?)",
            (pid, user_id, secrets.token_hex(16), now, now),
        )


def get_project(user_id: int, pid: str):
    with db() as c:
        row = c.execute(
            "SELECT id, title, preview_token, updated_at FROM projects WHERE id=? AND user_id=?",
            (pid, user_id),
        ).fetchone()
    return dict(row) if row else None


def list_projects(user_id: int) -> list:
    with db() as c:
        rows = c.execute(
            "SELECT id, title, updated_at FROM projects WHERE user_id=? ORDER BY updated_at DESC",
            (user_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def set_title(pid: str, title: str) -> None:
    with db() as c:
        c.execute("UPDATE projects SET title=?, updated_at=? WHERE id=?", (title[:120], time.time(), pid))


def touch_project(pid: str) -> None:
    with db() as c:
        c.execute("UPDATE projects SET updated_at=? WHERE id=?", (time.time(), pid))


def delete_project(user_id: int, pid: str) -> bool:
    with db() as c:
        cur = c.execute("DELETE FROM projects WHERE id=? AND user_id=?", (pid, user_id))
        return cur.rowcount > 0


def preview_ok(pid: str, token: str) -> bool:
    with db() as c:
        row = c.execute("SELECT preview_token FROM projects WHERE id=?", (pid,)).fetchone()
    return bool(row) and hmac.compare_digest(row["preview_token"], token)
