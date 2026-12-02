"""Capture and interception in Firefox, over WebDriver BiDi.

Firefox has no DevTools protocol any more, but its WebDriver BiDi socket does
the same jobs:

* ``network.beforeRequestSent`` / ``responseStarted`` / ``responseCompleted``
  / ``fetchError`` events report every request, in every tab, frame and
  worker. A data collector keeps request and response bodies until netwire
  has read them.
* ``network.addIntercept`` pauses requests so they can be changed or
  answered. It is only switched on while an interceptor is set.

Proxy logins go through the relay (see Config): Firefox asks for them on its
own background traffic before netwire is attached.

Like the Chrome backend, netwire opens its own socket instead of going
through Selenium, so a paused request can be continued while ``driver.get()``
is still waiting for the page.
"""

from __future__ import annotations

import base64
import http.client
import logging
import threading
import time
from datetime import datetime

from ._backend import BaseBackend, _request_headers_to_cdp
from ._cdp import CDPConnection, CDPError
from .request import Request, Response

log = logging.getLogger("netwire")

_EVENTS = [
    "network.beforeRequestSent",
    "network.responseStarted",
    "network.responseCompleted",
    "network.fetchError",
]

# Bodies larger than this are not kept (the request is still captured).
_MAX_BODY = 64 * 1024 * 1024


def _headers_from_bidi(headers: list | None) -> list[tuple[str, str]]:
    items = []
    for header in headers or []:
        value = header.get("value") or {}
        if value.get("type") == "base64":
            text = base64.b64decode(value.get("value", "")).decode("latin-1")
        else:
            text = value.get("value", "")
        items.append((header["name"], text))
    return items


def _headers_to_bidi(headers, drop=()) -> list[dict]:
    return [
        {"name": name, "value": {"type": "string", "value": value}}
        for name, value in headers.items()
        if name.lower() not in drop
    ]


def _request_headers_to_bidi(headers) -> list[dict]:
    """Firefox keeps only the last of some repeated request headers (Referer,
    for one), so repeats are sent joined with commas, as for Chrome.
    Content-Length is left to Firefox."""
    return [
        {"name": h["name"], "value": {"type": "string", "value": h["value"]}}
        for h in _request_headers_to_cdp(headers)
    ]


def _bytes_from_bidi(value: dict) -> bytes:
    if value.get("type") == "base64":
        return base64.b64decode(value.get("value", ""))
    return value.get("value", "").encode("utf-8", "surrogateescape")


def _bidi_bytes(data: bytes) -> dict:
    return {"type": "base64", "value": base64.b64encode(data).decode()}


_NO_BODY = (
    "netwire: in Firefox a response interceptor can change the status and headers, "
    "but not read or replace the body: Firefox pauses a response before its body "
    "arrives and does not let it be replaced there (Firefox 161). To answer a request "
    "yourself use request.create_response() in a request interceptor; to read bodies "
    "use driver.requests after the page loads, or use Chrome."
)


class PausedResponse(Response):
    """A response handed to a response interceptor in Firefox: status and
    headers only (see _NO_BODY)."""

    def __init__(self, **kwargs) -> None:
        self._ready = False
        super().__init__(**kwargs)
        self._ready = True

    @property
    def body(self) -> bytes:
        raise NotImplementedError(_NO_BODY)

    @body.setter
    def body(self, value: bytes) -> None:
        if self._ready:  # Response.__init__ sets an empty body first
            raise NotImplementedError(_NO_BODY)


