#!/usr/bin/env python3
"""adb transport plugin for socket-only herdr machines.

Core herdr knows only a local Unix socket pair. This plugin owns everything
adb-specific: discovering the device, creating `adb forward` mappings,
serving the socket pair under ~/.local/share/herdr/machines/<label>/,
re-establishing forwards after disconnects with backoff, answering the
machine-health hook, and tearing everything down on disable/remove.

Subcommands (wired up in herdr-plugin.toml):
  addmachine        set up/repair the transport and register the machine
  machine-health    print a one-line health answer for the owning machine
  machine-teardown  stop the supervisor, remove forwards and sockets
  restore           startup hook: restart supervisors for known machines
  supervise         internal: the long-lived bridge/supervisor daemon
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

PLUGIN_ID = "adb"
DEFAULT_REMOTE_API_PORT = 18787
DEFAULT_REMOTE_CLIENT_PORT = 18788
DEFAULT_REMOTE_API_SOCKET = "/data/data/com.termux/files/home/.config/herdr/herdr.sock"
POLL_OK_SECONDS = 5.0
BACKOFF_START = 1.0
BACKOFF_MAX = 30.0


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def log_line(state_dir: Path, label: str, message: str) -> None:
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with open(state_dir / f"{label}.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')} {message}\n")
    except OSError:
        pass


def plugin_state_dir() -> Path:
    env = os.environ.get("HERDR_PLUGIN_STATE_DIR")
    if env:
        return Path(env)
    xdg = os.environ.get("XDG_STATE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "state"
    return base / "herdr-plugin-adb"


def plugin_config_dir() -> Path | None:
    env = os.environ.get("HERDR_PLUGIN_CONFIG_DIR")
    return Path(env) if env else None


def machines_base_dir() -> Path:
    env = os.environ.get("HERDR_ADB_MACHINES_DIR")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "herdr" / "machines"


def derive_client_socket(api_socket: Path) -> Path:
    """herdr.sock -> herdr-client.sock; /tmp/custom-api -> /tmp/custom-api-client.sock"""
    name = api_socket.name
    stem = name[: -len(".sock")] if name.endswith(".sock") else name
    return api_socket.with_name(stem + "-client.sock")


def sanitize_label(raw: str) -> str:
    label = re.sub(r"[^A-Za-z0-9._-]+", "-", raw.strip()).strip("-.")
    return label[:64] or "android"


def state_file(label: str) -> Path:
    return plugin_state_dir() / f"{sanitize_label(label)}.json"


def read_state(label: str) -> dict | None:
    try:
        return json.loads(state_file(label).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def write_state(label: str, state: dict) -> None:
    path = state_file(label)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except (OSError, ProcessLookupError):
        return False
    # Guard against pid reuse: the process must look like our supervisor.
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(
            "utf-8", "replace"
        )
        return "herdr-adb" in cmdline and "supervise" in cmdline
    except OSError:
        return True  # no /proc (macOS): trust the signal check


# --------------------------------------------------------------------------
# configuration: CLI args > environment > config.json > defaults
# --------------------------------------------------------------------------

def load_config_file() -> dict:
    cfg_dir = plugin_config_dir()
    if cfg_dir is None:
        return {}
    try:
        data = json.loads((cfg_dir / "config.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def resolve_config(args: argparse.Namespace) -> dict:
    file_cfg = load_config_file()

    def pick(cli, env_names, key, default=None):
        if cli:
            return cli
        for name in env_names:
            if os.environ.get(name):
                return os.environ[name]
        if file_cfg.get(key):
            return file_cfg[key]
        return default

    serial = pick(getattr(args, "serial", None),
                  ["HERDR_ADB_SERIAL", "ANDROID_SERIAL"], "serial")
    label = pick(getattr(args, "label", None), ["HERDR_ADB_LABEL"], "label")
    mode = pick(getattr(args, "mode", None), ["HERDR_ADB_MODE"], "mode", "tcp")
    adb = pick(getattr(args, "adb", None), ["HERDR_ADB_BIN"], "adb", "adb")
    remote_api_socket = pick(
        getattr(args, "remote_api_socket", None),
        ["HERDR_ADB_REMOTE_API_SOCKET"], "remote_api_socket",
        DEFAULT_REMOTE_API_SOCKET)
    remote_client_socket = pick(
        getattr(args, "remote_client_socket", None),
        ["HERDR_ADB_REMOTE_CLIENT_SOCKET"], "remote_client_socket")
    if not remote_client_socket:
        remote_client_socket = str(derive_client_socket(Path(remote_api_socket)))
    api_port = int(pick(getattr(args, "remote_api_port", None),
                        ["HERDR_ADB_REMOTE_API_PORT"], "remote_api_port",
                        DEFAULT_REMOTE_API_PORT))
    client_port = int(pick(getattr(args, "remote_client_port", None),
                           ["HERDR_ADB_REMOTE_CLIENT_PORT"], "remote_client_port",
                           DEFAULT_REMOTE_CLIENT_PORT))
    local_dir = pick(getattr(args, "local_dir", None),
                     ["HERDR_ADB_LOCAL_DIR"], "local_dir")
    return {
        "serial": serial,
        "label": sanitize_label(label) if label else None,
        "mode": mode,
        "adb": adb,
        "remote_api_socket": remote_api_socket,
        "remote_client_socket": remote_client_socket,
        "remote_api_port": api_port,
        "remote_client_port": client_port,
        "local_dir": local_dir,
    }


# --------------------------------------------------------------------------
# adb interaction
# --------------------------------------------------------------------------

class AdbError(RuntimeError):
    pass


def run_adb(adb: str, argv: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
    exe = shutil.which(adb) if "/" not in adb else adb
    if not exe or not os.access(exe, os.X_OK):
        raise AdbError(
            f"adb executable '{adb}' not found on PATH; install Android "
            "platform-tools or set HERDR_ADB_BIN")
    try:
        return subprocess.run([exe, *argv], capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise AdbError(f"adb {' '.join(argv)} timed out") from exc


def parse_devices(output: str) -> list[tuple[str, str]]:
    devices = []
    for line in output.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append((parts[0], parts[1]))
    return devices


def discover_serial(cfg: dict) -> str:
    if cfg["serial"]:
        return cfg["serial"]
    result = run_adb(cfg["adb"], ["devices"])
    if result.returncode != 0:
        raise AdbError(f"adb devices failed: {result.stderr.strip() or result.stdout.strip()}")
    ready = [s for s, state in parse_devices(result.stdout) if state == "device"]
    if not ready:
        seen = parse_devices(result.stdout)
        detail = ", ".join(f"{s} ({st})" for s, st in seen) or "none"
        raise AdbError(
            f"no adb device in 'device' state (seen: {detail}); connect the "
            "phone, accept the USB-debugging prompt, or set HERDR_ADB_SERIAL")
    if len(ready) > 1:
        raise AdbError(
            "multiple adb devices connected (" + ", ".join(ready) +
            "); set HERDR_ADB_SERIAL (or pass --serial) to choose one")
    return ready[0]


def device_state(cfg: dict, serial: str) -> str:
    """Return 'device', another adb state, or 'absent'/'error: ...'."""
    try:
        result = run_adb(cfg["adb"], ["-s", serial, "get-state"], timeout=5.0)
    except AdbError as exc:
        return f"error: {exc}"
    out = (result.stdout or "").strip()
    if result.returncode == 0 and out:
        return out
    err = (result.stderr or "").strip()
    if "not found" in err or "no devices" in err:
        return "absent"
    return f"error: {err or out or 'adb get-state failed'}"


def adb_forward(cfg: dict, serial: str, local_spec: str, remote_spec: str) -> str:
    """Create a forward; returns the effective local spec (port filled in)."""
    result = run_adb(cfg["adb"],
                     ["-s", serial, "forward", local_spec, remote_spec])
    if result.returncode != 0:
        raise AdbError(
            f"adb forward {local_spec} {remote_spec} failed: "
            f"{(result.stderr or result.stdout).strip()}")
    printed = (result.stdout or "").strip()
    if local_spec.startswith("tcp:") and printed.isdigit():
        return f"tcp:{printed}"
    return local_spec


def adb_forward_remove(cfg: dict, serial: str, local_spec: str) -> None:
    try:
        run_adb(cfg["adb"], ["-s", serial, "forward", "--remove", local_spec],
                timeout=5.0)
    except AdbError:
        pass


def adb_forward_list(cfg: dict, serial: str) -> set[str]:
    try:
        result = run_adb(cfg["adb"], ["-s", serial, "forward", "--list"],
                         timeout=5.0)
    except AdbError:
        return set()
    specs = set()
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[0] == serial:
            specs.add(parts[1])
    return specs


# --------------------------------------------------------------------------
# byte pumping
# --------------------------------------------------------------------------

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


# --------------------------------------------------------------------------
# supervisor daemon: owns forwards + the local socket pair
# --------------------------------------------------------------------------

class Supervisor:
    def __init__(self, cfg: dict, label: str, serial: str):
        self.cfg = cfg
        self.label = label
        self.serial = serial
        local_dir = Path(cfg["local_dir"]).expanduser() if cfg["local_dir"] \
            else machines_base_dir() / label
        self.local_dir = local_dir
        self.api_socket = local_dir / "herdr.sock"
        self.client_socket = derive_client_socket(self.api_socket)
        self.state_dir = plugin_state_dir()
        # channel name -> {"remote_spec":..., "local_spec":...|None}
        if cfg["mode"] == "tcp":
            self.channels = {
                "api": {"remote_spec": f"tcp:{cfg['remote_api_port']}",
                        "local_spec": None},
                "client": {"remote_spec": f"tcp:{cfg['remote_client_port']}",
                           "local_spec": None},
            }
        elif cfg["mode"] in ("localfilesystem", "localabstract"):
            prefix = cfg["mode"]
            self.channels = {
                "api": {"remote_spec": f"{prefix}:{cfg['remote_api_socket']}",
                        "local_spec": None},
                "client": {"remote_spec": f"{prefix}:{cfg['remote_client_socket']}",
                           "local_spec": None},
            }
        else:
            raise AdbError(f"unknown HERDR_ADB_MODE '{cfg['mode']}' "
                           "(expected tcp, localfilesystem or localabstract)")
        self.status = "starting"
        self.last_error: str | None = None
        self.attempts = 0
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.forward_lock = threading.Lock()

    # -- state file ------------------------------------------------------
    def save_state(self) -> None:
        with self.lock:
            state = {
                "plugin": PLUGIN_ID,
                "label": self.label,
                "serial": self.serial,
                "pid": os.getpid(),
                "mode": self.cfg["mode"],
                "adb": self.cfg["adb"],
                "local_api_socket": str(self.api_socket),
                "local_client_socket": str(self.client_socket),
                "remote_api_socket": self.cfg["remote_api_socket"],
                "remote_client_socket": self.cfg["remote_client_socket"],
                "remote_api_port": self.cfg["remote_api_port"],
                "remote_client_port": self.cfg["remote_client_port"],
                "forwards": {name: ch["local_spec"]
                             for name, ch in self.channels.items()},
                "status": self.status,
                "last_error": self.last_error,
                "attempts": self.attempts,
                "updated_unix": int(time.time()),
            }
        write_state(self.label, state)

    def set_status(self, status: str, error: str | None = None) -> None:
        if status != self.status or error != self.last_error:
            log_line(self.state_dir, self.label,
                     f"status={status}" + (f" error={error}" if error else ""))
        self.status = status
        self.last_error = error
        self.save_state()

    # -- forwards --------------------------------------------------------
    def local_spec_template(self, channel: str) -> str:
        if self.cfg["mode"] == "tcp":
            return "tcp:0"  # adb picks a free local port and prints it
        if self.cfg["mode"] == "localfilesystem":
            path = self.state_dir / f"{self.label}-{channel}.fwd.sock"
            return f"localfilesystem:{path}"
        return f"localabstract:herdr-adb-{self.label}-{channel}"

    def ensure_forwards(self) -> None:
        """(Re)create any missing forward. Raises AdbError on failure."""
        with self.forward_lock:
            self._ensure_forwards_locked()

    def _ensure_forwards_locked(self) -> None:
        existing = adb_forward_list(self.cfg, self.serial)
        for name, ch in self.channels.items():
            if ch["local_spec"] and ch["local_spec"] in existing:
                continue
            if ch["local_spec"]:
                adb_forward_remove(self.cfg, self.serial, ch["local_spec"])
            ch["local_spec"] = adb_forward(
                self.cfg, self.serial,
                self.local_spec_template(name), ch["remote_spec"])
            log_line(self.state_dir, self.label,
                     f"forward {name}: {ch['local_spec']} -> {ch['remote_spec']}")

    def connect_upstream(self, channel: str) -> socket.socket:
        spec = self.channels[channel]["local_spec"]
        if not spec:
            raise AdbError("forward not established yet")
        if spec.startswith("tcp:"):
            return socket.create_connection(("127.0.0.1", int(spec[4:])), timeout=5.0)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(5.0)
        if spec.startswith("localfilesystem:"):
            sock.connect(spec[len("localfilesystem:"):])
        elif spec.startswith("localabstract:"):
            sock.connect("\0" + spec[len("localabstract:"):])
        else:
            raise AdbError(f"unsupported local forward spec {spec}")
        sock.settimeout(None)
        return sock

    # -- listeners -------------------------------------------------------
    def serve_listener(self, path: Path, channel: str) -> None:
        self.local_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.local_dir, 0o700)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        os.chmod(path, 0o600)
        listener.listen(64)
        listener.settimeout(1.0)
        while not self.stop_event.is_set():
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self.handle, args=(conn, channel),
                             daemon=True).start()
        listener.close()
        try:
            path.unlink()
        except OSError:
            pass

    def handle(self, conn: socket.socket, channel: str) -> None:
        try:
            upstream = self.connect_upstream(channel)
        except (OSError, AdbError) as exc:
            log_line(self.state_dir, self.label,
                     f"{channel} connect failed: {exc}; re-establishing forwards")
            try:
                self.ensure_forwards()
                upstream = self.connect_upstream(channel)
            except (OSError, AdbError) as exc2:
                self.set_status("unreachable", str(exc2))
                conn.close()
                return
        pump(conn, upstream)

    # -- main loop -------------------------------------------------------
    def run(self) -> int:
        def on_signal(signum, frame):  # noqa: ARG001
            self.stop_event.set()

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)
        threads = [
            threading.Thread(target=self.serve_listener,
                             args=(self.api_socket, "api"), daemon=True),
            threading.Thread(target=self.serve_listener,
                             args=(self.client_socket, "client"), daemon=True),
        ]
        for t in threads:
            t.start()
        self.save_state()
        backoff = BACKOFF_START
        while not self.stop_event.is_set():
            state = device_state(self.cfg, self.serial)
            if state != "device":
                self.attempts += 1
                self.set_status(
                    "device-absent",
                    f"adb device {self.serial} state is '{state}'")
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue
            try:
                self.ensure_forwards()
            except AdbError as exc:
                self.attempts += 1
                self.set_status("forward-failed", str(exc))
                self.stop_event.wait(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)
                continue
            backoff = BACKOFF_START
            self.attempts = 0
            self.set_status("connected")
            self.stop_event.wait(POLL_OK_SECONDS)
        # teardown path: remove forwards, sockets are unlinked by listeners
        for ch in self.channels.values():
            if ch["local_spec"]:
                adb_forward_remove(self.cfg, self.serial, ch["local_spec"])
        for t in threads:
            t.join(timeout=2.0)
        self.set_status("stopped")
        return 0


def cmd_supervise(args: argparse.Namespace) -> int:
    cfg = resolve_config(args)
    serial = args.serial or cfg["serial"]
    label = sanitize_label(args.label or cfg["label"] or serial or "android")
    if not serial:
        print("supervise requires --serial", file=sys.stderr)
        return 2
    return Supervisor(cfg, label, serial).run()


# --------------------------------------------------------------------------
# addmachine
# --------------------------------------------------------------------------

def herdr_bin() -> str:
    return os.environ.get("HERDR_BIN_PATH") or shutil.which("herdr") or "herdr"


def machine_list() -> list[dict]:
    result = subprocess.run([herdr_bin(), "machine", "list", "--json"],
                            capture_output=True, text=True, timeout=15.0)
    if result.returncode != 0:
        raise AdbError(f"herdr machine list failed: "
                       f"{(result.stderr or result.stdout).strip()}")
    data = json.loads(result.stdout)
    if isinstance(data, dict):
        for key in ("machines", "result", "data"):
            if isinstance(data.get(key), list):
                return data[key]
            if isinstance(data.get(key), dict) and isinstance(
                    data[key].get("machines"), list):
                return data[key]["machines"]
        return []
    return data if isinstance(data, list) else []


def start_supervisor(cfg: dict, label: str, serial: str) -> int:
    state = read_state(label)
    if state and state.get("serial") == serial and pid_alive(state.get("pid")):
        return int(state["pid"])
    if state and pid_alive(state.get("pid")):
        stop_supervisor(label, state)  # serial changed: restart cleanly
    state_dir = plugin_state_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    argv = [sys.executable, os.path.abspath(__file__), "supervise",
            "--serial", serial, "--label", label,
            "--mode", cfg["mode"], "--adb", cfg["adb"],
            "--remote-api-socket", cfg["remote_api_socket"],
            "--remote-client-socket", cfg["remote_client_socket"],
            "--remote-api-port", str(cfg["remote_api_port"]),
            "--remote-client-port", str(cfg["remote_client_port"])]
    if cfg["local_dir"]:
        argv += ["--local-dir", cfg["local_dir"]]
    log_fh = open(state_dir / f"{label}.log", "a", encoding="utf-8")
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=log_fh,
                            stderr=log_fh, start_new_session=True,
                            env=os.environ.copy())
    # Wait for the socket pair to appear (supervisor binds before forwarding).
    local_dir = Path(cfg["local_dir"]).expanduser() if cfg["local_dir"] \
        else machines_base_dir() / label
    api_socket = local_dir / "herdr.sock"
    deadline = time.time() + 10.0
    while time.time() < deadline:
        if api_socket.exists() and derive_client_socket(api_socket).exists():
            return proc.pid
        if proc.poll() is not None:
            raise AdbError(f"supervisor exited early with code {proc.returncode}; "
                           f"see {state_dir / (label + '.log')}")
        time.sleep(0.1)
    raise AdbError("supervisor did not create the socket pair within 10s")


def cmd_addmachine(args: argparse.Namespace) -> int:
    cfg = resolve_config(args)
    try:
        serial = discover_serial(cfg)
        state = device_state(cfg, serial)
        if state != "device":
            raise AdbError(f"adb device {serial} is not ready (state: {state}); "
                           "unlock it and accept the USB-debugging prompt")
        label = cfg["label"] or sanitize_label(serial)
        local_dir = Path(cfg["local_dir"]).expanduser() if cfg["local_dir"] \
            else machines_base_dir() / label
        api_socket = local_dir / "herdr.sock"

        existing = {m.get("label"): m for m in machine_list()}
        mine = existing.get(label)
        if mine and mine.get("plugin") != PLUGIN_ID:
            raise AdbError(
                f"machine label '{label}' already exists and is owned by "
                f"{mine.get('plugin') or 'no plugin'}; refusing to overwrite it "
                "(choose another label with HERDR_ADB_LABEL)")

        pid = start_supervisor(cfg, label, serial)

        if mine:
            print(f"machine '{label}' already registered; adb transport "
                  f"repaired (device {serial}, supervisor pid {pid}, "
                  f"socket {api_socket})")
            return 0
        result = subprocess.run(
            [herdr_bin(), "machine", "add", "--socket", str(api_socket),
             "--label", label, "--plugin", PLUGIN_ID],
            capture_output=True, text=True, timeout=15.0)
        if result.returncode != 0:
            stop_supervisor(label)
            raise AdbError(f"herdr machine add failed: "
                           f"{(result.stderr or result.stdout).strip()}")
        print(f"created machine '{label}' (adb device {serial}, "
              f"socket {api_socket}, supervisor pid {pid})")
        return 0
    except AdbError as exc:
        print(f"adb addmachine: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------
# health / teardown / restore hooks
# --------------------------------------------------------------------------

def hook_label(args: argparse.Namespace) -> str | None:
    return getattr(args, "label", None) or os.environ.get("HERDR_MACHINE_LABEL")


def cmd_health(args: argparse.Namespace) -> int:
    label = hook_label(args)
    if not label:
        print("no machine label supplied to health hook")
        return 0
    state = read_state(label)
    if not state:
        print(f"no adb transport state for '{label}'; "
              "re-invoke the adb addmachine action to repair")
        return 0
    serial = state.get("serial", "?")
    if not pid_alive(state.get("pid")):
        print(f"adb supervisor for device {serial} is not running; "
              "re-invoke the adb addmachine action to repair")
        return 0
    status = state.get("status", "unknown")
    if status == "connected":
        print(f"adb device {serial} connected and forwards are up; "
              "the herdr server on the device may be stopped")
    elif status == "device-absent":
        print(f"adb device {serial} is not connected; supervisor is "
              f"retrying with backoff (attempt {state.get('attempts', 0)})")
    elif status == "forward-failed":
        print(f"adb forward to device {serial} is failing: "
              f"{state.get('last_error') or 'unknown error'}; supervisor retrying")
    else:
        print(f"adb transport for device {serial} is {status}"
              + (f": {state['last_error']}" if state.get("last_error") else ""))
    return 0


def stop_supervisor(label: str, state: dict | None = None) -> None:
    state = state if state is not None else read_state(label)
    if not state:
        return
    pid = state.get("pid")
    if pid_alive(pid):
        try:
            os.kill(int(pid), signal.SIGTERM)
        except OSError:
            pass
        deadline = time.time() + 5.0
        while time.time() < deadline and pid_alive(pid):
            time.sleep(0.1)
        if pid_alive(pid):
            try:
                os.kill(int(pid), signal.SIGKILL)
            except OSError:
                pass
    # Belt and braces: remove forwards even if the supervisor died first.
    cfg = {"adb": state.get("adb", "adb")}
    serial = state.get("serial")
    if serial:
        for spec in (state.get("forwards") or {}).values():
            if spec:
                adb_forward_remove(cfg, serial, spec)
    for key in ("local_api_socket", "local_client_socket"):
        path = state.get(key)
        if path:
            try:
                Path(path).unlink()
            except OSError:
                pass
    try:
        state_file(label).unlink()
    except OSError:
        pass


def cmd_teardown(args: argparse.Namespace) -> int:
    label = hook_label(args)
    if label:
        stop_supervisor(label)
        print(f"adb transport for '{label}' torn down")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:  # noqa: ARG001
    """Startup hook: restart supervisors for machines we still own state for."""
    state_dir = plugin_state_dir()
    if not state_dir.is_dir():
        return 0
    for path in sorted(state_dir.glob("*.json")):
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if state.get("plugin") != PLUGIN_ID or pid_alive(state.get("pid")):
            continue
        cfg = resolve_config(argparse.Namespace())
        cfg.update({
            "mode": state.get("mode", "tcp"),
            "adb": state.get("adb", "adb"),
            "remote_api_socket": state.get("remote_api_socket",
                                           DEFAULT_REMOTE_API_SOCKET),
            "remote_client_socket": state.get("remote_client_socket", ""),
            "remote_api_port": state.get("remote_api_port", DEFAULT_REMOTE_API_PORT),
            "remote_client_port": state.get("remote_client_port",
                                            DEFAULT_REMOTE_CLIENT_PORT),
            "local_dir": str(Path(state["local_api_socket"]).parent)
            if state.get("local_api_socket") else None,
        })
        try:
            start_supervisor(cfg, state["label"], state["serial"])
            print(f"restored adb transport for '{state['label']}'")
        except (AdbError, KeyError) as exc:
            print(f"could not restore adb transport from {path.name}: {exc}",
                  file=sys.stderr)
    return 0


# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="herdr-adb")
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--serial")
        p.add_argument("--label")
        p.add_argument("--adb")
        p.add_argument("--mode", choices=["tcp", "localfilesystem", "localabstract"])
        p.add_argument("--remote-api-socket")
        p.add_argument("--remote-client-socket")
        p.add_argument("--remote-api-port", type=int)
        p.add_argument("--remote-client-port", type=int)
        p.add_argument("--local-dir")

    for name in ("addmachine", "supervise"):
        add_common(sub.add_parser(name))
    for name in ("machine-health", "machine-teardown"):
        p = sub.add_parser(name)
        p.add_argument("--label")
    sub.add_parser("restore")

    args = parser.parse_args(argv)
    handler = {
        "addmachine": cmd_addmachine,
        "supervise": cmd_supervise,
        "machine-health": cmd_health,
        "machine-teardown": cmd_teardown,
        "restore": cmd_restore,
    }[args.command]
    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
