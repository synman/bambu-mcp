"""Tests for finding and adding a printer without the access code passing through a chat.

Covers the 2026-12-25 finding on a Windows host with Bambu Studio open: discover_printers
blocked for its timeout and returned count 0, twice, while a printer on the same LAN was
printing, and the log held nothing. The tool could not say why, and two causes fit: bpm's
BambuDiscovery binds UDP 2021 without SO_REUSEADDR inside a thread, so a bind failure (Bambu
Studio keeps that port) never reaches the tool; and with inbound UDP dropped by the host
firewall nothing can be heard at all. Which one it was on that host was not established.
The fix covers both and makes the first visible: lan_discovery (a listener that shares
the port and reports a failed bind, plus a TCP 8883 scan that reads the serial from the
printer's TLS certificate), studio_config (the access code Bambu Studio already saved) and
local_prompt (a window on the server's own screen), wired into discover_printers and
add_printer.

Real sockets and a real TLS server on 127.0.0.1; no printer, no LAN traffic, no running
daemon. The credential store, the session manager and the window are stubbed in the
add_printer tests.

Run directly (no pytest needed):  .venv/bin/python3 test_printer_onboarding.py
"""

import datetime
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lan_discovery  # noqa: E402
import local_prompt  # noqa: E402
import studio_config  # noqa: E402
from tools import discovery, management  # noqa: E402

SERIAL = "01P00A451601234"
CODE = "a1b2c3d4"
NOTIFY = (
    "NOTIFY * HTTP/1.1\r\n"
    "HOST: 239.255.255.250:1990\r\n"
    "Server: UPnP/1.0\r\n"
    "Location: 192.168.1.57\r\n"
    "NT: urn:bambulab-com:device:3dprinter:1\r\n"
    f"USN: {SERIAL}\r\n"
    "Cache-Control: max-age=1800\r\n"
    "DevModel.bambu.com: C11\r\n"
    "DevName.bambu.com: Kids printer\r\n"
    "DevConnect.bambu.com: cloud\r\n"
    "DevBind.bambu.com: occupied\r\n"
    "DevVersion.bambu.com: 01.07.00.00\r\n\r\n"
)


def _free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class _Patched:
    """Set attributes for the length of a with-block and put the originals back."""

    def __init__(self, target, **values):
        self.target, self.values, self.saved = target, values, {}

    def __enter__(self):
        for key, value in self.values.items():
            self.saved[key] = getattr(self.target, key)
            setattr(self.target, key, value)
        return self

    def __exit__(self, *exc):
        for key, value in self.saved.items():
            setattr(self.target, key, value)


# ── SSDP parsing and listening ──────────────────────────────────────────────

def test_a_bambu_announcement_is_parsed():
    item = lan_discovery.parse_ssdp(NOTIFY)
    assert item == {
        "name": "Kids printer", "ip": "192.168.1.57", "serial": SERIAL, "model": "C11",
        "connect_state": "cloud", "bind_state": "occupied", "firmware_version": "01.07.00.00",
        "found_by": "ssdp",
    }, item


def test_other_ssdp_traffic_is_ignored():
    upnp = "NOTIFY * HTTP/1.1\r\nNT: upnp:rootdevice\r\nUSN: uuid:1234::upnp:rootdevice\r\nLocation: http://192.168.1.1:80/d.xml\r\n\r\n"
    assert lan_discovery.parse_ssdp(upnp) is None
    assert lan_discovery.parse_ssdp("garbage") is None
    assert lan_discovery.parse_ssdp(NOTIFY.replace(f"USN: {SERIAL}\r\n", "")) is None


def test_a_location_given_as_a_url_yields_the_address():
    item = lan_discovery.parse_ssdp(NOTIFY.replace("Location: 192.168.1.57", "Location: http://192.168.1.57:80/x"))
    assert item["ip"] == "192.168.1.57", item


def test_listen_hears_an_announcement():
    port = _free_udp_port()

    def announce():
        time.sleep(0.3)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.sendto(NOTIFY.encode(), ("127.0.0.1", port))

    threading.Thread(target=announce, daemon=True).start()
    printers, status = lan_discovery.listen(1.5, ports=(port,))
    assert status == {str(port): "listening"}, status
    assert list(printers) == [SERIAL] and printers[SERIAL]["ip"] == "192.168.1.57", printers


