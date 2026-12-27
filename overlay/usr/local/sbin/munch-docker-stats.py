#!/usr/bin/env python3
"""Event-driven read-only Docker container snapshot exporter for K40S OLED dashboard.

Eliminates granting the unprivileged Web UI user (munch-dash) membership in the
root-equivalent 'docker' group, and sleeps at 0% CPU via Docker's /events stream
when no container state transitions occur.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import tempfile
import time
from pathlib import Path

DOCKER_SOCK = os.environ.get("MUNCH_DOCKER_SOCK", "/var/run/docker.sock")
SNAPSHOT_PATH = Path(os.environ.get("MUNCH_DOCKER_STATUS", "/run/munch-docker/containers.json"))
CGROUP_SLICE = Path(os.environ.get("MUNCH_DOCKER_CGROUP_SLICE", "/sys/fs/cgroup/system.slice"))
EVENTS_REQ = (
    b"GET /events?filters=%7B%22type%22%3A%5B%22container%22%5D%7D HTTP/1.1\r\n"
    b"Host: localhost\r\n\r\n"
)
_CPU_PREV: dict[str, tuple[float, int]] = {}


def _format_ports(raw_ports: object) -> str:
    if not isinstance(raw_ports, list) or not raw_ports:
        return "-"
    seen: list[str] = []
    for p in raw_ports:
        if not isinstance(p, dict):
            continue
        priv = p.get("PrivatePort")
        pub = p.get("PublicPort")
        typ = p.get("Type", "tcp")
        label = f"{pub}->{priv}/{typ}" if pub else (f"{priv}/{typ}" if priv else "")
        if label and label not in seen:
            seen.append(label)
    return ", ".join(seen[:2]) if seen else "-"


def _sample_cgroup_v2(cid: str) -> tuple[float, int, int]:
    if len(cid) < 12 or not cid.isalnum():
        return 0.0, 0, 0
    scope = CGROUP_SLICE / f"docker-{cid}.scope"
    if not scope.is_dir():
        return 0.0, 0, 0
    mem_mb, limit_mb, cpu_pct = 0, 0, 0.0
    try:
        mem_mb = int((scope / "memory.current").read_text().strip()) // 1048576
    except OSError:
        pass
    try:
        raw_max = (scope / "memory.max").read_text().strip()
        if raw_max.isdigit():
            val_mb = int(raw_max) // 1048576
            if 0 < val_mb < 1048576:
                limit_mb = val_mb
    except OSError:
        pass
    try:
        now = time.monotonic()
        usage_usec = 0
        for line in (scope / "cpu.stat").read_text().splitlines():
            if line.startswith("usage_usec "):
                usage_usec = int(line.split()[1])
                break
        if usage_usec > 0:
            prev = _CPU_PREV.get(cid)
            if prev and now > prev[0]:
                dt_usec = (now - prev[0]) * 1_000_000.0
                cpu_pct = round(max(0.0, min(800.0, 100.0 * (usage_usec - prev[1]) / dt_usec)), 1)
            _CPU_PREV[cid] = (now, usage_usec)
    except (OSError, ValueError):
        pass
    return cpu_pct, mem_mb, limit_mb


def normalize_containers(raw_items: object) -> list[dict[str, object]]:
    if not isinstance(raw_items, list):
        return []
    out: list[dict[str, object]] = []
    for c in raw_items[:20]:
        if not isinstance(c, dict):
            continue
        names = c.get("Names")
        first_name = names[0] if isinstance(names, list) and names else "?"
        status = str(c.get("Status", ""))[:64]
        status_low = status.lower()
        raw_state = str(c.get("State", "")).lower()
        if raw_state in ("running", "paused", "exited", "created", "restarting", "dead"):
            state = "running" if raw_state == "running" else ("paused" if raw_state == "paused" else "exited")
        else:
            state = "running" if status_low.startswith("up") else ("paused" if "paused" in status_low else "exited")
        host_cfg = c.get("HostConfig")
        net_mode = host_cfg.get("NetworkMode", "") if isinstance(host_cfg, dict) else ""
        ports = "host network" if net_mode == "host" else _format_ports(c.get("Ports"))
        cpu_pct, mem_mb, limit_mb = _sample_cgroup_v2(str(c.get("Id", ""))) if state == "running" else (0.0, 0, 0)
        out.append(
            {
                "name": str(first_name).lstrip("/")[:64],
                "image": str(c.get("Image", ""))[:96],
                "status": status,
                "state": state,
                "ports": ports[:48],
                "cpu": cpu_pct,
                "mem_mb": mem_mb,
                "mem_limit_mb": limit_mb,
            }
        )
    out.sort(key=lambda item: 0 if item.get("state") == "running" else 1)
    return out


def parse_http_json_body(raw_http: bytes) -> object:
    parts = raw_http.split(b"\r\n\r\n", 1)
    if len(parts) != 2:
        return []
    return json.loads(parts[1].decode("utf-8", errors="replace"))


def fetch_containers(sock_path: str = DOCKER_SOCK) -> list[dict[str, object]]:
    if not hasattr(socket, "AF_UNIX") or not os.path.exists(sock_path):
        return []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2.0)
        s.connect(sock_path)
        s.sendall(b"GET /containers/json?all=1 HTTP/1.0\r\nHost: localhost\r\n\r\n")
        chunks: list[bytes] = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
    return normalize_containers(parse_http_json_body(b"".join(chunks)))


def write_snapshot(out_path: Path, items: list[dict[str, object]]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f"{out_path.name}.tmp")
    tmp_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o644)
    except OSError:
        pass
    os.replace(tmp_path, out_path)


def watch_loop(sock_path: str = DOCKER_SOCK, out_path: Path = SNAPSHOT_PATH) -> None:
    while True:
        try:
            items = fetch_containers(sock_path)
            write_snapshot(out_path, items)
            if not hasattr(socket, "AF_UNIX") or not os.path.exists(sock_path):
                time.sleep(5.0)
                continue
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as ev:
                ev.settimeout(5.0)
                ev.connect(sock_path)
                ev.sendall(EVENTS_REQ)
                hdr = b""
                while b"\r\n\r\n" not in hdr:
                    chunk = ev.recv(4096)
                    if not chunk:
                        break
                    hdr += chunk
                if b" 200 " not in hdr.split(b"\r\n", 1)[0]:
                    time.sleep(5.0)
                    continue
                while True:
                    has_running = any(c.get("state") == "running" for c in items)
                    # Sleep indefinitely when 0 containers run; refresh cgroup stats every 5s otherwise
                    ev.settimeout(5.0 if has_running else None)
                    try:
                        data = ev.recv(4096)
                        if not data:
                            break
                    except TimeoutError:
                        pass
                    items = fetch_containers(sock_path)
                    write_snapshot(out_path, items)
        except Exception:
            time.sleep(3.0)


def _self_test() -> int:
    raw = (
        b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n"
        b'[{"Names":["/immich"],"Image":"ghcr.io/immich-app/immich:release","Status":"Up 2 hours"}]'
    )
    parsed = normalize_containers(parse_http_json_body(raw))
    assert parsed == [
        {
            "name": "immich",
            "image": "ghcr.io/immich-app/immich:release",
            "status": "Up 2 hours",
            "state": "running",
            "ports": "-",
            "cpu": 0.0,
            "mem_mb": 0,
            "mem_limit_mb": 0,
        }
    ], parsed
    with tempfile.TemporaryDirectory() as td:
        snap = Path(td) / "containers.json"
        write_snapshot(snap, parsed)
        loaded = json.loads(snap.read_text(encoding="utf-8"))
        assert loaded == parsed
    print("munch-docker-stats self-test: PASS")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="K40S read-only Docker container snapshot daemon")
    parser.add_argument("--self-test", action="store_true", help="Run built-in unit assertions")
    parser.add_argument("--once", action="store_true", help="Write one snapshot and exit")
    args = parser.parse_args()
    if args.self_test:
        return _self_test()
    if args.once:
        write_snapshot(SNAPSHOT_PATH, fetch_containers(DOCKER_SOCK))
        return 0
    watch_loop(DOCKER_SOCK, SNAPSHOT_PATH)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
