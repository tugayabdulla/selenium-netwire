"""selenium-wire's end-to-end tests, run against netwire.

Adapted from https://github.com/wkeeling/selenium-wire/blob/master/tests/end2end/test_end2end.py
(Copyright (c) Will Keeling, MIT License). Test names are kept so each one can
be compared with the original.

Differences, and why:

* selenium-wire's test proxies were mitmproxy instances that wrote "This passed
  through a http proxy" into every page, which needs decrypting HTTPS. A real
  proxy cannot do that, so these tests check the proxy's own connection log.
* Switching the proxy on a running driver needs netwire's relay
  (``netwire_options={"relay": True}``); Chrome cannot change its proxy after
  it starts, and selenium-wire could only because all traffic went through it.
* The tests that only made sense for selenium-wire's own proxy server
  (``auto_config``, ``addr``/``port``, "address in use", socket timeouts in its
  TLS handshake) have no netwire equivalent and are left out.
* Chrome also asks for /favicon.ico; tests that count requests ignore it.
* Chrome drops a Referer header that is not a URL, so the duplicate-header
  test uses URLs.
* Chrome sends its own background requests (component updates) through a
  configured proxy, so bypass tests check that httpbin never went through it.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from selenium.common.exceptions import TimeoutException
from selenium.webdriver.common.by import By

from conftest import BROWSER, browser_options, make_driver
from netwire import webdriver
from proxies import HttpProxy, SocksProxy


def _pages(driver):
    return [r for r in driver.requests if not r.url.endswith("/favicon.ico")]


def create_driver(sw_options=None, netwire_options=None, options=None):
    options = options or browser_options()
    options.accept_insecure_certs = True  # httpbin's test certificate
    proxy = (sw_options or {}).get("proxy") or os.environ.get("HTTPS_PROXY")
    # Browsers never proxy 127.0.0.1 unless told to.
    proxy_localhost = bool(proxy) and not (sw_options or {}).get("proxy", {}).get("no_proxy")
    return make_driver(options, proxy_localhost, seleniumwire_options=sw_options, netwire_options=netwire_options)


@pytest.fixture
def httpbin(threaded_httpbin_secure):
    return threaded_httpbin_secure


@pytest.fixture
def plain_httpbin(threaded_httpbin_plain):
    """A second httpbin, over plain http."""
    return threaded_httpbin_plain


@pytest.fixture
def driver():
    d = create_driver()
    yield d
    d.quit()


@pytest.fixture
def httpproxy():
    with HttpProxy() as proxy:
        yield proxy


@pytest.fixture
def socksproxy():
    with SocksProxy() as proxy:
        yield proxy


def host_of(url):
    return url.split("://", 1)[1].rstrip("/")


def test_capture_requests(driver, httpbin):
    driver.get(f"{httpbin}/html")
    driver.wait_for_request("/html")

    assert driver.requests
    assert all(r.response is not None for r in _pages(driver))
    del driver.requests
    assert not driver.requests


def test_last_request(driver, httpbin):
    driver.get(f"{httpbin}/html")
    driver.get(f"{httpbin}/anything")
    driver.wait_for_request("/anything")

    assert _pages(driver)[-1].url == f"{httpbin}/anything"


def test_wait_for_request(driver, httpbin):
    driver.get(f"{httpbin}/html")
    driver.get(f"{httpbin}/anything/hello/world")
    driver.get(f"{httpbin}/anything/foo/bar/baz?spam=eggs")

    request = driver.wait_for_request(r"\/hello\/")

    assert request.url == f"{httpbin}/anything/hello/world"


def test_wait_for_request_timeout(driver, httpbin):
    driver.get(f"{httpbin}/html")

    with pytest.raises(TimeoutException):
        driver.wait_for_request(r"\/hello\/", timeout=2)


def test_scopes(driver, httpbin):
    driver.scopes = [".*/anything/.*"]

    driver.get(f"{httpbin}/anything/hello/world")
    driver.get(f"{httpbin}/html")

    assert len(driver.requests) == 1
    assert driver.requests[0].url == f"{httpbin}/anything/hello/world"


def test_add_request_header(driver, httpbin):
    def interceptor(req):
        req.headers["X-New-Header"] = "test"

    driver.request_interceptor = interceptor
    driver.get(f"{httpbin}/headers")

    data = json.loads(driver.wait_for_request("/headers").response.body.decode("utf-8"))

    assert data["headers"]["X-New-Header"] == "test"


def test_replace_request_header(driver, httpbin):
    def interceptor(req):
        del req.headers["User-Agent"]
        req.headers["User-Agent"] = "test_user_agent"

    driver.request_interceptor = interceptor
    driver.get(f"{httpbin}/headers")

    data = json.loads(driver.wait_for_request("/headers").response.body.decode("utf-8"))

    assert data["headers"]["User-Agent"] == "test_user_agent"


def test_add_duplicate_request_header(driver, httpbin):
    def interceptor(req):
        # Chrome drops a Referer that is not a URL, so these are URLs.
        del req.headers["Referer"]
        req.headers["Referer"] = "https://some.example/"
        # Adding a header that already exists adds a duplicate.
        req.headers["Referer"] = "https://another.example/"

    driver.request_interceptor = interceptor
    driver.get(f"{httpbin}/headers")

    data = json.loads(driver.wait_for_request("/headers").response.body.decode("utf-8"))

    assert data["headers"]["Referer"] == "https://some.example/,https://another.example/"


@pytest.mark.chrome_only("a download makes Firefox's driver.get() wait until it times out, with or without netwire")
def test_add_response_header(driver, httpbin):
    def interceptor(req, res):
        # Makes the browser download the page instead of rendering it.
        res.headers["Content-Disposition"] = "attachment"

    driver.response_interceptor = interceptor
    driver.get(f"{httpbin}/html")

    assert "Herman Melville" not in driver.page_source


@pytest.mark.chrome_only("Firefox cannot read a response body in a response interceptor")
def test_interceptor_does_not_modify_body(driver, httpbin):
    size = 0

    def interceptor(req, res):
        nonlocal size
        if req.url.endswith("/html"):
            size = len(res.body)

    driver.response_interceptor = interceptor
    driver.get(f"{httpbin}/html")

    assert size and len(driver.wait_for_request("/html").response.body) == size


def test_add_request_parameter(driver, httpbin):
    def interceptor(req):
        params = req.params
        params["foo"] = "bar"
        req.params = params

    driver.request_interceptor = interceptor
    driver.get(f"{httpbin}/get?spam=eggs")

    data = json.loads(driver.wait_for_request("/get").response.body.decode("utf-8"))

    assert data["args"] == {"foo": "bar", "spam": "eggs"}


def test_update_json_post_request(httpbin, tmp_path):
    form = tmp_path / "jsonform.html"
    form.write_text(
        f"""<html><body><button id="submit" onclick="sendJson()">Submit</button></body>
