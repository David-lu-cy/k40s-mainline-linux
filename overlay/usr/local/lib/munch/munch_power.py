"""Read the K40S fuel gauge for the charge guard and dashboard."""
from __future__ import annotations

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
