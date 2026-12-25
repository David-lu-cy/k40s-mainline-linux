#!/usr/bin/env python3
"""Synthesize mainline /lib/firmware overlay locally from K40S backup tarball.

Includes a pure-Python Qualcomm PIL ELF squasher (.mdt + .b00..bNN -> .mbn) so proprietary
TrustZone-signed firmware stays strictly on the user's PC and is never uploaded to GitHub.
"""

from __future__ import annotations

import argparse
import io
import struct
import tarfile
from pathlib import Path


def squash_mdt_to_mbn(mdt_bytes: bytes, segments: dict[int, bytes]) -> bytes:
    if mdt_bytes[:4] != b"\x7fELF":
        raise ValueError("Invalid ELF magic in .mdt file")
    ei_class = mdt_bytes[4]
    if ei_class == 1:
        e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from("<IIIHHH", mdt_bytes, 28)
        ph_fmt = "<IIIIIIII"
    elif ei_class == 2:
        e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from("<QQIHHH", mdt_bytes, 32)
        ph_fmt = "<IIQQQQQQ"
    else:
        raise ValueError(f"Unsupported ELF class: {ei_class}")

    out = bytearray()
    b00 = segments.get(0, mdt_bytes)
    out.extend(b00)

    mdt_hash_off = e_phoff + e_phentsize * e_phnum
    for idx in range(e_phnum):
        ph_pos = e_phoff + idx * e_phentsize
        fields = struct.unpack_from(ph_fmt, mdt_bytes, ph_pos)
        if ei_class == 1:
            _p_type, p_offset, _, _, p_filesz, _, p_flags, _ = fields
        else:
            _p_type, p_flags, p_offset, _, _, p_filesz, _, _ = fields
        if p_filesz == 0:
            continue

        if idx in segments:
            seg_data = segments[idx]
        elif ((p_flags >> 24) & 0x7) == 2 and mdt_hash_off + p_filesz <= len(mdt_bytes):
            seg_data = mdt_bytes[mdt_hash_off : mdt_hash_off + p_filesz]
        else:
            raise FileNotFoundError(f"Missing PIL segment .b{idx:02d} (filesz={p_filesz})")

        end_pos = p_offset + len(seg_data)
        if len(out) < end_pos:
            out.extend(b"\x00" * (end_pos - len(out)))
        out[p_offset:end_pos] = seg_data

    return bytes(out)


