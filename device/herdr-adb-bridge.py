#!/usr/bin/env python3
"""Device-side bridge: run this inside Termux on the Android device.

Why it exists: `adb forward` runs as the Android `shell` user, which cannot
open Unix sockets inside Termux's private app directory
(/data/data/com.termux/...), so adb cannot forward directly to herdr's
socket pair there. This helper runs as the Termux user, listens on two
loopback TCP ports, and forwards each connection to one socket of the
herdr pair. The host plugin then does:

    adb forward tcp:0 tcp:18787   # API socket
    adb forward tcp:0 tcp:18788   # client socket

and serves the pair as local Unix sockets. The TCP ports bind 127.0.0.1
only; nothing is exposed on the device's network interfaces. Note that any
app on the device can connect to loopback ports, so treat this like the
socket itself: only run it on a device you control.

Usage (in Termux, with herdr already running there):
    python3 herdr-adb-bridge.py [--api-socket PATH] [--client-socket PATH]
                                [--api-port 18787] [--client-port 18788]

Defaults follow herdr's own layout: $HOME/.config/herdr/herdr.sock and the
derived herdr-client.sock next to it (HERDR_SOCKET_PATH overrides the API
socket, exactly like herdr itself).
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
from pathlib import Path


def derive_client_socket(api_socket: Path) -> Path:
    name = api_socket.name
    stem = name[: -len(".sock")] if name.endswith(".sock") else name
    return api_socket.with_name(stem + "-client.sock")


def pump(a: socket.socket, b: socket.socket) -> None:
    def copy(src: socket.socket, dst: socket.socket) -> None:
        try:
            while True:
                data = src.recv(65536)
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

    threads = [threading.Thread(target=copy, args=(a, b), daemon=True),
               threading.Thread(target=copy, args=(b, a), daemon=True)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for s in (a, b):
        try:
            s.close()
        except OSError:
            pass


def serve(port: int, unix_path: Path, name: str) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", port))
    listener.listen(64)
    print(f"{name}: 127.0.0.1:{port} -> {unix_path}", flush=True)
    while True:
        conn, _ = listener.accept()

        def handle(conn=conn):
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                upstream.connect(str(unix_path))
            except OSError as exc:
                print(f"{name}: cannot connect to {unix_path}: {exc} "
                      "(is the herdr server running in Termux?)",
                      file=sys.stderr, flush=True)
                conn.close()
                upstream.close()
                return
            pump(conn, upstream)

        threading.Thread(target=handle, daemon=True).start()


def main() -> int:
    default_api = os.environ.get("HERDR_SOCKET_PATH") or str(
        Path.home() / ".config" / "herdr" / "herdr.sock")
    parser = argparse.ArgumentParser(prog="herdr-adb-bridge")
    parser.add_argument("--api-socket", default=default_api)
    parser.add_argument("--client-socket")
    parser.add_argument("--api-port", type=int, default=18787)
    parser.add_argument("--client-port", type=int, default=18788)
    args = parser.parse_args()

    api_socket = Path(args.api_socket).expanduser()
    client_socket = Path(args.client_socket).expanduser() if args.client_socket \
        else derive_client_socket(api_socket)
    for path in (api_socket, client_socket):
        if not path.exists():
            print(f"warning: {path} does not exist yet; start herdr in "
                  "Termux first (connections will fail until it appears)",
                  file=sys.stderr)
    threads = [
        threading.Thread(target=serve, args=(args.api_port, api_socket, "api"),
                         daemon=True),
        threading.Thread(target=serve,
                         args=(args.client_port, client_socket, "client"),
                         daemon=True),
    ]
    for t in threads:
        t.start()
    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
