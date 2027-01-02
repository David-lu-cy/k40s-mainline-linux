#!/usr/bin/env python3
"""Lean zero-dependency OLED Touch Dashboard & Burn-in Guard for Redmi K40S (munch)."""

from __future__ import annotations

import argparse
import glob
import hmac
import json
import os
import platform
import select
import socket
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "munch"))
import munch_control as control
from munch_gtasks import GTasksEngine
import munch_hub as hub
import munch_power as power

STATE_HUB_JSON = Path("/var/lib/munch-dashboard/hub.json")
CHARGE_GUARD_JSON = Path("/run/munch-power/charge_guard.json")
USB_STATUS_JSON = Path("/run/munch-usb/status.json")
USB_DEFAULTS = {
    "iface": "usb0", "mode": "routerless", "tethering": False, "os_desc": True,
    "compatible_id": "WINNCM", "txqueuelen": 2000, "qdisc": "fq", "rps_cpus": "70",
}
PORT = int(os.environ.get("MUNCH_DASH_PORT", "8090"))
BIND_HOST = os.environ.get("MUNCH_DASH_BIND", "::")
WLOPM_ENABLED = os.environ.get("MUNCH_WLOPM", "1") != "0"
ETC_CUSTOM_JSON = Path(os.environ.get("MUNCH_DASH_ETC_CUSTOM", "/etc/munch-dashboard/custom.json"))
STATE_CUSTOM_JSON = Path(os.environ.get("MUNCH_DASH_CUSTOM", "/var/lib/munch-dashboard/custom.json"))
TOKEN_PATH = Path(os.environ.get("MUNCH_DASH_TOKEN_FILE", "/etc/munch-dashboard/token"))
SMS_INBOX = Path(os.environ.get("MUNCH_DASH_SMS_INBOX", "/var/lib/munch-modem/inbox.json"))
MODEM_STATUS_JSON = Path(os.environ.get("MUNCH_MODEM_STATUS", "/run/munch-modem/status.json"))
DOCKER_STATUS_JSON = Path(os.environ.get("MUNCH_DOCKER_STATUS", "/run/munch-docker/containers.json"))
SCREEN_STATE_FILE = Path(os.environ.get("MUNCH_DASH_SCREEN_STATE", "/run/munch-dashboard/state"))
_SYS_WEB_DIR = Path("/usr/share/munch-dashboard")
_REPO_WEB_DIR = Path(__file__).resolve().parents[2] / "share" / "munch-dashboard"
_DEFAULT_WEB_DIR = (
    _SYS_WEB_DIR if _SYS_WEB_DIR.is_dir() else (_REPO_WEB_DIR if _REPO_WEB_DIR.is_dir() else _SYS_WEB_DIR)
)
WEB_DIR = Path(os.environ.get("MUNCH_DASH_WEB_DIR", str(_DEFAULT_WEB_DIR)))
STATIC_MIME_TYPES = {
    "wallpaper.jpg": "image/jpeg",
    "wallpaper.jpeg": "image/jpeg",
    "wallpaper.png": "image/png",
    "wallpaper.webp": "image/webp",
}
MAX_POST_BYTES = 65536
MAX_TASKS_BYTES = 8 * 1024 * 1024


def _detect_kernel_label() -> str:
    codename = "Trixie"
    os_rel = Path("/etc/os-release")
    if os_rel.is_file():
        try:
            for line in os_rel.read_text(encoding="utf-8").splitlines():
                if line.startswith("VERSION_CODENAME="):
                    val = line.split("=", 1)[1].strip().strip('"')
                    if val:
                        codename = val.capitalize()
                    break
        except OSError:
            pass
    return f"{codename} · {platform.release()}"


KERNEL_LABEL = _detect_kernel_label()


