"""A local relay between the browser and an upstream proxy.

Chrome can log in to HTTP proxies (netwire answers its Basic auth challenge)
but not to SOCKS proxies, cannot send a custom Proxy-Authorization header, and
cannot change its proxy once started. For those cases the browser is pointed at
this relay as a plain, login-free SOCKS5 proxy on 127.0.0.1, and the relay opens
each connection through the real upstream proxy:

* SOCKS5 upstream: SOCKS5 with username/password (RFC 1929);
* HTTP/HTTPS upstream: a CONNECT tunnel with the Proxy-Authorization header;
* no upstream: a direct connection.

It only moves bytes. It does not parse HTTP, decrypt TLS or need certificates.
"""

from __future__ import annotations

import base64
import ipaddress
import logging
import select
import socket
import ssl
import struct
import threading
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

log = logging.getLogger("netwire")


class RelayError(Exception):
    pass


@dataclass(frozen=True)
class Upstream:
    scheme: str  # "http", "https", "socks5" or "socks5h"
    host: str
    port: int
    username: str | None = None
    password: str | None = None
    authorization: str | None = None  # full Proxy-Authorization value for HTTP proxies

    @classmethod
    def from_url(cls, url: str, custom_authorization: str | None = None) -> "Upstream":
        parts = urlsplit(url)
        scheme = (parts.scheme or "http").lower()
        if scheme not in ("http", "https", "socks5", "socks5h"):
            raise ValueError(f"netwire: unsupported proxy scheme {scheme!r}")
        default_port = {"http": 80, "https": 443}.get(scheme, 1080)
        return cls(
            scheme=scheme,
            host=parts.hostname or "",
            port=parts.port or default_port,
            username=unquote(parts.username) if parts.username else None,
            password=unquote(parts.password or "") if parts.username else None,
            authorization=custom_authorization,
        )


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise RelayError("connection closed during handshake")
        data += chunk
    return data


def _socks_address(host: str) -> bytes:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        encoded = host.encode("idna")
        return b"\x03" + bytes([len(encoded)]) + encoded
    return (b"\x01" if ip.version == 4 else b"\x04") + ip.packed


def _read_socks_reply_address(sock: socket.socket) -> None:
    kind = _recv_exact(sock, 1)[0]
    if kind == 1:
        _recv_exact(sock, 4 + 2)
    elif kind == 4:
        _recv_exact(sock, 16 + 2)
    elif kind == 3:
        _recv_exact(sock, _recv_exact(sock, 1)[0] + 2)
    else:
        raise RelayError("bad SOCKS reply")


def open_via(upstream: Upstream | None, host: str, port: int, timeout: float = 30) -> socket.socket:
    """Open a TCP connection to host:port, through ``upstream`` if given."""
    if upstream is None:
        return socket.create_connection((host, port), timeout=timeout)
    sock = socket.create_connection((upstream.host, upstream.port), timeout=timeout)
    try:
        if upstream.scheme.startswith("socks5"):
            methods = b"\x00\x02" if upstream.username is not None else b"\x00"
            sock.sendall(b"\x05" + bytes([len(methods)]) + methods)
            version, method = _recv_exact(sock, 2)
            if version != 5 or method == 0xFF:
                raise RelayError("SOCKS proxy refused every login method")
            if method == 2:
                user = (upstream.username or "").encode()
                password = (upstream.password or "").encode()
                sock.sendall(b"\x01" + bytes([len(user)]) + user + bytes([len(password)]) + password)
                if _recv_exact(sock, 2)[1] != 0:
                    raise RelayError("SOCKS proxy rejected the username or password")
            sock.sendall(b"\x05\x01\x00" + _socks_address(host) + struct.pack(">H", port))
            reply = _recv_exact(sock, 3)
            if reply[1] != 0:
                raise RelayError(f"SOCKS proxy could not connect to {host}:{port} (code {reply[1]})")
            _read_socks_reply_address(sock)
        else:
            if upstream.scheme == "https":
                context = ssl.create_default_context()
                sock = context.wrap_socket(sock, server_hostname=upstream.host)
            target = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            lines = [f"CONNECT {target} HTTP/1.1", f"Host: {target}"]
            if upstream.authorization:
                lines.append(f"Proxy-Authorization: {upstream.authorization}")
            elif upstream.username is not None:
                token = base64.b64encode(f"{upstream.username}:{upstream.password}".encode()).decode()
                lines.append(f"Proxy-Authorization: Basic {token}")
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(4096)
                if not chunk:
                    raise RelayError("proxy closed the connection during CONNECT")
                head += chunk
                if len(head) > 65536:
                    raise RelayError("proxy sent an oversized CONNECT reply")
            status_line = head.split(b"\r\n", 1)[0].decode("latin-1")
            parts = status_line.split()
            if len(parts) < 2 or parts[1] != "200":
                raise RelayError(f"proxy refused CONNECT {target}: {status_line}")
            # Nothing should follow the reply before the client speaks; drop it if so.
        sock.settimeout(None)
        return sock
    except Exception:
        sock.close()
        raise


