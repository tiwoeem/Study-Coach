"""Gateway Authentication, Distributed/Multi-Process RBAC, Refresh Rotation & Conversations.

Security & Scalability Architecture:
- Coordination Backend: Redis (via REDIS_URL with atomic GETDEL / SETEX / Lua ZSET)
  for horizontal multi-replica gateways, with atomic SQLite WAL fallback
  (DELETE ... RETURNING + BEGIN IMMEDIATE + TTL leases) for single-host multi-worker.
- Identity & Refresh Rotation: SQLite WAL (UUIDv4 PK + scrypt 16384/8/1) with 15-min
  HS256 access JWTs and rotating 7-day HttpOnly refresh tokens that detect replay reuse
  and re-read live roles from the DB.
- Resumable Conversations: Persists turns per user and compacts overflow history into
  a pinned-topic rolling summary so refreshing or reconnecting preserves context.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Tuple
from urllib.parse import urlparse

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = (
    os.path.dirname(_THIS_DIR)
    if os.path.basename(_THIS_DIR) == "backend"
    else _THIS_DIR
)

SESSION_COOKIE_NAME = "voiceai_session"
REFRESH_COOKIE_NAME = "voiceai_refresh"
CSRF_COOKIE_NAME = "voiceai_csrf"

DEFAULT_JWT_TTL_SECONDS = int(os.getenv("JWT_TTL_SECONDS", "900"))  # 15 min
DEFAULT_REFRESH_TTL_SECONDS = int(os.getenv("REFRESH_TTL_SECONDS", str(7 * 86400)))
WS_TICKET_TTL_SECONDS = 30.0
SESSION_LEASE_TTL_SECONDS = 120.0

ALL_STT_MODELS: FrozenSet[str] = frozenset(
    {
        "tiny.en",
        "tiny",
        "base.en",
        "base",
        "small.en",
        "small",
        "medium.en",
        "medium",
        "distil-large-v3",
        "large-v3",
    }
)

STUDENT_STT_MODELS: FrozenSet[str] = frozenset(
    {"tiny.en", "tiny", "base.en", "base", "small.en", "small"}
)


@dataclass(frozen=True)
class RolePolicy:
    role: str
    allowed_models: FrozenSet[str]
    max_sessions: int
    turns_per_minute: int
    can_view_telemetry: bool


ROLE_POLICIES: Dict[str, RolePolicy] = {
    "student": RolePolicy(
        role="student",
        allowed_models=STUDENT_STT_MODELS,
        max_sessions=2,
        turns_per_minute=15,
        can_view_telemetry=False,
    ),
    "pro": RolePolicy(
        role="pro",
        allowed_models=ALL_STT_MODELS,
        max_sessions=4,
        turns_per_minute=30,
        can_view_telemetry=False,
    ),
    "admin": RolePolicy(
        role="admin",
        allowed_models=ALL_STT_MODELS,
        max_sessions=10,
        turns_per_minute=120,
        can_view_telemetry=True,
    ),
}

DEFAULT_ADMIN_EMAIL = "admin@studycoach.local"
DEFAULT_ADMIN_PASSWORD = "StudyCoachAdmin!2026"
DEFAULT_ADMIN_NAME = "Platform Admin"
LEGACY_DEMO_EMAILS = (
    "student@voiceai.local",
    "pro@voiceai.local",
    "admin@voiceai.local",
)


@dataclass(frozen=True)
class AuthUser:
    id: str
    email: str
    name: str
    role: str

    def to_public_dict(self) -> Dict[str, Any]:
        policy = ROLE_POLICIES.get(self.role, ROLE_POLICIES["student"])
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "role": self.role,
            "policy": {
                "allowed_models": sorted(policy.allowed_models),
                "max_sessions": policy.max_sessions,
                "turns_per_minute": policy.turns_per_minute,
                "can_view_telemetry": policy.can_view_telemetry,
            },
        }


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def hash_password(password: str) -> str:
    """Hash a password with stdlib scrypt + random 16-byte salt."""
    salt = secrets.token_bytes(16)
    n, r, p = 16384, 8, 1
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        dklen=32,
    )
    return f"scrypt${n}${r}${p}${_b64u_encode(salt)}${_b64u_encode(derived)}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time verification against a stored scrypt digest."""
    try:
        scheme, n_s, r_s, p_s, salt_b64, digest_b64 = stored_hash.split("$", 5)
        if scheme != "scrypt":
            return False
        salt = _b64u_decode(salt_b64)
        expected = _b64u_decode(digest_b64)
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=len(expected),
        )
        return hmac.compare_digest(candidate, expected)
    except Exception:
        return False


