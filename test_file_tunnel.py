"""Tests for the LAN file tunnel clients, run against a fake printer on 127.0.0.1.

FakePrinter speaks the port-6000 file tunnel over TLS with made-up files and no printer.
The tests run two real clients against it: the reference client and the write helpers,
both taken out of docs/lan-file-tunnel-protocol.md at test time, and bpm's
filetunnel.FileTunnel.

Run directly (no pytest needed):  .venv/bin/python3 test_file_tunnel.py
"""

import datetime
import functools
import hashlib
import io
import json
import os
import re
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path

from bpm import filetunnel
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

_DOC = Path(__file__).resolve().parent / "docs" / "lan-file-tunnel-protocol.md"
_FENCE = "`" * 3
CODE = "12345678"
SILENT_HOLD = 1.5  # seconds a silent fake waits for the next frame before it hangs up
MAGIC_LOGIN = 0x0101013F
MAGIC = 0x0102013F
USB = "/media/usb0/"
HIST = "/userdata/model/history/"
FACTORY_DIR = "/userdata/model/bbl/"
FACTORY = [("factory_sample_1.gcode.3mf", b"factory-1"),
           ("factory_sample_2.gcode.3mf", b"factory-2")]
SLICE_XML = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
             b'<config><plate><metadata key="filament_maps" value="2 1"/></plate></config>\n')
PNG = b"\x89PNG\r\n\x1a\nfake-plate"

# The doc's reference client and write helpers, cut out of the doc as its Verification
# block does. The client is written to a temp folder and imported from there.
_TMP = tempfile.TemporaryDirectory(prefix="file-tunnel-doc-")
_TEXT = _DOC.read_text()
_CLIENT_SRC = re.search("## Reference client.*?" + _FENCE + "python\n(.*?)" + _FENCE,
                        _TEXT, re.S).group(1)
_WRITES_SRC = re.search("## Writes.*?" + _FENCE + "python\n(.*?)" + _FENCE,
                        _TEXT, re.S).group(1)
Path(_TMP.name, "tunnel6000.py").write_text(_CLIENT_SRC)
sys.path.insert(0, _TMP.name)
doc = __import__("tunnel6000")  # by name: an import line would read as an undeclared package

_WRITES = {}
exec(_WRITES_SRC, _WRITES)  # the doc's own upload and delete_usb helpers


def _zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


MODEL_A = _zip({"Metadata/slice_info.config": SLICE_XML, "Metadata/plate_1.png": PNG})
BIG = _zip({"Metadata/slice_info.config": SLICE_XML, "Metadata/plate_1.png": PNG,
            "Metadata/plate_1.gcode": os.urandom(300_000)})
HISTORY = [(f"hist_{i}.gcode.3mf", MODEL_A) for i in range(8)]
LIMITS = _zip({"Metadata/small.bin": bytes(243_560), "Metadata/large.bin": bytes(259_145)})
LOGIN = b"bblp".ljust(8, b"\0") + CODE.encode().ljust(8, b"\0")