def _splice(a: socket.socket, b: socket.socket, stop: threading.Event) -> None:
    sockets = [a, b]
    try:
        while not stop.is_set():
            readable, _, errored = select.select(sockets, [], sockets, 1.0)
            if errored:
                return
            for src in readable:
                data = src.recv(65536)
                if not data:
                    return
                (b if src is a else a).sendall(data)
    except OSError:
        return
    finally:
        for s in sockets:
            try:
                s.close()
            except OSError:
                pass


class Relay:
    """A SOCKS5 server on 127.0.0.1 (no login) that forwards through ``upstream``."""

    def __init__(self, upstream: Upstream | None) -> None:
        self.upstream = upstream
        self._server = socket.create_server(("127.0.0.1", 0))
        self.port = self._server.getsockname()[1]
        self._stop = threading.Event()
        self._generation = threading.Event()  # set to drop connections made through an old upstream
        self._lock = threading.Lock()
        self._open: set[socket.socket] = set()  # sockets of connections through the current upstream
        threading.Thread(target=self._accept, name="netwire-relay", daemon=True).start()

    @property
    def address(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    def set_upstream(self, upstream: Upstream | None) -> None:
        """Send new connections through ``upstream`` and drop the open ones,
        so the browser reconnects through it."""
        with self._lock:
            self.upstream = upstream
            old, self._generation = self._generation, threading.Event()
            sockets, self._open = self._open, set()
        old.set()
        # Close them now: the browser would otherwise reuse a kept-alive
        # connection, still going through the old upstream, for the next page.
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        self._stop.set()
        self.set_upstream(None)
        try:
            self._server.close()
        except OSError:
            pass

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        try:
            client.settimeout(30)
            version, count = _recv_exact(client, 2)
            if version != 5:
                raise RelayError("not a SOCKS5 client")
            _recv_exact(client, count)
            client.sendall(b"\x05\x00")
            version, command, _ = _recv_exact(client, 3)
            kind = _recv_exact(client, 1)[0]
            if kind == 1:
                host = socket.inet_ntoa(_recv_exact(client, 4))
            elif kind == 4:
                host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
            elif kind == 3:
                host = _recv_exact(client, _recv_exact(client, 1)[0]).decode("idna")
            else:
                raise RelayError("bad address type")
            port = struct.unpack(">H", _recv_exact(client, 2))[0]
            if command != 1:
                client.sendall(b"\x05\x07\x00\x01" + b"\x00" * 6)  # only CONNECT
                raise RelayError("only CONNECT is supported")
            with self._lock:
                upstream, generation = self.upstream, self._generation
            try:
                remote = open_via(upstream, host, port)
            except Exception as exc:
                log.warning("netwire relay: %s:%s failed: %s", host, port, exc)
                client.sendall(b"\x05\x05\x00\x01" + b"\x00" * 6)
                raise
            client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)
            client.settimeout(None)
        except Exception:
            try:
                client.close()
            except OSError:
                pass
            return
        with self._lock:
            if generation is not self._generation:  # switched while connecting
                for sock in (client, remote):
                    sock.close()
                return
            self._open.update((client, remote))
        try:
            _splice(client, remote, _AnyEvent(self._stop, generation))
        finally:
            with self._lock:
                self._open.discard(client)
                self._open.discard(remote)


class _AnyEvent:
    """Set when any of the given events is set."""

    def __init__(self, *events: threading.Event) -> None:
        self._events = events

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)
