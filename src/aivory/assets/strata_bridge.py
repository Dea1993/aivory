#!/usr/bin/env python3
"""Host-side Unix-socket TCP bridge for local Strata inference.

Listens on a Unix socket (0600) and forwards connections ONLY to
127.0.0.1:<host_port> on the host. The container never chooses the target.
"""

from __future__ import annotations

import os
import signal
import socket
import sys
import threading

BUF_SIZE = 65536
CONNECT_TIMEOUT = 10.0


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


def _handle_client(conn: socket.socket, host_port: int) -> None:
    remote: socket.socket | None = None
    try:
        try:
            remote = socket.create_connection(("127.0.0.1", host_port), timeout=CONNECT_TIMEOUT)
        except OSError:
            return
        conn.settimeout(None)
        remote.settimeout(None)

        t1 = threading.Thread(target=_relay, args=(conn, remote), daemon=True)
        t2 = threading.Thread(target=_relay, args=(remote, conn), daemon=True)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
    except OSError:
        pass
    finally:
        for sock in (remote, conn):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass


def serve(sock_path: str, host_port: int) -> int:
    if not (1 <= host_port <= 65535):
        print(f"strata_bridge.py: invalid port {host_port} (expected 1..65535)", file=sys.stderr)
        return 2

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

    srv.listen(64)
    srv.settimeout(0.5)
    try:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=_handle_client, args=(conn, host_port), daemon=True)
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
    if len(sys.argv) != 3 or not sys.argv[2].isdigit():
        print("usage: strata_bridge.py <socket_path> <host_port>", file=sys.stderr)
        return 2
    return serve(sys.argv[1], int(sys.argv[2]))


if __name__ == "__main__":
    sys.exit(main())