def build_speakers_bin(speaker_acdb: bytes, global_acdb: bytes) -> bytes:
    def parse_chunks(data: bytes) -> dict[str, bytes]:
        pos, chunks = 0x20, {}
        while pos + 12 <= len(data):
            name = data[pos : pos + 8].decode("ascii", errors="ignore").strip()
            (sz,) = struct.unpack_from("<I", data, pos + 8)
            chunks[name] = data[pos + 12 : pos + 12 + sz]
            pos += 12 + sz
        return chunks

    def words(b: bytes) -> tuple[int, ...]:
        n = len(b) // 4
        return struct.unpack(f"<{n}I", b[: n * 4])

    def item(chunks: dict[str, bytes], off: int) -> bytes:
        pool = chunks["DATAPOOL"]
        (sz,) = struct.unpack_from("<I", pool, off)
        return pool[off + 4 : off + 4 + sz]

    def table(chunks: dict[str, bytes], name: str, cols: int) -> list[tuple[int, ...]]:
        w = words(chunks[name])
        return [w[1 + i * cols : 1 + (i + 1) * cols] for i in range(w[0])]

    def afe_topo(chunks: dict[str, bytes], dev: int) -> int:
        for d, prop, off in table(chunks, "DPROPLUT", 3):
            if (d, prop) == (dev, 0x13150):
                return words(item(chunks, off))[0]
        raise ValueError(f"No AFE topology for device {dev}")

    def afe_params(chunks: dict[str, bytes], dev: int, module: int) -> bytes:
        hit = next(((i, it) for d, _, i, it in table(chunks, "AFEILUT0", 4) if d == dev), None)
        if hit is None:
            raise ValueError(f"No AFE calibration for device {dev}")
        ids, items = hit
        (cnt,) = struct.unpack_from("<I", chunks["AFEICDFT"], ids)
        out = bytearray()
        for i in range(cnt):
            mod, inst, param = struct.unpack_from("<III", chunks["AFEICDFT"], ids + 4 + 12 * i)
            (off,) = struct.unpack_from("<I", chunks["AFEICDOT"], items + 4 + 4 * i)
            if mod != module:
                continue
            d_bytes = item(chunks, off)
            d_bytes += bytes((-len(d_bytes)) % 4)
            out += struct.pack("<IHHII", mod, inst, 0, param, len(d_bytes)) + d_bytes
        return bytes(out)

    spk_c, glb_c = parse_chunks(speaker_acdb), parse_chunks(global_acdb)
    rx_topo, tx_topo = afe_topo(spk_c, 10011), afe_topo(spk_c, 102)
    for prop, off in table(glb_c, "GPROPLUT", 2):
        if prop == 0x132AC:
            w = words(item(glb_c, off))
            break
    else:
        raise ValueError("Missing GPROPLUT custom topologies")
    found, pos = {}, 1
    for _ in range(w[0]):
        _, topo, svc, mods = w[pos : pos + 4]
        end = pos + 4 + 2 * mods
        if topo in (rx_topo, tx_topo) and svc == 2:
            found[topo] = w[pos:end]
        pos = end
    topo_words = [len(found)] + [x for ent in found.values() for x in ent]
    topos_bin = struct.pack(f"<{len(topo_words)}I", *topo_words)
    rx_p = afe_params(spk_c, 10011, 0x1000B911)
    tx_p = afe_params(spk_c, 102, 0x1000B912)
    hdr = struct.pack("<4s5I", b"QSPT", len(topos_bin), rx_topo, len(rx_p), tx_topo, len(tx_p))
    return hdr + topos_bin + rx_p + tx_p


