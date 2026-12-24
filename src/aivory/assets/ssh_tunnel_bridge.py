#!/usr/bin/env python3
"""Host-side allowlisted SSH TCP tunnel bridge for aivory.

Listens on a Unix socket (0600) and forwards TCP connections ONLY to
(host, port) targets explicitly listed in the allowlist JSON file.
"""

from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading

SOCK_TIMEOUT = 10.0
BUF_SIZE = 65536


def _read_line(conn: socket.socket) -> str:
    buf = bytearray()
    while len(buf) < 512:
        chunk = conn.recv(512 - len(buf))
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            return bytes(buf).decode("utf-8", errors="replace").strip()
        buf.extend(chunk)
    return ""


def _relay(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(BUF_SIZE)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle_client(conn: socket.socket, allowlist: frozenset[tuple[str, int]]) -> None:
    remote: socket.socket | None = None
    try:
        conn.settimeout(SOCK_TIMEOUT)
        req = _read_line(conn)
        parts = req.split()
        if len(parts) != 3 or parts[0] != "CONNECT" or not parts[2].isdigit():
            conn.sendall(b"ERR invalid request\n")
            return
        host = parts[1]
        port = int(parts[2])
        if (host.lower(), port) not in allowlist:
            conn.sendall(b"ERR host not allowed\n")
            return
        try:
            remote = socket.create_connection((host, port), timeout=15.0)
        except OSError as exc:
            conn.sendall(f"ERR connect failed: {exc}\n".encode("utf-8", errors="replace"))
            return
        conn.settimeout(None)
        remote.settimeout(None)
        conn.sendall(b"OK\n")

        t1 = threading.Thread(target=_relay, args=(conn, remote), daemon=True)
        t2 = threading.Thread(target=_relay, args=(remote, conn), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except OSError:
        pass
    finally:
        for s in (remote, conn):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def serve(sock_path: str, allowlist_path: str) -> int:
    with open(allowlist_path, "r", encoding="utf-8") as f:
        raw = json.load(f)
    allowlist = frozenset(
        (str(item[0]).lower(), int(item[1]))
        for item in raw
        if isinstance(item, (list, tuple)) and len(item) == 2
    )

    parent = os.path.dirname(os.path.abspath(sock_path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass

    stop_event = threading.Event()

    def on_signal(_signum: int, _frame: object) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    old_umask = os.umask(0o077)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(sock_path)
        os.chmod(sock_path, 0o600)
    finally:
        os.umask(old_umask)

    srv.listen(32)
    srv.settimeout(0.5)
    try:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=_handle_client, args=(conn, allowlist), daemon=True)
            t.start()
    finally:
        try:
            srv.close()
        except OSError:
            pass
        try:
            os.unlink(sock_path)
        except OSError:
            pass
    return 0


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: ssh_tunnel_bridge.py <socket_path> <allowlist_json>", file=sys.stderr)
        return 2
    return serve(sys.argv[1], sys.argv[2])


if __name__ == "__main__":
    sys.exit(main())
