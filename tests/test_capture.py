import json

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
