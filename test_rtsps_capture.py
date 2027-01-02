"""
test_rtsps_capture.py — camera/rtsps_stream.py against a camera port that goes silent.

A real local socket stands in for the camera and FFmpeg does the waiting, because the fault this guards against lives
there: FFmpeg ignores an option it does not know, so a time limit can be passed and never hold.

Run: .venv/bin/python3 run_tests.py test_rtsps_capture.py
"""

from __future__ import annotations

import contextlib
import datetime
import socket
import ssl
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from camera import rtsps_stream

LIMIT_S = 1.0    # the time limit each capture is given
GIVE_UP_S = 15   # a capture still waiting after this long hangs


def _certificate(folder: Path) -> Path:
    """A throwaway certificate and its key in one file, made here so no key is kept in the tree."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "camera.test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1)).sign(key, hashes.SHA256()))
    path = folder / "camera.pem"
    path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                       serialization.NoEncryption()) + cert.public_bytes(serialization.Encoding.PEM))
    return path


@contextlib.contextmanager
def _silent_camera(stops: str):
    """A camera port that stops talking `stops`: before the TLS handshake, after it, or after its first answer.
    Yields (port, reached), where `reached` is set once the client has come that far."""
    reached, held = threading.Event(), []
    with tempfile.TemporaryDirectory() as tmp, socket.create_server(("127.0.0.1", 0)) as server:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(_certificate(Path(tmp)))

        def serve() -> None:
            conn, _ = server.accept()
            held.append(conn)
            if stops != "before the handshake":
                conn = context.wrap_socket(conn, server_side=True)
                held.append(conn)
            if stops == "after its first answer":
                cseq = next(line for line in conn.recv(4096).decode().split("\r\n") if line.startswith("CSeq"))
                conn.sendall(f"RTSP/1.0 200 OK\r\n{cseq}\r\nPublic: OPTIONS, DESCRIBE, SETUP, PLAY\r\n\r\n".encode())
            reached.set()

        threading.Thread(target=serve, daemon=True).start()
        try:
            yield server.getsockname()[1], reached
        finally:
            for conn in held:
                conn.close()


def _capture(port: int) -> tuple[str, float]:
    """One capture against the port: how it ended, or "hangs", and the seconds it took."""
    ended: list[str] = []

    def run() -> None:
        try:
            rtsps_stream.capture_frame("127.0.0.1", "code", timeout=LIMIT_S)
            ended.append("a frame")
        except Exception as exc:
            ended.append(type(exc).__name__)

    with mock.patch.object(rtsps_stream, "_build_url", lambda ip, code: f"rtsps://u:x@{ip}:{port}/live"):
        began = time.monotonic()
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(GIVE_UP_S)
        return (ended or ["hangs"])[0], time.monotonic() - began


def _silent_case(stops: str) -> None:
    with _silent_camera(stops) as (port, reached):
        how, took = _capture(port)
        assert reached.is_set(), f"silent {stops}: the capture never came that far ({how})"
        assert how not in ("hangs", "a frame"), f"silent {stops}: {how} after {took:.1f} s"
        assert LIMIT_S * 0.5 < took < GIVE_UP_S / 2, f"silent {stops}: {how} after {took:.1f} s"


def test_a_camera_silent_before_the_handshake_ends_the_capture_at_its_limit():
    _silent_case("before the handshake")


def test_a_camera_silent_after_the_handshake_ends_the_capture_at_its_limit():
    _silent_case("after the handshake")


def test_a_camera_silent_after_its_first_answer_ends_the_capture_at_its_limit():
    _silent_case("after its first answer")


if __name__ == "__main__":
    import run_tests

    raise SystemExit(run_tests.main([__file__]))
