import pytest

from netwire import HTTPHeaders, Request
from netwire._config import Config


def test_headers_case_insensitive_and_duplicates():
    headers = HTTPHeaders([("Set-Cookie", "a=1"), ("set-cookie", "b=2"), ("Content-Type", "text/html")])
    assert headers["content-type"] == "text/html"
    assert headers.get_all("SET-COOKIE") == ["a=1", "b=2"]
    assert headers["missing"] is None
    headers["X"] = "1"
    headers["x"] = "2"
    assert headers.get_all("X") == ["1", "2"]
    del headers["x"]
    assert "X" not in headers
    del headers["never-there"]  # no error, like selenium-wire


def test_params_round_trip():
    request = Request(method="GET", url="https://e.com/p?a=1&a=2&b=3")
    assert request.params == {"a": ["1", "2"], "b": "3"}
    request.params = {"q": "x y"}
    assert request.url == "https://e.com/p?q=x+y"


def test_form_params_use_body():
    request = Request(
        method="POST",
        url="https://e.com/form",
        headers=[("Content-Type", "application/x-www-form-urlencoded")],
        body=b"a=1&b=2",
    )
    assert request.params == {"a": "1", "b": "2"}
    request.params = {"a": "9"}
    assert request.body == b"a=9"


def test_proxy_options():
    config = Config({"proxy": {"https": "http://us%40r:p%3Ass@10.0.0.1:8080", "no_proxy": "localhost, 127.0.0.1"}})
    assert config.proxy_server == "http://10.0.0.1:8080"
    assert config.proxy_credentials == ("us@r", "p:ss")
    assert config.browser_arguments() == [
        "--proxy-server=http://10.0.0.1:8080",
        "--proxy-bypass-list=localhost;127.0.0.1",
    ]


def test_socks_without_login_goes_straight_to_chrome():
    config = Config({"proxy": {"http": "socks5h://10.0.0.1:1080"}})
    assert config.proxy_server == "socks5://10.0.0.1:1080"
    assert not config.use_relay


def test_socks_login_and_custom_authorization_use_the_relay():
    config = Config({"proxy": {"http": "socks5://u:p@10.0.0.1:1080"}})
    assert config.use_relay and config.upstream.username == "u"
    config = Config({"proxy": {"https": "http://10.0.0.1:8080", "custom_authorization": "Bearer t"}})
    assert config.use_relay and config.upstream.authorization == "Bearer t"


def test_old_options_are_accepted():
    config = Config({"verify_ssl": True, "request_storage": "memory", "ca_cert": "x", "port": 1})
    assert config.proxy_server is None