def _is_count(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@functools.lru_cache(maxsize=1)
def _cert():
    """One self-signed certificate per test process: making the key is the slow part."""
    tmp = _TMP.name
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fake-printer")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = Path(tmp, "cert.pem"), Path(tmp, "key.pem")
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return str(cert_path), str(key_path)


class FakePrinter:
    """A made-up H2D-style file tunnel. Use as a context manager; `port` is set on entry.

    usb and history are lists of (name, bytes), newest first. The fake holds one
    connection's state at a time, so each test drives one client.
    """

    def __init__(self, usb=(), history=(), notify_first=False, corrupt_md5=False,
                 close_after_login=False, silent=False):
        self.usb = list(usb)
        self.history = list(history)
        self.project = {"Metadata/slice_info.config": SLICE_XML,
                        "Metadata/plate_1.png": PNG}
        self.notify_first = notify_first
        self.corrupt_md5 = corrupt_md5
        self.close_after_login = close_after_login
        self.silent = silent
        self.download_frames = 0
        self.notifications_sent = 0
        self.upload_inits = []
        self._notify_due = notify_first
        self._pending = {}
        self._frame_seq = 0
        self._ctx = None
        self._listener = None
        self.port = None

    def __enter__(self):
        cert, key = _cert()
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(cert, key)
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept_loop, daemon=True).start()
        return self

    def __exit__(self, *exc_info):
        self._listener.close()

    def _accept_loop(self):
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                # the listener was closed by __exit__; the loop ends
                return
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def _handle(self, raw):
        try:
            with self._ctx.wrap_socket(raw, server_side=True) as sock:
                self._session(sock)
        except (OSError, ValueError, struct.error):
            # the client hung up, or sent bytes this fake does not model; the test sees the close
            return

    @staticmethod
    def _read_exact(sock, size):
        buf = bytearray()
        while len(buf) < size:
            chunk = sock.recv(size - len(buf))
            if not chunk:
                raise ConnectionError("client closed")
            buf.extend(chunk)
        return bytes(buf)

    def _read_frame(self, sock):
        length, magic, _seq, _zero = struct.unpack("<IIII", self._read_exact(sock, 16))
        return magic, self._read_exact(sock, length)

    def _send(self, sock, payload):
        sock.sendall(struct.pack("<IIII", len(payload), MAGIC, self._frame_seq, 0) + payload)
        self._frame_seq += 1

    def _session(self, sock):
        magic, login = self._read_frame(sock)
        if magic != MAGIC_LOGIN or login != LOGIN:
            return  # a wrong login layout, user or access code: the fake closes the socket
        self._send(sock, b"\0\0\0\0")
        if self.silent:
            # a client with no timeout of its own then fails late, and never hangs a test run
            sock.settimeout(SILENT_HOLD)
        ready = False
        while True:
            magic, payload = self._read_frame(sock)
            if magic != MAGIC:
                continue
            head, _, rest = payload.partition(b"\n\n")
            msg = json.loads(head)
            if msg.get("mtype") == 12291:
                ready = True
                self._send(sock, json.dumps({"result": 0, "sequence": 0}).encode())
                if self.close_after_login:
                    return
                continue
            if self.silent or not ready or msg.get("mtype") != 12289:
                continue
            for reply, body in self._rpc(msg, rest):
                if self._notify_due:
                    self._notify_due = False
                    self.notifications_sent += 1
                    self._send(sock, json.dumps(
                        {"mtype": 12289, "cmdtype": 256, "sequence": 0}).encode())
                self._send(sock, json.dumps(reply).encode()
                           + (b"" if body is None else b"\n\n" + body))

    def _rpc(self, msg, rest):
        handlers = {1: self._list, 2: self._sub_file, 3: self._delete,
                    4: self._download, 5: self._upload}
        handler = handlers.get(msg.get("cmdtype"))
        if handler is None:
            return []  # any other cmdtype: no reply at all
        seq = msg.get("sequence")
        frames = handler(msg.get("req", {}), rest, seq)
        return [({"cmdtype": msg["cmdtype"], "result": result, "sequence": seq,
                  "reply": reply}, body) for result, reply, body in frames]

    def _md5(self, data):
        return "0" * 32 if self.corrupt_md5 else hashlib.md5(data).hexdigest()

    @staticmethod
    def _entries(items, prefix, offset):
        return [{"name": name, "path": prefix + name, "size": len(blob),
                 "time": 1_700_000_000 - (offset + i) * 60}
                for i, (name, blob) in enumerate(items)]

    def _usb_blob(self, name):
        return next((blob for n, blob in self.usb if n == name), None)

    def _list(self, req, rest, seq):
        if req.get("type") not in ("model", "timelapse", "video"):
            return [(16, {}, None)]
        if req.get("storage") in (None, "", "external"):
            entries = self._entries(self.usb, USB, 0)
        else:
            entries = self._entries(self.history, HIST, 0)
            entries += self._entries(FACTORY, FACTORY_DIR, len(self.history))
        # The printer ignores a negative count. A negative start is not measured: ignored here too.
        if _is_count(req.get("start")):
            entries = entries[req["start"]:]
        if _is_count(req.get("count")):
            entries = entries[:req["count"]]
        return [(0, {"file_lists": entries}, None)]

    def _sub_file(self, req, rest, seq):
        path = (req.get("paths") or [""])[0]
        if not path.startswith(USB):
            return [(2, {}, None)]
        name, _, member = path[len(USB):].partition("#")
        blob = self._usb_blob(name)
        if not member or blob is None:
            return [(14, {}, None)]
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            try:
                info = z.getinfo(member)
            except KeyError:
                # an unknown member is the result-14 case, not an error to raise
                return [(14, {}, None)]
            if info.file_size >= 256_000:
                return [(14, {}, None)]
            return [(0, {}, z.read(member))]

    def _download(self, req, rest, seq):
        path = req.get("path")
        if path == "mem:/16":
            return self._project_member(rest)
        if not (isinstance(path, str) and path.startswith(USB)):
            return [(2, {}, None)]
        blob = self._usb_blob(path[len(USB):])
        if blob is None:
            return [(15, {}, None)]
        chunks = [blob[i:i + 20480] for i in range(0, len(blob), 20480)] or [b""]
        frames = []
        for i, chunk in enumerate(chunks):
            self.download_frames += 1
            if i < len(chunks) - 1:
                frames.append((1, {}, chunk))
            else:
                frames.append((0, {"total": len(blob), "file_md5": self._md5(blob)}, chunk))
        return frames

    def _project_member(self, rest):
        try:
            member = json.loads(rest).get("file_rel_path")
        except ValueError:
            # no JSON parameter after the blank line: the fake answers result 2
            return [(2, {}, None)]
        if member in self.project:
            head = json.dumps({"err_no": 0}).encode()
            data = self.project[member]
            return [(0, {"mem_dl_param_size": len(head), "file_md5": self._md5(data)},
                     head + data)]
        head = json.dumps({"err_no": -2}).encode()
        return [(0, {"mem_dl_param_size": len(head)}, head)]

    def _upload(self, req, rest, seq):
        if "frag_id" in req:
            target = self._pending.pop(seq, None)
            if target is None:
                return [(2, {}, None)]
            self._store(*target, rest)
            return [(0, {}, None)]
        storage, name = req.get("storage"), req.get("path")
        if storage == "udisk":
            exists = any(n == name for n, _ in self.usb)
        elif storage == "emmc":
            exists = any(n == name for n, _ in self.history)
        else:
            return [(2, {}, None)]
        self._pending[seq] = (storage, name)
        self.upload_inits.append(19 if exists else 1)
        return [(self.upload_inits[-1], {"chunk_size": 255}, None)]

    def _store(self, storage, name, data):
        if storage == "udisk":
            self.usb = [(n, b) for n, b in self.usb if n != name]
            self.usb.insert(0, (name, data))
        else:
            self.history = [(n, b) for n, b in self.history if n != name]
            self.history.insert(0, (name, data))
            del self.history[8:]  # the 8-job FIFO drops the oldest

    def _delete(self, req, rest, seq):
        if "paths" in req:
            paths = req["paths"]
            if not all(isinstance(p, str) and p.startswith(USB) for p in paths):
                return [(2, {}, None)]
            for p in paths:
                name = p[len(USB):]
                self.usb = [(n, b) for n, b in self.usb if n != name]
            return [(0, {}, None)]
        if "delete" in req:
            return [(0, {"paths": [f"{USB}timelapse/{n}" for n in req["delete"]]}, None)]
        return [(2, {}, None)]


