#!/usr/bin/env python3
"""Host-side image-only clipboard bridge for aivory.

Listens on a Unix socket (0600) and exposes ONLY validated image/* payloads
from the host clipboard (Wayland via wl-paste, X11 via xclip). Text, HTML,
and other non-image clipboard entries are never returned.
"""
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading

ALLOWED_IMAGE_TYPES = (
    "image/png",
    "image/jpeg",
    "image/jpg",
    "image/webp",
    "image/gif",
    "image/bmp",
)
ALLOWED_SET = frozenset(ALLOWED_IMAGE_TYPES)
MAX_IMAGE_BYTES = 25 * 1024 * 1024
SOCK_TIMEOUT = 5.0


def is_valid_image(mime, data):
    if not data or len(data) > MAX_IMAGE_BYTES:
        return False
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime in ("image/jpeg", "image/jpg"):
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if mime == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/bmp":
        return data.startswith(b"BM")
    return False


def detect_backends():
    is_wayland = bool(os.environ.get("WAYLAND_DISPLAY")) or os.environ.get("XDG_SESSION_TYPE") == "wayland"
    is_x11 = bool(os.environ.get("DISPLAY"))
    has_wl = shutil.which("wl-paste") is not None
    has_xclip = shutil.which("xclip") is not None
    return is_wayland, is_x11, has_wl, has_xclip


def check_command():
    is_wayland, is_x11, has_wl, has_xclip = detect_backends()
    if not is_wayland and not is_x11:
        return 2
    if (is_wayland and has_wl) or (is_x11 and has_xclip):
        return 0
    if is_wayland and not has_wl:
        print("clipboard bridge disabled: install 'wl-clipboard' on the host for Ctrl+V screenshots", file=sys.stderr)
    elif is_x11 and not has_xclip:
        print("clipboard bridge disabled: install 'xclip' on the host for Ctrl+V screenshots", file=sys.stderr)
    return 1


def filter_types(raw):
    seen = set()
    out = []
    for line in raw.splitlines():
        t = line.strip()
        if t in ALLOWED_SET and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def run_tool(cmd, timeout):
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return res.stdout


def list_types():
    is_wayland, is_x11, has_wl, has_xclip = detect_backends()
    if is_wayland and has_wl:
        raw = run_tool(["wl-paste", "--list-types"], timeout=2.0)
        if raw is not None:
            types = filter_types(raw.decode("utf-8", errors="replace"))
            if types:
                return types
    if is_x11 and has_xclip:
        raw = run_tool(["xclip", "-selection", "clipboard", "-t", "TARGETS", "-o"], timeout=2.0)
        if raw is not None:
            return filter_types(raw.decode("utf-8", errors="replace"))
    return []


def get_image(mime):
    if mime not in ALLOWED_SET:
        return None
    is_wayland, is_x11, has_wl, has_xclip = detect_backends()
    if is_wayland and has_wl:
        raw = run_tool(["wl-paste", "--no-newline", "--type", mime], timeout=5.0)
        if raw is not None and is_valid_image(mime, raw):
            return raw
    if is_x11 and has_xclip:
        raw = run_tool(["xclip", "-selection", "clipboard", "-t", mime, "-o"], timeout=5.0)
        if raw is not None and is_valid_image(mime, raw):
            return raw
    return None


def read_line(conn):
    buf = bytearray()
    while len(buf) < 256:
        chunk = conn.recv(256 - len(buf))
        if not chunk:
            break
        nl = chunk.find(b"\n")
        if nl != -1:
            buf.extend(chunk[:nl])
            return bytes(buf).decode("utf-8", errors="replace").strip()
        buf.extend(chunk)
    return ""


def handle_client(conn):
    try:
        conn.settimeout(SOCK_TIMEOUT)
        req = read_line(conn)
        if req == "LIST":
            types = list_types()
            payload = ("\n".join(types) + "\n").encode("utf-8") if types else b""
            conn.sendall(f"OK {len(payload)}\n".encode("ascii") + payload)
            return
        if req.startswith("GET "):
            mime = req[4:].strip()
            data = get_image(mime)
            if data is not None:
                conn.sendall(f"OK {len(data)}\n".encode("ascii") + data)
                return
        conn.sendall(b"ERR\n")
    except OSError:
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def serve(sock_path):
    parent = os.path.dirname(os.path.abspath(sock_path))
    os.makedirs(parent, mode=0o700, exist_ok=True)
    try:
        os.unlink(sock_path)
    except FileNotFoundError:
        pass

    stop_event = threading.Event()

    def on_signal(_signum, _frame):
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

    srv.listen(16)
    srv.settimeout(0.5)
    try:
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=handle_client, args=(conn,), daemon=True)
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


def main():
    if len(sys.argv) != 2:
        print("usage: clipboard-bridge.py [--check | <socket_path>]", file=sys.stderr)
        return 2
    if sys.argv[1] == "--check":
        return check_command()
    return serve(sys.argv[1])


if __name__ == "__main__":
    sys.exit(main())