def test_listen_shares_a_port_another_program_shares():
    port = _free_udp_port()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            other.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        other.bind(("", port))
        _, status = lan_discovery.listen(0.2, ports=(port,))
    assert status == {str(port): "listening"}, status


def test_a_port_that_cannot_be_bound_is_reported_and_not_waited_on():
    # The pre-fix behaviour: the bind error died in a thread and the call slept out its timeout.
    port = _free_udp_port()
    if sys.platform == "win32":
        return  # an exclusive bind needs SO_EXCLUSIVEADDRUSE there; the POSIX case proves the path
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as other:
        other.bind(("", port))  # no SO_REUSEADDR: nobody else may bind it
        started = time.monotonic()
        printers, status = lan_discovery.listen(5, ports=(port,))
        took = time.monotonic() - started
    assert printers == {}
    assert status[str(port)].startswith("bind failed:"), status
    assert took < 1.0, f"waited {took:.1f}s on a port that was never bound"


# ── scanning ────────────────────────────────────────────────────────────────

def _certificate(subject_cn: str, issuer_cn: str, issuer_org: str, folder: Path) -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_cn)]))
        .issuer_name(x509.Name([
            x509.NameAttribute(NameOID.COMMON_NAME, issuer_cn),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, issuer_org),
        ]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = folder / f"{subject_cn}.crt", folder / f"{subject_cn}.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    return str(cert_path), str(key_path)


class _TlsHost:
    """A TLS server on 127.0.0.1 presenting one certificate, like a printer's MQTT port."""

    def __init__(self, subject_cn, issuer_cn, issuer_org):
        self.folder = Path(tempfile.mkdtemp())
        cert, key = _certificate(subject_cn, issuer_cn, issuer_org, self.folder)
        self.ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ctx.load_cert_chain(cert, key)
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.open = True
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while self.open:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                with self.ctx.wrap_socket(conn, server_side=True) as tls:
                    tls.settimeout(1)
                    try:
                        tls.recv(1)
                    except OSError:
                        pass
            except OSError:
                pass

    def close(self):
        self.open = False
        self.sock.close()
        shutil.rmtree(self.folder, ignore_errors=True)


def test_a_printer_certificate_yields_its_serial():
    host = _TlsHost(SERIAL, "BBL CA", "BBL Technologies Co., Ltd")
    try:
        found = lan_discovery.probe("127.0.0.1", timeout=1.0, port=host.port)
    finally:
        host.close()
    assert found is not None and found["found_by"] == "scan", found
    assert found["serial"] == SERIAL and found["ip"] == "127.0.0.1", found


def test_another_tls_host_is_reported_but_not_as_a_printer():
    host = _TlsHost("homeassistant", "Local CA", "Somebody")
    try:
        found = lan_discovery.probe("127.0.0.1", timeout=1.0, port=host.port)
    finally:
        host.close()
    assert found == {"ip": "127.0.0.1", "certificate_subject": "homeassistant",
                     "certificate_issuer": "O=Somebody,CN=Local CA"}, found


def test_a_closed_port_is_nothing():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert lan_discovery.probe("127.0.0.1", timeout=0.5, port=port) is None


def test_scan_sorts_printers_from_other_hosts():
    printer = _TlsHost(SERIAL, "BBL CA", "BBL Technologies Co., Ltd")
    try:
        printers, info = lan_discovery.scan([ipaddress.ip_network("127.0.0.1/32")], port=printer.port)
    finally:
        printer.close()
    assert list(printers) == [SERIAL], printers
    assert info["networks"] == ["127.0.0.1/32"] and info["addresses_tried"] == 1, info
    assert info["other_hosts"] == [], info


def test_scan_never_probes_this_computer_or_past_the_limit():
    tried = []
    with _Patched(lan_discovery, probe=lambda ip, timeout, port: tried.append(ip),
                  local_addresses=lambda: [(ipaddress.IPv4Address("10.0.0.7"), 24)]):
        lan_discovery.scan([ipaddress.ip_network("10.0.0.0/24")])
        assert "10.0.0.7" not in tried and len(tried) == 253, len(tried)
        tried.clear()
        lan_discovery.scan([ipaddress.ip_network("10.0.0.0/20")])
        assert len(tried) == lan_discovery.MAX_SCAN_HOSTS, len(tried)


def test_default_networks_are_private_real_and_no_wider_than_a_24():
    interfaces = [
        ("Intel(R) Ethernet Ethernet", ipaddress.IPv4Address("10.1.2.3"), 16),
        ("Intel(R) Wi-Fi 6 Wi-Fi", ipaddress.IPv4Address("192.168.1.5"), 24),
        ("", ipaddress.IPv4Address("192.168.1.6"), 24),
        ("Public uplink", ipaddress.IPv4Address("8.8.8.8"), 24),
        ("Hyper-V Virtual Ethernet Adapter vEthernet (WSL)", ipaddress.IPv4Address("172.29.0.1"), 20),
        ("Fortinet SSL VPN Virtual Ethernet Adapter Ethernet 3", ipaddress.IPv4Address("10.212.134.9"), 24),
        ("WireGuard Tunnel wg0", ipaddress.IPv4Address("10.8.0.2"), 24),
    ]
    with _Patched(lan_discovery, _interfaces=lambda: interfaces):
        nets = [str(n) for n in lan_discovery.default_networks()]
        assert nets == ["10.1.2.0/24", "192.168.1.0/24"], nets
        assert len(lan_discovery.local_addresses()) == 7, "listening still joins on every adapter"


def test_this_computers_addresses_can_be_read():
    for name, addr, prefix in lan_discovery._interfaces():
        assert isinstance(name, str) and isinstance(addr, ipaddress.IPv4Address) and 0 < prefix <= 32
        assert not addr.is_loopback


def test_subnet_must_be_a_small_private_ipv4_range():
    assert str(lan_discovery.parse_subnet("192.168.20.0/24")) == "192.168.20.0/24"
    assert str(lan_discovery.parse_subnet(" 192.168.20.57 ")) == "192.168.20.57/32"
    assert str(lan_discovery.parse_subnet("10.0.3.9/22")) == "10.0.0.0/22"
    for bad in ("8.8.8.0/24", "10.0.0.0/16", "127.0.0.0/24", "169.254.1.0/24", "fd00::/64", "printer", ""):
        try:
            lan_discovery.parse_subnet(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} was accepted")


# ── the slicer's saved access codes ─────────────────────────────────────────

def _conf(folder: Path, name: str, data: dict) -> Path:
    path = folder / name
    path.write_text(json.dumps(data, indent=1) + "\n# MD5 checksum 0123456789ABCDEF0123456789ABCDEF\n", encoding="utf-8")
    return path


def test_saved_codes_are_read_from_a_studio_settings_file():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        studio = _conf(tmp, "BambuStudio.conf", {
            "app": {"language": "en"},
            "access_code": {SERIAL: "11112222", "03919C000000001": "", "OTHER000000001": "way-too-long-to-be-a-code"},
            "user_access_code": {SERIAL.lower(): CODE},
        })
        missing = tmp / "OrcaSlicer.conf"
        broken = tmp / "broken.conf"
        broken.write_text("{ not json", encoding="utf-8")
        codes = studio_config.saved_codes([studio, missing, broken])
        assert codes == {SERIAL: CODE}, "the code the user typed must win, unusable values are dropped"
        assert studio_config.lookup(SERIAL.lower(), [studio]) == CODE
        assert studio_config.lookup("NOPE", [studio]) is None
        assert studio_config.saved_serials([studio]) == {SERIAL}
        assert studio_config.saved_codes([missing]) == {}


def test_settings_paths_follow_the_platform():
    names = [p.name for p in studio_config.candidate_paths()]
    assert names == ["BambuStudio.conf", "OrcaSlicer.conf"], names
    with _Patched(studio_config.sys, platform="win32"), _Patched(studio_config.os, environ={"APPDATA": "/roaming"}):
        assert studio_config.candidate_paths()[0] == Path("/roaming") / "BambuStudio" / "BambuStudio.conf"


# ── the window ──────────────────────────────────────────────────────────────

def _window_reply(stdout: str):
    def run(args, **kwargs):
        assert kwargs["stdin"] == subprocess.DEVNULL, "the window must not inherit the MCP stdin"
        assert kwargs["capture_output"] is True, "the window must not write to the MCP stdout"
        assert len(args) == 6 and args[1] == "-I", "only the label and the timeout are passed to the window"
        return subprocess.CompletedProcess(args, 0, stdout=stdout, stderr="")
    return run


def test_the_window_answers_are_told_apart():
    cases = {
        '{"code": "a1b2c3d4"}\n': ("a1b2c3d4", ""),
        '{"cancelled": true}\n': (None, "the window was cancelled"),
        '{"timeout": true}\n': (None, "nobody answered the window within 300 seconds"),
        '{"error": "TclError: no display"}\n': (None, "the window could not be opened (TclError: no display)"),
        "": (None, "the window closed without an answer"),
        "Traceback...\n": (None, "the window closed without an answer"),
    }
    for stdout, expected in cases.items():
        with _Patched(local_prompt.subprocess, run=_window_reply(stdout)):
            assert local_prompt.ask_access_code("x") == expected, stdout


def test_a_window_that_never_returns_is_given_up_on():
    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])
    with _Patched(local_prompt.subprocess, run=run):
        assert local_prompt.ask_access_code("x", timeout=2) == (None, "nobody answered the window within 2 seconds")