def _load_or_create_jwt_secret() -> bytes:
    env_secret = os.getenv("JWT_SECRET_KEY", "").strip()
    if len(env_secret) >= 16:
        return env_secret.encode("utf-8")

    certs_dir = os.getenv("ZMQ_CERTS_DIR", "").strip() or os.path.join(_PROJECT_ROOT, "certs")
    os.makedirs(certs_dir, exist_ok=True)
    secret_path = os.path.join(certs_dir, "jwt.secret")
    lock_path = os.path.join(certs_dir, ".jwt.lock")

    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            if os.path.isfile(secret_path):
                with open(secret_path, "r", encoding="utf-8") as f:
                    val = f.read().strip()
                    if len(val) >= 16:
                        return val.encode("utf-8")
            generated = secrets.token_urlsafe(48)
            with open(secret_path, "w", encoding="utf-8") as f:
                f.write(generated)
            os.chmod(secret_path, 0o600)
            return generated.encode("utf-8")
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def is_same_origin(origin_header: Optional[str], host_header: Optional[str]) -> bool:
    """Validate Origin against Host header to prevent CSWSH/CSRF."""
    if not origin_header or not host_header:
        return False
    try:
        parsed = urlparse(origin_header)
        origin_host = parsed.netloc.lower()
        return origin_host == host_header.strip().lower()
    except Exception:
        return False


# ─── Multi-Replica Coordination Backends ───
class SqliteCoordinationBackend:
    """Process-safe SQLite WAL coordination backend (atomic DELETE...RETURNING + leases)."""

    mode = "sqlite-wal"

    def __init__(self, conn: sqlite3.Connection, lock: threading.Lock) -> None:
        self._conn = conn
        self._lock = lock
        with self._lock, self._conn:
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ws_tickets (
                    ticket TEXT PRIMARY KEY,
                    user_json TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS revoked_jtis (
                    jti TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS session_leases (
                    lease_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_leases_user ON session_leases(user_id, expires_at);"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS rate_limit_events (
                    key TEXT NOT NULL,
                    ts REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_rl_key_ts ON rate_limit_events(key, ts);"
            )

    def store_ws_ticket(self, ticket: str, user_json: str, ttl_seconds: float) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM ws_tickets WHERE expires_at <= ?", (now,))
            self._conn.execute(
                "INSERT INTO ws_tickets (ticket, user_json, expires_at) VALUES (?, ?, ?)",
                (ticket, user_json, now + ttl_seconds),
            )

    def pop_ws_ticket(self, ticket: str) -> Optional[str]:
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "DELETE FROM ws_tickets WHERE ticket = ? RETURNING user_json, expires_at",
                    (ticket,),
                ).fetchone()
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if not row or float(row["expires_at"]) <= now:
            return None
        return str(row["user_json"])

    def revoke_jti(self, jti: str, ttl_seconds: float) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM revoked_jtis WHERE expires_at <= ?", (now,))
            self._conn.execute(
                "INSERT OR REPLACE INTO revoked_jtis (jti, expires_at) VALUES (?, ?)",
                (jti, now + max(1.0, ttl_seconds)),
            )

    def is_jti_revoked(self, jti: str) -> bool:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT expires_at FROM revoked_jtis WHERE jti = ?", (jti,)
            ).fetchone()
        return bool(row and float(row["expires_at"]) > now)

    def acquire_lease(self, user_id: str, lease_id: str, limit: int, ttl_seconds: float) -> Tuple[bool, int]:
        now = time.time()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM session_leases WHERE expires_at <= ?", (now,))
                cnt = int(
                    self._conn.execute(
                        "SELECT COUNT(*) AS c FROM session_leases WHERE user_id = ?", (user_id,)
                    ).fetchone()["c"]
                )
                if cnt >= limit:
                    self._conn.commit()
                    return False, cnt
                self._conn.execute(
                    "INSERT INTO session_leases (lease_id, user_id, expires_at) VALUES (?, ?, ?)",
                    (lease_id, user_id, now + ttl_seconds),
                )
                self._conn.commit()
                return True, cnt + 1
            except Exception:
                self._conn.rollback()
                raise

    def renew_lease(self, user_id: str, lease_id: str, ttl_seconds: float) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE session_leases SET expires_at = ? WHERE lease_id = ? AND user_id = ?",
                (now + ttl_seconds, lease_id, user_id),
            )

    def release_lease(self, user_id: str, lease_id: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM session_leases WHERE lease_id = ? AND user_id = ?",
                (lease_id, user_id),
            )

    def total_leases(self) -> int:
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM session_leases WHERE expires_at <= ?", (now,))
            row = self._conn.execute("SELECT COUNT(*) AS c FROM session_leases").fetchone()
            return int(row["c"]) if row else 0

    def check_rate_limit(self, key: str, limit: int, window_seconds: float) -> Tuple[bool, float]:
        now = time.time()
        window_start = now - window_seconds
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "DELETE FROM rate_limit_events WHERE key = ? AND ts < ?",
                    (key, window_start),
                )
                rows = self._conn.execute(
                    "SELECT ts FROM rate_limit_events WHERE key = ? ORDER BY ts ASC",
                    (key,),
                ).fetchall()
                if len(rows) >= limit:
                    oldest = float(rows[0]["ts"])
                    self._conn.commit()
                    return False, max(1.0, (oldest + window_seconds) - now)
                self._conn.execute(
                    "INSERT INTO rate_limit_events (key, ts) VALUES (?, ?)", (key, now)
                )
                self._conn.commit()
                return True, 0.0
            except Exception:
                self._conn.rollback()
                raise


