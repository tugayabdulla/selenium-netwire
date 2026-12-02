import base64
import gzip
import http.server
import json
import os
import socket
import threading
import urllib.request

import pytest

PAGES = {
    "/": b"""<!doctype html><title>home</title>
<script>
fetch('/api/data?x=1&y=2').then(r => r.json()).then(d => document.title = 'data ' + d.value);
</script>""",
    "/post": b"""<!doctype html><title>post</title>
<script>
fetch('/api/echo', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({a: 1})})
  .then(r => r.text()).then(t => document.title = 'posted ' + t);
</script>""",
    "/headers": b"""<!doctype html><title>headers</title>
<script>
fetch('/api/headers').then(r => r.json()).then(h => { window.seen = h; document.title = 'headers done'; });
</script>""",
    "/mock": b"""<!doctype html><title>mock</title>
<script>
fetch('/api/real').then(r => r.status + ':' + r.headers.get('x-mock') + ':' + '').then(s => fetch('/api/real').then(r => r.text()).then(t => document.title = s + t));
</script>""",
    "/rewrite": b"""<!doctype html><title>rewrite</title>
<script>
fetch('/api/before').then(r => r.text()).then(t => document.title = 'fetched ' + t);
</script>""",
    "/image": b"""<!doctype html><title>image</title><img src="/pic.png" onerror="document.title='blocked'" onload="document.title='loaded'">""",
    "/frame": b"""<!doctype html><title>frame</title><iframe src="/api/framed"></iframe>""",
    "/popup": b"""<!doctype html><title>popup</title><a id="open" href="/api/popup-target" target="_blank">open</a>""",
    "/ws": b"""<!doctype html><title>ws</title>""",
    "/status": b"""<!doctype html><title>start</title>
<script>
fetch('/api/data').then(r => document.title = 'status ' + r.status + ' ' + r.headers.get('x-seen'));
</script>""",
}

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+ip1sAAAAASUVORK5CYII="
)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    received = []

    def log_message(self, *a):
        pass

    def _send(self, body, ctype="text/html", status=200, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        for k, v in extra:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        Handler.received.append((self.command, self.path, dict(self.headers)))
        path = self.path.split("?")[0]
        if path in PAGES:
            self._send(PAGES[path])
        elif path == "/api/data":
            self._send(json.dumps({"value": 42}).encode(), "application/json")
        elif path == "/api/headers":
            self._send(json.dumps({k.lower(): v for k, v in self.headers.items()}).encode(), "application/json")
        elif path == "/api/gzip":
            self._send(gzip.compress(b"compressed hello"), "text/plain", extra=[("Content-Encoding", "gzip")])
        elif path == "/pic.png":
            self._send(PNG, "image/png")
        elif path == "/api/redirect":
            self._send(b"", status=302, extra=[("Location", "/api/data")])
        else:
            self._send(b"real " + path.encode(), "text/plain")

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)
        Handler.received.append((self.command, self.path, dict(self.headers), body))
        self._send(body, "text/plain")


@pytest.fixture(scope="session")
def server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    """A forward proxy for plain http that wants Basic user:pass."""

    seen = []

    def log_message(self, *a):
        pass

    def _authorized(self):
        want = "Basic " + base64.b64encode(b"user:p@ss").decode()
        if self.headers.get("Proxy-Authorization") == want:
            return True
        self.send_response(407)
        self.send_header("Proxy-Authenticate", 'Basic realm="test"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def do_CONNECT(self):
        """A tunnel, as netwire's relay asks for (Firefox sends proxy logins
        through it)."""
        import select

        if not self._authorized():
            return
        ProxyHandler.seen.append("CONNECT " + self.path)
        host, port = self.path.rsplit(":", 1)
        upstream = socket.create_connection((host, int(port)))
        self.send_response(200, "Connection established")
        self.end_headers()
        sockets = [self.connection, upstream]
        try:
            while True:
                ready, _, _ = select.select(sockets, [], [], 30)
                if not ready:
                    break
                for sock in ready:
                    data = sock.recv(65536)
                    if not data:
                        return
                    (upstream if sock is self.connection else self.connection).sendall(data)
        finally:
            upstream.close()
            self.close_connection = True

    def do_GET(self):
        if not self._authorized():
            return
        ProxyHandler.seen.append(self.path)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("proxy-authorization", "proxy-connection", "host")}
        with urllib.request.urlopen(urllib.request.Request(self.path, headers=headers)) as upstream:
            body = upstream.read()
            self.send_response(upstream.status)
            self.send_header("Content-Type", upstream.headers.get("Content-Type", "text/plain"))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


