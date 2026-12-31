"""Resolve a configured router MAC on one directly connected IPv4 subnet."""
from contextlib import ExitStack, closing
import ipaddress
import json
import socket
import subprocess
from threading import Lock
import time


def ip_json(*args):
    return json.loads(subprocess.check_output(["ip", "-j", "-4", *args], timeout=2))


class CudyDiscovery:
    def __init__(self, source, subnet, mac, port, preferred):
        self.source = source
        self.subnet = subnet
        self.mac = mac.lower()
        self.port = port
        self.preferred = str(preferred)
        self.lock = Lock()
        self.cached = None
        self.checked = float("-inf")

    def interface(self):
        for interface in ip_json("address", "show", "up"):
            for address in interface["addr_info"]:
                if address["local"] == self.source:
                    network = ipaddress.IPv4Interface(f'{self.source}/{address["prefixlen"]}').network
                    if self.subnet.subnet_of(network):
                        return interface["ifname"]
        return None

    def neighbors(self, interface):
        result = []
        for entry in ip_json("neigh", "show", "dev", interface):
            address = ipaddress.IPv4Address(entry["dst"])
            if address in self.subnet and entry.get("lladdr", "").lower() == self.mac:
                result.append((str(address), entry.get("state", [])))
        return result

    def reachable(self, interface):
        for host, state in self.neighbors(interface):
            if "REACHABLE" in state or "PERMANENT" in state:
                return host
        return None

    def solicit(self, addresses):
        # A nonblocking TCP connect asks the kernel to resolve each on-link address through ARP.
        # No SSH command or other application data is sent during discovery.
        with ExitStack() as stack:
            for address in addresses:
                sock = stack.enter_context(closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)))
                sock.bind((self.source, 0))
                sock.setblocking(False)
                sock.connect_ex((address, self.port))
            time.sleep(.16)

    def locate(self, interface):
        known = [host for host, _ in self.neighbors(interface)]
        first = list(dict.fromkeys([*known, self.preferred]))
        first = [host for host in first if ipaddress.IPv4Address(host) in self.subnet]
        self.solicit(first)
        if found := self.reachable(interface):
            return found
        rest = [str(address) for address in self.subnet.hosts()
                if str(address) != self.source and str(address) not in first]
        for offset in range(0, len(rest), 24):
            self.solicit(rest[offset:offset+24])
            if found := self.reachable(interface):
                return found
        # The kernel can keep an old matching entry in DELAY before sending a fresh ARP probe.
        for _ in range(16 if known else 4):
            time.sleep(.24)
            if found := self.reachable(interface):
                return found
        return None

    def resolve(self):
        with self.lock:
            if time.monotonic() - self.checked < 8:
                return self.cached
            try:
                interface = self.interface()
                self.cached = self.locate(interface) if interface else None
            except (OSError, ValueError, subprocess.SubprocessError):
                self.cached = None
            self.checked = time.monotonic()
            return self.cached
