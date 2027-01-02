#!/usr/bin/env python3
"""Behavioral & pipeline self-check unit tests for Redmi K40S (munch) Mainline Linux 7.4."""

from __future__ import annotations

import ast
import base64
import ctypes
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlencode, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import pack_local_firmware  # noqa: E402


def _load_module(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HELPER = _load_module("munch_control_helper", ROOT / "overlay/usr/local/sbin/munch-control-helper.py")
PUSH = _load_module("push_host_companion", ROOT / "scripts/push_host_companion.py")
BRIDGE = _load_module("sync_google_tasks", ROOT / "scripts/sync_google_tasks.py")
GTASKS = BRIDGE.gtasks
GUARD = _load_module("munch_charge_guard", ROOT / "overlay/usr/local/sbin/munch-charge-guard.py")
DASH = _load_module("munch_dashboard", ROOT / "overlay" / "usr" / "local" / "bin" / "munch-dashboard.py")
MODEM = _load_module("munch_modem_daemon", ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-modem-daemon.py")
TFTP = _load_module("tqftpserv_v3", ROOT / "overlay" / "usr" / "local" / "sbin" / "tqftpserv-v3")


class ChargeGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "power_supply"
        self.gauge = self.root / "bq27z561-0"
        self.gauge.mkdir(parents=True)
        self.status = self.root / "pm8150b-charger/status"
        self.status.parent.mkdir()
        self.status.write_bytes(b"Charging\n")
        self.snapshot = Path(tmp.name) / "run/munch-power/charge_guard.json"
        self.mode = Path(tmp.name) / "charge_mode.json"
        self.guard = GUARD.ChargeGuard(self.root, self.snapshot, mode_path=self.mode)
        self.measure(50, 350)

    def measure(self, pct: int, temp: int) -> None:
        (self.gauge / "capacity").write_bytes(str(pct).encode())
        (self.gauge / "temp").write_bytes(str(temp).encode())

    def test_thresholds_reassert_and_usb_untouched(self) -> None:
        suspend = self.status.parent / "input_suspend"
        suspend.write_bytes(b"0\n")
        self.assertEqual(self.guard.poll()["mode"], "charging")
        self.assertEqual(self.status.read_bytes(), b"Charging\n")
        self.measure(60, 350)
        self.assertTrue(self.guard.poll()["bypass_active"])
        self.assertEqual(self.status.read_bytes(), b"Not charging")
        self.measure(59, 350)
        # Verify a new write even when the reported state already matches.
        self.status.write_bytes(b"Not charging\n")
        self.guard.poll()
        self.assertEqual(self.status.read_bytes(), b"Not charging")
        self.measure(46, 350)
        self.status.write_bytes(b"Charging")
        self.assertEqual(self.guard.poll()["mode"], "bypass")
        self.assertEqual(self.status.read_bytes(), b"Not charging")
        self.measure(45, 391)
        self.assertTrue(self.guard.poll()["bypass_active"])
        self.measure(45, 390)
        self.assertFalse(self.guard.poll()["bypass_active"])
        self.assertEqual(self.status.read_bytes(), b"Charging")
        self.assertEqual(suspend.read_bytes(), b"0\n")

    def test_mode_change_above_resume_and_thermal_hysteresis(self):
        self.measure(98, 350)
        self.guard.poll()
        self.mode.write_bytes(b'{"charge_mode":"travel100"}')
        self.assertFalse(self.guard.poll()["bypass_active"])
        self.assertEqual(self.status.read_bytes(), b"Charging")
        self.mode.write_bytes(b'{"charge_mode":"desk60","stop_pct":65,"resume_pct":40}')
        self.assertEqual(self.guard.poll()["stop_pct"], 65)
        self.assertEqual(self.status.read_bytes(), b"Not charging")
        self.measure(89, 400)
        self.mode.write_bytes(b'{"charge_mode":"travel100"}')
        self.assertTrue(self.guard.poll()["bypass_active"])
        self.measure(89, 390)
        self.assertFalse(self.guard.poll()["bypass_active"])
        self.mode.write_bytes(b'{"charge_mode":"desk60"}')
        self.guard.poll()
        (self.gauge / "temp").unlink()
        self.mode.write_bytes(b'{"charge_mode":"travel100"}')
        self.assertFalse(self.guard.poll()["bypass_active"])

    def test_cold_start_and_thermal_stop(self) -> None:
        self.status.write_bytes(b"Not charging\n")
        self.assertEqual(self.guard.poll()["mode"], "bypass")
        self.measure(20, 390)
        self.assertEqual(self.guard.poll()["mode"], "charging")
        self.measure(20, 419)
        self.assertEqual(self.guard.poll()["mode"], "charging")
        self.measure(20, 420)
        self.assertEqual(self.guard.poll()["mode"], "bypass")
        (self.gauge / "temp").write_bytes(b"unavailable")
        self.status.write_bytes(b"Charging")
        self.guard.poll()
        self.assertEqual(self.status.read_bytes(), b"Not charging")
        self.measure(20, 389)
        self.assertEqual(self.guard.poll()["mode"], "charging")

    def test_snapshot_and_dashboard_prefer_gauge(self) -> None:
        other = self.root / "battery"
        other.mkdir()
        (other / "type").write_bytes(b"Battery")
        (other / "capacity").write_bytes(b"10")
        self.measure(65, 357)
        for node, value in {
            "cycle_count": 123, "charge_full": 3210000, "charge_full_design": 4500000,
            "voltage_now": 4000000, "current_now": -500000, "status": "Not charging",
        }.items():
            (self.gauge / node).write_bytes(str(value).encode())
        guard = GUARD.ChargeGuard(self.root, self.snapshot, stop_pct=65, resume_pct=40, mode_path=self.mode)
        with mock.patch.object(GUARD.time, "time", return_value=1234567890):
            guard.poll()
        self.assertEqual(json.loads(self.snapshot.read_bytes()), {
            "enabled": True, "bypass_active": True, "mode": "bypass", "charge_mode": "desk60", "stop_pct": 65,
            "resume_pct": 40, "cycle_count": 123, "health_pct": 71.3, "updated_ts": 1234567890,
        })
        if os.name == "posix":
            self.assertEqual(self.snapshot.stat().st_mode & 0o777, 0o644)
        (self.gauge / "cycle_count").unlink()
        (self.gauge / "charge_full").unlink()
        with mock.patch.object(DASH, "CHARGE_GUARD_JSON", self.snapshot):
            self.assertEqual(DASH.MetricsCollector._battery(self.root), {
                "pct": 65, "temp_c": 35.7, "status": "Not charging", "watts": 2.0,
                "volt_v": 4.0, "curr_a": -0.5, "bypass_active": True, "mode": "bypass",
                "limit_pct": 65, "resume_pct": 40, "cycle_count": 123, "health_pct": 71.3,
            })

    def test_fallback_gauge_discharging_and_missing_fields(self) -> None:
        self.gauge = self.gauge.rename(self.root / "alternate")
        (self.gauge / "type").write_bytes(b"Battery\n")
        (self.gauge / "status").write_bytes(b"Discharging")
        (self.gauge / "cycle_count").write_bytes(b"bad")
        (self.gauge / "power_now").write_bytes(b"-1250000")
        (self.gauge / "charge_full").write_bytes(b"110")
        (self.gauge / "charge_full_design").write_bytes(b"0")
        state = self.guard.poll()
        self.assertEqual(state["mode"], "discharging")
        self.assertFalse(state["bypass_active"])
        self.assertIsNone(state["cycle_count"])
        self.assertIsNone(state["health_pct"])
        (self.gauge / "charge_full_design").write_bytes(b"100")
        self.assertEqual(self.guard.poll()["health_pct"], 100.0)
        self.snapshot.write_bytes(b"{broken")
        bat = DASH.MetricsCollector._battery(self.root, self.snapshot)
        self.assertEqual((bat["pct"], bat["mode"], bat["watts"]), (50, "discharging", -1.25))
        self.assertEqual((bat["limit_pct"], bat["resume_pct"]), (60, 45))
        self.assertFalse(bat["bypass_active"])
        self.assertIsNone(bat["cycle_count"])
        self.assertEqual(bat["health_pct"], 100.0)
        (self.gauge / "status").write_bytes(b"Charging")
        (self.status.parent / "online").write_bytes(b"0")
        self.assertEqual(self.guard.poll()["mode"], "discharging")

    def test_reassert_during_gauge_loss(self) -> None:
        self.measure(60, 300)
        self.guard.poll()
        self.gauge.rename(self.root / "offline")
        self.status.write_bytes(b"Charging")
        with self.assertRaises(FileNotFoundError):
            self.guard.poll()
        self.assertEqual(self.status.read_bytes(), b"Not charging")

    def test_failed_write_preserves_snapshot(self) -> None:
        self.guard.poll()
        old = self.snapshot.read_bytes()
        self.measure(60, 380)
        with mock.patch.object(GUARD.os, "replace", side_effect=OSError), self.assertRaises(OSError):
            self.guard.poll()
        self.assertEqual(self.snapshot.read_bytes(), old)
        self.assertEqual(list(self.snapshot.parent.iterdir()), [self.snapshot])
        self.status.unlink()
        with self.assertRaises(OSError):
            self.guard.poll()
        self.assertEqual(self.snapshot.read_bytes(), old)

    def test_service_config_once_and_loop(self) -> None:
        etc = ROOT / "overlay/etc"
        cfg = etc / "default/munch-charge-guard"
        self.assertNotIn(b"\r", cfg.read_bytes())
        self.assertEqual(MODEM.parse_kv_config(cfg), {
            "CHARGE_STOP_PCT": "60", "CHARGE_RESUME_PCT": "45",
            "CHARGE_MAX_TEMP_C": "42.0", "CHARGE_POLL_SEC": "30",
        })
        service = (etc / "systemd/system/munch-charge-guard.service").read_text(encoding="utf-8")
        for line in (
            "EnvironmentFile=-/etc/default/munch-charge-guard", "RuntimeDirectory=munch-power",
            "RuntimeDirectoryMode=0755", "Restart=always", "RestartSec=5", "WantedBy=multi-user.target",
            "ExecStart=/usr/bin/python3 /usr/local/sbin/munch-charge-guard.py",
        ):
            self.assertIn(line, service.splitlines())
        build = (ROOT / "scripts/build_rootfs.sh").read_text(encoding="utf-8").replace("\\\n", "")
        self.assertRegex(build, r"systemctl enable [^\n]*munch-charge-guard\.service")
        argv = ["guard", "--sysfs-root", str(self.root), "--json-path", str(self.snapshot), "--mode-path", str(self.mode)]
        env = dict(CHARGE_STOP_PCT="55", CHARGE_RESUME_PCT="44", CHARGE_MAX_TEMP_C="35", CHARGE_POLL_SEC="7")
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv + ["--once"]):
            self.assertEqual(GUARD.main(), 0)
            state = json.loads(self.snapshot.read_bytes())
            self.assertEqual((state["stop_pct"], state["resume_pct"], state["mode"]), (55, 44, "bypass"))
        with mock.patch.dict(os.environ, env), mock.patch.object(sys, "argv", argv):
            with mock.patch.object(GUARD.time, "sleep", side_effect=KeyboardInterrupt) as sleep:
                with self.assertRaises(KeyboardInterrupt):
                    GUARD.main()
                sleep.assert_called_once_with(7)


class WebhookTests(unittest.TestCase):
    entry = {"from": "+86123456789", "text": "验证码 864321", "time": "2026-12-28 12:34:56"}
    url = "https://example.invalid/message?token=private-key"

    def test_payloads_auto_and_manual(self) -> None:
        title = "K40S 5G 短信 (+86123456789)"
        bark = {"title": title, "body": "验证码 864321", "group": "K40S-SMS"}
        gotify = {"title": title, "message": "验证码 864321", "priority": 8}
        text = "K40S 5G 短信\nFrom: +86123456789\nTime: 2026-12-28 12:34:56\n验证码 864321"
        tg = "https://api.telegram.org/botsecret/sendMessage"
        generic = "https://example.invalid/hook"
        wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fictional"
        wecom = {"msgtype": "text", "text": {"content": text}}
        for url, expected in (
            (generic, self.entry), ("https://api.day.app/secret", bark),
            ("https://example.invalid/bark/key", bark), (self.url, gotify),
            (wecom_url, wecom), (tg, {"text": text}),
            (tg + "?foo=1&chat_id=%40room", {"text": text, "chat_id": "@room"}),
        ):
            for fmt in ("auto", ""):
                with self.subTest(url=url, fmt=fmt):
                    self.assertEqual(MODEM.build_webhook_payload(url, self.entry, fmt), expected)
        for fmt, expected in (("bark", bark), ("generic", self.entry), ("gotify", gotify), ("wecom", wecom)):
            self.assertEqual(MODEM.build_webhook_payload(tg, self.entry, fmt), expected)
        self.assertEqual(MODEM.build_webhook_payload(generic, self.entry, "telegram", "-42"),
                         {"text": text, "chat_id": "-42"})
        self.assertEqual(MODEM.build_webhook_payload(tg + "?chat_id=12", self.entry, "auto", "-42")["chat_id"], "12")

    def test_configuration_and_async_dispatch(self) -> None:
        cfg = {"SMS_WEBHOOK_URL": self.url, "MUNCH_WEBHOOK_FORMAT": "bark", "MUNCH_WEBHOOK_CHAT_ID": "-12"}
        with (mock.patch.object(MODEM, "parse_kv_config", return_value=cfg),
              mock.patch.object(sys, "argv", ["modem"]), mock.patch.object(MODEM, "ModemDaemon") as daemon,
              mock.patch.dict(os.environ, {}, clear=True)):
            MODEM.main()
            self.assertEqual(daemon.call_args.kwargs["webhook_format"], "bark")
            self.assertEqual(daemon.call_args.kwargs["webhook_chat_id"], "-12")
            os.environ.update(MUNCH_WEBHOOK_FORMAT="telegram", MUNCH_WEBHOOK_CHAT_ID="-99")
            MODEM.main()
            kwargs = daemon.call_args.kwargs
            self.assertEqual(kwargs["webhook_format"], "telegram")
            self.assertEqual(kwargs["webhook_chat_id"], "-99")
        with (mock.patch.object(MODEM, "QrtrRuntime"), mock.patch.object(MODEM.ModemDaemon, "_load_inbox"),
              mock.patch.object(MODEM.threading, "Thread") as worker):
            modem = MODEM.ModemDaemon("auto", 1400, **kwargs)
            modem._notify_webhook_async(self.entry)
            worker.assert_called_once_with(
                target=MODEM.post_webhook, args=(self.url, self.entry, "telegram", "-99"), daemon=True,
            )
            worker.return_value.start.assert_called_once_with()
            modem.webhook_url = ""
            modem._notify_webhook_async(self.entry)
            worker.assert_called_once()

    def test_configuration_validation(self) -> None:
        tg = "https://api.telegram.org/botsecret/sendMessage"
        wecom = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fictional"
        for url, fmt, chat_id in (
            ("", "auto", ""), (self.url, "auto", ""), (wecom, "auto", ""),
            (tg, "auto", "-42"), (tg + "?chat_id=%40room", "auto", ""),
            ("https://example.invalid/hook", "telegram", "42"),
            ("http://127.0.0.1:8080/hook", "generic", ""),
        ):
            with self.subTest(valid=url, fmt=fmt):
                self.assertEqual(MODEM.validate_webhook_config(url, fmt, chat_id), "")
        for url, fmt, chat_id in (
            ("ftp://example.invalid/hook", "auto", ""), ("https:///missing", "auto", ""),
            ("https://example.invalid:99999/hook", "auto", ""), (self.url, "unknown", ""),
            (tg, "auto", ""), ("https://api.telegram.org/botsecret/getMe", "auto", "42"),
            (wecom.split("?", 1)[0], "auto", ""),
        ):
            with self.subTest(invalid=url, fmt=fmt):
                self.assertTrue(MODEM.validate_webhook_config(url, fmt, chat_id))
        service = (ROOT / "overlay/etc/systemd/system/munch-modem-daemon.service").read_text(encoding="utf-8")
        self.assertIn("EnvironmentFile=-/etc/munch-modem.conf", service.splitlines())
        cfg = {"SMS_WEBHOOK_URL": tg, "MUNCH_WEBHOOK_FORMAT": "auto"}
        with (mock.patch.object(MODEM, "parse_kv_config", return_value=cfg),
              mock.patch.object(sys, "argv", ["modem"]), mock.patch.object(MODEM, "ModemDaemon") as daemon,
              mock.patch.object(MODEM, "log") as log, mock.patch.dict(os.environ, {}, clear=True)):
            MODEM.main()
            self.assertEqual(daemon.call_args.kwargs["webhook_url"], "")
            self.assertNotIn("botsecret", str(log.call_args_list))

    def test_transient_failures_then_success(self) -> None:
        response = mock.MagicMock()
        response.__enter__.return_value.status = 204
        opener = mock.Mock(side_effect=[
            urllib.error.URLError("offline"), TimeoutError(),
            urllib.error.HTTPError(self.url, 429, "busy", {}, None), response,
        ])
        delays = []
        self.assertTrue(MODEM.post_webhook(self.url, self.entry, opener=opener, sleep_fn=delays.append))
        self.assertEqual(delays, [1, 2, 4])
        self.assertEqual(opener.call_count, 4)
        for call in opener.call_args_list:
            req = call.args[0]
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.get_header("Content-type"), "application/json")
            self.assertEqual(req.full_url, self.url)
            self.assertEqual(json.loads(req.data), MODEM.build_webhook_payload(self.url, self.entry))
            self.assertGreater(call.kwargs["timeout"], 0)

    def test_retry_limits_and_log_privacy(self) -> None:
        private = f"{self.url} {self.entry['from']} {self.entry['text']}"
        for code in (400, 401, 403, 404, 408, 429, 500, 503, 599, 600):
            error = urllib.error.HTTPError(self.url, code, private, {}, None)
            delays = [1, 2, 4] if code in (429, 500, 503, 599) else []
            with self.subTest(code=code):
                self.check_failure(error, delays)
        self.check_failure(ConnectionResetError(private), [1, 2, 4])
        self.check_failure(ValueError(private), [])
        self.check_failure(FileNotFoundError(private), [])

    def check_failure(self, failure: Exception, expected_delays: list[int]) -> None:
        opener = mock.Mock(side_effect=failure)
        delays = []
        with mock.patch.object(MODEM, "log") as log:
            self.assertFalse(MODEM.post_webhook(self.url, self.entry, opener=opener, sleep_fn=delays.append))
        self.assertEqual(delays, expected_delays)
        self.assertEqual(opener.call_count, 1 + len(expected_delays))
        for secret in ("private-key", self.entry["from"], self.entry["text"]):
            self.assertNotIn(secret, str(log.call_args_list))

    def test_loopback_wecom_end_to_end_retry_and_privacy(self) -> None:
        requests = []
        statuses = [500, 429, 200]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                requests.append((self.path, self.headers.get_content_type(), json.loads(body)))
                self.send_response(statuses[len(requests) - 1])
                self.end_headers()

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}/cgi-bin/webhook/send?key=fictional"
        msg = {"from": "+8613800000000", "text": "【测试】您的验证码为 123456",
               "time": "2027-01-02 12:34:56", "concat": None}
        delays = []
        delivered = threading.Event()
        real_post = MODEM.post_webhook

        def post(*args):
            return real_post(*args, sleep_fn=delays.append)

        def record_log(message: str) -> None:
            if message == "SMS webhook delivered":
                delivered.set()

        try:
            with (mock.patch.object(MODEM, "QrtrRuntime"), mock.patch.object(MODEM.ModemDaemon, "_load_inbox"),
                  mock.patch.object(MODEM.ModemDaemon, "_save_inbox"),
                  mock.patch.object(MODEM, "post_webhook", side_effect=post),
                  mock.patch.object(MODEM, "log", side_effect=record_log) as log):
                modem = MODEM.ModemDaemon("auto", 1400, webhook_url=url, webhook_format="wecom")
                self.assertTrue(modem._record_sms(msg, "fictional-loopback-test"))
                self.assertTrue(delivered.wait(5))
                logs = str(log.call_args_list)
                expected = MODEM.build_webhook_payload(url, modem.inbox[0], "wecom")
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(delays, [1, 2])
        self.assertEqual(len(requests), 3)
        for path, content_type, payload in requests:
            self.assertEqual(path, "/cgi-bin/webhook/send?key=fictional")
            self.assertEqual(content_type, "application/json")
            self.assertEqual(payload, expected)
        self.assertEqual(expected["msgtype"], "text")
        self.assertIn("【测试】您的验证码为 123456", expected["text"]["content"])
        for private in (msg["from"], msg["text"], url):
            self.assertNotIn(private, logs)


