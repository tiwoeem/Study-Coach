"""ZeroMQ Curve25519 (CurveZMQ) + ZAP mutual authentication helpers.

Supports two provisioning modes seamlessly:
1. Environment variables (for multi-VM / container deployments):
   - Workers (ROUTER): ZMQ_SERVER_PUBLIC_KEY, ZMQ_SERVER_SECRET_KEY,
     and ZMQ_AUTHORIZED_CLIENT_KEYS (comma-separated Z85 public keys;
     defaults to ZMQ_CLIENT_PUBLIC_KEY if omitted).
   - Gateway / Clients (REQ): ZMQ_CLIENT_PUBLIC_KEY, ZMQ_CLIENT_SECRET_KEY,
     and ZMQ_SERVER_PUBLIC_KEY (server public key to authenticate against).
2. Local certificate directory (`certs/`, auto-generated on first boot):
   - certs/server.key & certs/server.key_secret
   - certs/client.key & certs/client.key_secret
   - certs/authorized_clients/client.key
"""

from __future__ import annotations

import fcntl
import os
import shutil
from typing import Optional, Tuple

import zmq
import zmq.auth
from zmq.auth.asyncio import AsyncioAuthenticator

_THIS_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = (
    os.path.dirname(_THIS_DIR)
    if os.path.basename(_THIS_DIR) == "backend"
    else _THIS_DIR
)


