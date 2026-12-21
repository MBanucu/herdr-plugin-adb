#!/usr/bin/env python3
"""End-to-end test against a real herdr core binary.

Usage: python3 tests/e2e.py /path/to/herdr

Everything is isolated under a fresh /tmp directory: separate HOME/XDG and
HERDR_SOCKET_PATH for the "device" server and the local server, a fake adb
shim (tests/fake-adb.py) on PATH, and the real device bridge helper in
front of a real isolated herdr server. The plugin is installed from GitHub
(MBanucu/herdr-plugin-adb), so this also verifies the published repo.
No real device, running herdr server, or user config is touched.
"""
import json, os, shutil, socket, subprocess, sys, tempfile, time
from pathlib import Path

HERDR = sys.argv[1]
REPO = Path(__file__).resolve().parent.parent
ROOT = Path(tempfile.mkdtemp(prefix="herdr-adb-e2e-", dir="/tmp"))
print("ROOT", ROOT)

def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]

API_PORT, CLIENT_PORT = free_port(), free_port()
fakebin = ROOT / "fakebin"; fakebin.mkdir()
shutil.copy(REPO / "tests/fake-adb.py", fakebin / "adb")
os.chmod(fakebin / "adb", 0o755)
fake_state = ROOT / "fake-adb-state"; fake_state.mkdir()
(fake_state / "state.json").write_text(json.dumps(
    {"serial": "FAKE123", "online": True, "forwards": {}}))

def env_for(name, sock):
    home = ROOT / name; home.mkdir(exist_ok=True)
    env = dict(os.environ)
    env.update({
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_STATE_HOME": str(home / ".local/state"),
        "XDG_DATA_HOME": str(home / ".local/share"),
        "XDG_RUNTIME_DIR": str(home / "run"),
        "HERDR_SOCKET_PATH": str(sock),
        "PATH": f"{fakebin}:{env['PATH']}",
        "FAKE_ADB_STATE_DIR": str(fake_state),
        "HERDR_ADB_LABEL": "phone",
        "HERDR_ADB_REMOTE_API_PORT": str(API_PORT),
        "HERDR_ADB_REMOTE_CLIENT_PORT": str(CLIENT_PORT),
        "TERM": "xterm-256color",
    })
    (home / "run").mkdir(exist_ok=True)
    return env

device_sock = ROOT / "device/.config/herdr/herdr.sock"
device_sock.parent.mkdir(parents=True)
local_sock = ROOT / "local/.config/herdr/herdr.sock"
local_sock.parent.mkdir(parents=True)
dev_env = env_for("device", device_sock)
loc_env = env_for("local", local_sock)
procs = []

def run(env, *argv, check=True, timeout=30):
    r = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=timeout)
    print("$", " ".join(argv), "\n ", (r.stdout + r.stderr).strip()[:800].replace("\n", "\n  "))
    if check and r.returncode != 0:
        raise SystemExit(f"FAILED rc={r.returncode}: {argv}")
    return r

def wait_for(desc, fn, timeout=45):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = fn()
        if v:
            print("OK:", desc); return v
        time.sleep(0.5)
    raise SystemExit(f"TIMEOUT waiting for {desc}")