class BypassPatchTests(unittest.TestCase):
    def test_smb5_patch_counts_and_application(self):
        path = next((ROOT / "patches/device").glob("0177-*.patch"))
        source = path.read_text(encoding="utf-8")
        added = "\n".join(line[1:] for line in source.splitlines() if line.startswith("+"))
        for text in ("CHGR_CFG2", "CHG_EN_SRC_BIT | CHG_EN_POLARITY_BIT", "CHARGING_ENABLE_CMD_BIT, 0",
                     "WRITE_ONCE(chip->user_charging_disabled, true)", "WRITE_ONCE(chip->user_charging_disabled, false)",
                     "zone->fcc_ua && !READ_ONCE(chip->user_charging_disabled)", "POWER_SUPPLY_STATUS_NOT_CHARGING",
                     "chip->gen == SMB5", "power_supply_changed(chip->gauge)", "return -EINVAL;"):
            self.assertIn(text, added)
        self.assertEqual(added.count("USBIN_SUSPEND_BIT"), 2)
        self.assertEqual(added.count("USBIN_SUSPEND_BIT, 0)"), 2)
        # Rebuild the old hunk contexts at their exact offsets even on CI without a kernel checkout.
        old = []
        hunks = re.split(r"(?m)^@@ ", source.split("\n-- \n")[0])[1:]
        self.assertTrue(hunks)
        delta = 0
        for hunk in hunks:
            header, *lines = hunk.splitlines()
            start, before, dest, after = map(int, re.match(r"-(\d+),(\d+) \+(\d+),(\d+) @@", header).groups())
            self.assertEqual(dest, start + delta)
            delta += after - before
            context = [line[1:] for line in lines if line.startswith((" ", "-"))]
            self.assertEqual(len(context), before)
            self.assertEqual(sum(line.startswith((" ", "+")) for line in lines), after)
            old.extend([""] * (start - 1 - len(old)))
            old.extend(context)
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "drivers/power/supply/qcom_smbx.c"
            target.parent.mkdir(parents=True)
            target.write_bytes(("\n".join(old) + "\n").encode())
            check = subprocess.run(["git", "apply", "--check", "--verbose", "--whitespace=error", str(path)],
                                   cwd=td, capture_output=True, check=True)
            self.assertNotIn(b"offset", check.stderr.lower())