def _doc(fake):
    return doc.Tunnel("127.0.0.1", CODE, port=fake.port, timeout=5)


def _bpm(fake, timeout=2):
    return filetunnel.FileTunnel("127.0.0.1", CODE, port=fake.port, timeout=timeout)


def _raises(exc, fn):
    try:
        fn()
    except exc as err:
        return str(err)
    raise AssertionError(f"expected {exc.__name__}")


USB_TWO = [("job_1.gcode.3mf", BIG), ("model_a.gcode.3mf", MODEL_A)]


def test_doc_client_lists_both_storages():
    with FakePrinter(usb=USB_TWO, history=HISTORY) as fake, closing(_doc(fake)) as t:
        usb = t.list_files()
        internal = t.list_files(storage="internal")
        assert [e["name"] for e in usb] == ["job_1.gcode.3mf", "model_a.gcode.3mf"]
        assert [e["name"] for e in internal] == (
            [n for n, _ in HISTORY] + [n for n, _ in FACTORY])
        assert all(set(e) == {"name", "path", "size", "time"} for e in usb + internal)
        assert [t.list_files(storage=w) for w in ("external", "udisk")] == [usb, internal]
        assert usb[0]["path"] == "/media/usb0/job_1.gcode.3mf"
        assert usb[0]["size"] == len(BIG)
        assert internal[0]["path"] == "/userdata/model/history/hist_0.gcode.3mf"


