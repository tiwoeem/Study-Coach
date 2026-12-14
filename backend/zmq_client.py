"""Multi-endpoint CurveZMQ DEALER multiplexer with Least-Inflight routing,
deadlines, explicit CANCEL frames, and application-layer PING/PONG heartbeats.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import zmq
import zmq.asyncio

try:
    from backend import zmq_security
except ImportError:
    import zmq_security


class _WorkerChannel:
    """Single persistent CurveZMQ DEALER connection to one worker ROUTER endpoint."""

    def __init__(self, context: zmq.asyncio.Context, addr: str, name: str) -> None:
        self.addr = addr
        self.name = name
        self.socket: zmq.asyncio.Socket = context.socket(zmq.DEALER)
        self.socket.setsockopt(zmq.LINGER, 0)
        self.socket.setsockopt(zmq.SNDHWM, 1000)
        self.socket.setsockopt(zmq.RCVHWM, 1000)
        zmq_security.configure_curve_client(self.socket)
        self.socket.connect(addr)

        self._pending: Dict[bytes, asyncio.Future[List[bytes]]] = {}
        self._send_lock = asyncio.Lock()
        self._closed = False
        self.inflight_weight: float = 0.0
        self.healthy: bool = True
        self.last_stats: Dict[str, Any] = {}
        self.last_rtt_ms: Optional[float] = None
        self._recv_task: asyncio.Task[None] = asyncio.create_task(self._recv_loop())

    async def _recv_loop(self) -> None:
        try:
            while not self._closed:
                frames = await self.socket.recv_multipart()
                if not frames:
                    continue
                if len(frames) >= 2 and frames[0] == b"":
                    req_id = frames[1]
                    payload = frames[2:]
                else:
                    req_id = frames[0]
                    payload = frames[1:]

                fut = self._pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not self._closed:
                self.healthy = False
                print(f"[ZMQ DEALER {self.name}@{self.addr}] Recv error: {exc}")
                for fut in list(self._pending.values()):
                    if not fut.done():
                        fut.set_exception(exc)
                self._pending.clear()

    async def send_cancel(self, target_req_id: bytes) -> None:
        if self._closed:
            return
        with contextlib.suppress(Exception):
            async with self._send_lock:
                await self.socket.send_multipart(
                    [b"", b"__CTRL__", uuid.uuid4().bytes, b"CANCEL", target_req_id]
                )

    async def ping(self, timeout_ms: int = 800) -> bool:
        if self._closed:
            self.healthy = False
            return False
        ping_id = uuid.uuid4().bytes
        fut: asyncio.Future[List[bytes]] = asyncio.get_running_loop().create_future()
        self._pending[ping_id] = fut
        t0 = time.perf_counter()
        try:
            async with self._send_lock:
                await self.socket.send_multipart([b"", b"__CTRL__", ping_id, b"PING"])
            reply = await asyncio.wait_for(fut, timeout=timeout_ms / 1000.0)
            self.last_rtt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            if len(reply) >= 2 and reply[0] == b"OK":
                try:
                    self.last_stats = json.loads(reply[1].decode("utf-8"))
                except Exception:
                    self.last_stats = {}
            self.healthy = True
            return True
        except Exception:
            self.healthy = False
            return False
        finally:
            self._pending.pop(ping_id, None)

    async def send_rpc(
        self,
        frames: List[bytes],
        timeout_ms: int,
        trace_id: str,
        weight: float,
    ) -> Tuple[str, bytes, Dict[str, Any]]:
        if self._closed:
            raise RuntimeError(f"Channel {self.addr} closed")

        req_id = uuid.uuid4().bytes
        meta = json.dumps(
            {
                "deadline_ms": int(time.time() * 1000) + timeout_ms,
                "trace_id": trace_id,
            }
        ).encode("utf-8")

        fut: asyncio.Future[List[bytes]] = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        self.inflight_weight += weight
        completed = False
        try:
            async with self._send_lock:
                await self.socket.send_multipart([b"", req_id, meta, *frames])
            reply = await asyncio.wait_for(fut, timeout=timeout_ms / 1000.0)
            completed = True
            if len(reply) >= 3:
                status = reply[0].decode("utf-8", errors="replace")
                payload = reply[1]
                try:
                    stats = json.loads(reply[2].decode("utf-8"))
                except Exception:
                    stats = {}
                return status, payload, stats
            if len(reply) == 1:
                return "OK", reply[0], {}
            return "OK", reply[1] if len(reply) >= 2 else b"", {}
        except (asyncio.CancelledError, asyncio.TimeoutError):
            # Notify worker immediately so queued work does not become zombie compute
            asyncio.create_task(self.send_cancel(req_id))
            raise
        finally:
            self._pending.pop(req_id, None)
            self.inflight_weight = max(0.0, self.inflight_weight - weight)
            if not completed and not self._closed:
                pass

    async def close(self) -> None:
        self._closed = True
        if self._recv_task:
            self._recv_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._recv_task
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()
        self.socket.close(linger=0)


class ZmqDealerMultiplexer:
    """Pools one or more CurveZMQ DEALER channels with Least-Weighted-Inflight routing."""

    def __init__(
        self,
        context: zmq.asyncio.Context,
        addr: str,
        name: str = "worker",
    ) -> None:
        self.context = context
        self.name = name
        addrs = [a.strip() for a in (addr or "").split(",") if a.strip()]
        if not addrs:
            raise ValueError(f"No ZeroMQ endpoints provided for {name}")

        self.channels: List[_WorkerChannel] = [
            _WorkerChannel(context, ep, name) for ep in addrs
        ]
        self._closed = False
        self._hb_task: asyncio.Task[None] = asyncio.create_task(self._heartbeat_loop())

    async def _heartbeat_loop(self) -> None:
        while not self._closed:
            await asyncio.gather(
                *(ch.ping(timeout_ms=800) for ch in self.channels),
                return_exceptions=True,
            )
            await asyncio.sleep(5.0)

    def _select_channel(self, exclude: Optional[_WorkerChannel] = None) -> _WorkerChannel:
        candidates = [c for c in self.channels if c is not exclude] or self.channels
        healthy = [c for c in candidates if c.healthy]
        pool = healthy if healthy else candidates
        return min(
            pool,
            key=lambda c: c.inflight_weight + float(c.last_stats.get("queued", 0)),
        )

    async def request(
        self,
        frames: List[bytes],
        timeout_ms: int = 30000,
        trace_id: str = "",
        weight: float = 1.0,
    ) -> Tuple[List[bytes], Dict[str, Any]]:
        if self._closed:
            raise RuntimeError(f"ZMQ multiplexer '{self.name}' is closed")

        ch = self._select_channel()
        status, payload, stats = await ch.send_rpc(frames, timeout_ms, trace_id, weight)

        if status == "BUSY" and len(self.channels) > 1:
            alt = self._select_channel(exclude=ch)
            status, payload, stats = await alt.send_rpc(frames, timeout_ms, trace_id, weight)

        if status != "OK":
            raise RuntimeError(f"{self.name} worker rejected request: {status}")

        return [payload], stats

    async def ping_all(self, timeout_ms: int = 800) -> Dict[str, Any]:
        results = await asyncio.gather(
            *(ch.ping(timeout_ms=timeout_ms) for ch in self.channels),
            return_exceptions=True,
        )
        endpoints = []
        any_ok = False
        for ch, res in zip(self.channels, results):
            ok = res is True
            any_ok = any_ok or ok
            endpoints.append(
                {
                    "addr": ch.addr,
                    "healthy": ok,
                    "rtt_ms": ch.last_rtt_ms,
                    "inflight_weight": round(ch.inflight_weight, 2),
                    "stats": ch.last_stats,
                }
            )
        return {"healthy": any_ok, "endpoints": endpoints}

    async def close(self) -> None:
        self._closed = True
        if self._hb_task:
            self._hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._hb_task
        await asyncio.gather(*(ch.close() for ch in self.channels), return_exceptions=True)
