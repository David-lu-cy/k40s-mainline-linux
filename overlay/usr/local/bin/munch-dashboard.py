#!/usr/bin/env python3
"""Lean zero-dependency OLED Touch Dashboard & Burn-in Guard for Redmi K40S (munch)."""

from __future__ import annotations

import argparse
import glob
import hmac
import json
import os
import select
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("MUNCH_DASH_PORT", "8090"))
BIND_HOST = os.environ.get("MUNCH_DASH_BIND", "::")
WLOPM_ENABLED = os.environ.get("MUNCH_WLOPM", "1") != "0"
ETC_CUSTOM_JSON = Path(os.environ.get("MUNCH_DASH_ETC_CUSTOM", "/etc/munch-dashboard/custom.json"))
STATE_CUSTOM_JSON = Path(os.environ.get("MUNCH_DASH_CUSTOM", "/var/lib/munch-dashboard/custom.json"))
TOKEN_PATH = Path(os.environ.get("MUNCH_DASH_TOKEN_FILE", "/etc/munch-dashboard/token"))
SMS_INBOX = Path(os.environ.get("MUNCH_DASH_SMS_INBOX", "/var/lib/munch-modem/inbox.json"))
MODEM_STATUS_JSON = Path(os.environ.get("MUNCH_MODEM_STATUS", "/run/munch-modem/status.json"))
SCREEN_STATE_FILE = Path(os.environ.get("MUNCH_DASH_SCREEN_STATE", "/run/munch-dashboard/state"))
MAX_POST_BYTES = 65536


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

    def __init__(self, state_file: Path = SCREEN_STATE_FILE) -> None:
        self.lock = threading.Lock()
        self.wake_event = threading.Event()
        self.state_file = state_file
        self.always_on = False
        self.flipped = False
        self.timeout_sec = 45
        self.target_pct = 35
        self.is_awake = True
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
            tmp.write_text(f"{1 if awake else 0} {1 if flipped else 0} {1 if WLOPM_ENABLED else 0}\n", encoding="utf-8")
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
            self.last_active = time.monotonic()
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
                        self._apply_panel_state(awake=False, pct=0, flipped=self.flipped)
                        slept = True
            if slept and on_change:
                on_change()

    def _evdev_wake_loop(self, on_change=None) -> None:
        fds: list[int] = []
        while True:
            if not fds:
                for ev in glob.glob("/dev/input/event*"):
                    try:
                        fds.append(os.open(ev, os.O_RDONLY | os.O_NONBLOCK))
                    except OSError:
                        pass
            if not fds:
                time.sleep(5.0)
                continue
            try:
                r, _, _ = select.select(fds, [], [], 3.0)
                if r:
                    for fd in r:
                        try:
                            os.read(fd, 512)
                        except OSError:
                            pass
                    if self.touch_wake() and on_change:
                        on_change()
            except Exception:
                for fd in fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                fds = []
                time.sleep(2.0)


