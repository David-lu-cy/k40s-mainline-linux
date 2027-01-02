#!/usr/bin/env python3
"""Unified QRTR daemon for Redmi K40S (munch) SDX55M modem on Mainline Linux.

Handles three responsibilities in one zero-dependency Python 3 + libqrtr.so.1 loop:
1. QRTR IMSD Server (service 770 v1) implementing the 81voltd protocol so the modem's
   resident VoLTE/VoNR/SMSoIP stack can open dedicated IMS WDS bearers (mux 10/11).
2. Persistent IPv6 WDS session (sharing mux 8 / rmnet_data0 dual-stack PDN) over AF_QIPCRTR.
3. Real-time QMI WMS SMS receiver (service 5): configures store-and-notify routes,
   registers MT event indications, sends RP-SMMA (memory available), ACKs transfer-route
   MT-SMS, skips already-read UIM/NV slots via in-memory cache with a 300s fallback poll,
   decodes UCS-2/UTF-8/GSM-7 + concatenated PDUs, and writes newest-first JSON to
   /var/lib/munch-modem/inbox.json without spamming UFS storage or leaking SMS cleartext to logs.
"""
from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import os
import re
import select
import socket
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    import grp
except ImportError:  # pragma: no cover - Windows local self-test support
    grp = None  # type: ignore[assignment]

AF_QIPCRTR = 42
SOCKADDR_QRTR_FMT = "<H2xII"
SOCKADDR_QRTR_LEN = 12
QRTR_PORT_CTRL = 0xFFFFFFFE
QRTR_TYPE_DEL_CLIENT = 2
QRTR_TYPE_BYE = 3
QRTR_NEW_SERVER = 4
QRTR_NEW_LOOKUP = 10

QMI_REQ = 0x00
QMI_RESP = 0x02
QMI_IND = 0x04

SVC_WDS = 1
SVC_NAS = 3
SVC_WMS = 5
SVC_WDA = 26
SVC_IMSD = 770

IMSD_START_CONNECTION = 0x0020
IMSD_STOP_CONNECTION = 0x0021
IMSD_CONNECTION_CHANGED_IND = 0x0020

MODEM_CONF_PATH = Path("/etc/munch-modem.conf")
RESOLVED_ENV_PATH = Path("/run/munch-modem/resolved.env")
STATUS_JSON_PATH = Path("/run/munch-modem/status.json")
INBOX_PATH = Path("/var/lib/munch-modem/inbox.json")
STATE_PATH = Path("/var/lib/munch-modem/sms_state.json")
RAW_PDU_LOG = Path("/var/lib/munch-modem/raw_pdus.log")
PARENT_IF = "mhi_hwip0"
EP_TYPE_PCIE = 3
EP_IFACE = 4
WMS_POLL_INTERVAL_SEC = 300.0
STATUS_UPDATE_INTERVAL_SEC = 12.0

CARRIER_BY_MNC_460: dict[int, tuple[str, str]] = {
    0: ("中国移动", "cmnet"),
    2: ("中国移动", "cmnet"),
    4: ("中国移动", "cmnet"),
    7: ("中国移动", "cmnet"),
    8: ("中国移动", "cmnet"),
    1: ("中国联通", "3gnet"),
    6: ("中国联通", "3gnet"),
    9: ("中国联通", "3gnet"),
    3: ("中国电信", "ctnet"),
    5: ("中国电信", "ctnet"),
    11: ("中国电信", "ctnet"),
    15: ("中国广电", "cbnet"),
}
RAT_NAMES: dict[int, str] = {
    4: "GSM",
    5: "WCDMA",
    8: "LTE",
    12: "5G NR",
}


def log(msg: str) -> None:
    print(f"munch-modem-daemon: {msg}", flush=True)


def parse_kv_config(path: Path) -> dict[str, str]:
    cfg: dict[str, str] = {}
    if not path.is_file():
        return cfg
    try:
        for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return cfg


def carrier_and_default_apn(mcc: int, mnc: int) -> tuple[str, str]:
    if mcc == 460 and mnc in CARRIER_BY_MNC_460:
        return CARRIER_BY_MNC_460[mnc]
    if mcc > 0:
        return f"{mcc}-{mnc:02d}", "3gnet"
    return "未知运营商", "3gnet"


def clamp_mtu(mtu_val: int, fallback: int = 1400) -> int:
    return mtu_val if 1280 <= mtu_val <= 1500 else fallback


def pack_tlv(tlv_type: int, value: bytes) -> bytes:
    return struct.pack("<BH", tlv_type, len(value)) + value


def parse_tlvs(payload: bytes) -> dict[int, bytes]:
    out: dict[int, bytes] = {}
    off = 0
    n = len(payload)
    while off + 3 <= n:
        t, ln = struct.unpack_from("<BH", payload, off)
        off += 3
        if off + ln > n:
            break
        out[t] = payload[off : off + ln]
        off += ln
    return out


def qmi_pack(qmi_type: int, txn_id: int, msg_id: int, tlvs: bytes = b"") -> bytes:
    return struct.pack("<BHHH", qmi_type, txn_id & 0xFFFF, msg_id & 0xFFFF, len(tlvs)) + tlvs


def qmi_unpack(pkt: bytes) -> tuple[int, int, int, dict[int, bytes]] | None:
    if len(pkt) < 7:
        return None
    qmi_type, txn_id, msg_id, length = struct.unpack_from("<BHHH", pkt, 0)
    body = pkt[7 : 7 + length]
    return qmi_type, txn_id, msg_id, parse_tlvs(body)


def qmi_result(tlvs: dict[int, bytes]) -> tuple[int, int]:
    v = tlvs.get(0x02)
    if v and len(v) >= 4:
        return struct.unpack_from("<HH", v, 0)
    return 0, 0


def parse_imsd_start_req(tlvs: dict[int, bytes]) -> dict | None:
    """Decode IMSD_START_CONNECTION (0x20) TLV 0x01, auto-detecting 1- or 2-byte string length."""
    v = tlvs.get(0x01)
    if not v or len(v) < 17:
        return None
    length = len(v)
    str_width = 1
    apn = ""
    tail_off = -1
    if length >= 17 and v[0] == length - 17:
        str_width = 1
        alen = v[0]
        apn = v[1 : 1 + alen].decode("ascii", errors="ignore").strip("\x00 ")
        tail_off = 1 + alen
    elif length >= 18 and struct.unpack_from("<H", v, 0)[0] == length - 18:
        str_width = 2
        alen = struct.unpack_from("<H", v, 0)[0]
        apn = v[2 : 2 + alen].decode("ascii", errors="ignore").strip("\x00 ")
        tail_off = 2 + alen
    else:
        return None
    unk, profiles_select, ip_family, prof_3gpp, prof_3gpp2 = struct.unpack_from("<IIIHH", v, tail_off)
    orig_conn_id = struct.unpack_from("<I", tlvs[0x10], 0)[0] if len(tlvs.get(0x10, b"")) >= 4 else 0
    subscription = struct.unpack_from("<I", tlvs[0x13], 0)[0] if len(tlvs.get(0x13, b"")) >= 4 else 0
    return {
        "apn": apn or "IMS",
        "str_width": str_width,
        "unk": unk,
        "profiles_select": profiles_select,
        "ip_family": ip_family,  # 0=IPv4, 1=IPv6
        "profile_3gpp": prof_3gpp,
        "profile_3gpp2": prof_3gpp2,
        "orig_conn_id": orig_conn_id,
        "subscription": subscription,
    }


def encode_imsd_changed_ind(
    local_id: int,
    orig_conn_id: int,
    subscription: int,
    ip_family: int,
    addr: str | None,
    str_width: int = 1,
) -> bytes:
    err_code = 0 if addr is not None else 13
    tlvs = bytearray()
    tlvs += pack_tlv(0x02, struct.pack("<HH", 0, err_code))
    tlvs += pack_tlv(0x01, struct.pack("<B", local_id & 0xFF))
    tlvs += pack_tlv(0x10, struct.pack("<I", orig_conn_id))
    if addr is not None:
        raw_addr = addr.encode("ascii")
        prefix = struct.pack("<H", len(raw_addr)) if str_width == 2 else struct.pack("<B", len(raw_addr))
        tlvs += pack_tlv(0x11, struct.pack("<I", ip_family) + prefix + raw_addr)
    tlvs += pack_tlv(0x12, struct.pack("<I", subscription))
    return bytes(tlvs)


GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ "
    "!\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
