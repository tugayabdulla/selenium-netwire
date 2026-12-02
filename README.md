# selenium-netwire

See and change the network traffic of a Selenium browser: requests, responses,
bodies, websocket messages, and proxies with a username and password.

It is a drop-in replacement for [selenium-wire](https://github.com/wkeeling/selenium-wire),
which was archived in January 2024. Same API, but built on the browser's own
protocol (DevTools in Chrome and Edge, WebDriver BiDi in Firefox) instead of a
man-in-the-middle proxy, so there are no certificates to install and nothing
sits between the browser and the site.

```bash
pip install selenium-netwire
```

```python
from netwire import webdriver

driver = webdriver.Chrome()
driver.get("https://example.com")

for request in driver.requests:
    if request.response:
        print(request.method, request.url, request.response.status_code)
```

## Moving from selenium-wire

Change the import. Everything else stays the same, `seleniumwire_options`
included:

```diff
- from seleniumwire import webdriver
+ from netwire import webdriver
```

Options that only configured selenium-wire's own proxy (`ca_cert`, `ca_key`,
`verify_ssl`, `port`, `addr`, `request_storage`, `disable_encoding` and so on)
are accepted and ignored.

## Why not selenium-wire

selenium-wire sends all browser traffic through a proxy it runs inside your
Python process, and decrypts HTTPS with its own certificate. That is why it
needed certificates, broke when its dependencies moved on (`blinker._saferef`),
slowed pages down, and changed the browser's TLS fingerprint, which anti-bot
systems notice.

netwire asks the browser itself. Chrome reports every request over its
DevTools protocol and can pause, change or answer requests there. The traffic
goes from the browser to the site exactly as it would without netwire.

## Why not Selenium's own network API

