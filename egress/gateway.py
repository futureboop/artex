#!/usr/bin/env python3
"""Set up a fail-closed network namespace before ARTEX joins it.

Only this gateway container has NET_ADMIN. The ARTEX container shares its
network namespace but neither its filesystem nor its proxy credentials.
"""

import ipaddress
import json
import os
import random
import re
import signal
import socket
import subprocess
import sys
import time
from urllib.parse import unquote, urlsplit


DB_IP = ipaddress.IPv4Address(os.environ.get("ARTEX_EGRESS_DB_IP", "172.28.224.2"))
LOCAL_SUBNETS = [
    ipaddress.IPv4Network(value.strip())
    for value in os.environ.get(
        "ARTEX_EGRESS_LOCAL_SUBNETS", "172.28.223.0/24,172.28.224.0/24"
    ).split(",")
]
CONFIG_PATH = "/run/artex-egress/config.json"
DNS_BRIDGE_BINARY = "/usr/local/bin/artex-dnsbridge"


def read_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise RuntimeError("SOCKS5 server closed the connection")
        data.extend(chunk)
    return bytes(data)


def parse_proxy(raw):
    parsed = urlsplit(raw)
    if parsed.scheme not in ("socks5", "socks5h"):
        raise ValueError("transparent TCP/UDP mode requires a SOCKS5 proxy")
    if parsed.query or parsed.fragment or parsed.path:
        raise ValueError("SOCKS5 URL must not contain a path, query, or fragment")
    try:
        host = ipaddress.IPv4Address(parsed.hostname or "")
        port = parsed.port
    except (ValueError, TypeError) as exc:
        raise ValueError("SOCKS5 host must be an IPv4 literal and port must be valid") from exc
    if port is None:
        raise ValueError("SOCKS5 URL must include a port")
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if bool(username) != bool(password):
        raise ValueError("SOCKS5 username and password must both be set")
    if len(username.encode()) > 255 or len(password.encode()) > 255:
        raise ValueError("SOCKS5 credentials must be at most 255 bytes each")
    return host, port, username, password


def parse_proxies():
    raw = os.environ.get("ARTEX_EGRESS_SOCKS5_LIST", "").strip()
    if not raw:
        raw = os.environ["ARTEX_EGRESS_SOCKS5"]
    parts = [part.strip() for part in raw.split(",") if part.strip()]
    if not parts:
        raise ValueError("no SOCKS5 proxies configured")
    return [parse_proxy(part) for part in parts]


def udp_relay_address(host, port, username, password):
    """Require UDP ASSOCIATE, then learn the relay IP for the kill switch."""
    with socket.create_connection((str(host), port), timeout=8) as sock:
        sock.settimeout(8)
        method = 2 if username else 0
        sock.sendall(bytes((5, 1, method)))
        if read_exact(sock, 2) != bytes((5, method)):
            raise RuntimeError("SOCKS5 server does not accept the configured authentication")
        if method == 2:
            user = username.encode()
            secret = password.encode()
            sock.sendall(bytes((1, len(user))) + user + bytes((len(secret),)) + secret)
            if read_exact(sock, 2) != b"\x01\x00":
                raise RuntimeError("SOCKS5 authentication failed")
        sock.sendall(b"\x05\x03\x00\x01" + b"\x00" * 6)
        version, status, reserved, atyp = read_exact(sock, 4)
        if (version, status, reserved) != (5, 0, 0):
            raise RuntimeError(f"SOCKS5 UDP ASSOCIATE failed (status {status})")
        if atyp == 1:
            relay = ipaddress.IPv4Address(read_exact(sock, 4))
        elif atyp == 3:
            read_exact(sock, read_exact(sock, 1)[0])
            relay = None
        elif atyp == 4:
            read_exact(sock, 16)
            relay = None
        else:
            raise RuntimeError(f"SOCKS5 returned unsupported relay address type {atyp}")
        read_exact(sock, 2)  # relay port varies by association; the IP is pinned.
        return host if relay is not None and relay.is_unspecified else relay


def source_port_rules(tags):
    """Assign small interleaved port blocks to the configured outbounds."""
    if len(tags) <= 1:
        return []
    try:
        low, high = map(int, open("/proc/sys/net/ipv4/ip_local_port_range").read().split())
    except (OSError, ValueError):
        low, high = 32768, 60999
    if high < low:
        low, high = 32768, 60999
    block = 100
    rules = []
    for start in range(low, high + 1, block):
        end = min(start + block - 1, high)
        tag = random.choice(tags)
        rules.append({"source_port_range": [f"{start}:{end}"], "outbound": tag})
    return rules