try:
    # device side: real herdr server + bridge helper
    p = subprocess.Popen([HERDR, "server"], env=dev_env,
                         stdout=open(ROOT/"device-server.log","w"),
                         stderr=subprocess.STDOUT, start_new_session=True)
    procs.append(p)
    wait_for("device server socket pair", lambda: device_sock.exists()
             and (device_sock.parent/"herdr-client.sock").exists())
    bridge = subprocess.Popen(
        [sys.executable, str(REPO/"device/herdr-adb-bridge.py"),
         "--api-socket", str(device_sock),
         "--api-port", str(API_PORT), "--client-port", str(CLIENT_PORT)],
        env=dev_env, stdout=open(ROOT/"bridge.log","w"),
        stderr=subprocess.STDOUT, start_new_session=True)
    procs.append(bridge)
    time.sleep(1)

    # local side: install plugin from GitHub, start server, invoke addmachine
    run(loc_env, HERDR, "plugin", "install", "MBanucu/herdr-plugin-adb", "--yes")
    run(loc_env, HERDR, "plugin", "list")
    p = subprocess.Popen([HERDR, "server"], env=loc_env,
                         stdout=open(ROOT/"local-server.log","w"),
                         stderr=subprocess.STDOUT, start_new_session=True)
    procs.append(p)
    wait_for("local server socket", lambda: local_sock.exists())
    run(loc_env, HERDR, "plugin", "action", "list", "--plugin", "adb")
    r = run(loc_env, HERDR, "plugin", "action", "invoke", "adb.addmachine")
    time.sleep(2)
    run(loc_env, HERDR, "plugin", "log", "list", "--plugin", "adb")

    machines_dir = ROOT / "local/.local/share/herdr/machines/phone"
    wait_for("local socket pair", lambda: (machines_dir/"herdr.sock").exists()
             and (machines_dir/"herdr-client.sock").exists())
    print("socket perms", oct((machines_dir/"herdr.sock").stat().st_mode & 0o777),
          "dir perms", oct(machines_dir.stat().st_mode & 0o777))
    run(loc_env, HERDR, "machine", "list")
    run(loc_env, HERDR, "machine", "list", "--json")
    run(loc_env, HERDR, "machine", "status", "phone")
    run(loc_env, HERDR, "--machine", "phone", "status", "server")
    run(loc_env, HERDR, "--machine", "phone", "workspace", "list")

    # idempotent re-invoke
    run(loc_env, HERDR, "plugin", "action", "invoke", "adb.addmachine")
    time.sleep(2)
    r = run(loc_env, HERDR, "machine", "list", "--json")
    assert r.stdout.count('"phone"') == 1, "duplicate machine after re-invoke"
    print("OK: idempotent re-invoke, single machine")

    # find supervisor state
    def find_state():
        for f in (ROOT/"local").rglob("phone.json"):
            try:
                d = json.loads(f.read_text())
                if d.get("plugin") == "adb":
                    return f, d
            except Exception:
                pass
        return None
    state_file, state = wait_for("supervisor state file", find_state)
    print("state file", state_file, "pid", state["pid"], "forwards", state["forwards"],
          "status", state["status"])
    sup_pid = state["pid"]

    # unplug device -> health annotation
    st = json.loads((fake_state/"state.json").read_text()); st["online"] = False
    (fake_state/"state.json").write_text(json.dumps(st))
    wait_for("supervisor notices disconnect",
             lambda: (find_state() or (None, {}))[1].get("status") == "device-absent",
             timeout=30)
    r = run(loc_env, HERDR, "machine", "status", "phone", check=False)
    print("status rc while unplugged:", r.returncode)
    assert "not connected" in (r.stdout + r.stderr), "health answer missing"
    print("OK: health annotation while device absent")

    # replug -> reachable again
    st = json.loads((fake_state/"state.json").read_text()); st["online"] = True
    (fake_state/"state.json").write_text(json.dumps(st))
    def reachable():
        r = subprocess.run([HERDR, "machine", "status", "phone"], env=loc_env,
                           capture_output=True, text=True)
        return r.returncode == 0 and "reachable" in r.stdout
    wait_for("machine reachable after replug", reachable, timeout=60)
    run(loc_env, HERDR, "--machine", "phone", "status", "server")

    # teardown on disable, then repair by re-invoking addmachine
    run(loc_env, HERDR, "machine", "disable", "phone")
    time.sleep(1)
    def sup_dead():
        try:
            os.kill(sup_pid, 0); return False
        except OSError:
            return True
    wait_for("supervisor stopped on disable", sup_dead, timeout=15)
    assert not (machines_dir/"herdr.sock").exists()
    print("OK: disable tore down transport")
    run(loc_env, HERDR, "machine", "enable", "phone")
    run(loc_env, HERDR, "plugin", "action", "invoke", "adb.addmachine")
    wait_for("reachable after enable + addmachine repair", reachable, timeout=60)
    state_file, state = wait_for("new supervisor state", find_state)
    sup_pid = state["pid"]
    print("OK: repair after disable, new supervisor pid", sup_pid)

    # teardown on remove
    run(loc_env, HERDR, "machine", "remove", "phone")
    time.sleep(1)
    def pid_dead():
        try:
            os.kill(sup_pid, 0); return False
        except OSError:
            return True
    wait_for("supervisor stopped", pid_dead, timeout=15)
    assert not (machines_dir/"herdr.sock").exists(), "api socket left behind"
    assert not (machines_dir/"herdr-client.sock").exists(), "client socket left"
    assert not state_file.exists(), "state file left behind"
    st = json.loads((fake_state/"state.json").read_text())
    assert not st.get("forwards"), f"forwards left: {st}"
    print("OK: teardown removed supervisor, forwards, sockets, state")
    run(loc_env, HERDR, "machine", "list")
    print("E2E PASS")
finally:
    for env in (loc_env, dev_env):
        subprocess.run([HERDR, "server", "stop"], env=env,
                       capture_output=True, timeout=15)
    for p in procs:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            pass
    # kill any fake-adb forwarders
    try:
        st = json.loads((fake_state/"state.json").read_text())
        for info in (st.get("forwards") or {}).values():
            try: os.kill(info["pid"], 9)
            except OSError: pass
    except Exception:
        pass
    print("logs in", ROOT)
