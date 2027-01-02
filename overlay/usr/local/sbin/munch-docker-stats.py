#!/usr/bin/env python3
"""Event-driven read-only Docker container snapshot exporter for K40S OLED dashboard.

Eliminates granting the unprivileged Web UI user (munch-dash) membership in the
root-equivalent 'docker' group. Refresh on Docker events and every five seconds
while containers run.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

DOCKER_SOCK = os.environ.get("MUNCH_DOCKER_SOCK", "/var/run/docker.sock")
SNAPSHOT_PATH = Path(os.environ.get("MUNCH_DOCKER_STATUS", "/run/munch-docker/containers.json"))
CGROUP_SLICE = Path(os.environ.get("MUNCH_DOCKER_CGROUP_SLICE", "/sys/fs/cgroup/system.slice"))
EVENTS_REQ = (
    b"GET /events?filters=%7B%22type%22%3A%5B%22container%22%5D%7D HTTP/1.1\r\n"
    b"Host: localhost\r\n\r\n"
)
_CPU_PREV: dict[str, tuple[float, int]] = {}
# Container start marker, PID and proc directory inode (guards against PID reuse).
_PID_CACHE: dict[str, tuple[str, int, int]] = {}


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


def parse_http_json_body(raw_http: bytes) -> object:
    parts = raw_http.split(b"\r\n\r\n", 1)
    if len(parts) != 2 or b" 200 " not in parts[0].split(b"\r\n", 1)[0]:
        return []
    return json.loads(parts[1].decode("utf-8", errors="replace"))


def _docker_get(sock_path: str, path: str) -> object:
    if not hasattr(socket, "AF_UNIX") or not os.path.exists(sock_path):
        return []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(2.0)
        s.connect(sock_path)
        s.sendall(f"GET {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode("ascii"))
        chunks: list[bytes] = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
    return parse_http_json_body(b"".join(chunks))


def _inspect_pid(cid: str, sock_path: str = DOCKER_SOCK) -> int | None:
    info = _docker_get(sock_path, f"/containers/{cid}/json")
    state = info.get("State") if isinstance(info, dict) else None
    return state.get("Pid") if isinstance(state, dict) else None


def _proc_inode(proc_root: Path, pid: int) -> int | None:
    try:
        return (proc_root / str(pid)).stat().st_ino
    except OSError:
        return None


def _container_pid(cid: str, start: str, proc_root: Path, resolve: Callable[[str], int | None]) -> int | None:
    cached = _PID_CACHE.get(cid)
    if cached:
        marker, pid, inode = cached
        if marker == start and _proc_inode(proc_root, pid) == inode:
            return pid
        del _PID_CACHE[cid]
        _CPU_PREV.pop(cid, None)
    try:
        pid = resolve(cid)
    except (OSError, ValueError):
        return None
    if type(pid) is not int or pid <= 0:
        return None
    inode = _proc_inode(proc_root, pid)
    if inode is None:
        return None
    _PID_CACHE[cid] = (start, pid, inode)
    return pid


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size}B"
    value = float(size)
    for unit in "KMGT":
        value /= 1024
        if value < 1024:
            return f"{value:.1f}{unit}"
    return f"{value:.1f}T"


def _net_io(pid: int | None, proc_root: Path, scope: Path) -> str:
    if pid is not None:
        proc = proc_root / str(pid)
        try:
            # PrivateNetwork isolates this service, so compare against init, not self.
            if not (proc / "ns/net").samefile(proc_root / "1/ns/net"):
                rx = tx = 0
                for line in (proc / "net/dev").read_bytes().splitlines():
                    name, sep, data = line.rpartition(b":")
                    fields = data.split()
                    if not sep or name.strip() == b"lo" or len(fields) < 9:
                        continue
                    if fields[0].isdigit() and fields[8].isdigit():
                        rx += int(fields[0])
                        tx += int(fields[8])
                return f"↓ {_format_bytes(rx)} / ↑ {_format_bytes(tx)}"
        except OSError:
            pass

    try:
        totals = {b"rbytes": 0, b"wbytes": 0}
        for field in (scope / "io.stat").read_bytes().split():
            key, _, value = field.partition(b"=")
            if key in totals and value.isdigit():
                totals[key] += int(value)
        return f"R {_format_bytes(totals[b'rbytes'])} / W {_format_bytes(totals[b'wbytes'])}"
    except OSError:
        return "-"


def _sample_cpu(cid: str, scope: Path) -> float:
    try:
        for line in (scope / "cpu.stat").read_bytes().splitlines():
            key, _, value = line.partition(b" ")
            if key == b"usage_usec":
                usage = int(value)
                now = time.monotonic()
                prev = _CPU_PREV.get(cid)
                _CPU_PREV[cid] = (now, usage)
                if prev and now > prev[0]:
                    dt_usec = (now - prev[0]) * 1_000_000
                    return round(max(0.0, min(800.0, 100 * (usage - prev[1]) / dt_usec)), 1)
                break
    except (OSError, ValueError):
        pass
    return 0.0


def _sample_cgroup_v2(cid: str, scope: Path) -> tuple[float, int, int]:
    cpu_pct = _sample_cpu(cid, scope)
    mem_mb = limit_mb = 0
    try:
        mem_mb = int((scope / "memory.current").read_bytes()) // 1048576
    except (OSError, ValueError):
        pass
    try:
        val_mb = int((scope / "memory.max").read_bytes()) // 1048576
        if 0 < val_mb < 1048576:
            limit_mb = val_mb
    except (OSError, ValueError):
        pass
    return cpu_pct, mem_mb, limit_mb


def _container_state(c: dict) -> str:
    state = str(c.get("State", "")).lower()
    if not state:
        status = str(c.get("Status", "")).lower()
        state = "paused" if "paused" in status else ("running" if status.startswith("up") else "exited")
    return state if state in ("running", "paused") else "exited"


def normalize_containers(
    raw_items: object,
    *,
    proc_root: Path = Path("/proc"),
    cgroup_root: Path = CGROUP_SLICE,
    pid_resolver: Callable[[str], int | None] = _inspect_pid,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> list[dict[str, object]]:
    items = raw_items[:20] if isinstance(raw_items, list) else []
    rows = [(c, _container_state(c)) for c in items if isinstance(c, dict)]
    running = {}
    for c, state in rows:
        cid = c.get("Id")
        if state == "running" and isinstance(cid, str) and len(cid) >= 12 and cid.isascii() and cid.isalnum():
            # Docker's human-readable Status changes with uptime even without a restart.
            running[cid] = str(c.get("StartedAt") or c.get("Created", ""))

    for cache in (_CPU_PREV, _PID_CACHE):
        for cid in cache.keys() - running.keys():
            del cache[cid]

    pids = {cid: _container_pid(cid, start, proc_root, pid_resolver) for cid, start in running.items()}
    scopes = {cid: cgroup_root / f"docker-{cid}.scope" for cid in running}
    cold = scopes.keys() - _CPU_PREV.keys()
    for cid in cold:
        _sample_cpu(cid, scopes[cid])
    # Share one sampling window across all newly readable CPU counters.
    if cold.intersection(_CPU_PREV):
        sleep_fn(0.15)

    out: list[dict[str, object]] = []
    for c, state in rows:
        names = c.get("Names")
        first_name = names[0] if isinstance(names, list) and names else "?"
        status = str(c.get("Status", ""))[:64]
        host_cfg = c.get("HostConfig")
        net_mode = host_cfg.get("NetworkMode", "") if isinstance(host_cfg, dict) else ""
        ports = "host network" if net_mode == "host" else _format_ports(c.get("Ports"))
        cpu_pct, mem_mb, limit_mb = 0.0, 0, 0
        net_io = "-"
        cid = c.get("Id")
        if state == "running" and isinstance(cid, str) and cid in scopes:
            cpu_pct, mem_mb, limit_mb = _sample_cgroup_v2(cid, scopes[cid])
            net_io = _net_io(pids[cid], proc_root, scopes[cid])
        out.append(
            {
                "name": str(first_name).lstrip("/")[:64],
                "image": str(c.get("Image", ""))[:96],
                "status": status,
                "state": state,
                "ports": ports[:48],
                "cpu": cpu_pct,
                "net_io": net_io,
                "mem_mb": mem_mb,
                "mem_limit_mb": limit_mb,
            }
        )
    out.sort(key=lambda item: 0 if item.get("state") == "running" else 1)
    return out


def fetch_containers(sock_path: str = DOCKER_SOCK) -> list[dict[str, object]]:
    return normalize_containers(
        _docker_get(sock_path, "/containers/json?all=1"),
        pid_resolver=lambda cid: _inspect_pid(cid, sock_path),
    )


def write_snapshot(out_path: Path, items: list[dict[str, object]]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f"{out_path.name}.tmp")
    tmp_path.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8", newline="\n")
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
            "net_io": "-",
            "mem_mb": 0,
            "mem_limit_mb": 0,
        }
    ], parsed
    with tempfile.TemporaryDirectory() as td:
        from unittest.mock import patch

        root = Path(td)
        proc = root / "proc"
        for pid in (1, 42):
            ns = proc / str(pid) / "ns"
            ns.mkdir(parents=True)
            (ns / "net").touch()
        (proc / "42/net").mkdir()
        (proc / "42/net/dev").write_bytes(
            b"lo: 9999 0 0 0 0 0 0 0 9999\n"
            b"eth0: 1024 0 0 0 0 0 0 0 300\n"
            b"eth1: 512 0 0 0 0 0 0 0 500\n"
        )
        ids = ["a" * 64, "b" * 64]
        containers = [{"Id": cid, "State": "running"} for cid in ids]
        scopes = [root / f"docker-{cid}.scope" for cid in ids]
        for scope in scopes:
            scope.mkdir()
            (scope / "cpu.stat").write_bytes(b"usage_usec 0\n")
        (scopes[1] / "io.stat").write_bytes(b"8:0 rbytes=100 wbytes=1024\n8:1 wbytes=1024 rbytes=20\n")
        sleeps = []

        def advance(delay: float) -> None:
            sleeps.append(delay)
            for scope in scopes:
                (scope / "cpu.stat").write_bytes(b"usage_usec 75000\n")

        with patch.object(time, "monotonic", side_effect=[1, 1, 1.15, 1.15]):
            parsed = normalize_containers(
                containers, proc_root=proc, cgroup_root=root,
                pid_resolver={ids[0]: 42, ids[1]: 1}.get, sleep_fn=advance,
            )
        assert sleeps == [0.15] and [row["cpu"] for row in parsed] == [50.0, 50.0]
        assert parsed[0]["net_io"] == "↓ 1.5K / ↑ 800B"
        assert parsed[1]["net_io"] == "R 120B / W 2.0K"
        assert set(_CPU_PREV) == set(_PID_CACHE) == set(ids)
        normalize_containers([{"Id": ids[0], "State": "exited"}])
        assert not _CPU_PREV and not _PID_CACHE
        snap = root / "containers.json"
        write_snapshot(snap, parsed)
        assert b"\r" not in snap.read_bytes()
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
