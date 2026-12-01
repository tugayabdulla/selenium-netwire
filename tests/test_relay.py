"""The relay: SOCKS proxies with a login, custom proxy auth, switching proxies."""

import socket
import struct
import threading

import pytest

from conftest import chrome_options, wait_title
from netwire._relay import _recv_exact, _splice


class _Server:
    def __init__(self) -> None:
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.seen: list[str] = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                client, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._safe_handle, args=(client,), daemon=True).start()

    def _safe_handle(self, client):
        try:
            self.handle(client)
        except Exception:
            client.close()

    def close(self):
        self.sock.close()


class SocksWithLogin(_Server):
    """SOCKS5 that only accepts user 'suser' with password 'spass'."""

    def handle(self, client):
        _, count = _recv_exact(client, 2)
        if 2 not in _recv_exact(client, count):
            client.sendall(b"\x05\xff")
            return client.close()
        client.sendall(b"\x05\x02")
        _recv_exact(client, 1)
        user = _recv_exact(client, _recv_exact(client, 1)[0])
        password = _recv_exact(client, _recv_exact(client, 1)[0])
        if (user, password) != (b"suser", b"spass"):
            client.sendall(b"\x01\x01")
            return client.close()
        client.sendall(b"\x01\x00")
        _recv_exact(client, 3)
        kind = _recv_exact(client, 1)[0]
        if kind == 1:
            host = socket.inet_ntoa(_recv_exact(client, 4))
        else:
            host = _recv_exact(client, _recv_exact(client, 1)[0]).decode()
        port = struct.unpack(">H", _recv_exact(client, 2))[0]
        self.seen.append(f"{host}:{port}")
        remote = socket.create_connection((host, port))
        client.sendall(b"\x05\x00\x00\x01" + b"\x00" * 6)
        _marking_splice(client, remote)


def _marking_splice(client, remote):
    """Relay both ways, stamping each plain-http response with X-Via: socks so
    a test can tell which route a response took, even over a reused connection."""
    import select

    try:
        while True:
            readable, _, _ = select.select([client, remote], [], [], 5)
            if not readable:
                continue
            for src in readable:
                data = src.recv(65536)
                if not data:
                    return
                if src is remote:
                    data = data.replace(b"HTTP/1.0 200 OK\r\n", b"HTTP/1.0 200 OK\r\nX-Via: socks\r\n")
                    data = data.replace(b"HTTP/1.1 200 OK\r\n", b"HTTP/1.1 200 OK\r\nX-Via: socks\r\n")
                (remote if src is client else client).sendall(data)
    except OSError:
        return
    finally:
        client.close()
        remote.close()


class ConnectWithBearer(_Server):
    """An HTTP proxy that only allows CONNECT with 'Proxy-Authorization: Bearer tok'."""

    def handle(self, client):
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk:
                return client.close()
            head += chunk
        lines = head.decode().split("\r\n")
        target = lines[0].split()[1]
        if "Proxy-Authorization: Bearer tok" not in lines:
            client.sendall(b"HTTP/1.1 407 Proxy Authentication Required\r\nContent-Length: 0\r\n\r\n")
            return client.close()
        self.seen.append(target)
        host, port = target.rsplit(":", 1)
        remote = socket.create_connection((host, int(port)))
        client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
        _splice(client, remote, threading.Event())


@pytest.fixture
def socks_proxy():
    server = SocksWithLogin()
    yield server
    server.close()


@pytest.fixture
def bearer_proxy():
    server = ConnectWithBearer()
    yield server
    server.close()


def _driver(netwire_options=None, seleniumwire_options=None):
    from netwire import webdriver

    options = chrome_options()
    options.add_argument("--proxy-bypass-list=<-loopback>")  # let Chrome proxy 127.0.0.1
    return webdriver.Chrome(
        options=options, seleniumwire_options=seleniumwire_options, netwire_options=netwire_options
    )


def test_socks5_proxy_with_login(server, socks_proxy):
    driver = _driver(seleniumwire_options={"proxy": {"https": f"socks5://suser:spass@127.0.0.1:{socks_proxy.port}"}})
    try:
        driver.get(server + "/")
        assert wait_title(driver, "data") == "data 42"
        assert server.removeprefix("http://") in socks_proxy.seen
        # Capture still works through the relay.
        assert driver.wait_for_request("/api/data").response.status_code == 200
    finally:
        driver.quit()


def test_custom_proxy_authorization(server, bearer_proxy):
    driver = _driver(
        seleniumwire_options={
            "proxy": {"https": f"http://127.0.0.1:{bearer_proxy.port}", "custom_authorization": "Bearer tok"}
        }
    )
    try:
        driver.get(server + "/")
        assert wait_title(driver, "data") == "data 42"
        assert server.removeprefix("http://") in bearer_proxy.seen
    finally:
        driver.quit()


def test_switch_proxy_at_run_time(server, socks_proxy, bearer_proxy):
    driver = _driver(netwire_options={"relay": True})
    try:
        driver.get(server + "/")
        wait_title(driver, "data")
        assert socks_proxy.seen == [] and bearer_proxy.seen == []

        driver.proxy = {"https": f"socks5://suser:spass@127.0.0.1:{socks_proxy.port}"}
        driver.get(server + "/?through=socks")
        wait_title(driver, "data")
        assert socks_proxy.seen

        driver.proxy = {"https": f"http://127.0.0.1:{bearer_proxy.port}", "custom_authorization": "Bearer tok"}
        driver.get(server + "/?through=bearer")
        wait_title(driver, "data")
        assert bearer_proxy.seen

        seen_before = (len(socks_proxy.seen), len(bearer_proxy.seen))
        del driver.proxy
        driver.get(server + "/?through=direct")
        wait_title(driver, "data")
        assert (len(socks_proxy.seen), len(bearer_proxy.seen)) == seen_before
    finally:
        driver.quit()


def test_switching_without_relay_explains_how(driver):
    with pytest.raises(RuntimeError, match="relay"):
        driver.proxy = {"https": "http://127.0.0.1:1"}


def test_switching_applies_to_the_very_next_request(server, socks_proxy):
    """After a switch, the next request to the same site, sent straight away,
    takes the new route. (The relay also closes connections made through the
    old upstream when switching, in case the browser would reuse one.)"""
    driver = _driver(netwire_options={"relay": True})
    try:
        driver.proxy = {"https": f"socks5://suser:spass@127.0.0.1:{socks_proxy.port}"}
        driver.get(server + "/")
        wait_title(driver, "data")
        assert driver.wait_for_request(r"/api/data").response.headers["X-Via"] == "socks"
        del driver.proxy
        # Same origin, straight away: a reused connection would still go via SOCKS.
        driver.execute_script("return fetch('/api/data?after-switch').then(r => r.text())")
        assert driver.wait_for_request("after-switch").response.headers["X-Via"] is None
    finally:
        driver.quit()