Selenium 4 has `driver.network` over WebDriver BiDi. Capturing works, but
changing requests does not mix with normal Selenium code yet: with a request
handler set, `driver.get()` hangs in Chrome, because ChromeDriver does not
process the "continue this request" command while `get()` is running
([selenium#17373](https://github.com/SeleniumHQ/selenium/issues/17373),
[selenium#18116](https://github.com/SeleniumHQ/selenium/issues/18116)).
netwire talks to the browser's DevTools socket directly, next to
ChromeDriver, so `get()`, clicks and everything else keep working while
requests are being changed.

## Capturing

```python
driver.requests            # every captured request, oldest first
driver.last_request
driver.iter_requests()
del driver.requests        # clear

request = driver.wait_for_request("/api/products", timeout=10)
request.url, request.method, request.headers, request.body, request.params
request.response.status_code, request.response.headers, request.response.body
request.ws_messages        # websocket frames, for websocket requests
request.cert               # the server's TLS certificate details

driver.scopes = [".*example.com/api/.*"]   # only capture these
driver.har                                 # HAR 1.2 archive as JSON
```

`wait_for_request` returns the newest request matching the pattern, once its
response has fully arrived, so loading the same URL twice gives you the second
response.

Response bodies are already decompressed. `netwire.utils.decode()` is there
for code written for selenium-wire and returns the body unchanged.

## Changing requests and responses

```python
def interceptor(request):
    del request.headers["User-Agent"]
    request.headers["User-Agent"] = "my-agent"
    if request.path.endswith((".png", ".jpg")):
        request.abort()
    if request.url == "https://example.com/api/config":
        request.create_response(200, {"Content-Type": "application/json"}, b'{"beta": true}')

driver.request_interceptor = interceptor


def response_interceptor(request, response):
    if request.path == "/api/data":
        response.body = b'{"value": 7}'

driver.response_interceptor = response_interceptor

del driver.request_interceptor   # stop intercepting
```

Headers behave like selenium-wire's: names are case-insensitive, setting a
header adds it, so delete it first to replace it, and a missing header reads
as `None`. Two things Chrome decides for itself: several request headers with
the same name are sent as one, joined with commas, and `Content-Length` is
always computed from the body you set. Chrome also drops a `Referer` that is
not a URL.

## Proxies

```python
driver = webdriver.Chrome(seleniumwire_options={
    "proxy": {
        "https": "http://user:pass@proxy.example.com:8080",
        "no_proxy": "localhost,127.0.0.1",
    }
})
```

| Proxy | How |
| --- | --- |
| HTTP or HTTPS, with or without user:pass | Chrome connects to it; netwire answers its login |
| SOCKS5 without a login | Chrome connects to it |
| SOCKS5 with user:pass | through netwire's relay (below) |
| `custom_authorization`, e.g. a Bearer token | through the relay |
| `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` | read when no `proxy` option is given |

Chrome cannot log in to SOCKS proxies or change its proxy after starting. For
those, netwire starts a small relay on 127.0.0.1: Chrome uses it as a plain
SOCKS5 proxy and the relay connects through the real one. It only forwards
bytes; it does not decrypt anything.

To switch proxies while the driver runs, start with the relay on:

```python
driver = webdriver.Chrome(netwire_options={"relay": True})
driver.proxy = {"https": "socks5://user:pass@proxy-1.example.com:1080"}
driver.get(...)
driver.proxy = {"https": "http://user:pass@proxy-2.example.com:8080"}
driver.get(...)
del driver.proxy   # back to a direct connection
```

Through the relay, HTTP proxies are used with `CONNECT` for every site,
`http://` ones included, so the proxy has to allow `CONNECT` to port 80.

## What works where

| | Status |
| --- | --- |
| Chrome, Edge | supported |
| Firefox | supported, with the differences below |
| Requests in iframes, new tabs, popups and workers | captured |
| Remote WebDriver and Selenium Grid | not yet |
| selenium-wire's undetected-chromedriver integration | not yet |

## Firefox

```python
from netwire import webdriver

driver = webdriver.Firefox(seleniumwire_options={...})
```

Firefox no longer has the DevTools protocol, so netwire uses Firefox's
WebDriver BiDi socket instead, the same way: its own connection, next to
Selenium's. Capture, request bodies, request interceptors, `abort()`,
`create_response()`, HAR and proxies (with logins, SOCKS and the relay) work
as in Chrome. Firefox itself limits a few things (tested on Firefox 161):

- **Response interceptors** can change the status and headers, but cannot
  read or replace the body. Firefox pauses a response before its body arrives
  and hangs if the response is replaced there. Reading `response.body` in a
  response interceptor raises `NotImplementedError`. Bodies are still captured
  in `driver.requests`, and `request.create_response()` still answers a
  request without sending it.
- **Changing a request's URL** in an interceptor is done with a `307`
  redirect, because Firefox aborts a request whose URL is changed in place.
  The page sees `response.redirected == true`, and `driver.requests` shows
  the redirect.
- **WebSocket messages** are not captured: WebDriver BiDi does not report them.
- **`request.cert`** is always empty: WebDriver BiDi does not report certificates.
- **Proxies with a login** always go through the relay. Firefox asks for the
  login on its own background traffic before netwire is attached, with a
  prompt that blocks the browser; through the relay it never sees the login.

## Tests

Besides its own tests, netwire runs selenium-wire's end-to-end tests
(`tests/test_seleniumwire_compat.py`, adapted from selenium-wire under its MIT
license) against a local httpbin over HTTPS, with real HTTP and SOCKS proxies.
The file lists every difference and why.

## Development

```bash
uv sync
uv run pytest
```

The tests start a real Chrome against local test servers and proxies.
`CHROME_BINARY` picks the browser and `NETWIRE_NO_SANDBOX=1` adds
`--no-sandbox` for containers. `NETWIRE_BROWSER=firefox` runs the same tests
in Firefox (`FIREFOX_BINARY` picks it); tests that need Chrome are skipped.

## License

MIT