def sing_box_config(proxies):
    outbounds = []
    tags = []
    for index, (host, port, username, password) in enumerate(proxies, 1):
        tag = f"jp-{index}"
        tags.append(tag)
        outbound = {
            "type": "socks",
            "tag": tag,
            "server": str(host),
            "server_port": port,
            "version": "5",
        }
        if username:
            outbound.update(username=username, password=password)
        outbounds.append(outbound)

    if len(tags) > 1:
        outbounds.append(
            {
                "type": "urltest",
                "tag": "auto",
                "outbounds": tags,
                "url": "https://www.gstatic.com/generate_204",
                "interval": "3m",
                "tolerance": 50,
            }
        )
        final = "auto"
    else:
        final = tags[0]

    return {
        "log": {"level": "warn"},
        "dns": {
            "servers": [
                {
                    "type": "https",
                    "tag": "remote-dns",
                    "server": "8.8.8.8",
                    "path": "/dns-query",
                    "tls": {"enabled": True, "server_name": "dns.google"},
                    "detour": final,
                }
            ],
            "final": "remote-dns",
        },
        "inbounds": [
            {
                "type": "tun",
                "tag": "transparent",
                "interface_name": "tun0",
                "address": ["198.18.0.1/30", "fdfe:dcba:9876::1/126"],
                "dns_address": ["198.18.0.2", "fdfe:dcba:9876::2"],
                "dns_mode": "hijack",
                "auto_route": True,
                "auto_redirect": True,
                "strict_route": True,
                "route_exclude_address": [str(subnet) for subnet in LOCAL_SUBNETS],
            }
        ],
        "outbounds": outbounds,
        "route": {
            "auto_detect_interface": True,
            # Explicit TUN DNS addresses need a matching route action.
            "rules": [
                {"inbound": "transparent", "port": 53, "action": "hijack-dns"},
                {"network": "icmp", "action": "reject"},
            ]
            + source_port_rules(tags),
            "final": final,
        },
    }


def detect_wan_interface(host):
    route = subprocess.check_output(["ip", "-4", "route", "get", str(host)], text=True)
    match = re.search(r"\bdev\s+([A-Za-z0-9_.:-]+)", route)
    if not match:
        raise RuntimeError("cannot identify the proxy-facing network interface")
    return match.group(1)


def install_kill_switch(endpoints, wan_interface):
    allow_tcp = set()
    allow_udp = set()
    for host, port, relay in endpoints:
        allow_tcp.add(f'    oifname "{wan_interface}" ip daddr {host} tcp dport {port} accept')
        allow_udp.add(f'    oifname "{wan_interface}" ip daddr {relay} meta l4proto udp accept')
    rules = f"""
table inet artex_egress {{
  chain output {{
    # sing-box's auto_redirect output hooks run at mangle+1/+2; filter later.
    type filter hook output priority 10; policy drop;
    ct state established,related accept
    ct status dnat meta l4proto tcp accept
    meta mark 0x2023 meta l4proto udp accept
    oifname "lo" ip daddr 127.0.0.11 udp dport 53 reject
    oifname "lo" ip daddr 127.0.0.11 tcp dport 53 reject
    oifname "lo" accept
    ip daddr {DB_IP} tcp dport 5432 accept
{chr(10).join(sorted(allow_tcp))}
{chr(10).join(sorted(allow_udp))}
    oifname "tun0" meta l4proto {{ tcp, udp }} accept
  }}
}}
"""
    subprocess.run(["nft", "-f", "-"], input=rules, text=True, check=True)


def run_services():
    stopping = False

    def stop(_signum, _frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    bridge = subprocess.Popen([DNS_BRIDGE_BINARY])
    sing_box = subprocess.Popen(["sing-box", "run", "-c", CONFIG_PATH])
    try:
        while not stopping:
            if sing_box.poll() is not None:
                raise RuntimeError("sing-box exited")
            if bridge.poll() is not None:
                print("[egress] DNS bridge exited; restarting it", file=sys.stderr, flush=True)
                bridge = subprocess.Popen([DNS_BRIDGE_BINARY])
            time.sleep(1)
    finally:
        for process in (bridge, sing_box):
            if process.poll() is None:
                process.terminate()
        for process in (bridge, sing_box):
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def main():
    proxies = parse_proxies()
    endpoints = []
    override = os.environ.get("ARTEX_EGRESS_UDP_RELAY_IP", "").strip()
    for host, port, username, password in proxies:
        relay = None
        try:
            relay = udp_relay_address(host, port, username, password)
        except (OSError, RuntimeError) as exc:
            print(f"[egress] UDP ASSOCIATE failed for {host}:{port}: {exc}", file=sys.stderr, flush=True)
        if override:
            relay = ipaddress.IPv4Address(override)
        if relay is None:
            relay = host
        endpoints.append((host, port, relay))

    os.makedirs(os.path.dirname(CONFIG_PATH), mode=0o700, exist_ok=True)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as config_file:
        json.dump(sing_box_config(proxies), config_file)
    subprocess.run(["sing-box", "check", "-c", CONFIG_PATH], check=True)
    install_kill_switch(endpoints, detect_wan_interface(proxies[0][0]))
    print(f"[egress] kill switch active; {len(proxies)} SOCKS5 proxies configured", flush=True)
    run_services()


if __name__ == "__main__":
    try:
        main()
    except (KeyError, ValueError, RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        print(f"[egress] startup failed: {exc}", file=sys.stderr, flush=True)
        sys.exit(1)