def _load_dotenv() -> None:
    """Populate unset env vars from .env in project root or module dir."""
    env_path = next(
        (
            p
            for p in (
                os.path.join(_PROJECT_ROOT, ".env"),
                os.path.join(_THIS_DIR, ".env"),
            )
            if os.path.exists(p)
        ),
        None,
    )
    if not env_path:
        return
    with open(env_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                val = val[1:-1]
            if key:
                os.environ.setdefault(key, val)


_load_dotenv()


def get_certs_dir() -> str:
    """Return the directory holding CurveZMQ certificates."""
    env_dir = os.getenv("ZMQ_CERTS_DIR", "").strip()
    if env_dir:
        return env_dir
    return os.path.join(_PROJECT_ROOT, "certs")


def _encode_z85(key: str) -> bytes:
    raw = key.strip().encode("ascii")
    if len(raw) != 40:
        raise ValueError(
            f"Expected 40-char Z85 Curve25519 key, got length {len(raw)}"
        )
    return raw


def ensure_local_certificates(force_regenerate: bool = False) -> str:
    """Ensure server/client CurveZMQ keypairs exist under certs_dir safely."""
    certs_dir = get_certs_dir()
    auth_dir = os.path.join(certs_dir, "authorized_clients")
    os.makedirs(auth_dir, exist_ok=True)

    lock_path = os.path.join(certs_dir, ".init.lock")
    with open(lock_path, "w", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            srv_pub = os.path.join(certs_dir, "server.key")
            srv_sec = os.path.join(certs_dir, "server.key_secret")
            cli_pub = os.path.join(certs_dir, "client.key")
            cli_sec = os.path.join(certs_dir, "client.key_secret")
            auth_cli_pub = os.path.join(auth_dir, "client.key")

            if force_regenerate or not (
                os.path.exists(srv_pub) and os.path.exists(srv_sec)
            ):
                for path in (srv_pub, srv_sec):
                    if os.path.exists(path):
                        os.remove(path)
                zmq.auth.create_certificates(certs_dir, "server")
                if os.path.exists(srv_sec):
                    os.chmod(srv_sec, 0o600)

            if force_regenerate or not (
                os.path.exists(cli_pub) and os.path.exists(cli_sec)
            ):
                for path in (cli_pub, cli_sec):
                    if os.path.exists(path):
                        os.remove(path)
                zmq.auth.create_certificates(certs_dir, "client")
                if os.path.exists(cli_sec):
                    os.chmod(cli_sec, 0o600)

            if force_regenerate or not os.path.exists(auth_cli_pub):
                shutil.copy2(cli_pub, auth_cli_pub)
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    return certs_dir


def load_server_keypair() -> Tuple[bytes, bytes]:
    """Return (public_z85_bytes, secret_z85_bytes) for ROUTER workers."""
    env_sec = os.getenv("ZMQ_SERVER_SECRET_KEY", "").strip()
    env_pub = os.getenv("ZMQ_SERVER_PUBLIC_KEY", "").strip()
    if env_sec:
        sec_bytes = _encode_z85(env_sec)
        pub_bytes = (
            _encode_z85(env_pub) if env_pub else zmq.curve_public(sec_bytes)
        )
        return pub_bytes, sec_bytes

    certs_dir = ensure_local_certificates()
    pub, sec = zmq.auth.load_certificate(os.path.join(certs_dir, "server.key_secret"))
    if sec is None:
        raise RuntimeError("Server secret key missing from server.key_secret")
    return pub, sec


def load_client_keys() -> Tuple[bytes, bytes, bytes]:
    """Return (client_pub, client_sec, server_pub) in Z85 bytes for REQ clients."""
    env_cli_sec = os.getenv("ZMQ_CLIENT_SECRET_KEY", "").strip()
    env_cli_pub = os.getenv("ZMQ_CLIENT_PUBLIC_KEY", "").strip()
    env_srv_pub = os.getenv("ZMQ_SERVER_PUBLIC_KEY", "").strip()

    if env_cli_sec and env_srv_pub:
        cli_sec = _encode_z85(env_cli_sec)
        cli_pub = (
            _encode_z85(env_cli_pub)
            if env_cli_pub
            else zmq.curve_public(cli_sec)
        )
        srv_pub = _encode_z85(env_srv_pub)
        return cli_pub, cli_sec, srv_pub

    certs_dir = ensure_local_certificates()
    cli_pub, cli_sec = zmq.auth.load_certificate(
        os.path.join(certs_dir, "client.key_secret")
    )
    srv_pub, _ = zmq.auth.load_certificate(os.path.join(certs_dir, "server.key"))
    if cli_sec is None:
        raise RuntimeError("Client secret key missing from client.key_secret")
    return cli_pub, cli_sec, srv_pub


def start_zap_authenticator(context: zmq.Context) -> AsyncioAuthenticator:
    """Start ZAP authenticator on the worker ZMQ context and configure Curve auth."""
    auth = AsyncioAuthenticator(context)
    auth.start()
    auth.allow_any = False

    env_allowed = os.getenv("ZMQ_AUTHORIZED_CLIENT_KEYS", "").strip()
    env_client_pub = os.getenv("ZMQ_CLIENT_PUBLIC_KEY", "").strip()

    if env_allowed:
        keys = [_encode_z85(k) for k in env_allowed.split(",") if k.strip()]
        auth.certs["*"] = {k: True for k in keys}
    elif env_client_pub:
        auth.certs["*"] = {_encode_z85(env_client_pub): True}
    else:
        certs_dir = ensure_local_certificates()
        auth_dir = os.path.join(certs_dir, "authorized_clients")
        auth.configure_curve(domain="*", location=auth_dir)

    return auth


def configure_curve_server(socket: zmq.Socket) -> bytes:
    """Enable CurveZMQ server mode and keys on a ROUTER socket prior to bind()."""
    pub, sec = load_server_keypair()
    socket.setsockopt(zmq.CURVE_PUBLICKEY, pub)
    socket.setsockopt(zmq.CURVE_SECRETKEY, sec)
    socket.setsockopt(zmq.CURVE_SERVER, True)
    return pub


def configure_curve_client(
    socket: zmq.Socket,
    server_public_key: Optional[bytes] = None,
) -> bytes:
    """Enable CurveZMQ client keys and server pin on a REQ socket prior to connect()."""
    cli_pub, cli_sec, srv_pub = load_client_keys()
    pinned_srv = server_public_key if server_public_key is not None else srv_pub
    socket.setsockopt(zmq.CURVE_PUBLICKEY, cli_pub)
    socket.setsockopt(zmq.CURVE_SECRETKEY, cli_sec)
    socket.setsockopt(zmq.CURVE_SERVERKEY, pinned_srv)
    return cli_pub
