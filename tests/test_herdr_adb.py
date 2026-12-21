#!/usr/bin/env python3
"""Unit tests for the adb plugin's pure logic. Run: python3 -m unittest discover tests"""
import importlib.util
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("herdr_adb", ROOT / "bin" / "herdr-adb.py")
herdr_adb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(herdr_adb)


class TestDeriveClientSocket(unittest.TestCase):
    def test_sock_suffix(self):
        self.assertEqual(
            herdr_adb.derive_client_socket(Path("/x/herdr.sock")),
            Path("/x/herdr-client.sock"))

    def test_no_suffix(self):
        self.assertEqual(
            herdr_adb.derive_client_socket(Path("/tmp/custom-api")),
            Path("/tmp/custom-api-client.sock"))


class TestParseDevices(unittest.TestCase):
    def test_typical_output(self):
        out = ("List of devices attached\n"
               "R5CX123ABC\tdevice\n"
               "emulator-5554\toffline\n"
               "192.168.1.5:5555\tunauthorized\n\n")
        self.assertEqual(herdr_adb.parse_devices(out), [
            ("R5CX123ABC", "device"),
            ("emulator-5554", "offline"),
            ("192.168.1.5:5555", "unauthorized"),
        ])

    def test_daemon_noise(self):
        out = "* daemon not running; starting now at tcp:5037\n* daemon started successfully\nList of devices attached\n\n"
        self.assertEqual(herdr_adb.parse_devices(out), [])


class TestSanitizeLabel(unittest.TestCase):
    def test_serial(self):
        self.assertEqual(herdr_adb.sanitize_label("R5CX123ABC"), "R5CX123ABC")

    def test_wifi_serial(self):
        self.assertEqual(herdr_adb.sanitize_label("192.168.1.5:5555"),
                         "192.168.1.5-5555")

    def test_empty(self):
        self.assertEqual(herdr_adb.sanitize_label("  "), "android")


class TestConfigPrecedence(unittest.TestCase):
    def test_env_beats_default(self):
        os.environ["HERDR_ADB_SERIAL"] = "ENV123"
        try:
            cfg = herdr_adb.resolve_config(type("A", (), {})())
            self.assertEqual(cfg["serial"], "ENV123")
            self.assertEqual(cfg["mode"], "tcp")
            self.assertTrue(cfg["remote_client_socket"].endswith("herdr-client.sock"))
        finally:
            del os.environ["HERDR_ADB_SERIAL"]


class TestHealthWithoutState(unittest.TestCase):
    def test_health_one_liner(self):
        os.environ["HERDR_PLUGIN_STATE_DIR"] = "/tmp/herdr-adb-test-no-state"
        os.environ["HERDR_MACHINE_LABEL"] = "nope"
        try:
            self.assertEqual(
                herdr_adb.cmd_health(type("A", (), {"label": None})()), 0)
        finally:
            del os.environ["HERDR_PLUGIN_STATE_DIR"]
            del os.environ["HERDR_MACHINE_LABEL"]


class TestDiscoverWithFakeAdb(unittest.TestCase):
    def setUp(self):
        import json
        import tempfile
        self.dir = tempfile.mkdtemp(prefix="fake-adb-test-")
        self.state = Path(self.dir) / "state.json"
        os.environ["FAKE_ADB_STATE_DIR"] = self.dir
        self.cfg = {"serial": None, "adb": str(ROOT / "tests" / "fake-adb.py")}

    def tearDown(self):
        del os.environ["FAKE_ADB_STATE_DIR"]

    def write_state(self, online):
        import json
        self.state.write_text(json.dumps(
            {"serial": "FAKE123", "online": online, "forwards": {}}))

    def test_discovers_single_device(self):
        self.write_state(True)
        self.assertEqual(herdr_adb.discover_serial(self.cfg), "FAKE123")
        self.assertEqual(herdr_adb.device_state(self.cfg, "FAKE123"), "device")

    def test_offline_device_is_reported(self):
        self.write_state(False)
        with self.assertRaises(herdr_adb.AdbError):
            herdr_adb.discover_serial(self.cfg)
        self.assertNotEqual(herdr_adb.device_state(self.cfg, "FAKE123"), "device")

    def test_missing_adb_is_clear(self):
        cfg = {"serial": None, "adb": "adb-definitely-not-installed-xyz"}
        with self.assertRaises(herdr_adb.AdbError) as ctx:
            herdr_adb.discover_serial(cfg)
        self.assertIn("not found on PATH", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