def _python_with_tk():
    for exe in (sys.executable, "python3", "python3.12", "python3.13"):
        try:
            if subprocess.run([exe, "-c", "import tkinter"], capture_output=True, timeout=20).returncode == 0:
                return exe
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None


def test_the_real_window_returns_what_was_typed():
    exe = _python_with_tk()
    if exe is None or (sys.platform != "win32" and not os.environ.get("DISPLAY")):
        print("     (skipped: needs tkinter and a display; run under xvfb-run)")
        return
    with _Patched(local_prompt.sys, executable=exe):
        assert local_prompt.ask_access_code("Kids printer", timeout=20, _auto=" a1b2 c3d4 ") == ("a1b2c3d4", "")
        code, why = local_prompt.ask_access_code("Kids printer", timeout=1.5)
        assert (code, why) == (None, "nobody answered the window within 1 seconds"), (code, why)


# ── discover_printers ───────────────────────────────────────────────────────

def _ssdp_item():
    return dict(lan_discovery.parse_ssdp(NOTIFY))


def _scan_item(serial="03919C460100001", ip="192.168.1.99"):
    return {"name": "", "ip": ip, "serial": serial, "model": "", "connect_state": "", "bind_state": "",
            "firmware_version": "", "found_by": "scan"}


class _Network:
    """Stand-ins for the listener, the scanner and the saved codes."""

    def __init__(self, heard=None, scanned=None, codes=None):
        self.heard, self.scanned, self.codes = heard or {}, scanned or {}, codes or {}
        self.scans = []
        self.status = {"2021": "listening", "1990": "listening"}

    def __enter__(self):
        info = {"networks": ["192.168.1.0/24"], "addresses_tried": 253, "seconds": 2.0, "other_hosts": []}
        self.patches = [
            _Patched(lan_discovery, listen=lambda timeout: (dict(self.heard), dict(self.status)),
                     scan=lambda networks=None: (self.scans.append(networks), (dict(self.scanned), dict(info)))[1]),
            _Patched(studio_config, saved_serials=lambda: set(self.codes), lookup=lambda serial: self.codes.get(serial.upper())),
        ]
        for patch in self.patches:
            patch.__enter__()
        return self

    def __exit__(self, *exc):
        for patch in reversed(self.patches):
            patch.__exit__(*exc)


