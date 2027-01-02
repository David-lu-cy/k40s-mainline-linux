#!/usr/bin/python3
"""Monitor the K40S USB link and serve DHCPv4 without cycling the interface."""
import argparse
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time

# Share the controller's probes and atomic state management from the same overlay.
ctl_path = Path(__file__).resolve().parents[1] / "bin/munch-usb-ctl"
loader = importlib.machinery.SourceFileLoader("munch_usb_ctl", str(ctl_path))
ctl = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(ctl)

INTERVAL = 0.4
DNSMASQ = "/usr/sbin/dnsmasq"
SERVER = "172.16.42.1"
DNS = ("223.5.5.5", "119.29.29.29", "1.1.1.1")
POOL = [socket.inet_aton(f"172.16.42.{i}") for i in range(10, 51)]
COOKIE = b"\x63\x82\x53\x63"
ZERO = b"\0" * 4


def dnsmasq_config(tethering: bool) -> str:
    duration = "1h" if tethering else "12h"
    router = f"3,{SERVER}" if tethering else "3"
    dns = "6," + ",".join(DNS) if tethering else "6"
    return (
        "port=0\ninterface=usb0\nexcept-interface=lo\nbind-dynamic\n"
        "pid-file=/run/munch-usb/dnsmasq.pid\n"
        "dhcp-leasefile=/run/munch-usb/dnsmasq.leases\n"
        f"dhcp-range=172.16.42.10,172.16.42.50,255.255.255.0,{duration}\n"
        f"dhcp-option={router}\ndhcp-option={dns}\n"
    )


def parse_options(data):
    options = {}
    i = 0
    while i < len(data):
        code = data[i]
        i += 1
        if code == 255:
            return options
        if code == 0:
            continue
        if i == len(data) or i + 1 + data[i] > len(data):
            break
        size = data[i]
        i += 1
        options[code] = data[i:i + size]
        i += size
    return {}


def option(code, value):
    return bytes((code, len(value))) + value


class DHCPv4:
    """Small direct-link DHCP server. Never respond to relays or other servers."""
    def __init__(self):
        self.leases = {}

    def reply(self, packet, tethering):
        if (packet[:3] != b"\x01\x01\x06" or packet[24:28] != ZERO
                or packet[236:240] != COOKIE):
            return None
        opts = parse_options(packet[240:])
        server = socket.inet_aton(SERVER)
        if opts.get(54, server) != server or len(opts.get(50, ZERO)) != 4:
            return None
        kind = opts.get(53)
        client = packet[28:34]
        if kind == b"\x07":  # RELEASE
            self.leases.pop(client, None)
            return None
        if kind not in (b"\x01", b"\x03"):  # DISCOVER / REQUEST
            return None
        now = time.monotonic()
        self.leases = {key: lease for key, lease in self.leases.items() if lease[1] > now}
        busy = {ip for key, (ip, _) in self.leases.items() if key != client}
        requested = opts.get(50, packet[12:16])
        response = 2 if kind == b"\x01" else 5  # OFFER / ACK
        if response == 2 and client in self.leases:
            address = self.leases[client][0]
        elif requested in POOL and requested not in busy:
            address = requested
        elif response == 5:
            response, address = 6, ZERO  # NAK an invalid or conflicting lease
        else:
            address = next((ip for ip in POOL if ip not in busy), None)
            if not address:
                return None

        header = bytearray(240)
        header[:3] = b"\x02\x01\x06"
        header[4:8] = packet[4:8]  # transaction id
        header[10:12] = packet[10:12]
        if response == 5:
            header[12:16] = packet[12:16]
        header[16:20] = address
        header[28:44] = packet[28:44]
        header[236:] = COOKIE
        options = option(53, bytes([response])) + option(54, server)
        if response != 6:
            seconds = 3600 if tethering else 43200
            # Reserve an offer briefly without shortening a valid lease.
            if response == 5 or client not in self.leases:
                self.leases[client] = (address, now + (seconds if response == 5 else 60))
            options += option(51, struct.pack("!I", seconds))
            options += option(1, socket.inet_aton("255.255.255.0"))
            if tethering:
                options += option(3, server)
                options += option(6, b"".join(map(socket.inet_aton, DNS)))
        return bytes(header + options + b"\xff").ljust(300, b"\0")