def load_auth_token(token_path: Path = TOKEN_PATH) -> str:
    env_tok = os.environ.get("MUNCH_DASH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    try:
        if token_path.is_file():
            return token_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    return ""


def is_loopback_addr(addr: str) -> bool:
    return addr in ("127.0.0.1", "::1", "::ffff:127.0.0.1")


class ScreenGuard:
    """Controls hardware backlight/DPMS state & listens to /dev/input/event* for instant wake."""

    def __init__(self, state_file: Path = SCREEN_STATE_FILE, sleep_guard_sec: float = 1.5) -> None:
        self.lock = threading.Lock()
        self.wake_event = threading.Event()
        self.state_file = state_file
        self.always_on = False
        self.flipped = False
        self.timeout_sec = 45
        self.target_pct = 35
        self.is_awake = True
        self.sleep_guard_sec = float(sleep_guard_sec)
        self.slept_at = -10.0
        self.last_active = time.monotonic()
        self.bl_dir = self._find_backlight()
        self.max_br = self._read_int(self.bl_dir / "max_brightness", 2047) if self.bl_dir else 2047
        self._apply_panel_state(awake=True, pct=self.target_pct, flipped=self.flipped)

    @staticmethod
    def _find_backlight() -> Path | None:
        cands = sorted(Path("/sys/class/backlight").glob("*"))
        return cands[0] if cands else None

    @staticmethod
    def _read_int(p: Path, default: int) -> int:
        try:
            return int(p.read_text().strip())
        except Exception:
            return default

    @staticmethod
    def _write_sysfs(p: Path, val: str) -> None:
        try:
            p.write_text(val)
        except Exception:
            pass

    def _write_runtime_state(self, awake: bool, flipped: bool) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_bytes(f"{int(awake)} {int(flipped)} {int(WLOPM_ENABLED)}\n".encode())
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.state_file)
        except OSError:
            pass

    def _apply_panel_state(self, awake: bool, pct: int, flipped: bool) -> None:
        eff_pct = max(0, min(100, pct if awake else 0))
        if self.bl_dir:
            if awake:
                self._write_sysfs(self.bl_dir / "bl_power", "0")
            raw = int(round(self.max_br * (eff_pct / 100.0)))
            if eff_pct > 0 and raw == 0:
                raw = 1
            self._write_sysfs(self.bl_dir / "brightness", str(raw))
            if not awake:
                self._write_sysfs(self.bl_dir / "bl_power", "4")
        self._write_runtime_state(awake=awake, flipped=flipped)

    def touch_wake(self) -> bool:
        woke = False
        with self.lock:
            now = time.monotonic()
            if not self.is_awake and (now - self.slept_at) < self.sleep_guard_sec:
                return False
            self.last_active = now
            if not self.is_awake:
                self.is_awake = True
                self._apply_panel_state(awake=True, pct=self.target_pct, flipped=self.flipped)
                woke = True
        if woke:
            self.wake_event.set()
        return woke

    def set_state(
        self,
        always_on: bool | None = None,
        pct: int | None = None,
        sleep_now: bool = False,
        flipped: bool | None = None,
    ) -> dict:
        with self.lock:
            if always_on is not None:
                self.always_on = bool(always_on)
            if flipped is not None:
                self.flipped = bool(flipped)
            if pct is not None:
                self.target_pct = max(5, min(100, int(pct)))
            if sleep_now:
                self.always_on = False
                self.is_awake = False
                self.slept_at = time.monotonic()
                self._apply_panel_state(awake=False, pct=0, flipped=self.flipped)
            else:
                self.last_active = time.monotonic()
                self.is_awake = True
                self._apply_panel_state(awake=True, pct=self.target_pct, flipped=self.flipped)
            st = self._status_unlocked()
        self.wake_event.set()
        return st

    def _status_unlocked(self) -> dict:
        rem = max(0, int(self.timeout_sec - (time.monotonic() - self.last_active)))
        return {
            "always_on": self.always_on,
            "flipped": self.flipped,
            "brightness_pct": self.target_pct,
            "awake": self.is_awake,
            "sleep_in_sec": None if self.always_on else rem,
        }

    def status(self) -> dict:
        with self.lock:
            return self._status_unlocked()

    def run_loops(self, on_change=None) -> None:
        threading.Thread(target=self._idle_loop, args=(on_change,), daemon=True).start()
        threading.Thread(target=self._evdev_wake_loop, args=(on_change,), daemon=True).start()

    def _idle_loop(self, on_change=None) -> None:
        while True:
            time.sleep(1.0)
            slept = False
            with self.lock:
                if not self.always_on and self.is_awake:
                    if time.monotonic() - self.last_active >= self.timeout_sec:
                        self.is_awake = False
                        self.slept_at = time.monotonic()
                        self._apply_panel_state(awake=False, pct=0, flipped=self.flipped)
                        slept = True
            if slept and on_change:
                on_change()

    def _evdev_wake_loop(self, on_change=None) -> None:
        fds: dict[int, str] = {}
        retry_at: dict[str, float] = {}
        next_scan = 0.0

        def discard(fd):
            retry_at[fds.pop(fd)] = time.monotonic() + 10
            try:
                os.close(fd)
            except OSError:
                pass

        while True:
            now = time.monotonic()
            if now >= next_scan:
                next_scan = now + 5
                retry_at = {p: t for p, t in retry_at.items() if t > now}
                for ev in glob.glob("/dev/input/event*"):
                    if ev in fds.values() or ev in retry_at:
                        continue
                    try:
                        fds[os.open(ev, os.O_RDONLY | os.O_NONBLOCK)] = ev
                    except OSError:
                        retry_at[ev] = now + 10
            if not fds:
                time.sleep(5.0)
                continue
            try:
                ready, _, _ = select.select(list(fds), [], [], 3.0)
            except InterruptedError:
                continue
            except (ValueError, OSError):
                for fd in list(fds):
                    discard(fd)
                continue
            activity = False
            for fd in ready:
                try:
                    data = os.read(fd, 512)
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    data = b""
                if data:
                    activity = True
                else:
                    discard(fd)
            if activity and self.touch_wake() and on_change:
                on_change()


def control_snapshot(screen: dict) -> dict:
    hw = power.read_object(control.STATE_PATH)
    return {
        "perf_mode": hw.get("perf_mode", "balanced"),
        "charge_mode": hw.get("charge_mode", "desk60"),
        "torch": hw.get("torch", False),
        "torch_supported": hw.get("torch_supported", False),
        "usb_tethering": bool(hw.get("usb_tethering", False)),
        **{key: screen[key] for key in ("brightness_pct", "always_on", "flipped")},
    }


def usb_net_status() -> dict:
    raw = power.read_object(USB_STATUS_JSON)
    status = {k: raw[k] if type(raw.get(k)) is type(v) else v for k, v in USB_DEFAULTS.items()}
    if status["tethering"] and "mode" not in raw:
        status["mode"] = "tethering"
    return status


