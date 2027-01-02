#!/usr/bin/env python3
"""Push Windows/Linux host metrics and optional media to the K40S dashboard."""
from __future__ import annotations

import argparse
import ctypes
import http.client
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

GIB = 1024**3


def cpu_times() -> tuple[int, int]:
    if os.name == "nt":
        idle, kernel, user = (ctypes.c_uint64() for _ in range(3))
        if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
        ):
            raise ctypes.WinError()
        return kernel.value + user.value, idle.value
    with Path("/proc/stat").open(encoding="ascii") as f:
        values = list(map(int, f.readline().split()[1:9]))
    return sum(values), values[3] + values[4]


def memory() -> tuple[int, int]:
    if os.name == "nt":
        class MemoryStatus(ctypes.Structure):
            _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                        ("total", ctypes.c_uint64), ("available", ctypes.c_uint64),
                        ("other", ctypes.c_uint64 * 5)]

        info = MemoryStatus()
        info.length = ctypes.sizeof(info)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(info)):
            raise ctypes.WinError()
        return info.total - info.available, info.total
    values = {}
    for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
        key, _, rest = line.partition(":")
        values[key] = int(rest.split()[0]) * 1024
    return values["MemTotal"] - values["MemAvailable"], values["MemTotal"]


def collect() -> list[dict]:
    total, idle = cpu_times()
    time.sleep(0.2)
    end, remaining = cpu_times()
    load = 100 * (1 - (remaining - idle) / max(1, end - total))
    used, size = memory()
    disk = shutil.disk_usage(os.environ.get("SystemDrive", "C:") + "/" if os.name == "nt" else "/")
    return [
        {"label": "Host CPU", "value": f"{max(0, min(load, 100)):.1f}%", "sub": "CPU usage"},
        {"label": "Host RAM", "value": f"{used/GIB:.1f} / {size/GIB:.1f} GiB", "sub": "Used / total"},
        {"label": "Host Disk", "value": f"{disk.free/GIB:.1f} GiB", "sub": "Free space"},
    ]


def post(url: str, path: str, token: str, data: object) -> None:
    target = urlsplit(url)
    if target.scheme not in ("http", "https") or not target.hostname or target.username is not None:
        raise ValueError("expected dashboard HTTP(S) URL")
    body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode()
    if len(body) > 65536:
        raise ValueError("dashboard payload exceeds 65536 bytes")
    client = http.client.HTTPSConnection if target.scheme == "https" else http.client.HTTPConnection
    conn = client(target.hostname, target.port, timeout=5)
    try:
        conn.request("POST", target.path.rstrip("/") + path, body, {
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        })
        response = conn.getresponse()
        if response.status != 200:
            raise OSError(f"{path} returned HTTP {response.status}")
        response.read()
    finally:
        conn.close()


def player(args, elapsed: float) -> dict | None:
    if not (args.title or args.artist or args.album or args.cover or args.lrc_file or args.media_file):
        return None
    state = json.loads(args.media_file.read_text(encoding="utf-8-sig")) if args.media_file else {}
    if not isinstance(state, dict):
        raise TypeError("media file must be a player object")
    defaults = {"title": args.lrc_file.stem if args.lrc_file else "", "artist": "", "album": "",
                "cover": "", "playing": True, "position_sec": 0, "duration_sec": 0, "lrc": ""}
    for key, default in defaults.items():
        arg = getattr(args, key, None)
        defaults[key] = state.get(key, default) if arg is None else arg
    if args.lrc_file:
        defaults["lrc"] = args.lrc_file.read_text(encoding="utf-8-sig")
    if not all(isinstance(defaults[k], str) for k in ("title", "artist", "album", "cover", "lrc")):
        raise ValueError("expected text metadata")
    if type(defaults["playing"]) is not bool:
        raise ValueError("expected playing boolean")
    position, duration = defaults["position_sec"], defaults["duration_sec"]
    if any(type(v) not in (int, float) or not 0 <= v <= 31536000 for v in (position, duration)):
        raise ValueError("invalid playback time")
    if defaults["playing"] and not args.media_file:
        position += elapsed
    defaults["position_sec"] = min(position, duration) if duration else position
    defaults["cover"] = defaults["cover"][:32768]
    defaults["lrc"] = defaults["lrc"][:32768]
    return defaults | {"source": "host", "updated_ts": int(time.time())}


def self_test() -> None:
    received = []

    class Mock(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("Authorization") != "Bearer sample-token":
                self.send_error(401)
                return
            received.append((self.path, body))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

    with tempfile.TemporaryDirectory() as td, ThreadingHTTPServer(("127.0.0.1", 0), Mock) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            token, lrc = Path(td) / "token", Path(td) / "track.lrc"
            token.write_bytes(b"sample-token\n")
            lines = "[00:00.00] 本地测试\n[00:01.50] K40S"
            lrc.write_bytes(lines.encode("utf-8-sig"))
            assert main(["--once", "--url", url, "--token-file", str(token), "--title", "test",
                         "--artist", "host", "--lrc-file", str(lrc), "--position-sec", "8",
                         "--duration-sec", "90", "--paused"]) == 0
            (custom, cards), (hub, data) = received
            assert custom == "/api/custom" and len(cards) == 3 and all(c["value"] for c in cards)
            track = data["player"]
            assert hub == "/api/hub" and track["source"] == "host" and track["lrc"] == lines
            assert track["position_sec"] == 8 and not track["playing"] and track["title"] == "test"
            try:
                post(url, hub, "incorrect", data)
                raise AssertionError("expected authorization failure")
            except OSError as exc:
                assert "401" in str(exc)
        finally:
            server.shutdown()
            worker.join()
    print("push_host_companion self-test: PASS")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--url", default="http://172.16.42.1:8090")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--token")
    auth.add_argument("--token-file", type=Path)
    for field in ("title", "artist", "album", "cover"):
        parser.add_argument("--" + field)
    parser.add_argument("--lrc-file", type=Path)
    parser.add_argument("--media-file", type=Path, help="JSON player object, re-read on every push")
    parser.add_argument("--position-sec", type=float)
    parser.add_argument("--duration-sec", type=float)
    playback = parser.add_mutually_exclusive_group()
    playback.add_argument("--playing", dest="playing", action="store_true", default=None)
    playback.add_argument("--paused", dest="playing", action="store_false")
    args = parser.parse_args(argv)
    if args.self_test:
        self_test()
        return 0
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error("a positive interval is required")
    if not args.token and not args.token_file:
        parser.error("provide --token-file or --token")
    start = time.monotonic()
    while True:
        now = time.monotonic()
        try:
            token = (args.token_file.read_text(encoding="utf-8-sig") if args.token_file else args.token).strip()
            if not token or not token.isascii() or not token.isprintable():
                raise ValueError("invalid token")
            track = player(args, 0 if args.once else now - start)
            post(args.url, "/api/custom", token, collect())
            if track:
                post(args.url, "/api/hub", token, {"player": track})
        except (OSError, TypeError, ValueError, http.client.HTTPException) as exc:
            print(f"Push failed: {exc}", file=sys.stderr)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(max(0, args.interval - (time.monotonic() - now)))


if __name__ == "__main__":
    raise SystemExit(main())
