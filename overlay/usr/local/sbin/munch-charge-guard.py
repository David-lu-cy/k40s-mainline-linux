#!/usr/bin/env python3
"""Limit K40S battery charging without suspending the PMIC USB input."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "munch"))
from munch_power import CHARGE_GUARD_JSON, MODE_PATH, POWER_SUPPLY, ChargeGuard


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
        guard = ChargeGuard(root, root / "run/charge_guard.json", mode_path=root / "mode.json")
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
    parser.add_argument("--sysfs-root", type=Path, default=POWER_SUPPLY)
    parser.add_argument("--mode-path", type=Path, default=MODE_PATH)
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
            mode_path=args.mode_path,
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
