#!/usr/bin/env python3
"""Read-only Waybar probes for the K40S."""
import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys


def read(path):
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return ""


def temperature(root):
    values = []
    for zone in (root / "sys/class/thermal").glob("thermal_zone*"):
        name = read(zone / "type").lower()
        if not any(key in name for key in ("cpu", "soc", "tsens", "cluster")):
            continue
        try:
            celsius = int(read(zone / "temp")) / 1000
        except ValueError:
            continue
        if -40 <= celsius <= 150:
            values.append(celsius)
    return f"{max(values):.0f}°C" if values else "—°C"


def battery(root):
    try:
        guard = json.loads(read(root / "run/munch-power/charge_guard.json"))
    except ValueError:
        guard = {}
    if not isinstance(guard, dict):
        guard = {}
    power = root / "sys/class/power_supply"
    level = "—"
    status = ""
    for name in ("bq27z561-0", "battery", "BAT0"):
        path = power / name
        raw = read(path / "capacity")
        if raw.isdecimal() and 0 <= int(raw) <= 100:
            level = raw + "%"
            status = read(path / "status")
            break
    if level == "—":
        for key in ("capacity", "soc", "battery_pct", "capacity_pct"):
            value = str(guard.get(key, ""))
            if value.isdecimal() and 0 <= int(value) <= 100:
                level = value + "%"
                break

    state = str(guard.get("state", guard.get("mode", ""))).lower()
    bypass = guard.get("bypass_active", guard.get("bypass"))
    limit = "" if level == "60%" else "60% "
    if bypass is True or (bypass is None and state in {"bypass", "bypass_active"}):
        return f"电池 {level} · {limit}旁路直供"
    if bypass is False:
        return f"电池 {level} · {limit}旁路关"
    label = {"Charging": "充电", "Discharging": "放电", "Full": "已满",
             "Not charging": "未充电"}.get(status, "旁路未知")
    return f"电池 {level} · {label}"


def network(addresses):
    def address(prefixes):
        for link in addresses:
            if link.get("ifname", "").startswith(prefixes):
                for info in link.get("addr_info", []):
                    try:
                        return str(ipaddress.IPv4Address(info.get("local", "")))
                    except ValueError:
                        continue
        return "—"

    cell = address(("rmnet", "wwan", "mhi"))
    usb = address(("usb", "ncm", "rndis", "enx"))
    return f"5G {cell}   USB {usb}"


def interfaces():
    if os.name == "posix":
        try:
            return json.loads(subprocess.check_output(
                ["ip", "-j", "-4", "addr", "show"], timeout=2, stderr=subprocess.DEVNULL))
        except (OSError, subprocess.SubprocessError, ValueError):
            pass
    return []


if __name__ == "__main__":
    if sys.argv[1] == "network":
        print(network(interfaces()))
    else:
        print({"temperature": temperature, "battery": battery}[sys.argv[1]](Path("/")))