class FirefoxBackend(BaseBackend):
    def __init__(self, websocket_url: str, config) -> None:
        super().__init__(config)
        self._intercepts: dict[str, str] = {}  # phase -> intercept id
        self._intercepts_lock = threading.Lock()
        self._redirected: dict[str, tuple[str, dict]] = {}  # request id -> (new URL, other changes)
        self.cdp = CDPConnection(websocket_url)
        self.cdp.add_listener(self._on_event)
        self.cdp.send("session.subscribe", {"events": _EVENTS})
        self._collector = None
        if not config.disable_capture:
            self._collector = self.cdp.send(
                "network.addDataCollector",
                {"dataTypes": ["request", "response"], "maxEncodedDataSize": _MAX_BODY},
            )["collector"]
        self.refresh_interception()
        self._start_sweep()

    # ------------------------------------------------------------------ setup

    def refresh_interception(self) -> None:
        wanted = set()
        if self.request_interceptor:
            wanted.add("beforeRequestSent")
        if self.response_interceptor:
            wanted.add("responseStarted")
        with self._intercepts_lock:
            for phase in set(self._intercepts) - wanted:
                try:
                    self.cdp.send("network.removeIntercept", {"intercept": self._intercepts.pop(phase)})
                except CDPError:
                    pass
            for phase in wanted - set(self._intercepts):
                self._intercepts[phase] = self.cdp.send("network.addIntercept", {"phases": [phase]})["intercept"]

    # ----------------------------------------------------------------- events

    def _on_event(self, method: str, params: dict, _session: str | None) -> None:
        blocked = params.get("isBlocked")
        if not self.config.disable_capture:
            self._capture(method, params)
        if blocked and method == "network.beforeRequestSent":
            self._submit(self._on_request_paused, params)
        elif blocked and method == "network.responseStarted":
            self._submit(self._on_response_paused, params)

    @staticmethod
    def _key(params: dict) -> tuple[str, int]:
        # A redirect keeps the request id and counts up redirectCount.
        return (params["request"]["request"], params.get("redirectCount", 0))

    def _capture(self, method: str, params: dict) -> None:
        key = self._key(params)
        req = params["request"]
        if method == "network.beforeRequestSent":
            if not self._wanted(req["method"], req["url"]):
                return
            timestamp = params.get("timestamp")
            request = Request(
                method=req["method"],
                url=req["url"],
                headers=_headers_from_bidi(req.get("headers")),
                date=datetime.fromtimestamp(timestamp / 1000) if timestamp else None,
                id=self._new_id(),
            )
            request._bidi_body_size = req.get("bodySize") or 0
            self._inflight[key] = request
            self._started_at[key] = time.monotonic()
            self.storage.add(request)
        elif method == "network.responseStarted":
            request = self._inflight.get(key)
            if request is not None:
                request.response = self._response_from(params["response"])
                self._responded_at[key] = time.monotonic()
                self.storage.changed()
        elif method == "network.responseCompleted":
            request = self._forget(key)
            if request is None:
                self._submit(self._disown, req["request"])
                return
            request.response = self._response_from(params["response"])
            self._submit(self._load_body, request, key)
        elif method == "network.fetchError":
            request = self._forget(key)
            if request is None:
                self._submit(self._disown, req["request"])
                return
            request.error = params.get("errorText") or "failed"
            self._submit(self._load_body, request, key)

    @staticmethod
    def _response_from(resp: dict) -> Response:
        return Response(
            status_code=resp.get("status", 0),
            reason=resp.get("statusText", ""),
            headers=_headers_from_bidi(resp.get("headers")),
        )

    def _get_data(self, data_type: str, request_id: str) -> bytes | None:
        try:
            result = self.cdp.send(
                "network.getData",
                {"dataType": data_type, "request": request_id, "collector": self._collector},
                timeout=10,
            )
            return _bytes_from_bidi(result["bytes"])
        except CDPError:
            return None

    def _disown(self, request_id: str) -> None:
        if self._collector is None:
            return
        for data_type in ("request", "response"):
            try:
                self.cdp.send(
                    "network.disownData",
                    {"dataType": data_type, "request": request_id, "collector": self._collector},
                    wait=False,
                )
            except CDPError:
                pass

    def _load_body(self, request: Request, key: tuple[str, int]) -> None:
        request_id = key[0]
        try:
            if getattr(request, "_bidi_body_size", 0) and not request.body:
                body = self._get_data("request", request_id)
                if body is not None:
                    request.body = body
            response = request.response
            # A redirect's body is not kept, and the next hop reuses the id.
            if response is not None and not request.error and not 300 <= response.status_code < 400:
                body = self._get_data("response", request_id)
                if body is not None:
                    response.body = body
                self._disown(request_id)
        finally:
            request._body_loaded = True
            self.storage.changed()

    # ------------------------------------------------------------ interception

    def _paused_request(self, params: dict) -> Request:
        req = params["request"]
        body = b""
        if req.get("bodySize") and self._collector is not None:
            body = self._get_data("request", req["request"]) or b""
        return Request(
            method=req["method"],
            url=req["url"],
            headers=_headers_from_bidi(req.get("headers")),
            body=body,
        )

    def _on_request_paused(self, params: dict) -> None:
        request_id = params["request"]["request"]
        try:
            self._handle_request_stage(params)
        except Exception:
            log.exception("netwire: interceptor failed; letting the request through unchanged")
            try:
                self.cdp.send("network.continueRequest", {"request": request_id}, wait=False)
            except CDPError:
                pass

    def _handle_request_stage(self, params: dict) -> None:
        request_id = params["request"]["request"]
        # The second half of a URL change (see below): the request is now on
        # its new URL; apply the interceptor's other changes again.
        redirected = self._redirected.pop(request_id, None)
        if redirected is not None and redirected[0] == params["request"]["url"]:
            self.cdp.send("network.continueRequest", {"request": request_id, **redirected[1]}, wait=False)
            return
        interceptor = self.request_interceptor
        if interceptor is None:
            self.cdp.send("network.continueRequest", {"request": request_id}, wait=False)
            return
        request = self._paused_request(params)
        before = (request.method, request.url, request.headers.items(), request.body)
        interceptor(request)
        if request._abort_code is not None:
            self._provide(request_id, request._abort_code, [], b"")
            return
        if request._mock is not None:
            mock = request._mock
            self._provide(request_id, mock.status_code, _headers_to_bidi(mock.headers), mock.body, mock.reason)
            return
        changes: dict = {"request": request_id}
        if request.method != before[0]:
            changes["method"] = request.method
        if request.url != before[1]:
            changes["url"] = request.url
        if request.headers.items() != before[2]:
            changes["headers"] = _request_headers_to_bidi(request.headers)
        if request.body != before[3]:
            changes["body"] = _bidi_bytes(request.body)
        if "url" in changes:
            # Firefox aborts a request whose URL is changed in place (161), so
            # it is sent to the new URL with a 307 redirect, which keeps the
            # method and body. The page sees response.redirected = true.
            rest = {k: v for k, v in changes.items() if k not in ("request", "url")}
            self._redirected[request_id] = (request.url, rest)
            self._provide(request_id, 307, [{"name": "Location", "value": {"type": "string", "value": request.url}}], b"")
            return
        self.cdp.send("network.continueRequest", changes, wait=False)
        # driver.requests shows the request as it was sent.
        captured = self._inflight.get(self._key(params))
        if captured is not None and len(changes) > 1:
            captured.method, captured.url = request.method, request.url
            captured.headers = request.headers.copy()
            captured.body = request.body
            captured._bidi_body_size = 0

    def _provide(self, request_id: str, status: int, headers: list, body: bytes, reason: str = "") -> None:
        self.cdp.send(
            "network.provideResponse",
            {
                "request": request_id,
                "statusCode": status,
                "reasonPhrase": reason or http.client.responses.get(status, ""),
                "headers": headers,
                "body": _bidi_bytes(body),
            },
            wait=False,
        )

    def _on_response_paused(self, params: dict) -> None:
        request_id = params["request"]["request"]
        try:
            self._handle_response_stage(params)
        except Exception:
            log.exception("netwire: interceptor failed; letting the response through unchanged")
            try:
                self.cdp.send("network.continueResponse", {"request": request_id}, wait=False)
            except CDPError:
                pass

    def _handle_response_stage(self, params: dict) -> None:
        request_id = params["request"]["request"]
        interceptor = self.response_interceptor
        resp = params.get("response") or {}
        status = resp.get("status", 0)
        if interceptor is None or 300 <= status < 400:
            self.cdp.send("network.continueResponse", {"request": request_id}, wait=False)
            return
        request = self._paused_request(params)
        response = PausedResponse(
            status_code=status,
            reason=resp.get("statusText", ""),
            headers=_headers_from_bidi(resp.get("headers")),
        )
        request.response = response
        before = (response.status_code, response.reason, response.headers.items())
        interceptor(request, response)
        if (response.status_code, response.reason, response.headers.items()) == before:
            self.cdp.send("network.continueResponse", {"request": request_id}, wait=False)
            return
        self.cdp.send(
            "network.continueResponse",
            {
                "request": request_id,
                "statusCode": response.status_code,
                "reasonPhrase": response.reason or http.client.responses.get(response.status_code, ""),
                "headers": _headers_to_bidi(response.headers),
            },
            wait=False,
        )
