"""Small upstream proxies for tests. Each records the targets it connected to."""

from __future__ import annotations

import base64
import socket
import struct
import threading

from netwire._relay import _recv_exact, _splice


class _Server:
    def __init__(self) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.seen: list[str] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._safe, args=(client,), daemon=True).start()

    def _safe(self, client: socket.socket) -> None:
        try:
            self.handle(client)
        except Exception:
            client.close()

    def close(self) -> None:
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class HttpProxy(_Server):
    """An HTTP proxy: CONNECT tunnels and plain absolute-URL requests.

    ``authorization`` is the exact Proxy-Authorization value it wants, if any.
    """

    def __init__(self, auth: str | None = None, authorization: str | None = None) -> None:
        if auth is not None:
            authorization = "Basic " + base64.b64encode(auth.encode()).decode()
        self.authorization = authorization
        super().__init__()

    def __str__(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def handle(self, client: socket.socket) -> None:
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk:
                return client.close()
            head += chunk
        header_block, rest = head.split(b"\r\n\r\n", 1)
        lines = header_block.decode("latin-1").split("\r\n")
        method, target, _ = lines[0].split(" ", 2)
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            headers[name.strip().lower()] = value.strip()
        if self.authorization and headers.get("proxy-authorization") != self.authorization:
            client.sendall(
                b"HTTP/1.1 407 Proxy Authentication Required\r\n"
                b'Proxy-Authenticate: Basic realm="test"\r\nContent-Length: 0\r\n\r\n'
            )
            return client.close()
        if method == "CONNECT":
            host, port = target.rsplit(":", 1)
            self.seen.append(target)
            remote = socket.create_connection((host, int(port)))
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            if rest:
                remote.sendall(rest)
            return _splice(client, remote, threading.Event())
        # A plain request with an absolute URL: forward it as origin-form.
        from urllib.parse import urlsplit

        url = urlsplit(target)
        self.seen.append(f"{url.hostname}:{url.port or 80}")
        remote = socket.create_connection((url.hostname, url.port or 80))
        path = url.path + (f"?{url.query}" if url.query else "")
        kept = [l for l in lines[1:] if not l.lower().startswith(("proxy-authorization", "proxy-connection"))]
        remote.sendall(("\r\n".join([f"{method} {path or '/'} HTTP/1.1", *kept, "Connection: close"]) + "\r\n\r\n").encode("latin-1") + rest)
        _splice(client, remote, threading.Event())


class SocksProxy(_Server):
    """SOCKS5, optionally wanting a username and password."""

    def __init__(self, auth: tuple[str, str] | None = None) -> None:
        self.auth = auth
        super().__init__()

    def __str__(self) -> str:
        return f"socks5://127.0.0.1:{self.port}"

    def handle(self, client: socket.socket) -> None:
        _, count = _recv_exact(client, 2)
        methods = _recv_exact(client, count)
        wanted = 2 if self.auth else 0
        if wanted not in methods:
            client.sendall(b"\x05\xff")
            return client.close()
        client.sendall(bytes([5, wanted]))
        if self.auth:
            _recv_exact(client, 1)
            user = _recv_exact(client, _recv_exact(client, 1)[0]).decode()
            password = _recv_exact(client, _recv_exact(client, 1)[0]).decode()
            if (user, password) != self.auth:
                client.sendall(b"\x01\x01")
                return client.close()
            client.sendall(b"\x01\x00")
        _recv_exact(client, 3)
        kind = _recv_exact(client, 1)[0]
        if kind == 1:
            host = socket.inet_ntoa(_recv_exact(client, 4))
        elif kind == 4:
            host = socket.inet_ntop(socket.AF_INET6, _recv_exact(client, 16))
        else:
            host = _recv_exact(client, _recv_exact(client, 1)[0]).decode()
        port = struct.unpack(">H", _recv_exact(client, 2))[0]
        self.seen.append(f"{host}:{port}")
        remote = socket.create_connection((host, port))
        client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)
        _splice(client, remote, threading.Event())
