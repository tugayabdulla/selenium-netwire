import json
import pytest

from conftest import wait_title


def test_captures_requests_and_responses(driver, server):
    driver.get(server + "/")
    request = driver.wait_for_request("/api/data")
    assert request.method == "GET"
    assert request.path == "/api/data"
    assert request.querystring == "x=1&y=2"
    assert request.params == {"x": "1", "y": "2"}
    assert request.host.startswith("127.0.0.1:")
    assert request.response.status_code == 200
    assert request.response.reason == "OK"
    assert request.response.headers["Content-Type"] == "application/json"
    assert json.loads(request.response.body) == {"value": 42}
    urls = [r.url for r in driver.requests]
    assert server + "/" in urls
    assert driver.last_request is not None


def test_page_request_has_body_and_headers(driver, server):
    driver.get(server + "/")
    page = driver.wait_for_request(r"/$")
    assert b"<title>home</title>" in page.response.body
    assert page.headers["User-Agent"]


def test_post_body_is_captured(driver, server):
    driver.get(server + "/post")
    wait_title(driver, "posted")
    request = driver.wait_for_request("/api/echo")
    assert request.method == "POST"
    assert json.loads(request.body) == {"a": 1}
    assert json.loads(request.response.body) == {"a": 1}


def test_body_is_already_decompressed(driver, server):
    from netwire.utils import decode

    driver.get(server + "/api/gzip")
    request = driver.wait_for_request("/api/gzip")
    assert request.response.body == b"compressed hello"
    # Code written for selenium-wire still works.
    assert decode(request.response.body, request.response.headers.get("Content-Encoding")) == b"compressed hello"


def test_redirect_is_captured(driver, server):
    driver.get(server + "/api/redirect")
    redirect = driver.wait_for_request("/api/redirect")
    assert redirect.response.status_code == 302
    assert redirect.response.headers["Location"] == "/api/data"
    target = driver.wait_for_request("/api/data")
    assert target.response.status_code == 200


def test_delete_requests(driver, server):
    driver.get(server + "/")
    driver.wait_for_request("/api/data")
    del driver.requests
    assert driver.requests == []


def test_scopes(driver, server):
    driver.scopes = [".*/api/.*"]
    driver.get(server + "/")
    driver.wait_for_request("/api/data")
    assert all("/api/" in r.url for r in driver.requests)


def test_iframe_requests_are_captured(driver, server):
    driver.get(server + "/frame")
    framed = driver.wait_for_request("/api/framed")
    assert framed.response.body == b"real /api/framed"


def test_new_tab_requests_are_captured(driver, server):
    driver.get(server + "/popup")
    driver.find_element("id", "open").click()
    popup = driver.wait_for_request("/api/popup-target")
    assert popup.response.body == b"real /api/popup-target"


def test_wait_for_request_times_out(driver, server):
    import pytest
    from selenium.common.exceptions import TimeoutException

    driver.get(server + "/")
    with pytest.raises(TimeoutException):
        driver.wait_for_request("/never", timeout=1)


@pytest.mark.chrome_only("Firefox does not report websocket messages over WebDriver BiDi")
def test_websocket_messages(driver, server, ws_server):
    driver.get(server + "/ws")
    driver.execute_script(
        """
        const ws = new WebSocket(arguments[0]);
        ws.onopen = () => { ws.send('hello'); ws.send(new Uint8Array([1, 2, 3])); };
        let n = 0;
        ws.onmessage = () => { if (++n === 2) document.title = 'ws done'; };
        """,
        ws_server + "/chat",
    )
    wait_title(driver, "ws done")
    request = driver.wait_for_request("/chat")
    assert request.response.status_code == 101
    import time

    for _ in range(50):
        if len(request.ws_messages) >= 4:
            break
        time.sleep(0.05)
    sent = [m.content for m in request.ws_messages if m.from_client]
    received = [m.content for m in request.ws_messages if not m.from_client]
    assert sent == ["hello", bytes([1, 2, 3])]
    assert received == ["echo hello", bytes([1, 2, 3])]


def test_har(driver, server):
    driver.get(server + "/post")
    wait_title(driver, "posted")
    driver.wait_for_request("/api/echo")
    har = json.loads(driver.har)
    assert har["log"]["version"] == "1.2"
    entries = {e["request"]["url"]: e for e in har["log"]["entries"]}
    echo = entries[server + "/api/echo"]
    assert echo["request"]["method"] == "POST"
    assert json.loads(echo["request"]["postData"]["text"]) == {"a": 1}
    assert echo["response"]["status"] == 200
    assert json.loads(echo["response"]["content"]["text"]) == {"a": 1}


def test_wait_for_request_returns_the_newest(driver, server):
    """Loading the same URL twice must give the second response, even if the
    first one finished long ago and the second is still loading."""
    driver.get(server + "/api/data?n=1")
    first = driver.wait_for_request(r"/api/data\?n=1")
    driver.get(server + "/api/data?n=1")
    second = driver.wait_for_request(r"/api/data\?n=1")
    assert second is not first
    assert driver.requests.index(second) > driver.requests.index(first)


def test_favicon_does_not_stay_in_flight(driver, server):
    """Chrome never reports that /favicon.ico finished loading. Requests that
    got a response must not stay in flight because of that."""
    import time

    for n in range(3):
        driver.get(f"{server}/?page={n}")
        driver.wait_for_request(f"/\\?page={n}$")
    favicon = driver.wait_for_request("/favicon.ico", timeout=10)
    assert favicon.response is not None or favicon.error  # Firefox may cancel it
    def answered_but_in_flight():
        return [r for r in driver._netwire._inflight.values() if r.response is not None]

    deadline = time.monotonic() + 8
    while time.monotonic() < deadline and answered_but_in_flight():
        time.sleep(0.2)
    assert not answered_but_in_flight()
    assert favicon._body_loaded