class MetricsCollector:
    """Single-threaded background sampler producing immutable JSON bytes for lock-free HTTP reads."""

    def __init__(self) -> None:
        self._sample_lock = threading.Lock()
        self.prev_cpu: tuple[int, int] | None = None
        self.prev_net: tuple[float, dict[str, tuple[int, int]]] | None = None
        self.cached_ips: tuple[float, dict[str, list[str]]] = (0.0, {})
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

        return {"pct": max(0.0, usage), "ghz": round(max_khz / 1_000_000.0, 2), "temp_c": round(peak_c, 1)}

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
            return {"used_gb": 0.0, "total_gb": 0.0, "pct": 0.0}
        st = os.statvfs("/")
        tot = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, tot - free)
        return {
            "used_gb": round(used / (1024**3), 1),
            "total_gb": round(tot / (1024**3), 1),
            "pct": round(100.0 * used / max(1, tot), 1),
        }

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

    def _network(self) -> dict:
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

        if now - self.cached_ips[0] > 6.0:
            ip_map: dict[str, list[str]] = {}
            try:
                out = subprocess.check_output(["ip", "-j", "addr"], timeout=1.5).decode()
                for entry in json.loads(out):
                    ifname = entry.get("ifname", "")
                    addrs = [
                        ai.get("local", "")
                        for ai in entry.get("addr_info", [])
                        if ai.get("scope") == "global" and ai.get("local")
                    ]
                    if addrs:
                        ip_map[ifname] = addrs
            except Exception:
                pass
            self.cached_ips = (now, ip_map)

        total_rx = round(sum(v["rx_kbps"] for v in rates.values()), 1)
        total_tx = round(sum(v["tx_kbps"] for v in rates.values()), 1)
        return {
            "total_rx_kbps": total_rx,
            "total_tx_kbps": total_tx,
            "interfaces": {
                k: {"rates": rates.get(k, {"rx_kbps": 0.0, "tx_kbps": 0.0}), "ips": self.cached_ips[1].get(k, [])}
                for k in sorted(cur.keys())
                if k.startswith(("wl", "rmnet", "wwan", "mhi", "usb", "eth", "en"))
            },
            "modem": self._read_modem_summary(cur),
        }

    @staticmethod
    def _battery() -> dict:
        cap, status, temp_c = 0, "Unknown", 0.0
        for psy in Path("/sys/class/power_supply").glob("*"):
            t = (psy / "type").read_text().strip() if (psy / "type").exists() else ""
            if t == "Battery":
                try:
                    cap = int((psy / "capacity").read_text().strip())
                except Exception:
                    pass
                try:
                    status = (psy / "status").read_text().strip()
                except Exception:
                    pass
                try:
                    temp_c = round(int((psy / "temp").read_text().strip()) / 10.0, 1)
                except Exception:
                    pass
                break
        return {"pct": cap, "status": status, "temp_c": temp_c}

    @staticmethod
    def _docker() -> list[dict]:
        sock_path = "/var/run/docker.sock"
        if not os.path.exists(sock_path):
            return []
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(0.8)
                s.connect(sock_path)
                s.sendall(b"GET /containers/json HTTP/1.0\r\nHost: localhost\r\n\r\n")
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
                }
                for c in items[:12]
            ]
        except Exception:
            return []

    @staticmethod
    def _custom_and_sms() -> tuple[list, list]:
        custom, sms = [], []
        src_custom = STATE_CUSTOM_JSON if STATE_CUSTOM_JSON.is_file() else ETC_CUSTOM_JSON
        if src_custom.is_file():
            try:
                data = json.loads(src_custom.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    custom = data[:32]
            except Exception:
                pass
        if SMS_INBOX.is_file():
            try:
                data = json.loads(SMS_INBOX.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    sms = data[:5]
            except Exception:
                pass
        return custom, sms

    def _encode_snapshots_unlocked(self, snap: dict) -> None:
        self._latest_dict = snap
        self._full_bytes = json.dumps(snap, ensure_ascii=False).encode("utf-8")
        pub = dict(snap)
        pub["sms"] = []
        self._public_bytes = json.dumps(pub, ensure_ascii=False).encode("utf-8")

    def sample_once(self, guard: ScreenGuard) -> None:
        with self._sample_lock:
            custom, sms = self._custom_and_sms()
            up_p = Path("/proc/uptime")
            up_hr = round(float(up_p.read_text().split()[0]) / 3600.0, 1) if up_p.is_file() else 0.0
            snap = {
                "host": socket.gethostname(),
                "uptime_hr": up_hr,
                "cpu": self._cpu_and_temp(),
                "mem": self._memory(),
                "disk": self._storage(),
                "net": self._network(),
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


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>K40S Mainline Server Landscape Cockpit</title>
<style>
  :root { --bg:#000000; --card:#090c11; --line:#1a2332; --fg:#eaf0f8; --sub:#7d8ea8; --acc:#00e5ff; --ok:#00e676; --warn:#ffb300; }
  * { box-sizing:border-box; margin:0; padding:0; user-select:none; -webkit-tap-highlight-color:transparent; }
  html, body { width:100%; height:100%; background:var(--bg); color:var(--fg); font-family:system-ui,-apple-system,"Noto Sans CJK SC",sans-serif; overflow:hidden; }
  /* Fallback CSS rotation only when opened in an unrotated portrait browser; Wayland kiosk uses native wlr-randr 90/270deg */
  #stage { width:100vw; height:100vh; display:flex; flex-direction:column; padding:10px 16px; }
  @media (orientation: portrait) {
    #stage {
      position:fixed;
      top:0;
      left:100vw;
      width:100vh;
      height:100vw;
      transform-origin:0 0;
      transform:rotate(90deg);
    }
    #stage.flip {
      top:100vh;
      left:0;
      transform:rotate(-90deg);
    }
  }
  #orbit { width:100%; height:100%; display:flex; flex-direction:column; justify-content:space-between; gap:8px; transition:transform 1.2s ease; }
  .top { display:flex; justify-content:space-between; align-items:center; gap:10px; padding-bottom:6px; border-bottom:1px solid var(--line); }
  .brand { display:flex; align-items:baseline; gap:10px; }
  .title { font-size:18px; font-weight:700; letter-spacing:0.4px; }
  .meta { font-size:12px; color:var(--sub); }
  .top-right { display:flex; align-items:center; gap:8px; }
  .tabs { display:flex; gap:6px; }
  .tab { background:var(--card); border:1px solid var(--line); color:var(--sub); padding:6px 12px; border-radius:9px; font-weight:600; font-size:13px; }
  .tab.active { border-color:var(--acc); color:var(--acc); background:#041821; }
  .badge { font-size:12px; color:var(--ok); background:#002613; padding:5px 10px; border-radius:99px; border:1px solid #005c30; white-space:nowrap; }
  .badge.cell { color:var(--acc); background:#031b26; border-color:#07475e; }
  .pane { flex:1; min-height:0; display:grid; gap:10px; }
  #p0 { grid-template-columns:1fr 1fr 1fr 1.45fr; }
  #p1 { grid-template-columns:1fr 1.15fr 1.15fr; }
  .hidden { display:none !important; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:13px; padding:11px 13px; display:flex; flex-direction:column; justify-content:space-between; min-height:0; overflow:hidden; }
  .lbl { font-size:12px; color:var(--sub); display:flex; justify-content:space-between; align-items:center; gap:6px; }
  .big { font-size:27px; font-weight:700; font-variant-numeric:tabular-nums; margin:4px 0; }
  .substat { font-size:12px; color:var(--sub); }
  .bar { height:7px; background:#141b26; border-radius:6px; overflow:hidden; margin-top:6px; }
  .fill { height:100%; background:linear-gradient(90deg,var(--acc),var(--ok)); transition:width 0.4s; }
  svg { width:100%; height:54px; margin:4px 0; background:#05070a; border-radius:7px; flex-shrink:0; }
  .ips { font-size:11px; color:var(--sub); line-height:1.4; word-break:break-all; font-family:monospace; overflow-y:auto; max-height:56px; white-space:pre-line; }
  .scroll-list { flex:1; overflow-y:auto; margin-top:6px; font-size:12px; color:var(--sub); }
  .ctrl { display:flex; justify-content:space-between; align-items:center; gap:8px; background:var(--card); border:1px solid var(--line); border-radius:12px; padding:7px 11px; }
  .btn-group { display:flex; align-items:center; gap:6px; }
  .btn { background:#101824; color:var(--fg); border:1px solid var(--line); border-radius:9px; padding:7px 11px; font-size:12px; font-weight:600; white-space:nowrap; }
  .btn:active { background:#1a293d; }
  .btn.on { border-color:var(--warn); color:var(--warn); background:#1f1603; }
  .br-pill { font-size:12px; color:var(--acc); min-width:68px; text-align:center; font-variant-numeric:tabular-nums; font-weight:600; }
  .row { display:flex; justify-content:space-between; gap:8px; padding:5px 0; border-bottom:1px solid #121822; font-size:12px; }
  .row:last-child { border-bottom:none; }
  .ok-txt { color:var(--ok); }
  .sub-txt { color:var(--sub); font-weight:400; }
</style>
</head>
<body>
<div id="stage">
  <div id="orbit">
    <div class="top">
      <div class="brand">
        <div class="title" id="host">k40s-linux</div>
        <div class="meta" id="up">Linux 7.4 Mainline · Uptime 0h</div>
      </div>
      <div class="top-right">
        <div class="tabs">
          <div class="tab active" onclick="showTab(0)">总览仪表盘</div>
          <div class="tab" onclick="showTab(1)">容器 · 短信 · 扩展</div>
        </div>
        <div class="badge cell" id="modem">5G 待机</div>
        <div class="badge" id="bat">--%</div>
      </div>
    </div>

    <div id="p0" class="pane">
      <div class="card">
        <div class="lbl"><span>骁龙 870 CPU</span><span id="ctemp">-- °C</span></div>
        <div>
          <div class="big"><span id="cpct">0</span>%</div>
          <div class="substat">最高主频 <span id="cghz">0.00 GHz</span> · 8 核 Kryo 585</div>
        </div>
        <div class="bar"><div class="fill" id="cbar" style="width:0%"></div></div>
      </div>

      <div class="card">
        <div class="lbl"><span>内存 / ZRAM</span><span id="mpct">0%</span></div>
        <div>
          <div class="big"><span id="mused">0</span> <span style="font-size:14px;color:var(--sub)">/ <span id="mtot">0</span>G</span></div>
          <div class="substat" id="swap">ZSTD-ZRAM 0 / 4.0 GiB</div>
        </div>
        <div class="bar"><div class="fill" id="mbar" style="width:0%"></div></div>
      </div>

      <div class="card">
        <div class="lbl"><span>UFS 3.1 全盘 (/)</span><span id="dpct">0%</span></div>
        <div>
          <div class="big"><span id="dused">0</span> <span style="font-size:14px;color:var(--sub)">/ <span id="dtot">0</span>G</span></div>
          <div class="substat" id="dfree">剩余可用 -- GiB</div>
        </div>
        <div class="bar"><div class="fill" id="dbar" style="width:0%"></div></div>
      </div>

      <div class="card">
        <div class="lbl">
          <span>实时网速</span>
          <span>↓ <b id="rx" style="color:var(--ok)">0 KB/s</b> &nbsp; ↑ <b id="tx" style="color:var(--acc)">0 KB/s</b></span>
        </div>
        <svg viewBox="0 0 240 54" preserveAspectRatio="none">
          <polyline id="rxline" fill="none" stroke="#00e676" stroke-width="2" points=""/>
          <polyline id="txline" fill="none" stroke="#00e5ff" stroke-width="1.6" points=""/>
        </svg>
        <div class="ips" id="ips">正在读取网络地址...</div>
      </div>
    </div>

    <div id="p1" class="pane hidden">
      <div class="card">
        <div class="lbl"><span>Docker 容器</span><span id="dcnt">0</span></div>
        <div class="scroll-list" id="dlist">未检测到运行中的容器</div>
      </div>
      <div class="card">
        <div class="lbl"><span>SIM 短信收件箱</span></div>
        <div class="scroll-list" id="slist">暂无新短信</div>
      </div>
      <div class="card">
        <div class="lbl"><span>自定义参数 (/api/custom)</span></div>
        <div class="scroll-list" id="clist">可通过带 Token 的 POST /api/custom 推送指标</div>
      </div>
    </div>

    <div class="ctrl">
      <div class="btn-group">
        <button class="btn" id="aobtn" onclick="toggleAO()">45s 自动息屏</button>
        <button class="btn" onclick="flipScreen()">↻ 翻转 180°</button>
      </div>
      <div class="btn-group">
        <button class="btn" onclick="stepBr(-15)">亮度 -</button>
        <span class="br-pill" id="brlbl">☀️ 35%</span>
        <button class="btn" onclick="stepBr(15)">亮度 +</button>
      </div>
      <div class="btn-group">
        <button class="btn" onclick="sleepNow()">立即息屏</button>
      </div>
    </div>
  </div>
</div>

<script>
let alwaysOn = false, curBr = 35, panelAwake = true;
let flipped = localStorage.getItem('munch_flip') === '1';
let rxHist = Array(44).fill(0), txHist = Array(44).fill(0);
let pollTimer = null;

function applyFlip() { document.getElementById('stage').classList.toggle('flip', flipped); }
applyFlip();

function fmtRate(k) { return k >= 1024 ? (k/1024).toFixed(2)+' MB/s' : k.toFixed(1)+' KB/s'; }
function showTab(idx) {
  document.getElementById('p0').classList.toggle('hidden', idx!==0);
  document.getElementById('p1').classList.toggle('hidden', idx!==1);
  document.querySelectorAll('.tab').forEach((el,i)=>el.classList.toggle('active', i===idx));
  pingWake();
}
function poly(arr, maxV) {
  return arr.map((v,i)=>`${(i*240/(arr.length-1)).toFixed(1)},${(52 - Math.min(48, (v/maxV)*48)).toFixed(1)}`).join(' ');
}
function renderRows(container, emptyText, items, buildRow) {
  container.replaceChildren();
  if (!items || !items.length) {
    container.textContent = emptyText;
    return;
  }
  const frag = document.createDocumentFragment();
  for (const item of items) {
    const row = document.createElement('div');
    row.className = 'row';
    buildRow(row, item);
    frag.appendChild(row);
  }
  container.appendChild(frag);
}
async function postScreen(body) {
  try {
    const r = await fetch('/api/screen',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if (r.ok) scheduleNext(150);
    return await r.json();
  } catch (e) { return null; }
}
function pingWake() { postScreen({}); }
function toggleAO() { alwaysOn = !alwaysOn; postScreen({always_on: alwaysOn}); }
function stepBr(delta) {
  curBr = Math.max(5, Math.min(100, curBr + delta));
  document.getElementById('brlbl').textContent = `☀️ ${curBr}%`;
  postScreen({pct: curBr});
}
function flipScreen() {
  flipped = !flipped;
  localStorage.setItem('munch_flip', flipped ? '1' : '0');
  applyFlip();
  postScreen({flipped: flipped});
}
function sleepNow() { postScreen({sleep_now: true}); }
document.addEventListener('pointerdown', () => { if (!panelAwake) pingWake(); }, {passive:true});

function scheduleNext(ms) {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = setTimeout(tick, ms);
}

async function tick() {
  let nextMs = 1500;
  try {
    const r = await fetch('/api/stats');
    const d = await r.json();
    panelAwake = Boolean(d.screen && d.screen.awake);
    if (!panelAwake && location.hostname === '127.0.0.1') {
      scheduleNext(5000);
      return;
    }
    document.getElementById('host').textContent = d.host;
    document.getElementById('up').textContent = `Linux 7.4 · 运行 ${d.uptime_hr}h` + (d.screen.sleep_in_sec!==null ? ` · ${d.screen.sleep_in_sec}s 息屏` : ' · 常亮');
    document.getElementById('bat').textContent = `⚡ ${d.bat.pct}% (${d.bat.temp_c}°C)`;
    document.getElementById('modem').textContent = d.net.modem;
    document.getElementById('cpct').textContent = d.cpu.pct;
    document.getElementById('cghz').textContent = `${d.cpu.ghz} GHz`;
    document.getElementById('ctemp').textContent = `${d.cpu.temp_c} °C`;
    document.getElementById('cbar').style.width = `${Math.min(100,d.cpu.pct)}%`;

    document.getElementById('mused').textContent = d.mem.used_gb;
    document.getElementById('mtot').textContent = d.mem.total_gb;
    document.getElementById('mpct').textContent = `${d.mem.pct}%`;
    document.getElementById('swap').textContent = `ZRAM ${d.mem.swap_used_gb} / ${d.mem.swap_total_gb} GiB`;
    document.getElementById('mbar').style.width = `${d.mem.pct}%`;

    document.getElementById('dused').textContent = d.disk.used_gb;
    document.getElementById('dtot').textContent = d.disk.total_gb;
    document.getElementById('dpct').textContent = `${d.disk.pct}%`;
    document.getElementById('dfree').textContent = `可用 ${(d.disk.total_gb - d.disk.used_gb).toFixed(1)} GiB`;
    document.getElementById('dbar').style.width = `${d.disk.pct}%`;

    document.getElementById('rx').textContent = fmtRate(d.net.total_rx_kbps);
    document.getElementById('tx').textContent = fmtRate(d.net.total_tx_kbps);

    rxHist.push(d.net.total_rx_kbps); rxHist.shift();
    txHist.push(d.net.total_tx_kbps); txHist.shift();
    const peak = Math.max(64, ...rxHist, ...txHist);
    document.getElementById('rxline').setAttribute('points', poly(rxHist, peak));
    document.getElementById('txline').setAttribute('points', poly(txHist, peak));

    const ipLines = [];
    for (const [ifc, info] of Object.entries(d.net.interfaces)) {
      if (info.ips && info.ips.length) ipLines.push(`${ifc}: ${info.ips.join(' | ')}`);
    }
    document.getElementById('ips').textContent = ipLines.length ? ipLines.join('\n') : '无活动 IP';

    alwaysOn = d.screen.always_on;
    curBr = d.screen.brightness_pct;
    document.getElementById('brlbl').textContent = `☀️ ${curBr}%`;
    const btn = document.getElementById('aobtn');
    btn.textContent = alwaysOn ? '常亮已锁' : '45s 自动息屏';
    btn.classList.toggle('on', alwaysOn);

    document.getElementById('dcnt').textContent = d.docker.length;
    renderRows(document.getElementById('dlist'), '未检测到运行中的容器', d.docker, (row, c) => {
      const b = document.createElement('b');
      b.textContent = c.name || '';
      const sp = document.createElement('span');
      sp.className = 'ok-txt';
      sp.textContent = c.status || '';
      row.append(b, sp);
    });
    renderRows(document.getElementById('clist'), '使用 Bearer Token 调用 POST /api/custom 添加', d.custom, (row, c) => {
      const lbl = document.createElement('span');
      lbl.textContent = c.label || '';
      const val = document.createElement('b');
      val.textContent = (c.value || '') + (c.sub ? ' ' : '');
      if (c.sub) {
        const sm = document.createElement('small');
        sm.className = 'sub-txt';
        sm.textContent = c.sub;
        val.appendChild(sm);
      }
      row.append(lbl, val);
    });
    renderRows(document.getElementById('slist'), '暂无新短信（远程访问需 Bearer Token）', d.sms, (row, s) => {
      const sender = document.createElement('span');
      sender.textContent = s.from || '';
      const body = document.createElement('span');
      body.textContent = s.text || '';
      row.append(sender, body);
    });
  } catch (e) {
    nextMs = 3000;
  }
  scheduleNext(nextMs);
}
tick();

// OLED pixel-shift anti-burn-in (+/- 4px every 60s while panel is awake)
setInterval(() => {
  if (!panelAwake) return;
  const dx = Math.floor(Math.random()*9) - 4;
  const dy = Math.floor(Math.random()*9) - 4;
  document.getElementById('orbit').style.transform = `translate(${dx}px,${dy}px)`;
}, 60000);
</script>
</body>
</html>
"""


def make_handler(guard: ScreenGuard, collector: MetricsCollector, token_getter=load_auth_token):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            return

        def _send_raw(self, raw: bytes, content_type: str, code: int = 200) -> None:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; img-src 'self' data:;",
            )
            self.end_headers()
            self.wfile.write(raw)

        def _send_json(self, obj: object, code: int = 200) -> None:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send_raw(raw, "application/json; charset=utf-8", code=code)

        def _has_valid_token(self) -> bool:
            expected = token_getter()
            if not expected:
                return False
            auth = self.headers.get("Authorization", "")
            if not auth.startswith("Bearer "):
                return False
            provided = auth[7:].strip()
            return bool(provided) and hmac.compare_digest(provided, expected)

        def _is_trusted_local_kiosk(self) -> bool:
            if not is_loopback_addr(self.client_address[0]):
                return False
            if self.headers.get("Sec-Fetch-Site", "") == "cross-site":
                return False
            origin = self.headers.get("Origin", "")
            if origin and not origin.startswith(("http://127.0.0.1:", "http://[::1]:", "http://localhost:")):
                return False
            return True

        def do_GET(self) -> None:
            if self.path.startswith("/api/stats"):
                if not is_loopback_addr(self.client_address[0]):
                    collector.note_external_request()
                include_sms = self._has_valid_token() or self._is_trusted_local_kiosk()
                raw = collector.get_cached_bytes(include_sms=include_sms, guard=guard)
                self._send_raw(raw, "application/json; charset=utf-8", code=200)
            else:
                self._send_raw(HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8", code=200)

        def do_POST(self) -> None:
            ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json":
                self._send_json({"error": "Content-Type must be application/json"}, 415)
                return

            raw_cl = self.headers.get("Content-Length", "0")
            try:
                n = int(raw_cl)
            except ValueError:
                self._send_json({"error": "invalid Content-Length"}, 400)
                return
            if n < 0:
                self._send_json({"error": "negative Content-Length"}, 400)
                return
            if n > MAX_POST_BYTES:
                self._send_json({"error": f"payload exceeds {MAX_POST_BYTES} bytes"}, 413)
                return

            try:
                payload = self.rfile.read(n).decode("utf-8") if n > 0 else "{}"
                body = json.loads(payload or "{}")
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json({"error": "malformed JSON body"}, 400)
                return

            if self.path.startswith("/api/screen"):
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
                tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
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
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(guard, collector, token_getter=lambda: tok))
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