def test_a_heard_printer_needs_no_scan_and_says_whether_its_code_is_saved():
    with _Network(heard={SERIAL: _ssdp_item()}, codes={SERIAL: CODE}) as net:
        result = discovery.discover_printers(1)
    assert net.scans == [], "auto must not scan when a printer announced itself"
    assert result["count"] == 1 and result["scan"] is None, result
    entry = result["discovered"][0]
    assert entry["serial"] == SERIAL and entry["ip"] == "192.168.1.57" and entry["found_by"] == "ssdp", entry
    assert entry["access_code_on_this_computer"] is True, entry
    assert set(entry) >= {"name", "ip", "serial", "model", "model_decoded", "bind_state", "connect_state",
                          "firmware_version"}, "the keys callers already rely on must stay"
    assert CODE not in json.dumps(result), "the access code must never be returned"


def test_silence_falls_back_to_a_scan():
    with _Network(scanned={"03919C460100001": _scan_item()}) as net:
        result = discovery.discover_printers(1)
    assert net.scans == [None], net.scans
    assert result["count"] == 1 and result["scan"]["addresses_tried"] == 253, result
    assert result["discovered"][0]["found_by"] == "scan"
    assert result["discovered"][0]["access_code_on_this_computer"] is False


def test_scan_modes():
    with _Network() as net:
        quiet = discovery.discover_printers(1, scan="never")
        assert net.scans == [] and quiet["count"] == 0 and quiet["scan"] is None, quiet
        assert "scan=" in quiet["note"], quiet["note"]
    with _Network(heard={SERIAL: _ssdp_item()}, scanned={SERIAL: _scan_item(SERIAL, "192.168.1.57"),
                                                           "03919C460100001": _scan_item()}) as net:
        both = discovery.discover_printers(1, scan="ALWAYS")
        assert net.scans == [None], net.scans
        found = {e["serial"]: e["found_by"] for e in both["discovered"]}
        assert found == {SERIAL: "ssdp", "03919C460100001": "scan"}, "an announcement is the richer entry and wins"
    with _Network() as net:
        nothing = discovery.discover_printers(1)
        assert nothing["count"] == 0 and "192.168.1.0/24" in nothing["note"], nothing["note"]


