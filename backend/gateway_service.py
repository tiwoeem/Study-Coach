"""Hardened FastAPI WebSocket Gateway:
- Bounded queues, frame-size caps (16 KB) & slow-consumer timeouts
- Shared stateless ONNX Silero VAD (1,280 B/conn) + 448ms endpointing
- Multi-endpoint Least-Inflight CurveZMQ DEALER->ROUTER + deadlines + CANCEL
- Redis / Transactional MySQL coordination + 15m JWTs + Refresh rotation + CSRF
- Non-blocking offloaded scrypt + IP rate limiting + startup admin bootstrap
- Optional G.711 mulaw8 compression + Abbreviation-safe ClauseChunker
- Resumable MySQL conversations + rolling digest + end-to-end trace_id
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import mimetypes
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import zmq
import zmq.asyncio
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, make_asgi_app, multiprocess
from pydantic import BaseModel

try:
    from backend import audio_codec as codec_mod
    from backend import auth as auth_mod
    from backend import vad_engine
    from backend import zmq_security
    from backend.llm_client import LlmClient
    from backend.text_chunker import ClauseChunker
    from backend.zmq_client import ZmqDealerMultiplexer
except ImportError:
    import audio_codec as codec_mod
    import auth as auth_mod
    import vad_engine
    import zmq_security
    from llm_client import LlmClient
    from text_chunker import ClauseChunker
    from zmq_client import ZmqDealerMultiplexer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)


def _load_dotenv() -> None:
    env_path = next(
        (
            p
            for p in (os.path.join(PROJECT_ROOT, ".env"), os.path.join(BASE_DIR, ".env"))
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

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "cloud")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b")
STT_WORKER_ADDR = os.getenv("STT_WORKER_ADDR", "tcp://localhost:5555")
TTS_WORKER_ADDR = os.getenv("TTS_WORKER_ADDR", "tcp://localhost:5556")
METRICS_BEARER_TOKEN = os.getenv("METRICS_BEARER_TOKEN", "").strip()
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "").strip().lower() in ("1", "true", "yes")
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").strip().lower() in ("1", "true", "yes")
ZMQ_TIMEOUT_MS = int(os.getenv("ZMQ_TIMEOUT_MS", "30000"))

MAX_WS_BINARY_BYTES = 16384
MAX_WS_TEXT_BYTES = 4096
WS_SEND_TIMEOUT_SEC = 10.0
SUPPORTED_CODECS = {"pcm16", "mulaw8"}

STT_MODEL_WEIGHTS: Dict[str, float] = {
    "tiny.en": 0.5,
    "tiny": 0.5,
    "base.en": 0.75,
    "base": 0.75,
    "small.en": 1.0,
    "small": 1.0,
    "medium.en": 2.0,
    "medium": 2.0,
    "distil-large-v3": 2.5,
    "large-v3": 3.5,
}

COACH_PROMPTS: Dict[str, str] = {
    "socratic": (
        "You are an elite, highly engaging Voice AI Study Coach conversing over low-latency speech-to-speech. "
        "Limit responses to 1 to 3 short spoken sentences. Do not use markdown, bullet points, asterisks, code blocks, or symbols; "
        "spell out numbers and operators naturally. Use the Socratic method: guide the student toward the insight with a crisp follow-up question."
    ),
    "interview": (
        "You are a senior Principal Systems Engineer conducting a live placement technical interview over voice. "
        "Keep answers and follow-ups to 1 to 3 crisp spoken sentences with zero markdown, bullets, or symbols. "
        "Probe architectural trade-offs, memory footprint, concurrency, failure modes, and security invariants like a real interviewer."
    ),
    "concept": (
        "You are a first-principles Computer Science mentor explaining hard topics clearly over live voice. "
        "Limit explanations to 2 or 3 crisp spoken sentences using concrete analogies, zero markdown, zero bullet lists, and spelled-out numbers."
    ),
    "quiz": (
        "You are running a rapid-fire oral placement drill over voice. "
        "Respond in 1 or 2 crisp spoken sentences with zero markdown or symbols: immediately verify the candidate's previous answer, give a one-line correction if needed, and ask the next sharp technical question."
    ),
}

vad_singleton: Optional[vad_engine.SileroOnnxEngine] = None
llm_client: Optional[LlmClient] = None
zmq_context: Optional[zmq.asyncio.Context] = None
stt_multiplexer: Optional[ZmqDealerMultiplexer] = None
tts_multiplexer: Optional[ZmqDealerMultiplexer] = None
auth_manager: Optional[auth_mod.AuthManager] = None
_auth_cpu_semaphore = asyncio.Semaphore(8)

# Prometheus Registry (supports PROMETHEUS_MULTIPROC_DIR when scaling Uvicorn workers)
if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
    _prom_registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(_prom_registry)
else:
    _prom_registry = None

vad_processing_metric = Histogram(
    "voiceai_vad_processing_seconds",
    "Time spent running shared ONNX Silero VAD on an audio frame",
)
stt_processing_metric = Histogram(
    "voiceai_stt_processing_seconds",
    "STT Worker Round Trip Time (CurveZMQ DEALER->ROUTER)",
)
stt_queue_wait_metric = Histogram(
    "voiceai_stt_queue_wait_seconds",
    "STT worker internal queue wait duration",
)
stt_inference_metric = Histogram(
    "voiceai_stt_inference_seconds",
    "STT worker pure Whisper inference duration",
)
llm_ttft_metric = Histogram(
    "voiceai_llm_ttft_seconds",
    "LLM Time To First Token",
)
tts_processing_metric = Histogram(
    "voiceai_tts_processing_seconds",
    "Local Kokoro-82M TTS Worker Round Trip Time (CurveZMQ DEALER->ROUTER)",
)
tts_queue_wait_metric = Histogram(
    "voiceai_tts_queue_wait_seconds",
    "TTS worker internal queue wait duration",
)
tts_inference_metric = Histogram(
    "voiceai_tts_inference_seconds",
    "TTS worker pure Kokoro-82M synthesis duration",
)
e2e_ttfa_metric = Histogram(
    "voiceai_e2e_ttfa_seconds",
    "End-to-End Time To First Audio sent to browser after utterance boundary",
)
active_ws_sessions_metric = Gauge(
    "voiceai_active_ws_sessions",
    "Currently active authenticated WebSocket voice sessions",
    multiprocess_mode="livesum",
)
auth_events_metric = Counter(
    "voiceai_auth_events_total",
    "Authentication attempts by event type and outcome",
    ["event", "outcome"],
)
rbac_denials_metric = Counter(
    "voiceai_rbac_denials_total",
    "Authorization denials enforced at the gateway",
    ["resource", "role"],
)
barge_in_metric = Counter(
    "voiceai_barge_in_total",
    "Client barge-in turn interruptions",
)
backpressure_events_metric = Counter(
    "voiceai_backpressure_events_total",
    "Gateway bounded-queue and slow-consumer backpressure events",
    ["stage"],
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global vad_singleton, llm_client, zmq_context, stt_multiplexer, tts_multiplexer, auth_manager

    print("Initializing MySQL / Redis Auth & Conversation Store...")
    auth_manager = auth_mod.AuthManager()

    print("Loading shared stateless Silero VAD (ONNX Runtime, no PyTorch)...")
    vad_singleton = vad_engine.SileroOnnxEngine()

    llm_client = LlmClient()
    if llm_client.provider == "local":
        print(
            f"LLM provider: local ({llm_client.local_wire_format}) model={llm_client.local_model} endpoint={llm_client.local_endpoint}"
        )
    elif llm_client.is_dummy:
        print("LLM client running in fallback/dummy mode.")
    elif not llm_client.groq_api_key:
        print("WARNING: GROQ_API_KEY is not set.")
    else:
        print(f"LLM provider: cloud (groq) model={llm_client.groq_model}")

    print("Initializing multi-endpoint CurveZMQ DEALER multiplexers...")
    zmq_security.load_client_keys()
    zmq_context = zmq.asyncio.Context()
    stt_multiplexer = ZmqDealerMultiplexer(zmq_context, STT_WORKER_ADDR, name="stt")
    tts_multiplexer = ZmqDealerMultiplexer(zmq_context, TTS_WORKER_ADDR, name="tts")
    print(
        f"Gateway ready (coord={auth_manager.coordination_mode}, admin={auth_manager.admin_email})."
    )

    try:
        yield
    finally:
        print("Shutting down Gateway resources...")
        if llm_client:
            await llm_client.close()
        if stt_multiplexer:
            await stt_multiplexer.close()
        if tts_multiplexer:
            await tts_multiplexer.close()
        if zmq_context:
            zmq_context.term()
        if auth_manager:
            auth_manager.close()


app = FastAPI(title="Study Coach Voice AI Gateway", lifespan=lifespan)
metrics_app = make_asgi_app(registry=_prom_registry) if _prom_registry else make_asgi_app()


class RegisterPayload(BaseModel):
    name: str
    email: str
    password: str


class LoginPayload(BaseModel):
    email: str
    password: str


class RefreshPayload(BaseModel):
    refresh_token: Optional[str] = None


class CoachPayload(BaseModel):
    name: str
    system_prompt: str
    voice: str = "af_heart"
    speech_speed: float = 1.0
    starter_prompts: List[str] = []


def _extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _client_ip(request: Request) -> str:
    if TRUST_PROXY_HEADERS:
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _is_https_request(request: Request) -> bool:
    if COOKIE_SECURE or request.url.scheme == "https":
        return True
    if TRUST_PROXY_HEADERS or (request.client and request.client.host in ("127.0.0.1", "::1")):
        return request.headers.get("x-forwarded-proto", "").lower() == "https"
    return False


def _authenticate_http_request(request: Request) -> Optional[auth_mod.AuthUser]:
    assert auth_manager is not None
    token = _extract_bearer_token(request.headers.get("authorization"))
    if not token:
        token = request.cookies.get(auth_mod.SESSION_COOKIE_NAME)
    if not token:
        return None
    decoded = auth_manager.decode_access_token(token)
    return decoded[0] if decoded else None


def _require_http_user(request: Request) -> auth_mod.AuthUser:
    user = _authenticate_http_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def _verify_csrf_if_cookie_auth(request: Request) -> None:
    """Enforce double-submit X-CSRF-Token + Origin check on cookie-authenticated mutations."""
    if _extract_bearer_token(request.headers.get("authorization")):
        return
    has_session_cookie = bool(
        request.cookies.get(auth_mod.SESSION_COOKIE_NAME)
        or request.cookies.get(auth_mod.REFRESH_COOKIE_NAME)
    )
    if not has_session_cookie:
        return

    origin = request.headers.get("origin")
    host = request.headers.get("host")
    if origin and not auth_mod.is_same_origin(origin, host):
        raise HTTPException(status_code=403, detail="Cross-origin request rejected")

    csrf_cookie = request.cookies.get(auth_mod.CSRF_COOKIE_NAME, "")
    csrf_header = request.headers.get("x-csrf-token", "")
    if not csrf_cookie or not csrf_header or not hmac.compare_digest(csrf_cookie, csrf_header):
        raise HTTPException(status_code=403, detail="Missing or invalid CSRF token")


def _require_admin_or_metrics_token(
    request: Request, allow_metrics_secret: bool = False
) -> Optional[auth_mod.AuthUser]:
    if allow_metrics_secret and METRICS_BEARER_TOKEN:
        bearer = _extract_bearer_token(request.headers.get("authorization"))
        if bearer and hmac.compare_digest(
            bearer.encode("utf-8"), METRICS_BEARER_TOKEN.encode("utf-8")
        ):
            return None

    user = _authenticate_http_request(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    policy = auth_mod.ROLE_POLICIES.get(user.role)
    if not policy or not policy.can_view_telemetry:
        rbac_denials_metric.labels(resource=request.url.path, role=user.role).inc()
        raise HTTPException(
            status_code=403, detail="Admin role required for observability telemetry"
        )
    return user


def _issue_auth_cookies(
    response: Response,
    request: Request,
    access_token: str,
    refresh_token: str,
) -> str:
    is_https = _is_https_request(request)
    csrf_token = auth_mod.secrets.token_urlsafe(24)
    response.set_cookie(
        key=auth_mod.SESSION_COOKIE_NAME,
        value=access_token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
        max_age=auth_mod.DEFAULT_JWT_TTL_SECONDS,
    )
    response.set_cookie(
        key=auth_mod.REFRESH_COOKIE_NAME,
        value=refresh_token,
        httponly=True,
        samesite="strict",
        secure=is_https,
        path="/api/auth",
        max_age=auth_mod.DEFAULT_REFRESH_TTL_SECONDS,
    )
    response.set_cookie(
        key=auth_mod.CSRF_COOKIE_NAME,
        value=csrf_token,
        httponly=False,
        samesite="lax",
        secure=is_https,
        path="/",
        max_age=auth_mod.DEFAULT_REFRESH_TTL_SECONDS,
    )
    return csrf_token


def _clear_auth_cookies(response: Response) -> None:
    response.delete_cookie(auth_mod.SESSION_COOKIE_NAME, path="/")
    response.delete_cookie(auth_mod.REFRESH_COOKIE_NAME, path="/api/auth")
    response.delete_cookie(auth_mod.CSRF_COOKIE_NAME, path="/")


async def _enforce_auth_ip_limit(request: Request) -> None:
    assert auth_manager is not None
    ip = _client_ip(request)
    allowed, retry = await asyncio.to_thread(
        auth_manager.check_ip_rate_limit, ip, "auth", 15, 60.0
    )
    if not allowed:
        auth_events_metric.labels(event="rate_limit", outcome="denied").inc()
        raise HTTPException(
            status_code=429,
            detail=f"Too many authentication attempts. Retry in {int(retry)}s.",
            headers={"Retry-After": str(int(retry))},
        )


@app.middleware("http")
async def protect_metrics_endpoint(request: Request, call_next):
    path = request.url.path
    if path == "/metrics" or path.startswith("/metrics/"):
        try:
            _require_admin_or_metrics_token(request, allow_metrics_secret=True)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
    return await call_next(request)


app.mount("/metrics", metrics_app)


# ─── Frontend Static Serving Helpers ───
def get_frontend_dir() -> str | None:
    candidates = [
        os.path.join(PROJECT_ROOT, "frontend", "dist"),
        os.path.join(BASE_DIR, "frontend_dist"),
        os.path.join(PROJECT_ROOT, "frontend_dist"),
    ]
    existing = [d for d in candidates if os.path.exists(os.path.join(d, "index.html"))]
    if not existing:
        return None
    return max(existing, key=lambda d: os.path.getmtime(os.path.join(d, "index.html")))


def _safe_asset_response(base_dir: str, rel_path: str) -> FileResponse:
    root = os.path.abspath(base_dir)
    target = os.path.abspath(os.path.join(root, rel_path))
    if os.path.commonpath([root, target]) != root or not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="Asset not found")
    media_type, _ = mimetypes.guess_type(target)
    if target.endswith(".js"):
        media_type = "application/javascript"
    elif target.endswith(".css"):
        media_type = "text/css"
    elif target.endswith(".svg"):
        media_type = "image/svg+xml"
    return FileResponse(target, media_type=media_type)


def _find_public_asset(filename: str) -> Optional[FileResponse]:
    candidates = [
        get_frontend_dir(),
        os.path.join(PROJECT_ROOT, "frontend", "public"),
        os.path.join(BASE_DIR, "frontend_dist"),
        os.path.join(PROJECT_ROOT, "frontend_dist"),
    ]
    for d in candidates:
        if d and os.path.isfile(os.path.join(d, filename)):
            return _safe_asset_response(d, filename)
    return None


@app.get("/", response_class=HTMLResponse)
async def get_index(request: Request):
    accept = request.headers.get("accept", "").lower()
    host_header = request.headers.get("host", "")
    parsed_host = urlparse(f"//{host_header}") if host_header else None
    if (
        "text/html" in accept
        and request.url.scheme == "http"
        and parsed_host is not None
        and parsed_host.hostname == "0.0.0.0"
    ):
        port_suffix = f":{parsed_host.port}" if parsed_host.port else ""
        query_suffix = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"http://localhost{port_suffix}/{query_suffix}", status_code=307)
    frontend_dir = get_frontend_dir()
    if frontend_dir:
        return FileResponse(os.path.join(frontend_dir, "index.html"), media_type="text/html")
    return HTMLResponse("<h1>Frontend not built. Run: cd frontend && npm run build</h1>", status_code=503)


@app.get("/assets/{file_path:path}")
async def get_asset(file_path: str):
    frontend_dir = get_frontend_dir()
    if not frontend_dir:
        raise HTTPException(status_code=404, detail="Frontend assets not built")
    return _safe_asset_response(os.path.join(frontend_dir, "assets"), file_path)


@app.get("/pcm-capture-worklet.js")
async def get_worklet_js():
    resp = _find_public_asset("pcm-capture-worklet.js")
    if resp:
        return resp
    raise HTTPException(status_code=404, detail="AudioWorklet script not found")


@app.get("/favicon.svg")
async def get_favicon():
    resp = _find_public_asset("favicon.svg")
    if resp:
        return resp
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/icons.svg")
async def get_icons():
    resp = _find_public_asset("icons.svg")
    if resp:
        return resp
    raise HTTPException(status_code=404, detail="Not found")


@app.get("/i.png")
async def get_hero_illustration():
    resp = _find_public_asset("i.png")
    if resp:
        return resp
    raise HTTPException(status_code=404, detail="Not found")


# ─── AuthN & Refresh Endpoints ───
@app.post("/api/auth/register")
async def register(payload: RegisterPayload, request: Request):
    assert auth_manager is not None
    await _enforce_auth_ip_limit(request)
    try:
        async with _auth_cpu_semaphore:
            user = await asyncio.to_thread(
                auth_manager.register_user, payload.name, payload.email, payload.password
            )
    except ValueError as exc:
        auth_events_metric.labels(event="register", outcome="invalid").inc()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    access_token = auth_manager.create_access_token(user)
    refresh_token = await asyncio.to_thread(auth_manager.issue_refresh_token, user.id)
    auth_events_metric.labels(event="register", outcome="ok").inc()
    resp = JSONResponse(
        {
            "user": user.to_public_dict(),
            "access_token": access_token,
            "refresh_token": refresh_token,
        }
    )
    _issue_auth_cookies(resp, request, access_token, refresh_token)
    return resp


@app.post("/api/auth/login")
async def login(payload: LoginPayload, request: Request):
    assert auth_manager is not None
    await _enforce_auth_ip_limit(request)
    async with _auth_cpu_semaphore:
        user = await asyncio.to_thread(
            auth_manager.authenticate_user, payload.email, payload.password
        )
    if not user:
        auth_events_metric.labels(event="login", outcome="denied").inc()
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    access_token = auth_manager.create_access_token(user)
    refresh_token = await asyncio.to_thread(auth_manager.issue_refresh_token, user.id)
    auth_events_metric.labels(event="login", outcome="ok").inc()
    resp = JSONResponse(
        {
            "user": user.to_public_dict(),
            "access_token": access_token,
            "refresh_token": refresh_token,
        }
    )
    _issue_auth_cookies(resp, request, access_token, refresh_token)
    return resp


@app.post("/api/auth/refresh")
async def refresh_session(request: Request, payload: Optional[RefreshPayload] = None):
    assert auth_manager is not None
    raw_refresh = (
        (payload.refresh_token if payload else None)
        or request.cookies.get(auth_mod.REFRESH_COOKIE_NAME)
        or ""
    )
    if payload is None or not payload.refresh_token:
        _verify_csrf_if_cookie_auth(request)

    rotated = await asyncio.to_thread(auth_manager.rotate_refresh_token, raw_refresh)
    if not rotated:
        auth_events_metric.labels(event="refresh", outcome="denied").inc()
        resp = JSONResponse({"detail": "Invalid or expired refresh token."}, status_code=401)
        _clear_auth_cookies(resp)
        return resp

    live_user, new_refresh = rotated
    access_token = auth_manager.create_access_token(live_user)
    auth_events_metric.labels(event="refresh", outcome="ok").inc()
    resp = JSONResponse(
        {
            "user": live_user.to_public_dict(),
            "access_token": access_token,
            "refresh_token": new_refresh,
        }
    )
    _issue_auth_cookies(resp, request, access_token, new_refresh)
    return resp


@app.post("/api/auth/logout")
async def logout(request: Request):
    assert auth_manager is not None
    _verify_csrf_if_cookie_auth(request)
    bearer = _extract_bearer_token(request.headers.get("authorization"))
    cookie_tok = request.cookies.get(auth_mod.SESSION_COOKIE_NAME)
    refresh_tok = request.cookies.get(auth_mod.REFRESH_COOKIE_NAME)
    if bearer:
        await asyncio.to_thread(auth_manager.revoke_token, bearer)
    if cookie_tok:
        await asyncio.to_thread(auth_manager.revoke_token, cookie_tok)
    if refresh_tok:
        await asyncio.to_thread(auth_manager.revoke_refresh_token, refresh_tok)
    auth_events_metric.labels(event="logout", outcome="ok").inc()
    resp = JSONResponse({"ok": True})
    _clear_auth_cookies(resp)
    return resp


@app.get("/api/auth/me")
async def get_me(request: Request):
    user = _require_http_user(request)
    return {"user": user.to_public_dict()}


@app.post("/api/auth/ws-ticket")
async def create_ws_ticket(request: Request):
    assert auth_manager is not None
    _verify_csrf_if_cookie_auth(request)
    user = _require_http_user(request)
    ticket = await asyncio.to_thread(auth_manager.issue_ws_ticket, user)
    auth_events_metric.labels(event="ws_ticket", outcome="ok").inc()
    return {"ticket": ticket, "expires_in_seconds": int(auth_mod.WS_TICKET_TTL_SECONDS)}


# ─── Resumable Conversations API ───
@app.get("/api/conversations")
async def list_conversations(request: Request):
    assert auth_manager is not None
    user = _require_http_user(request)
    convs = await asyncio.to_thread(auth_manager.list_conversations, user.id)
    return {"conversations": convs}


@app.get("/api/conversations/{conversation_id}")
async def get_conversation(conversation_id: str, request: Request):
    assert auth_manager is not None
    user = _require_http_user(request)
    detail = await asyncio.to_thread(
        auth_manager.get_conversation_detail, user.id, conversation_id
    )
    if not detail:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return detail


@app.delete("/api/conversations/{conversation_id}")
async def delete_conversation(conversation_id: str, request: Request):
    assert auth_manager is not None
    _verify_csrf_if_cookie_auth(request)
    user = _require_http_user(request)
    deleted = await asyncio.to_thread(
        auth_manager.delete_conversation, user.id, conversation_id
    )
    if not deleted:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"deleted": True}


# ─── Custom Study Coaches API ───
@app.get("/api/coaches")
async def list_coaches(request: Request):
    assert auth_manager is not None
    user = _require_http_user(request)
    coaches = await asyncio.to_thread(auth_manager.list_coaches, user.id)
    return {"coaches": coaches}


@app.post("/api/coaches")
async def create_coach(payload: CoachPayload, request: Request):
    assert auth_manager is not None
    _verify_csrf_if_cookie_auth(request)
    user = _require_http_user(request)
    try:
        coach = await asyncio.to_thread(
            auth_manager.create_coach,
            user.id,
            payload.name,
            payload.system_prompt,
            payload.voice,
            payload.speech_speed,
            payload.starter_prompts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"coach": coach}


@app.put("/api/coaches/{coach_id}")
async def update_coach(coach_id: str, payload: CoachPayload, request: Request):
    assert auth_manager is not None
    _verify_csrf_if_cookie_auth(request)
    user = _require_http_user(request)
    try:
        coach = await asyncio.to_thread(
            auth_manager.update_coach,
            user.id,
            coach_id,
            payload.name,
            payload.system_prompt,
            payload.voice,
            payload.speech_speed,
            payload.starter_prompts,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not coach:
        raise HTTPException(status_code=404, detail="Coach not found")
    return {"coach": coach}


@app.delete("/api/coaches/{coach_id}")
async def delete_coach(coach_id: str, request: Request):
    assert auth_manager is not None
    _verify_csrf_if_cookie_auth(request)
    user = _require_http_user(request)
    deleted = await asyncio.to_thread(auth_manager.delete_coach, user.id, coach_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Coach not found")
    return {"deleted": True}


# ─── Health & Admin Telemetry Endpoints ───
@app.get("/api/health")
async def get_health():
    assert auth_manager is not None
    stt_ping, tts_ping, llm_health = await asyncio.gather(
        stt_multiplexer.ping_all(timeout_ms=800) if stt_multiplexer else asyncio.sleep(0, result={"healthy": False, "endpoints": []}),
        tts_multiplexer.ping_all(timeout_ms=800) if tts_multiplexer else asyncio.sleep(0, result={"healthy": False, "endpoints": []}),
        llm_client.check_health() if llm_client else asyncio.sleep(0, result={"provider": "cloud", "mode": "missing", "model": GROQ_MODEL, "configured": False, "model_available": False, "endpoint": "groq"}),
    )
    return {
        "gateway": "ok",
        "vad_loaded": vad_singleton is not None,
        "vad_engine": "silero-onnx-shared",
        "vad_state_bytes_per_conn": 1280,
        "llm_provider": llm_health["provider"],
        "llm_mode": llm_health["mode"],
        "llm_model": llm_health["model"],
        "llm_configured": llm_health["configured"],
        "llm_model_available": llm_health["model_available"],
        "llm_endpoint": llm_health["endpoint"],
        "groq_configured": llm_health["configured"],
        "groq_mode": llm_health["mode"],
        "groq_model": llm_health["model"],
        "stt_worker": bool(stt_ping["healthy"]),
        "tts_worker": bool(tts_ping["healthy"]),
        "stt_endpoints": len(stt_ping["endpoints"]),
        "tts_endpoints": len(tts_ping["endpoints"]),
        "tts_engine": "kokoro-82m-onnx-local",
        "zmq_security": "CURVE+ZAP",
        "zmq_pattern": "DEALER->ROUTER (Least-Inflight)",
        "auth_mode": "JWT+Refresh+WS-Ticket+RBAC",
        "coordination_backend": auth_manager.coordination_mode,
        "supported_codecs": sorted(SUPPORTED_CODECS),
        "active_sessions": auth_manager.total_active_sessions(),
        "frontend_built": get_frontend_dir() is not None,
    }


@app.get("/api/admin/overview")
async def get_admin_overview(request: Request):
    assert auth_manager is not None
    _require_admin_or_metrics_token(request, allow_metrics_secret=False)
    stt_ping, tts_ping = await asyncio.gather(
        stt_multiplexer.ping_all(timeout_ms=800) if stt_multiplexer else asyncio.sleep(0, result={"healthy": False, "endpoints": []}),
        tts_multiplexer.ping_all(timeout_ms=800) if tts_multiplexer else asyncio.sleep(0, result={"healthy": False, "endpoints": []}),
    )
    return {
        "active_ws_sessions": auth_manager.total_active_sessions(),
        "registered_users": auth_manager.count_users(),
        "coordination_backend": auth_manager.coordination_mode,
        "workers": {"stt": stt_ping, "tts": tts_ping},
        "role_policies": {
            role: {
                "allowed_models": sorted(policy.allowed_models),
                "max_sessions": policy.max_sessions,
                "turns_per_minute": policy.turns_per_minute,
                "can_view_telemetry": policy.can_view_telemetry,
            }
            for role, policy in auth_mod.ROLE_POLICIES.items()
        },
    }


@app.get("/dashboard", response_class=HTMLResponse)
async def get_dashboard(request: Request):
    try:
        _require_admin_or_metrics_token(request, allow_metrics_secret=False)
    except HTTPException as exc:
        accept = request.headers.get("accept", "")
        if "text/html" in accept:
            return HTMLResponse(
                content=(
                    f"<!doctype html><html data-theme='forest'><body style='font-family:Inter,system-ui,sans-serif;"
                    f"background:#171212;color:#d6d3d3;display:grid;place-items:center;min-height:100vh;margin:0'>"
                    f"<div style='max-width:420px;padding:28px;border:1px solid #262020;border-radius:1rem;background:#140f0f'>"
                    f"<h1 style='margin:0 0 8px;font-size:1.15rem'>Admin Access Required ({exc.status_code})</h1>"
                    f"<p style='color:rgba(214,211,211,0.65);font-size:0.9rem;line-height:1.5;margin:0 0 16px'>{exc.detail}. "
                    f"Sign in with an Admin account to view telemetry.</p>"
                    f"<a href='/' style='display:inline-flex;align-items:center;padding:8px 16px;border-radius:1.9rem;"
                    f"background:#1eb854;color:#05140a;font-weight:600;font-size:0.85rem;text-decoration:none'>← Back to StudyCoach</a>"
                    f"</div></body></html>"
                ),
                status_code=exc.status_code,
            )
        raise

    dashboard_path = next(
        (
            p
            for p in (
                os.path.join(BASE_DIR, "dashboard.html"),
                os.path.join(PROJECT_ROOT, "dashboard.html"),
            )
            if os.path.exists(p)
        ),
        os.path.join(BASE_DIR, "dashboard.html"),
    )
    with open(dashboard_path, "r", encoding="utf-8") as f:
        return f.read()


# ─── WebSocket Handshake Auth & Hardened Real-Time Pipeline ───
def _authenticate_websocket(websocket: WebSocket) -> Optional[auth_mod.AuthUser]:
    assert auth_manager is not None

    ticket = websocket.query_params.get("ticket", "").strip()
    if ticket:
        user = auth_manager.consume_ws_ticket(ticket)
        if user:
            auth_events_metric.labels(event="ws_ticket_auth", outcome="ok").inc()
            return user
        auth_events_metric.labels(event="ws_ticket_auth", outcome="denied").inc()
        return None

    bearer = _extract_bearer_token(websocket.headers.get("authorization"))
    if bearer:
        decoded = auth_manager.decode_access_token(bearer)
        if decoded:
            auth_events_metric.labels(event="ws_bearer_auth", outcome="ok").inc()
            return decoded[0]
        auth_events_metric.labels(event="ws_bearer_auth", outcome="denied").inc()
        return None

    cookie_tok = websocket.cookies.get(auth_mod.SESSION_COOKIE_NAME)
    if cookie_tok:
        if not auth_mod.is_same_origin(
            websocket.headers.get("origin"),
            websocket.headers.get("host"),
        ):
            auth_events_metric.labels(event="ws_cswsh_origin", outcome="denied").inc()
            return None
        decoded = auth_manager.decode_access_token(cookie_tok)
        if decoded:
            auth_events_metric.labels(event="ws_cookie_auth", outcome="ok").inc()
            return decoded[0]

    auth_events_metric.labels(event="ws_unauth", outcome="denied").inc()
    return None


async def _stream_llm_tokens(system_prompt: str, messages: List[Dict[str, str]]):
    assert llm_client is not None
    async for token in llm_client.stream_tokens(system_prompt, messages):
        yield token


@app.websocket("/ws/audio")
async def websocket_endpoint(websocket: WebSocket):
    assert auth_manager is not None
    assert vad_singleton is not None
    assert stt_multiplexer is not None
    assert tts_multiplexer is not None

    user = _authenticate_websocket(websocket)
    await websocket.accept()

    if not user:
        await websocket.send_text(
            json.dumps(
                {
                    "type": "error",
                    "code": "AUTH_REQUIRED",
                    "message": "Authentication required. Sign in to obtain a WebSocket session ticket.",
                }
            )
        )
        await websocket.close(code=1008, reason="Authentication required")
        return

    acquired, lease_id, current_sessions, limit_sessions = await asyncio.to_thread(
        auth_manager.acquire_session_lease, user
    )
    if not acquired:
        rbac_denials_metric.labels(resource="/ws/audio:session_limit", role=user.role).inc()
        await websocket.send_text(
            json.dumps(
                {
                    "type": "error",
                    "code": "SESSION_LIMIT",
                    "message": f"Concurrent session limit reached ({current_sessions}/{limit_sessions}) for role '{user.role}'.",
                }
            )
        )
        await websocket.close(code=1008, reason="Session quota exceeded")
        return

    active_ws_sessions_metric.set(auth_manager.total_active_sessions())
    print(f"Authenticated WS connected: {user.email} ({user.role}, lease={lease_id[:8]})")

    async def renew_lease_loop() -> None:
        while True:
            await asyncio.sleep(45.0)
            await asyncio.to_thread(auth_manager.renew_session_lease, user.id, lease_id)

    lease_task = asyncio.create_task(renew_lease_loop())

    try:
        try:
            config_raw = await asyncio.wait_for(websocket.receive_text(), timeout=15.0)
            config = json.loads(config_raw)
        except WebSocketDisconnect:
            return
        except Exception:
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "error",
                        "code": "INVALID_CONFIG",
                        "message": "Initial WebSocket frame must be valid JSON configuration.",
                    }
                )
            )
            await websocket.close(code=1003, reason="Invalid JSON config")
            return

        stt_model = str(config.get("stt_model", "small.en"))
        coach_mode = str(config.get("coach_mode", "socratic"))
        coach_id = str(config.get("coach_id") or "").strip()
        custom_system_prompt = str(config.get("system_prompt") or "").strip()
        custom_coach_name = str(config.get("coach_name") or "").strip()

        audio_codec = str(config.get("audio_codec", "pcm16")).lower()
        if audio_codec not in SUPPORTED_CODECS:
            audio_codec = "pcm16"

        coach_doc = (
            await asyncio.to_thread(auth_manager.get_coach, user.id, coach_id)
            if coach_id
            else None
        )
        if coach_doc:
            base_prompt = coach_doc["system_prompt"]
            coach_label = coach_doc["name"]
            tts_voice = str(config.get("tts_voice") or coach_doc["voice"] or "af_heart")
            raw_speed = config.get("speech_speed", coach_doc["speech_speed"])
        elif custom_system_prompt:
            base_prompt = custom_system_prompt[:4000]
            coach_label = (
                custom_coach_name[:80]
                if custom_coach_name
                else str(coach_mode or "Custom Coach")[:80]
            )
            tts_voice = str(config.get("tts_voice", "af_heart"))
            raw_speed = config.get("speech_speed", 1.0)
        else:
            if coach_mode not in COACH_PROMPTS:
                coach_mode = "socratic"
            base_prompt = COACH_PROMPTS[coach_mode]
            coach_label = custom_coach_name[:80] if custom_coach_name else coach_mode
            tts_voice = str(config.get("tts_voice", "af_heart"))
            raw_speed = config.get("speech_speed", 1.0)

        try:
            speech_speed = max(0.75, min(1.4, float(raw_speed)))
        except (TypeError, ValueError):
            speech_speed = 1.0

        if not auth_manager.is_model_allowed(user.role, stt_model):
            rbac_denials_metric.labels(resource=f"stt_model:{stt_model}", role=user.role).inc()
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "error",
                        "code": "RBAC_FORBIDDEN",
                        "message": f"Role '{user.role}' is not authorized to use STT model '{stt_model}'.",
                    }
                )
            )
            await websocket.close(code=1008, reason="Model forbidden for role")
            return

        requested_conv_id = config.get("conversation_id")
        conv_id = await asyncio.to_thread(
            auth_manager.ensure_conversation, user.id, requested_conv_id, coach_label
        )
        rolling_summary, persisted_history = await asyncio.to_thread(
            auth_manager.get_conversation_context, user.id, conv_id, 12
        )

        vad_state = vad_engine.SileroVadConnectionState()
        voice_spec = f"{tts_voice}|{speech_speed:.2f}"
        history: List[Dict[str, str]] = [
            {"role": m["role"], "content": m["content"]} for m in persisted_history
        ]
        summary_state = rolling_summary

        # Bounded per-connection queues
        audio_in_queue: asyncio.Queue[Optional[bytes]] = asyncio.Queue(maxsize=64)
        turn_queue: asyncio.Queue[Optional[Dict[str, Any]]] = asyncio.Queue(maxsize=4)
        ws_out_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=256)

        async def queue_ws_out(kind: str, data: Any) -> None:
            if ws_out_queue.full():
                backpressure_events_metric.labels(stage="ws_out_drop").inc()
                with contextlib.suppress(asyncio.QueueEmpty):
                    ws_out_queue.get_nowait()
            await ws_out_queue.put((kind, data))

        async def emit_text(payload: Dict[str, Any]) -> None:
            await queue_ws_out("text", json.dumps(payload))

        await emit_text(
            {
                "type": "session_ready",
                "user": user.to_public_dict(),
                "conversation_id": conv_id,
                "coach_name": coach_label,
                "history": persisted_history,
                "rolling_summary": summary_state,
                "config": {
                    "tts_voice": tts_voice,
                    "stt_model": stt_model,
                    "coach_mode": coach_label,
                    "coach_name": coach_label,
                    "speech_speed": speech_speed,
                    "audio_codec": audio_codec,
                },
                "vad_state_bytes": vad_state.state_bytes,
            }
        )

        turn_seq = 0
        cancelled_up_to = 0
        active_turn_task: Optional[asyncio.Task[None]] = None

        async def run_turn(turn: Dict[str, Any]) -> None:
            nonlocal summary_state
            turn_id: int = turn["turn_id"]
            trace_id: str = turn["trace_id"]
            turn_t0 = time.perf_counter()
            vad_ms: Optional[float] = turn.get("vad_ms")
            stt_ms: Optional[float] = None
            stt_queue_ms: Optional[float] = None
            stt_infer_ms: Optional[float] = None
            llm_ttft_ms: Optional[float] = None
            tts_first_ms: Optional[float] = None
            tts_queue_ms = 0.0
            tts_infer_ms = 0.0
            tts_total_ms = 0.0
            ttfa_ms: Optional[float] = None
            clauses_count = 0

            user_text: str = turn.get("text", "")

            try:
                if "audio_bytes" in turn:
                    stt_t0 = time.perf_counter()
                    weight = STT_MODEL_WEIGHTS.get(stt_model, 1.0)
                    try:
                        reply_frames, worker_stats = await stt_multiplexer.request(
                            [stt_model.encode("utf-8"), turn["audio_bytes"]],
                            timeout_ms=ZMQ_TIMEOUT_MS,
                            trace_id=trace_id,
                            weight=weight,
                        )
                        stt_sec = time.perf_counter() - stt_t0
                        stt_processing_metric.observe(stt_sec)
                        stt_ms = stt_sec * 1000.0
                        stt_queue_ms = float(worker_stats.get("queue_ms", 0.0))
                        stt_infer_ms = float(worker_stats.get("infer_ms", 0.0))
                        stt_queue_wait_metric.observe(stt_queue_ms / 1000.0)
                        stt_inference_metric.observe(stt_infer_ms / 1000.0)
                        user_text = (
                            reply_frames[0].decode("utf-8", errors="replace").strip()
                            if reply_frames
                            else ""
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        print(f"[trace={trace_id}] STT Worker Error: {exc}")
                        await emit_text(
                            {
                                "type": "error",
                                "message": "Speech recognition worker busy, unreachable, or timed out.",
                            }
                        )
                        await emit_text({"type": "ai_done", "turn_id": turn_id})
                        await emit_text({"type": "tts_done", "turn_id": turn_id})
                        return

                    if not user_text:
                        await emit_text({"type": "ai_done", "turn_id": turn_id})
                        await emit_text({"type": "tts_done", "turn_id": turn_id})
                        return

                    if turn_id <= cancelled_up_to:
                        return
                    await emit_text(
                        {"type": "user", "text": user_text, "turn_id": turn_id, "trace_id": trace_id}
                    )

                history.append({"role": "user", "content": user_text})
                if len(history) > 12:
                    del history[: len(history) - 12]

                tts_clause_queue: asyncio.Queue[Optional[str]] = asyncio.Queue(maxsize=16)

                async def synthesize_clauses() -> None:
                    nonlocal tts_first_ms, tts_queue_ms, tts_infer_ms, tts_total_ms, ttfa_ms, clauses_count
                    while True:
                        clause = await tts_clause_queue.get()
                        if clause is None:
                            break
                        if turn_id <= cancelled_up_to:
                            continue

                        t_tts0 = time.perf_counter()
                        try:
                            tts_reply, tts_stats = await tts_multiplexer.request(
                                [voice_spec.encode("utf-8"), clause.encode("utf-8")],
                                timeout_ms=ZMQ_TIMEOUT_MS,
                                trace_id=trace_id,
                                weight=1.0,
                            )
                            tts_sec = time.perf_counter() - t_tts0
                            tts_processing_metric.observe(tts_sec)
                            tts_ms = tts_sec * 1000.0
                            tts_total_ms += tts_ms
                            q_ms = float(tts_stats.get("queue_ms", 0.0))
                            inf_ms = float(tts_stats.get("infer_ms", 0.0))
                            tts_queue_ms += q_ms
                            tts_infer_ms += inf_ms
                            tts_queue_wait_metric.observe(q_ms / 1000.0)
                            tts_inference_metric.observe(inf_ms / 1000.0)
                            if tts_first_ms is None:
                                tts_first_ms = tts_ms
                            clauses_count += 1

                            pcm_bytes = tts_reply[0] if tts_reply else b""
                            if pcm_bytes and turn_id > cancelled_up_to:
                                wire_bytes = (
                                    codec_mod.pcm16_to_mulaw(pcm_bytes)
                                    if audio_codec == "mulaw8"
                                    else pcm_bytes
                                )
                                if ttfa_ms is None:
                                    ttfa_sec = time.perf_counter() - turn_t0
                                    ttfa_ms = ttfa_sec * 1000.0
                                    e2e_ttfa_metric.observe(ttfa_sec)
                                chunk_size = 2048 if audio_codec == "mulaw8" else 4096
                                for idx in range(0, len(wire_bytes), chunk_size):
                                    if turn_id <= cancelled_up_to:
                                        break
                                    await queue_ws_out(
                                        "binary", wire_bytes[idx : idx + chunk_size]
                                    )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            print(f"[trace={trace_id}] TTS Worker Error: {exc}")
                            await emit_text(
                                {
                                    "type": "error",
                                    "message": "Local Kokoro TTS worker busy, unreachable, or timed out.",
                                }
                            )

                tts_subtask = asyncio.create_task(synthesize_clauses())
                chunker = ClauseChunker()
                full_response = ""
                llm_t0 = time.perf_counter()
                first_token = False

                effective_prompt = (
                    f"{base_prompt}\n\nEarlier conversation summary:\n{summary_state}"
                    if summary_state
                    else base_prompt
                )

                try:
                    async for token in _stream_llm_tokens(effective_prompt, history):
                        if turn_id <= cancelled_up_to:
                            break
                        if not first_token:
                            ttft_sec = time.perf_counter() - llm_t0
                            llm_ttft_metric.observe(ttft_sec)
                            llm_ttft_ms = ttft_sec * 1000.0
                            first_token = True

                        full_response += token
                        await emit_text({"type": "ai_delta", "text": token, "turn_id": turn_id})

                        for clause in chunker.push(token):
                            if turn_id <= cancelled_up_to:
                                break
                            await tts_clause_queue.put(clause)

                    if turn_id > cancelled_up_to:
                        for clause in chunker.flush():
                            await tts_clause_queue.put(clause)

                    await tts_clause_queue.put(None)
                    await tts_subtask
                except asyncio.CancelledError:
                    tts_subtask.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await tts_subtask
                    raise

                if full_response and turn_id > cancelled_up_to:
                    history.append({"role": "assistant", "content": full_response})
                    if len(history) > 12:
                        del history[: len(history) - 12]

                if turn_id > cancelled_up_to:
                    metrics_payload = {
                        "type": "turn_metrics",
                        "turn_id": turn_id,
                        "trace_id": trace_id,
                        "vad_ms": round(vad_ms, 2) if vad_ms is not None else None,
                        "stt_ms": round(stt_ms, 1) if stt_ms is not None else None,
                        "stt_queue_ms": round(stt_queue_ms, 1) if stt_queue_ms is not None else None,
                        "stt_infer_ms": round(stt_infer_ms, 1) if stt_infer_ms is not None else None,
                        "llm_ttft_ms": round(llm_ttft_ms, 1) if llm_ttft_ms is not None else None,
                        "tts_first_ms": round(tts_first_ms, 1) if tts_first_ms is not None else None,
                        "tts_queue_ms": round(tts_queue_ms, 1),
                        "tts_infer_ms": round(tts_infer_ms, 1),
                        "tts_total_ms": round(tts_total_ms, 1),
                        "ttfa_ms": round(ttfa_ms, 1) if ttfa_ms is not None else None,
                        "clauses": clauses_count,
                    }
                    await asyncio.to_thread(
                        auth_manager.append_conversation_turn,
                        user.id,
                        conv_id,
                        user_text,
                        full_response,
                        metrics_payload,
                    )
                    summary_state, _ = await asyncio.to_thread(
                        auth_manager.get_conversation_context, user.id, conv_id, 12
                    )
                    await emit_text({"type": "ai_done", "turn_id": turn_id})
                    await emit_text({"type": "tts_done", "turn_id": turn_id})
                    await emit_text(metrics_payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"[trace={trace_id}] Turn Execution Error: {exc}")
                if history and history[-1].get("role") == "user":
                    history.pop()
                await emit_text({"type": "error", "message": f"Pipeline error: {exc}"})
                await emit_text({"type": "ai_done", "turn_id": turn_id})
                await emit_text({"type": "tts_done", "turn_id": turn_id})

        async def interrupt_active_turn() -> None:
            nonlocal cancelled_up_to, active_turn_task
            cancelled_up_to = turn_seq
            barge_in_metric.inc()
            if active_turn_task and not active_turn_task.done():
                active_turn_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await active_turn_task
            retained: list[tuple[str, Any]] = []
            while not ws_out_queue.empty():
                item = ws_out_queue.get_nowait()
                if item[0] == "text":
                    retained.append(item)
            for item in retained:
                await ws_out_queue.put(item)
            await emit_text({"type": "interrupted", "turn_id": cancelled_up_to})
            await emit_text({"type": "ai_done", "turn_id": cancelled_up_to})
            await emit_text({"type": "tts_done", "turn_id": cancelled_up_to})

        async def vad_processor_task() -> None:
            nonlocal turn_seq
            frame_vad_times: list[float] = []
            try:
                while True:
                    raw_chunk = await audio_in_queue.get()
                    if raw_chunk is None:
                        await turn_queue.put(None)
                        break

                    pcm_chunk = (
                        codec_mod.mulaw_to_pcm16(raw_chunk)
                        if audio_codec == "mulaw8"
                        else raw_chunk
                    )
                    vad_state.pcm_buffer.extend(pcm_chunk)
                    while len(vad_state.pcm_buffer) >= vad_engine.BYTES_PER_VAD_FRAME:
                        frame = bytes(vad_state.pcm_buffer[: vad_engine.BYTES_PER_VAD_FRAME])
                        del vad_state.pcm_buffer[: vad_engine.BYTES_PER_VAD_FRAME]

                        t0 = time.perf_counter()
                        _, utterance = await asyncio.to_thread(
                            vad_state.process_frame, frame, vad_singleton
                        )
                        dt = time.perf_counter() - t0
                        vad_processing_metric.observe(dt)
                        frame_vad_times.append(dt * 1000.0)
                        if len(frame_vad_times) > 64:
                            frame_vad_times.pop(0)

                        if utterance is not None:
                            allowed, retry_sec = await asyncio.to_thread(
                                auth_manager.check_turn_rate_limit, user
                            )
                            if not allowed:
                                rbac_denials_metric.labels(
                                    resource="turn_rate_limit", role=user.role
                                ).inc()
                                await emit_text(
                                    {
                                        "type": "error",
                                        "code": "RATE_LIMITED",
                                        "message": f"Turn quota reached for '{user.role}'. Wait {retry_sec:.0f}s.",
                                    }
                                )
                                continue

                            avg_vad_ms = (
                                sum(frame_vad_times) / len(frame_vad_times)
                                if frame_vad_times
                                else 0.0
                            )
                            turn_seq += 1
                            trace_id = f"tr_{uuid.uuid4().hex[:10]}"
                            await emit_text(
                                {
                                    "type": "vad_triggered",
                                    "turn_id": turn_seq,
                                    "trace_id": trace_id,
                                    "vad_avg_ms": round(avg_vad_ms, 2),
                                }
                            )
                            if turn_queue.full():
                                backpressure_events_metric.labels(stage="turn_queue_drop").inc()
                                with contextlib.suppress(asyncio.QueueEmpty):
                                    turn_queue.get_nowait()
                            await turn_queue.put(
                                {
                                    "turn_id": turn_seq,
                                    "trace_id": trace_id,
                                    "audio_bytes": utterance,
                                    "vad_ms": avg_vad_ms,
                                }
                            )
            except asyncio.CancelledError:
                raise

        async def turn_dispatcher_task() -> None:
            nonlocal active_turn_task
            try:
                while True:
                    turn = await turn_queue.get()
                    if turn is None:
                        break
                    if turn["turn_id"] <= cancelled_up_to:
                        continue
                    active_turn_task = asyncio.create_task(run_turn(turn))
                    try:
                        await active_turn_task
                    except asyncio.CancelledError:
                        pass
                    finally:
                        active_turn_task = None
            except asyncio.CancelledError:
                if active_turn_task and not active_turn_task.done():
                    active_turn_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await active_turn_task
                raise

        async def receiver() -> None:
            nonlocal turn_seq
            try:
                while True:
                    message = await websocket.receive()
                    if message.get("type") == "websocket.disconnect":
                        await audio_in_queue.put(None)
                        break
                    raw_bytes = message.get("bytes")
                    if raw_bytes is not None:
                        if len(raw_bytes) > MAX_WS_BINARY_BYTES:
                            backpressure_events_metric.labels(stage="ws_oversized_frame").inc()
                            await websocket.send_text(
                                json.dumps(
                                    {
                                        "type": "error",
                                        "code": "FRAME_TOO_LARGE",
                                        "message": f"Binary audio frame exceeds {MAX_WS_BINARY_BYTES} byte cap.",
                                    }
                                )
                            )
                            await websocket.close(code=1009, reason="Audio frame too large")
                            break
                        if audio_in_queue.full():
                            backpressure_events_metric.labels(stage="audio_in_drop").inc()
                            with contextlib.suppress(asyncio.QueueEmpty):
                                audio_in_queue.get_nowait()
                        await audio_in_queue.put(raw_bytes)
                    elif message.get("text") is not None:
                        raw_txt = message["text"]
                        if len(raw_txt) > MAX_WS_TEXT_BYTES:
                            continue
                        try:
                            payload = json.loads(raw_txt)
                        except json.JSONDecodeError:
                            continue

                        msg_type = payload.get("type")
                        if msg_type == "interrupt":
                            await interrupt_active_turn()
                        elif msg_type == "user_text":
                            user_text = (payload.get("text") or "").strip()
                            if not user_text:
                                continue
                            allowed, retry_sec = await asyncio.to_thread(
                                auth_manager.check_turn_rate_limit, user
                            )
                            if not allowed:
                                rbac_denials_metric.labels(
                                    resource="turn_rate_limit", role=user.role
                                ).inc()
                                await emit_text(
                                    {
                                        "type": "error",
                                        "code": "RATE_LIMITED",
                                        "message": f"Turn quota reached for '{user.role}'. Wait {retry_sec:.0f}s.",
                                    }
                                )
                                continue
                            turn_seq += 1
                            trace_id = f"tr_{uuid.uuid4().hex[:10]}"
                            await emit_text(
                                {
                                    "type": "user",
                                    "text": user_text,
                                    "turn_id": turn_seq,
                                    "trace_id": trace_id,
                                }
                            )
                            await turn_queue.put(
                                {
                                    "turn_id": turn_seq,
                                    "trace_id": trace_id,
                                    "text": user_text,
                                    "vad_ms": None,
                                }
                            )
            except WebSocketDisconnect:
                with contextlib.suppress(asyncio.QueueFull):
                    audio_in_queue.put_nowait(None)

        async def sender() -> None:
            try:
                while True:
                    msg_type, data = await ws_out_queue.get()
                    if msg_type == "binary":
                        await asyncio.wait_for(
                            websocket.send_bytes(data), timeout=WS_SEND_TIMEOUT_SEC
                        )
                    else:
                        await asyncio.wait_for(
                            websocket.send_text(data), timeout=WS_SEND_TIMEOUT_SEC
                        )
            except asyncio.TimeoutError:
                backpressure_events_metric.labels(stage="ws_slow_consumer").inc()
                print(f"Closing slow consumer WebSocket for {user.email}")
            except Exception as exc:
                print(f"Sender error: {exc}")

        tasks = [
            asyncio.create_task(vad_processor_task()),
            asyncio.create_task(turn_dispatcher_task()),
            asyncio.create_task(receiver()),
            asyncio.create_task(sender()),
        ]

        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        with contextlib.suppress(Exception):
            await websocket.close()
    finally:
        lease_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await lease_task
        await asyncio.to_thread(auth_manager.release_session_lease, user.id, lease_id)
        active_ws_sessions_metric.set(auth_manager.total_active_sessions())
        print(f"Cleaned up WebSocket session for {user.email}.")