def test_doc_client_pages_with_integers_only():
    usb = [("job_1.gcode.3mf", BIG), ("model_a.gcode.3mf", MODEL_A),
           ("extra.gcode.3mf", MODEL_A)]
    with FakePrinter(usb=usb) as fake, closing(_doc(fake)) as t:
        full = t.list_files()
        assert len(full) == 3
        assert t.list_files(start=1, count=2) == full[1:3]
        assert t.list_files(start=1, count=99) == full[1:]
        assert t.list_files(start="1") == full
        assert t.list_files(count=0) == []
        assert t.list_files(count=-1) == full
        assert t.list_files(start=-1) == t.list_files(start=True) == full


def test_doc_client_rejects_an_unknown_list_type():
    with FakePrinter(usb=USB_TWO) as fake, closing(_doc(fake)) as t:
        msg = _raises(doc.TunnelError, lambda: t.list_files(type="photo"))
        assert "result 16" in msg
        assert all(t.call(1, {"type": k})[0]["result"] == 0 for k in ("timelapse", "video"))


def test_doc_client_downloads_a_usb_file_in_frames():
    assert len(BIG) > 50_000
    with FakePrinter(usb=[("job_1.gcode.3mf", BIG)]) as fake, closing(_doc(fake)) as t:
        assert t.download("/media/usb0/job_1.gcode.3mf") == BIG
        assert fake.download_frames >= 3


def test_doc_client_refuses_a_download_with_a_bad_md5():
    with FakePrinter(usb=USB_TWO, corrupt_md5=True) as fake, closing(_doc(fake)) as t:
        msg = _raises(doc.TunnelError, lambda: t.download("/media/usb0/model_a.gcode.3mf"))
        assert "md5" in msg


def test_doc_client_refuses_a_project_member_with_a_bad_md5():
    with FakePrinter(corrupt_md5=True) as fake, closing(_doc(fake)) as t:
        msg = _raises(doc.TunnelError, lambda: t.project_member("Metadata/slice_info.config"))
        assert "md5" in msg


def test_doc_client_download_of_a_missing_file_is_result_15():
    with FakePrinter(usb=USB_TWO) as fake, closing(_doc(fake)) as t:
        reply, _ = t.call(4, {"path": "/media/usb0/none.gcode.3mf"})
        assert reply["result"] == 15


def test_doc_client_internal_download_is_result_2():
    with FakePrinter(history=HISTORY) as fake, closing(_doc(fake)) as t:
        reply, _ = t.call(4, {"path": HIST + "hist_0.gcode.3mf"})
        assert reply["result"] == 2