GSM7_EXT = {
    0x0A: "\f", 0x14: "^", 0x28: "{", 0x29: "}", 0x2F: "\\",
    0x3C: "[", 0x3D: "~", 0x3E: "]", 0x40: "|", 0x65: "€",
}


def decode_gsm7(data: bytes, udl: int, skip_septets: int = 0) -> str:
    acc = 0
    bits = 0
    septets: list[int] = []
    for byte in data:
        acc |= byte << bits
        bits += 8
        while bits >= 7 and len(septets) < udl:
            septets.append(acc & 0x7F)
            acc >>= 7
            bits -= 7
    out: list[str] = []
    esc = False
    for code in septets[skip_septets:]:
        if esc:
            out.append(GSM7_EXT.get(code, " "))
            esc = False
        elif code == 0x1B:
            esc = True
        else:
            out.append(GSM7_BASIC[code] if code < len(GSM7_BASIC) else "?")
    return "".join(out)


def _swap_bcd(raw: bytes) -> str:
    return "".join(f"{x & 0x0F:x}{x >> 4:x}" for x in raw).upper()


def decode_sms_pdu(pdu: bytes, has_smsc: bool = True) -> dict | None:
    """Decode 3GPP SMS-DELIVER PDU (has_smsc=True for RAW_READ, False for transfer-route)."""
    try:
        if len(pdu) < 11:
            return None
        p = 0
        if has_smsc:
            smsc_len = pdu[p]
            p += 1 + smsc_len
        if p >= len(pdu):
            return None
        first = pdu[p]
        p += 1
        oa_digits = pdu[p]
        p += 1
        oa_type = pdu[p]
        p += 1
        oa_bytes = (oa_digits + 1) // 2
        oa_raw = pdu[p : p + oa_bytes]
        p += oa_bytes
        if (oa_type & 0x70) == 0x50:
            sender = decode_gsm7(oa_raw, (oa_bytes * 8) // 7, 0).strip("\x00 ")
        else:
            swapped = _swap_bcd(oa_raw).rstrip("F")
            sender = ("+" if (oa_type & 0x70) == 0x10 else "") + swapped[:oa_digits]
        if p + 9 > len(pdu):
            return None
        _pid = pdu[p]
        dcs = pdu[p + 1]
        scts = pdu[p + 2 : p + 9]
        p += 9
        ts_digits = _swap_bcd(scts[:6])
        if len(ts_digits) >= 12 and ts_digits[:12].isdigit():
            ts_str = f"20{ts_digits[0:2]}-{ts_digits[2:4]}-{ts_digits[4:6]} {ts_digits[6:8]}:{ts_digits[8:10]}:{ts_digits[10:12]}"
        else:
            ts_str = time.strftime("%Y-%m-%d %H:%M:%S")
        udl = pdu[p]
        p += 1
        ud = pdu[p:]

        concat = None
        udhl = 0
        if (first & 0x40) and ud:
            udhl = ud[0]
            hdr = ud[1 : 1 + udhl]
            hp = 0
            while hp + 2 <= len(hdr):
                iei, ielen = hdr[hp], hdr[hp + 1]
                ied = hdr[hp + 2 : hp + 2 + ielen]
                hp += 2 + ielen
                if iei == 0x00 and len(ied) == 3:
                    concat = (ied[0], ied[1], ied[2])
                elif iei == 0x08 and len(ied) == 4:
                    concat = ((ied[0] << 8) | ied[1], ied[2], ied[3])

        coding = dcs & 0x0C
        if coding == 0x08:
            payload = ud[1 + udhl :] if udhl else ud
            text = payload.decode("utf-16-be", errors="replace")
        elif coding == 0x04:
            payload = ud[1 + udhl :] if udhl else ud
            text = payload.decode("utf-8", errors="replace")
        else:
            skip_septets = ((1 + udhl) * 8 + 6) // 7 if udhl else 0
            text = decode_gsm7(ud, udl, skip_septets)

        return {
            "from": sender or "未知号码",
            "text": text.strip("\x00\r\n "),
            "time": ts_str,
            "concat": concat,
        }
    except Exception:
        return None


def parse_ipv4_le(raw: bytes) -> str:
    return f"{raw[3]}.{raw[2]}.{raw[1]}.{raw[0]}"


def prefix_len_from_le_mask(raw: bytes) -> int:
    val = struct.unpack_from("<I", raw, 0)[0]
    n = 0
    while val & 0x80000000:
        n += 1
        val = (val << 1) & 0xFFFFFFFF
    return n or 32


class QrtrRuntime:
    def __init__(self) -> None:
        self.lq = ctypes.CDLL("libqrtr.so.1")
        self.lc = ctypes.CDLL("libc.so.6", use_errno=True)
        self.lq.qrtr_open.argtypes = [ctypes.c_int]
        self.lq.qrtr_open.restype = ctypes.c_int
        self.lq.qrtr_publish.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_uint16, ctypes.c_uint16]
        self.lq.qrtr_publish.restype = ctypes.c_int
        self.lc.getsockname.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32)]
        self.lc.getsockname.restype = ctypes.c_int
        self.lc.sendto.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        self.lc.sendto.restype = ctypes.c_ssize_t
        self.lc.recvfrom.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint32)]
        self.lc.recvfrom.restype = ctypes.c_ssize_t
        self.txn = os.getpid() & 0x3FFF

    def next_txn(self) -> int:
        self.txn = (self.txn + 1) & 0x7FFF
        return self.txn or 1

    def open_sock(self) -> int:
        return int(self.lq.qrtr_open(0))

    def publish(self, fd: int, service: int, version: int, instance: int = 0) -> int:
        return int(self.lq.qrtr_publish(fd, service, version, instance))

    def sendto(self, fd: int, node: int, port: int, payload: bytes) -> int:
        sq = struct.pack(SOCKADDR_QRTR_FMT, AF_QIPCRTR, node, port)
        return int(self.lc.sendto(fd, payload, len(payload), 0, sq, len(sq)))

    def recvfrom(self, fd: int, max_len: int = 8192) -> tuple[bytes, int, int] | None:
        buf = ctypes.create_string_buffer(max_len)
        sq = ctypes.create_string_buffer(32)
        slen = ctypes.c_uint32(32)
        n = int(self.lc.recvfrom(fd, buf, max_len, 0, sq, ctypes.byref(slen)))
        if n < 0:
            return None
        _fam, node, port = struct.unpack(SOCKADDR_QRTR_FMT, sq.raw[:SOCKADDR_QRTR_LEN])
        return buf.raw[:n], node, port

    def local_node(self, fd: int) -> int:
        sq = ctypes.create_string_buffer(32)
        slen = ctypes.c_uint32(32)
        if self.lc.getsockname(fd, sq, ctypes.byref(slen)) < 0:
            return 0
        _fam, node, _port = struct.unpack(SOCKADDR_QRTR_FMT, sq.raw[:SOCKADDR_QRTR_LEN])
        return node

    def lookup(self, service: int, timeout: float = 2.0) -> tuple[int, int] | None:
        fd = self.open_sock()
        if fd < 0:
            return None
        try:
            ln = self.local_node(fd)
            self.sendto(fd, ln, QRTR_PORT_CTRL, struct.pack("<5I", QRTR_NEW_LOOKUP, service, 0, 0, 0))
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                rem = max(0.05, deadline - time.monotonic())
                r, _, _ = select.select([fd], [], [], rem)
                if not r:
                    break
                rec = self.recvfrom(fd, 512)
                if not rec:
                    break
                data, _node, port = rec
                if port != QRTR_PORT_CTRL or len(data) < 20:
                    continue
                cmd, svc, _inst, snode, sport = struct.unpack_from("<5I", data, 0)
                if cmd != QRTR_NEW_SERVER:
                    continue
                if svc == 0 and snode == 0 and sport == 0:
                    break
                if svc == service:
                    return snode, sport
            return None
        finally:
            os.close(fd)

    def qmi_req(
        self,
        fd: int,
        target: tuple[int, int],
        msg_id: int,
        tlvs: bytes = b"",
        timeout: float = 5.0,
    ) -> tuple[int, int, dict[int, bytes]] | None:
        txn = self.next_txn()
        pkt = qmi_pack(QMI_REQ, txn, msg_id, tlvs)
        if self.sendto(fd, target[0], target[1], pkt) < 0:
            return None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rem = max(0.05, deadline - time.monotonic())
            r, _, _ = select.select([fd], [], [], rem)
            if not r:
                break
            rec = self.recvfrom(fd, 8192)
            if not rec:
                continue
            data, node, port = rec
            if node != target[0] or port != target[1]:
                continue
            parsed = qmi_unpack(data)
            if not parsed:
                continue
            qtype, rtxn, rmsg, rtlvs = parsed
            if qtype == QMI_RESP and rtxn == txn and rmsg == msg_id:
                st, code = qmi_result(rtlvs)
                return st, code, rtlvs
        return None


