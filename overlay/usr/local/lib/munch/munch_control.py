"""Shared whitelist and bounded, single-request protocol for K40S controls."""
from __future__ import annotations

import json
import socket
from pathlib import Path

from munch_power import CHARGE_MODES

SOCKET_PATH = Path("/run/munch-control/control.sock")
STATE_PATH = SOCKET_PATH.with_name("state.json")
HARDWARE = {"perf_mode", "charge_mode", "brightness_pct", "torch", "usb_tethering"}
SCREEN = {"always_on", "flipped", "sleep_now"}
PERF_MODES = ("powersave", "balanced", "performance")


def validate(body: object, *, allow_screen: bool = False) -> None:
    allowed = HARDWARE | SCREEN if allow_screen else HARDWARE
    if not isinstance(body, dict) or not body or body.keys() - allowed:
        raise ValueError("invalid control fields")
    for key, value in body.items():
        if key == "perf_mode":
            valid = value in PERF_MODES
        elif key == "charge_mode":
            valid = isinstance(value, str) and value in CHARGE_MODES
        elif key == "brightness_pct":
            valid = type(value) is int and 5 <= value <= 100
        else:
            valid = type(value) is bool
        if not valid:
            raise ValueError(f"invalid {key}")


def receive(conn: socket.socket) -> dict:
    with conn.makefile("rb") as stream:
        raw = stream.readline(1025)
    if len(raw) > 1024 or not raw.endswith(b"\n"):
        raise ValueError("invalid control message")
    return json.loads(raw)


def request(fields: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(12 if "usb_tethering" in fields else 3)
        conn.connect(str(SOCKET_PATH))
        conn.sendall(json.dumps(fields).encode() + b"\n")
        reply = receive(conn)
        if not reply.get("ok"):
            raise OSError("control operation failed")
        return reply["control"]
