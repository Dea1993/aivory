#!/usr/bin/env python3
"""Container-side image-only clipboard client for aivory.

Invoked via container/bin/wl-paste or container/bin/xclip. Talks to the host
clipboard-bridge.py over AIVORY_CLIPBOARD_SOCK.
"""
import os
import socket
import stat
import sys

SOCK_TIMEOUT = 5.0


def query_bridge(sock_path, request):
    try:
        st = os.stat(sock_path)
        if not stat.S_ISSOCK(st.st_mode):
            return None
    except OSError:
        return None

    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(SOCK_TIMEOUT)
            s.connect(sock_path)
            s.sendall((request + "\n").encode("utf-8"))

            hdr = bytearray()
            while len(hdr) < 64:
                b = s.recv(1)
                if not b or b == b"\n":
                    break
                hdr.extend(b)
            line = hdr.decode("ascii", errors="replace").strip()
            if not line.startswith("OK "):
                return None
            length = int(line[3:])
            if length < 0:
                return None

            chunks = []
            remaining = length
            while remaining > 0:
                chunk = s.recv(min(65536, remaining))
                if not chunk:
                    return None
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
    except (OSError, ValueError):
        return None


def parse_wl_paste(args):
    list_mode = False
    mime = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-l", "--list-types"):
            list_mode = True
        elif a in ("-n", "--no-newline"):
            pass
        elif a in ("-t", "--type"):
            i += 1
            if i >= len(args) or not args[i]:
                return None
            mime = args[i]
        elif a.startswith("--type="):
            mime = a.split("=", 1)[1]
            if not mime:
                return None
        elif a.startswith("-t") and len(a) > 2:
            mime = a[2:]
        else:
            return None
        i += 1

    if list_mode and mime is None:
        return ("LIST", None)
    if mime is not None and not list_mode:
        return ("GET", mime)
    return None


def parse_xclip(args):
    out_mode = False
    target = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-o", "-out"):
            out_mode = True
        elif a in ("-i", "-in"):
            return None
        elif a in ("-selection", "-sel", "-s"):
            i += 1
            if i >= len(args) or args[i] != "clipboard":
                return None
        elif a in ("-t", "-target"):
            i += 1
            if i >= len(args) or not args[i]:
                return None
            target = args[i]
        elif a.startswith("-t=") or a.startswith("-target="):
            target = a.split("=", 1)[1]
            if not target:
                return None
        else:
            return None
        i += 1

    if not out_mode or not target:
        return None
    if target.upper() == "TARGETS":
        return ("LIST", None)
    return ("GET", target)


def main():
    if len(sys.argv) < 2:
        return 1
    mode = sys.argv[1]
    args = sys.argv[2:]
    sock_path = os.environ.get("AIVORY_CLIPBOARD_SOCK", "")
    if not sock_path:
        return 1

    if mode == "wl-paste":
        parsed = parse_wl_paste(args)
    elif mode == "xclip":
        parsed = parse_xclip(args)
    else:
        return 1

    if parsed is None:
        return 1

    op, mime = parsed
    req = "LIST" if op == "LIST" else f"GET {mime}"
    data = query_bridge(sock_path, req)
    if data is None:
        return 1
    if data:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