class RedisCoordinationBackend:
    """Atomic Redis coordination backend for horizontally scaled Gateway replicas."""

    mode = "redis"

    _LEASE_ACQUIRE_LUA = """
    local user_key = KEYS[1]
    local global_key = KEYS[2]
    local now = tonumber(ARGV[1])
    local ttl = tonumber(ARGV[2])
    local limit = tonumber(ARGV[3])
    local lease_id = ARGV[4]
    local global_member = ARGV[5]

    redis.call('ZREMRANGEBYSCORE', user_key, '-inf', now)
    local cnt = redis.call('ZCARD', user_key)
    if cnt >= limit then
        return {0, cnt}
    end
    local exp = now + ttl
    redis.call('ZADD', user_key, exp, lease_id)
    redis.call('EXPIRE', user_key, math.ceil(ttl) + 30)
    redis.call('ZREMRANGEBYSCORE', global_key, '-inf', now)
    redis.call('ZADD', global_key, exp, global_member)
    return {1, cnt + 1}
    """

    _RATE_LIMIT_LUA = """
    local key = KEYS[1]
    local now = tonumber(ARGV[1])
    local window_sec = tonumber(ARGV[2])
    local limit = tonumber(ARGV[3])
    local member = ARGV[4]
    local cutoff = now - window_sec

    redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
    local cnt = redis.call('ZCARD', key)
    if cnt >= limit then
        local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
        local retry = 1.0
        if oldest[2] then
            retry = math.max(1.0, (tonumber(oldest[2]) + window_sec) - now)
        end
        return {0, tostring(retry)}
    end
    redis.call('ZADD', key, now, member)
    redis.call('EXPIRE', key, math.ceil(window_sec) + 10)
    return {1, "0"}
    """

    def __init__(self, redis_url: str) -> None:
        import redis

        self._client = redis.Redis.from_url(redis_url, decode_responses=True)
        self._client.ping()
        self._lease_script = self._client.register_script(self._LEASE_ACQUIRE_LUA)
        self._rl_script = self._client.register_script(self._RATE_LIMIT_LUA)

    def store_ws_ticket(self, ticket: str, user_json: str, ttl_seconds: float) -> None:
        self._client.setex(f"voiceai:ticket:{ticket}", max(1, int(ttl_seconds)), user_json)

    def pop_ws_ticket(self, ticket: str) -> Optional[str]:
        val = self._client.getdel(f"voiceai:ticket:{ticket}")
        return str(val) if val else None

    def revoke_jti(self, jti: str, ttl_seconds: float) -> None:
        self._client.setex(f"voiceai:revoked:{jti}", max(1, int(ttl_seconds)), "1")

    def is_jti_revoked(self, jti: str) -> bool:
        return bool(self._client.exists(f"voiceai:revoked:{jti}"))

    def acquire_lease(self, user_id: str, lease_id: str, limit: int, ttl_seconds: float) -> Tuple[bool, int]:
        now = time.time()
        ok, cnt = self._lease_script(
            keys=[f"voiceai:leases:{user_id}", "voiceai:leases:all"],
            args=[now, ttl_seconds, limit, lease_id, f"{user_id}:{lease_id}"],
        )
        return bool(int(ok)), int(cnt)

    def renew_lease(self, user_id: str, lease_id: str, ttl_seconds: float) -> None:
        exp = time.time() + ttl_seconds
        pipe = self._client.pipeline()
        pipe.zadd(f"voiceai:leases:{user_id}", {lease_id: exp}, xx=True)
        pipe.zadd("voiceai:leases:all", {f"{user_id}:{lease_id}": exp}, xx=True)
        pipe.expire(f"voiceai:leases:{user_id}", int(ttl_seconds) + 30)
        pipe.execute()

    def release_lease(self, user_id: str, lease_id: str) -> None:
        pipe = self._client.pipeline()
        pipe.zrem(f"voiceai:leases:{user_id}", lease_id)
        pipe.zrem("voiceai:leases:all", f"{user_id}:{lease_id}")
        pipe.execute()

    def total_leases(self) -> int:
        now = time.time()
        pipe = self._client.pipeline()
        pipe.zremrangebyscore("voiceai:leases:all", "-inf", now)
        pipe.zcard("voiceai:leases:all")
        _, cnt = pipe.execute()
        return int(cnt)

    def check_rate_limit(self, key: str, limit: int, window_seconds: float) -> Tuple[bool, float]:
        now = time.time()
        member = f"{now}:{uuid.uuid4().hex[:8]}"
        ok, retry_str = self._rl_script(
            keys=[f"voiceai:rl:{key}"],
            args=[now, window_seconds, limit, member],
        )
        return bool(int(ok)), float(retry_str)


