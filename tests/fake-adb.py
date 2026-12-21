#!/usr/bin/env python3
"""Fake `adb` shim for end-to-end tests without a real device.

Implements just the surface the plugin uses:
  adb devices
  adb -s <serial> get-state
  adb -s <serial> forward tcp:0 tcp:<port>     (prints the chosen local port)
  adb -s <serial> forward --list
  adb -s <serial> forward --remove tcp:<port>

State lives in $FAKE_ADB_STATE_DIR/state.json:
  {"serial": "FAKE123", "online": true,
   "forwards": {"tcp:40001": {"remote": "tcp:18787", "pid": 1234}}}

A forward is a detached forwarder process mapping 127.0.0.1:<local> to
127.0.0.1:<remote> on this host, which is where the test runs the
device-side bridge. Flipping "online" to false simulates unplugging the
device: get-state fails, devices shows it offline, forwards stop accepting
(the forwarder checks the state file on each connection, like real adb
forwards dying with the transport).

Limitations versus real adb: no USB/Wi-Fi transport, no authorization
prompt, no localfilesystem/localabstract forwards, no shell. It proves the
plugin's lifecycle logic, not adb itself.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

STATE_DIR = Path(os.environ.get("FAKE_ADB_STATE_DIR", "/tmp/fake-adb"))
STATE_FILE = STATE_DIR / "state.json"


def load() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {"serial": "FAKE123", "online": True, "forwards": {}}


def save(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def pump(a: socket.socket, b: socket.socket) -> None:
    def copy(src, dst):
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

    ts = [threading.Thread(target=copy, args=(a, b), daemon=True),
          threading.Thread(target=copy, args=(b, a), daemon=True)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()


def run_forwarder(local_port: int, remote_port: int) -> int:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", local_port))
    listener.listen(64)
    while True:
        conn, _ = listener.accept()
        if not load().get("online", True):
            conn.close()  # transport is gone, like a real unplug
            continue

        def handle(conn=conn):
            try:
                upstream = socket.create_connection(("127.0.0.1", remote_port),
                                                    timeout=5.0)
            except OSError:
                conn.close()
                return
            pump(conn, upstream)

        threading.Thread(target=handle, daemon=True).start()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main(argv: list[str]) -> int:
    if argv[:1] == ["_forward"]:
        return run_forwarder(int(argv[1]), int(argv[2]))
    state = load()
    serial = state.get("serial", "FAKE123")
    online = bool(state.get("online", True))

    if argv == ["devices"]:
        print("List of devices attached")
        print(f"{serial}\t{'device' if online else 'offline'}")
        return 0

    if len(argv) >= 3 and argv[0] == "-s":
        if argv[1] != serial:
            print(f"error: device '{argv[1]}' not found", file=sys.stderr)
            return 1
        rest = argv[2:]
        if rest == ["get-state"]:
            if online:
                print("device")
                return 0
            print("error: device offline", file=sys.stderr)
            return 1
        if rest[:1] == ["forward"]:
            forwards = state.setdefault("forwards", {})
            if rest[1:] == ["--list"]:
                if online:
                    for local, info in forwards.items():
                        print(f"{serial} {local} {info['remote']}")
                return 0
            if len(rest) == 3 and rest[1] == "--remove":
                info = forwards.pop(rest[2], None)
                if info:
                    try:
                        os.kill(info["pid"], 9)
                    except OSError:
                        pass
                    save(state)
                return 0
            if len(rest) == 3:
                if not online:
                    print("error: device offline", file=sys.stderr)
                    return 1
                local_spec, remote_spec = rest[1], rest[2]
                if not (local_spec.startswith("tcp:")
                        and remote_spec.startswith("tcp:")):
                    print("fake-adb: only tcp: forwards are implemented",
                          file=sys.stderr)
                    return 1
                local_port = int(local_spec[4:]) or free_port()
                remote_port = int(remote_spec[4:])
                proc = subprocess.Popen(
                    [sys.executable, os.path.abspath(__file__), "_forward",
                     str(local_port), str(remote_port)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, start_new_session=True)
                forwards[f"tcp:{local_port}"] = {"remote": remote_spec,
                                                 "pid": proc.pid}
                save(state)
                print(local_port)
                return 0
    print(f"fake-adb: unsupported arguments {argv}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