class HelperTests(unittest.TestCase):
    def test_usb_ctl_command_and_failure(self):
        with tempfile.TemporaryDirectory() as td:
            hw = HELPER.Hardware(Path(td))
            hw.root = Path("/")
            ctl = "/usr/local/bin/munch-usb-ctl"
            with (mock.patch.object(HELPER.os, "access", return_value=True),
                  mock.patch.object(HELPER.subprocess, "run") as run):
                for value in (True, False):
                    hw.apply({"usb_tethering": value})
                    run.assert_called_with([ctl, "tethering", "on" if value else "off"], check=True, timeout=10)
                run.side_effect = subprocess.TimeoutExpired(ctl, 10)
                with self.assertRaises(OSError):
                    hw.apply({"usb_tethering": True})
                self.assertFalse(hw.usb_status.exists())

    def test_hardware_modes_and_push_loopback(self):
        HELPER._self_test()
        PUSH.self_test()

    def test_frequency_fallback_and_shared_guard(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hw = HELPER.Hardware(root)
            cpu = root / "sys/devices/system/cpu/cpufreq"
            for n in (0, 4, 7):
                policy = cpu / f"policy{n}"
                policy.mkdir(parents=True)
                (policy / "cpuinfo_max_freq").write_bytes(b"3000000")
            hw.apply({"perf_mode": "powersave"})
            self.assertEqual([int((cpu / f"policy{n}/scaling_max_freq").read_bytes()) for n in (0, 4, 7)],
                             [3000000, 1996800, 1478400])
            gauge = hw.guard.root / "bq27z561-0"
            gauge.mkdir(parents=True)
            charger = hw.guard.root / "pm8150b-charger/status"
            charger.parent.mkdir()
            charger.write_bytes(b"Charging")
            (gauge / "capacity").write_bytes(b"98")
            (gauge / "temp").write_bytes(b"350")
            service = GUARD.ChargeGuard(hw.guard.root, hw.guard.json_path, mode_path=hw.guard.mode_path)
            self.assertTrue(service.poll()["bypass_active"])
            hw.apply({"charge_mode": "travel100"})
            self.assertFalse(service.poll()["bypass_active"])
            self.assertEqual(charger.read_bytes(), b"Charging")
            hw.apply({"charge_mode": "desk60"})
            self.assertTrue(service.poll()["bypass_active"])
            self.assertEqual(charger.read_bytes(), b"Not charging")

    def test_service_isolation(self):
        units = ROOT / "overlay/etc/systemd/system"
        dash = (units / "munch-dashboard.service").read_text(encoding="utf-8")
        for entry in ("User=munch-dash", "Wants=munch-control-helper.service", "NoNewPrivileges=yes",
                      "ProtectSystem=strict", "PrivateTmp=yes"):
            self.assertIn(entry, dash)
        helper = (units / "munch-control-helper.service").read_text(encoding="utf-8")
        for entry in ("User=root", "RuntimeDirectory=munch-control", "RuntimeDirectoryMode=0755",
                      "RestrictAddressFamilies=AF_UNIX"):
            self.assertIn(entry, helper)
        self.assertIn("munch-control-helper.service", (ROOT / "scripts/build_rootfs.sh").read_text(encoding="utf-8"))

    def test_unix_socket_whitelist(self):
        with tempfile.TemporaryDirectory() as td:
            hw = HELPER.Hardware(Path(td))
            path = str(Path(td) / "control.sock")
            family = getattr(socket, "AF_UNIX", 1)
            with socket.socket(family) as server:
                if os.name == "nt":
                    # CPython on Windows lacks AF_UNIX address conversion. Use native Winsock.
                    ws = ctypes.windll.ws2_32
                    addr = struct.pack("<H", family) + os.fsencode(path) + b"\0"
                    self.assertEqual(ws.bind(ctypes.c_size_t(server.fileno()), addr, len(addr)), 0)
                    ws.accept.restype = ctypes.c_size_t
                else:
                    server.bind(path)
                server.listen()
                for fields, ok in [({"torch": True}, True), ({"command": "id"}, False),
                                   ({"usb_tethering": True}, True), ({"usb_tethering": 1}, False),
                                   ({"always_on": True}, False), ({"torch": 1}, False)]:
                    with socket.socket(family) as client:
                        if os.name == "nt":
                            self.assertEqual(ws.connect(ctypes.c_size_t(client.fileno()), addr, len(addr)), 0)
                            fd = ws.accept(ctypes.c_size_t(server.fileno()), None, None)
                            peer = socket.socket(family, fileno=fd)
                        else:
                            client.connect(path)
                            peer, _ = server.accept()
                        client.settimeout(2)
                        client.sendall(json.dumps(fields).encode() + b"\n")
                        hw.handle(peer)
                        result = DASH.control.receive(client)
                        self.assertIs(result["ok"], ok)
                        if ok:
                            self.assertFalse(result["control"]["torch_supported"])
            if os.name == "posix":
                self.assertEqual(hw.state_path.stat().st_mode & 0o777, 0o644)


class DashboardControlTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        self.hw = HELPER.Hardware(root)
        self.enterContext(mock.patch.object(DASH, "USB_STATUS_JSON", self.hw.usb_status))
        self.enterContext(mock.patch.object(DASH, "STATE_HUB_JSON", root / "hub.json"))
        self.enterContext(mock.patch.object(DASH.control, "STATE_PATH", self.hw.state_path))
        self.request = self.enterContext(mock.patch.object(DASH.control, "request", side_effect=self.hw.apply))
        self.enterContext(mock.patch.object(DASH.ScreenGuard, "_find_backlight", return_value=None))
        guard = DASH.ScreenGuard(root / "screen")
        handler = DASH.make_handler(guard, DASH.MetricsCollector(), lambda: "auth", GTASKS.GTasksEngine(root))
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.url = f"http://127.0.0.1:{srv.server_port}"
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        threading.Thread(target=srv.serve_forever, args=(0.03,), daemon=True).start()

    def call(self, path, body=None, status=200, **headers):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + "/api/" + path, data, {"Content-Type": "application/json", **headers})
        try:
            response = urllib.request.urlopen(req, timeout=4)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            self.assertEqual(response.code, status)
            self.assertEqual(response.headers.get_content_type(), "application/json")
            return json.loads(response.read())

    def test_auth_validation_and_snapshot(self):
        for endpoint in ("control", "hub", "gtasks"):
            for origin in ("https://evil.invalid", self.url + "@example.com", "http://localhost:8888"):
                self.call(endpoint, {}, 401, Origin=origin)
            self.call(endpoint, [], 401, **{"Sec-Fetch-Site": "cross-site"})
            with mock.patch.object(DASH, "is_loopback_addr", return_value=False):
                self.call(endpoint, {}, 401)
                self.call(endpoint, {}, 401, Authorization="Bearer wrong")
            self.call(endpoint, [], 400)
        for invalid in ({"brightness_pct": 4}, {"brightness_pct": 101}, {"brightness_pct": 5.5},
                        {"charge_mode": []}, {"perf_mode": "turbo"}, {"torch": "yes"}, {"sleep_now": 1},
                        {"always_on": False, "unknown": "x"}, {"torch": True, "charge_mode": "invalid"}):
            self.call("control", invalid, 400)
        self.request.assert_not_called()
        result = self.call("control", {"brightness_pct": 65, "torch": True, "flipped": True,
                                       "always_on": True}, Origin=self.url)
        self.assertEqual(result, {"ok": True, "control": {
            "brightness_pct": 65, "perf_mode": "balanced", "charge_mode": "desk60", "torch": False,
            "torch_supported": False, "usb_tethering": False, "flipped": True, "always_on": True,
        }})
        self.assertEqual(self.call("stats")["control"], result["control"])
        with mock.patch.object(DASH, "is_loopback_addr", return_value=False):
            result = self.call("control", {"sleep_now": True}, Authorization="Bearer auth")
        self.assertFalse(result["control"]["always_on"])
        self.assertFalse(self.call("stats")["screen"]["awake"])

    def test_usb_control_and_stats(self):
        for invalid in ("on", None, 1, [], 0):
            self.call("control", {"usb_tethering": invalid}, 400)
        self.request.assert_not_called()
        stats = self.call("stats")
        self.assertEqual(stats["usb_net"], {
            "iface": "usb0", "mode": "routerless", "tethering": False, "os_desc": True,
            "compatible_id": "WINNCM", "txqueuelen": 2000, "qdisc": "fq", "rps_cpus": "70",
        })
        HELPER.power.publish(self.hw.usb_status, {"txqueuelen": 3210})
        for enabled, role in ((True, "USB 5G 共享 NAT"), (False, "WINNCM · 免抢网关")):
            control = self.call("control", {"usb_tethering": enabled})["control"]
            self.assertIs(control["usb_tethering"], enabled)
            stats = self.call("stats")
            self.assertEqual(stats["control"], control)
            self.assertIs(stats["usb_net"]["tethering"], enabled)
            self.assertEqual(stats["usb_net"]["txqueuelen"], 3210)
            card = next(c for c in stats["net_details"]["main"] if c["iface"] == "usb0")
            self.assertEqual(card["role"], role)
            self.assertIn(role, card["extra"])
            self.assertIs(HELPER.power.read_object(self.hw.usb_state)["tethering"], enabled)
            collector = DASH.MetricsCollector()
            collector.cached_ifmeta = {"enx0": {"oper": "UP"}, "usb0": {"oper": "UP"}}
            details = collector._build_net_details({"enx0": (1, 2), "usb0": (3, 4)}, "")
            self.assertEqual(details["main"][2]["iface"], "usb0")
            self.assertIn(role, details["main"][2]["status"])
            self.assertIn(role, details["main"][2]["linkInfo"])

    def test_tasks_http_authorization_and_validation(self):
        add = {"action": "add_task", "title": "local"}
        with mock.patch.object(DASH, "is_loopback_addr", return_value=False):
            self.assertEqual(self.call("gtasks", add, 401), {"error": "Bearer token required"})
            self.call("gtasks", {"action": "bridge_sync", "pull_only": True}, 401, Authorization="Bearer wrong")
            self.assertEqual(self.call("gtasks")["tasks"], [])
            state = self.call("gtasks", add, Authorization="Bearer auth")
        self.assertEqual(self.call("gtasks?read=1"), state)
        self.assertEqual(state["status"]["pending_ops"], 1)
        self.call("gtasks", {"action": "add_task", "title": ""}, 400)
        self.call("gtasks", {"action": "unknown"}, 400)
        login = self.call("gtasks", {"action": "build_auth_url", "client_id": "desktop-id",
                                     "client_secret": "private-123"}, Origin=self.url)
        self.assertIn("auth_url", login)
        for response in (login, self.call("gtasks"), self.call("gtasks", {"action": "bridge_sync"})):
            for secret in (*GTASKS.PRIVATE_KEYS, "private-123"):
                self.assertNotIn(secret, json.dumps(response))

    def test_companion_to_dashboard(self):
        folder = DASH.STATE_HUB_JSON.parent
        media = folder / "player.json"
        media.write_bytes(b'{"title":"Demo","position_sec":2.5,"playing":false}')
        self.call("hub", {"profile": {"name": "local"}, "events": []})
        with mock.patch.object(DASH, "STATE_CUSTOM_JSON", folder / "custom.json"):
            self.assertEqual(PUSH.main(["--once", "--token", "auth", "--url", self.url,
                                        "--media-file", str(media), "--cover", "/static/wallpaper.png"]), 0)
            self.assertEqual(len(self.call("stats")["custom"]), 3)
        state = self.call("hub")
        self.assertEqual(state["profile"]["name"], "local")
        self.assertEqual(state["events"], [])
        self.assertEqual(state["player"]["source"], "host")
        self.assertEqual(state["player"]["position_sec"], 2.5)
        self.assertEqual(state["player"]["cover"], "/static/wallpaper.png")

    def test_partial_hub(self):
        default = self.call("hub", Origin="http://example.invalid")
        self.assertEqual(default["profile"]["name"], "Lucy")
        event = {"id": "test", "title": "Demo", "date": "2027-02-01", "tag": "Lab"}
        before = self.call("hub", {"profile": {"status": "<b>text</b>", "name": "x"*500}, "events": [event]},
                           Origin=self.url)
        self.assertEqual(len(before["profile"]["name"]), 160)
        self.assertEqual(before["profile"]["status"], "<b>text</b>")
        with mock.patch.object(DASH, "is_loopback_addr", return_value=False):
            result = self.call("hub", {"player": {"source": "host", "title": "Live", "lrc": "歌词"}},
                               Authorization="Bearer auth")
        self.assertEqual(result["profile"], before["profile"])
        self.assertEqual(result["events"], [event])
        self.assertEqual(result["player"]["title"], "Live")
        self.assertGreater(result["updated_ts"], 0)
        for bad in ({"profile": []}, {"events": [1]}, {"events": [event | {"date": "2027-02-29"}]},
                    {"player": {"playing": 1}}, {"player": {"position_sec": -1}}, {"profile": {"tags": [False]}}):
            self.call("hub", bad, 400)
        self.assertEqual(self.call("hub"), result)
        DASH.STATE_HUB_JSON.write_bytes(b"{broken")
        self.assertEqual(self.call("hub"), default)


