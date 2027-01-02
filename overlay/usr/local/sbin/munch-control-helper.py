#!/usr/bin/env python3
"""Privileged, local-only K40S hardware controls."""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib" / "munch"))
import munch_control as control
import munch_power as power


def write_number(path: Path, value: int) -> None:
    path.write_bytes(str(value).encode("ascii"))


class Hardware:
    def __init__(self, root: Path = Path("/")) -> None:
        self.root = root
        self.usb_status = root / "run/munch-usb/status.json"
        self.usb_state = root / "var/lib/munch-usb/state.json"
        self.sys = root / "sys"
        self.state_path = root / "run/munch-control/state.json"
        self.defaults = root / "etc/default/munch-charge-guard"
        self.guard = power.ChargeGuard(
            self.sys / "class/power_supply", root / "run/munch-power/charge_guard.json",
            max_temp_c=float(os.getenv("CHARGE_MAX_TEMP_C", "42")),
            mode_path=root / "var/lib/munch-power/charge_mode.json",
        )
        mode = power.read_object(self.guard.mode_path).get("charge_mode")
        self.state = {
            "perf_mode": power.read_object(self.state_path).get("perf_mode", "balanced"),
            "charge_mode": mode if mode in ("desk60", "travel100") else "desk60",
            "brightness_pct": 35,
        }
        self.snapshot()

    def torch_node(self) -> Path | None:
        leds = self.sys / "class/leds"
        preferred = leds / "white:torch"
        if (preferred / "brightness").is_file():
            return preferred
        return next((p for p in sorted(leds.glob("*torch*")) if (p / "brightness").is_file()), None)

    def snapshot(self) -> dict:
        led = self.torch_node()
        self.state["torch_supported"] = led is not None
        self.state["torch"] = bool(led and power.read_int(led / "brightness"))
        usb = power.read_object(self.usb_status)
        if "tethering" not in usb:
            usb = power.read_object(self.usb_state)
        self.state["usb_tethering"] = bool(usb.get("tethering", False))
        power.publish(self.state_path, self.state)
        return dict(self.state)

    def set_tethering(self, enabled: bool) -> None:
        ctl = "/usr/local/bin/munch-usb-ctl"
        if self.root == Path("/") and os.access(ctl, os.X_OK):
            try:
                subprocess.run([ctl, "tethering", "on" if enabled else "off"], check=True, timeout=10)
            except subprocess.SubprocessError as exc:
                raise OSError("USB control failed") from exc
        else:
            for path in (self.usb_state, self.usb_status):
                power.publish(path, {**power.read_object(path), "tethering": enabled,
                                     "mode": "tethering" if enabled else "routerless"})

    def set_performance(self, mode: str) -> None:
        policies = sorted((self.sys / "devices/system/cpu/cpufreq").glob("policy[0-9]*"))
        if not policies:
            raise OSError("no cpufreq policies")
        governor = b"performance" if mode == "performance" else b"schedutil"
        for policy in policies:
            available = [int(s) for s in power.read_text(policy / "scaling_available_frequencies").split()
                         if s.isdigit()]
            limit = power.read_int(policy / "cpuinfo_max_freq") or max(available, default=0)
            cap = {"policy4": 1996800, "policy7": 1478400}.get(policy.name)
            if mode == "powersave" and cap:
                limit = max((f for f in available if f <= cap), default=cap)
            if limit <= 0:
                raise OSError("missing CPU frequency limit")
            (policy / "scaling_governor").write_bytes(governor)
            write_number(policy / "scaling_max_freq", limit)
        self.state["perf_mode"] = mode

    def set_charge(self, mode: str) -> None:
        stop, resume = power.CHARGE_MODES[mode]
        power.publish(self.guard.mode_path, {"charge_mode": mode, "stop_pct": stop, "resume_pct": resume})
        self.state["charge_mode"] = mode
        self.guard.poll()
        try:
            cfg = self.defaults.read_text(encoding="utf-8") if self.defaults.exists() else ""
            for name, value in (("CHARGE_STOP_PCT", stop), ("CHARGE_RESUME_PCT", resume)):
                line = f"{name}={value}"
                cfg, count = re.subn(rf"(?m)^{name}=.*$", line, cfg)
                if not count:
                    cfg = (cfg.rstrip() + "\n" if cfg else "") + line + "\n"
            self.defaults.write_bytes(cfg.encode())
        except OSError:
            # The mode file remains authoritative on a read-only /etc.
            pass

    def apply(self, fields: dict) -> dict:
        control.validate(fields)
        if "usb_tethering" in fields:
            self.set_tethering(fields["usb_tethering"])
        if "charge_mode" in fields:
            self.set_charge(fields["charge_mode"])
        if "perf_mode" in fields:
            self.set_performance(fields["perf_mode"])
        if "brightness_pct" in fields:
            pct = fields["brightness_pct"]
            for panel in (self.sys / "class/backlight").glob("*"):
                maximum = power.read_int(panel / "max_brightness")
                if maximum and maximum > 0:
                    write_number(panel / "brightness", max(1, min(maximum, round(maximum * pct / 100))))
            self.state["brightness_pct"] = pct
        if "torch" in fields:
            led = self.torch_node()
            if led:
                maximum = power.read_int(led / "max_brightness") or 1
                write_number(led / "brightness", min(maximum, 128) if fields["torch"] else 0)
        return self.snapshot()

    def handle(self, conn: socket.socket) -> None:
        with conn:
            conn.settimeout(2)
            try:
                response = {"ok": True, "control": self.apply(control.receive(conn))}
            except (ValueError, RecursionError):
                response = {"ok": False, "error": "invalid request"}
            except OSError as exc:
                print(f"hardware control failed: {exc}", file=sys.stderr)
                response = {"ok": False, "error": "hardware unavailable"}
            try:
                conn.sendall(json.dumps(response).encode() + b"\n")
            except OSError:
                pass