def test_doc_client_reads_one_member():
    with FakePrinter(usb=USB_TWO) as fake, closing(_doc(fake)) as t:
        reply, body = t.call(2, {"paths": [
            "/media/usb0/model_a.gcode.3mf#Metadata/slice_info.config"]})
        assert reply["result"] == 0
        assert body == SLICE_XML


def test_doc_client_member_over_the_limit_is_result_14():
    with FakePrinter(usb=[("job_1.gcode.3mf", BIG)]) as fake, closing(_doc(fake)) as t:
        reply, _ = t.call(2, {"paths": [
            "/media/usb0/job_1.gcode.3mf#Metadata/plate_1.gcode"]})
        assert reply["result"] == 14


def test_doc_client_member_of_an_internal_file_is_result_2():
    with FakePrinter(history=HISTORY) as fake, closing(_doc(fake)) as t:
        reply, _ = t.call(2, {"paths": [
            HIST + "hist_0.gcode.3mf#Metadata/slice_info.config"]})
        assert reply["result"] == 2


def test_doc_client_reads_a_project_member():
    with FakePrinter() as fake, closing(_doc(fake)) as t:
        assert t.project_member("Metadata/slice_info.config") == SLICE_XML
        msg = _raises(doc.TunnelError, lambda: t.project_member("Metadata/plate_1.gcode"))
        assert "err_no -2" in msg


def test_doc_upload_lands_on_usb_and_overwrites():
    with FakePrinter() as fake, closing(_doc(fake)) as t:
        _WRITES["upload"](t, "zz_test.gcode.3mf", MODEL_A)
        assert t.download("/media/usb0/zz_test.gcode.3mf") == MODEL_A
        _WRITES["upload"](t, "zz_test.gcode.3mf", b"second upload")
        assert t.download("/media/usb0/zz_test.gcode.3mf") == b"second upload"
        assert fake.upload_inits == [1, 19]  # new, then exists


def test_doc_upload_to_internal_evicts_the_oldest_of_eight():
    with FakePrinter(history=HISTORY) as fake, closing(_doc(fake)) as t:
        _WRITES["upload"](t, "new_job.gcode.3mf", MODEL_A, storage="emmc")
        _WRITES["upload"](t, "new_job.gcode.3mf", MODEL_A, storage="emmc")
        assert fake.upload_inits == [1, 19]
        hist = [e["name"] for e in t.list_files(storage="internal")
                if e["path"].startswith(HIST)]
        assert hist == ["new_job.gcode.3mf"] + [n for n, _ in HISTORY[:7]]
        assert "hist_7.gcode.3mf" not in hist


def test_doc_delete_usb_removes_the_file():
    with FakePrinter(usb=USB_TWO) as fake, closing(_doc(fake)) as t:
        assert _WRITES["delete_usb"](t, "model_a.gcode.3mf") is True
        assert all(e["name"] != "model_a.gcode.3mf" for e in t.list_files())


def test_delete_by_name_reports_success_and_removes_nothing():
    with FakePrinter(usb=USB_TWO, history=HISTORY) as fake, closing(_doc(fake)) as t:
        before = (t.list_files(), t.list_files(storage="internal"))
        reply, _ = t.call(3, {"delete": ["hist_0.gcode.3mf"], "storage": "emmc"})
        assert reply["result"] == 0
        assert reply["reply"]["paths"] == ["/media/usb0/timelapse/hist_0.gcode.3mf"]
        assert (t.list_files(), t.list_files(storage="internal")) == before


def test_bpm_tunnel_reads_a_project_member():
    with FakePrinter() as fake, _bpm(fake) as t:
        assert t.project_member("Metadata/slice_info.config") == SLICE_XML


