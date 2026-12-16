"""Gateway Authentication, Distributed/Multi-Process RBAC, Refresh Rotation & Conversations.

Security & Scalability Architecture:
- Coordination Backend: Redis (via REDIS_URL with atomic GETDEL / SETEX / Lua ZSET)
  for horizontal multi-replica gateways, with transactional MySQL InnoDB fallback
  (SELECT ... FOR UPDATE + TTL leases) for single-host multi-worker.
- Identity & Refresh Rotation: MySQL InnoDB (UUIDv4 PK + scrypt 16384/8/1) with 15-min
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
import queue
import re
import secrets
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Iterator, List, Optional, Tuple
from urllib.parse import unquote, urlparse

import pymysql
import pymysql.cursors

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

_SAFE_DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")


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


# ─── MySQL Connection Pool ───
def _parse_mysql_config(mysql_url: Optional[str] = None) -> Dict[str, Any]:
    raw_url = (mysql_url if mysql_url is not None else os.getenv("MYSQL_URL", "")).strip()
    try:
        pool_size = max(2, int(os.getenv("MYSQL_POOL_SIZE", "8")))
    except (TypeError, ValueError):
        pool_size = 8

    if raw_url:
        parsed = urlparse(raw_url)
        if parsed.scheme not in ("mysql", "mysql+pymysql"):
            raise ValueError(f"Unsupported MYSQL_URL scheme: {parsed.scheme!r}")
        db_name = parsed.path.lstrip("/") or "voiceai"
        return {
            "host": parsed.hostname or "127.0.0.1",
            "port": parsed.port or 3306,
            "user": unquote(parsed.username or "voiceai"),
            "password": unquote(parsed.password or ""),
            "database": db_name,
            "pool_size": pool_size,
        }

    try:
        port = int(os.getenv("MYSQL_PORT", "3306"))
    except (TypeError, ValueError):
        port = 3306

    return {
        "host": os.getenv("MYSQL_HOST", "127.0.0.1").strip() or "127.0.0.1",
        "port": port,
        "user": os.getenv("MYSQL_USER", "voiceai").strip() or "voiceai",
        "password": os.getenv("MYSQL_PASSWORD", "voiceai_secret"),
        "database": os.getenv("MYSQL_DATABASE", "voiceai").strip() or "voiceai",
        "pool_size": pool_size,
    }


class _MySQLPool:
    """Thread-safe LIFO connection pool over PyMySQL DictCursor connections."""

    def __init__(self, mysql_url: Optional[str] = None) -> None:
        cfg = _parse_mysql_config(mysql_url)
        self._database = str(cfg.pop("database"))
        self._pool_size = int(cfg.pop("pool_size"))
        self._conn_kwargs: Dict[str, Any] = {
            **cfg,
            "charset": "utf8mb4",
            "cursorclass": pymysql.cursors.DictCursor,
            "autocommit": True,
            "connect_timeout": 10,
            "read_timeout": 30,
            "write_timeout": 30,
        }
        self._pool: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=self._pool_size)
        self._ensure_database_ready()

    def _connect(self, *, include_db: bool = True):
        kwargs = dict(self._conn_kwargs)
        if include_db:
            kwargs["database"] = self._database
        return pymysql.connect(**kwargs)

    def _ensure_database_ready(self, retries: int = 15, delay_sec: float = 1.0) -> None:
        last_exc: Optional[Exception] = None
        for attempt in range(retries):
            try:
                conn = self._connect(include_db=True)
                self._pool.put(conn)
                return
            except pymysql.err.OperationalError as exc:
                err_code = exc.args[0] if exc.args else None
                if err_code == 1049 and _SAFE_DB_NAME_RE.match(self._database):
                    # Database doesn't exist yet — create it if user has privilege
                    root_conn = self._connect(include_db=False)
                    try:
                        with root_conn.cursor() as cur:
                            cur.execute(
                                f"CREATE DATABASE IF NOT EXISTS `{self._database}` "
                                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                            )
                    finally:
                        root_conn.close()
                    conn = self._connect(include_db=True)
                    self._pool.put(conn)
                    return
                if err_code in (1044, 1045):
                    raise RuntimeError(
                        f"MySQL authentication failed for user '{self._conn_kwargs['user']}' "
                        f"at {self._conn_kwargs['host']}:{self._conn_kwargs['port']} "
                        f"(db={self._database}): {exc}. "
                        "Set MYSQL_USER/MYSQL_PASSWORD (or MYSQL_URL) in .env to match your running MySQL server, "
                        "or create the user and grant access to the database."
                    ) from exc
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(delay_sec)
        raise RuntimeError(
            f"Unable to connect to MySQL at {self._conn_kwargs['host']}:{self._conn_kwargs['port']} "
            f"(db={self._database}): {last_exc}"
        ) from last_exc

    @contextmanager
    def connection(self, *, transactional: bool = False) -> Iterator[Any]:
        conn = None
        try:
            conn = self._pool.get_nowait()
            conn.ping(reconnect=True)
        except queue.Empty:
            conn = self._connect(include_db=True)
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError):
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            conn = self._connect(include_db=True)

        broken = False
        try:
            if transactional:
                conn.begin()
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    try:
                        conn.rollback()
                    except Exception:
                        broken = True
                    raise
            else:
                yield conn
        except (pymysql.err.OperationalError, pymysql.err.InterfaceError):
            broken = True
            raise
        finally:
            if broken:
                try:
                    conn.close()
                except Exception:
                    pass
            else:
                try:
                    self._pool.put_nowait(conn)
                except queue.Full:
                    try:
                        conn.close()
                    except Exception:
                        pass

    def close(self) -> None:
        while True:
            try:
                conn = self._pool.get_nowait()
                try:
                    conn.close()
                except Exception:
                    pass
            except queue.Empty:
                break


# ─── Multi-Replica Coordination Backends ───
class MysqlCoordinationBackend:
    """Process-safe MySQL InnoDB coordination backend (SELECT...FOR UPDATE + leases)."""

    mode = "mysql"

    def __init__(self, pool: _MySQLPool) -> None:
        self._pool = pool
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS ws_tickets (
                    ticket VARCHAR(128) PRIMARY KEY,
                    user_json TEXT NOT NULL,
                    expires_at DOUBLE NOT NULL,
                    INDEX idx_wst_exp (expires_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS revoked_jtis (
                    jti VARCHAR(128) PRIMARY KEY,
                    expires_at DOUBLE NOT NULL,
                    INDEX idx_rjti_exp (expires_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS session_leases (
                    lease_id VARCHAR(128) PRIMARY KEY,
                    user_id VARCHAR(64) NOT NULL,
                    expires_at DOUBLE NOT NULL,
                    INDEX idx_leases_user (user_id, expires_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS rate_limit_events (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    rl_key VARCHAR(191) NOT NULL,
                    ts DOUBLE NOT NULL,
                    INDEX idx_rl_key_ts (rl_key, ts)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )

    def store_ws_ticket(self, ticket: str, user_json: str, ttl_seconds: float) -> None:
        now = time.time()
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM ws_tickets WHERE expires_at <= %s", (now,))
            cur.execute(
                "INSERT INTO ws_tickets (ticket, user_json, expires_at) VALUES (%s, %s, %s)",
                (ticket, user_json, now + ttl_seconds),
            )

    def pop_ws_ticket(self, ticket: str) -> Optional[str]:
        now = time.time()
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT user_json, expires_at FROM ws_tickets WHERE ticket = %s FOR UPDATE",
                (ticket,),
            )
            row = cur.fetchone()
            if not row:
                return None
            cur.execute("DELETE FROM ws_tickets WHERE ticket = %s", (ticket,))
        if float(row["expires_at"]) <= now:
            return None
        return str(row["user_json"])

    def revoke_jti(self, jti: str, ttl_seconds: float) -> None:
        now = time.time()
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM revoked_jtis WHERE expires_at <= %s", (now,))
            cur.execute(
                """
                INSERT INTO revoked_jtis (jti, expires_at)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE expires_at = VALUES(expires_at)
                """,
                (jti, now + max(1.0, ttl_seconds)),
            )

    def is_jti_revoked(self, jti: str) -> bool:
        now = time.time()
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT expires_at FROM revoked_jtis WHERE jti = %s", (jti,)
            )
            row = cur.fetchone()
        return bool(row and float(row["expires_at"]) > now)

    def acquire_lease(
        self, user_id: str, lease_id: str, limit: int, ttl_seconds: float
    ) -> Tuple[bool, int]:
        now = time.time()
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM session_leases WHERE expires_at <= %s", (now,))
            cur.execute(
                "SELECT COUNT(*) AS c FROM session_leases WHERE user_id = %s FOR UPDATE",
                (user_id,),
            )
            cnt = int(cur.fetchone()["c"])
            if cnt >= limit:
                return False, cnt
            cur.execute(
                "INSERT INTO session_leases (lease_id, user_id, expires_at) VALUES (%s, %s, %s)",
                (lease_id, user_id, now + ttl_seconds),
            )
            return True, cnt + 1

    def renew_lease(self, user_id: str, lease_id: str, ttl_seconds: float) -> None:
        now = time.time()
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE session_leases SET expires_at = %s WHERE lease_id = %s AND user_id = %s",
                (now + ttl_seconds, lease_id, user_id),
            )

    def release_lease(self, user_id: str, lease_id: str) -> None:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM session_leases WHERE lease_id = %s AND user_id = %s",
                (lease_id, user_id),
            )

    def total_leases(self) -> int:
        now = time.time()
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM session_leases WHERE expires_at <= %s", (now,))
            cur.execute("SELECT COUNT(*) AS c FROM session_leases")
            row = cur.fetchone()
            return int(row["c"]) if row else 0

    def check_rate_limit(self, key: str, limit: int, window_seconds: float) -> Tuple[bool, float]:
        now = time.time()
        window_start = now - window_seconds
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rate_limit_events WHERE rl_key = %s AND ts < %s",
                (key, window_start),
            )
            cur.execute(
                "SELECT ts FROM rate_limit_events WHERE rl_key = %s ORDER BY ts ASC FOR UPDATE",
                (key,),
            )
            rows = cur.fetchall()
            if len(rows) >= limit:
                oldest = float(rows[0]["ts"])
                return False, max(1.0, (oldest + window_seconds) - now)
            cur.execute(
                "INSERT INTO rate_limit_events (rl_key, ts) VALUES (%s, %s)",
                (key, now),
            )
            return True, 0.0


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
    """Thread-safe MySQL identity store, JWT/Refresh manager, RBAC quotas & conversations."""

    def __init__(
        self,
        mysql_url: Optional[str] = None,
        redis_url: Optional[str] = None,
        *,
        pool: Optional[_MySQLPool] = None,
    ) -> None:
        self._secret = _load_or_create_jwt_secret()
        self._owns_pool = pool is None
        self._pool = pool if pool is not None else _MySQLPool(mysql_url)

        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id VARCHAR(64) PRIMARY KEY,
                    email VARCHAR(255) NOT NULL UNIQUE,
                    name VARCHAR(120) NOT NULL,
                    password_hash VARCHAR(255) NOT NULL,
                    role ENUM('student', 'pro', 'admin') NOT NULL DEFAULT 'student',
                    created_at DOUBLE NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    token_hash VARCHAR(128) PRIMARY KEY,
                    user_id VARCHAR(64) NOT NULL,
                    expires_at DOUBLE NOT NULL,
                    revoked TINYINT(1) NOT NULL DEFAULT 0,
                    created_at DOUBLE NOT NULL,
                    INDEX idx_refresh_user (user_id),
                    INDEX idx_refresh_expires (expires_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conversations (
                    id VARCHAR(64) PRIMARY KEY,
                    user_id VARCHAR(64) NOT NULL,
                    title VARCHAR(255) NOT NULL,
                    coach_mode VARCHAR(120) NOT NULL,
                    rolling_summary TEXT NOT NULL,
                    created_at DOUBLE NOT NULL,
                    updated_at DOUBLE NOT NULL,
                    INDEX idx_conv_user (user_id, updated_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS conversation_messages (
                    id BIGINT AUTO_INCREMENT PRIMARY KEY,
                    conversation_id VARCHAR(64) NOT NULL,
                    role VARCHAR(32) NOT NULL,
                    content MEDIUMTEXT NOT NULL,
                    metrics_json TEXT NULL,
                    created_at DOUBLE NOT NULL,
                    INDEX idx_cmsg_conv (conversation_id, id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS coaches (
                    id VARCHAR(64) PRIMARY KEY,
                    user_id VARCHAR(64) NOT NULL,
                    name VARCHAR(120) NOT NULL,
                    system_prompt TEXT NOT NULL,
                    voice VARCHAR(64) NOT NULL DEFAULT 'af_heart',
                    speech_speed DOUBLE NOT NULL DEFAULT 1.0,
                    starter_prompts_json TEXT NOT NULL,
                    created_at DOUBLE NOT NULL,
                    updated_at DOUBLE NOT NULL,
                    INDEX idx_coaches_user (user_id, created_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
                """
            )

        self._mysql_coord = MysqlCoordinationBackend(self._pool)
        target_redis = redis_url if redis_url is not None else os.getenv("REDIS_URL", "").strip()
        if target_redis:
            try:
                self._coord: Any = RedisCoordinationBackend(target_redis)
                print(f"Coordination backend: Redis ({target_redis})")
            except Exception as exc:
                print(f"WARNING: Redis unavailable ({exc}); falling back to transactional MySQL.")
                self._coord = self._mysql_coord
        else:
            self._coord = self._mysql_coord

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

        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            for legacy_email in LEGACY_DEMO_EMAILS:
                if legacy_email == email:
                    continue
                cur.execute("SELECT id FROM users WHERE email = %s", (legacy_email,))
                row = cur.fetchone()
                if row:
                    cur.execute(
                        "DELETE FROM refresh_tokens WHERE user_id = %s", (row["id"],)
                    )
                    cur.execute("DELETE FROM users WHERE id = %s", (row["id"],))

            cur.execute("SELECT id, role FROM users WHERE email = %s", (email,))
            existing = cur.fetchone()
            if not existing:
                cur.execute(
                    "INSERT INTO users (id, email, name, password_hash, role, created_at) "
                    "VALUES (%s, %s, %s, %s, 'admin', %s)",
                    (str(uuid.uuid4()), email, name, hash_password(pw), time.time()),
                )
            elif existing["role"] != "admin":
                cur.execute(
                    "UPDATE users SET role = 'admin' WHERE id = %s", (existing["id"],)
                )
        return email

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()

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
        try:
            with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO users (id, email, name, password_hash, role, created_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (user.id, user.email, user.name, pw_hash, user.role, time.time()),
                )
        except pymysql.err.IntegrityError as exc:
            raise ValueError("An account with that email already exists.") from exc
        return user

    def authenticate_user(self, email: str, password: str) -> Optional[AuthUser]:
        clean_email = (email or "").strip().lower()
        if not clean_email or not password:
            return None
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, password_hash, role FROM users WHERE email = %s",
                (clean_email,),
            )
            row = cur.fetchone()
        if not row or not verify_password(password, row["password_hash"]):
            return None
        return AuthUser(
            id=row["id"],
            email=row["email"],
            name=row["name"],
            role=row["role"],
        )

    def get_user_by_id(self, user_id: str) -> Optional[AuthUser]:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, email, name, role FROM users WHERE id = %s",
                (user_id,),
            )
            row = cur.fetchone()
        if not row:
            return None
        return AuthUser(id=row["id"], email=row["email"], name=row["name"], role=row["role"])

    def count_users(self) -> int:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS cnt FROM users")
            row = cur.fetchone()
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
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM refresh_tokens WHERE expires_at <= %s", (now,))
            cur.execute(
                "INSERT INTO refresh_tokens (token_hash, user_id, expires_at, revoked, created_at) "
                "VALUES (%s, %s, %s, 0, %s)",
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

        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT user_id, expires_at, revoked FROM refresh_tokens WHERE token_hash = %s FOR UPDATE",
                (tok_hash,),
            )
            row = cur.fetchone()
            if not row:
                return None
            user_id = str(row["user_id"])
            if int(row["revoked"]) == 1:
                # Replay attack detected: invalidate entire refresh token family
                cur.execute(
                    "UPDATE refresh_tokens SET revoked = 1 WHERE user_id = %s",
                    (user_id,),
                )
                return None
            if float(row["expires_at"]) <= now:
                cur.execute(
                    "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = %s",
                    (tok_hash,),
                )
                return None

            cur.execute(
                "SELECT id, email, name, role FROM users WHERE id = %s",
                (user_id,),
            )
            user_row = cur.fetchone()
            if not user_row:
                return None

            cur.execute(
                "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = %s",
                (tok_hash,),
            )
            cur.execute(
                "INSERT INTO refresh_tokens (token_hash, user_id, expires_at, revoked, created_at) "
                "VALUES (%s, %s, %s, 0, %s)",
                (new_hash, user_id, now + DEFAULT_REFRESH_TTL_SECONDS, now),
            )
            live_user = AuthUser(
                id=user_row["id"],
                email=user_row["email"],
                name=user_row["name"],
                role=user_row["role"],
            )
            return live_user, new_raw

    def revoke_refresh_token(self, raw_token: str) -> None:
        if not raw_token:
            return
        tok_hash = self._hash_refresh(raw_token)
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "UPDATE refresh_tokens SET revoked = 1 WHERE token_hash = %s",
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
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            if clean_id:
                cur.execute(
                    "SELECT id FROM conversations WHERE id = %s AND user_id = %s",
                    (clean_id, user_id),
                )
                row = cur.fetchone()
                if row:
                    cur.execute(
                        "UPDATE conversations SET coach_mode = %s, updated_at = %s WHERE id = %s",
                        (coach_mode, now, clean_id),
                    )
                    return clean_id

            new_id = f"conv_{uuid.uuid4().hex[:12]}"
            cur.execute(
                "INSERT INTO conversations (id, user_id, title, coach_mode, rolling_summary, created_at, updated_at) "
                "VALUES (%s, %s, %s, %s, '', %s, %s)",
                (new_id, user_id, "New Session", coach_mode, now, now),
            )
            return new_id

    def get_conversation_context(
        self,
        user_id: str,
        conv_id: str,
        max_recent: int = 12,
    ) -> Tuple[str, List[Dict[str, Any]]]:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT rolling_summary FROM conversations WHERE id = %s AND user_id = %s",
                (conv_id, user_id),
            )
            conv = cur.fetchone()
            if not conv:
                return "", []
            cur.execute(
                "SELECT role, content, metrics_json FROM conversation_messages "
                "WHERE conversation_id = %s ORDER BY id ASC",
                (conv_id,),
            )
            rows = cur.fetchall()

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
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT title, rolling_summary FROM conversations WHERE id = %s AND user_id = %s FOR UPDATE",
                (conv_id, user_id),
            )
            conv = cur.fetchone()
            if not conv:
                return

            title = str(conv["title"])
            if title == "New Session" and user_text:
                title = user_text[:56] + ("..." if len(user_text) > 56 else "")

            cur.execute(
                "INSERT INTO conversation_messages (conversation_id, role, content, metrics_json, created_at) "
                "VALUES (%s, 'user', %s, NULL, %s)",
                (conv_id, user_text, now),
            )
            if ai_text:
                cur.execute(
                    "INSERT INTO conversation_messages (conversation_id, role, content, metrics_json, created_at) "
                    "VALUES (%s, 'assistant', %s, %s, %s)",
                    (conv_id, ai_text, metrics_raw, now + 0.001),
                )

            cur.execute(
                "SELECT id, role, content FROM conversation_messages "
                "WHERE conversation_id = %s ORDER BY id ASC",
                (conv_id,),
            )
            rows = cur.fetchall()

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
                cur.execute(
                    "DELETE FROM conversation_messages WHERE conversation_id = %s AND id <= %s",
                    (conv_id, cutoff_id),
                )

            cur.execute(
                "UPDATE conversations SET title = %s, rolling_summary = %s, updated_at = %s WHERE id = %s",
                (title, rolling_summary, now, conv_id),
            )

    def list_conversations(self, user_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.id, c.title, c.coach_mode, c.updated_at,
                       (SELECT COUNT(*) FROM conversation_messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                WHERE c.user_id = %s
                ORDER BY c.updated_at DESC
                LIMIT %s
                """,
                (user_id, int(limit)),
            )
            rows = cur.fetchall()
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
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT id, title, coach_mode, rolling_summary, created_at, updated_at "
                "FROM conversations WHERE id = %s AND user_id = %s",
                (conv_id, user_id),
            )
            conv = cur.fetchone()
            if not conv:
                return None
            cur.execute(
                "SELECT role, content, metrics_json, created_at FROM conversation_messages "
                "WHERE conversation_id = %s ORDER BY id ASC",
                (conv_id,),
            )
            rows = cur.fetchall()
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
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM conversations WHERE id = %s AND user_id = %s",
                (conv_id, user_id),
            )
            if cur.rowcount > 0:
                cur.execute(
                    "DELETE FROM conversation_messages WHERE conversation_id = %s",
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
    def _row_to_coach(row: Dict[str, Any]) -> Dict[str, Any]:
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
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at
                FROM coaches
                WHERE user_id = %s
                ORDER BY created_at ASC
                """,
                (user_id,),
            )
            rows = cur.fetchall()
        return [self._row_to_coach(r) for r in rows]

    def get_coach(self, user_id: str, coach_id: str) -> Optional[Dict[str, Any]]:
        clean_id = (coach_id or "").strip()
        if not clean_id:
            return None
        with self._pool.connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at
                FROM coaches
                WHERE id = %s AND user_id = %s
                """,
                (clean_id, user_id),
            )
            row = cur.fetchone()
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
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO coaches (id, user_id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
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
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                UPDATE coaches
                SET name = %s, system_prompt = %s, voice = %s, speech_speed = %s, starter_prompts_json = %s, updated_at = %s
                WHERE id = %s AND user_id = %s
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
            cur.execute(
                """
                SELECT id, name, system_prompt, voice, speech_speed, starter_prompts_json, created_at, updated_at
                FROM coaches
                WHERE id = %s AND user_id = %s
                """,
                (clean_id, user_id),
            )
            row = cur.fetchone()
        return self._row_to_coach(row) if row else None

    def delete_coach(self, user_id: str, coach_id: str) -> bool:
        clean_id = (coach_id or "").strip()
        if not clean_id:
            return False
        with self._pool.connection(transactional=True) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM coaches WHERE id = %s AND user_id = %s",
                (clean_id, user_id),
            )
            return cur.rowcount > 0
