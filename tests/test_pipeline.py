#!/usr/bin/env python3
"""Behavioral & pipeline self-check unit tests for Redmi K40S (munch) Mainline Linux 7.4."""

from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
import io
import json
import re
import struct
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from http.server import ThreadingHTTPServer
from pathlib import Path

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


DASH = _load_module("munch_dashboard", ROOT / "overlay" / "usr" / "local" / "bin" / "munch-dashboard.py")
MODEM = _load_module("munch_modem_daemon", ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-modem-daemon.py")
TFTP = _load_module("tqftpserv_v3", ROOT / "overlay" / "usr" / "local" / "sbin" / "tqftpserv-v3")


class PipelineV2SelfCheckTests(unittest.TestCase):
    def test_unix_lf_line_endings(self) -> None:
        checked = 0
        for ext in ("*.sh", "*.py", "*.yml", "*.service", "*.conf", "*.rules", "*.json", "*.xml", ".gitattributes"):
            for path in ROOT.rglob(ext):
                if ".git" in path.parts:
                    continue
                self.assertNotIn(b"\r", path.read_bytes(), f"CRLF detected in {path.relative_to(ROOT)}")
                checked += 1
        self.assertGreaterEqual(checked, 20)

    def test_python_scripts_ast_valid(self) -> None:
        for py in [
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
                    m = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", lines[i])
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
        self.assertNotIn("github.run_id", wf)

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