class KioskTests(unittest.TestCase):
    script = (ROOT / "overlay/usr/local/sbin/munch-kiosk-launch.sh").read_text(encoding="utf-8")

    def test_manual_and_idle_sleep_ignore_noise(self):
        with (tempfile.TemporaryDirectory() as td,
              mock.patch.object(DASH.ScreenGuard, "_find_backlight", return_value=None),
              mock.patch.object(DASH.time, "monotonic", return_value=10.0) as clock):
            guard = DASH.ScreenGuard(Path(td) / "state")
            for manual, now in ((True, 12.0), (False, 100.0)):
                clock.return_value = now
                last = guard.last_active
                if manual:
                    guard.set_state(sleep_now=True)
                else:
                    with (mock.patch.object(DASH.time, "sleep", side_effect=[None, KeyboardInterrupt()]),
                          self.assertRaises(KeyboardInterrupt)):
                        guard._idle_loop()
                self.assertEqual(guard.slept_at, now)
                guard.wake_event.clear()
                with mock.patch.object(guard, "_apply_panel_state") as panel:
                    for delta in (0, 0.1, 1.499):
                        clock.return_value = now + delta
                        self.assertFalse(guard.touch_wake())
                        self.assertFalse(guard.is_awake)
                        self.assertFalse(guard.wake_event.is_set())
                        self.assertEqual(guard.last_active, last)
                    panel.assert_not_called()
                    clock.return_value = now + 1.5
                    self.assertTrue(guard.touch_wake())
                    self.assertTrue(guard.wake_event.is_set())
                    self.assertFalse(guard.touch_wake())
                    panel.assert_called_once()
                    self.assertEqual(guard.last_active, now + 1.5)

    def test_chromium_first_and_display_guard(self):
        script = self.script
        self.assertLess(script.index("command -v chromium "), script.index("command -v chromium-browser "))
        self.assertLess(script.index("command -v chromium-browser "), script.index("command -v cog "))
        for token in ("MUNCH_KIOSK_BROWSER", "MUNCH_KIOSK_NO_INPUT:-0", "WLR_NO_HARDWARE_CURSORS=1",
                      "MUNCH_WEBKIT_DISABLE_DMABUF:-0", "--user-data-dir=", "--kiosk", "--no-first-run",
                      "--no-default-browser-check", "--noerrdialogs", "--disable-infobars", "--disable-translate",
                      "--disable-session-crashed-bubble", "--overscroll-history-navigation=0",
                      "--check-for-update-interval=31536000", "--ozone-platform=wayland",
                      "--enable-features=UseOzonePlatform", "--autoplay-policy=no-user-gesture-required",
                      "--ignore-gpu-blocklist", "--enable-gpu-rasterization", "--enable-zero-copy",
                      "--disable-gpu-driver-bug-workarounds", "--disable-gpu", "sleep 2",
                      "date +%s", "NOW - LAST_CHANGE", "-ge 2", "LAST_FLIP", "LAST_AWAKE"):
            self.assertIn(token, script)
        self.assertIn("chromium chromium-sandbox", (ROOT / "scripts/build_rootfs.sh").read_text(encoding="utf-8"))

    def shell(self):
        shell = shutil.which("sh")
        if not shell and os.name == "nt":
            shell = Path(shutil.which("git")).parents[1] / "bin/sh.exe"
        if not shell or not Path(shell).exists():
            self.skipTest("POSIX shell unavailable")
        return str(shell)

    def test_browser_launch_with_mock_render_node(self):
        shell = self.shell()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            def shim(name, code):
                path = root / name
                path.write_bytes(("#!/bin/sh\n" + code + "\n").encode())
                path.chmod(0o755)

            def launch(browser="auto", no_input="0", code=0):
                env = dict(os.environ, MUNCH_KIOSK_BROWSER=browser, MUNCH_KIOSK_NO_INPUT=no_input,
                           MUNCH_WEBKIT_DISABLE_DMABUF="", WLR_LIBINPUT_NO_DEVICES="1")
                proc = subprocess.run([shell, "./kiosk"], env=env, cwd=td, capture_output=True,
                                      text=True, timeout=10)
                self.assertEqual(proc.returncode, code, proc.stderr)
                return proc.stdout

            shim("kiosk", 'PATH="$PWD"\nexport PATH\n' + self.script.replace("/dev/dri/renderD128", "./render"))
            shim("cage", 'shift 2\nexec "$@"')
            shim("sleep", 'echo "sleep $1"')
            shim("curl", "exit 0")
            for name in ("chromium", "chromium-browser", "cog"):
                shim(name, 'echo "${0##*/} input=${WLR_LIBINPUT_NO_DEVICES:-0} '
                           'dma=${WEBKIT_DISABLE_DMABUF_RENDERER:-unset} $*"')
            (root / "render").touch()
            gpu = launch()
            self.assertIn("chromium input=0", gpu)
            self.assertIn("--enable-zero-copy", gpu)
            self.assertNotIn("--disable-gpu ", gpu)
            self.assertIn("cog input=1 dma=0", launch("cog", "1", code=1))
            (root / "render").unlink()
            (root / "chromium").unlink()
            software = launch()
            self.assertIn("chromium-browser input=0", software)
            self.assertIn("--disable-gpu ", software)
            self.assertNotIn("--enable-zero-copy", software)
            (root / "chromium-browser").unlink()
            fallback = launch(code=1)
            self.assertIn("cog input=0 dma=1", fallback)
            self.assertTrue(fallback.endswith("sleep 2\n"))

    def test_display_actions_coalesce_pending_changes(self):
        shell = self.shell()
        functions = self.script.split("run_browser()")[0].replace("/run/munch-dashboard/state", "state")
        # The shell sees the same request multiple times, as on a 0.5 s poll.
        harness = """
tick=-1
sleep() {
  tick=$((tick + 1))
  case $tick in
    0) ;;
    1|2|3|4) echo '0 0 1' >state ;;
    5|6) echo '1 1 1' >state ;;
    7|8|9) echo '1 0 1' >state ;;
    10) echo '0 0 0' >state ;;
    *) return 1 ;;
  esac
}
date() { echo $((tick / 2)); }
wlr-randr() {
  if [ "$#" = 0 ]; then echo 'DSI-1 connected'; else echo "$tick $*"; fi
}
wlopm() { echo "$tick $*"; }
sync_display
"""
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run([shell, "-s"], cwd=td, input=functions + harness,
                                  capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.splitlines(), [
            "0 --output DSI-1 --transform 90", "4 --off *", "8 --on *",
        ])