def prepare_qmap(rt: QrtrRuntime) -> bool:
    """Negotiate PCIe framing before *any* WDS bearer, including IMS."""
    endpoint = struct.pack("<II", EP_TYPE_PCIE, EP_IFACE)
    # Match sdx55-qmi connect: raw IP in both directions, 32 datagrams / 31 KiB DL.
    raw_ip, qmap = struct.pack("<I", 2), struct.pack("<I", 5)
    request = (pack_tlv(0x11, raw_ip) + pack_tlv(0x12, qmap) + pack_tlv(0x13, qmap)
               + pack_tlv(0x15, struct.pack("<I", 32)) + pack_tlv(0x16, struct.pack("<I", 31744))
               + pack_tlv(0x17, endpoint))
    # sdx55-boot is Type=simple. Its QRTR services may still be registering.
    deadline = time.monotonic() + 45
    while not (target := rt.lookup(SVC_WDA, timeout=2.0)):
        if time.monotonic() >= deadline:
            log("WARNING: WDA service unavailable, QMAP unverified")
            return False
        time.sleep(1)

    fd = rt.open_sock()
    if fd < 0:
        log("WARNING: cannot open WDA socket, QMAP unverified")
        return False
    try:
        # An active bearer can pin raw IP even when SET reports success.
        # Read the actual endpoint format on startup and after each attempt.
        for attempt in range(4):
            if attempt:
                if attempt > 1:
                    time.sleep(1)
                rt.qmi_req(fd, target, 0x0020, request, timeout=2.0)
            res = rt.qmi_req(fd, target, 0x0021, pack_tlv(0x10, endpoint), timeout=2.0)
            if res and res[0] == 0:
                fmt = res[2]
                if fmt.get(0x11) == raw_ip and fmt.get(0x12) == fmt.get(0x13) == qmap:
                    log(f"WDA PCIe {EP_IFACE}: raw-ip UL/DL QMAP verified")
                    return True
        log(f"WARNING: WDA PCIe {EP_IFACE} did not confirm UL/DL QMAP, check active bearers")
        return False
    finally:
        os.close(fd)


