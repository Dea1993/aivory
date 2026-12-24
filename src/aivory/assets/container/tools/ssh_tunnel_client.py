#!/usr/bin/env python3
"""Container-side ProxyCommand client for aivory's host SSH tunnel bridge."""

from __future__ import annotations

import os
import selectors
import socket
import sys


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: ssh_tunnel_client.py <host> <port>", file=sys.stderr)
        return 2
    host, port = sys.argv[1], sys.argv[2]
    sock_path = os.environ.get("AIVORY_SSH_TUNNEL_SOCK", "").strip()
    if not sock_path or not os.path.exists(sock_path):
        print("aivory: SSH tunnel socket is not available (AIVORY_SSH_TUNNEL_SOCK).", file=sys.stderr)
        return 1

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(sock_path)
        sock.sendall(f"CONNECT {host} {port}\n".encode("utf-8"))
        buf = bytearray()
        while len(buf) < 512:
            ch = sock.recv(1)
            if not ch or ch == b"\n":
                break
            buf.extend(ch)
        resp = bytes(buf).decode("utf-8", errors="replace").strip()
        if resp != "OK":
            print(f"aivory: SSH tunnel refused {host}:{port}: {resp}", file=sys.stderr)
            return 1

        stdin_fd = sys.stdin.fileno()
        stdout_fd = sys.stdout.fileno()
        sel = selectors.DefaultSelector()
        sel.register(stdin_fd, selectors.EVENT_READ, "stdin")
        sel.register(sock, selectors.EVENT_READ, "sock")
        stdin_open = True
        sock_open = True

        while stdin_open or sock_open:
            events = sel.select()
            for key, _ in events:
                if key.data == "stdin":
                    data = os.read(stdin_fd, 65536)
                    if not data:
                        sel.unregister(stdin_fd)
                        stdin_open = False
                        try:
                            sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                    else:
                        sock.sendall(data)
                else:
                    data = sock.recv(65536)
                    if not data:
                        sel.unregister(sock)
                        sock_open = False
                        break
                    view = memoryview(data)
                    while view:
                        written = os.write(stdout_fd, view)
                        view = view[written:]
        return 0
    except OSError as exc:
        print(f"aivory: SSH tunnel error: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    sys.exit(main())
