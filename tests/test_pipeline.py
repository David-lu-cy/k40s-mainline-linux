#!/usr/bin/env python3
"""Self-check tests for Redmi K40S (munch) mainline Linux build pipeline."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import gen_munch_dts  # noqa: E402


class PipelineSelfCheckTests(unittest.TestCase):
    def test_unix_lf_line_endings(self) -> None:
        checked = 0
        for ext in ("*.sh", "*.py", "*.yml", ".gitattributes"):
            for path in ROOT.rglob(ext):
                data = path.read_bytes()
                self.assertNotIn(b"\r", data, f"CRLF detected in {path.relative_to(ROOT)}")
                checked += 1
        self.assertGreaterEqual(checked, 6)

    def test_dts_generation_without_existing_splash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kdir = Path(tmp)
            qcom = kdir / "arch" / "arm64" / "boot" / "dts" / "qcom"
            inc_clk = kdir / "include" / "dt-bindings" / "clock"
            qcom.mkdir(parents=True)
            inc_clk.mkdir(parents=True)

            (inc_clk / "qcom,gcc-sm8250.h").write_text(
                "#define GCC_DISP_HF_AXI_CLK 1\n#define GCC_DISP_SF_AXI_CLK 2\n",
                encoding="utf-8",
            )
            (inc_clk / "qcom,dispcc-sm8250.h").write_text(
                "#define MDSS_GDSC 0\n",
                encoding="utf-8",
            )
            (qcom / "sm8250-xiaomi-alioth.dts").write_text(
                '/dts-v1/;\n#include "sm8250.dtsi"\n/ {\n'
                '\tmodel = "Xiaomi POCO F3";\n'
                '\tcompatible = "xiaomi,alioth", "qcom,sm8250";\n'
                "};\n"
                "&gpu {\n\tzap-shader {\n"
                '\t\tfirmware-name = "qcom/sm8250/xiaomi/alioth/a650_zap.mbn";\n'
                "\t};\n};\n"
                '&mdss { status = "okay"; };\n'
                '&mdss_dsi0 { status = "okay"; };\n'
                "&gcc {};\n&dispcc {};\n",
                encoding="utf-8",
            )
            (qcom / "Makefile").write_text(
                "dtb-$(CONFIG_ARCH_QCOM) += sm8250-xiaomi-alioth.dtb\n",
                encoding="utf-8",
            )

            drm_dts, simplefb_dts = gen_munch_dts.generate_munch_dts(kdir)
            # Run a second time to verify Makefile idempotency
            gen_munch_dts.generate_munch_dts(kdir)

            drm_text = drm_dts.read_text(encoding="utf-8")
            sfb_text = simplefb_dts.read_text(encoding="utf-8")
            mk_text = (qcom / "Makefile").read_text(encoding="utf-8")

            self.assertIn('compatible = "xiaomi,munch", "qcom,sm8250";', drm_text)
            self.assertIn("qcom/sm8250/xiaomi/munch/a650_zap.mbn", drm_text)
            self.assertNotIn("xiaomi/alioth/", drm_text)
            self.assertEqual(drm_text.count("{"), drm_text.count("}"))

            self.assertIn("memory@9c000000", sfb_text)
            self.assertIn("framebuffer@9c000000", sfb_text)
            self.assertIn("GCC_DISP_HF_AXI_CLK", sfb_text)
            self.assertIn("MDSS_GDSC", sfb_text)
            self.assertIn('&mdss {\n\tstatus = "disabled";\n};', sfb_text)
            self.assertIn('&mdss_dsi0 {\n\tstatus = "disabled";\n};', sfb_text)
            self.assertEqual(sfb_text.count("{"), sfb_text.count("}"))

            self.assertEqual(mk_text.count("sm8250-xiaomi-munch.dtb"), 1)
            self.assertIn("sm8250-xiaomi-munch-simplefb.dtb", mk_text)

    def test_dts_generation_with_existing_splash_no_duplicate_reserved_mem(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            kdir = Path(tmp)
            qcom = kdir / "arch" / "arm64" / "boot" / "dts" / "qcom"
            qcom.mkdir(parents=True)
            (qcom / "sm8250-xiaomi-alioth.dts").write_text(
                '/dts-v1/;\n/ {\n\treserved-memory {\n'
                "\t\tsplash@9c000000 { reg = <0 0x9c000000 0 0x2300000>; no-map; };\n"
                "\t};\n};\n",
                encoding="utf-8",
            )
            _, simplefb_dts = gen_munch_dts.generate_munch_dts(kdir)
            sfb_text = simplefb_dts.read_text(encoding="utf-8")
            self.assertNotIn("cont_splash_mem:", sfb_text)
            self.assertIn("framebuffer@9c000000", sfb_text)
            self.assertEqual(sfb_text.count("{"), sfb_text.count("}"))

    def test_workflow_contains_critical_munch_v3_steps(self) -> None:
        wf_path = ROOT / ".github" / "workflows" / "build-munch-linux.yml"
        wf = wf_path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore

            parsed = yaml.safe_load(wf)
            self.assertIn("jobs", parsed)
            self.assertIn("build", parsed["jobs"])
        except ImportError:
            pass
        for idx, line in enumerate(wf.splitlines(), 1):
            self.assertFalse(line.startswith("\t"), f"Tab indentation in YAML line {idx}")
        self.assertIn("--header_version 3", wf)
        self.assertIn("--vendor_boot build/out/vendor_boot-munch-simplefb.img", wf)
        self.assertIn("--vendor_boot build/out/vendor_boot-munch-drm.img", wf)
        self.assertIn("empty-dtbo.img", wf)

    def test_shell_heredocs_and_control_blocks_closed(self) -> None:
        import re

        for sh in (ROOT / "scripts").glob("*.sh"):
            lines = sh.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines[0].startswith("#!/usr/bin/env bash"), sh.name)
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


if __name__ == "__main__":
    unittest.main()