<script>
function sendJson() {{
    let xhr = new XMLHttpRequest();
    xhr.open("POST", "{httpbin}/post", true);
    xhr.setRequestHeader("Content-Type", "application/json");
    xhr.send(JSON.stringify({{"hello": "world", "spam": "eggs"}}));
}}
</script></html>"""
    )
    options = browser_options()
    if BROWSER == "chrome":
        # The form is a file:// page posting to httpbin; CORS would block it.
        options.add_argument("--disable-web-security")
        options.add_argument(f"--user-data-dir={tmp_path / 'profile'}")

    def interceptor(req):
        if req.method == "POST" and req.headers["Content-Type"] == "application/json":
            data = json.loads(req.body.decode("utf-8"))
            data["foo"] = "bar"
            req.body = json.dumps(data).encode("utf-8")
            del req.headers["Content-Length"]
            req.headers["Content-Length"] = str(len(req.body))

    driver = create_driver(options=options)
    try:
        driver.request_interceptor = interceptor
        driver.get(form.as_uri())
        driver.find_element(By.ID, "submit").click()
        request = driver.wait_for_request("/post")

        resp_body = json.loads(request.response.body.decode("utf-8"))

        assert resp_body["json"] == {"hello": "world", "spam": "eggs", "foo": "bar"}
    finally:
        driver.quit()


def test_block_a_request(driver, httpbin):
    def interceptor(req):
        req.abort()

    driver.request_interceptor = interceptor
    driver.get(f"{httpbin}/image/png")

    assert driver.wait_for_request("/image/png").response.status_code == 403


def test_mock_a_response(driver, httpbin):
    def interceptor(req):
        if req.url == f"{httpbin}/html":
            req.create_response(
                status_code=200, headers={"Content-Type": "text/html"}, body="<html>Hello World!</html>"
            )

    driver.request_interceptor = interceptor
    driver.get(f"{httpbin}/html")

    assert "Hello World!" in driver.page_source


def test_upstream_http_proxy(httpbin, httpproxy):
    with create_driver({"proxy": {"https": f"{httpproxy}"}}) as driver:
        driver.get(f"{httpbin}/html")

        assert "Moby-Dick" in driver.page_source
        assert host_of(httpbin) in httpproxy.seen


def test_upstream_http_proxy_basic_auth(httpbin):
    with HttpProxy(auth="test:test") as proxy:
        with create_driver({"proxy": {"https": f"http://test:test@127.0.0.1:{proxy.port}"}}) as driver:
            driver.get(f"{httpbin}/html")

            assert "Moby-Dick" in driver.page_source
            assert host_of(httpbin) in proxy.seen


def test_upstream_http_proxy_basic_auth_empty_pass(httpbin):
    with HttpProxy(auth="test:") as proxy:
        with create_driver({"proxy": {"https": f"http://test:@127.0.0.1:{proxy.port}"}}) as driver:
            driver.get(f"{httpbin}/html")

            assert "Moby-Dick" in driver.page_source
            assert host_of(httpbin) in proxy.seen


def test_upstream_http_proxy_custom_auth(httpbin):
    with HttpProxy(auth="test:test") as proxy:
        sw_options = {
            "proxy": {
                "https": f"http://127.0.0.1:{proxy.port}",
                "custom_authorization": "Basic dGVzdDp0ZXN0",
            },
        }
        with create_driver(sw_options) as driver:
            driver.get(f"{httpbin}/html")

            assert "Moby-Dick" in driver.page_source
            assert host_of(httpbin) in proxy.seen


def test_upstream_socks_proxy(httpbin, socksproxy):
    with create_driver({"proxy": {"https": f"{socksproxy}"}}) as driver:
        driver.get(f"{httpbin}/html")

        assert "Moby-Dick" in driver.page_source
        assert host_of(httpbin) in socksproxy.seen


def test_upstream_socks_proxy_with_login(httpbin):
    """selenium-wire could not test this: mitmproxy had no SOCKS logins."""
    with SocksProxy(auth=("test", "test")) as proxy:
        with create_driver({"proxy": {"https": f"socks5://test:test@127.0.0.1:{proxy.port}"}}) as driver:
            driver.get(f"{httpbin}/html")

            assert "Moby-Dick" in driver.page_source
            assert host_of(httpbin) in proxy.seen


def test_bypass_upstream_socks_proxy(httpbin, socksproxy):
    sw_options = {"proxy": {"https": f"{socksproxy}", "no_proxy": f"<-loopback>,{host_of(httpbin)}"}}

    with create_driver(sw_options) as driver:
        driver.get(f"{httpbin}/html")

        assert "Moby-Dick" in driver.page_source
        assert host_of(httpbin) not in socksproxy.seen


def test_bypass_upstream_proxy_when_target_http(plain_httpbin, httpproxy):
    sw_options = {"proxy": {"https": f"{httpproxy}", "no_proxy": f"<-loopback>,{host_of(plain_httpbin)}"}}

    with create_driver(sw_options) as driver:
        driver.get(f"{plain_httpbin}/html")  # Scheme is http://

        assert "Moby-Dick" in driver.page_source
        assert host_of(plain_httpbin) not in httpproxy.seen


def test_bypass_upstream_proxy_when_target_https(httpbin, httpproxy):
    sw_options = {"proxy": {"https": f"{httpproxy}", "no_proxy": f"<-loopback>,{host_of(httpbin)}"}}

    with create_driver(sw_options) as driver:
        driver.get(f"{httpbin}/html")

        assert "Moby-Dick" in driver.page_source
        assert host_of(httpbin) not in httpproxy.seen


def test_upstream_http_proxy_env_var(httpbin, httpproxy):
    with patch.dict(os.environ, {"HTTPS_PROXY": f"{httpproxy}"}):
        with create_driver() as driver:
            driver.get(f"{httpbin}/html")

            assert "Moby-Dick" in driver.page_source
            assert host_of(httpbin) in httpproxy.seen


def test_exclude_hosts(httpbin, plain_httpbin):
    with create_driver({"exclude_hosts": [host_of(httpbin)]}) as driver:
        driver.get(f"{httpbin}/html")
        driver.get(f"{plain_httpbin}/html")
        driver.wait_for_request(f"{host_of(plain_httpbin)}/html")

        assert [r.url for r in _pages(driver)] == [f"{plain_httpbin}/html"]


def test_multiple_threads(httpbin):
    """Skipped in selenium-wire ("fails on GitHub Actions"); it passes here."""
    import threading

    results = []

    def run_driver():
        with create_driver() as driver:
            driver.get(f"{httpbin}/html")
            results.append(driver.wait_for_request("/html"))

    threads = [threading.Thread(target=run_driver) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert len(results) == 3


def test_ignore_http_methods(httpbin):
    with create_driver({"ignore_http_methods": ["GET"]}) as driver:
        driver.get(f"{httpbin}/html")

        assert not driver.requests


def test_har(httpbin):
    with create_driver({"enable_har": True}) as driver:
        driver.get(f"{httpbin}/html")
        driver.wait_for_request("/html")

        har = json.loads(driver.har)
        entries = [e for e in har["log"]["entries"] if not e["request"]["url"].endswith("/favicon.ico")]

        assert har["log"]["creator"]["name"] == "selenium-netwire"
        assert len(entries) == 1
        assert entries[0]["request"]["url"] == f"{httpbin}/html"
        assert entries[0]["response"]["status"] == 200


def test_disable_capture(httpbin):
    with create_driver({"disable_capture": True}) as driver:
        driver.get(f"{httpbin}/html")

        assert not driver.requests


def test_in_memory_storage(httpbin):
    sw_options = {"request_storage": "memory", "enable_har": True}

    with create_driver(sw_options) as driver:
        driver.get(f"{httpbin}/html")
        driver.get(f"{httpbin}/anything")
        driver.wait_for_request("/anything")

        assert [r.url for r in _pages(driver)] == [f"{httpbin}/html", f"{httpbin}/anything"]
        assert [r.url for r in driver.iter_requests() if not r.url.endswith("favicon.ico")] == [
            f"{httpbin}/html",
            f"{httpbin}/anything",
        ]
        assert [
            e["request"]["url"]
            for e in json.loads(driver.har)["log"]["entries"]
            if not e["request"]["url"].endswith("favicon.ico")
        ] == [f"{httpbin}/html", f"{httpbin}/anything"]
        if BROWSER == "chrome":  # Firefox's WebDriver BiDi does not report certificates
            assert _pages(driver)[-1].cert


def test_request_storage_max_size(httpbin):
    with create_driver({"request_storage_max_size": 2}) as driver:
        for path in ("a", "b", "c", "d"):
            driver.get(f"{httpbin}/anything/{path}")
        driver.wait_for_request("/anything/d")

        assert len(driver.requests) <= 2


def test_switch_proxy_on_the_fly(httpbin, httpproxy):
    sw_options = {"proxy": {"https": f"{httpproxy}"}}

    with create_driver(sw_options, netwire_options={"relay": True}) as driver:
        driver.get(f"{httpbin}/html")

        assert host_of(httpbin) in httpproxy.seen

        with HttpProxy(auth="test:test") as authproxy:
            driver.proxy = {"https": f"http://test:test@127.0.0.1:{authproxy.port}"}

            driver.get(f"{httpbin}/html?again")

            assert "Moby-Dick" in driver.page_source
            assert host_of(httpbin) in authproxy.seen

        if BROWSER == "chrome":  # Firefox's WebDriver BiDi does not report certificates
            assert _pages(driver)[-1].cert


def test_clear_proxy_on_the_fly(httpbin, httpproxy):
    sw_options = {"proxy": {"https": f"{httpproxy}"}}

    with create_driver(sw_options, netwire_options={"relay": True}) as driver:
        driver.get(f"{httpbin}/html")
        assert host_of(httpbin) in httpproxy.seen

        driver.proxy = {}
        # Only httpbin's traffic counts: the browser's own background traffic
        # (update checks) can reach the proxy around the switch.
        seen = httpproxy.seen.count(host_of(httpbin))
        driver.get(f"{httpbin}/html?direct")

        assert "Moby-Dick" in driver.page_source
        assert httpproxy.seen.count(host_of(httpbin)) == seen


def test_har_encoded_brotli_response(httpbin):
    with create_driver({"enable_har": True}) as driver:
        driver.get(f"{httpbin}/brotli")
        driver.wait_for_request("/brotli")

        har = json.loads(driver.har)
        entries = [e for e in har["log"]["entries"] if not e["request"]["url"].endswith("/favicon.ico")]

        assert len(entries) == 1
        assert entries[0]["request"]["url"] == f"{httpbin}/brotli"
        assert entries[0]["response"]["status"] == 200
        assert json.loads(entries[0]["response"]["content"]["text"])["brotli"] is True