# ─── Auth Manager + Persistent Conversation Store ───
class AuthManager:
    """Thread-safe identity store, JWT/Refresh manager, RBAC quotas & conversations."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        redis_url: Optional[str] = None,
    ) -> None:
        default_db = os.path.join(_PROJECT_ROOT, "data", "voiceai.db")
        self.db_path = db_path or os.getenv("AUTH_DB_PATH", default_db)
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)

        self._secret = _load_or_create_jwt_secret()
        self._db_lock = threading.Lock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('student', 'pro', 'admin')),
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    expires_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_refresh_user ON refresh_tokens(user_id);"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    coach_mode TEXT NOT NULL,
                    rolling_summary TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_conv_user ON conversations(user_id, updated_at DESC);"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    metrics_json TEXT,
                    created_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cmsg_conv ON conversation_messages(conversation_id, id);"
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS coaches (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    system_prompt TEXT NOT NULL,
                    voice TEXT NOT NULL DEFAULT 'af_heart',
                    speech_speed REAL NOT NULL DEFAULT 1.0,
                    starter_prompts_json TEXT NOT NULL DEFAULT '[]',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_coaches_user ON coaches(user_id, created_at ASC);"
            )

        self._sqlite_coord = SqliteCoordinationBackend(self._conn, self._db_lock)
        target_redis = redis_url if redis_url is not None else os.getenv("REDIS_URL", "").strip()
        if target_redis:
            try:
                self._coord: Any = RedisCoordinationBackend(target_redis)
                print(f"Coordination backend: Redis ({target_redis})")
            except Exception as exc:
                print(f"WARNING: Redis unavailable ({exc}); falling back to atomic SQLite WAL.")
                self._coord = self._sqlite_coord
        else:
            self._coord = self._sqlite_coord

        self.admin_email = self._bootstrap_admin()

    @property
    def coordination_mode(self) -> str:
        return self._coord.mode

    def _bootstrap_admin(self) -> str:
        raw_email = os.getenv("ADMIN_BOOTSTRAP_EMAIL")
        raw_pw = os.getenv("ADMIN_BOOTSTRAP_PASSWORD")
        raw_name = os.getenv("ADMIN_BOOTSTRAP_NAME")

        email = (raw_email if raw_email and raw_email.strip() else DEFAULT_ADMIN_EMAIL).strip().lower()
        if raw_pw is not None and raw_pw.strip():
            pw = raw_pw.strip()
            if len(pw) < 8:
                raise ValueError("ADMIN_BOOTSTRAP_PASSWORD must be at least 8 characters.")
        else:
            pw = DEFAULT_ADMIN_PASSWORD
        name = (raw_name if raw_name and raw_name.strip() else DEFAULT_ADMIN_NAME).strip()

        with self._db_lock, self._conn:
            for legacy_email in LEGACY_DEMO_EMAILS:
                if legacy_email == email:
                    continue
                row = self._conn.execute(
                    "SELECT id FROM users WHERE email = ?", (legacy_email,)
                ).fetchone()
                if row:
                    self._conn.execute(
                        "DELETE FROM refresh_tokens WHERE user_id = ?", (row["id"],)
                    )
                    self._conn.execute("DELETE FROM users WHERE id = ?", (row["id"],))

            existing = self._conn.execute(
                "SELECT id, role FROM users WHERE email = ?", (email,)
            ).fetchone()
            if not existing:
                self._conn.execute(
                    "INSERT INTO users (id, email, name, password_hash, role, created_at) VALUES (?, ?, ?, ?, 'admin', ?)",
                    (str(uuid.uuid4()), email, name, hash_password(pw), time.time()),
                )
            elif existing["role"] != "admin":
                self._conn.execute(
                    "UPDATE users SET role = 'admin' WHERE id = ?", (existing["id"],)
                )
        return email

    def close(self) -> None:
        with self._db_lock:
            self._conn.close()

    def register_user(self, name: str, email: str, password: str) -> AuthUser:
        clean_name = " ".join((name or "").split())
        clean_email = (email or "").strip().lower()
        if not clean_name or len(clean_name) > 80:
            raise ValueError("Please provide a valid name (1–80 characters).")
        if "@" not in clean_email or "." not in clean_email.split("@")[-1]:
            raise ValueError("Please enter a valid email address.")
        if not password or len(password) < 8:
            raise ValueError("Password must be at least 8 characters long.")

        user = AuthUser(
            id=str(uuid.uuid4()),
            email=clean_email,
            name=clean_name,
            role="student",
        )
        pw_hash = hash_password(password)
        with self._db_lock:
            try:
                with self._conn:
                    self._conn.execute(
                        "INSERT INTO users (id, email, name, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                        (user.id, user.email, user.name, pw_hash, user.role, time.time()),
                    )
            except sqlite3.IntegrityError as exc:
                raise ValueError("An account with that email already exists.") from exc
        return user

    def authenticate_user(self, email: str, password: str) -> Optional[AuthUser]:
        clean_email = (email or "").strip().lower()
        if not clean_email or not password:
            return None
        with self._db_lock:
            row = self._conn.execute(
                "SELECT id, email, name, password_hash, role FROM users WHERE email = ?",
                (clean_email,),
            ).fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        return AuthUser(
            id=row["id"],
            email=row["email"],
            name=row["name"],
            role=row["role"],
        )

    def get_user_by_id(self, user_id: str) -> Optional[AuthUser]:
        with self._db_lock:
            row = self._conn.execute(
                "SELECT id, email, name, role FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
        if not row:
            return None
        return AuthUser(id=row["id"], email=row["email"], name=row["name"], role=row["role"])

    def count_users(self) -> int:
        with self._db_lock:
            row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            return int(row["cnt"]) if row else 0

    # ─── Access JWTs & Rotating Refresh Tokens ───
    def create_access_token(
        self,
        user: AuthUser,
        ttl_seconds: int = DEFAULT_JWT_TTL_SECONDS,
    ) -> str:
        now = int(time.time())
        header = {"alg": "HS256", "typ": "JWT"}
        payload = {
            "sub": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "iat": now,
            "exp": now + ttl_seconds,
            "jti": uuid.uuid4().hex,
        }
        signing_input = (
            f"{_b64u_encode(json.dumps(header, separators=(',', ':')).encode())}."
            f"{_b64u_encode(json.dumps(payload, separators=(',', ':')).encode())}"
        )
        sig = hmac.new(self._secret, signing_input.encode("ascii"), hashlib.sha256).digest()
        return f"{signing_input}.{_b64u_encode(sig)}"

    def decode_access_token(self, token: str) -> Optional[Tuple[AuthUser, str, float]]:
        if not token or token.count(".") != 2:
            return None
        try:
            header_b64, payload_b64, sig_b64 = token.split(".", 2)
            signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
            expected_sig = hmac.new(self._secret, signing_input, hashlib.sha256).digest()
            provided_sig = _b64u_decode(sig_b64)
            if not hmac.compare_digest(expected_sig, provided_sig):
                return None

            header = json.loads(_b64u_decode(header_b64).decode("utf-8"))
            if header.get("alg") != "HS256":
                return None

            payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
            now = time.time()
            exp = float(payload.get("exp", 0))
            if exp <= now:
                return None

            jti = str(payload.get("jti", ""))
            if not jti or self._coord.is_jti_revoked(jti):
                return None

            role = payload.get("role", "")
            if role not in ROLE_POLICIES:
                return None

            user = AuthUser(
                id=str(payload["sub"]),
                email=str(payload["email"]),
                name=str(payload["name"]),
                role=role,
            )
            return user, jti, exp
        except Exception:
            return None

    def revoke_token(self, token: str) -> None:
        decoded = self.decode_access_token(token)
        if not decoded:
            return
        _, jti, exp = decoded
        self._coord.revoke_jti(jti, max(1.0, exp - time.time()))

    @staticmethod
    def _hash_refresh(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    def issue_refresh_token(self, user_id: str) -> str:
        raw = secrets.token_urlsafe(32)
        tok_hash = self._hash_refresh(raw)
        now = time.time()
        with self._db_lock, self._conn:
            self._conn.execute("DELETE FROM refresh_tokens WHERE expires_at <= ?", (now,))
            self._conn.execute(
                "INSERT INTO refresh_tokens (token_hash, user_id, expires_at, revoked, created_at) VALUES (?, ?, ?, 0, ?)",
                (tok_hash, user_id, now + DEFAULT_REFRESH_TTL_SECONDS, now),
            )
        return raw

    def rotate_refresh_token(self, raw_token: str) -> Optional[Tuple[AuthUser, str]]:
        """Atomically rotate refresh token; replay reuse invalidates all tokens for that user."""
        if not raw_token:
            return None
        tok_hash = self._hash_refresh(raw_token)
        now = time.time()
        new_raw = secrets.token_urlsafe(32)
        new_hash = self._hash_refresh(new_raw)

        with self._db_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT user_id, expires_at, revoked FROM refresh_tokens WHERE token_hash = ?",
                    (tok_hash,),
                ).fetchone()
                if not row:
                    self._conn.commit()
                    return None
                user_id = str(row["user_id"])
                if int(row["revoked"]) == 1:
                    # Replay attack detected: invalidate entire refresh token family
                    self._conn.execute(
                        "UPDATE refresh_tokens SET revoked = 1 WHERE user_id = ?",
                        (user_id,),
                    )
                    self._conn.commit()
                    return None
                if float(row["expires_at"]) <= now:
                    self._conn.execute(
                        "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = ?",
                        (tok_hash,),
                    )
                    self._conn.commit()
                    return None

                user_row = self._conn.execute(
                    "SELECT id, email, name, role FROM users WHERE id = ?",
                    (user_id,),
                ).fetchone()
                if not user_row:
                    self._conn.commit()
                    return None

                self._conn.execute(
                    "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = ?",
                    (tok_hash,),
                )
                self._conn.execute(
                    "INSERT INTO refresh_tokens (token_hash, user_id, expires_at, revoked, created_at) VALUES (?, ?, ?, 0, ?)",
                    (new_hash, user_id, now + DEFAULT_REFRESH_TTL_SECONDS, now),
                )
                self._conn.commit()
                live_user = AuthUser(
                    id=user_row["id"],
                    email=user_row["email"],
                    name=user_row["name"],
                    role=user_row["role"],
                )
                return live_user, new_raw
            except Exception:
                self._conn.rollback()
                raise

    def revoke_refresh_token(self, raw_token: str) -> None:
        if not raw_token:
            return
        tok_hash = self._hash_refresh(raw_token)
        with self._db_lock, self._conn:
            self._conn.execute(
                "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = ?",
                (tok_hash,),
            )

    # ─── Single-Use WS Tickets, Leases & Rate Limits ───
    def issue_ws_ticket(self, user: AuthUser, ttl_seconds: float = WS_TICKET_TTL_SECONDS) -> str:
        ticket = secrets.token_urlsafe(32)
        payload = json.dumps(
            {"id": user.id, "email": user.email, "name": user.name, "role": user.role}
        )
        self._coord.store_ws_ticket(ticket, payload, ttl_seconds)
        return ticket

    def consume_ws_ticket(self, ticket: str) -> Optional[AuthUser]:
        if not ticket:
            return None
        raw = self._coord.pop_ws_ticket(ticket)
        if not raw:
            return None
        try:
            d = json.loads(raw)
            role = d.get("role", "")
            if role not in ROLE_POLICIES:
                return None
            return AuthUser(id=str(d["id"]), email=str(d["email"]), name=str(d["name"]), role=role)
        except Exception:
            return None

    def is_model_allowed(self, role: str, stt_model: str) -> bool:
        policy = ROLE_POLICIES.get(role)
        return bool(policy and stt_model in policy.allowed_models)

    def acquire_session_lease(self, user: AuthUser) -> Tuple[bool, str, int, int]:
        policy = ROLE_POLICIES.get(user.role, ROLE_POLICIES["student"])
        lease_id = uuid.uuid4().hex
        ok, count = self._coord.acquire_lease(
            user.id, lease_id, policy.max_sessions, SESSION_LEASE_TTL_SECONDS
        )
        return ok, lease_id, count, policy.max_sessions

    def renew_session_lease(self, user_id: str, lease_id: str) -> None:
        self._coord.renew_lease(user_id, lease_id, SESSION_LEASE_TTL_SECONDS)

    def release_session_lease(self, user_id: str, lease_id: str) -> None:
        self._coord.release_lease(user_id, lease_id)

    def total_active_sessions(self) -> int:
        return self._coord.total_leases()

    def check_turn_rate_limit(self, user: AuthUser) -> Tuple[bool, float]:
        policy = ROLE_POLICIES.get(user.role, ROLE_POLICIES["student"])
        return self._coord.check_rate_limit(f"turn:{user.id}", policy.turns_per_minute, 60.0)

    def check_ip_rate_limit(
        self,
        ip: str,
        bucket: str = "auth",
        limit: int = 15,
        window_seconds: float = 60.0,
    ) -> Tuple[bool, float]:
        return self._coord.check_rate_limit(f"ip:{bucket}:{ip or 'unknown'}", limit, window_seconds)

    # ─── Resumable Conversations & Rolling Context Compaction ───
    def ensure_conversation(
        self,
        user_id: str,
        conv_id: Optional[str],
        coach_mode: str,
    ) -> str:
        now = time.time()
        clean_id = (conv_id or "").strip()
        with self._db_lock, self._conn:
            if clean_id:
                row = self._conn.execute(
                    "SELECT id FROM conversations WHERE id = ? AND user_id = ?",
                    (clean_id, user_id),
                ).fetchone()
                if row:
                    self._conn.execute(
                        "UPDATE conversations SET coach_mode = ?, updated_at = ? WHERE id = ?",
                        (coach_mode, now, clean_id),
                    )
                    return clean_id

            new_id = f"conv_{uuid.uuid4().hex[:12]}"
            self._conn.execute(
                "INSERT INTO conversations (id, user_id, title, coach_mode, rolling_summary, created_at, updated_at) VALUES (?, ?, ?, ?, '', ?, ?)",
                (new_id, user_id, "New Session", coach_mode, now, now),
            )
            return new_id

    def get_conversation_context(
        self,
        user_id: str,
        conv_id: str,
        max_recent: int = 12,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        with self._db_lock:
            conv = self._conn.execute(
                "SELECT rolling_summary FROM conversations WHERE id = ? AND user_id = ?",
                (conv_id, user_id),
            ).fetchone()
            if not conv:
                return "", []
            rows = self._conn.execute(
                "SELECT role, content, metrics_json FROM conversation_messages WHERE conversation_id = ? ORDER BY id ASC",
                (conv_id,),
            ).fetchall()

        recent = rows[-max_recent:] if len(rows) > max_recent else rows
        messages: List[Dict[str, Any]] = []
        for r in recent:
            item: Dict[str, Any] = {"role": r["role"], "content": r["content"]}
            if r["metrics_json"]:
                try:
                    item["metrics"] = json.loads(r["metrics_json"])
                except Exception:
                    pass
            messages.append(item)
        return str(conv["rolling_summary"] or ""), messages

    def append_conversation_turn(
        self,
        user_id: str,
        conv_id: str,
        user_text: str,
        ai_text: str,
        metrics: Optional[Dict[str, Any]] = None,
        max_recent: int = 12,
    ) -> None:
        now = time.time()
        metrics_raw = json.dumps(metrics) if metrics else None
        with self._db_lock, self._conn:
            conv = self._conn.execute(
                "SELECT title, rolling_summary FROM conversations WHERE id = ? AND user_id = ?",
                (conv_id, user_id),
            ).fetchone()
            if not conv:
                return

            title = str(conv["title"])
            if title == "New Session" and user_text:
                title = user_text[:56] + ("..." if len(user_text) > 56 else "")

            self._conn.execute(
                "INSERT INTO conversation_messages (conversation_id, role, content, metrics_json, created_at) VALUES (?, 'user', ?, NULL, ?)",
                (conv_id, user_text, now),
            )
            if ai_text:
                self._conn.execute(
                    "INSERT INTO conversation_messages (conversation_id, role, content, metrics_json, created_at) VALUES (?, 'assistant', ?, ?, ?)",
                    (conv_id, ai_text, metrics_raw, now + 0.001),
                )

            rows = self._conn.execute(
                "SELECT id, role, content FROM conversation_messages WHERE conversation_id = ? ORDER BY id ASC",
                (conv_id,),
            ).fetchall()

            rolling_summary = str(conv["rolling_summary"] or "")
            if len(rows) > max_recent:
                overflow = rows[: len(rows) - max_recent]
                new_bullets = []
                for r in overflow:
                    tag = "Student" if r["role"] == "user" else "Coach"
                    snippet = " ".join(str(r["content"]).split())[:130]
                    new_bullets.append(f"- {tag}: {snippet}")
                combined = (rolling_summary + "\n" + "\n".join(new_bullets)).strip()
                lines = [ln for ln in combined.splitlines() if ln.strip()]
                # Pin the first anchor line + keep most recent summary lines
                if len(lines) > 10:
                    lines = [lines[0], *lines[-9:]]
                rolling_summary = "\n".join(lines)
                cutoff_id = int(overflow[-1]["id"])
                self._conn.execute(
                    "DELETE FROM conversation_messages WHERE conversation_id = ? AND id <= ?",
                    (conv_id, cutoff_id),
                )

            self._conn.execute(
                "UPDATE conversations SET title = ?, rolling_summary = ?, updated_at = ? WHERE id = ?",
                (title, rolling_summary, now, conv_id),
            )

    def list_conversations(self, user_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT c.id, c.title, c.coach_mode, c.updated_at,
                       (SELECT COUNT(*) FROM conversation_messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                WHERE c.user_id = ?
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "title": r["title"],
                "coach_mode": r["coach_mode"],
                "updated_at": r["updated_at"],
                "message_count": int(r["message_count"]),
            }
            for r in rows
        ]

    def get_conversation_detail(self, user_id: str, conv_id: str) -> Optional[Dict[str, Any]]:
        with self._db_lock:
            conv = self._conn.execute(
                "SELECT id, title, coach_mode, rolling_summary, created_at, updated_at FROM conversations WHERE id = ? AND user_id = ?",
                (conv_id, user_id),
            ).fetchone()
            if not conv:
                return None
            rows = self._conn.execute(
                "SELECT role, content, metrics_json, created_at FROM conversation_messages WHERE conversation_id = ? ORDER BY id ASC",
                (conv_id,),
            ).fetchall()
        return {
            "id": conv["id"],
            "title": conv["title"],
            "coach_mode": conv["coach_mode"],
            "rolling_summary": conv["rolling_summary"],
            "created_at": conv["created_at"],
            "updated_at": conv["updated_at"],
            "messages": [
                {
                    "role": r["role"],
                    "content": r["content"],
                    "metrics": json.loads(r["metrics_json"]) if r["metrics_json"] else None,
                }
                for r in rows
            ],
        }

    def delete_conversation(self, user_id: str, conv_id: str) -> bool:
        with self._db_lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM conversations WHERE id = ? AND user_id = ?",
                (conv_id, user_id),
            )
            if cur.rowcount > 0:
                self._conn.execute(
                    "DELETE FROM conversation_messages WHERE conversation_id = ?",
                    (conv_id,),
                )
                return True
            return False

    # ─── Custom User Coaches ───
    @staticmethod
    def _normalize_coach_fields(
        name: str,
        system_prompt: str,
        voice: str = "af_heart",
        speech_speed: float = 1.0,
        starter_prompts: Optional[List[str]] = None,
    ) -> Tuple[str, str, str, float, List[str]]:
        clean_name = " ".join((name or "").split())
        if not clean_name or len(clean_name) > 80:
            raise ValueError("Coach name must be 1–80 characters.")
        clean_prompt = (system_prompt or "").strip()
        if not clean_prompt or len(clean_prompt) > 4000:
            raise ValueError("System prompt must be 1–4000 characters.")
        clean_voice = (voice or "af_heart").strip()[:40] or "af_heart"
        try:
            clean_speed = max(0.75, min(1.4, float(speech_speed)))
        except (TypeError, ValueError):
            clean_speed = 1.0
        clean_starters: List[str] = []
        if isinstance(starter_prompts, list):
            for item in starter_prompts:
                txt = " ".join(str(item or "").split())[:200]
                if txt:
                    clean_starters.append(txt)
                if len(clean_starters) >= 6:
                    break
        return clean_name, clean_prompt, clean_voice, round(clean_speed, 2), clean_starters

    @staticmethod
    def _row_to_coach(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            starters = json.loads(row["starter_prompts_json"] or "[]")
            if not isinstance(starters, list):
                starters = []
        except Exception:
            starters = []
        return {
            "id": row["id"],
            "name": row["name"],
            "system_prompt": row["system_prompt"],
            "voice": row["voice"],
            "speech_speed": float(row["speech_speed"]),
            "starter_prompts": starters,
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_coaches(self, user_id: str) -> List[Dict[str, Any]]:
        with self._db_lock:
            rows = self._conn.execute(
                """
                SELECT id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at
                FROM coaches
                WHERE user_id = ?
                ORDER BY created_at ASC
                """,
                (user_id,),
            ).fetchall()
        return [self._row_to_coach(r) for r in rows]

    def get_coach(self, user_id: str, coach_id: str) -> Optional[Dict[str, Any]]:
        clean_id = (coach_id or "").strip()
        if not clean_id:
            return None
        with self._db_lock:
            row = self._conn.execute(
                """
                SELECT id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at
                FROM coaches
                WHERE id = ? AND user_id = ?
                """,
                (clean_id, user_id),
            ).fetchone()
        return self._row_to_coach(row) if row else None

    def create_coach(
        self,
        user_id: str,
        name: str,
        system_prompt: str,
        voice: str = "af_heart",
        speech_speed: float = 1.0,
        starter_prompts: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        clean_name, clean_prompt, clean_voice, clean_speed, clean_starters = (
            self._normalize_coach_fields(name, system_prompt, voice, speech_speed, starter_prompts)
        )
        now = time.time()
        coach_id = f"coach_{uuid.uuid4().hex[:12]}"
        starters_json = json.dumps(clean_starters)
        with self._db_lock, self._conn:
            self._conn.execute(
                """
                INSERT INTO coaches (id, user_id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    coach_id,
                    user_id,
                    clean_name,
                    clean_prompt,
                    clean_voice,
                    clean_speed,
                    starters_json,
                    now,
                    now,
                ),
            )
        return {
            "id": coach_id,
            "name": clean_name,
            "system_prompt": clean_prompt,
            "voice": clean_voice,
            "speech_speed": clean_speed,
            "starter_prompts": clean_starters,
            "created_at": now,
            "updated_at": now,
        }

    def update_coach(
        self,
        user_id: str,
        coach_id: str,
        name: str,
        system_prompt: str,
        voice: str = "af_heart",
        speech_speed: float = 1.0,
        starter_prompts: Optional[List[str]] = None,
    ) -> Optional[Dict[str, Any]]:
        clean_id = (coach_id or "").strip()
        if not clean_id:
            return None
        clean_name, clean_prompt, clean_voice, clean_speed, clean_starters = (
            self._normalize_coach_fields(name, system_prompt, voice, speech_speed, starter_prompts)
        )
        now = time.time()
        starters_json = json.dumps(clean_starters)
        with self._db_lock, self._conn:
            cur = self._conn.execute(
                """
                UPDATE coaches
                SET name = ?, system_prompt = ?, voice = ?, speech_speed = ?, starter_prompts_json = ?, updated_at = ?
                WHERE id = ? AND user_id = ?
                """,
                (
                    clean_name,
                    clean_prompt,
                    clean_voice,
                    clean_speed,
                    starters_json,
                    now,
                    clean_id,
                    user_id,
                ),
            )
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                """
                SELECT id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at
                FROM coaches
                WHERE id = ? AND user_id = ?
                """,
                (clean_id, user_id),
            ).fetchone()
        return self._row_to_coach(row) if row else None

    def delete_coach(self, user_id: str, coach_id: str) -> bool:
        clean_id = (coach_id or "").strip()
        if not clean_id:
            return False
        with self._db_lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM coaches WHERE id = ? AND user_id = ?",
                (clean_id, user_id),
            )
            return cur.rowcount > 0
