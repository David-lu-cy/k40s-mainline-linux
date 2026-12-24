#!/usr/bin/env python3
"""Lean zero-dependency OLED Touch Dashboard & Burn-in Guard for Redmi K40S (munch)."""

from __future__ import annotations

import glob
import json
import os
import re
import select
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("MUNCH_DASH_PORT", "8090"))
CUSTOM_JSON = Path("/etc/munch-dashboard/custom.json")
SMS_INBOX = Path("/var/lib/munch-modem/inbox.json")


class ScreenGuard:
    """Controls hardware backlight & listens to /dev/input/event* for instant touch/key wake."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.always_on = False
        self.flipped = False
        self.timeout_sec = 45
        self.target_pct = 35
        self.is_awake = True
        self.last_active = time.monotonic()
        self.bl_dir = self._find_backlight()
        self.max_br = self._read_int(self.bl_dir / "max_brightness", 2047) if self.bl_dir else 2047
        self.apply_brightness(self.target_pct)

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

    def _write_sysfs(self, p: Path, val: str) -> None:
        try:
            p.write_text(val)
        except Exception:
            pass

    def apply_brightness(self, pct: int) -> None:
        pct = max(0, min(100, pct))
        if self.bl_dir:
            raw = int(round(self.max_br * (pct / 100.0)))
            if pct > 0 and raw == 0:
                raw = 1
            self._write_sysfs(self.bl_dir / "brightness", str(raw))

    def touch_wake(self) -> None:
        with self.lock:
            self.last_active = time.monotonic()
            if not self.is_awake:
                self.is_awake = True
                self.apply_brightness(self.target_pct)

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
                self.apply_brightness(0)
            else:
                self.last_active = time.monotonic()
                self.is_awake = True
                self.apply_brightness(self.target_pct)
            return self.status()

    def status(self) -> dict:
        rem = max(0, int(self.timeout_sec - (time.monotonic() - self.last_active)))
        return {
            "always_on": self.always_on,
            "flipped": self.flipped,
            "brightness_pct": self.target_pct,
            "awake": self.is_awake,
            "sleep_in_sec": None if self.always_on else rem,
        }

    def run_loops(self) -> None:
        threading.Thread(target=self._idle_loop, daemon=True).start()
        threading.Thread(target=self._evdev_wake_loop, daemon=True).start()

    def _idle_loop(self) -> None:
        while True:
            time.sleep(1.0)
            with self.lock:
                if not self.always_on and self.is_awake:
                    if time.monotonic() - self.last_active >= self.timeout_sec:
                        self.is_awake = False
                        self.apply_brightness(0)

    def _evdev_wake_loop(self) -> None:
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
                    self.touch_wake()
            except Exception:
                for fd in fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                fds = []
                time.sleep(2.0)


class MetricsCollector:
    def __init__(self) -> None:
        self.prev_cpu: tuple[int, int] | None = None
        self.prev_net: tuple[float, dict[str, tuple[int, int]]] | None = None
        self.cached_modem: tuple[float, str] = (0.0, "未启用")
        self.cached_ips: tuple[float, dict[str, list[str]]] = (0.0, {})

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
        info: dict[str, int] = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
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
        st = os.statvfs("/")
        tot = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        used = max(0, tot - free)
        return {
            "used_gb": round(used / (1024**3), 1),
            "total_gb": round(tot / (1024**3), 1),
            "pct": round(100.0 * used / max(1, tot), 1),
        }

    def _network(self) -> dict:
        now = time.monotonic()
        cur: dict[str, tuple[int, int]] = {}
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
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

        if now - self.cached_ips[0] > 5.0:
            ip_map: dict[str, list[str]] = {}
            try:
                out = subprocess.check_output(["ip", "-j", "addr"], timeout=1.5).decode()
                for entry in json.loads(out):
                    ifname = entry.get("ifname", "")
                    addrs = []
                    for ai in entry.get("addr_info", []):
                        local = ai.get("local", "")
                        scope = ai.get("scope", "")
                        if scope == "global" and local:
                            addrs.append(local)
                    if addrs:
                        ip_map[ifname] = addrs
            except Exception:
                pass
            self.cached_ips = (now, ip_map)

        if now - self.cached_modem[0] > 15.0:
            m_txt = "待机 (按需启动)"
            if Path("/usr/local/sbin/sdx55-qmi").exists() and any(
                k.startswith(("rmnet", "mhi", "wwan")) for k in cur
            ):
                try:
                    m_txt = (
                        subprocess.check_output(
                            ["/usr/local/sbin/sdx55-qmi", "-t", "800", "network"],
                            timeout=1.5,
                            stderr=subprocess.DEVNULL,
                        )
                        .decode()
                        .strip()
                        or "在线"
                    )
                    m_txt = re.sub(r"\b(460-0?1)\s+[^\s,]*\?[^\s,]*", r"\1 中国联通", m_txt)
                except Exception:
                    m_txt = "5G/4G 模块已就绪"
            self.cached_modem = (now, m_txt)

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
            "modem": self.cached_modem[1],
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
                    "name": (c.get("Names") or ["?"])[0].lstrip("/"),
                    "image": c.get("Image", ""),
                    "status": c.get("Status", ""),
                }
                for c in items[:12]
            ]
        except Exception:
            return []

    @staticmethod
    def _custom_and_sms() -> tuple[list, list]:
        custom, sms = [], []
        if CUSTOM_JSON.is_file():
            try:
                custom = json.loads(CUSTOM_JSON.read_text(encoding="utf-8"))
            except Exception:
                pass
        if SMS_INBOX.is_file():
            try:
                sms = json.loads(SMS_INBOX.read_text(encoding="utf-8"))[:5]
            except Exception:
                pass
        return custom, sms

    def snapshot(self, guard: ScreenGuard) -> dict:
        custom, sms = self._custom_and_sms()
        return {
            "host": socket.gethostname(),
            "uptime_hr": round(float(Path("/proc/uptime").read_text().split()[0]) / 3600.0, 1),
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
  /* Auto-rotate 90deg into 20:9 widescreen landscape when displayed on portrait phone panel */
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
  @media (orientation: landscape) {
    #stage.flip { transform:rotate(180deg); }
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
  .ips { font-size:11px; color:var(--sub); line-height:1.4; word-break:break-all; font-family:monospace; overflow-y:auto; max-height:56px; }
  .scroll-list { flex:1; overflow-y:auto; margin-top:6px; font-size:12px; color:var(--sub); }
  .ctrl { display:flex; justify-content:space-between; align-items:center; gap:8px; background:var(--card); border:1px solid var(--line); border-radius:12px; padding:7px 11px; }
  .btn-group { display:flex; align-items:center; gap:6px; }
  .btn { background:#101824; color:var(--fg); border:1px solid var(--line); border-radius:9px; padding:7px 11px; font-size:12px; font-weight:600; white-space:nowrap; }
  .btn:active { background:#1a293d; }
  .btn.on { border-color:var(--warn); color:var(--warn); background:#1f1603; }
  .br-pill { font-size:12px; color:var(--acc); min-width:68px; text-align:center; font-variant-numeric:tabular-nums; font-weight:600; }
  .row { display:flex; justify-content:space-between; gap:8px; padding:5px 0; border-bottom:1px solid #121822; font-size:12px; }
  .row:last-child { border-bottom:none; }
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
          <div class="substat" id="swap">ZSTD-ZRAM 0 / 2.0 GiB</div>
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
        <div class="ips" id="ips">正在读取三网 IP...</div>
      </div>
    </div>

    <div id="p1" class="pane hidden">
      <div class="card">
        <div class="lbl"><span>Docker 容器</span><span id="dcnt">0</span></div>
        <div class="scroll-list" id="dlist">未检测到运行中的容器</div>
      </div>
      <div class="card">
        <div class="lbl"><span>联通 SIM 短信收件箱</span></div>
        <div class="scroll-list" id="slist">暂无新短信</div>
      </div>
      <div class="card">
        <div class="lbl"><span>自定义参数 (/api/custom)</span></div>
        <div class="scroll-list" id="clist">可通过 POST /api/custom 推送指标</div>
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
let alwaysOn = false, curBr = 35, flipped = localStorage.getItem('munch_flip') === '1';
let rxHist = Array(44).fill(0), txHist = Array(44).fill(0);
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
async function postScreen(body) {
  try {
    const r = await fetch('/api/screen',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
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
document.addEventListener('pointerdown', () => { pingWake(); }, {passive:true});

async function tick() {
  try {
    const r = await fetch('/api/stats');
    const d = await r.json();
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
    document.getElementById('ips').innerHTML = ipLines.length ? ipLines.join('<br>') : '无活动 IP';

    alwaysOn = d.screen.always_on;
    curBr = d.screen.brightness_pct;
    document.getElementById('brlbl').textContent = `☀️ ${curBr}%`;
    const btn = document.getElementById('aobtn');
    btn.textContent = alwaysOn ? '常亮已锁' : '45s 自动息屏';
    btn.classList.toggle('on', alwaysOn);

    document.getElementById('dcnt').textContent = d.docker.length;
    document.getElementById('dlist').innerHTML = d.docker.length
      ? d.docker.map(c=>`<div class="row"><b>${c.name}</b><span style="color:var(--ok)">${c.status}</span></div>`).join('')
      : '未检测到运行中的容器';
    document.getElementById('clist').innerHTML = d.custom.length
      ? d.custom.map(c=>`<div class="row"><span>${c.label}</span><b>${c.value} <small style="color:var(--sub)">${c.sub||''}</small></b></div>`).join('')
      : '编辑 /etc/munch-dashboard/custom.json 或 POST /api/custom 添加';
    document.getElementById('slist').innerHTML = d.sms.length
      ? d.sms.map(s=>`<div class="row"><span>${s.from||''}</span><span>${s.text||''}</span></div>`).join('')
      : '暂无新短信';
  } catch (e) {}
}
setInterval(tick, 1500);
tick();
// OLED pixel-shift anti-burn-in (+/- 4px every 60s)
setInterval(() => {
  const dx = Math.floor(Math.random()*9) - 4;
  const dy = Math.floor(Math.random()*9) - 4;
  document.getElementById('orbit').style.transform = `translate(${dx}px,${dy}px)`;
}, 60000);
</script>
</body>
</html>
"""

GUARD = ScreenGuard()
COLLECTOR = MetricsCollector()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        return

    def _send_json(self, obj: object, code: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path.startswith("/api/stats"):
            self._send_json(COLLECTOR.snapshot(GUARD))
        else:
            raw = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    def do_POST(self) -> None:
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n > 0 else {}
        if self.path.startswith("/api/screen"):
            st = GUARD.set_state(
                always_on=body.get("always_on"),
                pct=body.get("pct"),
                sleep_now=bool(body.get("sleep_now", False)),
                flipped=body.get("flipped"),
            )
            self._send_json(st)
        elif self.path.startswith("/api/custom"):
            CUSTOM_JSON.parent.mkdir(parents=True, exist_ok=True)
            items = body if isinstance(body, list) else body.get("items", [])
            CUSTOM_JSON.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
            self._send_json({"ok": True, "count": len(items)})
        else:
            self._send_json({"error": "not found"}, 404)


def main() -> None:
    GUARD.run_loops()
    class DualStackServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6
        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()
    srv = DualStackServer(("::", PORT), Handler)
    print(f"munch-dashboard listening on 0.0.0.0:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