def test_bpm_tunnel_skips_a_printer_notification():
    with FakePrinter(notify_first=True) as fake, _bpm(fake) as t:
        assert t.project_member("Metadata/plate_1.png") == PNG
        assert fake.notifications_sent == 1


def test_bpm_tunnel_raises_on_a_refused_member():
    with FakePrinter() as fake, _bpm(fake) as t:
        msg = _raises(filetunnel.FileTunnelError,
                      lambda: t.project_member("Metadata/plate_1.gcode"))
        assert "refused" in msg


def test_bpm_tunnel_raises_on_a_bad_checksum():
    with FakePrinter(corrupt_md5=True) as fake, _bpm(fake) as t:
        msg = _raises(filetunnel.FileTunnelError,
                      lambda: t.project_member("Metadata/slice_info.config"))
        assert "checksum" in msg


def test_bpm_tunnel_raises_when_the_printer_closes():
    with FakePrinter(close_after_login=True) as fake, _bpm(fake) as t:
        _raises(filetunnel.FileTunnelError,
                lambda: t.project_member("Metadata/slice_info.config"))


def test_bpm_tunnel_times_out_on_a_silent_printer():
    with FakePrinter(silent=True) as fake, _bpm(fake, timeout=0.3) as t:
        started = time.monotonic()
        msg = _raises(filetunnel.FileTunnelError,
                      lambda: t.project_member("Metadata/slice_info.config"))
        # bpm gave up on its own clock, before the fake hangs up at SILENT_HOLD
        assert time.monotonic() - started < SILENT_HOLD - 0.5
        assert "closed by the printer" not in msg


def _member(t, name):
    reply, body = t.call(2, {"paths": [USB + name]})
    return reply["result"], body


def test_member_read_follows_the_measured_size_limit():
    with FakePrinter(usb=[("limits.gcode.3mf", LIMITS)]) as fake, closing(_doc(fake)) as t:
        assert _member(t, "limits.gcode.3mf#Metadata/small.bin") == (0, bytes(243_560))
        assert _member(t, "limits.gcode.3mf#Metadata/large.bin")[0] == 14


def test_member_read_refuses_a_bare_path_and_an_unknown_member():
    with FakePrinter(usb=USB_TWO) as fake, closing(_doc(fake)) as t:
        assert _member(t, "model_a.gcode.3mf#Metadata/slice_info.config") == (0, SLICE_XML)
        assert _member(t, "model_a.gcode.3mf")[0] == 14
        assert _member(t, "model_a.gcode.3mf#Metadata/none.config")[0] == 14
        assert _member(t, "none.gcode.3mf#Metadata/slice_info.config")[0] == 14


def test_delete_outside_the_usb_stick_is_refused():
    with FakePrinter(usb=USB_TWO, history=HISTORY) as fake, closing(_doc(fake)) as t:
        before = (t.list_files(), t.list_files(storage="internal"))
        reply, _ = t.call(3, {"paths": [HIST + "hist_0.gcode.3mf"]})
        assert reply["result"] == 2
        assert (t.list_files(), t.list_files(storage="internal")) == before


def test_fake_printer_answers_malformed_requests_with_result_2():
    with FakePrinter() as fake, closing(_doc(fake)) as t:
        # The fake's own rule: how a real printer answers these is not measured.
        for cmd, req in ((3, {}), (4, {"path": "mem:/16"}), (5, {"frag_id": 0}), (5, {"storage": "x"})):
            assert t.call(cmd, req)[0]["result"] == 2, (cmd, req)


@contextmanager
def _raw(fake, login, magic=MAGIC_LOGIN):
    """A bare TLS socket that has sent one login frame. For layouts no real client sends."""
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the fake's certificate is self-signed
    with socket.create_connection(("127.0.0.1", fake.port), 2) as tcp, ctx.wrap_socket(tcp) as sock:
        sock.sendall(struct.pack("<IIII", len(login), magic, 0, 0) + login)
        yield sock


