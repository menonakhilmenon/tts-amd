"""Length-prefixed JSON protocol over Unix sockets (shared by voice daemons)."""

import json
import socket
import struct


def sock_send(sock, data: bytes):
    sock.sendall(struct.pack("<I", len(data)) + data)


def sock_recv_exact(sock, n: int) -> bytes | None:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def sock_recv(sock) -> bytes | None:
    raw_len = sock_recv_exact(sock, 4)
    if raw_len is None:
        return None
    msg_len = struct.unpack("<I", raw_len)[0]
    if msg_len == 0:
        return b""
    return sock_recv_exact(sock, msg_len)


def sock_send_json(sock, obj: dict):
    sock_send(sock, json.dumps(obj).encode())


def sock_recv_json(sock) -> dict | None:
    data = sock_recv(sock)
    if data is None:
        return None
    return json.loads(data)


def ping(socket_path: str, timeout: float = 2.0) -> bool:
    """Return True if a daemon is alive on socket_path."""
    import os

    if not os.path.exists(socket_path):
        return False
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock_send_json(sock, {"cmd": "ping"})
        resp = sock_recv_json(sock)
        sock.close()
        return resp is not None and resp.get("status") == "ok"
    except (ConnectionError, OSError):
        return False
