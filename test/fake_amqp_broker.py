"""An AMQP 0-9-1 broker double, answering just enough for a kombu ``Consumer`` to consume.

It talks to the real py-amqp and kombu over a real (optionally TLS) socket, so tests see
how they behave when the broker goes away, which the ``memory://`` transport cannot show.
"""

import datetime as dt
import socket
import ssl
import struct
import threading
import time

from amqp import spec
from amqp.serialization import (
    dumps,
    loads,
)
from cryptography import x509
from cryptography.hazmat.primitives import (
    hashes,
    serialization,
)
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

FRAME_METHOD = 1
FRAME_HEARTBEAT = 8
FRAME_END = b"\xce"
HEARTBEAT_FRAME = struct.pack(">BHI", FRAME_HEARTBEAT, 0, 0) + FRAME_END


def _method_frame(channel, method_sig, argsig="", args=()):
    payload = struct.pack(">HH", *method_sig) + (dumps(argsig, args) if argsig else b"")
    return struct.pack(">BHI", FRAME_METHOD, channel, len(payload)) + payload + FRAME_END


def _read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError()
        buf += chunk
    return buf


def _read_frame(sock):
    frame_type, channel, size = struct.unpack(">BHI", _read_exact(sock, 7))
    payload = _read_exact(sock, size)
    _read_exact(sock, 1)
    return frame_type, channel, payload


def write_self_signed_certificate(directory):
    """Write a certificate and key for localhost to ``directory``, return their paths."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=1))
        .sign(key, hashes.SHA256())
    )
    cert_path = str(directory / "broker.crt")
    key_path = str(directory / "broker.key")
    with open(cert_path, "wb") as f:
        f.write(certificate.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
    return cert_path, key_path


class FakeAmqpBroker:
    """Accept AMQP connections on localhost, losing the first ``lost_connections`` of them.

    A lost connection goes quiet once its consumer is set up: the broker neither reads
    nor writes on it again, yet keeps the socket open. That is a half-open connection,
    as left by a network outage or a broker host that vanished: the client's writes
    still succeed, and only missing heartbeats show that the broker is gone. Other
    connections answer heartbeats.
    """

    def __init__(self, lost_connections=0, ssl_context=None):
        self.lost_connections = lost_connections
        self.ssl_context = ssl_context
        self.consuming = []  # one threading.Event per connection, set once it consumes
        self.connections_closed = []  # indexes of connections the client closed with Connection.Close
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._server = socket.socket()
        self._server.bind(("127.0.0.1", 0))
        self._server.listen()
        port = self._server.getsockname()[1]
        self.url = f"pyamqp://guest:guest@127.0.0.1:{port}//"
        threading.Thread(target=self._accept, daemon=True).start()

    def wait_for_consumers(self, count, timeout):
        """Wait for ``count`` connections to have consumed, return whether they did."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                if len(self.consuming) >= count and self.consuming[count - 1].is_set():
                    return True
            time.sleep(0.05)
        return False

    def stop(self):
        self._stopped.set()
        self._server.close()

    def _accept(self):
        while True:
            try:
                sock, _ = self._server.accept()
            except OSError:
                return
            with self._lock:
                index = len(self.consuming)
                self.consuming.append(threading.Event())
            threading.Thread(target=self._serve, args=(sock, index), daemon=True).start()

    def _serve(self, sock, index):
        lost = index < self.lost_connections
        try:
            if self.ssl_context:
                sock = self.ssl_context.wrap_socket(sock, server_side=True)
            _read_exact(sock, 8)  # protocol header
            sock.sendall(_method_frame(0, spec.Connection.Start, "ooFSS", (0, 9, {}, "AMQPLAIN PLAIN", "en_US")))
            while not self._stopped.is_set():
                frame_type, channel, payload = _read_frame(sock)
                if frame_type == FRAME_HEARTBEAT:
                    sock.sendall(HEARTBEAT_FRAME)
                    continue
                method_sig = struct.unpack(">HH", payload[:4])
                if method_sig == spec.Connection.Close:
                    self.connections_closed.append(index)
                reply = self._reply(channel, method_sig, payload[4:])
                if reply:
                    sock.sendall(reply)
                if method_sig == spec.Basic.Consume:
                    self.consuming[index].set()
                    if lost:
                        self._stopped.wait()
                        return
        except (EOFError, OSError, ssl.SSLError):
            pass
        finally:
            sock.close()

    @staticmethod
    def _reply(channel, method_sig, args):
        if method_sig == spec.Connection.StartOk:
            # A heartbeat of 0 leaves the choice to the client.
            return _method_frame(0, spec.Connection.Tune, "BlB", (0, 131072, 0))
        if method_sig == spec.Connection.Open:
            return _method_frame(0, spec.Connection.OpenOk, "s", ("",))
        if method_sig == spec.Connection.Close:
            return _method_frame(0, spec.Connection.CloseOk)
        if method_sig == spec.Channel.Open:
            return _method_frame(channel, spec.Channel.OpenOk, "S", ("",))
        if method_sig == spec.Channel.Close:
            return _method_frame(channel, spec.Channel.CloseOk)
        if method_sig == spec.Exchange.Declare:
            return _method_frame(channel, spec.Exchange.DeclareOk)
        if method_sig == spec.Queue.Declare:
            (_, queue), _ = loads("Bs", args, 0)
            return _method_frame(channel, spec.Queue.DeclareOk, "sll", (queue, 0, 0))
        if method_sig == spec.Queue.Bind:
            return _method_frame(channel, spec.Queue.BindOk)
        if method_sig == spec.Basic.Qos:
            return _method_frame(channel, spec.Basic.QosOk)
        if method_sig == spec.Basic.Consume:
            (_, _, consumer_tag), _ = loads("Bss", args, 0)
            return _method_frame(channel, spec.Basic.ConsumeOk, "s", (consumer_tag or "ctag",))
        if method_sig == spec.Basic.Cancel:
            (consumer_tag,), _ = loads("s", args, 0)
            return _method_frame(channel, spec.Basic.CancelOk, "s", (consumer_tag,))
        return None