def test_a_subnet_is_scanned_and_bad_arguments_are_refused():
    with _Network(heard={SERIAL: _ssdp_item()}) as net:
        discovery.discover_printers(1, subnet="192.168.20.57")
        assert [str(n) for n in net.scans[0]] == ["192.168.20.57/32"], net.scans
        for kwargs in ({"scan": "sometimes"}, {"subnet": "8.8.8.8"}, {"subnet": "10.0.0.0/8"},
                       {"subnet": "192.168.1.0/24", "scan": "never"}):
            result = discovery.discover_printers(1, **kwargs)
            assert set(result) == {"error"} and result["error"].startswith("Discovery failed: "), (kwargs, result)
        assert len(net.scans) == 1, "a refused call must not touch the network"


# ── add_printer ─────────────────────────────────────────────────────────────

class _Server:
    """Stand-ins for the credential store, the session manager, the saved codes and the window."""

    def __init__(self, codes=None):
        self.codes = codes or {}
        self.saved, self.started, self.lookups, self.windows = {}, [], [], []
        self.answer = threading.Event()
        self.reply = (None, "the window was cancelled")

    def _save(self, name, ip, access_code, serial):
        self.saved[name] = {"ip": ip, "access_code": access_code, "serial": serial}

    def _ask(self, label, *args, **kwargs):
        self.windows.append(label)
        assert self.answer.wait(10), "test never answered the window"
        return self.reply

    def _lookup(self, serial):
        self.lookups.append(serial)
        return self.codes.get(serial.upper())

    def answer_window(self, reply):
        self.reply = reply
        self.answer.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with management._code_window_lock:
                entry = management._code_windows.get("kids")
                if entry is None or entry["thread"] is None:
                    break
            time.sleep(0.01)
        self.answer = threading.Event()

    def __enter__(self):
        management._code_windows.clear()
        fake_sessions = type("S", (), {"start_printer": lambda _self, name: self.started.append(name)})()
        self.patches = [
            _Patched(management.auth, save_printer_credentials=self._save),
            _Patched(management, session_manager=fake_sessions),
            _Patched(studio_config, lookup=self._lookup),
            _Patched(local_prompt, ask_access_code=self._ask),
        ]
        for patch in self.patches:
            patch.__enter__()
        return self

    def __exit__(self, *exc):
        self.answer.set()
        for patch in reversed(self.patches):
            patch.__exit__(*exc)
        management._code_windows.clear()