def serve() -> None:
    import grp

    hw = Hardware()
    path = control.SOCKET_PATH
    path.unlink(missing_ok=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(str(path))
        os.chmod(path, 0o660)
        try:
            os.chown(path, 0, grp.getgrnam("munch-dash").gr_gid)
        except KeyError:
            pass
        server.listen(8)
        while True:
            conn, _ = server.accept()
            hw.handle(conn)


def _self_test() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sysfs = root / "sys"

        def node(name, value):
            path = sysfs / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(str(value).encode())
            return path

        cpu = "devices/system/cpu/cpufreq"
        for n, table in [(0, "1804800"), (4, "1958400 2054400 2419200"), (7, "1401600 1516800 3187200")]:
            node(f"{cpu}/policy{n}/scaling_available_frequencies", table)
            node(f"{cpu}/policy{n}/cpuinfo_max_freq", table.split()[-1])
        node("class/backlight/ae94000.dsi.0/max_brightness", 200)
        led = "white:torch" if os.name == "posix" else "white-torch"
        node(f"class/leds/{led}/max_brightness", 255)
        torch = node(f"class/leds/{led}/brightness", 0)
        node("class/power_supply/bq27z561-0/capacity", 89)
        node("class/power_supply/bq27z561-0/temp", 350)
        status = node("class/power_supply/pm8150b-charger/status", "Charging")
        hw = Hardware(root)
        assert hw.snapshot()["usb_tethering"] is False
        assert hw.apply({"usb_tethering": True})["usb_tethering"] is True
        assert power.read_object(hw.usb_status)["tethering"] is True
        hw.usb_status.unlink()
        assert hw.snapshot()["usb_tethering"] is True
        assert hw.apply({"usb_tethering": False})["usb_tethering"] is False
        assert power.read_object(hw.usb_state)["tethering"] is False
        hw.defaults.parent.mkdir(parents=True)
        for mode in control.PERF_MODES:
            hw.apply({"perf_mode": mode})
            limits = [1958400, 1401600] if mode == "powersave" else [2419200, 3187200]
            for n, limit in zip((0, 4, 7), [1804800, *limits], strict=True):
                policy = sysfs / cpu / f"policy{n}"
                assert power.read_int(policy / "scaling_max_freq") == limit
                assert power.read_text(policy / "scaling_governor") == (
                    "performance" if mode == "performance" else "schedutil")
        for mode in ("desk60", "travel100", "desk60"):
            hw.apply({"charge_mode": mode})
            assert status.read_bytes() == (b"Charging" if mode == "travel100" else b"Not charging")
            assert power.read_object(hw.guard.json_path)["charge_mode"] == mode
            stop, resume = power.CHARGE_MODES[mode]
            assert power.read_object(hw.guard.mode_path) == {
                "charge_mode": mode, "stop_pct": stop, "resume_pct": resume,
            }
            assert f"CHARGE_STOP_PCT={stop}" in hw.defaults.read_text().splitlines()
            assert f"CHARGE_RESUME_PCT={resume}" in hw.defaults.read_text().splitlines()
        hw.apply({"brightness_pct": 65, "torch": True})
        assert power.read_int(sysfs / "class/backlight/ae94000.dsi.0/brightness") == 130
        assert torch.read_bytes() == b"128"
        hw.apply({"torch": False})
        assert torch.read_bytes() == b"0"
        torch.unlink()
        assert not hw.apply({"torch": True})["torch_supported"]
        client, peer = socket.socketpair()
        with client:
            worker = threading.Thread(target=hw.handle, args=(peer,))
            worker.start()
            client.sendall(b'{"brightness_pct":55}\n')
            assert control.receive(client)["control"]["brightness_pct"] == 55
            worker.join()
    print("munch-control-helper self-test: PASS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--self-test", action="store_true")
    if parser.parse_args().self_test:
        _self_test()
    else:
        serve()


if __name__ == "__main__":
    main()