class MetricsCollector:
    """Single-threaded background sampler producing immutable JSON bytes for lock-free HTTP reads."""

    def __init__(self) -> None:
        self._sample_lock = threading.Lock()
        self.prev_cpu: tuple[int, int] | None = None
        self.prev_net: tuple[float, dict[str, tuple[int, int]]] | None = None
        self.cached_ips: tuple[float, dict[str, list[str]]] = (0.0, {})
        self.cached_ifmeta: dict[str, dict] = {}
        self.cached_routes: dict[str, tuple[int, str]] = {}
        self.cached_dns: str = "systemd-resolved"
        self.cached_wifi_rssi: dict[str, str] = {}
        self.last_external_req = 0.0
        self._latest_dict: dict = {}
        empty = b"{}"
        self._full_bytes: bytes = empty
        self._public_bytes: bytes = empty

    def note_external_request(self) -> None:
        self.last_external_req = time.monotonic()

    def _cpu_and_temp(self) -> dict:
        usage = 0.0
        try:
            parts = [int(x) for x in Path("/proc/stat").read_text().splitlines()[0].split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            total = sum(parts)
            if self.prev_cpu:
                dt = max(1, total - self.prev_cpu[1])
                usage = round(100.0 * (1.0 - (idle - self.prev_cpu[0]) / dt), 1)
            self.prev_cpu = (idle, total)
        except Exception:
            pass

        max_khz = 0
        for p in Path("/sys/devices/system/cpu").glob("cpu[0-7]/cpufreq/scaling_cur_freq"):
            try:
                max_khz = max(max_khz, int(p.read_text().strip()))
            except Exception:
                pass

        peak_c = 0.0
        for p in Path("/sys/class/thermal").glob("thermal_zone*/temp"):
            try:
                v = int(p.read_text().strip())
                c = v / 1000.0 if v > 1000 else float(v)
                if 10.0 < c < 115.0:
                    peak_c = max(peak_c, c)
            except Exception:
                pass

        load1 = 0.0
        if hasattr(os, "getloadavg"):
            try:
                load1 = round(os.getloadavg()[0], 2)
            except OSError:
                pass

        return {
            "pct": max(0.0, usage),
            "ghz": round(max_khz / 1_000_000.0, 2),
            "temp_c": round(peak_c, 1),
            "load1": load1,
        }

    @staticmethod
    def _gpu(fallback_temp_c: float) -> dict:
        freq_mhz = 0
        pct: float | None = None
        for p in sorted(Path("/sys/class/devfreq").glob("*gpu*/cur_freq")) + [
            Path("/sys/class/kgsl/kgsl-3d0/gpuclk")
        ]:
            if p.is_file():
                try:
                    raw_hz = int(p.read_text().strip())
                    freq_mhz = raw_hz // 1_000_000 if raw_hz > 10000 else raw_hz
                    break
                except Exception:
                    pass

        for p in (
            [Path("/sys/class/kgsl/kgsl-3d0/gpu_busy_percentage")]
            + sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percentage"))
            + sorted(Path("/sys/class/devfreq").glob("*gpu*/load"))
        ):
            if p.is_file():
                try:
                    txt = p.read_text().strip().split("@", 1)[0].replace("%", "").strip()
                    pct = max(0.0, min(100.0, round(float(txt), 1)))
                    break
                except Exception:
                    pass
        if pct is None:
            gpubusy = Path("/sys/class/kgsl/kgsl-3d0/gpubusy")
            if gpubusy.is_file():
                try:
                    parts = [int(x) for x in gpubusy.read_text().split()[:2]]
                    if len(parts) == 2 and parts[1] > 0:
                        pct = max(0.0, min(100.0, round(100.0 * parts[0] / parts[1], 1)))
                except Exception:
                    pass

        gpu_temp = fallback_temp_c
        for tz in Path("/sys/class/thermal").glob("thermal_zone*"):
            try:
                tname = (tz / "type").read_text().strip().lower()
                if "gpu" in tname or "a650" in tname:
                    v = int((tz / "temp").read_text().strip())
                    c = v / 1000.0 if v > 1000 else float(v)
                    if 10.0 < c < 115.0:
                        gpu_temp = round(c, 1)
                        break
            except Exception:
                pass

        return {
            "available": pct is not None or freq_mhz > 0,
            "pct": pct,
            "freq_mhz": freq_mhz,
            "temp_c": round(gpu_temp, 1),
        }

    @staticmethod
    def _memory() -> dict:
        p = Path("/proc/meminfo")
        if not p.is_file():
            return {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0, "swap_used_gb": 0.0, "swap_total_gb": 0.0}
        info: dict[str, int] = {}
        for line in p.read_text().splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                info[k.strip()] = int(v.strip().split()[0])
        tot = info.get("MemTotal", 1)
        avail = info.get("MemAvailable", 0)
        used = max(0, tot - avail)
        st = info.get("SwapTotal", 0)
        su = max(0, st - info.get("SwapFree", 0))
        return {
            "used_gb": round(used / 1048576, 2),
            "total_gb": round(tot / 1048576, 2),
            "pct": round(100.0 * used / tot, 1),
            "swap_used_gb": round(su / 1048576, 2),
            "swap_total_gb": round(st / 1048576, 2),
        }

    @staticmethod
    def _storage() -> dict:
        if not hasattr(os, "statvfs"):
            return {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0, "free_gb": 0.0}
        st = os.statvfs("/")
        tot = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, tot - free)
        res: dict[str, object] = {
            "used_gb": round(used / (1024**3), 1),
            "total_gb": round(tot / (1024**3), 1),
            "pct": round(100.0 * used / max(1, tot), 1),
            "free_gb": round(free / (1024**3), 1),
        }
        dk_dir = Path("/var/lib/docker")
        second_dir = dk_dir if dk_dir.is_dir() else Path("/run")
        if second_dir.is_dir():
            try:
                st2 = os.statvfs(str(second_dir))
                tot2 = st2.f_blocks * st2.f_frsize
                free2 = st2.f_bavail * st2.f_frsize
                used2 = max(0, tot2 - free2)
                is_dk = second_dir == dk_dir
                res["second_label"] = "Docker 数据" if is_dk else "Runtime /run"
                res["docker_used_gb"] = round(used2 / (1024**3), 2 if not is_dk else 1)
                res["docker_total_gb"] = round(tot2 / (1024**3), 1)
                res["docker_pct"] = round(100.0 * used2 / max(1, tot2), 1)
            except OSError:
                pass
        return res

    @staticmethod
    def _read_modem_summary(ifaces: dict[str, tuple[int, int]]) -> str:
        if MODEM_STATUS_JSON.is_file():
            try:
                st = json.loads(MODEM_STATUS_JSON.read_text(encoding="utf-8"))
                summary = str(st.get("summary", "")).strip()
                if summary:
                    return summary
            except Exception:
                pass
        if any(k.startswith(("rmnet", "mhi", "wwan")) for k in ifaces):
            return "5G/4G 模块已就绪"
        return "待机 (按需启动)"

    @staticmethod
    def _fmt_bytes_pair(rx_b: int, tx_b: int) -> str:
        def _f(b: int) -> str:
            if b >= 1073741824:
                return f"{b / 1073741824:.2f} GB"
            if b >= 1048576:
                return f"{b / 1048576:.1f} MB"
            if b > 0:
                return f"{b / 1024:.0f} KB"
            return "0 MB"

        return f"↓ {_f(rx_b)} / ↑ {_f(tx_b)}"

    def _refresh_net_metadata(self, now: float) -> None:
        if now - self.cached_ips[0] <= 6.0:
            return
        ip_map: dict[str, list[str]] = {}
        meta_map: dict[str, dict] = {}
        try:
            out = subprocess.check_output(["ip", "-j", "addr"], timeout=1.5).decode()
            for entry in json.loads(out):
                ifname = str(entry.get("ifname", ""))
                if not ifname:
                    continue
                addrs: list[str] = []
                v4_cidr = ""
                v6_addr = ""
                for ai in entry.get("addr_info", []):
                    loc = str(ai.get("local", ""))
                    if not loc:
                        continue
                    plen = ai.get("prefixlen")
                    fam = ai.get("family", "")
                    scope = ai.get("scope", "")
                    if scope == "global":
                        addrs.append(loc)
                    if fam == "inet" and not v4_cidr and scope != "host":
                        v4_cidr = f"{loc}/{plen}" if plen is not None else loc
                    elif fam == "inet6" and (not v6_addr or scope == "global"):
                        v6_addr = f"{loc}/{plen}" if (plen is not None and scope == "global") else loc
                if addrs:
                    ip_map[ifname] = addrs
                meta_map[ifname] = {
                    "oper": str(entry.get("operstate", "UNKNOWN")).upper(),
                    "mtu": int(entry.get("mtu", 1500) or 1500),
                    "mac": str(entry.get("address", "")).upper(),
                    "ipv4": v4_cidr,
                    "ipv6": v6_addr,
                }
        except Exception:
            pass

        routes: dict[str, tuple[int, str]] = {}
        rt_file = Path("/proc/net/route")
        if rt_file.is_file():
            try:
                for line in rt_file.read_text().splitlines()[1:]:
                    cols = line.split()
                    if len(cols) >= 8 and cols[1] == "00000000":
                        ifc = cols[0]
                        gw_raw = int(cols[2], 16)
                        gw_ip = socket.inet_ntoa(struct.pack("<I", gw_raw)) if gw_raw else "直连路由"
                        metric = int(cols[6])
                        if ifc not in routes or metric < routes[ifc][0]:
                            routes[ifc] = (metric, gw_ip)
            except Exception:
                pass

        dns = "systemd-resolved"
        for rc in (Path("/run/systemd/resolve/resolv.conf"), Path("/etc/resolv.conf")):
            if rc.is_file():
                try:
                    servers = [
                        ln.split()[1]
                        for ln in rc.read_text().splitlines()
                        if ln.strip().startswith("nameserver ") and len(ln.split()) >= 2
                    ]
                    real = [s for s in servers if not s.startswith("127.")]
                    if real:
                        dns = real[0]
                        break
                    if servers:
                        dns = servers[0]
                except OSError:
                    pass

        rssi_map: dict[str, str] = {}
        wf_file = Path("/proc/net/wireless")
        if wf_file.is_file():
            try:
                for line in wf_file.read_text().splitlines()[2:]:
                    if ":" in line:
                        wif, rest = line.split(":", 1)
                        parts = rest.split()
                        if len(parts) >= 3:
                            lvl = float(parts[2].rstrip("."))
                            dbm = int(lvl - 256) if lvl > 0 else int(lvl)
                            rssi_map[wif.strip()] = f"Wi-Fi 无线链路 · {dbm} dBm"
            except Exception:
                pass

        self.cached_ips = (now, ip_map)
        self.cached_ifmeta = meta_map
        self.cached_routes = routes
        self.cached_dns = dns
        self.cached_wifi_rssi = rssi_map

    @staticmethod
    def _update_usb_card(details: dict, usb: dict) -> None:
        for card in details["main"]:
            if card["iface"] in ("usb0", usb["iface"]):
                role = "USB 5G 共享 NAT" if usb["tethering"] else f"{usb['compatible_id']} · 免抢网关"
                card["role"] = role
                card["extra"] = f"{role} · {usb['qdisc']} · TX {usb['txqueuelen']} · RPS {usb['rps_cpus']}"
                if card["status"].startswith("UP · "):
                    card["status"] = f"UP · {role}"
                if card["online"]:
                    card["linkInfo"] = card["extra"]

    def _build_net_details(self, cur: dict[str, tuple[int, int]], modem_summary: str, usb: dict | None = None) -> dict:
        usb = usb or usb_net_status()
        best_if = ""
        best_metric = 10**9
        for ifc, (metric, _gw) in self.cached_routes.items():
            if metric < best_metric:
                best_metric = metric
                best_if = ifc

        def _pick(prefixes: tuple[str, ...], default_name: str) -> str:
            if default_name == "usb0" and usb["iface"] in cur:
                return usb["iface"]
            matches = [k for k in sorted(cur.keys()) if k.startswith(prefixes)]
            for m in matches:
                meta = self.cached_ifmeta.get(m, {})
                if meta.get("ipv4") or meta.get("oper") == "UP":
                    return m
            return matches[0] if matches else default_name

        primary = ""
        if best_if.startswith(("rmnet", "wwan", "mhi")):
            primary = "cell5g"
        elif best_if.startswith("wl"):
            primary = "wifi"
        elif best_if.startswith(("usb", "ncm", "rndis", "enx")):
            primary = "usb"

        def _card(title: str, prefixes: tuple[str, ...], fallback_if: str, role_hint: str, link_fallback: str) -> dict:
            ifc = _pick(prefixes, fallback_if)
            present = ifc in cur
            rx_b, tx_b = cur.get(ifc, (0, 0))
            meta = self.cached_ifmeta.get(ifc, {})
            ipv4 = meta.get("ipv4") or ""
            ipv6 = meta.get("ipv6") or ""
            oper = meta.get("oper", "DOWN")
            online = bool(present and (ipv4 or ipv6 or oper in ("UP", "UNKNOWN") and (rx_b > 0 or tx_b > 0)))
            rt = self.cached_routes.get(ifc)
            if ifc == best_if and rt:
                status = f"ONLINE · 默认主路由 (M:{rt[0]})"
            elif online and rt:
                status = f"CONNECTED · 备用路由 (M:{rt[0]})"
            elif online:
                status = f"UP · {role_hint}"
            else:
                status = f"OFFLINE · {modem_summary}" if prefixes[0] == "rmnet" else "OFFLINE · 未连接"
            gw = rt[1] if rt else ("直连子网" if online else "-")
            mac = meta.get("mac", "")
            mtu = meta.get("mtu", 1500)
            mac_label = mac if (mac and mac != "00:00:00:00:00:00") else ("Raw-IP / TUN" if present else "-")
            link_info = self.cached_wifi_rssi.get(ifc, "")
            if not link_info:
                link_info = modem_summary if prefixes[0] == "rmnet" else (link_fallback if online else "链路未激活")
            return {
                "title": title,
                "iface": ifc,
                "status": status,
                "online": online,
                "ipv4": ipv4 or "未分配",
                "ipv6": ipv6 or "-",
                "gwDns": f"{gw} · {self.cached_dns}" if online else "-",
                "macMtu": f"{mac_label} · MTU {mtu}" if present else "-",
                "linkInfo": link_info,
                "totalTraffic": self._fmt_bytes_pair(rx_b, tx_b) if present else "-",
            }

        details = {
            "primary": primary,
            "main": [
                _card("5G 蜂窝网络", ("rmnet", "wwan", "mhi"), "rmnet_data0", "蜂窝数据通道", modem_summary),
                _card("Wi-Fi 无线局域网", ("wl",), "wlan0", "无线局域网", "802.11ax · WCN6855"),
                _card("USB 共享直连", ("usb", "ncm", "rndis", "enx"), "usb0", "ConfigFS NCM 管理网", "USB NCM 高速直连"),
            ],
            "virtual": [
                _card("Tailscale 异地组网", ("tailscale",), "tailscale0", "P2P / DERP 虚拟网", "WireGuard Userspace TUN"),
                _card("WireGuard 隧道", ("wg",), "wg0", "内核加密专线", "Kernel WireGuard"),
                _card("Docker 默认网桥", ("docker", "br-"), "docker0", "容器 NAT 网桥", "Bridge · nftables MSS Clamping"),
            ],
        }
        self._update_usb_card(details, usb)
        return details

    def _network(self, usb: dict | None = None) -> tuple[dict, dict]:
        now = time.monotonic()
        cur: dict[str, tuple[int, int]] = {}
        net_dev = Path("/proc/net/dev")
        for line in (net_dev.read_text().splitlines()[2:] if net_dev.is_file() else []):
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            iface = iface.strip()
            if iface == "lo":
                continue
            cols = rest.split()
            cur[iface] = (int(cols[0]), int(cols[8]))

        rates: dict[str, dict[str, float]] = {}
        if self.prev_net:
            dt = max(0.2, now - self.prev_net[0])
            for ifc, (rx, tx) in cur.items():
                prx, ptx = self.prev_net[1].get(ifc, (rx, tx))
                rates[ifc] = {
                    "rx_kbps": round(max(0, rx - prx) / 1024.0 / dt, 1),
                    "tx_kbps": round(max(0, tx - ptx) / 1024.0 / dt, 1),
                }
        self.prev_net = (now, cur)
        self._refresh_net_metadata(now)

        tracked_prefixes = ("wl", "rmnet", "wwan", "mhi", "usb", "ncm", "rndis", "eth", "en", "tailscale", "wg", "docker", "br-")
        phys_prefixes = ("wl", "rmnet", "wwan", "mhi", "usb", "ncm", "rndis", "eth", "en")
        total_rx = round(sum(v["rx_kbps"] for k, v in rates.items() if k.startswith(phys_prefixes)), 1)
        total_tx = round(sum(v["tx_kbps"] for k, v in rates.items() if k.startswith(phys_prefixes)), 1)
        modem_summary = self._read_modem_summary(cur)
        net_summary = {
            "total_rx_kbps": total_rx,
            "total_tx_kbps": total_tx,
            "interfaces": {
                k: {
                    "rates": rates.get(k, {"rx_kbps": 0.0, "tx_kbps": 0.0}),
                    "ips": self.cached_ips[1].get(k, []),
                    "rx_bytes": cur[k][0],
                    "tx_bytes": cur[k][1],
                }
                for k in sorted(cur.keys())
                if k.startswith(tracked_prefixes)
            },
            "modem": modem_summary,
        }
        return net_summary, self._build_net_details(cur, modem_summary, usb)

    @staticmethod
    def _battery(sysfs_root: Path = power.POWER_SUPPLY, json_path: Path | None = None) -> dict:
        gauge = power.find_gauge(sysfs_root)
        bat = {"pct": 0, "status": "Unknown", "temp_c": 0.0,
               "cycle_count": None, "health_pct": None, "limit_pct": 60, "resume_pct": 45}
        if gauge is not None:
            bat["pct"] = power.read_int(gauge / "capacity") or 0
            bat["status"] = power.read_text(gauge / "status") or "Unknown"
            bat["temp_c"] = (power.read_int(gauge / "temp") or 0) / 10.0
            for field, node in (("volt_v", "voltage_now"), ("curr_a", "current_now"), ("watts", "power_now")):
                value = power.read_int(gauge / node)
                if value is not None:
                    bat[field] = round(value / 1_000_000.0, 2)
            if "watts" not in bat and "volt_v" in bat and "curr_a" in bat:
                mag = round(abs(bat["volt_v"] * bat["curr_a"]), 2)
                bat["watts"] = -mag if bat["status"].lower() == "discharging" else mag

        try:
            guard = json.loads((json_path or CHARGE_GUARD_JSON).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            guard = {}
        if not isinstance(guard, dict) or guard.get("enabled") is False:
            guard = {}

        bat["bypass_active"] = guard.get("bypass_active") is True
        if bat["bypass_active"]:
            bat["mode"] = "bypass"
        elif guard.get("mode") in ("charging", "discharging"):
            bat["mode"] = guard["mode"]
        else:
            bat["mode"] = "discharging" if bat["status"].lower() == "discharging" else "charging"
        for key, field in (("stop_pct", "limit_pct"), ("resume_pct", "resume_pct")):
            value = guard.get(key)
            if type(value) is int and 0 <= value <= 100:
                bat[field] = value
        if type(guard.get("cycle_count")) is int:
            bat["cycle_count"] = guard["cycle_count"]
        elif gauge is not None:
            bat["cycle_count"] = power.read_int(gauge / "cycle_count")
        health = guard.get("health_pct")
        if type(health) in (float, int) and 0 <= health <= 100:
            bat["health_pct"] = float(health)
        elif gauge is not None:
            bat["health_pct"] = power.health_pct(gauge)
        return bat

    @staticmethod
    def _docker() -> list[dict]:
        if DOCKER_STATUS_JSON.is_file():
            try:
                items = json.loads(DOCKER_STATUS_JSON.read_text(encoding="utf-8"))
                if isinstance(items, list):
                    out: list[dict] = []
                    for c in items[:20]:
                        if not isinstance(c, dict):
                            continue
                        entry: dict[str, object] = {
                            "name": str(c.get("name", "?"))[:64],
                            "image": str(c.get("image", ""))[:96],
                            "status": str(c.get("status", ""))[:64],
                        }
                        if "state" in c:
                            entry["state"] = str(c["state"])[:16]
                        if "ports" in c:
                            entry["ports"] = str(c["ports"])[:48]
                        if "cpu" in c:
                            entry["cpu"] = round(float(c["cpu"]), 1)
                        if "mem_mb" in c:
                            entry["mem_mb"] = int(c["mem_mb"])
                        if "mem_limit_mb" in c:
                            entry["mem_limit_mb"] = int(c["mem_limit_mb"])
                        if "net_io" in c:
                            entry["net_io"] = str(c["net_io"])[:48]
                        out.append(entry)
                    return out
            except Exception:
                return []
        sock_path = "/var/run/docker.sock"
        if not os.path.exists(sock_path):
            return []
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.8)
                s.connect(sock_path)
                s.sendall(b"GET /containers/json?all=1 HTTP/1.0\r\nHost: localhost\r\n\r\n")
                chunks = []
                while True:
                    b = s.recv(65536)
                    if not b:
                        break
                    chunks.append(b)
            body = b"".join(chunks).split(b"\r\n\r\n", 1)[1]
            items = json.loads(body.decode("utf-8", errors="replace"))
            return [
                {
                    "name": str((c.get("Names") or ["?"])[0]).lstrip("/"),
                    "image": str(c.get("Image", "")),
                    "status": str(c.get("Status", "")),
                    "state": str(c.get("State", "")).lower(),
                }
                for c in items[:20]
            ]
        except Exception:
            return []

    @staticmethod
    def _custom_and_sms() -> tuple[list, list]:
        custom, sms = [], []
        try:
            src_custom = STATE_CUSTOM_JSON if STATE_CUSTOM_JSON.is_file() else ETC_CUSTOM_JSON
            if src_custom.is_file():
                data = json.loads(src_custom.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    custom = data[:32]
        except Exception:
            pass
        try:
            if SMS_INBOX.is_file():
                data = json.loads(SMS_INBOX.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    sms = data[:5]
        except Exception:
            pass
        return custom, sms

    def _encode_snapshots_unlocked(self, snap: dict) -> None:
        snap["control"] = control_snapshot(snap["screen"])
        self._latest_dict = snap
        self._full_bytes = json.dumps(snap, ensure_ascii=False).encode("utf-8")
        pub = dict(snap)
        pub["sms"] = []
        self._public_bytes = json.dumps(pub, ensure_ascii=False).encode("utf-8")

    def sample_once(self, guard: ScreenGuard) -> None:
        with self._sample_lock:
            custom, sms = self._custom_and_sms()
            up_p = Path("/proc/uptime")
            up_sec = float(up_p.read_text().split()[0]) if up_p.is_file() else 0.0
            cpu_info = self._cpu_and_temp()
            usb = usb_net_status()
            net_summary, net_details = self._network(usb)
            snap = {
                "host": socket.gethostname(),
                "kernel": KERNEL_LABEL,
                "uptime_sec": int(up_sec),
                "uptime_hr": round(up_sec / 3600.0, 1),
                "cpu": cpu_info,
                "gpu": self._gpu(float(cpu_info.get("temp_c", 0.0))),
                "mem": self._memory(),
                "disk": self._storage(),
                "net": net_summary,
                "net_details": net_details,
                "usb_net": usb,
                "bat": self._battery(),
                "docker": self._docker(),
                "custom": custom,
                "sms": sms,
                "screen": guard.status(),
            }
            self._encode_snapshots_unlocked(snap)

    def refresh_fast_fields(self, guard: ScreenGuard) -> None:
        with self._sample_lock:
            if not self._latest_dict:
                return
            snap = dict(self._latest_dict)
            custom, sms = self._custom_and_sms()
            snap["custom"] = custom
            snap["sms"] = sms
            snap["screen"] = guard.status()
            # A control POST can change the mode between full network samples.
            snap["usb_net"] = usb_net_status()
            self._update_usb_card(snap["net_details"], snap["usb_net"])
            self._encode_snapshots_unlocked(snap)

    def get_cached_bytes(self, include_sms: bool, guard: ScreenGuard) -> bytes:
        if self._full_bytes == b"{}":
            self.sample_once(guard)
        return self._full_bytes if include_sms else self._public_bytes

    def start_background_loop(self, guard: ScreenGuard) -> None:
        self.sample_once(guard)

        def _loop() -> None:
            while True:
                st = guard.status()
                ext_active = (time.monotonic() - self.last_external_req) <= 5.0
                interval = 2.0 if (st["awake"] or ext_active) else 15.0
                guard.wake_event.wait(timeout=interval)
                guard.wake_event.clear()
                self.sample_once(guard)

        threading.Thread(target=_loop, daemon=True).start()


def sanitize_custom_items(raw_items: object) -> list[dict[str, str]]:
    if not isinstance(raw_items, list):
        raise ValueError("custom items must be a JSON list")
    cleaned: list[dict[str, str]] = []
    for item in raw_items[:32]:
        if not isinstance(item, dict):
            raise ValueError("each custom item must be an object")
        cleaned.append(
            {
                "label": str(item.get("label", ""))[:64],
                "value": str(item.get("value", ""))[:128],
                "sub": str(item.get("sub", ""))[:128],
            }
        )
    return cleaned


_FALLBACK_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>K40S OLED Dashboard</title></head>
<body style="background:#000;color:#e8f0f7;font-family:system-ui,sans-serif;padding:24px;">
<h3>Redmi K40S OLED 仪表盘服务运行中 (:8090)</h3>
<p>未找到静态前端 /usr/share/munch-dashboard/index.html，请运行 build_dashboard.py 注入前端产物。</p>
</body>
</html>
"""
_HTML_CACHE: tuple[int, bytes] = (-1, b"")


def load_html_bytes(web_dir: Path | None = None) -> bytes:
    global _HTML_CACHE
    target_dir = web_dir if web_dir is not None else WEB_DIR
    idx = target_dir / "index.html"
    try:
        st = idx.stat()
        if web_dir is None and st.st_mtime_ns == _HTML_CACHE[0] and _HTML_CACHE[1]:
            return _HTML_CACHE[1]
        raw = idx.read_bytes()
        if web_dir is None:
            _HTML_CACHE = (st.st_mtime_ns, raw)
        return raw
    except OSError:
        return _FALLBACK_HTML.encode("utf-8")


HTML_PAGE = load_html_bytes().decode("utf-8", errors="replace")


def make_handler(guard: ScreenGuard, collector: MetricsCollector, token_getter=load_auth_token, gtasks_engine=None):
    control_lock = threading.Lock()
    if gtasks_engine is None:
        gtasks_engine = GTasksEngine()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def _send_raw(self, raw: bytes, content_type: str, code: int = 200, cache_ctrl: str = "") -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            if cache_ctrl:
                self.send_header("Cache-Control", cache_ctrl)
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:;",
            )
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, obj: object, code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_raw(raw, "application/json; charset=utf-8", code=code, cache_ctrl="no-store")

        def _has_valid_token(self) -> bool:
            expected = token_getter()
            if not expected:
                return False
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return False
            provided = auth[7:].strip()
            return bool(provided) and hmac.compare_digest(provided.encode(), expected.encode())

        def _is_trusted_local_kiosk(self) -> bool:
            if not is_loopback_addr(self.client_address[0]):
                return False
            if self.headers.get("Sec-Fetch-Site", "") not in ("", "none", "same-origin"):
                return False
            host = self.headers.get("Host", "")
            port = self.server.server_port
            if host not in (f"127.0.0.1:{port}", f"[::1]:{port}", f"localhost:{port}"):
                return False
            origins = self.headers.get_all("Origin", [])
            return not origins or origins == [f"http://{host}"]

        def do_GET(self) -> None:
            clean_path = self.path.split("?", 1)[0]
            if clean_path.startswith("/api/stats"):
                if not is_loopback_addr(self.client_address[0]):
                    collector.note_external_request()
                include_sms = self._has_valid_token() or self._is_trusted_local_kiosk()
                raw = collector.get_cached_bytes(include_sms=include_sms, guard=guard)
                self._send_raw(raw, "application/json; charset=utf-8", code=200)
            elif clean_path == "/api/hub":
                self._send_json(hub.load(STATE_HUB_JSON))
            elif clean_path == "/api/gtasks":
                try:
                    result = gtasks_engine.get_state()
                except (OSError, ValueError):
                    self._send_json({"error": "service unavailable"}, 503)
                    return
                self._send_json(result)
            elif clean_path.startswith("/static/"):
                fname = clean_path[len("/static/") :]
                mime = STATIC_MIME_TYPES.get(fname)
                fpath = (WEB_DIR / fname) if mime else None
                if mime and fpath and fpath.is_file():
                    self._send_raw(fpath.read_bytes(), mime, code=200, cache_ctrl="public, max-age=3600")
                else:
                    self._send_json({"error": "static asset not found"}, 404)
            else:
                self._send_raw(load_html_bytes(), "text/html; charset=utf-8", code=200)

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0]
            protected = path in ("/api/control", "/api/hub", "/api/gtasks")
            unauthorized = protected and not (self._has_valid_token() or self._is_trusted_local_kiosk())
            # A complete bridge snapshot may be larger than a single dashboard control message.
            limit = MAX_TASKS_BYTES if path == "/api/gtasks" and not unauthorized else MAX_POST_BYTES
            try:
                n = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                n = -1
            # Drain bounded bodies before closing HTTP/1.0, including rejected
            # requests. Unread bytes can reset the connection and lose the 401.
            payload = self.rfile.read(n) if 0 < n <= limit else b""
            if unauthorized:
                self._send_json({"error": "Bearer token required"}, 401)
                return
            if n < 0:
                self._send_json({"error": "invalid Content-Length"}, 400)
                return
            if n > limit:
                self._send_json({"error": f"payload exceeds {limit} bytes"}, 413)
                return
            ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, 400 if protected else 415)
                return
            try:
                body = json.loads(payload.decode("utf-8"))
            except (ValueError, RecursionError):
                self._send_json({"error": "malformed JSON body"}, 400)
                return

            if protected:
                try:
                    if path == "/api/hub":
                        result = hub.update(STATE_HUB_JSON, body)
                    elif path == "/api/gtasks":
                        result = gtasks_engine.handle_action(body)
                    else:
                        control.validate(body, allow_screen=True)
                        with control_lock:
                            hardware = {k: body[k] for k in control.HARDWARE & body.keys()}
                            if hardware:
                                control.request(hardware)
                            if control.SCREEN & body.keys() or "brightness_pct" in body:
                                guard.set_state(always_on=body.get("always_on"), pct=body.get("brightness_pct"),
                                                sleep_now=body.get("sleep_now", False), flipped=body.get("flipped"))
                            collector.refresh_fast_fields(guard)
                            result = {"ok": True, "control": control_snapshot(guard.status())}
                except (TypeError, ValueError):
                    self._send_json({"error": "invalid parameters"}, 400)
                    return
                except OSError:
                    self._send_json({"error": "service unavailable"}, 503)
                    return
                self._send_json(result)
            elif self.path.startswith("/api/screen"):
                if not (self._has_valid_token() or self._is_trusted_local_kiosk()):
                    self._send_json({"error": "Bearer token required"}, 401)
                    return
                if not isinstance(body, dict):
                    self._send_json({"error": "JSON object expected"}, 400)
                    return
                try:
                    st = guard.set_state(
                        always_on=body.get("always_on"),
                        pct=body.get("pct"),
                        sleep_now=bool(body.get("sleep_now", False)),
                        flipped=body.get("flipped"),
                    )
                except (TypeError, ValueError):
                    self._send_json({"error": "invalid screen parameter"}, 400)
                    return
                collector.refresh_fast_fields(guard)
                self._send_json(st)
            elif self.path.startswith("/api/custom"):
                if not self._has_valid_token():
                    self._send_json({"error": "Bearer token required"}, 401)
                    return
                raw_items = body if isinstance(body, list) else (body.get("items") if isinstance(body, dict) else None)
                try:
                    items = sanitize_custom_items(raw_items)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, 400)
                    return
                STATE_CUSTOM_JSON.parent.mkdir(parents=True, exist_ok=True)
                tmp = STATE_CUSTOM_JSON.with_suffix(".tmp")
                tmp.write_bytes(json.dumps(items, ensure_ascii=False, indent=2).encode())
                os.replace(tmp, STATE_CUSTOM_JSON)
                collector.refresh_fast_fields(guard)
                self._send_json({"ok": True, "count": len(items)})
            else:
                self._send_json({"error": "not found"}, 404)

    return Handler


def _self_test() -> None:
    import tempfile
    import urllib.error
    import urllib.request

    assert "innerHTML" not in HTML_PAGE, "XSS sink innerHTML must not exist in HTML_PAGE"

    with tempfile.TemporaryDirectory() as td:
        global STATE_CUSTOM_JSON, SMS_INBOX
        old_custom, old_inbox = STATE_CUSTOM_JSON, SMS_INBOX
        try:
            STATE_CUSTOM_JSON = Path(td) / "custom.json"
            SMS_INBOX = Path(td) / "inbox.json"
            SMS_INBOX.write_text(
                json.dumps([{"from": "+8610010", "text": "<b>Code 889922</b>"}]),
                encoding="utf-8",
            )
            guard = ScreenGuard(state_file=Path(td) / "state")
            collector = MetricsCollector()
            collector.sample_once(guard)
            saved_cpu = collector.prev_cpu
            saved_net = collector.prev_net

            tok = "test-secret-token-123456"
            handler = make_handler(guard, collector, token_getter=lambda: tok, gtasks_engine=GTasksEngine(Path(td)))
            srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                # 1. Multiple concurrent GET /api/stats must not mutate prev_cpu / prev_net
                for _ in range(5):
                    with urllib.request.urlopen(f"{base}/api/stats", timeout=3) as r:
                        d = json.loads(r.read().decode("utf-8"))
                        assert len(d["sms"]) == 1
                        assert d["bat"]["mode"] in ("bypass", "charging", "discharging")
                        assert isinstance(d["bat"]["bypass_active"], bool)
                assert collector.prev_cpu == saved_cpu and collector.prev_net == saved_net

                # 2. Cross-origin / untrusted request hides SMS
                req_xo = urllib.request.Request(f"{base}/api/stats", headers={"Origin": "https://evil.example"})
                with urllib.request.urlopen(req_xo, timeout=3) as r:
                    assert json.loads(r.read().decode("utf-8"))["sms"] == []

                # 3. Unauthenticated POST /api/custom rejected with 401 even on 127.0.0.1
                req_unauth = urllib.request.Request(
                    f"{base}/api/custom",
                    data=b'[{"label":"x","value":"1"}]',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req_unauth, timeout=3)
                    raise AssertionError("Expected 401")
                except urllib.error.HTTPError as e:
                    assert e.code == 401

                # 4. Wrong Content-Type -> 415; malformed JSON -> 400
                req_ct = urllib.request.Request(
                    f"{base}/api/custom",
                    data=b"{}",
                    headers={"Content-Type": "text/plain", "Authorization": f"Bearer {tok}"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req_ct, timeout=3)
                    raise AssertionError("Expected 415")
                except urllib.error.HTTPError as e:
                    assert e.code == 415

                req_bad = urllib.request.Request(
                    f"{base}/api/custom",
                    data=b"{not-json",
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                    method="POST",
                )
                try:
                    urllib.request.urlopen(req_bad, timeout=3)
                    raise AssertionError("Expected 400")
                except urllib.error.HTTPError as e:
                    assert e.code == 400

                # 5. Authenticated POST /api/custom with HTML tags stored cleanly as data
                tag_card = json.dumps([{"label": "<u>GPU</u>", "value": "58 C", "sub": "<b>ok</b>"}]).encode()
                req_ok = urllib.request.Request(
                    f"{base}/api/custom",
                    data=tag_card,
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                    method="POST",
                )
                with urllib.request.urlopen(req_ok, timeout=3) as r:
                    assert json.loads(r.read().decode("utf-8"))["count"] == 1
                with urllib.request.urlopen(f"{base}/api/stats", timeout=3) as r:
                    st_after = json.loads(r.read().decode("utf-8"))
                    assert st_after["custom"][0]["label"] == "<u>GPU</u>"

                # Tasks are readable offline. Only trusted writes may access the queue.
                url = f"{base}/api/gtasks"
                headers = {"Content-Type": "application/json", "Origin": "https://evil.example"}
                add = b'{"action":"add_task","title":"offline"}'
                try:
                    urllib.request.urlopen(urllib.request.Request(url, add, headers), timeout=3)
                    raise AssertionError("Expected 401")
                except urllib.error.HTTPError as e:
                    assert e.code == 401 and json.load(e) == {"error": "Bearer token required"}
                headers["Authorization"] = f"Bearer {tok}"
                with urllib.request.urlopen(urllib.request.Request(url, add, headers), timeout=3) as r:
                    assert json.load(r)["status"]["pending_ops"] == 1
                login = json.dumps({"action": "build_auth_url", "client_id": "test-id",
                                    "client_secret": "never-echo-this"}).encode()
                for req in (urllib.request.Request(url, login, headers), url):
                    with urllib.request.urlopen(req, timeout=3) as r:
                        raw = r.read()
                        assert json.loads(raw)["tasks"][0]["title"] == "offline"
                        for private in (b"client_secret", b"access_token", b"refresh_token", b"never-echo-this"):
                            assert private not in raw
            finally:
                srv.shutdown()
                srv.server_close()
        finally:
            STATE_CUSTOM_JSON, SMS_INBOX = old_custom, old_inbox

    print("munch-dashboard self-test: PASS")


def main() -> int:
    ap = argparse.ArgumentParser(description="K40S OLED Touch Dashboard & Burn-in Guard")
    ap.add_argument("--self-test", action="store_true", help="Run security, XSS, and caching self-tests")
    args = ap.parse_args()
    if args.self_test:
        _self_test()
        return 0

    guard = ScreenGuard()
    collector = MetricsCollector()
    collector.start_background_loop(guard)
    guard.run_loops(on_change=lambda: collector.refresh_fast_fields(guard))
    handler_cls = make_handler(guard, collector)

    if ":" in BIND_HOST:
        class DualStackServer(ThreadingHTTPServer):
            address_family = socket.AF_INET6

            def server_bind(self):
                if BIND_HOST == "::":
                    self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                super().server_bind()

        srv: ThreadingHTTPServer = DualStackServer((BIND_HOST, PORT), handler_cls)
    else:
        srv = ThreadingHTTPServer((BIND_HOST, PORT), handler_cls)

    print(f"munch-dashboard listening on [{BIND_HOST}]:{PORT}", flush=True)
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
