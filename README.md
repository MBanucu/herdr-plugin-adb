# herdr-plugin-adb

An [adb](https://developer.android.com/tools/adb) transport plugin for
socket-only [herdr](https://github.com/herdrdev/herdr) machines. It makes a
herdr server running in [Termux](https://termux.dev/) on an Android device
reachable as a saved herdr machine, without herdr core knowing anything
about adb: the plugin owns the transport and its lifecycle, and serves the
usual local socket pair.

```
herdr core ── ~/.local/share/herdr/machines/<label>/herdr.sock        (API)
           └─ ~/.local/share/herdr/machines/<label>/herdr-client.sock (TUI protocol)
                    │  plugin supervisor (unix → tcp bridge, owner-only)
                    │  adb forward tcp:0 tcp:18787 / tcp:18788
                    ▼
Android device ── 127.0.0.1:18787/18788 (device bridge helper, in Termux)
                    │  unix sockets
                    ▼
               herdr server in Termux (~/.config/herdr/herdr.sock pair)
```

## Why a device-side bridge helper?

`adb forward` runs as Android's `shell` user, which cannot open Unix
sockets inside Termux's private app directory (`/data/data/com.termux/...`),
so adb cannot forward directly to herdr's socket pair there. The small
helper in [`device/herdr-adb-bridge.py`](device/herdr-adb-bridge.py) runs
inside Termux as the Termux user, listens on two loopback-only TCP ports,
and forwards each connection to one socket of the pair. `adb forward` then
carries those ports to the host. Nothing listens on the device's network
interfaces, but any app on the device can reach loopback ports, so only run
the helper on a device you control.

If your herdr sockets live somewhere adb *can* reach (for example an
abstract-namespace socket, or a path under a shell-accessible directory),
set `HERDR_ADB_MODE=localabstract` or `localfilesystem` and no helper is
needed; the supervisor forwards those socket types directly.

## Requirements

On the host:

- herdr with socket-only machines (plugin id `adb`, actions `addmachine`,
  `machine-health`, `machine-teardown`).
- Python 3.10+ (`python3` on PATH) — the plugin is a single script, no
  dependencies.
- Android platform-tools (`adb` on PATH, or set `HERDR_ADB_BIN`).
- USB debugging enabled on the device and the host authorized (accept the
  prompt on the device once). Wi-Fi adb (`adb connect`) works too; the
  serial is then `host:port`.

On the device, in Termux:

- A running herdr server. Its socket pair defaults to
  `~/.config/herdr/herdr.sock` and `~/.config/herdr/herdr-client.sock`
  (i.e. `/data/data/com.termux/files/home/.config/herdr/...`), or wherever
  `HERDR_SOCKET_PATH` points.
- Python 3 (`pkg install python`) and the bridge helper:

  ```bash
  # copy device/herdr-adb-bridge.py to the phone (e.g. via adb push to
  # /sdcard, then move it in Termux), then:
  python3 herdr-adb-bridge.py
  # api:    127.0.0.1:18787 -> ~/.config/herdr/herdr.sock
  # client: 127.0.0.1:18788 -> ~/.config/herdr/herdr-client.sock
  ```

  Keep it running (a Termux session, `termux-services`, or similar). If
  herdr uses a named session or a custom socket path, pass
  `--api-socket`/`--client-socket`; if the ports clash, pass
  `--api-port`/`--client-port` and set the matching host variables below.

## Usage

```bash
herdr plugin install MBanucu/herdr-plugin-adb
herdr plugin action invoke adb.addmachine
# created machine 'R5CX123ABC' (adb device R5CX123ABC, socket ~/.local/share/herdr/machines/R5CX123ABC/herdr.sock, ...)
herdr machine list
herdr machine status
herdr --machine R5CX123ABC workspace list
```

`addmachine` discovers the device with `adb devices` (exactly one device in
`device` state must be present), starts a supervisor daemon that creates
the forwards and serves the socket pair owner-only (`0700` directory,
`0600` sockets, no network port on the host), and registers the machine
with `herdr machine add --socket … --label … --plugin adb`. Re-invoking
`addmachine` is the idempotent repair path: it restarts a dead supervisor
and re-establishes forwards without duplicating the machine. A label that
already exists under a different owner is reported, never overwritten.

The supervisor keeps working after `addmachine` returns: it polls the
device, re-creates forwards after unplug/replug or `adb` restarts, and
retries with backoff capped at 30 s. A startup hook restarts supervisors
for known machines when a herdr server starts. `herdr machine status`
shows the plugin's health answer when the machine is unreachable (for
example "adb device … is not connected; supervisor is retrying with
backoff"). Disabling or removing the machine fires the teardown hook,
which stops the supervisor, removes the adb forwards, and deletes the
sockets and state.

## Configuration

Action invocations take no arguments, so configuration comes from the
environment of the herdr server (inherited by plugin actions) or from
`config.json` in the plugin config directory
(`herdr plugin config-dir adb`). Environment wins over the file. Running
`bin/herdr-adb.py addmachine` directly also accepts CLI flags
(`--serial`, `--label`, …) which win over both.

| Setting | Environment | config.json key | Default |
|---|---|---|---|
| Device serial | `HERDR_ADB_SERIAL` (or `ANDROID_SERIAL`) | `serial` | discover via `adb devices` |
| Machine label | `HERDR_ADB_LABEL` | `label` | sanitized serial |
| Transport mode | `HERDR_ADB_MODE` | `mode` | `tcp` (also `localfilesystem`, `localabstract`) |
| adb executable | `HERDR_ADB_BIN` | `adb` | `adb` |
| Device API port | `HERDR_ADB_REMOTE_API_PORT` | `remote_api_port` | `18787` |
| Device client port | `HERDR_ADB_REMOTE_CLIENT_PORT` | `remote_client_port` | `18788` |
| Device API socket | `HERDR_ADB_REMOTE_API_SOCKET` | `remote_api_socket` | `/data/data/com.termux/files/home/.config/herdr/herdr.sock` |
| Device client socket | `HERDR_ADB_REMOTE_CLIENT_SOCKET` | `remote_client_socket` | derived from API socket |
| Local socket directory | `HERDR_ADB_LOCAL_DIR` | `local_dir` | `~/.local/share/herdr/machines/<label>` |

State and logs live in the plugin state directory
(`<label>.json`, `<label>.log`): serial, supervisor pid, forward specs,
status, and last error.

## Testing

Unit tests (pure logic: device parsing, label sanitizing, socket
derivation, config precedence):

```bash
python3 -m unittest discover tests
```

End-to-end test (needs a socket-only herdr binary; installs the plugin
from GitHub and runs everything isolated under `/tmp`):

```bash
python3 tests/e2e.py /path/to/herdr
```

It uses [`tests/fake-adb.py`](tests/fake-adb.py), a shim that
implements `devices`, `get-state`, and `tcp:` forwards (as real local TCP
forwarders) with a state file that can simulate unplugging the device. The
plugin lifecycle — install, `addmachine`, machine list/status, `--machine`
routing, health while the device is "unplugged", recovery on replug, and
teardown on `machine remove` with no orphan processes — is exercised
against a real herdr core binary with a real isolated herdr server behind
the device bridge helper.

Shim limitations, honestly: it proves the plugin's lifecycle logic, not
adb itself. There is no USB/Wi-Fi transport, no authorization prompt, no
`localfilesystem`/`localabstract` forwarding, and the "device" bridge and
server run on the same host. Real-device behaviour (SELinux, Termux socket
permissions, adb forward quirks across Android versions) still needs a
check on actual hardware.

## Limitations

- One machine per `addmachine` invocation; invoke again with a different
  `HERDR_ADB_SERIAL`/`HERDR_ADB_LABEL` for a second device.
- Linux and macOS hosts (Unix sockets; no Windows named-pipe bridge yet).
- The supervisor is a detached Python daemon owned by the plugin; if it is
  killed externally, health reports it and re-invoking `addmachine` (or
  restarting herdr, via the startup hook) repairs it.
- The device bridge helper must be kept running in Termux; if it dies, the
  forwards stay up but connections fail, and health says the device is
  connected while the server may be stopped.

## License

MIT. See [LICENSE](LICENSE).