def run_cmd(args: list[str], timeout: float = 5.0) -> tuple[int, str]:
    try:
        p = subprocess.run(args, text=True, capture_output=True, timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as e:
        return 1, str(e)


def ensure_rmnet(ifname: str, mux_id: int, mtu: int = 1400) -> None:
    if not Path(f"/sys/class/net/{ifname}").exists():
        run_cmd(["/usr/local/sbin/rmnetctl", "add", PARENT_IF, ifname, str(mux_id), "1"])
    rpf = Path(f"/proc/sys/net/ipv4/conf/{ifname}/rp_filter")
    if rpf.exists():
        try:
            rpf.write_text("0\n")
        except OSError:
            pass
    if ifname.startswith("rmnet_ims"):
        ra = Path(f"/proc/sys/net/ipv6/conf/{ifname}/accept_ra")
        if ra.exists():
            try:
                ra.write_text("0\n")
            except OSError:
                pass
    else:
        for rq in Path(f"/sys/class/net/{ifname}/queues").glob("rx-*/rps_cpus"):
            try:
                rq.write_text("0f\n")
            except OSError:
                pass
    run_cmd(["ip", "link", "set", ifname, "mtu", str(mtu), "up"])


def open_wds_bearer(
    rt: QrtrRuntime,
    wds_target: tuple[int, int],
    apn: str,
    ip_family: int,  # 4 or 6
    mux_id: int,
    ifname: str,
    profile_3gpp: int = 0,
    set_default_route: bool = False,
    mtu: int = 1400,
) -> dict | None:
    ensure_rmnet(ifname, mux_id, mtu)
    fd = rt.open_sock()
    if fd < 0:
        return None
    try:
        t_bind = pack_tlv(0x10, struct.pack("<II", EP_TYPE_PCIE, EP_IFACE)) + pack_tlv(0x11, struct.pack("<B", mux_id))
        res = rt.qmi_req(fd, wds_target, 0x00A2, t_bind, timeout=4.0)
        if not res or res[0] != 0:
            log(f"WDS bind mux {mux_id} ({ifname}) failed: {res}")
            os.close(fd)
            return None

        rt.qmi_req(fd, wds_target, 0x004D, pack_tlv(0x01, struct.pack("<B", ip_family)), timeout=3.0)

        def _start(use_profile: bool):
            tlvs = pack_tlv(0x14, apn.encode("ascii"))
            if use_profile and profile_3gpp > 0:
                tlvs += pack_tlv(0x31, struct.pack("<B", profile_3gpp))
            tlvs += pack_tlv(0x19, struct.pack("<B", ip_family))
            return rt.qmi_req(fd, wds_target, 0x0020, tlvs, timeout=20.0)

        res = _start(profile_3gpp > 0)
        if (not res or res[0] != 0) and profile_3gpp > 0:
            log(f"WDS start {apn} (profile={profile_3gpp}) failed ({res[1] if res else 'timeout'}); retrying without profile")
            res = _start(False)
        if not res or res[0] != 0:
            err_t = res[2] if res else {}
            cer = struct.unpack_from("<H", err_t[0x10], 0)[0] if len(err_t.get(0x10, b"")) >= 2 else -1
            v = err_t.get(0x11, b"")
            verb = f"{struct.unpack_from('<H', v, 0)[0]}/{struct.unpack_from('<h', v, 2)[0]}" if len(v) >= 4 else "-"
            log(f"WDS start {apn} IPv{ip_family} mux {mux_id} failed: code={res[1] if res else 'timeout'} cer={cer} verbose={verb}")
            os.close(fd)
            return None

        handle = struct.unpack_from("<I", res[2][0x01], 0)[0] if len(res[2].get(0x01, b"")) >= 4 else 0
        sres = rt.qmi_req(fd, wds_target, 0x002D, pack_tlv(0x10, struct.pack("<I", 0x0001FFFF)), timeout=4.0)
        if not sres or sres[0] != 0:
            log(f"WDS get settings failed for {apn} IPv{ip_family}: {sres}")
            rt.qmi_req(fd, wds_target, 0x0021, pack_tlv(0x01, struct.pack("<I", handle)), timeout=3.0)
            os.close(fd)
            return None

        st = sres[2]
        raw_mtu = struct.unpack_from("<I", st[0x29], 0)[0] if len(st.get(0x29, b"")) >= 4 else mtu
        eff_mtu = clamp_mtu(raw_mtu, fallback=mtu)
        addr = None
        if ip_family == 4 and len(st.get(0x1E, b"")) >= 4:
            addr = parse_ipv4_le(st[0x1E])
            pfx = prefix_len_from_le_mask(st[0x21]) if len(st.get(0x21, b"")) >= 4 else 32
            run_cmd(["ip", "link", "set", ifname, "mtu", str(eff_mtu), "up"])
            run_cmd(["ip", "-4", "addr", "replace", f"{addr}/{pfx}", "dev", ifname])
            if set_default_route:
                run_cmd(["ip", "-4", "route", "replace", "default", "dev", ifname, "metric", "400", "mtu", str(eff_mtu)])
        elif ip_family == 6 and len(st.get(0x25, b"")) >= 17:
            addr = socket.inet_ntop(socket.AF_INET6, st[0x25][:16])
            pfx = st[0x25][16] or 64
            run_cmd(["ip", "link", "set", ifname, "mtu", str(eff_mtu), "up"])
            # APN 重拨会换前缀，replace 只覆盖同地址，先清旧全球 IPv6 防无限叠加
            run_cmd(["ip", "-6", "addr", "flush", "dev", ifname, "scope", "global"])
            run_cmd(["ip", "-6", "addr", "replace", f"{addr}/{pfx}", "dev", ifname])
            if set_default_route:
                if len(st.get(0x26, b"")) >= 16:
                    gw6 = socket.inet_ntop(socket.AF_INET6, st[0x26][:16])
                    run_cmd(["ip", "-6", "route", "replace", "default", "via", gw6, "dev", ifname, "metric", "400", "mtu", str(eff_mtu)])
                else:
                    run_cmd(["ip", "-6", "route", "replace", "default", "dev", ifname, "metric", "400", "mtu", str(eff_mtu)])
        if not addr:
            log(f"WDS {apn} IPv{ip_family} connected without address TLVs: {list(st.keys())}")
            rt.qmi_req(fd, wds_target, 0x0021, pack_tlv(0x01, struct.pack("<I", handle)), timeout=3.0)
            os.close(fd)
            return None

        log(f"WDS UP: {ifname} (mux {mux_id}, apn={apn}, IPv{ip_family}) -> {addr}, mtu={eff_mtu}")
        return {
            "fd": fd,
            "target": wds_target,
            "handle": handle,
            "ifname": ifname,
            "mux_id": mux_id,
            "apn": apn,
            "ip_family": ip_family,
            "addr": addr,
            "mtu": eff_mtu,
        }
    except Exception as e:
        log(f"WDS exception ({apn} IPv{ip_family}): {e}")
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def close_wds_bearer(rt: QrtrRuntime, bearer: dict | None) -> None:
    if not bearer:
        return
    fd = bearer.get("fd", -1)
    if fd >= 0:
        if bearer.get("handle"):
            try:
                rt.qmi_req(fd, bearer["target"], 0x0021, pack_tlv(0x01, struct.pack("<I", bearer["handle"])), timeout=2.0)
            except Exception:
                pass
        try:
            os.close(fd)
        except OSError:
            pass
    bearer["fd"] = -1


def parse_nas_serving_tlvs(tlvs: dict[int, bytes]) -> dict:
    v1 = tlvs.get(0x01, b"")
    reg = len(v1) >= 1 and v1[0] == 1
    rats: list[int] = []
    if len(v1) >= 5:
        n_rat = v1[4]
        rats = [v1[5 + i] for i in range(n_rat) if 5 + i < len(v1)]
    is_nr = 12 in rats
    rat_str = "5G NR" if is_nr else (RAT_NAMES.get(rats[0], "4G/5G") if rats else "待网")

    mcc = mnc = 0
    v_plmn = tlvs.get(0x12, b"")
    if len(v_plmn) >= 4:
        mcc, mnc = struct.unpack_from("<HH", v_plmn, 0)
    elif len(v1) >= 5 + (v1[4] if len(v1) >= 5 else 0) + 5:
        off = 5 + v1[4] + 1
        mcc, mnc = struct.unpack_from("<HH", v1, off)

    carrier, def_apn = carrier_and_default_apn(mcc, mnc)
    plmn_str = f"{mcc}-{mnc:02d}" if mcc > 0 else ""
    if reg:
        summary = f"{rat_str} · {plmn_str} {carrier}".strip()
    else:
        summary = "搜网中..."
    return {
        "registered": reg,
        "is_5gnr": is_nr,
        "rat": rat_str,
        "mcc": mcc,
        "mnc": mnc,
        "plmn": plmn_str,
        "carrier": carrier,
        "default_apn": def_apn,
        "summary": summary,
    }


def resolve_webhook_format(url: str, webhook_format: str = "auto") -> str:
    fmt = webhook_format.strip().lower() or "auto"
    if fmt != "auto":
        return fmt
    target = urllib.parse.urlsplit(url)
    host = (target.hostname or "").lower()
    path = target.path.lower()
    if host == "api.telegram.org" and path.startswith("/bot"):
        return "telegram"
    if host == "api.day.app" or "/bark" in path:
        return "bark"
    if host == "qyapi.weixin.qq.com" and path == "/cgi-bin/webhook/send":
        return "wecom"
    if path.endswith("/message") and "token" in urllib.parse.parse_qs(target.query):
        return "gotify"
    return "generic"


def validate_webhook_config(url: str, webhook_format: str = "auto", chat_id: str = "") -> str:
    fmt = webhook_format.strip().lower() or "auto"
    if fmt not in ("auto", "generic", "bark", "wecom", "telegram", "gotify"):
        return "MUNCH_WEBHOOK_FORMAT must be auto, generic, bark, wecom, telegram or gotify"
    if not url.strip():
        return ""
    try:
        target = urllib.parse.urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname or target.port is not None and not 0 < target.port < 65536:
            return "SMS_WEBHOOK_URL must be an HTTP(S) URL with a valid host and port"
        query = urllib.parse.parse_qs(target.query)
    except ValueError:
        return "SMS_WEBHOOK_URL must be an HTTP(S) URL with a valid host and port"
    resolved_fmt = resolve_webhook_format(url, fmt)
    if resolved_fmt == "telegram":
        if fmt == "auto" and (not target.path.startswith("/bot") or not target.path.endswith("/sendMessage")):
            return "Telegram URL must use the /bot<token>/sendMessage endpoint"
        if not query.get("chat_id", [chat_id.strip()])[0]:
            return "Telegram requires MUNCH_WEBHOOK_CHAT_ID or a chat_id URL parameter"
    if resolved_fmt == "wecom" and not query.get("key"):
        return "Enterprise WeChat webhook URL requires a key parameter"
    return ""


def build_webhook_payload(url: str, entry: dict, webhook_format: str = "auto", chat_id: str = "") -> dict:
    fmt = resolve_webhook_format(url, webhook_format)
    title = f"K40S 5G 短信 ({entry['from']})"
    if fmt == "bark":
        return {"title": title, "body": entry["text"], "group": "K40S-SMS"}
    if fmt == "gotify":
        return {"title": title, "message": entry["text"], "priority": 8}
    text = f"K40S 5G 短信\nFrom: {entry['from']}\nTime: {entry['time']}\n{entry['text']}"
    if fmt == "wecom":
        return {"msgtype": "text", "text": {"content": text}}
    if fmt == "telegram":
        payload = {"text": text}
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
        recipient = query.get("chat_id", [chat_id.strip()])[0]
        if recipient:
            payload["chat_id"] = recipient
        return payload
    return entry


def post_webhook(
    url: str, entry: dict, webhook_format: str = "auto", chat_id: str = "",
    *, opener=urllib.request.urlopen, sleep_fn=time.sleep,
) -> bool:
    """Send once plus at most three retries. Exceptions may contain credentials."""
    try:
        target = urllib.parse.urlsplit(url)
        if target.scheme not in ("http", "https") or not target.hostname:
            return False
        payload = build_webhook_payload(url, entry, webhook_format, chat_id)
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        for attempt in range(4):
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"}, method="POST")
            try:
                with opener(req, timeout=5.0) as response:
                    code = response.status
            except urllib.error.HTTPError as exc:
                code = exc.code
                exc.close()
            except (urllib.error.URLError, TimeoutError, ConnectionError, socket.gaierror,
                    socket.herror, http.client.IncompleteRead):
                # HTTPError is a URLError and must be classified by status first.
                code = None

            if code is not None:
                if 200 <= code < 300:
                    log("SMS webhook delivered")
                    return True
                if code != 429 and not 500 <= code < 600:
                    break
            if attempt < 3:
                sleep_fn(2 ** attempt)
    except Exception:
        # Never let a URL, response body or SMS escape via a worker traceback.
        log("SMS webhook request failed")
        return False
    log("SMS webhook delivery failed")
    return False


class DataStallDetector:
    """Count consecutive sampling intervals without RX, starting with traffic."""

    def __init__(self) -> None:
        self.previous: tuple[float, int, int] | None = None
        self.start = 0.0
        self.intervals = self.sent = 0

    def sample(self, now: float, tx: int, rx: int) -> bool:
        prev = self.previous
        self.previous = now, tx, rx
        if not prev or now <= prev[0] or tx < prev[1] or rx != prev[2]:
            self.intervals = self.sent = 0
            return False
        if not self.sent:
            if tx == prev[1]:
                return False
            self.start = prev[0]
        self.intervals += 1
        self.sent += tx - prev[1]
        return self.intervals >= 3 and now - self.start >= 90 and self.sent >= 12


def no_sim(node: int) -> bool:
    # A timeout or an unknown slot state is not evidence of an absent SIM.
    rc, out = run_cmd(["qmicli", "-p", "-d", f"qrtr://{node}", "--uim-get-slot-status"], timeout=2)
    slots = re.findall(r"card status:\s*'?(\w+)", out.lower())
    return rc == 0 and bool(slots) and all(slot == "absent" for slot in slots)


class ModemDaemon:
    def __init__(
        self, apn: str, mtu: int, mux_id: int = 8, debug_pdu: bool = False,
        webhook_url: str = "", webhook_format: str = "auto", webhook_chat_id: str = "",
    ) -> None:
        self.configured_apn = apn
        self.mtu = clamp_mtu(mtu, fallback=1400)
        self.mux_id = mux_id
        self.debug_pdu = debug_pdu
        self.webhook_url = webhook_url.strip()
        self.webhook_format = webhook_format
        self.webhook_chat_id = webhook_chat_id
        self.rt = QrtrRuntime()
        self.imsd_fd = -1
        self.wms_fd = -1
        self.nas_fd = -1
        self.wms_target: tuple[int, int] | None = None
        self.wds_target: tuple[int, int] | None = None
        self.nas_target: tuple[int, int] | None = None
        self.imsd_clients: set[tuple[int, int]] = set()
        self.ims_conns: dict[int, dict] = {}
        self.v6_bearer: dict | None = None
        self.ind_txn = 1
        self.smma_retriggered = False
        self.seen_keys: set[str] = set()
        self.seen_slots: set[tuple[int, int]] = set()
        self.inbox: list[dict] = []
        self.concat_buf: dict[tuple[str, int, int], dict[int, str]] = {}
        self.last_poll = 0.0
        self.last_status_ts = -STATUS_UPDATE_INTERVAL_SEC
        self.next_sim_check = 0.0
        self.sim_absent = False
        self.stall = DataStallDetector()
        self.next_sample = 0.0
        self.registered = False
        self.last_v6_try = 0.0
        self.v6_backoff = 15.0
        self.last_wms_try = 0.0
        self._dash_gid = self._lookup_dash_gid()
        self._load_inbox()

    @staticmethod
    def _lookup_dash_gid() -> int | None:
        if grp is None:
            return None
        try:
            return grp.getgrnam("munch-dash").gr_gid
        except KeyError:
            return None

    def _apply_inbox_perms(self, path: Path) -> None:
        try:
            if self._dash_gid is not None:
                os.chown(path, 0, self._dash_gid)
                os.chmod(path, 0o640)
            else:
                os.chmod(path, 0o600)
        except OSError:
            pass

    def _load_inbox(self) -> None:
        INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        try:
            if self._dash_gid is not None:
                os.chown(INBOX_PATH.parent, 0, self._dash_gid)
                os.chmod(INBOX_PATH.parent, 0o750)
        except OSError:
            pass
        if INBOX_PATH.is_file():
            self._apply_inbox_perms(INBOX_PATH)
            try:
                data = json.loads(INBOX_PATH.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    self.inbox = data[:30]
            except Exception:
                pass
        if STATE_PATH.is_file():
            self._apply_inbox_perms(STATE_PATH)
            try:
                keys = json.loads(STATE_PATH.read_text(encoding="utf-8"))
                if isinstance(keys, list):
                    self.seen_keys = set(keys[-200:])
            except Exception:
                pass

    def _save_inbox(self) -> None:
        INBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = INBOX_PATH.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.inbox[:30], ensure_ascii=False, indent=2), encoding="utf-8")
        self._apply_inbox_perms(tmp)
        os.replace(tmp, INBOX_PATH)

        stmp = STATE_PATH.with_suffix(".tmp")
        stmp.write_text(json.dumps(sorted(self.seen_keys)[-200:]), encoding="utf-8")
        self._apply_inbox_perms(stmp)
        os.replace(stmp, STATE_PATH)

    def _notify_webhook_async(self, entry: dict) -> None:
        if not self.webhook_url.startswith(("https://", "http://")):
            return
        threading.Thread(
            target=post_webhook,
            args=(self.webhook_url, entry, self.webhook_format, self.webhook_chat_id),
            daemon=True,
        ).start()

    def _record_sms(self, msg: dict, dedup_key: str) -> bool:
        if dedup_key in self.seen_keys:
            return False
        self.seen_keys.add(dedup_key)
        text = msg["text"]
        concat = msg.get("concat")
        if concat:
            ref, total, seq = concat
            ckey = (msg["from"], ref, total)
            parts = self.concat_buf.setdefault(ckey, {})
            parts[seq] = text
            if len(parts) < total:
                self._save_inbox()
                return True
            text = "".join(parts.get(i, "") for i in range(1, total + 1))
            self.concat_buf.pop(ckey, None)

        hhmm = msg["time"][11:16] if len(msg.get("time", "")) >= 16 else ""
        display_text = f"[{hhmm}] {text}" if hhmm else text
        entry = {"from": msg["from"], "text": display_text, "time": msg["time"]}
        self.inbox.insert(0, entry)
        self.inbox = self.inbox[:30]
        self._save_inbox()
        # Never print sender phone number or SMS cleartext (OTP codes) into journald
        log(f"SMS saved to inbox (chars={len(text)}, time={msg.get('time', '')})")
        self._notify_webhook_async(entry)
        return True

    def _next_ind_txn(self) -> int:
        t = self.ind_txn
        self.ind_txn = (self.ind_txn + 1) & 0xFFFF or 1
        return t

    def _broadcast_imsd_ind(self, msg_id: int, tlvs: bytes) -> None:
        pkt = qmi_pack(QMI_IND, self._next_ind_txn(), msg_id, tlvs)
        for node, port in list(self.imsd_clients):
            self.rt.sendto(self.imsd_fd, node, port, pkt)

    def start_imsd(self) -> bool:
        fd = self.rt.open_sock()
        if fd < 0:
            log("failed to open IMSD QRTR socket")
            return False
        rc = self.rt.publish(fd, SVC_IMSD, 1, 0)
        if rc < 0:
            log(f"failed to publish QRTR IMSD service {SVC_IMSD} v1: rc={rc}")
            os.close(fd)
            return False
        self.imsd_fd = fd
        log(f"published QRTR IMSD service {SVC_IMSD} version 1")
        return True

    def _handle_imsd(self) -> None:
        rec = self.rt.recvfrom(self.imsd_fd, 8192)
        if not rec:
            return
        data, node, port = rec
        if port == QRTR_PORT_CTRL:
            if len(data) >= 4:
                cmd = struct.unpack_from("<I", data, 0)[0]
                if cmd == QRTR_TYPE_BYE:
                    self.imsd_clients = {c for c in self.imsd_clients if c[0] != node}
                elif cmd == QRTR_TYPE_DEL_CLIENT and len(data) >= 12:
                    _, dnode, dport = struct.unpack_from("<III", data, 0)
                    self.imsd_clients.discard((dnode, dport))
            return

        parsed = qmi_unpack(data)
        if not parsed:
            return
        qtype, txn, msg_id, tlvs = parsed
        if qtype != QMI_REQ:
            return

        if msg_id == IMSD_START_CONNECTION:
            self.imsd_clients.add((node, port))
            req = parse_imsd_start_req(tlvs)
            if not req:
                log("IMSD START decode failed")
                err_resp = qmi_pack(QMI_RESP, txn, msg_id, pack_tlv(0x02, struct.pack("<HH", 1, 1)))
                self.rt.sendto(self.imsd_fd, node, port, err_resp)
                return

            if not self.wds_target:
                self.wds_target = self.rt.lookup(SVC_WDS, timeout=2.0)
            if not self.wds_target:
                err_resp = qmi_pack(QMI_RESP, txn, msg_id, pack_tlv(0x02, struct.pack("<HH", 1, 1)))
                self.rt.sendto(self.imsd_fd, node, port, err_resp)
                return

            ip_fam = 4 if req["ip_family"] == 0 else 6
            mux_id = 10 if ip_fam == 4 else 11
            ifname = "rmnet_ims0" if ip_fam == 4 else "rmnet_ims1"
            local_id = next((i for i in range(8) if i not in self.ims_conns), 0)
            if local_id in self.ims_conns:
                close_wds_bearer(self.rt, self.ims_conns.pop(local_id))

            bearer = open_wds_bearer(
                self.rt,
                self.wds_target,
                req["apn"],
                ip_fam,
                mux_id,
                ifname,
                profile_3gpp=req["profile_3gpp"],
                set_default_route=False,
                mtu=self.mtu,
            )
            if not bearer:
                err_resp = qmi_pack(QMI_RESP, txn, msg_id, pack_tlv(0x02, struct.pack("<HH", 1, 1)))
                self.rt.sendto(self.imsd_fd, node, port, err_resp)
                return

            bearer.update({
                "local_id": local_id,
                "orig_conn_id": req["orig_conn_id"],
                "subscription": req["subscription"],
                "imsd_ip_family": req["ip_family"],
                "str_width": req["str_width"],
            })
            self.ims_conns[local_id] = bearer

            resp_tlvs = (
                pack_tlv(0x02, struct.pack("<HH", 0, 0))
                + pack_tlv(0x10, struct.pack("<B", local_id))
                + pack_tlv(0x11, struct.pack("<I", req["orig_conn_id"]))
                + pack_tlv(0x12, struct.pack("<I", req["subscription"]))
            )
            self.rt.sendto(self.imsd_fd, node, port, qmi_pack(QMI_RESP, txn, msg_id, resp_tlvs))

            ind_tlvs = encode_imsd_changed_ind(
                local_id,
                req["orig_conn_id"],
                req["subscription"],
                req["ip_family"],
                bearer["addr"],
                str_width=req["str_width"],
            )
            self._broadcast_imsd_ind(IMSD_CONNECTION_CHANGED_IND, ind_tlvs)
            log(f"IMSD bearer #{local_id} UP ({ifname} {bearer['addr']}); sent IND 0x20")
            self._send_smma(reason="IMS bearer up")

        elif msg_id == IMSD_STOP_CONNECTION:
            self.imsd_clients.add((node, port))
            local_id = tlvs.get(0x01, b"\x00")[0]
            unkecho = struct.unpack_from("<I", tlvs[0x10], 0)[0] if len(tlvs.get(0x10, b"")) >= 4 else 1
            bearer = self.ims_conns.pop(local_id, None)
            if bearer:
                close_wds_bearer(self.rt, bearer)
                ind_tlvs = encode_imsd_changed_ind(
                    local_id,
                    bearer["orig_conn_id"],
                    bearer["subscription"],
                    bearer["imsd_ip_family"],
                    None,
                    str_width=bearer["str_width"],
                )
                self._broadcast_imsd_ind(IMSD_CONNECTION_CHANGED_IND, ind_tlvs)
            resp_tlvs = (
                pack_tlv(0x02, struct.pack("<HH", 0, 0))
                + pack_tlv(0x10, struct.pack("<B", 0xFA))
                + pack_tlv(0x11, struct.pack("<I", unkecho))
            )
            self.rt.sendto(self.imsd_fd, node, port, qmi_pack(QMI_RESP, txn, msg_id, resp_tlvs))
            log(f"IMSD bearer #{local_id} stopped")

        else:
            resp_tlvs = pack_tlv(0x02, struct.pack("<HH", 0, 0))
            self.rt.sendto(self.imsd_fd, node, port, qmi_pack(QMI_RESP, txn, msg_id, resp_tlvs))

    def _configure_wms_routes(self, node: int) -> None:
        ok = 0
        for cls, store in (("0", "nv"), ("1", "nv"), ("2", "uim"), ("3", "nv"), ("none", "nv")):
            arg = f"type=point,class={cls},storage={store},receipt-action=store-and-notify"
            rc, out = run_cmd(["qmicli", "-p", "-d", f"qrtr://{node}", f"--wms-set-routes={arg}"], timeout=6.0)
            if rc == 0:
                ok += 1
            else:
                log(f"WMS set-route class={cls} failed: {out.strip()}")
        log(f"WMS routes set to store-and-notify ({ok}/5 succeeded)")

    def _send_smma(self, reason: str = "init") -> None:
        if self.wms_fd < 0 or not self.wms_target:
            return
        r1 = self.rt.qmi_req(self.wms_fd, self.wms_target, 0x0045, pack_tlv(0x01, b"\x01"), timeout=3.0)
        r2 = self.rt.qmi_req(self.wms_fd, self.wms_target, 0x003B, pack_tlv(0x01, b"\x01"), timeout=3.0)
        log(f"WMS RP-SMMA ({reason}): primary={r1[1] if r1 else 'timeout'} mem_avail={r2[1] if r2 else 'timeout'}")

    def _ensure_wms(self) -> None:
        if self.wms_fd >= 0:
            return
        now = time.monotonic()
        if self.sim_absent or now - self.last_wms_try < 5.0:
            return
        self.last_wms_try = now
        target = self.rt.lookup(SVC_WMS, timeout=2.0)
        if not target:
            return
        fd = self.rt.open_sock()
        if fd < 0:
            return
        self.wms_fd = fd
        self.wms_target = target
        self._configure_wms_routes(target[0])
        r_ev = self.rt.qmi_req(fd, target, 0x0001, pack_tlv(0x10, b"\x01"), timeout=3.0)
        r_ir = self.rt.qmi_req(
            fd,
            target,
            0x0047,
            pack_tlv(0x10, b"\x01") + pack_tlv(0x11, b"\x01") + pack_tlv(0x12, b"\x01"),
            timeout=3.0,
        )
        log(f"WMS event_report={r_ev[1] if r_ev else 'timeout'} ind_reg={r_ir[1] if r_ir else 'timeout'}")
        self._send_smma(reason="startup")
        self.last_poll = 0.0

    def _log_raw_pdu(self, source: str, pdu: bytes) -> None:
        if not self.debug_pdu:
            return
        try:
            RAW_PDU_LOG.parent.mkdir(parents=True, exist_ok=True)
            with RAW_PDU_LOG.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {source} len={len(pdu)} {pdu.hex()}\n")
        except OSError:
            pass

    def _read_and_save_slot(self, store: int, idx: int) -> dict | None:
        if self.wms_fd < 0 or not self.wms_target:
            return None
        req = pack_tlv(0x01, struct.pack("<BI", store, idx)) + pack_tlv(0x10, b"\x01")
        res = self.rt.qmi_req(self.wms_fd, self.wms_target, 0x0022, req, timeout=3.0)
        if not res or res[0] != 0:
            return None
        v = res[2].get(0x01, b"")
        pdu = b""
        if len(v) >= 10 and 10 + struct.unpack_from("<H", v, 8)[0] == len(v):
            pdu = v[10:]
        elif len(v) >= 4 and 4 + struct.unpack_from("<H", v, 2)[0] == len(v):
            pdu = v[4:]
        elif len(v) >= 10:
            pdu = v[10:]
        else:
            return None
        self._log_raw_pdu(f"store={store}:idx={idx}", pdu)
        decoded = decode_sms_pdu(pdu, has_smsc=True) or decode_sms_pdu(pdu, has_smsc=False)
        if not decoded:
            log(f"SMS decode failed store={store} idx={idx} len={len(pdu)}")
            return None
        self.seen_slots.add((store, idx))
        dedup_key = f"{decoded['from']}|{decoded['time']}|{decoded['text'][:64]}"
        self._record_sms(decoded, dedup_key)
        return decoded

    def _handle_wms_pkt(self) -> None:
        rec = self.rt.recvfrom(self.wms_fd, 8192)
        if not rec:
            return
        data, _node, port = rec
        if port == QRTR_PORT_CTRL:
            return
        parsed = qmi_unpack(data)
        if not parsed:
            return
        qtype, _txn, msg_id, tlvs = parsed
        if qtype != QMI_IND:
            return
        if msg_id == 0x0001:
            if 0x10 in tlvs and len(tlvs[0x10]) >= 5:
                store, idx = struct.unpack_from("<BI", tlvs[0x10], 0)
                log(f"WMS IND stored MT-SMS: store={store} idx={idx}")
                self.seen_slots.discard((store, idx))
                self._read_and_save_slot(store, idx)
            if 0x11 in tlvs and len(tlvs[0x11]) >= 8:
                ack_ind, txn_id, _fmt, dlen = struct.unpack_from("<BIBH", tlvs[0x11], 0)
                pdu = tlvs[0x11][8 : 8 + dlen]
                self._log_raw_pdu(f"rt:txn={txn_id}", pdu)
                log(f"WMS IND transfer-route MT-SMS: ack_ind={ack_ind} txn={txn_id} len={dlen}")
                if ack_ind == 0 and self.wms_target:
                    ack_tlvs = pack_tlv(0x01, struct.pack("<IBB", txn_id, 0x01, 0x01))
                    if 0x16 in tlvs:
                        ack_tlvs += pack_tlv(0x12, tlvs[0x16][:1])
                    self.rt.qmi_req(self.wms_fd, self.wms_target, 0x0037, ack_tlvs, timeout=3.0)
                decoded = decode_sms_pdu(pdu, has_smsc=False) or decode_sms_pdu(pdu, has_smsc=True)
                if decoded:
                    self._record_sms(decoded, f"rt|{decoded['from']}|{decoded['time']}|{decoded['text'][:64]}")
                else:
                    log(f"WMS transfer-route SMS decode failed txn={txn_id} len={len(pdu)}")

    def _poll_wms(self) -> None:
        if self.wms_fd < 0 or not self.wms_target:
            return
        for store in (0, 1):
            res = self.rt.qmi_req(
                self.wms_fd,
                self.wms_target,
                0x0031,
                pack_tlv(0x01, struct.pack("<B", store)) + pack_tlv(0x11, b"\x01"),
                timeout=3.0,
            )
            if not res or res[0] != 0:
                continue
            v = res[2].get(0x01, b"")
            if len(v) < 4:
                continue
            count = struct.unpack_from("<I", v, 0)[0]
            present_indices: list[int] = []
            for i in range(count):
                off = 4 + i * 5
                if off + 5 > len(v):
                    break
                idx, _tag = struct.unpack_from("<IB", v, off)
                present_indices.append(idx)

            # Prune vanished slots from seen_slots so reused indices are always read
            live_set = set(present_indices)
            self.seen_slots = {s for s in self.seen_slots if s[0] != store or s[1] in live_set}

            completed_nv: list[int] = []
            for idx in present_indices:
                if (store, idx) in self.seen_slots:
                    if store == 1:
                        completed_nv.append(idx)
                    continue
                dec = self._read_and_save_slot(store, idx)
                if store == 1 and dec and not dec.get("concat"):
                    completed_nv.append(idx)

            # Keep NV RAM buffer (11 slots max) from filling up
            if store == 1 and len(completed_nv) > 4:
                for old_idx in completed_nv[:-4]:
                    del_req = (
                        pack_tlv(0x01, b"\x01")
                        + pack_tlv(0x10, struct.pack("<I", old_idx))
                        + pack_tlv(0x12, b"\x01")
                    )
                    self.rt.qmi_req(self.wms_fd, self.wms_target, 0x0024, del_req, timeout=2.0)
                    self.seen_slots.discard((1, old_idx))

    def _query_nas_status(self) -> dict:
        if not self.nas_target:
            self.nas_target = self.rt.lookup(SVC_NAS, timeout=1.5)
        if not self.nas_target:
            return {"registered": False, "is_5gnr": False, "default_apn": "3gnet", "summary": "基带初始化中"}
        if self.nas_fd < 0:
            self.nas_fd = self.rt.open_sock()
        if self.nas_fd < 0:
            return {"registered": False, "is_5gnr": False, "default_apn": "3gnet", "summary": "QRTR 未就绪"}
        res = self.rt.qmi_req(self.nas_fd, self.nas_target, 0x0024, timeout=2.0)
        if not res or res[0] != 0:
            try:
                os.close(self.nas_fd)
            except OSError:
                pass
            self.nas_fd = -1
            self.nas_target = None
            return {"registered": False, "is_5gnr": False, "default_apn": "3gnet", "summary": "搜网中..."}
        return parse_nas_serving_tlvs(res[2])

    def _effective_apn(self, nas_info: dict) -> str:
        if self.configured_apn and self.configured_apn.lower() != "auto":
            return self.configured_apn
        env_cfg = parse_kv_config(RESOLVED_ENV_PATH)
        if env_cfg.get("RESOLVED_APN"):
            return env_cfg["RESOLVED_APN"]
        return str(nas_info.get("default_apn") or "3gnet")

    def _publish_status_json(self, nas_info: dict) -> None:
        try:
            STATUS_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
            apn = self._effective_apn(nas_info)
            v6_addr = self.v6_bearer.get("addr", "") if self.v6_bearer else ""
            doc = {
                "registered": bool(nas_info.get("registered")),
                "rat": nas_info.get("rat", ""),
                "plmn": nas_info.get("plmn", ""),
                "carrier": nas_info.get("carrier", ""),
                "apn": apn,
                "ipv6": v6_addr,
                "summary": nas_info.get("summary", "待机"),
                "updated_at": int(time.time()),
            }
            tmp = STATUS_JSON_PATH.with_suffix(".tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.chmod(tmp, 0o644)
            os.replace(tmp, STATUS_JSON_PATH)
        except OSError:
            pass

    def _check_data_path(self, now: float) -> None:
        if now < self.next_sample:
            return
        self.next_sample = now + 30
        iface = self.v6_bearer["ifname"] if self.v6_bearer else "rmnet_data0"
        stats = Path("/sys/class/net") / iface / "statistics"
        try:
            tx = int((stats / "tx_packets").read_text())
            rx = int((stats / "rx_packets").read_text())
        except (OSError, ValueError):
            self.stall = DataStallDetector()
            return
        if not self.stall.sample(now, tx, rx):
            return
        log(f"WARNING: {iface} data stall (TX without RX for >=90s), redialing WDS")
        self.stall = DataStallDetector()
        if self.v6_bearer:
            close_wds_bearer(self.rt, self.v6_bearer)
            self.v6_bearer = None
        # sdx55-qmi owns IPv4. Ask its loop to reconnect without restarting IMS/WMS.
        rc, _ = run_cmd(["systemctl", "--no-block", "reload", "munch-modem.service"])
        if rc:
            log("IPv4 reconnect request failed")
        self.last_v6_try = now - 15
        self.v6_backoff = 15.0

    def _tick_network_and_ipv6(self) -> None:
        now = time.monotonic()
        if self.sim_absent and now < self.next_sim_check:
            return
        if self.v6_bearer or self.registered:
            self._check_data_path(now)
        if now - self.last_status_ts < 2.0:
            return
        need_status = (now - self.last_status_ts) >= STATUS_UPDATE_INTERVAL_SEC
        need_v6 = self.v6_bearer is None and (now - self.last_v6_try) >= self.v6_backoff
        if not need_status and not need_v6:
            return

        nas_info = self._query_nas_status()
        self.last_status_ts = now
        self.registered = bool(nas_info.get("registered"))
        if self.registered:
            self.sim_absent = False
        elif now >= self.next_sim_check:
            self.next_sim_check = now + 30.0
            self.sim_absent = no_sim(self.nas_target[0] if self.nas_target else 3)
            if self.sim_absent:
                nas_info["summary"] = "未插 SIM 卡 (待机)"
        if not self.registered and not self.v6_bearer:
            self.stall = DataStallDetector()
        self._publish_status_json(nas_info)

        if nas_info.get("is_5gnr") and not self.smma_retriggered:
            self.smma_retriggered = True
            self._send_smma(reason="5G NR registered")

        if not need_v6 or not nas_info.get("registered"):
            return
        self.last_v6_try = now
        if not self.wds_target:
            self.wds_target = self.rt.lookup(SVC_WDS, timeout=2.0)
        if not self.wds_target:
            return
        apn = self._effective_apn(nas_info)
        self.v6_bearer = open_wds_bearer(
            self.rt,
            self.wds_target,
            apn,
            6,
            self.mux_id,
            "rmnet_data0",
            set_default_route=True,
            mtu=self.mtu,
        )
        self.v6_backoff = 15.0 if self.v6_bearer else min(120.0, self.v6_backoff * 2)
        if self.v6_bearer:
            self._publish_status_json(nas_info)
            self._check_data_path(now)

    def _handle_wds_ind(self, bearer: dict, is_v6: bool, local_id: int = -1) -> None:
        rec = self.rt.recvfrom(bearer["fd"], 4096)
        if not rec:
            return
        data, _node, port = rec
        if port == QRTR_PORT_CTRL:
            if len(data) >= 4 and struct.unpack_from("<I", data, 0)[0] == QRTR_TYPE_BYE:
                log(f"WDS QRTR BYE on {bearer['ifname']}")
            else:
                return
        parsed = qmi_unpack(data)
        if not parsed:
            return
        qtype, _txn, msg_id, tlvs = parsed
        if qtype == QMI_IND and msg_id == 0x0022:
            st = tlvs.get(0x01, b"")
            if st and (st[0] == 1 or (len(st) >= 2 and st[1])):
                log(f"WDS disconnected indication on {bearer['ifname']}")
                close_wds_bearer(self.rt, bearer)
                if is_v6:
                    self.v6_bearer = None
                    self.stall = DataStallDetector()
                elif local_id in self.ims_conns:
                    self.ims_conns.pop(local_id, None)
                    ind_tlvs = encode_imsd_changed_ind(
                        local_id,
                        bearer["orig_conn_id"],
                        bearer["subscription"],
                        bearer["imsd_ip_family"],
                        None,
                        str_width=bearer["str_width"],
                    )
                    self._broadcast_imsd_ind(IMSD_CONNECTION_CHANGED_IND, ind_tlvs)

    def run(self) -> int:
        if not self.start_imsd():
            return 1
        while True:
            self._ensure_wms()
            self._tick_network_and_ipv6()
            now = time.monotonic()
            if self.wms_fd >= 0 and (self.last_poll == 0.0 or (now - self.last_poll) >= WMS_POLL_INTERVAL_SEC):
                self.last_poll = now
                self._poll_wms()

            watch: dict[int, tuple[str, int]] = {self.imsd_fd: ("imsd", -1)}
            if self.wms_fd >= 0:
                watch[self.wms_fd] = ("wms", -1)
            if self.v6_bearer and self.v6_bearer.get("fd", -1) >= 0:
                watch[self.v6_bearer["fd"]] = ("v6", -1)
            for lid, b in list(self.ims_conns.items()):
                if b.get("fd", -1) >= 0:
                    watch[b["fd"]] = ("ims", lid)

            try:
                readable, _, _ = select.select(list(watch.keys()), [], [], 2.0)
            except InterruptedError:
                continue

            for fd in readable:
                kind, lid = watch[fd]
                if kind == "imsd":
                    self._handle_imsd()
                elif kind == "wms":
                    self._handle_wms_pkt()
                elif kind == "v6" and self.v6_bearer:
                    self._handle_wds_ind(self.v6_bearer, is_v6=True)
                elif kind == "ims" and lid in self.ims_conns:
                    self._handle_wds_ind(self.ims_conns[lid], is_v6=False, local_id=lid)


def _self_test() -> None:
    sq = struct.pack(SOCKADDR_QRTR_FMT, AF_QIPCRTR, 3, 59)
    assert len(sq) == 12 and sq.hex() == "2a000000030000003b000000"

    t1_1b = pack_tlv(0x01, b"\x03IMS" + struct.pack("<IIIHH", 0, 1, 1, 4, 0)) + pack_tlv(0x10, struct.pack("<I", 7)) + pack_tlv(0x13, struct.pack("<I", 1))
    r1 = parse_imsd_start_req(parse_tlvs(t1_1b))
    assert r1 == {"apn": "IMS", "str_width": 1, "unk": 0, "profiles_select": 1, "ip_family": 1, "profile_3gpp": 4, "profile_3gpp2": 0, "orig_conn_id": 7, "subscription": 1}

    t1_2b = pack_tlv(0x01, struct.pack("<H", 3) + b"IMS" + struct.pack("<IIIHH", 0, 1, 0, 4, 0)) + pack_tlv(0x10, struct.pack("<I", 9)) + pack_tlv(0x13, struct.pack("<I", 0))
    r2 = parse_imsd_start_req(parse_tlvs(t1_2b))
    assert r2 and r2["str_width"] == 2 and r2["ip_family"] == 0 and r2["orig_conn_id"] == 9

    ind = encode_imsd_changed_ind(0, 7, 1, 1, "2408:8409::1", str_width=1)
    ind_t = parse_tlvs(ind)
    assert struct.unpack_from("<HH", ind_t[0x02], 0) == (0, 0)
    assert ind_t[0x11].startswith(struct.pack("<IB", 1, 12) + b"2408:8409::1")

    assert parse_ipv4_le(bytes([111, 6, 137, 10])) == "10.137.6.111"
    assert prefix_len_from_le_mask(bytes([0xE0, 0xFF, 0xFF, 0xFF])) == 27

    scts = bytes([0x62, 0x21, 0x42, 0x81, 0x50, 0x00, 0x23])
    ud_ucs2 = "测试".encode("utf-16-be")
    pdu_ucs2 = bytes([0x00, 0x04, 0x05, 0xA1, 0x01, 0x10, 0xF0, 0x00, 0x08]) + scts + bytes([len(ud_ucs2)]) + ud_ucs2
    d_ucs2 = decode_sms_pdu(pdu_ucs2)
    assert d_ucs2 and d_ucs2["from"] == "10010" and d_ucs2["text"] == "测试" and d_ucs2["time"] == "2026-12-24 18:05:00"

    ud_gsm7 = bytes([0xE8, 0x32, 0x9B, 0xFD, 0x06])
    pdu_gsm7 = bytes([0x00, 0x04, 0x04, 0xA1, 0x21, 0x43, 0x00, 0x00]) + scts + bytes([5]) + ud_gsm7
    d_gsm7 = decode_sms_pdu(pdu_gsm7)
    assert d_gsm7 and d_gsm7["from"] == "1234" and d_gsm7["text"] == "hello"

    d_rt = decode_sms_pdu(pdu_ucs2[1:], has_smsc=False)
    assert d_rt and d_rt["from"] == "10010" and d_rt["text"] == "测试"

    # Multi-carrier PLMN & NAS TLV parsing + dynamic MTU bounds
    assert carrier_and_default_apn(460, 0) == ("中国移动", "cmnet")
    assert carrier_and_default_apn(460, 1) == ("中国联通", "3gnet")
    assert carrier_and_default_apn(460, 11) == ("中国电信", "ctnet")
    assert carrier_and_default_apn(460, 15) == ("中国广电", "cbnet")
    assert clamp_mtu(1450, 1400) == 1450 and clamp_mtu(0, 1400) == 1400 and clamp_mtu(9000, 1400) == 1400
    assert WMS_POLL_INTERVAL_SEC >= 300.0
    nas_t = parse_tlvs(pack_tlv(0x01, bytes([1, 1, 1, 2, 1, 12])) + pack_tlv(0x12, struct.pack("<HH", 460, 1) + b"\x04CU"))
    nas_res = parse_nas_serving_tlvs(nas_t)
    assert nas_res["registered"] and nas_res["is_5gnr"] and nas_res["carrier"] == "中国联通" and nas_res["default_apn"] == "3gnet"

    entry = {"from": "10010", "text": "测试", "time": "18:05"}
    assert build_webhook_payload("https://api.day.app/key", entry)["body"] == "测试"
    assert build_webhook_payload("https://example.invalid/message?token=x", entry)["priority"] == 8
    assert build_webhook_payload("https://api.telegram.org/botx/sendMessage?chat_id=42", entry)["chat_id"] == "42"
    wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test"
    assert build_webhook_payload(wecom_url, entry)["text"]["content"].endswith("测试")
    assert validate_webhook_config(wecom_url) == ""
    assert validate_webhook_config("https://api.telegram.org/botx/sendMessage")
    assert validate_webhook_config("https://api.telegram.org/botx/sendMessage", chat_id="42") == ""
    assert build_webhook_payload("https://example.invalid", entry) == entry
    print("munch-modem-daemon self-test: PASS")


def main() -> int:
    cfg = parse_kv_config(MODEM_CONF_PATH)
    ap = argparse.ArgumentParser(description="K40S SDX55M IMSD + IPv6 + WMS daemon")
    ap.add_argument("--apn", default=cfg.get("APN", "auto"), help="Data APN (or 'auto' by PLMN)")
    ap.add_argument("--mtu", type=int, default=int(cfg.get("MTU", "1400") or "1400"), help="Fallback MTU for rmnet links")
    ap.add_argument("--mux-id", type=int, default=int(cfg.get("MUX_ID", "8") or "8"), help="RMNET mux ID for dual-stack PDN")
    ap.add_argument("--debug-pdu", action="store_true", help="Enable raw PDU diagnostic log")
    ap.add_argument("--prepare-qmap", action="store_true", help="Set and verify WDA framing before starting WDS")
    ap.add_argument("--self-test", action="store_true", help="Run protocol/PDU self-tests")
    args = ap.parse_args()
    if args.self_test:
        _self_test()
        return 0
    if args.prepare_qmap:
        return 0 if prepare_qmap(QrtrRuntime()) else 1
    webhook = os.environ.get("SMS_WEBHOOK_URL", "") or cfg.get("SMS_WEBHOOK_URL", "")
    webhook_format = os.getenv("MUNCH_WEBHOOK_FORMAT", cfg.get("MUNCH_WEBHOOK_FORMAT", "auto"))
    webhook_chat_id = os.getenv("MUNCH_WEBHOOK_CHAT_ID", cfg.get("MUNCH_WEBHOOK_CHAT_ID", ""))
    config_error = validate_webhook_config(webhook, webhook_format, webhook_chat_id)
    if config_error:
        log(f"SMS webhook disabled: {config_error}")
        webhook = ""
    return ModemDaemon(
        args.apn, args.mtu, mux_id=args.mux_id, debug_pdu=args.debug_pdu, webhook_url=webhook,
        webhook_format=webhook_format, webhook_chat_id=webhook_chat_id,
    ).run()


if __name__ == "__main__":
    raise SystemExit(main())