def test_a_code_given_outright_behaves_as_before():
    with _Server(codes={SERIAL: "99998888"}) as server:
        out = management.add_printer("kids", "192.168.1.57", SERIAL, CODE, user_permission=True)
    assert out == "Printer 'kids' added and session started.", out
    assert server.saved == {"kids": {"ip": "192.168.1.57", "access_code": CODE, "serial": SERIAL}}
    assert server.started == ["kids"] and server.lookups == [] and server.windows == []


def test_without_permission_nothing_is_read_opened_or_saved():
    with _Server(codes={SERIAL: CODE}) as server:
        out = management.add_printer("kids", "192.168.1.57", SERIAL)
    assert out.startswith("Error: user_permission must be True"), out
    assert server.saved == {} and server.started == [] and server.lookups == [] and server.windows == []


def test_an_empty_code_is_filled_from_the_slicer_settings():
    with _Server(codes={SERIAL: CODE}) as server:
        out = management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
    assert out == ("Printer 'kids' added and session started. The access code was read from the "
                   "slicer's saved settings on this computer."), out
    assert server.saved["kids"]["access_code"] == CODE and server.started == ["kids"]
    assert server.windows == [], "no window when the code is already on this computer"
    assert CODE not in out, "the code must not be echoed"


def test_with_no_saved_code_a_window_is_opened_and_the_call_does_not_wait():
    with _Server() as server:
        started = time.monotonic()
        first = management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
        assert time.monotonic() - started < 2, "add_printer must not block on the user"
        assert first.startswith("Waiting for the access code for 'kids'"), first
        assert server.saved == {}, "nothing is saved before the user answers"
        second = management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
        assert second.startswith("Still waiting"), second
        assert len(server.windows) == 1, "a second call must not open a second window"
        server.answer_window((CODE, ""))
        assert server.saved == {"kids": {"ip": "192.168.1.57", "access_code": CODE, "serial": SERIAL}}
        assert server.started == ["kids"]
        assert CODE not in first + second


def test_a_cancelled_window_is_reported_once_then_reopened():
    with _Server() as server:
        management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
        server.answer_window((None, "the window was cancelled"))
        told = management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
        assert told.startswith("No access code was entered for 'kids': the window was cancelled."), told
        assert server.saved == {} and len(server.windows) == 1
        again = management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
        assert again.startswith("Waiting for the access code for 'kids'"), again
        assert len(server.windows) == 2
        server.answer_window((CODE, ""))
        assert server.saved["kids"]["access_code"] == CODE


def test_ask_skips_a_saved_code_that_turned_out_wrong():
    with _Server(codes={SERIAL: "00000000"}) as server:
        out = management.add_printer("kids", "192.168.1.57", SERIAL, "ask", user_permission=True)
        assert out.startswith("Waiting for the access code for 'kids'"), out
        assert server.lookups == [], "'ask' must not consult the saved settings"
        server.answer_window((CODE, ""))
        assert server.saved["kids"]["access_code"] == CODE


def test_a_failing_credential_store_is_reported_whichever_way_the_code_came():
    def boom(**kwargs):
        raise OSError("disk full")
    with _Server(codes={SERIAL: CODE}) as server:
        with _Patched(management.auth, save_printer_credentials=boom):
            out = management.add_printer("kids", "192.168.1.57", SERIAL, user_permission=True)
            assert out == "Error saving credentials for 'kids': disk full", out
            management.add_printer("kids", "192.168.1.57", SERIAL, "ask", user_permission=True)
            server.answer_window((CODE, ""))
            told = management.add_printer("kids", "192.168.1.57", SERIAL, "ask", user_permission=True)
            assert told.startswith("Error saving credentials for 'kids': disk full"), told


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
            except Exception as exc:  # noqa: BLE001 - report, don't mask
                failures += 1
                print(f"ERROR {name}: {type(exc).__name__}: {exc}")
    sys.exit(1 if failures else 0)
