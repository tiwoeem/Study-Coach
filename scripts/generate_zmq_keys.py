"""Generate Curve25519 (CurveZMQ) keypairs for Gateway <-> STT/TTS mutual auth."""

import argparse
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from backend import zmq_security  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provision CurveZMQ keypairs and ZAP authorized_clients certificates."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Regenerate existing server and client Curve25519 keypairs.",
    )
    args = parser.parse_args()

    certs_dir = zmq_security.ensure_local_certificates(force_regenerate=args.force)

    # Clear env overrides temporarily if reading directly from the generated files
    import zmq.auth

    srv_pub, srv_sec = zmq.auth.load_certificate(os.path.join(certs_dir, "server.key_secret"))
    cli_pub, cli_sec = zmq.auth.load_certificate(os.path.join(certs_dir, "client.key_secret"))

    print(f"CurveZMQ certificates ready in: {certs_dir}")
    print("  - server.key / server.key_secret")
    print("  - client.key / client.key_secret")
    print("  - authorized_clients/client.key\n")

    print("=== Worker VMs (STT & TTS) .env ===")
    print(f"ZMQ_SERVER_PUBLIC_KEY={srv_pub.decode()}")
    print(f"ZMQ_SERVER_SECRET_KEY={srv_sec.decode()}")
    print(f"ZMQ_AUTHORIZED_CLIENT_KEYS={cli_pub.decode()}\n")

    print("=== Gateway VM .env ===")
    print(f"ZMQ_CLIENT_PUBLIC_KEY={cli_pub.decode()}")
    print(f"ZMQ_CLIENT_SECRET_KEY={cli_sec.decode()}")
    print(f"ZMQ_SERVER_PUBLIC_KEY={srv_pub.decode()}")
    print("STT_WORKER_ADDR=tcp://<STT_VM_IP>:5555")
    print("TTS_WORKER_ADDR=tcp://<TTS_VM_IP>:5556")


if __name__ == "__main__":
    main()
