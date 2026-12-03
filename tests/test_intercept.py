import json

import pytest

from conftest import Handler, ProxyHandler, make_driver, wait_title


def test_add_request_header(driver, server):
    def interceptor(request):
        request.headers["X-Added"] = "yes"

    driver.request_interceptor = interceptor
    driver.get(server + "/headers")
    wait_title(driver, "headers done")
    assert driver.execute_script("return window.seen")["x-added"] == "yes"


def test_replace_request_header(driver, server):
    def interceptor(request):
        del request.headers["User-Agent"]
        request.headers["User-Agent"] = "netwire-test"

    driver.request_interceptor = interceptor
    driver.get(server + "/headers")
    wait_title(driver, "headers done")
    assert driver.execute_script("return window.seen")["user-agent"] == "netwire-test"


def test_header_the_browser_refuses_is_dropped(driver, server):
    # selenium-wire sent any header; Chrome refuses to set some (Host, TE, ...)
    def interceptor(request):
        request.headers["Host"] = "example.com"
        request.headers["TE"] = "trailers"
        request.headers["X-Added"] = "yes"

    driver.request_interceptor = interceptor
    driver.set_page_load_timeout(10)
    driver.get(server + "/headers")
    wait_title(driver, "headers done")
    assert driver.execute_script("return window.seen")["x-added"] == "yes"


def test_change_query_params(driver, server):
    def interceptor(request):
        if request.path == "/api/data":
            params = request.params
            params["x"] = "changed"
            request.params = params

    driver.request_interceptor = interceptor
    driver.get(server + "/")
    wait_title(driver, "data")
    assert any(r[1] == "/api/data?x=changed&y=2" for r in Handler.received)


def test_change_post_body(driver, server):
    def interceptor(request):
        if request.method == "POST":
            data = json.loads(request.body)
            data["a"] = 2
            request.body = json.dumps(data).encode()

    driver.request_interceptor = interceptor
    driver.get(server + "/post")
    assert json.loads(wait_title(driver, "posted").removeprefix("posted ")) == {"a": 2}


def test_change_url_of_fetch(driver, server):
    def interceptor(request):
        if request.path == "/api/before":
            request.url = server + "/api/after"

    driver.request_interceptor = interceptor
    driver.get(server + "/rewrite")
    assert wait_title(driver, "fetched ") == "fetched real /api/after"


def test_change_url_to_another_origin(driver, server):
    # 127.0.0.1 and localhost are different origins, so the page moves origin
    other = server.replace("127.0.0.1", "localhost")

    def interceptor(request):
        if request.path == "/api/before":
            request.url = other + "/api/after"

    driver.request_interceptor = interceptor
    driver.get(server + "/api/before")
    assert driver.execute_script("return document.body.textContent") == "real /api/after"


def test_change_url_of_post_keeps_body(driver, server):
    def interceptor(request):
        if request.path == "/api/echo":
            request.url = server + "/api/echo2"

    driver.request_interceptor = interceptor
    driver.get(server + "/post")
    assert json.loads(wait_title(driver, "posted").removeprefix("posted ")) == {"a": 1}
    assert any(r[0] == "POST" and r[1] == "/api/echo2" for r in Handler.received)


def test_abort(driver, server):
    def interceptor(request):
        if request.path.endswith(".png"):
            request.abort()

    driver.request_interceptor = interceptor
    driver.get(server + "/image")
    assert wait_title(driver, "blocked") == "blocked"


def test_create_response(driver, server):
    def interceptor(request):
        if request.path == "/api/real":
            request.create_response(200, {"Content-Type": "text/plain", "X-Mock": "1"}, b"mocked")

    driver.request_interceptor = interceptor
    driver.get(server + "/mock")
    assert wait_title(driver, "200") == "200:1:mocked"


@pytest.mark.chrome_only("Firefox cannot replace a response body in a response interceptor")
def test_response_interceptor(driver, server):
    def interceptor(request, response):
        if request.path == "/api/data":
            response.headers["X-Seen"] = "1"
            response.body = json.dumps({"value": 7}).encode()

    driver.response_interceptor = interceptor
    driver.get(server + "/")
    assert wait_title(driver, "data") == "data 7"


def test_response_interceptor_changes_status_and_headers(driver, server):
    def interceptor(request, response):
        if request.path == "/api/data":
            response.headers["X-Seen"] = "yes"
            response.status_code = 201

    driver.response_interceptor = interceptor
    driver.get(server + "/status")
    assert wait_title(driver, "status") == "status 201 yes"


def test_unset_interceptor(driver, server):
    driver.request_interceptor = lambda request: request.abort()
    del driver.request_interceptor
    driver.get(server + "/")
    assert wait_title(driver, "data") == "data 42"


def test_proxy_with_username_and_password(server, auth_proxy):
    driver = make_driver(
        proxy_localhost=True,
        seleniumwire_options={"proxy": {"http": f"http://user:p%40ss@127.0.0.1:{auth_proxy}"}},
    )
    try:
        driver.get(server + "/")
        assert wait_title(driver, "data") == "data 42"
        # Firefox goes through the relay, which tunnels with CONNECT.
        host = server.split("//")[1]
        assert server + "/api/data?x=1&y=2" in ProxyHandler.seen or "CONNECT " + host in ProxyHandler.seen
    finally:
        driver.quit()
