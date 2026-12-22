#!/usr/bin/env python3
"""Generate Redmi K40S (munch) mainline DTS variants from sibling alioth DTS."""

from __future__ import annotations

import re
import sys
from pathlib import Path


def _has_binding_symbol(kernel_dir: Path, rel_header: str, symbol: str) -> bool:
    hdr = kernel_dir / "include" / rel_header
    return hdr.is_file() and symbol in hdr.read_text(encoding="utf-8", errors="ignore")


def generate_munch_dts(kernel_dir: Path) -> tuple[Path, Path]:
    qcom_dts_dir = kernel_dir / "arch" / "arm64" / "boot" / "dts" / "qcom"
    alioth_dts = qcom_dts_dir / "sm8250-xiaomi-alioth.dts"
    if not alioth_dts.is_file():
        matches = sorted(qcom_dts_dir.glob("*alioth*.dts"))
        if not matches:
            available = [p.name for p in sorted(qcom_dts_dir.glob("sm8250-xiaomi-*.dts"))]
            raise FileNotFoundError(
                f"sm8250-xiaomi-alioth.dts not found in {qcom_dts_dir}. Available: {available}"
            )
        alioth_dts = matches[0]

    raw = alioth_dts.read_text(encoding="utf-8")
    # shortcut: reuse alioth board topology; rewrite signed firmware subpath so TZ PIL loads munch-signed .mbn blobs
    base_munch = raw.replace("xiaomi/alioth", "xiaomi/munch")

    drm_dts_path = qcom_dts_dir / "sm8250-xiaomi-munch.dts"
    drm_override = (
        "\n/* Redmi K40S / POCO F4 (munch) identity override */\n"
        "/ {\n"
        '\tmodel = "Xiaomi Redmi K40S (munch)";\n'
        '\tcompatible = "xiaomi,munch", "qcom,sm8250";\n'
        "};\n"
    )
    drm_dts_path.write_text(base_munch + drm_override, encoding="utf-8", newline="\n")

    has_9c000000 = bool(re.search(r"@9c000000\b|0x9c000000\b", base_munch, re.IGNORECASE))
    has_disp_clks = (
        "&gcc" in base_munch
        and _has_binding_symbol(kernel_dir, "dt-bindings/clock/qcom,gcc-sm8250.h", "GCC_DISP_HF_AXI_CLK")
        and _has_binding_symbol(kernel_dir, "dt-bindings/clock/qcom,gcc-sm8250.h", "GCC_DISP_SF_AXI_CLK")
    )
    has_mdss_gdsc = (
        "&dispcc" in base_munch
        and _has_binding_symbol(kernel_dir, "dt-bindings/clock/qcom,dispcc-sm8250.h", "MDSS_GDSC")
    )

    fb_extra_props = []
    if has_disp_clks:
        fb_extra_props.append("\t\t\tclocks = <&gcc GCC_DISP_HF_AXI_CLK>, <&gcc GCC_DISP_SF_AXI_CLK>;")
    if has_mdss_gdsc:
        fb_extra_props.append("\t\t\tpower-domains = <&dispcc MDSS_GDSC>;")
    fb_props_block = ("\n" + "\n".join(fb_extra_props)) if fb_extra_props else ""

    reserved_block = ""
    if not has_9c000000:
        reserved_block = (
            "\n\treserved-memory {\n"
            "\t\tcont_splash_mem: memory@9c000000 {\n"
            "\t\t\treg = <0x0 0x9c000000 0x0 0x02300000>;\n"
            "\t\t\tno-map;\n"
            "\t\t};\n"
            "\t};\n"
        )

    disable_blocks = []
    for label in ("mdss", "mdss_dsi0", "mdss_mdp"):
        if re.search(rf"&{label}\b", base_munch):
            disable_blocks.append(f"&{label} {{\n\tstatus = \"disabled\";\n}};\n")
    if not disable_blocks:
        disable_blocks.append('&mdss {\n\tstatus = "disabled";\n};\n')

    simplefb_override = (
        "\n/* Redmi K40S (munch) safe bring-up variant using ABL 1080x2400 GOP splash @ 0x9c000000 */\n"
        "/ {\n"
        '\tmodel = "Xiaomi Redmi K40S (munch) [SimpleFB]";\n'
        '\tcompatible = "xiaomi,munch", "qcom,sm8250";\n'
        f"{reserved_block}"
        "\tchosen {\n"
        "\t\t#address-cells = <2>;\n"
        "\t\t#size-cells = <2>;\n"
        "\t\tranges;\n\n"
        "\t\tframebuffer@9c000000 {\n"
        '\t\t\tcompatible = "simple-framebuffer";\n'
        "\t\t\treg = <0x0 0x9c000000 0x0 0x02300000>;\n"
        "\t\t\twidth = <1080>;\n"
        "\t\t\theight = <2400>;\n"
        "\t\t\tstride = <(1080 * 4)>;\n"
        '\t\t\tformat = "a8r8g8b8";'
        f"{fb_props_block}\n"
        '\t\t\tstatus = "okay";\n'
        "\t\t};\n"
        "\t};\n"
        "};\n\n"
        + "\n".join(disable_blocks)
    )

    simplefb_dts_path = qcom_dts_dir / "sm8250-xiaomi-munch-simplefb.dts"
    simplefb_dts_path.write_text(base_munch + simplefb_override, encoding="utf-8", newline="\n")

    makefile = qcom_dts_dir / "Makefile"
    if makefile.is_file():
        mk_text = makefile.read_text(encoding="utf-8")
        hook = "dtb-$(CONFIG_ARCH_QCOM) += sm8250-xiaomi-munch.dtb sm8250-xiaomi-munch-simplefb.dtb\n"
        if "sm8250-xiaomi-munch.dtb" not in mk_text:
            if not mk_text.endswith("\n"):
                mk_text += "\n"
            makefile.write_text(mk_text + hook, encoding="utf-8", newline="\n")

    return drm_dts_path, simplefb_dts_path


def main() -> int:
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <kernel_src_dir>", file=sys.stderr)
        return 2
    drm_path, simplefb_path = generate_munch_dts(Path(sys.argv[1]).resolve())
    print(f"Generated: {drm_path}")
    print(f"Generated: {simplefb_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