def _answer(sock):
    """The payload of the next frame, b"" for a hang-up, None for silence."""
    try:
        head = FakePrinter._read_exact(sock, 16)
        return FakePrinter._read_exact(sock, struct.unpack("<IIII", head)[0])
    except TimeoutError:
        return None
    except ConnectionError:
        return b""


def test_fake_printer_takes_only_the_documented_login():
    # The fake's own rule. How a real printer answers a wrong layout is not measured.
    with FakePrinter() as fake:
        for login, magic, answer in ((LOGIN, MAGIC_LOGIN, b"\0\0\0\0"),
                                     (LOGIN, MAGIC, b""),
                                     (b"user".ljust(8, b"\0") + LOGIN[8:], MAGIC_LOGIN, b""),
                                     (LOGIN.ljust(64, b"\0"), MAGIC_LOGIN, b"")):
            with _raw(fake, login, magic) as sock:
                assert _answer(sock) == answer, (login, hex(magic))


def test_fake_printer_answers_only_known_commands_after_setup():
    ask = json.dumps({"mtype": 12289, "cmdtype": 1, "sequence": 7, "req": {"type": "model"}}).encode()
    setup = json.dumps({"mtype": 12291, "sequence": 0, "req": {}}).encode()
    with FakePrinter(usb=USB_TWO) as fake, _raw(fake, LOGIN) as sock:
        def send(payload, magic=MAGIC):
            sock.sendall(struct.pack("<IIII", len(payload), magic, 0, 0) + payload)
        assert _answer(sock) == b"\0\0\0\0"
        sock.settimeout(0.3)
        send(ask)
        assert _answer(sock) is None
        send(setup, MAGIC_LOGIN)
        assert _answer(sock) is None
        send(setup)
        assert json.loads(_answer(sock))["result"] == 0
        send(ask)
        assert json.loads(_answer(sock))["sequence"] == 7
        send(ask.replace(b'"cmdtype": 1', b'"cmdtype": 6'))
        assert _answer(sock) is None


def test_fake_printer_hangs_up_after_its_silent_hold():
    # The fake's own rule: a client with no timeout then fails a test late and never hangs it.
    with FakePrinter(silent=True) as fake, closing(
            doc.Tunnel("127.0.0.1", CODE, port=fake.port, timeout=SILENT_HOLD + 2)) as t:
        started = time.monotonic()
        try:
            t.list_files()
        except (doc.TunnelError, OSError):
            # the expected end: the fake hung up, or the client gave up waiting
            waited = time.monotonic() - started
        else:
            raise AssertionError("a silent fake answered")
        assert waited < SILENT_HOLD + 1


def test_fake_printer_closes_on_a_wrong_access_code():
    # The fake's own rule. How a real printer answers a wrong code is not measured.
    with FakePrinter() as fake:
        try:
            doc.Tunnel("127.0.0.1", "87654321", port=fake.port, timeout=5).close()
        except (doc.TunnelError, OSError):
            # the expected end: the fake hung up before the login ack
            return
        raise AssertionError("a wrong access code was accepted")


def test_bpm_tunnel_open_fails_on_a_wrong_access_code():
    with FakePrinter() as fake:
        _raises(filetunnel.FileTunnelError,
                lambda: filetunnel.FileTunnel("127.0.0.1", "87654321", port=fake.port, timeout=2))


def test_bpm_tunnel_open_fails_on_a_closed_port():
    probe = socket.create_server(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    msg = _raises(filetunnel.FileTunnelError,
                  lambda: filetunnel.FileTunnel("127.0.0.1", CODE, port=port, timeout=2))
    assert msg.startswith("tunnel open failed")


if __name__ == "__main__":
    import traceback
    failed = 0
    for tname, fn in sorted(globals().items()):
        if tname.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {tname}")
            except Exception:
                failed += 1
                print(f"FAIL {tname}")
                traceback.print_exc()
    print(f"{failed} failed")
    sys.exit(1 if failed else 0)
