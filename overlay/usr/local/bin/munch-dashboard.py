#!/usr/bin/env python3
"""Lean zero-dependency OLED Touch Dashboard & Burn-in Guard for Redmi K40S (munch)."""

from __future__ import annotations

import glob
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
CUSTOM_JSON = Path("/etc/munch-dashboard/custom.json")
SMS_INBOX = Path("/var/lib/munch-modem/inbox.json")


class ScreenGuard:
    """Controls hardware backlight & listens to /dev/input/event* for instant touch/key wake."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.always_on = False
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
        fb_blank = Path("/sys/class/graphics/fb0/blank")
        if fb_blank.exists():
            self._write_sysfs(fb_blank, "0" if pct > 0 else "1")

    def touch_wake(self) -> None:
        with self.lock:
            self.last_active = time.monotonic()
            if not self.is_awake:
                self.is_awake = True
                self.apply_brightness(self.target_pct)

    def set_state(self, always_on: bool | None = None, pct: int | None = None, sleep_now: bool = False) -> dict:
        with self.lock:
            if always_on is not None:
                self.always_on = bool(always_on)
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
                if k.startswith(("wlan", "rmnet", "wwan", "usb", "eth", "en"))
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
<title>K40S Mainline Server Dashboard</title>
<style>
  :root { --bg:#000000; --card:#0a0d12; --line:#1b2330; --fg:#e8eef7; --sub:#7d8da6; --acc:#00e5ff; --ok:#00e676; --warn:#ffb300; }
  * { box-sizing:border-box; margin:0; padding:0; user-select:none; -webkit-tap-highlight-color:transparent; }
  body { background:var(--bg); color:var(--fg); font-family:system-ui,-apple-system,"Noto Sans CJK SC",sans-serif; overflow-x:hidden; padding:14px; }
  #orbit { transition:transform 1.2s ease; }
  .top { display:flex; justify-content:space-between; align-items:center; padding-bottom:10px; border-bottom:1px solid var(--line); margin-bottom:12px; }
  .title { font-size:18px; font-weight:700; letter-spacing:0.5px; }
  .badge { font-size:12px; color:var(--ok); background:#002915; padding:4px 9px; border-radius:99px; border:1px solid #005c30; }
  .tabs { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:12px; }
  .tab { background:var(--card); border:1px solid var(--line); color:var(--sub); padding:10px; border-radius:10px; text-align:center; font-weight:600; font-size:14px; }
  .tab.active { border-color:var(--acc); color:var(--acc); background:#041821; }
  .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(240px,1fr)); gap:10px; }
  .card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:13px; }
  .lbl { font-size:12px; color:var(--sub); display:flex; justify-content:space-between; margin-bottom:6px; }
  .big { font-size:26px; font-weight:700; font-variant-numeric:tabular-nums; }
  .bar { height:7px; background:#141a24; border-radius:6px; overflow:hidden; margin-top:8px; }
  .fill { height:100%; background:linear-gradient(90deg,var(--acc),var(--ok)); transition:width 0.4s; }
  .ips { font-size:12px; color:var(--sub); margin-top:6px; line-height:1.5; word-break:break-all; font-family:monospace; }
  svg { width:100%; height:64px; margin-top:6px; background:#05070a; border-radius:8px; }
  .ctrl { display:flex; gap:8px; align-items:center; margin-top:12px; background:var(--card); border:1px solid var(--line); border-radius:14px; padding:10px 12px; }
  .btn { background:#101824; color:var(--fg); border:1px solid var(--line); border-radius:10px; padding:9px 12px; font-size:13px; font-weight:600; white-space:nowrap; }
  .btn.on { border-color:var(--warn); color:var(--warn); }
  input[type=range] { flex:1; accent-color:var(--acc); }
  .hidden { display:none; }
  .row { display:flex; justify-content:space-between; padding:7px 0; border-bottom:1px solid #121822; font-size:13px; }
  .row:last-child { border-bottom:none; }
</style>
</head>
<body>
<div id="orbit">
  <div class="top">
    <div>
      <div class="title" id="host">k40s-linux</div>
      <div style="font-size:12px;color:var(--sub)" id="up">Linux 7.4 Mainline · Uptime 0h</div>
    </div>
    <div class="badge" id="bat">--%</div>
  </div>

  <div class="tabs">
    <div class="tab active" onclick="showTab(0)">主机与三网监控</div>
    <div class="tab" onclick="showTab(1)">容器 · 短信 · 自定义</div>
  </div>

  <div id="p0" class="grid">
    <div class="card">
      <div class="lbl"><span>骁龙 870 CPU (8 核)</span><span id="ctemp">-- °C</span></div>
      <div class="big"><span id="cpct">0</span>% <span style="font-size:14px;color:var(--sub)" id="cghz">0.0 GHz</span></div>
      <div class="bar"><div class="fill" id="cbar" style="width:0%"></div></div>
    </div>

    <div class="card">
      <div class="lbl"><span>内存 / ZSTD-ZRAM</span><span id="swap">Swap 0G</span></div>
      <div class="big"><span id="mused">0</span> <span style="font-size:14px;color:var(--sub)">/ <span id="mtot">0</span> GiB</span></div>
      <div class="bar"><div class="fill" id="mbar" style="width:0%"></div></div>
    </div>

    <div class="card">
      <div class="lbl"><span>UFS 3.1 全盘存储 (/)</span><span id="dpct">0%</span></div>
      <div class="big"><span id="dused">0</span> <span style="font-size:14px;color:var(--sub)">/ <span id="dtot">0</span> GiB</span></div>
      <div class="bar"><div class="fill" id="dbar" style="width:0%"></div></div>
    </div>

    <div class="card">
      <div class="lbl"><span>实时网络吞吐 (↓ RX / ↑ TX)</span><span id="modem">5G 待机</span></div>
      <div class="big" style="font-size:20px">↓ <span id="rx" style="color:var(--ok)">0 KB/s</span> &nbsp; ↑ <span id="tx" style="color:var(--acc)">0 KB/s</span></div>
      <svg viewBox="0 0 240 60" preserveAspectRatio="none">
        <polyline id="rxline" fill="none" stroke="#00e676" stroke-width="2" points=""/>
        <polyline id="txline" fill="none" stroke="#00e5ff" stroke-width="1.6" points=""/>
      </svg>
      <div class="ips" id="ips">正在获取接口 IP...</div>
    </div>
  </div>

  <div id="p1" class="grid hidden">
    <div class="card">
      <div class="lbl"><span>Docker 运行容器</span><span id="dcnt">0</span></div>
      <div id="dlist" style="font-size:13px;color:var(--sub)">未检测到运行中的容器</div>
    </div>
    <div class="card">
      <div class="lbl"><span>自定义监控参数 (/etc/munch-dashboard/custom.json)</span></div>
      <div id="clist" style="font-size:13px;color:var(--sub)">可通过 POST /api/custom 推送任意指标</div>
    </div>
    <div class="card">
      <div class="lbl"><span>联通 SIM 短信收件箱</span></div>
      <div id="slist" style="font-size:13px;color:var(--sub)">暂无新短信</div>
    </div>
  </div>

  <div class="ctrl">
    <button class="btn" id="aobtn" onclick="toggleAO()">45s 息屏</button>
    <input type="range" min="5" max="100" value="35" id="br" onchange="setBr(this.value)">
    <button class="btn" onclick="sleepNow()">息屏</button>
  </div>
</div>

<script>
let alwaysOn = false, rxHist = Array(40).fill(0), txHist = Array(40).fill(0);
function fmtRate(k) { return k >= 1024 ? (k/1024).toFixed(2)+' MB/s' : k.toFixed(1)+' KB/s'; }
function showTab(idx) {
  document.getElementById('p0').classList.toggle('hidden', idx!==0);
  document.getElementById('p1').classList.toggle('hidden', idx!==1);
  document.querySelectorAll('.tab').forEach((el,i)=>el.classList.toggle('active', i===idx));
  pingWake();
}
function poly(arr, maxV) {
  return arr.map((v,i)=>`${(i*240/39).toFixed(1)},${(58 - Math.min(54, (v/maxV)*54)).toFixed(1)}`).join(' ');
}
async function postScreen(body) {
  await fetch('/api/screen',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
}
function pingWake() { postScreen({}); }
function toggleAO() { alwaysOn = !alwaysOn; postScreen({always_on: alwaysOn}); }
function setBr(v) { postScreen({pct: Number(v)}); }
function sleepNow() { postScreen({sleep_now: true}); }
document.addEventListener('pointerdown', () => { pingWake(); }, {passive:true});

async function tick() {
  try {
    const r = await fetch('/api/stats');
    const d = await r.json();
    document.getElementById('host').textContent = d.host;
    document.getElementById('up').textContent = `Linux 7.4 Mainline · 运行 ${d.uptime_hr} 小时` + (d.screen.sleep_in_sec!==null ? ` · ${d.screen.sleep_in_sec}s 后息屏` : ' · 常亮');
    document.getElementById('bat').textContent = `⚡ ${d.bat.pct}% (${d.bat.status} ${d.bat.temp_c}°C)`;
    document.getElementById('cpct').textContent = d.cpu.pct;
    document.getElementById('cghz').textContent = `${d.cpu.ghz} GHz`;
    document.getElementById('ctemp').textContent = `${d.cpu.temp_c} °C`;
    document.getElementById('cbar').style.width = `${Math.min(100,d.cpu.pct)}%`;
    document.getElementById('mused').textContent = d.mem.used_gb;
    document.getElementById('mtot').textContent = d.mem.total_gb;
    document.getElementById('swap').textContent = `ZRAM ${d.mem.swap_used_gb}/${d.mem.swap_total_gb}G`;
    document.getElementById('mbar').style.width = `${d.mem.pct}%`;
    document.getElementById('dused').textContent = d.disk.used_gb;
    document.getElementById('dtot').textContent = d.disk.total_gb;
    document.getElementById('dpct').textContent = `${d.disk.pct}%`;
    document.getElementById('dbar').style.width = `${d.disk.pct}%`;
    document.getElementById('rx').textContent = fmtRate(d.net.total_rx_kbps);
    document.getElementById('tx').textContent = fmtRate(d.net.total_tx_kbps);
    document.getElementById('modem').textContent = d.net.modem;

    rxHist.push(d.net.total_rx_kbps); rxHist.shift();
    txHist.push(d.net.total_tx_kbps); txHist.shift();
    const peak = Math.max(64, ...rxHist, ...txHist);
    document.getElementById('rxline').setAttribute('points', poly(rxHist, peak));
    document.getElementById('txline').setAttribute('points', poly(txHist, peak));

    const ipLines = [];
    for (const [ifc, info] of Object.entries(d.net.interfaces)) {
      if (info.ips && info.ips.length) ipLines.push(`${ifc}: ${info.ips.join(' | ')}`);
    }
    document.getElementById('ips').innerHTML = ipLines.length ? ipLines.join('<br>') : '无活动局域网/公网 IP (USB 救援: 172.16.42.1)';

    alwaysOn = d.screen.always_on;
    const btn = document.getElementById('aobtn');
    btn.textContent = alwaysOn ? '常亮已锁' : '45s 息屏';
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
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"munch-dashboard listening on 0.0.0.0:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