class GoogleTasksTests(unittest.TestCase):
    secrets = ("secret-private-123", "refresh-private-456", "access-private-789")
    lists = [{"id": "@default", "title": "我的任务"}, {"id": "work", "title": "Work"}]

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.engine = GTASKS.GTasksEngine(self.root)
        self.open = self.enterContext(mock.patch.object(urllib.request, "build_opener"))
        self.network = self.open.return_value.open
        self.network.side_effect = AssertionError("unexpected network access")

    def safe(self, result):
        for value in (*GTASKS.PRIVATE_KEYS, *self.secrets, "proxy-password"):
            self.assertNotIn(value, json.dumps(result))
        return result

    def act(self, action, **params):
        result = self.safe(self.engine.handle_action({"action": action, **params}))
        self.assertTrue(result["ok"])
        self.assertEqual(self.safe(self.engine.get_state()), {k: result[k] for k in ("ok", "status", "lists", "tasks")})
        return result

    def respond(self, *responses):
        self.network.side_effect = [
            io.BytesIO(json.dumps(r).encode() if r is not None else b"") if not isinstance(r, Exception) else r
            for r in responses
        ]

    def test_offline_crud_restart_and_list_scope(self):
        initial = self.act("sync")
        self.assertEqual(initial["status"], {
            "configured": False, "connected": False, "mode": "offline", "account_hint": "",
            "client_id_hint": "", "proxy_url": "", "active_list_id": "@default",
            "last_sync_ts": 0, "sync_error": "", "pending_ops": 0,
        })
        self.assertEqual(initial["lists"], self.lists[:1])
        task = self.act("add_task", title="  预约  ", due="2028-02-29")["tasks"][0]
        self.assertEqual(task["title"], "预约")
        self.assertEqual(task["notes"], "")
        self.assertFalse(task["completed"])
        self.assertGreater(task["updated_ts"], 0)
        self.engine = GTASKS.GTasksEngine(self.root)
        updated = self.act("update_task", id=task["id"], title="预约体检", notes="上午", due="")["tasks"][0]
        self.assertEqual((updated["title"], updated["notes"], updated["due"]), ("预约体检", "上午", ""))
        self.assertTrue(self.act("toggle_task", id=task["id"])["tasks"][0]["completed"])
        self.act("select_list", list_id="work")
        work = self.act("add_task", title="x" * 200)["tasks"][1]
        self.assertEqual(work["list_id"], "work")
        self.act("toggle_task", id=work["id"], completed=True)
        self.assertEqual(self.act("clear_completed")["tasks"][0]["id"], task["id"])
        self.assertEqual(self.act("delete_task", list_id="@default", id=task["id"])["tasks"], [])
        result = self.act("bridge_sync", pull_only=True)
        self.assertEqual(result["status"]["pending_ops"], 7)
        self.assertEqual([op["action"] for op in result["pending_ops"]], [
            "add_task", "update_task", "toggle_task", "add_task", "toggle_task", "clear_completed", "delete_task",
        ])
        self.assertEqual(len({op["op_id"] for op in result["pending_ops"]}), 7)
        self.assertEqual(self.act("sync")["status"]["pending_ops"], 7)
        self.network.assert_not_called()

    def test_validation_is_atomic(self):
        before = self.act("add_task", title="test")
        task_id = before["tasks"][0]["id"]
        for body in (
            [], {}, {"action": []}, {"action": "select_list"}, {"action": "add_task", "title": " "},
            {"action": "add_task", "title": "x" * 201}, {"action": "add_task", "title": 1},
            {"action": "add_task", "title": "test", "due": "2027-02-29"},
            {"action": "update_task", "id": task_id, "due": "20270102"},
            {"action": "update_task", "id": task_id, "notes": []},
            {"action": "toggle_task", "id": task_id, "completed": 1},
            {"action": "delete_task", "id": task_id, "list_id": "work"},
            {"action": "bridge_sync", "ack_ops": True}, {"action": "bridge_sync", "ack_ops": 2},
            {"action": "bridge_sync", "ack_ops": 1, "snapshot": {"lists": [], "tasks": [1]}},
            {"action": "build_auth_url", "client_id": "id", "proxy_url": "file:///" + self.secrets[0]},
            {"action": "configure_oauth", "client_id": "id", "code": "http://localhost/callback?error=denied"},
        ):
            with self.subTest(body=body), self.assertRaises(ValueError) as ctx:
                self.engine.handle_action(body)
            self.safe(str(ctx.exception))
            self.assertEqual(self.engine.get_state(), before)
        with mock.patch.object(GTASKS.os, "replace", side_effect=OSError()), self.assertRaises(OSError):
            self.act("delete_task", id=task_id)
        self.assertEqual(self.engine.get_state(), before)
        self.assertEqual(list(self.root.iterdir()), [self.engine.cache_path])

    def test_code_callback_proxy_pagination_and_disconnect(self):
        secret, refresh, access = self.secrets
        proxy = "http://proxy-user:proxy-password@127.0.0.1:7890"
        auth = self.act("build_auth_url", client_id="desktop-id", client_secret=secret, proxy_url=proxy)
        parsed = urlsplit(auth["auth_url"])
        self.assertEqual(parsed.hostname, "accounts.google.com")
        params = parse_qs(parsed.query)
        self.assertEqual(params["redirect_uri"], [GTASKS.DEFAULT_REDIRECT])
        self.assertEqual(params["scope"], ["https://www.googleapis.com/auth/tasks"])
        self.assertEqual(params["access_type"], ["offline"])
        self.assertEqual(params["prompt"], ["consent"])
        self.assertEqual(auth["status"]["proxy_url"], "http://127.0.0.1:7890")
        self.respond(
            {"refresh_token": refresh, "access_token": access, "expires_in": 3600},
            {"items": self.lists[:1], "nextPageToken": "page+2"}, {"items": self.lists[1:]},
            {"items": [{"id": "gone", "deleted": True}, {"id": "hidden", "hidden": True}], "nextPageToken": "more"},
            {"items": [{"id": "a", "title": "阅读", "due": "2027-01-02T00:00:00Z", "notes": access,
                        "status": "completed", "updated": "2027-01-01T00:00:00.000Z", "refresh_token": refresh}]},
            {"items": [{"id": "b", "title": "work"}]},
        )
        result = self.act("configure_oauth", code=GTASKS.DEFAULT_REDIRECT + "?code=4%2Fab%2Bc&scope=x",
                          account_hint="sample " + secret)
        self.assertEqual(self.open.call_args.args[0].proxies, {"https": proxy})
        requests = [c.args[0] for c in self.network.call_args_list]
        self.assertEqual(requests[0].full_url, GTASKS.TOKEN_URL)
        form = parse_qs(requests[0].data.decode())
        self.assertEqual(form["code"], ["4/ab+c"])
        self.assertEqual(form["client_secret"], [secret])
        self.assertEqual(form["grant_type"], ["authorization_code"])
        self.assertTrue(all(r.get_header("Authorization") == "Bearer " + access for r in requests[1:]))
        self.assertIn("pageToken=page%2B2", requests[2].full_url)
        self.assertIn("pageToken=more", requests[4].full_url)
        self.assertIn("/lists/work/tasks", requests[5].full_url)
        self.assertEqual(result["lists"], self.lists)
        self.assertEqual([t["id"] for t in result["tasks"]], ["a", "b"])
        self.assertEqual(result["tasks"][0]["due"], "2027-01-02")
        self.assertTrue(result["tasks"][0]["completed"])
        self.assertEqual(result["status"]["mode"], "google")
        self.assertTrue(result["status"]["connected"] and result["status"]["configured"])
        self.assertGreater(result["status"]["last_sync_ts"], 0)
        self.assertEqual(GTASKS.read_private(self.engine.auth_path)["refresh_token"], refresh)
        self.safe(GTASKS.read_private(self.engine.cache_path))
        if os.name == "posix":
            for path in (self.engine.auth_path, self.engine.cache_path):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        offline = self.act("disconnect")
        self.assertFalse(self.engine.auth_path.exists())
        self.assertFalse(offline["status"]["configured"] or offline["status"]["connected"])
        self.assertEqual(offline["status"]["mode"], "offline")
        self.assertEqual(offline["tasks"], result["tasks"])

    def test_partial_failure_remaps_ids_and_retries_only_unconfirmed(self):
        secret, refresh, access = self.secrets
        task_id = self.act("add_task", title="first", due="2027-01-01")["tasks"][0]["id"]
        self.act("toggle_task", id=task_id)
        self.act("update_task", id=task_id, notes="edit", due="")
        self.respond({"access_token": access}, {"id": "r/1"}, OSError(" ".join(self.secrets)))
        failed = self.act("configure_oauth", client_id="id", client_secret=secret, refresh_token=refresh)
        self.assertEqual(parse_qs(self.network.call_args_list[0].args[0].data.decode())["refresh_token"], [refresh])
        inserted = self.network.call_args_list[1].args[0]
        self.assertEqual(inserted.get_method(), "POST")
        self.assertEqual(json.loads(inserted.data)["due"], "2027-01-01T00:00:00.000Z")
        self.assertEqual(failed["tasks"][0]["id"], "r/1")
        self.assertTrue(failed["status"]["sync_error"])
        self.assertFalse(failed["status"]["connected"])
        self.assertEqual(failed["status"]["pending_ops"], 2)
        self.engine = GTASKS.GTasksEngine(self.root)
        self.respond(OSError(" ".join(self.secrets)))
        queued = self.act("add_task", title="second")
        self.assertEqual(queued["status"]["pending_ops"], 3)
        self.assertEqual(len(queued["tasks"]), 2)
        self.network.reset_mock()
        self.respond({}, {}, {"id": "r2"}, {"items": self.lists[:1]},
                     {"items": [{"id": "r/1", "title": "first", "notes": "edit", "status": "completed"},
                                {"id": "r2", "title": "second"}]})
        synced = self.act("sync")
        requests = [c.args[0] for c in self.network.call_args_list]
        self.assertEqual([r.get_method() for r in requests], ["PATCH", "PATCH", "POST", "GET", "GET"])
        self.assertTrue(requests[0].full_url.endswith("/tasks/r%2F1"))
        self.assertEqual(json.loads(requests[0].data), {"status": "completed"})
        self.assertEqual(json.loads(requests[1].data), {"notes": "edit", "due": None})
        self.assertEqual(synced["status"]["pending_ops"], 0)
        self.assertEqual(synced["status"]["sync_error"], "")
        self.assertEqual([t["id"] for t in synced["tasks"]], ["r/1", "r2"])

    def test_empty_page_and_invalid_timestamp_cannot_wipe_cache(self):
        _, refresh, access = self.secrets
        self.respond({"access_token": access}, {"items": self.lists[:1]},
                     {"items": [{"id": "a", "title": "keep"}]})
        initial = self.act("configure_oauth", client_id="desktop", refresh_token=refresh)
        for bad in (None, {"items": [{"id": "a", "updated": 123}]}):
            self.respond({"items": self.lists[:1]}, bad)
            after = self.act("sync")
            self.assertTrue(after["status"]["sync_error"])
            self.assertEqual(after["tasks"], initial["tasks"])

    def test_optimistic_cache_read_during_failed_upload(self):
        self.respond({"access_token": self.secrets[2]}, {"items": self.lists[:1]}, {})
        self.act("configure_oauth", client_id="desktop", refresh_token=self.secrets[1])

        def inspect(request, timeout):
            visible = self.engine.get_state()
            self.assertEqual(visible["tasks"][0]["title"], "immediate")
            self.assertEqual(visible["status"]["pending_ops"], 1)
            raise TimeoutError("network offline")

        self.network.side_effect = inspect
        result = self.act("add_task", title="immediate")
        self.assertEqual(result["status"]["pending_ops"], 1)
        self.assertTrue(result["status"]["sync_error"])

    def test_plain_code_401_refresh_delete_and_clear(self):
        _, refresh, access = self.secrets
        self.respond({"access_token": access, "refresh_token": refresh}, {"items": self.lists[:1]},
                     {"items": [{"id": "a", "title": "test"}]})
        self.act("configure_oauth", client_id="id", code="raw-code", redirect_uri="http://localhost:1234/ok")
        form = parse_qs(self.network.call_args_list[0].args[0].data.decode())
        self.assertEqual(form["code"], ["raw-code"])
        self.assertEqual(form["redirect_uri"], ["http://localhost:1234/ok"])
        self.respond(urllib.error.HTTPError("", 401, "expired", {}, None), {"access_token": "new-access"},
                     None, {"items": self.lists[:1]}, {})
        self.assertEqual(self.act("delete_task", id="a")["tasks"], [])
        delete = self.network.call_args_list[-3].args[0]
        self.assertEqual(delete.get_method(), "DELETE")
        self.assertEqual(delete.get_header("Authorization"), "Bearer new-access")
        self.respond(None, {"items": self.lists[:1]}, {})
        self.act("clear_completed")
        clear = self.network.call_args_list[-3].args[0]
        self.assertEqual(clear.get_method(), "POST")
        self.assertTrue(clear.full_url.endswith("/lists/@default/clear"))
        self.assertIsNone(clear.data)

    def test_bridge_merges_edits_during_upload_and_rejects_stale_ack(self):
        task = self.act("add_task", title="one")["tasks"][0]
        op = self.act("bridge_sync", pull_only=True)["pending_ops"][0]
        self.act("update_task", id=task["id"], notes="newer")
        other = self.act("add_task", title="second")["tasks"][1]
        remote = {**task, "id": "google-id", "title": "renamed online"}
        result = self.act("bridge_sync", snapshot={"lists": self.lists, "tasks": [remote], "account_hint": "A"},
                          ack_ops=1, op_ids=[op["op_id"]], id_map={task["id"]: "google-id"})
        self.assertEqual(result["status"]["mode"], "bridge")
        self.assertTrue(result["status"]["connected"])
        self.assertEqual(result["status"]["pending_ops"], 2)
        self.assertEqual(result["tasks"][0]["title"], "renamed online")
        self.assertEqual(result["tasks"][0]["notes"], "newer")
        self.assertEqual(result["tasks"][1], other)
        with self.assertRaises(ValueError):
            self.act("bridge_sync", ack_ops=1, op_ids=[op["op_id"]])
        self.assertEqual(self.act("bridge_sync", pull_only=True)["pending_ops"][0]["id"], "google-id")
        self.assertEqual(self.act("disconnect")["tasks"], result["tasks"])
        self.assertEqual(self.act("sync")["status"]["pending_ops"], 2)

    def test_google_and_usb_opener_separation(self):
        BRIDGE.Dashboard("http://127.0.0.1:8765", "dummy")
        self.assertEqual(self.open.call_args.args[0].proxies, {})
        GTASKS.GoogleTasksClient({}, self.engine.auth_path)
        self.assertFalse(any(isinstance(h, urllib.request.ProxyHandler) for h in self.open.call_args.args))
        proxy = "http://localhost:7890"
        GTASKS.GoogleTasksClient({}, self.engine.auth_path, proxy)
        self.assertEqual(self.open.call_args.args[0].proxies, {"https": proxy})

    def test_usb_interruption_after_insert_preserves_receipt(self):
        task = self.act("add_task", title="one")["tasks"][0]
        client = mock.Mock(auth_path=self.root / "token.json")
        client.apply.return_value = "assigned"
        client.snapshot.return_value = {"lists": self.lists, "tasks": [dict(task, id="assigned")]}
        dashboard = mock.Mock()
        dashboard.bridge.side_effect = [self.act("bridge_sync", pull_only=True), OSError("connection lost")]
        with self.assertRaises(OSError):
            BRIDGE.sync(dashboard, client)
        dashboard.bridge.side_effect = lambda **fields: self.act("bridge_sync", **fields)
        self.assertEqual(BRIDGE.sync(dashboard, client)["pending_ops"], 0)
        client.apply.assert_called_once()
        self.assertFalse((self.root / "ack.json").exists())


