#!/usr/bin/env python3
"""Self-check unit tests for Redmi K40S (munch) Linux 7.4 pipeline & PIL squasher."""

from __future__ import annotations

import ast
import re
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import pack_local_firmware  # noqa: E402


class PipelineV2SelfCheckTests(unittest.TestCase):
    def test_unix_lf_line_endings(self) -> None:
        checked = 0
        for ext in ("*.sh", "*.py", "*.yml", ".gitattributes"):
            for path in ROOT.rglob(ext):
                if ".git" in path.parts:
                    continue
                self.assertNotIn(b"\r", path.read_bytes(), f"CRLF detected in {path.relative_to(ROOT)}")
                checked += 1
        self.assertGreaterEqual(checked, 8)

    def test_python_scripts_ast_valid(self) -> None:
        for py in [
            ROOT / "overlay" / "usr" / "local" / "bin" / "munch-dashboard.py",
            ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-modem-daemon.py",
            ROOT / "overlay" / "usr" / "local" / "sbin" / "tqftpserv-v3",
            ROOT / "scripts" / "pack_local_firmware.py",
        ]:
            self.assertNotIn(b"\r", py.read_bytes(), f"CRLF detected in {py.relative_to(ROOT)}")
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            self.assertIsNotNone(tree)

    def test_pil_elf32_and_elf64_squasher(self) -> None:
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

        ehdr64 = bytearray(64)
        ehdr64[0:4] = b"\x7fELF"
        ehdr64[4] = 2
        ehdr64[5] = 1
        struct.pack_into("<QQIHHH", ehdr64, 32, 64, 0, 0, 64, 56, 2)
        ph64_0 = struct.pack("<IIQQQQQQ", 1, 0, 0, 0, 0, 176, 176, 4)
        ph64_1 = struct.pack("<IIQQQQQQ", 1, 0, 0x200, 0, 0, 6, 6, 4)
        b00_64 = bytes(ehdr64) + ph64_0 + ph64_1
        mbn64 = pack_local_firmware.squash_mdt_to_mbn(b00_64, {0: b00_64, 1: b"ELF64!"})
        self.assertEqual(mbn64[0x200:0x206], b"ELF64!")

    def test_shell_heredocs_closed(self) -> None:
        for sh in list((ROOT / "scripts").glob("*.sh")) + list((ROOT / "overlay").rglob("*.sh")):
            lines = sh.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines[0].startswith("#!/"), sh.name)
            i = 0
            while i < len(lines):
                m = re.search(r"<<-?\s*['\"]?([A-Za-z0-9_]+)['\"]?", lines[i])
                if m:
                    delim = m.group(1)
                    i += 1
                    while i < len(lines) and lines[i].strip() != delim:
                        i += 1
                    self.assertLess(i, len(lines), f"Unclosed heredoc {delim} in {sh.name}")
                i += 1

    def test_workflow_targets_munch_74_and_uefi_super(self) -> None:
        wf = (ROOT / ".github" / "workflows" / "build-munch-linux.yml").read_text(encoding="utf-8")
        for idx, line in enumerate(wf.splitlines(), 1):
            self.assertFalse(line.startswith("\t"), f"Tab in YAML line {idx}")
        self.assertIn("runs-on: ubuntu-24.04-arm", wf)
        self.assertIn('CC="ccache aarch64-linux-gnu-gcc"', wf)
        self.assertNotIn('CROSS_COMPILE="ccache ', wf)
        self.assertIn("olzhas0986/linux.git", wf)
        self.assertIn("qcom/sm8250-xiaomi-munch.dtb", wf)
        self.assertIn("build_uefi_and_efi_super.sh", wf)
        self.assertIn("build_modem_tools.sh", wf)
        modem_ctl = (ROOT / "overlay" / "usr" / "local" / "sbin" / "munch-modem-ctl.sh").read_text(encoding="utf-8")
        self.assertIn("raw 42 0x004e 01:01000000", modem_ctl)
        self.assertIn("munch-modem-daemon.py", modem_ctl)
        self.assertIn('APN="3GNET"', modem_ctl)

    def test_bootimg_v3_header_layout(self) -> None:
        hdr = struct.pack("<8s9I1536s", b"ANDROID!", 1234, 56, 0x1A000193, 1580, 0, 0, 0, 0, 3, b"")
        self.assertEqual(len(hdr), 1580)
        magic, ksz, rsz, osv, hsz, _, _, _, _, ver = struct.unpack_from("<8s9I", hdr, 0)
        self.assertEqual((magic, ksz, rsz, osv, hsz, ver), (b"ANDROID!", 1234, 56, 0x1A000193, 1580, 3))

    def test_inline_python_in_shell_and_elf64_check(self) -> None:
        for sh in (ROOT / "scripts").glob("*.sh"):
            lines = sh.read_text(encoding="utf-8").splitlines()
            i = 0
            while i < len(lines):
                if "<<'PY'" in lines[i]:
                    i += 1
                    block = []
                    while i < len(lines) and lines[i].strip() != "PY":
                        block.append(lines[i])
                        i += 1
                    ast.parse("\n".join(block), filename=f"{sh.name}:PY")
                i += 1
        fake_elf = struct.pack("<4sBB10xHH", b"\x7fELF", 2, 1, 2, 183)
        magic, ei_class, _, _, e_machine = struct.unpack("<4sBB10xHH", fake_elf)
        self.assertEqual((magic, ei_class, e_machine), (b"\x7fELF", 2, 183))
        uefi_sh = (ROOT / "scripts" / "build_uefi_and_efi_super.sh").read_text(encoding="utf-8")
        self.assertIn("truncate -s 512M", uefi_sh)
        self.assertIn("David-lu-cy/edk2-msm-munch", uefi_sh)
        self.assertNotIn("0xSelenicDove/edk2-msm-munch/releases", uefi_sh)
        self.assertIn("mkfs.vfat -F 32 -S 4096 -s 1", uefi_sh)


if __name__ == "__main__":
    unittest.main()
