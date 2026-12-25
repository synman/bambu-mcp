"""
lan_discovery.py — find Bambu Lab printers on the local network.

Two independent methods. Neither changes anything on a printer, and neither needs or learns
an access code.

  listen()  Passive. Hears the SSDP announcements printers broadcast to UDP 2021 (and the
            239.255.255.250:1990 group). Unlike bpm's BambuDiscovery it shares the port with
            Bambu Studio (SO_REUSEADDR) and reports a failed bind instead of hiding it.

  scan()    Active. Tries TCP 8883, the printer's MQTT port, on every address of the local
            private /24 networks and reads the TLS certificate the host presents. A Bambu
            printer's certificate is issued by a BBL CA and carries the serial as its subject
            CN, which is all add_printer needs besides the address. Because the connections
            are outbound it still works when announcements cannot be heard: UDP 2021 taken by
            another program, or inbound UDP dropped by the host firewall.

This module is deliberately self-contained (stdlib, plus cryptography and ifaddr which the
server already depends on) so it can be exercised without a printer: see test_lan_discovery.py.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import select
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("bambu_mcp." + __name__)

SSDP_PORTS = (2021, 1990)
SSDP_GROUP = "239.255.255.250"
MQTT_PORT = 8883
MAX_SCAN_HOSTS = 1024
MAX_AUTO_NETWORKS = 4

# SSDP header -> key of the printer dict.
_HEADER_FIELDS = {
    "location": "ip",
    "usn": "serial",
    "devmodel.bambu.com": "model",
    "devname.bambu.com": "name",
    "devconnect.bambu.com": "connect_state",
    "devbind.bambu.com": "bind_state",
    "devversion.bambu.com": "firmware_version",
}
_SERIAL_RE = re.compile(r"[0-9A-Z]{10,24}")
# Adapters no printer can sit behind (tunnels, host-only virtual switches): never scanned unasked.
_SKIP_ADAPTERS = (
    "vpn", "tunnel", "tap-", "wireguard", "tailscale", "zerotier", "anyconnect", "fortinet",
    "globalprotect", "pangp", "vethernet", "hyper-v", "wsl", "docker", "virtualbox", "vmware",
    "loopback", "bluetooth",
)


def decode_model(serial: str) -> str:
    """PrinterModel enum name bpm infers from a serial, "UNKNOWN" when it cannot."""
    try:
        from bpm.bambutools import getPrinterModelBySerial

        model = getPrinterModelBySerial(serial)
        return getattr(model, "name", str(model))
    except Exception as e:
        log.debug("decode_model: the library could not decode the serial: %s", e)
        return "UNKNOWN"


def _blank(ip: str, serial: str, found_by: str) -> dict:
    return {
        "name": "",
        "ip": ip,
        "serial": serial,
        "model": "",
        "connect_state": "",
        "bind_state": "",
        "firmware_version": "",
        "found_by": found_by,
    }


# ── passive: SSDP ───────────────────────────────────────────────────────────

def parse_ssdp(text: str) -> dict | None:
    """Return the printer one SSDP datagram announces, or None when it is not a Bambu one."""
    headers: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            headers[key.strip().lower()] = value.strip()
    kind = headers.get("nt", "") or headers.get("st", "")
    is_bambu = "bambulab" in kind.lower() or any(k.endswith(".bambu.com") for k in headers)
    if not is_bambu or not headers.get("usn"):
        return None
    item = _blank("", "", "ssdp")
    for header, field in _HEADER_FIELDS.items():
        item[field] = headers.get(header, "")
    if "://" in item["ip"]:  # a URL rather than the bare address
        item["ip"] = item["ip"].split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[0]
    return item


def _interfaces() -> list[tuple[str, ipaddress.IPv4Address, int]]:
    """(adapter name, address, prefix length) for each IPv4 address of this host.

    The prefix is 24 and the name "" when they cannot be read. Loopback, link-local and
    unspecified addresses are left out.
    """
    found: dict[str, tuple[str, int]] = {}
    try:
        import ifaddr

        for adapter in ifaddr.get_adapters():
            for ip in adapter.ips:
                if isinstance(ip.ip, str):  # IPv4 is a str, IPv6 a tuple
                    found[ip.ip] = (f"{adapter.nice_name} {ip.nice_name}", int(ip.network_prefix))
    except Exception as e:  # ifaddr missing or failing: fall back to what the stdlib knows
        log.debug("local_addresses: ifaddr unavailable: %s", e)
    if not found:
        try:
            for text in socket.gethostbyname_ex(socket.gethostname())[2]:
                found.setdefault(text, ("", 24))
        except OSError as e:
            log.debug("_interfaces: the host name does not resolve: %s", e)
        try:
            # No packet is sent: connecting a UDP socket only selects the outgoing interface.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe_sock:
                probe_sock.connect(("192.0.2.1", 9))
                found.setdefault(probe_sock.getsockname()[0], ("", 24))
        except OSError as e:
            log.debug("_interfaces: no route to pick an outgoing address from: %s", e)
    out = []
    for text, (name, prefix) in found.items():
        try:
            addr = ipaddress.IPv4Address(text)
        except ValueError as e:
            log.debug("_interfaces: skipping address %r: %s", text, e)
            continue
        if addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            continue
        out.append((name, addr, prefix if 0 < prefix <= 32 else 24))
    return out


def local_addresses() -> list[tuple[ipaddress.IPv4Address, int]]:
    """This host's IPv4 addresses with their prefix length, on every adapter."""
    return [(addr, prefix) for _, addr, prefix in _interfaces()]