class HostBridgeTests(unittest.TestCase):
    def test_host_self_test(self):
        proc = subprocess.run([sys.executable, str(ROOT / "scripts/sync_google_tasks.py"), "--self-test"],
                              text=True, capture_output=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("self-test: PASS", proc.stdout)

    def test_loopback_login_checks_state_and_pkce(self):
        client = mock.Mock(auth={"client_id": "desktop-id"})
        responses = []
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def consent(url):
            params = parse_qs(urlsplit(url).query)
            redirect = params["redirect_uri"][0]
            self.assertEqual(urlsplit(redirect).hostname, "127.0.0.1")

            with socket.create_connection(("127.0.0.1", urlsplit(redirect).port), timeout=3):
                for state in ("wrong", params["state"][0]):
                    target = redirect + "?" + urlencode({"state": state, "code": "test-code"})
                    try:
                        with opener.open(target, timeout=3) as response:
                            responses.append(response.code)
                    except urllib.error.HTTPError as exc:
                        responses.append(exc.code)

        with (mock.patch.object(BRIDGE.webbrowser, "open", side_effect=consent) as browser,
              mock.patch("builtins.print")):
            BRIDGE.login(client)
        self.assertEqual(responses, [400, 200])
        code, verifier = client.exchange.call_args.args
        self.assertEqual(code, "test-code")
        params = parse_qs(urlsplit(browser.call_args.args[0]).query)
        hashed = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(params["code_challenge"], [hashed])
        self.assertEqual(params["code_challenge_method"], ["S256"])


class ModemQmapTests(unittest.TestCase):
    def setUp(self):
        self.rt = mock.Mock()
        self.rt.lookup.return_value = (3, 55)
        self.rt.open_sock.return_value = 42
        self.close = self.enterContext(mock.patch.object(MODEM.os, "close"))
        self.enterContext(mock.patch.object(MODEM.time, "sleep"))
        self.enterContext(mock.patch.object(MODEM, "log"))
        self.ready = {0x11: struct.pack("<I", 2), 0x12: struct.pack("<I", 5), 0x13: struct.pack("<I", 5)}
        self.disabled = self.ready | {0x12: bytes(4), 0x13: bytes(4)}

    def test_service_prepares_before_ims_ipv6_and_ipv4(self):
        units = ROOT / "overlay/etc/systemd/system"
        daemon = (units / "munch-modem-daemon.service").read_text(encoding="utf-8")
        ipv4 = (units / "munch-modem.service").read_text(encoding="utf-8")
        self.assertIn("ExecStartPre=-/usr/bin/python3 /usr/local/sbin/munch-modem-daemon.py --prepare-qmap", daemon)
        for key in ("After", "Requires"):
            self.assertRegex(ipv4, rf"(?m)^{key}=.*\bmunch-modem-daemon\.service\b")
        with (mock.patch.object(sys, "argv", ["modem", "--prepare-qmap"]),
              mock.patch.object(MODEM, "QrtrRuntime", return_value=self.rt),
              mock.patch.object(MODEM, "ModemDaemon") as daemon_cls):
            self.rt.qmi_req.return_value = (0, 0, self.ready)
            self.assertEqual(MODEM.main(), 0)
            daemon_cls.assert_not_called()
        # No SET when restarting with a working endpoint.
        self.rt.qmi_req.assert_called_once_with(42, (3, 55), 0x21, MODEM.pack_tlv(0x10, struct.pack("<II", 3, 4)), timeout=2.0)
        self.close.assert_called_once_with(42)

    def test_wda_waits_for_service_and_checks_actual_format_after_set(self):
        self.rt.lookup.side_effect = [None, (3, 55)]
        self.rt.qmi_req.side_effect = [
            (0, 0, self.disabled), (0, 0, self.ready), (0, 0, self.disabled),
            (0, 0, self.ready), (0, 0, self.ready),
        ]
        self.assertTrue(MODEM.prepare_qmap(self.rt))
        self.rt.lookup.assert_called_with(26, timeout=2.0)
        calls = self.rt.qmi_req.call_args_list
        self.assertEqual([c.args[2] for c in calls], [0x21, 0x20, 0x21, 0x20, 0x21])
        self.assertEqual(MODEM.parse_tlvs(calls[1].args[3]), self.ready | {
            0x15: struct.pack("<I", 32), 0x16: struct.pack("<I", 31744), 0x17: struct.pack("<II", 3, 4),
        })
        self.close.assert_called_once_with(42)

    def test_wda_rejects_partial_or_missing_readback_and_stops_retrying(self):
        for res in (None, (1, 48, self.ready), (0, 0, self.disabled),
                    (0, 0, self.ready | {0x13: bytes(4)}), (0, 0, {0x12: self.ready[0x12]})):
            with self.subTest(res=res):
                self.rt.qmi_req.reset_mock()
                self.rt.qmi_req.return_value = res
                self.assertFalse(MODEM.prepare_qmap(self.rt))
                self.assertEqual(self.rt.qmi_req.call_count, 7)
                self.close.assert_called_with(42)

    def test_wda_discovery_timeout(self):
        self.rt.lookup.return_value = None
        with mock.patch.object(MODEM.time, "monotonic", side_effect=[0, 46]):
            self.assertFalse(MODEM.prepare_qmap(self.rt))
        self.rt.open_sock.assert_not_called()


class AuditTests(unittest.TestCase):
    def test_evdev_discard_retry_and_wake(self):
        guard = mock.Mock()
        guard.touch_wake.return_value = True
        changed = mock.Mock()
        with (mock.patch.object(DASH.glob, "glob", return_value=["a", "b", "c", "d"]),
              mock.patch.object(DASH.os, "O_NONBLOCK", 2048, create=True),
              mock.patch.object(DASH.os, "open", side_effect=[1, 2, 3, 4, 5, 6]) as opened,
              mock.patch.object(DASH.os, "close") as closed,
              mock.patch.object(DASH.os, "read", side_effect=[b"", OSError(5, "EIO"), BlockingIOError(),
                                                             InterruptedError(), b"event"]),
              mock.patch.object(DASH.time, "monotonic", side_effect=[0, 0, 0, 5, 10]),
              mock.patch.object(DASH.select, "select", side_effect=[
                  ([1, 2, 3, 4], [], []), ([3], [], []), KeyboardInterrupt(),
              ]) as select, self.assertRaises(KeyboardInterrupt)):
            DASH.ScreenGuard._evdev_wake_loop(guard, changed)
        self.assertEqual(closed.call_args_list, [mock.call(1), mock.call(2)])
        self.assertEqual([call.args[0] for call in select.call_args_list], [[1, 2, 3, 4], [3, 4], [3, 4, 5, 6]])
        self.assertEqual(opened.call_count, 6)
        guard.touch_wake.assert_called_once()
        changed.assert_called_once()

    def modem(self):
        self.enterContext(mock.patch.object(MODEM, "QrtrRuntime"))
        self.enterContext(mock.patch.object(MODEM.ModemDaemon, "_load_inbox"))
        daemon = MODEM.ModemDaemon("test", 1400)
        daemon._publish_status_json = mock.Mock()
        daemon._query_nas_status = mock.Mock(return_value={"registered": False})
        return daemon

    def test_sim_absent_retry_and_nas_rate(self):
        daemon = self.modem()
        with (mock.patch.object(MODEM.time, "monotonic") as clock,
              mock.patch.object(MODEM, "run_cmd", return_value=(0, "Card status: 'absent'")) as uim):
            for step in range(150):
                clock.return_value = 600 + step / 5
                daemon._tick_network_and_ipv6()
            self.assertTrue(daemon.sim_absent)
            self.assertEqual(daemon._query_nas_status.call_count, 1)
            uim.return_value = (0, "Card status: 'absent'\nCard status: 'present'")
            for step in range(50):
                clock.return_value = 630 + step / 5
                daemon._tick_network_and_ipv6()
            self.assertFalse(daemon.sim_absent)
            self.assertEqual(daemon._query_nas_status.call_count, 6)
            self.assertEqual(uim.call_count, 2)
            uim.return_value = (1, "error")
            self.assertFalse(MODEM.no_sim(3))

    def test_stall_thresholds_and_reset(self):
        detector = MODEM.DataStallDetector()
        for sample in [(0, 0, 0), (30, 4, 0), (60, 8, 0), (89, 12, 0), (90, 13, 1),
                       (120, 17, 1), (150, 21, 1), (180, 24, 1)]:
            self.assertFalse(detector.sample(*sample))
        self.assertTrue(detector.sample(210, 25, 1))
        self.assertFalse(detector.sample(240, 1, 1))
        self.assertFalse(detector.sample(360, 15, 1))

    def test_stall_redial_ipv4_and_ipv6(self):
        daemon = self.modem()
        old = {"ifname": "rmnet_data0", "fd": 40}
        new = old | {"fd": 41}
        daemon.v6_bearer = old
        daemon._query_nas_status.return_value = {"registered": True}
        daemon.wds_target = (3, 4)
        with (mock.patch.object(MODEM.time, "monotonic") as clock,
              mock.patch.object(MODEM, "close_wds_bearer") as close,
              mock.patch.object(MODEM, "open_wds_bearer", return_value=new) as redial,
              mock.patch.object(MODEM, "run_cmd", return_value=(0, "")) as reload_cmd,
              mock.patch.object(MODEM, "log") as log,
              mock.patch.object(Path, "read_text", side_effect=["1", "5", "5", "5", "9", "5", "13", "5"])):
            for now in (600, 630, 660, 690):
                clock.return_value = now
                daemon._tick_network_and_ipv6()
            close.assert_called_once_with(daemon.rt, old)
            redial.assert_called_once()
            self.assertIs(daemon.v6_bearer, new)
            reload_cmd.assert_called_once_with(["systemctl", "--no-block", "reload", "munch-modem.service"])
            self.assertIn("stall", log.call_args.args[0])

    def test_ipv6_redial_flushes_stale_global_addrs(self):
        rt = mock.Mock()
        rt.open_sock.return_value = 42
        settings = {0x25: socket.inet_pton(socket.AF_INET6, "2408:841e::1234") + bytes([64])}
        rt.qmi_req.side_effect = [
            (0, 0, {}),
            (0, 0, {}),
            (0, 0, {0x01: struct.pack("<I", 7)}),
            (0, 0, settings),
        ]
        cmds = []
        with (mock.patch.object(MODEM, "ensure_rmnet"),
              mock.patch.object(MODEM.os, "close"),
              mock.patch.object(MODEM, "run_cmd", side_effect=lambda c, **k: cmds.append(c) or (0, ""))):
            bearer = MODEM.open_wds_bearer(rt, (3, 4), "3gnet", 6, 8, "rmnet_data0")
        self.assertIsNotNone(bearer)
        self.assertEqual(bearer["addr"], "2408:841e::1234")
        flush_idx = cmds.index(["ip", "-6", "addr", "flush", "dev", "rmnet_data0", "scope", "global"])
        add_idx = cmds.index(["ip", "-6", "addr", "replace", "2408:841e::1234/64", "dev", "rmnet_data0"])
        self.assertLess(flush_idx, add_idx)


class PipelineV2SelfCheckTests(unittest.TestCase):
    def test_unix_lf_line_endings(self) -> None:
        checked = 0
        for path in ROOT.rglob("*"):
            if {".git", ".ruff_cache", "__pycache__", "build", ".venv"} & set(path.relative_to(ROOT).parts):
                continue
            if path.is_file():
                data = path.read_bytes()
                if b"\0" not in data:
                    self.assertFalse(b"\r" in data, f"CR detected in {path.relative_to(ROOT)}")
                    checked += 1
        self.assertGreaterEqual(checked, 20)

    def test_python_scripts_ast_valid(self) -> None:
        for py in [
            *sorted((ROOT / "overlay/usr/local/lib/munch").glob("*.py")),
            ROOT / "overlay/usr/local/sbin/munch-control-helper.py",
            ROOT / "scripts/push_host_companion.py",
            ROOT / "scripts/sync_google_tasks.py",
            ROOT / "overlay/usr/local/sbin/munch-charge-guard.py",
            ROOT / "overlay" / "usr" / "local" / "bin" / "munch-dashboard.py",
            ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-docker-stats.py",
            ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-modem-daemon.py",
            ROOT / "overlay" / "usr" / "local" / "sbin" / "tqftpserv-v3",
            ROOT / "scripts" / "pack_local_firmware.py",
        ]:
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            self.assertIsNotNone(tree)

    def test_pil_squasher_and_cli_no_hardcoded_paths(self) -> None:
        pack_src = (ROOT / "scripts" / "pack_local_firmware.py").read_text(encoding="utf-8")
        self.assertNotIn("Users\\1ucy", pack_src)
        self.assertNotIn("C:\\", pack_src)

        ehdr = bytearray(52)
        ehdr[0:4] = b"\x7fELF"
        ehdr[4] = 1
        ehdr[5] = 1
        struct.pack_into("<IIIHHH", ehdr, 28, 52, 0, 0, 52, 32, 2)
        ph0 = struct.pack("<IIIIIIII", 1, 0, 0, 0, 116, 116, 0, 4)
        ph1 = struct.pack("<IIIIIIII", 1, 0x100, 0, 0, 6, 6, 0, 4)
        b00 = bytes(ehdr) + ph0 + ph1
        mbn32 = pack_local_firmware.squash_mdt_to_mbn(b00, {0: b00, 1: b"HELLO!"})
        self.assertEqual(mbn32[0x100:0x106], b"HELLO!")

        # Verify build_firmware_overlay succeeds when slpi is omitted (SLPI is disabled in DTB)
        with tempfile.TemporaryDirectory() as td:
            in_tar = Path(td) / "fw-in.tar.gz"
            out_tar = Path(td) / "fw-out.tar.gz"
            with tarfile.open(in_tar, "w:gz") as tf:
                for rel, body in {
                    "vendor/firmware_mnt/image/adsp.mdt": b00,
                    "vendor/firmware_mnt/image/adsp.b00": b00,
                    "vendor/firmware_mnt/image/adsp.b01": b"HELLO!",
                    "vendor/firmware_mnt/image/venus.mdt": b00,
                    "vendor/firmware_mnt/image/venus.b00": b00,
                    "vendor/firmware_mnt/image/venus.b01": b"HELLO!",
                    "vendor/firmware/a650_zap.mdt": b00,
                    "vendor/firmware/tfa98xx.cnt": b"CNT!",
                }.items():
                    ti = tarfile.TarInfo(name=rel)
                    ti.size = len(body)
                    tf.addfile(ti, io.BytesIO(body))
            rc = pack_local_firmware.main([str(in_tar), str(out_tar)])
            self.assertEqual(rc, 0)
            self.assertTrue(out_tar.is_file())
            with tarfile.open(out_tar, "r:gz") as tf:
                names = tf.getnames()
                self.assertTrue(all(n.startswith("usr/lib/firmware/") for n in names))

    def test_dashboard_auth_dom_safety_and_single_thread_cache(self) -> None:
        self.assertNotIn("innerHTML", DASH.HTML_PAGE)
        self.assertIn("oledDashboard", DASH.HTML_PAGE)
        with tempfile.TemporaryDirectory() as td:
            old_custom, old_inbox = DASH.STATE_CUSTOM_JSON, DASH.SMS_INBOX
            try:
                DASH.STATE_CUSTOM_JSON = Path(td) / "custom.json"
                DASH.SMS_INBOX = Path(td) / "inbox.json"
                DASH.SMS_INBOX.write_text(
                    json.dumps([{"from": "10010", "text": "<b>OTP 123456</b>"}]),
                    encoding="utf-8",
                )
                guard = DASH.ScreenGuard(state_file=Path(td) / "state")
                collector = DASH.MetricsCollector()
                collector.sample_once(guard)
                cpu_snap = collector.prev_cpu
                net_snap = collector.prev_net

                srv = ThreadingHTTPServer(
                    ("127.0.0.1", 0),
                    DASH.make_handler(guard, collector, token_getter=lambda: "tok-abc"),
                )
                port = srv.server_address[1]
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                try:
                    url = f"http://127.0.0.1:{port}"
                    for _ in range(4):
                        with urllib.request.urlopen(f"{url}/api/stats", timeout=3) as resp:
                            data = json.loads(resp.read().decode("utf-8"))
                            self.assertEqual(len(data["sms"]), 1)
                            self.assertIn("gpu", data)
                            self.assertIn("net_details", data)
                    self.assertEqual(collector.prev_cpu, cpu_snap)
                    self.assertEqual(collector.prev_net, net_snap)

                    with urllib.request.urlopen(f"{url}/?kiosk=1", timeout=3) as resp:
                        html_body = resp.read().decode("utf-8")
                        self.assertIn("oledDashboard", html_body)

                    with self.assertRaises(urllib.error.HTTPError) as static_ctx:
                        urllib.request.urlopen(f"{url}/static/../etc/passwd", timeout=3)
                    self.assertEqual(static_ctx.exception.code, 404)

                    # Untrusted origin must not receive SMS inbox contents
                    untrusted = urllib.request.Request(
                        f"{url}/api/stats", headers={"Origin": "http://external.invalid"}
                    )
                    with urllib.request.urlopen(untrusted, timeout=3) as resp:
                        self.assertEqual(json.loads(resp.read().decode("utf-8"))["sms"], [])

                    # Unauthenticated write must return 401
                    unauth_post = urllib.request.Request(
                        f"{url}/api/custom",
                        data=b'[{"label":"t","value":"1"}]',
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(unauth_post, timeout=3)
                    self.assertEqual(ctx.exception.code, 401)
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                DASH.STATE_CUSTOM_JSON, DASH.SMS_INBOX = old_custom, old_inbox

    def test_modem_plmn_apn_mtu_and_no_plaintext_http_clock_sync(self) -> None:
        self.assertFalse(hasattr(MODEM.ModemDaemon, "_maybe_sync_clock"))
        self.assertGreaterEqual(MODEM.WMS_POLL_INTERVAL_SEC, 300.0)
        self.assertEqual(MODEM.carrier_and_default_apn(460, 0), ("中国移动", "cmnet"))
        self.assertEqual(MODEM.carrier_and_default_apn(460, 1), ("中国联通", "3gnet"))
        self.assertEqual(MODEM.carrier_and_default_apn(460, 11), ("中国电信", "ctnet"))
        self.assertEqual(MODEM.clamp_mtu(1460, 1400), 1460)
        self.assertEqual(MODEM.clamp_mtu(65535, 1400), 1400)
        self.assertTrue(TFTP.sanitize_path("/readonly/firmware/modem_pr/so/549_0_0.mbn"))
        self.assertFalse(TFTP.sanitize_path("/readonly/../etc/shadow"))
        mctl = (ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-modem-ctl.sh").read_text(encoding="utf-8")
        self.assertIn("Card status:[[:space:]]*'?present'?", mctl)
        sample_qmicli = "  Physical slot 1:\n     Card status: absent\n  Physical slot 2:\n     Card status: present\n"
        self.assertIsNotNone(re.search(r"Card status:\s*'?present'?", sample_qmicli, re.I))
        # Verify anchored PLMN regex does not misclassify 460-01 (Unicom) as 460-0 (Mobile)
        cm_re = re.compile(r"460-(00|02|04|07|08|0)([^0-9]|$)")
        cu_re = re.compile(r"460-(01|06|09|1|6|9)([^0-9]|$)")
        self.assertIsNone(cm_re.search("registered, 5gnr, 460-01"))
        self.assertIsNotNone(cu_re.search("registered, 5gnr, 460-01"))
        self.assertIsNotNone(cm_re.search("registered, 5gnr, 460-00"))

    def test_shell_heredocs_closed_and_inline_python_valid(self) -> None:
        for sh in list((ROOT / "scripts").glob("*.sh")) + list((ROOT / "overlay").rglob("*.sh")):
            lines = sh.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines[0].startswith("#!/"), sh.name)
            i = 0
            while i < len(lines):
                if "<<'PY'" in lines[i]:
                    i += 1
                    py_block = []
                    while i < len(lines) and lines[i].strip() != "PY":
                        py_block.append(lines[i])
                        i += 1
                    ast.parse("\n".join(py_block), filename=f"{sh.name}:PY")
                else:
                    m = re.search(r"(?<!<)<<(?!<)-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", lines[i])
                    if m:
                        delim = m.group(1)
                        i += 1
                        while i < len(lines) and lines[i].strip() != delim:
                            i += 1
                        self.assertLess(i, len(lines), f"Unclosed heredoc {delim} in {sh.name}")
                i += 1

    def test_supply_chain_pins_otg_dtb_and_ci_hardening(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "build-munch-linux.yml").read_text(encoding="utf-8")
        for line in wf.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"uses:\s+[\w./-]+@[0-9a-f]{40}")
        self.assertIn("contents: read", wf)
        self.assertIn("lint-and-test:", wf)
        self.assertIn("build-kernel:", wf)
        self.assertIn("build-base-rootfs:", wf)
        key = "munch-74-ccache-${{ hashFiles('scripts/resolve_kernel_source.sh', 'patches/**') }}-"
        tree = key + "${{ steps.ksha.outputs.sha }}-"
        self.assertIn("key: " + tree + "${{ github.run_id }}", wf)
        self.assertIn("restore-keys: |\n            " + tree + "\n            " + key + "\n            munch-74-ccache-", wf)
        for setting in ("CCACHE_DIR: /home/runner/.ccache", "path: /home/runner/.ccache",
                        'mkdir -p "$CCACHE_DIR"', "ccache -p", "ccache -s"):
            self.assertIn(setting, wf)

        uefi_sh = (ROOT / "scripts" / "build_uefi_and_efi_super.sh").read_text(encoding="utf-8")
        self.assertIn("truncate -s 512M", uefi_sh)
        self.assertIn("mkfs.vfat -F 32 -S 4096 -s 1", uefi_sh)
        self.assertIn("David-lu-cy/edk2-msm-munch", uefi_sh)
        self.assertIn("sha256sum -c", uefi_sh)
        self.assertIn("dr_mode peripheral", uefi_sh)
        self.assertIn("sm8250-xiaomi-munch-host.dtb", uefi_sh)
        self.assertIn("fdtput -d", uefi_sh)

        initrd_sh = (ROOT / "scripts" / "build_initramfs.sh").read_text(encoding="utf-8")
        self.assertIn("chmod 0666 /dev/null", initrd_sh)

        modem_tools = (ROOT / "scripts" / "build_modem_tools.sh").read_text(encoding="utf-8")
        self.assertRegex(modem_tools, r'MODEM_TOOLS_COMMIT="[0-9a-f]{40}"')
        self.assertIn("sha256sum -c", modem_tools)

        ksrc = (ROOT / "scripts" / "resolve_kernel_source.sh").read_text(encoding="utf-8")
        self.assertRegex(ksrc, r'DEFAULT_KERNEL_SHA="[0-9a-f]{40}"')
        self.assertIn("TCP_CONG_ADVANCED", ksrc)
        self.assertIn("TCP_CONG_BBR", ksrc)
        self.assertIn("NET_SCH_FQ", ksrc)
        self.assertIn("DYNAMIC_FTRACE", ksrc)
        for sym in ("QCOM_WDT", "BOOTPARAM_SOFTLOCKUP_PANIC 1", "PANIC_TIMEOUT 10", "NET_SCH_CAKE", "DEBUG_INFO_NONE", "DEBUG_INFO_BTF"):
            self.assertIn(sym, ksrc)
        self.assertIn("stable/linux.git", ksrc)
        self.assertIn('KERNEL_PATCH_SETS="${KERNEL_PATCH_SETS:-device cachy}"', ksrc)

        # Patch sets: globally unique NNNN prefixes (apply order), git-am format, defconfig lives in device
        names = []
        for group in ("device", "cachy", "mglru"):
            files = sorted((ROOT / "patches" / group).glob("*.patch"))
            self.assertTrue(files, group)
            for p in files:
                self.assertRegex(p.name, r"^\d{4}-")
                self.assertTrue(p.read_bytes().startswith(b"From "), p.name)
                names.append(p.name[:4])
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(any("defconfig" in p.name for p in (ROOT / "patches" / "device").glob("*.patch")))

        wd = (ROOT / "overlay" / "etc" / "systemd" / "system.conf.d" / "90-munch-watchdog.conf").read_text(encoding="utf-8")
        self.assertIn("RuntimeWatchdogSec=", wd)
        cake = (ROOT / "overlay" / "etc" / "udev" / "rules.d" / "62-munch-5g-cake.rules").read_text(encoding="utf-8")
        self.assertIn("root cake", cake)

        fstab = (ROOT / "overlay" / "etc" / "fstab").read_text(encoding="utf-8")
        self.assertNotIn("discard", fstab)
        nft = (ROOT / "overlay" / "etc" / "nftables.conf").read_text(encoding="utf-8")
        self.assertNotIn("10.0.0.0/8", nft)
        self.assertTrue((ROOT / "LICENSE").is_file())

    def test_remote_desktop_service_firewall_and_launcher(self) -> None:
        svc = (ROOT / "overlay" / "etc" / "systemd" / "system" / "munch-desktop.service").read_text(encoding="utf-8")
        self.assertIn("XDG_RUNTIME_DIR=/run/munch-desktop", svc)
        self.assertNotIn("/dev/tty7", svc)
        self.assertNotIn("/run/munch-kiosk", svc)

        launcher = (ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-desktop-launch.sh").read_text(encoding="utf-8")
        self.assertIn("WLR_BACKENDS=headless", launcher)
        self.assertIn("umask 077", launcher)
        self.assertIn('ADDR="127.0.0.1"', launcher)
        self.assertIn("enable_auth=true", launcher)

        for xml_name in ("menu.xml", "rc.xml"):
            xml_path = ROOT / "overlay" / "etc" / "munch-desktop" / "labwc" / xml_name
            ET.parse(xml_path)

        nft = (ROOT / "overlay" / "etc" / "nftables.conf").read_text(encoding="utf-8")
        self.assertIn("policy drop;", nft)
        self.assertIn('iifname "tailscale0" tcp dport { 22, 5900, 8090 } accept', nft)
        self.assertIn('iifname "wg*" tcp dport { 22, 5900, 8090 } accept', nft)
        self.assertNotIn("rmnet_data0", nft)
        self.assertNotIn("wlan0", nft)

        setup_sh = (ROOT / "scripts" / "setup_remote_desktop.sh").read_text(encoding="utf-8")
        self.assertIn("labwc", setup_sh)
        self.assertIn("wayvnc", setup_sh)
        self.assertIn("nft -c -f", setup_sh)

    def test_docker_ce_kernel_firewall_and_low_priv_snapshot(self) -> None:
        ksrc = (ROOT / "scripts" / "resolve_kernel_source.sh").read_text(encoding="utf-8")
        self.assertIn("--disable CMDLINE_FORCE", ksrc)
        self.assertIn("--enable TUN", ksrc)
        self.assertNotIn("--module TUN", ksrc)
        for sym in (
            "IKCONFIG_PROC",
            "CHECKPOINT_RESTORE",
            "IO_URING",
            "BINFMT_MISC",
            "SECCOMP_FILTER",
            "SECURITY_APPARMOR",
            "CFS_BANDWIDTH",
            "BLK_CGROUP",
            "BLK_DEV_THROTTLING",
            "CGROUP_NET_PRIO",
            "NET_CLS_CGROUP",
            "OVERLAY_FS",
            "FUSE_PASSTHROUGH",
            "BTRFS_FS",
            "BLK_DEV_DM",
            "DM_THIN_PROVISIONING",
            "DM_CRYPT",
            "EXFAT_FS",
            "NTFS3_FS",
            "CIFS",
            "NFS_FS",
            "NFS_V4",
            "VLAN_8021Q",
            "WIREGUARD",
            "NF_TABLES_NETDEV",
            "NFT_FWD_NETDEV",
            "NFT_REDIR",
            "NFT_TPROXY",
            "NFT_SOCKET",
            "NETFILTER_XT_NAT",
            "NETFILTER_XT_TARGET_TPROXY",
            "NETFILTER_XT_MATCH_SOCKET",
            "IP_SET",
            "NETFILTER_XTABLES_LEGACY",
            "IP_NF_IPTABLES_LEGACY",
            "IP_NF_FILTER",
            "IP_NF_NAT",
            "IP6_NF_IPTABLES_LEGACY",
            "MACVLAN",
            "IPVLAN",
            "INET_DIAG",
            "UNIX_DIAG",
            "NETLINK_DIAG",
            "PACKET_DIAG",
        ):
            self.assertIn(sym, ksrc)

        uefi_sh = (ROOT / "scripts" / "build_uefi_and_efi_super.sh").read_text(encoding="utf-8")
        self.assertIn("cgroup_no_v1=all", uefi_sh)
        self.assertIn("regulator_ignore_unused", uefi_sh)
        self.assertIn("irqchip.gicv3_pseudo_nmi=1", uefi_sh)

        nft = (ROOT / "overlay" / "etc" / "nftables.conf").read_text(encoding="utf-8")
        self.assertNotIn("flush ruleset", nft)
        self.assertIn("delete table inet filter", nft)
        self.assertIn("tcp flags syn / syn,rst tcp option maxseg size set rt mtu", nft)
        self.assertIn('iifname "docker0" accept', nft)
        self.assertIn('iifname "br-*" accept', nft)

        svc = (ROOT / "overlay" / "etc" / "systemd" / "system" / "munch-dashboard.service").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("docker", svc)

        with tempfile.TemporaryDirectory() as td:
            old_snap = DASH.DOCKER_STATUS_JSON
            try:
                snap = Path(td) / "containers.json"
                snap.write_text(
                    json.dumps([{"name": "mosdns", "image": "irinesistiana/mosdns:v5", "status": "Up 3d"}]),
                    encoding="utf-8",
                )
                DASH.DOCKER_STATUS_JSON = snap
                self.assertEqual(
                    DASH.MetricsCollector._docker(),
                    [{"name": "mosdns", "image": "irinesistiana/mosdns:v5", "status": "Up 3d"}],
                )
            finally:
                DASH.DOCKER_STATUS_JSON = old_snap


if __name__ == "__main__":
    unittest.main()
