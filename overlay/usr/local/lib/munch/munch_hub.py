"""Validate and merge the public dashboard companion document."""
from __future__ import annotations

import datetime
import threading
import time
from pathlib import Path

from munch_power import publish, read_object

_LOCK = threading.Lock()
DEFAULT = {
    "profile": {
        "name": "Lucy", "badge": "CS Freshman · Debian 13 ARM64 Lab",
        "status": "专注主线内核与系统编程", "focus": "Linux 7.4 Mainline · PM8150B Bypass",
        "tags": ["Debian 13", "ARM64", "Docker CE", "Wayland"],
    },
    "events": [
        {"id": "ev-1", "title": "高等数学期末考试", "date": "2027-01-12", "tag": "EXAM"},
        {"id": "ev-2", "title": "C 语言程序设计大作业 DDL", "date": "2027-01-05", "tag": "DDL"},
    ],
    "player": {
        "source": "builtin", "title": "Orbital Drift (Synthwave Lab)", "artist": "K40S Pocket Studio",
        "album": "Mainline 7.4 Sessions", "cover": "", "playing": True, "position_sec": 0, "duration_sec": 180,
        "updated_ts": 0,
        "lrc": "[00:00.00] K40S Debian 13 ARM64 Pocket Lab\n[00:06.00] 骁龙 870 主线 Linux 7.4 静默护航\n"
               "[00:12.00] PM8150B 60% 旁路直供 · 零浮充发热",
    },
    "updated_ts": 0,
}


def _text(value, size):
    if not isinstance(value, str):
        raise TypeError("expected text")
    value = value[:size]
    value.encode("utf-8")  # Reject unpaired surrogates before storing or serving.
    return value


def _merge(base: dict, patch: dict) -> dict:
    if not isinstance(patch, dict) or patch.keys() - {"profile", "events", "player"}:
        raise ValueError("invalid hub fields")
    result = dict(base)
    for key in ("profile", "player"):
        changes = patch.get(key, {})
        if not isinstance(changes, dict) or changes.keys() - DEFAULT[key].keys():
            raise ValueError(f"invalid {key}")
        obj = result[key] = base[key] | changes
        for field, value in obj.items():
            if field == "tags":
                if not isinstance(value, list):
                    raise ValueError("invalid tags")
                obj[field] = [_text(tag, 40) for tag in value[:16]]
            elif field == "playing":
                if type(value) is not bool:
                    raise ValueError("invalid playing")
            elif field == "updated_ts":
                if type(value) is not int or not 0 <= value < 2**53:
                    raise ValueError("invalid timestamp")
            elif field in ("position_sec", "duration_sec"):
                if type(value) not in (int, float) or not 0 <= value <= 31536000:
                    raise ValueError("invalid player time")
            else:
                obj[field] = _text(value, 32768 if field in ("lrc", "cover") else 160)
    events = patch.get("events", base["events"])
    if not isinstance(events, list):
        raise TypeError("invalid events")
    result["events"] = []
    sizes = {"id": 64, "title": 160, "date": 10, "tag": 32}
    for event in events[:128]:
        if not isinstance(event, dict) or event.keys() != sizes.keys():
            raise ValueError("invalid event")
        item = {k: _text(event[k], n) for k, n in sizes.items()}
        if datetime.date.fromisoformat(item["date"]).isoformat() != event["date"]:
            raise ValueError("invalid date")
        result["events"].append(item)
    return result


def load(path: Path) -> dict:
    saved = read_object(path)
    ts = saved.pop("updated_ts", 0)
    try:
        if type(ts) is int and 0 <= ts < 2**53:
            return _merge(DEFAULT, saved) | {"updated_ts": ts}
    except (TypeError, ValueError):
        pass
    return _merge(DEFAULT, {})


def update(path: Path, patch: dict) -> dict:
    with _LOCK:
        state = _merge(load(path), patch)
        state["updated_ts"] = int(time.time())
        if "player" in patch and "updated_ts" not in patch["player"]:
            state["player"]["updated_ts"] = state["updated_ts"]
        publish(path, state)
        return state