def _open_listener(port: int, local_ips: list[str]) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        # Share the port: Bambu Studio keeps UDP 2021 bound while it is open.
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError as e:
                log.debug("_open_listener: SO_REUSEPORT refused on UDP %d: %s", port, e)
        sock.bind(("", port))
    except OSError:
        sock.close()
        raise
    if port == 1990:
        group = socket.inet_aton(SSDP_GROUP)
        for ip in local_ips or ["0.0.0.0"]:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, group + socket.inet_aton(ip))
            except OSError as e:
                log.debug("_open_listener: joining %s on %s failed: %s", SSDP_GROUP, ip, e)
    sock.setblocking(False)
    return sock


def listen(timeout: float, ports: tuple[int, ...] = SSDP_PORTS) -> tuple[dict[str, dict], dict[str, str]]:
    """Listen for printer announcements for ``timeout`` seconds.

    Returns ``(printers, status)``: printers keyed by serial, and for each port either
    "listening" or "bind failed: <reason>". When no port could be bound it returns at once
    instead of waiting out a timeout in which nothing can arrive.
    """
    local_ips = [str(addr) for addr, _ in local_addresses()]
    socks: dict[socket.socket, int] = {}
    status: dict[str, str] = {}
    for port in ports:
        try:
            socks[_open_listener(port, local_ips)] = port
            status[str(port)] = "listening"
        except OSError as e:
            status[str(port)] = f"bind failed: {e}"
            log.warning("listen: UDP %d bind failed: %s", port, e)
    printers: dict[str, dict] = {}
    deadline = time.monotonic() + max(0.0, float(timeout))
    try:
        while socks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            readable, _, _ = select.select(list(socks), [], [], min(remaining, 1.0))
            for sock in readable:
                try:
                    data, addr = sock.recvfrom(4096)
                except OSError as e:
                    log.debug("listen: receive on UDP %d failed: %s", socks[sock], e)
                    continue
                item = parse_ssdp(data.decode("utf-8", "replace"))
                if not item:
                    continue
                if not item["ip"]:
                    item["ip"] = addr[0]
                printers[item["serial"]] = item
    finally:
        for sock in socks:
            sock.close()
    return printers, status


# ── active: TCP 8883 + TLS certificate ──────────────────────────────────────

def parse_subnet(text: str) -> ipaddress.IPv4Network:
    """Validate a caller-supplied network ("192.168.1.0/24") or single address to scan.

    Raises ValueError for anything that is not a private IPv4 range of at most
    MAX_SCAN_HOSTS addresses: this tool is for the user's own LAN, never the internet.
    """
    try:
        net = ipaddress.ip_network(text.strip(), strict=False)
    except ValueError as e:
        raise ValueError(f"subnet {text!r} is not an IPv4 network or address: {e}") from None
    if net.version != 4:
        raise ValueError("subnet must be IPv4")
    if not net.is_private or net.is_loopback or net.is_link_local:
        raise ValueError(f"subnet {net} is not a private LAN range; only private networks are scanned")
    if net.num_addresses > MAX_SCAN_HOSTS:
        raise ValueError(f"subnet {net} has {net.num_addresses} addresses; the limit is {MAX_SCAN_HOSTS} (a /22)")
    return net