@pytest.fixture(scope="session")
def ws_server():
    from websockets.sync.server import serve

    def echo(connection):
        for message in connection:
            connection.send(message if isinstance(message, bytes) else "echo " + message)

    srv = serve(echo, "127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"ws://127.0.0.1:{srv.socket.getsockname()[1]}"
    srv.shutdown()


@pytest.fixture(scope="session")
def auth_proxy():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_port
    srv.shutdown()


def chrome_options():
    from selenium.webdriver import ChromeOptions

    options = ChromeOptions()
    options.add_argument("--headless=new")
    if os.environ.get("CHROME_BINARY"):
        options.binary_location = os.environ["CHROME_BINARY"]
    if os.environ.get("NETWIRE_NO_SANDBOX"):
        options.add_argument("--no-sandbox")
    return options


BROWSER = os.environ.get("NETWIRE_BROWSER", "chrome").lower()


def firefox_options():
    from selenium.webdriver import FirefoxOptions

    options = FirefoxOptions()
    options.add_argument("-headless")
    if os.environ.get("FIREFOX_BINARY"):
        options.binary_location = os.environ["FIREFOX_BINARY"]
    return options


def browser_options():
    return firefox_options() if BROWSER == "firefox" else chrome_options()


def make_driver(options=None, proxy_localhost=False, **kwargs):
    """A netwire driver for the browser under test (NETWIRE_BROWSER).

    ``proxy_localhost``: send 127.0.0.1 through the configured proxy too, which
    both browsers skip by default.
    """
    from netwire import webdriver

    options = options or browser_options()
    if BROWSER == "firefox":
        if proxy_localhost:
            options.set_preference("network.proxy.allow_hijacking_localhost", True)
        return webdriver.Firefox(options=options, **kwargs)
    if proxy_localhost:
        options.add_argument("--proxy-bypass-list=<-loopback>")
    return webdriver.Chrome(options=options, **kwargs)


def pytest_collection_modifyitems(config, items):
    for item in items:
        marker = item.get_closest_marker("chrome_only")
        if marker and BROWSER != "chrome":
            item.add_marker(pytest.mark.skip(reason=marker.args[0] if marker.args else "Chrome only"))


def pytest_configure(config):
    config.addinivalue_line("markers", "chrome_only(reason): needs the DevTools protocol")


@pytest.fixture
def driver():
    d = make_driver()
    yield d
    d.quit()


def wait_title(driver, prefix, timeout=10):
    import time

    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if driver.title.startswith(prefix):
            return driver.title
        time.sleep(0.05)
    raise AssertionError(f"title never started with {prefix!r}; it is {driver.title!r}")


def _threaded_httpbin(secure: bool):
    """pytest-httpbin's server answers one connection at a time, so a browser's
    kept-alive connections stall the next request until they time out."""
    from socketserver import ThreadingMixIn
    from wsgiref.simple_server import WSGIServer

    import httpbin as httpbin_app
    from pytest_httpbin import serve

    base = serve.SecureWSGIServer if secure else WSGIServer

    class ThreadedServer(ThreadingMixIn, base):
        daemon_threads = True

    server = serve.Server(application=httpbin_app.app, server_class=ThreadedServer)
    if secure:
        server.protocol = "https"
    server.start()
    return server


@pytest.fixture(scope="session")
def threaded_httpbin_secure():
    server = _threaded_httpbin(secure=True)
    yield server.url
    server.stop()


@pytest.fixture(scope="session")
def threaded_httpbin_plain():
    server = _threaded_httpbin(secure=False)
    yield server.url
    server.stop()
