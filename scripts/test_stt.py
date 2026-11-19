import asyncio
import os
import sys
import zmq.asyncio

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from backend import zmq_security  # noqa: E402


async def main():
    ctx = zmq.asyncio.Context()
    sock = ctx.socket(zmq.REQ)
    zmq_security.configure_curve_client(sock)
    sock.connect(os.getenv("STT_WORKER_ADDR", "tcp://localhost:5555"))

    print("Sending request 1 (CurveZMQ encrypted)...")
    await sock.send_multipart([b"small.en", b"\x00" * 32000])  # 1 second of silence
    text = await sock.recv_string()
    print(f"Reply 1: {text}")

    print("Sending request 2 (CurveZMQ encrypted)...")
    await sock.send_multipart([b"small.en", b"\x00" * 32000])
    text = await sock.recv_string()
    print(f"Reply 2: {text}")

    sock.close(linger=0)
    ctx.term()


if __name__ == "__main__":
    asyncio.run(main())