def build_firmware_overlay(
    backup_tar: Path, out_tar: Path, acdb_override: Path | None = None
) -> dict[str, int]:
    files_by_rel: dict[str, bytes] = {}
    with tarfile.open(backup_tar, "r:gz") as tf:
        for m in tf.getmembers():
            if m.isfile():
                f = tf.extractfile(m)
                if f is not None:
                    files_by_rel[m.name.lstrip("/")] = f.read()

    def find_dir_prefix(name: str) -> list[tuple[str, bytes]]:
        return [(k, v) for k, v in files_by_rel.items() if Path(k).name == name or k.endswith("/" + name)]

    out_entries: dict[str, bytes] = {}
    # Use usr/lib/firmware paths so extracting with GNU tar -C / preserves Debian 13 /lib -> usr/lib usr-merge
    munch_fw = "usr/lib/firmware/qcom/sm8250/xiaomi/munch"

    # 1. Squash ADSP, CDSP, SLPI, Venus (.mdt + .bXX -> .mbn)
    for subsys in ("adsp", "cdsp", "slpi", "venus"):
        mdt_hits = [
            (k, v)
            for k, v in files_by_rel.items()
            if Path(k).name == f"{subsys}.mdt" and ("firmware_mnt/image" in k or "vendor/firmware" in k)
        ]
        if not mdt_hits:
            continue
        mdt_path, mdt_data = mdt_hits[0]
        parent = str(Path(mdt_path).parent).replace("\\", "/")
        segs: dict[int, bytes] = {}
        for k, v in files_by_rel.items():
            kp = str(Path(k).parent).replace("\\", "/")
            bn = Path(k).name
            if kp == parent and bn.startswith(f"{subsys}.b") and bn[len(subsys) + 2 :].isdigit():
                segs[int(bn[len(subsys) + 2 :])] = v
        mbn_bytes = squash_mdt_to_mbn(mdt_data, segs)
        out_entries[f"{munch_fw}/{subsys}.mbn"] = mbn_bytes

    # 2. Copy DSP .jsn domain definitions
    for k, v in files_by_rel.items():
        bn = Path(k).name
        if bn.endswith(".jsn") and "firmware_mnt/image" in k:
            out_entries[f"{munch_fw}/{bn}"] = v

    # 3. Adreno 650 GPU signed zap (.mdt + .b00..b02) & GMU/SQE
    for k, v in files_by_rel.items():
        bn = Path(k).name
        if bn.startswith("a650_zap."):
            out_entries[f"{munch_fw}/{bn}"] = v
        elif bn in ("a650_sqe.fw", "a650_gmu.bin"):
            out_entries[f"usr/lib/firmware/{bn}"] = v
            out_entries[f"usr/lib/firmware/qcom/{bn}"] = v

    # 4. NXP TFA9874 stereo amplifier container & calibration
    for _, v in find_dir_prefix("tfa98xx.cnt"):
        out_entries[f"{munch_fw}/tfa98xx.cnt"] = v
        out_entries["usr/lib/firmware/tfa98xx.cnt"] = v

    # 5. QCA6390 Wi-Fi 6 M3 & board calibration files
    for k, v in files_by_rel.items():
        if "qca6390/" in k.lower():
            bn = Path(k).name
            out_entries[f"usr/lib/firmware/ath11k/QCA6390/hw2.0/{bn}"] = v

    # 6. Synthesize speakers.bin from Tutu ACDB if available locally
    acdb_dir = acdb_override if acdb_override is not None else (backup_tar.parent.parent / "acdbdata" / "Tutu")
    spk_cal = acdb_dir / "Tutu_Speaker_cal.acdb"
    glb_cal = acdb_dir / "Tutu_Global_cal.acdb"
    if spk_cal.is_file() and glb_cal.is_file():
        out_entries[f"{munch_fw}/speakers.bin"] = build_speakers_bin(spk_cal.read_bytes(), glb_cal.read_bytes())

    out_tar.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_tar, "w:gz") as tf:
        for rel_path, data in sorted(out_entries.items()):
            ti = tarfile.TarInfo(name=rel_path)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))

    return {k: len(v) for k, v in out_entries.items()}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Synthesize mainline /lib/firmware overlay tar.gz from a local K40S firmware backup archive."
    )
    ap.add_argument(
        "input_tar",
        type=Path,
        help="Path to local K40S signed firmware backup (.tar.gz containing firmware_mnt/image and vendor/firmware)",
    )
    ap.add_argument(
        "output_tar",
        nargs="?",
        type=Path,
        default=Path("munch-local-firmware-ready.tar.gz"),
        help="Destination firmware overlay tar.gz (default: ./munch-local-firmware-ready.tar.gz)",
    )
    ap.add_argument(
        "--acdb-dir",
        type=Path,
        default=None,
        help="Optional directory containing Tutu_Speaker_cal.acdb and Tutu_Global_cal.acdb",
    )
    args = ap.parse_args(argv)

    src: Path = args.input_tar
    dst: Path = args.output_tar
    if not src.is_file() or not tarfile.is_tarfile(src):
        ap.error(f"Input archive does not exist or is not a valid tar archive: {src}")

    summary = build_firmware_overlay(src, dst, acdb_override=args.acdb_dir)
    if not summary:
        raise RuntimeError(f"No matching Redmi K40S (munch) firmware files found inside {src}")

    print(f"Packed {len(summary)} firmware files into {dst} ({dst.stat().st_size:,} bytes)")
    for req in (
        "usr/lib/firmware/qcom/sm8250/xiaomi/munch/adsp.mbn",
        "usr/lib/firmware/qcom/sm8250/xiaomi/munch/venus.mbn",
        "usr/lib/firmware/qcom/sm8250/xiaomi/munch/a650_zap.mdt",
        "usr/lib/firmware/qcom/sm8250/xiaomi/munch/tfa98xx.cnt",
    ):
        if req not in summary:
            raise RuntimeError(f"Missing required firmware output in archive: {req}")
        print(f"  OK {req} ({summary[req]:,} B)")

    # SLPI remoteproc is disabled in mainline DTB (status = "fail"), so slpi.mbn is optional
    slpi_key = "usr/lib/firmware/qcom/sm8250/xiaomi/munch/slpi.mbn"
    if slpi_key in summary:
        print(f"  OK {slpi_key} ({summary[slpi_key]:,} B, optional - SLPI disabled in DTB)")
    else:
        print(f"  SKIP {slpi_key} (optional - SLPI disabled in DTB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
