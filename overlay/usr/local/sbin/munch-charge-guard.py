#!/usr/bin/env python3
"""Limit K40S battery charging without suspending the PMIC USB input."""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "munch"))
import munch_power as power  # noqa: E402

CHARGE_GUARD_JSON = Path("/run/munch-power/charge_guard.json")


def publish(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(json.dumps(state).encode("utf-8") + b"\n")
        if os.name == "posix":
            os.chmod(tmp.name, 0o644)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


class ChargeGuard:
    def __init__(
        self, sysfs_root: Path = power.POWER_SUPPLY, json_path: Path = CHARGE_GUARD_JSON,
        stop_pct: int = 60, resume_pct: int = 45, max_temp_c: float = 42.0,
    ) -> None:
        if not (0 <= resume_pct < stop_pct <= 100 and math.isfinite(max_temp_c)):
            raise ValueError("Invalid charge thresholds")
        self.root = sysfs_root
        self.json_path = json_path
        self.stop_pct = stop_pct
        self.resume_pct = resume_pct
        self.max_temp_c = max_temp_c
        self.stopped: bool | None = None

    def poll(self) -> dict:
        gauge = power.find_gauge(self.root)
        pct = power.read_int(gauge / "capacity") if gauge else None
        temp = power.read_int(gauge / "temp") if gauge else None
        temp_c = temp / 10.0 if temp is not None else None
        charger = self.root / "pm8150b-charger"
        status = charger / "status"
        current = status.read_text(encoding="ascii").strip()
        if self.stopped is None:
            self.stopped = current == "Not charging"

        full = pct is not None and pct >= self.stop_pct
        hot = temp_c is not None and temp_c >= self.max_temp_c
        if full or hot:
            self.stopped = True
        elif pct is not None and 0 <= pct <= self.resume_pct and temp_c is not None and temp_c <= 39.0:
            status.write_bytes(b"Charging")
            self.stopped = False

        if self.stopped:
            # smb5_monitor_temp() can undo this on a zone change. Reassert on
            # every poll, leaving USBIN_SUSPEND untouched for VSYS and USB NCM.
            status.write_bytes(b"Not charging")

        if gauge is None:
            raise FileNotFoundError("Battery gauge unavailable")
        online = power.read_int(charger / "online")
        offline = online == 0 or (online is None and current == "Discharging")
        bypass = self.stopped and not offline
        discharging = offline or power.read_text(gauge / "status") == "Discharging"
        state = {
            "enabled": True,
            "bypass_active": bypass,
            "mode": "bypass" if bypass else "discharging" if discharging else "charging",
            "stop_pct": self.stop_pct,
            "resume_pct": self.resume_pct,
            "cycle_count": power.read_int(gauge / "cycle_count"),
            "health_pct": power.health_pct(gauge),
            "updated_ts": int(time.time()),
        }
        publish(self.json_path, state)
        return state


def _self_test() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        gauge = root / "bq27z561-0"
        gauge.mkdir()
        (gauge / "capacity").write_bytes(b"60")
        (gauge / "temp").write_bytes(b"350")
        status = root / "pm8150b-charger/status"
        status.parent.mkdir()
        status.write_bytes(b"Charging")
        guard = ChargeGuard(root, root / "run/charge_guard.json")
        assert guard.poll()["mode"] == "bypass"
        (gauge / "capacity").write_bytes(b"50")
        status.write_bytes(b"Charging")
        guard.poll()
        assert status.read_bytes() == b"Not charging"
        (gauge / "capacity").write_bytes(b"45")
        guard.poll()
        assert status.read_bytes() == b"Charging"
        assert json.loads(guard.json_path.read_bytes())["mode"] == "charging"
    print("munch-charge-guard self-test: PASS")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--sysfs-root", type=Path, default=power.POWER_SUPPLY)
    parser.add_argument("--json-path", type=Path, default=CHARGE_GUARD_JSON)
    args = parser.parse_args()
    if args.self_test:
        _self_test()
        return 0
    try:
        guard = ChargeGuard(
            args.sysfs_root, args.json_path,
            int(os.getenv("CHARGE_STOP_PCT", "60")),
            int(os.getenv("CHARGE_RESUME_PCT", "45")),
            float(os.getenv("CHARGE_MAX_TEMP_C", "42.0")),
        )
        interval = int(os.getenv("CHARGE_POLL_SEC", "30"))
        if interval <= 0:
            raise ValueError("CHARGE_POLL_SEC must be positive")
    except ValueError as exc:
        parser.error(str(exc))

    while True:
        try:
            guard.poll()
        except (OSError, ValueError) as exc:
            print(f"munch-charge-guard: {exc}", file=sys.stderr)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