class DHCPService:
    def __init__(self, usb):
        self.usb = usb
        self.config = usb.runtime / "dnsmasq.conf"
        self.child = None
        self.sock = None
        self.ifindex = None
        self.fallback = DHCPv4()
        self.enabled = False
        self.failed = False

    def stop(self):
        if self.child is not None:
            if self.child.poll() is None:
                self.child.terminate()
                try:
                    self.child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    self.child.kill()
                    self.child.wait()
            self.child = None
        if self.sock is not None:
            self.sock.close()
            self.sock = None

    def configure(self, enabled):
        ctl.atomic_write(self.config, dnsmasq_config(enabled))
        self.stop()
        self.enabled = enabled
        self.failed = False

    def supervise(self):
        if not self.usb.live:
            return
        if self.child is not None:
            code = self.child.poll()
            if code is None:
                return
            print(f"dnsmasq exited ({code}), using built-in DHCPv4", file=sys.stderr)
            self.child = None
            self.failed = True
        if not self.failed and os.access(DNSMASQ, os.X_OK):
            self.stop()
            try:
                self.child = subprocess.Popen([DNSMASQ, "--keep-in-foreground",
                                               f"--conf-file={self.config}"])
                return
            except OSError as exc:
                print(f"dnsmasq unavailable: {exc}", file=sys.stderr)
                self.failed = True

        index = ctl.read(self.usb.net / "ifindex")
        if self.sock is not None and index != self.ifindex:
            self.stop()
        if index and self.sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"usb0\0")
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind(("", 67))
                sock.setblocking(False)
            except OSError:
                sock.close()
                raise
            self.sock = sock
            self.ifindex = index

    def wait(self, timeout):
        if self.sock is None:
            time.sleep(timeout)
            return
        if not select.select([self.sock], [], [], timeout)[0]:
            return
        packet, peer = self.sock.recvfrom(4096)
        if peer[1] == 68:
            reply = self.fallback.reply(packet, self.enabled)
            if reply:
                destination = "255.255.255.255"
                if packet[12:16] != ZERO and reply[16:20] == packet[12:16]:
                    destination = socket.inet_ntoa(packet[12:16])
                self.sock.sendto(reply, (destination, 68))


def version(path):
    try:
        info = path.stat()
        return info.st_mtime_ns, info.st_ino
    except OSError:
        return None