def default_networks() -> list[ipaddress.IPv4Network]:
    """The private networks this host sits on, each narrowed to the /24 around the host.

    Tunnel and virtual-switch adapters are left out: a scan nobody asked for has no business
    on a VPN, and no printer lives on a host-only switch.
    """
    nets: list[ipaddress.IPv4Network] = []
    for name, addr, prefix in _interfaces():
        if not addr.is_private or any(word in name.lower() for word in _SKIP_ADAPTERS):
            continue
        net = ipaddress.ip_network(f"{addr}/{max(prefix, 24)}", strict=False)
        if net not in nets:
            nets.append(net)
    return nets[:MAX_AUTO_NETWORKS]


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the certificate is read, not trusted
    try:
        ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
    except ssl.SSLError as e:
        log.debug("_tls_context: cipher list not accepted, default kept: %s", e)
    return ctx


def _certificate_names(der: bytes) -> tuple[str, str]:
    """(subject common name, issuer as text) of a DER certificate; empty strings if unreadable."""
    try:
        from cryptography import x509
        from cryptography.x509.oid import NameOID

        cert = x509.load_der_x509_certificate(der)
        names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        return (str(names[0].value) if names else ""), cert.issuer.rfc4514_string()
    except Exception as e:
        log.debug("_certificate_names: unreadable certificate: %s", e)
        return "", ""


def probe(ip: str, timeout: float = 1.0, port: int = MQTT_PORT) -> dict | None:
    """Describe the host answering on ``ip:port``, or None when nothing answers there.

    A Bambu printer comes back as a printer dict (``found_by`` "scan"). Any other TLS host
    comes back as ``{"ip", "certificate_subject", "certificate_issuer"}`` so an unexpected
    certificate layout is visible rather than silently dropped.
    """
    try:
        raw = socket.create_connection((ip, port), timeout=timeout)
    except OSError:
        return None
    try:
        raw.settimeout(max(timeout, 3.0))
        with _tls_context().wrap_socket(raw) as tls:
            der = tls.getpeercert(binary_form=True) or b""
    except OSError as e:  # ssl.SSLError is an OSError
        try:
            raw.close()
        except OSError as close_error:
            log.debug("probe: closing the socket to %s failed: %s", ip, close_error)
        return {"ip": ip, "certificate_subject": "", "certificate_issuer": "", "tls_error": str(e)}
    subject, issuer = _certificate_names(der)
    bambu_issuer = any(mark in issuer.lower() for mark in ("bbl", "bambu"))
    if _SERIAL_RE.fullmatch(subject) and (bambu_issuer or decode_model(subject) != "UNKNOWN"):
        return _blank(ip, subject, "scan")
    return {"ip": ip, "certificate_subject": subject, "certificate_issuer": issuer}


def scan(
    networks: list[ipaddress.IPv4Network] | None = None,
    timeout: float = 1.0,
    workers: int = 128,
    port: int = MQTT_PORT,
) -> tuple[dict[str, dict], dict]:
    """Probe every address of ``networks`` (default: this host's private /24s).

    Returns ``(printers, info)``: printers keyed by serial, and info with the networks and
    address count tried, the seconds taken, and up to ten non-printer hosts that answered.
    """
    nets = list(networks) if networks is not None else default_networks()
    own = {str(addr) for addr, _ in local_addresses()}
    hosts: list[str] = []
    for net in nets:
        candidates = [net.network_address] if net.num_addresses == 1 else net.hosts()
        for host in candidates:
            text = str(host)
            if text not in own and text not in hosts:
                hosts.append(text)
    hosts = hosts[:MAX_SCAN_HOSTS]
    started = time.monotonic()
    answers: list[dict] = []
    if hosts:
        with ThreadPoolExecutor(max_workers=min(workers, len(hosts)), thread_name_prefix="bambu-scan") as pool:
            answers = [a for a in pool.map(lambda ip: probe(ip, timeout, port), hosts) if a]
    printers = {a["serial"]: a for a in answers if a.get("found_by") == "scan"}
    others = [a for a in answers if a.get("found_by") != "scan"]
    info = {
        "networks": [str(n) for n in nets],
        "addresses_tried": len(hosts),
        "seconds": round(time.monotonic() - started, 1),
        "other_hosts": others[:10],
    }
    log.info("scan: %d printers on %s (%d addresses, %.1fs)", len(printers), info["networks"], len(hosts), info["seconds"])
    return printers, info
