"""Read the K40S fuel gauge for the charge guard and dashboard."""
from __future__ import annotations

import json
import math
import os
import tempfile
import time
from pathlib import Path

POWER_SUPPLY = Path("/sys/class/power_supply")


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return ""


def read_int(path: Path) -> int | None:
    try:
        return int(read_text(path))
    except ValueError:
        return None


def find_gauge(root: Path) -> Path | None:
    preferred = root / "bq27z561-0"
    if preferred.is_dir():
        return preferred
    return next((p for p in sorted(root.glob("*")) if read_text(p / "type") == "Battery"), None)


def health_pct(gauge: Path) -> float | None:
    full = read_int(gauge / "charge_full")
    design = read_int(gauge / "charge_full_design")
    if full is None or design is None or full <= 0 or design <= 0:
        return None
    return round(min(100.0, max(0.0, full / design * 100.0)), 1)


CHARGE_MODES = {"desk60": (60, 45), "travel100": (100, 95)}
MODE_PATH = Path("/var/lib/munch-power/charge_mode.json")
CHARGE_GUARD_JSON = Path("/run/munch-power/charge_guard.json")


def read_object(path: Path) -> dict:
    try:
        obj = json.loads(path.read_bytes())
        return obj if isinstance(obj, dict) else {}
    except (OSError, ValueError, RecursionError):
        return {}


def publish(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp.write(json.dumps(state).encode("utf-8") + b"\n")
        if os.name == "posix":
            os.chmod(tmp.name, 0o644)
        os.replace(tmp.name, path)
    finally:
        if tmp is not None:
            Path(tmp.name).unlink(missing_ok=True)


class ChargeGuard:
    def __init__(
        self, sysfs_root: Path = POWER_SUPPLY, json_path: Path = CHARGE_GUARD_JSON,
        stop_pct: int = 60, resume_pct: int = 45, max_temp_c: float = 42.0,
        mode_path: Path = MODE_PATH,
    ) -> None:
        if not (0 <= resume_pct < stop_pct <= 100 and math.isfinite(max_temp_c)):
            raise ValueError("Invalid charge thresholds")
        self.mode_path = mode_path
        self.charge_mode = "travel100" if stop_pct == 100 else "desk60"
        self.root = sysfs_root
        self.json_path = json_path
        self.stop_pct = stop_pct
        self.resume_pct = resume_pct
        self.max_temp_c = max_temp_c
        self.stopped: bool | None = None

    def poll(self) -> dict:
        # Serialize the periodic service and immediate control requests.
        if os.name != "posix":
            return self._poll()
        import fcntl

        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.json_path.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return self._poll()
        finally:
            os.close(fd)

    def _poll(self) -> dict:
        previous = read_object(self.json_path)
        old_stop = previous.get("stop_pct", self.stop_pct)
        config = read_object(self.mode_path)
        mode = config.get("charge_mode")
        if isinstance(mode, str) and mode in CHARGE_MODES:
            stop, resume = CHARGE_MODES[mode]
            stop = config.get("stop_pct", stop)
            resume = config.get("resume_pct", resume)
            if type(stop) is int and type(resume) is int and 0 <= resume < stop <= 100:
                self.charge_mode, self.stop_pct, self.resume_pct = mode, stop, resume
        gauge = find_gauge(self.root)
        pct = read_int(gauge / "capacity") if gauge else None
        temp = read_int(gauge / "temp") if gauge else None
        temp_c = temp / 10.0 if temp is not None else None
        charger = self.root / "pm8150b-charger"
        status = charger / "status"
        current = status.read_text(encoding="ascii").strip()
        # Another guard instance may have handled a mode switch since our last poll.
        if previous.get("mode") in ("charging", "bypass") and type(previous.get("bypass_active")) is bool:
            self.stopped = previous["bypass_active"]
        elif self.stopped is None:
            self.stopped = current == "Not charging"

        full = pct is not None and pct >= self.stop_pct
        hot = temp_c is not None and temp_c >= self.max_temp_c
        raised = type(old_stop) is int and self.stop_pct > old_stop
        travel = previous.get("charge_mode") == "desk60" and self.charge_mode == "travel100"
        release = travel or (raised and self.stopped)
        safe = temp_c is not None and temp_c <= 39.0
        if full or hot:
            self.stopped = True
        elif (pct is not None and 0 <= pct < self.stop_pct
              and ((release and (temp_c is None or safe)) or (pct <= self.resume_pct and safe))):
            status.write_bytes(b"Charging")
            self.stopped = False

        if self.stopped:
            # Reassert on older drivers without a persistent inhibit latch.
            status.write_bytes(b"Not charging")

        if gauge is None:
            raise FileNotFoundError("Battery gauge unavailable")
        online = read_int(charger / "online")
        offline = online == 0 or (online is None and current == "Discharging")
        bypass = self.stopped and not offline
        discharging = offline or read_text(gauge / "status") == "Discharging"
        state = {
            "enabled": True,
            "bypass_active": bypass,
            "mode": "bypass" if bypass else "discharging" if discharging else "charging",
            "charge_mode": self.charge_mode,
            "stop_pct": self.stop_pct,
            "resume_pct": self.resume_pct,
            "cycle_count": read_int(gauge / "cycle_count"),
            "health_pct": health_pct(gauge),
            "updated_ts": int(time.time()),
        }
        publish(self.json_path, state)
        return state