class Monitor:
    def __init__(self, usb):
        self.usb = usb
        self.dhcp = DHCPService(usb)
        self.previous = None
        self.generation = None
        self.reload = False
        self.stopping = False
        self.retry_at = 0
        self.restore_at = None

    def on_signal(self, signum, frame):
        if signum == signal.SIGHUP:
            self.reload = True
        else:
            self.stopping = True

    def update_config(self):
        usb = self.usb
        revision = version(usb.state), version(usb.reload)
        changed = self.reload or revision != self.generation
        if not changed and (self.restore_at is None or time.monotonic() < self.restore_at):
            return False
        self.reload = False
        with usb.locked():
            enabled = usb.tethering()
            restore = self.generation is None or self.restore_at is not None
            self.restore_at = None
            if restore and enabled:
                try:
                    usb.apply_nat(True)
                except RuntimeError as exc:
                    # Keep the management lease available if nftables isn't ready.
                    print(f"NAT restore failed, retrying in 5s: {exc}", file=sys.stderr)
                    self.restore_at = time.monotonic() + 5
                    enabled = False
            if changed or self.dhcp.enabled != enabled:
                self.dhcp.configure(enabled)
            self.generation = version(usb.state), version(usb.reload)
        return True

    def tick(self):
        usb = self.usb
        refreshed = self.update_config()
        host = any(ctl.read(p) == "host" for p in (usb.root / "sys/class/usb_role").glob("*/role"))
        controllers = {p.parent.name: ctl.read(p) for p in (usb.root / "sys/class/udc").glob("*/state")}
        bound = ctl.read(usb.gadget / "UDC")
        carrier = ctl.read(usb.net / "carrier") == "1"
        operstate = ctl.read(usb.net / "operstate")
        state = (host, controllers, bound, ctl.read(usb.net / "ifindex"), carrier, operstate)
        changed = self.previous != state
        self.previous = state

        # Recover a missed role/add event without ever requesting a forced rebind.
        release = host and bound and not carrier and controllers.get(bound, "not attached") == "not attached"
        missing = not host and controllers and (not usb.net.exists() or bound not in controllers)
        if release or missing:
            if changed or time.monotonic() >= self.retry_at:
                usb.run("/usr/local/sbin/munch-usb-gadget.sh")
                self.retry_at = time.monotonic() + INTERVAL
                refreshed = True
        if not host and usb.net.exists():
            connected = carrier or operstate == "up" or controllers.get(bound) == "configured"
            if (changed and connected) or not usb.up() or usb.ip() != ctl.CIDR:
                usb.run("ip", "link", "set", "usb0", "up")
                usb.run("ip", "addr", "replace", ctl.CIDR, "dev", "usb0")
                usb.tune()
                refreshed = True
        if changed or refreshed:
            return usb.status()
        return None

    def run(self):
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, self.on_signal)
        deadline = time.monotonic()
        try:
            while not self.stopping:
                now = time.monotonic()
                if now >= deadline or self.reload:
                    deadline = now + INTERVAL
                    self.tick()
                    try:
                        self.dhcp.supervise()
                    except OSError as exc:
                        print(f"DHCPv4 bind failed: {exc}", file=sys.stderr)
                try:
                    self.dhcp.wait(max(0, deadline - time.monotonic()))
                except OSError as exc:
                    print(f"DHCPv4 I/O failed: {exc}", file=sys.stderr)
                    self.dhcp.stop()
        finally:
            self.dhcp.stop()


def self_test():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        usb = ctl.USBNetwork(root)
        monitor = Monitor(usb)
        ctl.atomic_write(usb.net / "carrier", "1")
        ctl.atomic_write(usb.net / "operstate", "up")
        ctl.atomic_write(usb.net / "tx_queue_len", "0")
        ctl.atomic_write(usb.forward, "0")
        calls = []

        def simulate(*cmd, **kwargs):
            calls.append(cmd)
            return f"inet {ctl.CIDR}" if cmd[:2] == ("ip", "-o") else ""

        usb.run = simulate
        assert monitor.tick()["mode"] == "routerless"
        assert ("ip", "addr", "replace", ctl.CIDR, "dev", "usb0") in calls
        assert "dhcp-option=3\ndhcp-option=6" in ctl.read(monitor.dhcp.config)
        calls.clear()
        ctl.atomic_write(usb.state, '{"tethering": true}')
        assert monitor.tick()["mode"] == "tethering"
        assert not any("replace" in cmd for cmd in calls)
        assert "dhcp-option=3,172.16.42.1" in ctl.read(monitor.dhcp.config)
        assert Monitor(usb).tick()["tethering"] and ("nft", "-f", "-") in calls
        discover = b"\x01\x01\x06".ljust(236, b"\0") + COOKIE + b"\x35\x01\x01\xff"
        for enabled in (False, True):
            reply = monitor.dhcp.fallback.reply(discover, enabled)
            options = parse_options(reply[240:])
            assert options[53] == b"\x02" and (3 in options) == (6 in options) == enabled
    print("munch-usb-daemon.py self-test: PASS")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--self-test", action="store_true")
    actions.add_argument("--once", action="store_true", help="repair once without starting a DHCP server")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    usb = ctl.USBNetwork()
    if not usb.live:
        parser.error("live operation requires Linux")
    monitor = Monitor(usb)
    if args.once:
        print(json.dumps(monitor.tick()))
    else:
        monitor.run()


if __name__ == "__main__":
    main()
