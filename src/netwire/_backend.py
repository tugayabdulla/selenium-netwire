"""Capture and interception over the DevTools protocol.

Two DevTools domains do the work, in every page, frame and worker:

* ``Network`` reports every request and response. That is capture: it never
  pauses anything.
* ``Fetch`` pauses requests so they can be changed, answered, or given proxy
  credentials. It is only switched on while an interceptor or a proxy login
  needs it.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Callable

from ._cdp import CDPConnection, CDPError
from .request import Request, Response, WebSocketMessage

log = logging.getLogger("netwire")

# Target types to attach to: pages and frames carry most traffic, workers
# fetch on their own.
_TARGET_TYPES = ("page", "iframe", "worker", "shared_worker", "service_worker")


def _headers_from_cdp(headers: dict | list | None) -> list[tuple[str, str]]:
    """CDP sends headers as {name: value} with duplicates joined by newlines,
    or as [{name, value}] in the Fetch domain."""
    if not headers:
        return []
    if isinstance(headers, list):
        return [(h["name"], h["value"]) for h in headers]
    items = []
    for name, value in headers.items():
        for part in str(value).split("\n"):
            items.append((name, part))
    return items


def _headers_to_cdp(headers) -> list[dict]:
    return [{"name": k, "value": v} for k, v in headers.items()]


def _request_headers_to_cdp(headers) -> list[dict]:
    """Chrome keeps only the last of several request headers with one name,
    so they are sent joined with commas, which HTTP treats as the same.
    Content-Length is left to Chrome."""
    merged: dict[str, tuple[str, list[str]]] = {}
    for name, value in headers.items():
        # Chrome sets Content-Length from the body it sends; a request that
        # carries one of its own never completes.
        if name.lower() == "content-length":
            continue
        merged.setdefault(name.lower(), (name, []))[1].append(value)
    return [{"name": name, "value": ",".join(values)} for name, values in merged.values()]


class Storage:
    """Captured requests, in order, with an optional cap on how many to keep."""

    def __init__(self, max_size: int | None = None) -> None:
        self.max_size = max_size
        self._requests: list[Request] = []
        self._cond = threading.Condition()

    def add(self, request: Request) -> None:
        with self._cond:
            self._requests.append(request)
            if self.max_size and len(self._requests) > self.max_size:
                del self._requests[0 : len(self._requests) - self.max_size]
            self._cond.notify_all()

    def changed(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def all(self) -> list[Request]:
        with self._cond:
            return list(self._requests)

    def clear(self) -> None:
        with self._cond:
            self._requests.clear()

    def wait_for_latest(
        self, matches: Callable[[Request], bool], complete: Callable[[Request], bool], timeout: float
    ) -> Request | None:
        """Wait for the newest request that ``matches`` to be ``complete``.

        An older matching request is never returned while a newer one is still
        loading: loading the same URL twice must give the second response.
        """

        def ready():
            latest = next((r for r in reversed(self._requests) if matches(r)), None)
            return latest if latest is not None and complete(latest) else None

        with self._cond:
            return self._cond.wait_for(ready, timeout=timeout) or None

    def wait_for(self, predicate: Callable[[Request], bool], timeout: float) -> Request | None:
        with self._cond:
            found = self._cond.wait_for(
                lambda: next((r for r in reversed(self._requests) if predicate(r)), None),
                timeout=timeout,
            )
            return found or None


class BaseBackend:
    """What the Chrome and Firefox backends share: storage, filters, and the
    bookkeeping of requests that are still loading."""

    cdp: CDPConnection

    def __init__(self, config) -> None:
        self.config = config
        self.storage = Storage(config.request_storage_max_size)
        self.request_interceptor: Callable | None = None
        self.response_interceptor: Callable | None = None
        self.scopes: list[str] = []
        self._pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="netwire")
        # In-flight captured requests, by a key unique to each request, and
        # when their response arrived (monotonic seconds) once it has.
        self._inflight: dict[tuple, Request] = {}
        self._responded_at: dict[tuple, float] = {}
        self._started_at: dict[tuple, float] = {}
        self._counter = 0
        self._counter_lock = threading.Lock()

    def refresh_interception(self) -> None:
        raise NotImplementedError

    def _load_body(self, request: Request, key: tuple) -> None:
        raise NotImplementedError

    def close(self) -> None:
        if self.config.relay is not None:
            self.config.relay.close()
        self.cdp.close()
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _new_id(self) -> str:
        with self._counter_lock:
            self._counter += 1
            return str(self._counter)

    def _wanted(self, method: str, url: str) -> bool:
        if not url.startswith(("http:", "https:", "ws:", "wss:")):
            return False
        if method in self.config.ignore_http_methods:
            return False
        host = url.split("/", 3)[2] if "//" in url else ""
        if any(host == h or host.endswith("." + h) or host.split(":")[0] == h for h in self.config.exclude_hosts):
            return False
        if self.scopes and not any(re.search(scope, url) for scope in self.scopes):
            return False
        return True

    def _submit(self, fn, *args) -> None:
        try:
            self._pool.submit(fn, *args)
        except RuntimeError:
            pass  # closed while an event or the sweep was still running

    def _forget(self, key: tuple) -> Request | None:
        self._responded_at.pop(key, None)
        self._started_at.pop(key, None)
        return self._inflight.pop(key, None)

    # Chrome does not always report that a request finished: it never does for
    # /favicon.ico, for one. Without this those requests would stay in flight
    # for ever, and wait_for_request() on them would never return.
    _FINISH_AFTER = 3.0  # seconds after its response
    # Chrome also cancels a page's /favicon.ico request when the next page
    # loads without reporting it, so requests with no response at all are
    # dropped after two minutes.
    _GIVE_UP_AFTER = 120.0  # seconds without any response

    def _start_sweep(self) -> None:
        threading.Thread(target=self._sweep, name="netwire-sweep", daemon=True).start()

    def _sweep(self) -> None:
        while not self.cdp.closed:
            time.sleep(1.0)
            now = time.monotonic()
            for key, request in list(self._inflight.items()):
                if request.url.startswith(("ws:", "wss:")):
                    continue  # websockets stay open on purpose
                responded = self._responded_at.get(key)
                if responded is not None and now - responded > self._FINISH_AFTER:
                    if self._forget(key) is not None:
                        self._submit(self._load_body, request, key)
                elif responded is None and now - self._started_at.get(key, now) > self._GIVE_UP_AFTER:
                    if self._forget(key) is not None:
                        request.error = "no response"
                        self.storage.changed()


class Backend(BaseBackend):
    """Chrome and Edge, over the DevTools protocol."""

    def __init__(self, debugger_address: str, config) -> None:
        super().__init__(config)
        self._sessions: dict[str, str] = {}  # session id -> target type
        self._sessions_lock = threading.Lock()
        self._refused_headers: set[str] = set()

        with urllib.request.urlopen(f"http://{debugger_address}/json/version", timeout=10) as reply:
            ws_url = json.load(reply)["webSocketDebuggerUrl"]
        self.cdp = CDPConnection(ws_url)
        self.cdp.add_listener(self._on_event)
        self._start_sweep()
        self.cdp.send("Target.setDiscoverTargets", {"discover": True})
        self.cdp.send(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
        )
        # Targets that existed before auto-attach was switched on.
        for target in self.cdp.send("Target.getTargets").get("targetInfos", []):
            if target["type"] in _TARGET_TYPES and not target.get("attached"):
                try:
                    self.cdp.send("Target.attachToTarget", {"targetId": target["targetId"], "flatten": True})
                except CDPError:
                    pass

    # ------------------------------------------------------------------ setup

    def _fetch_params(self) -> dict | None:
        """The Fetch.enable parameters needed right now, or None to leave Fetch off."""
        patterns = []
        if self.request_interceptor or self.config.proxy_credentials:
            patterns.append({"urlPattern": "*", "requestStage": "Request"})
        if self.response_interceptor:
            patterns.append({"urlPattern": "*", "requestStage": "Response"})
        if not patterns:
            return None
        return {"patterns": patterns, "handleAuthRequests": bool(self.config.proxy_credentials)}

    def refresh_interception(self) -> None:
        """Apply interceptor changes to every attached target."""
        params = self._fetch_params()
        with self._sessions_lock:
            sessions = list(self._sessions)
        for session_id in sessions:
            try:
                if params:
                    self.cdp.send("Fetch.enable", params, session_id)
                else:
                    self.cdp.send("Fetch.disable", {}, session_id)
            except CDPError:
                pass

    def _setup_session(self, session_id: str, target_type: str, waiting: bool) -> None:
        """Switch on capture (and interception) in a newly attached target.

        A target that waits for the debugger does not answer commands until it
        is resumed, so nothing here waits for a reply. Commands on one session
        run in order, so capture is on before the target's first request.
        """
        commands = [("Network.enable", {"maxPostDataSize": 65536})]
        params = self._fetch_params()
        if params:
            commands.append(("Fetch.enable", params))
        # Frames and workers inside this target.
        commands.append(("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}))
        if waiting:
            commands.append(("Runtime.runIfWaitingForDebugger", {}))
        for method, command_params in commands:
            try:
                self.cdp.send(method, command_params, session_id, wait=False)
            except CDPError:
                return

    # ----------------------------------------------------------------- events

    def _on_event(self, method: str, params: dict, session_id: str | None) -> None:
        if method == "Target.attachedToTarget":
            target_type = params["targetInfo"]["type"]
            new_session = params["sessionId"]
            if target_type not in _TARGET_TYPES:
                if params.get("waitingForDebugger"):
                    self.cdp.send("Runtime.runIfWaitingForDebugger", {}, new_session, wait=False)
                return
            with self._sessions_lock:
                self._sessions[new_session] = target_type
            self._setup_session(new_session, target_type, params.get("waitingForDebugger", False))
        elif method == "Target.detachedFromTarget":
            with self._sessions_lock:
                self._sessions.pop(params.get("sessionId"), None)
        elif session_id is None:
            return
        elif method == "Fetch.requestPaused":
            self._submit(self._on_paused, params, session_id)
        elif method == "Fetch.authRequired":
            self._on_auth(params, session_id)
        elif not self.config.disable_capture and method.startswith("Network."):
            self._on_network(method, params, session_id)

    def _on_network(self, method: str, params: dict, session_id: str) -> None:
        key = (session_id, params.get("requestId", ""))
        if method == "Network.requestWillBeSent":
            if params.get("redirectResponse") and key in self._inflight:
                previous = self._forget(key)
                previous.response = self._response_from(params["redirectResponse"])
                self.storage.changed()
            req = params["request"]
            if not self._wanted(req["method"], req["url"]):
                return
            body = b""
            if req.get("postData"):
                body = req["postData"].encode("utf-8", "surrogateescape")
            elif req.get("postDataEntries"):
                body = b"".join(base64.b64decode(e.get("bytes", "")) for e in req["postDataEntries"])
            request = Request(
                method=req["method"],
                url=req["url"] + req.get("urlFragment", ""),
                headers=_headers_from_cdp(req.get("headers")),
                body=body,
                date=datetime.fromtimestamp(params["wallTime"]) if params.get("wallTime") else None,
                id=self._new_id(),
            )
            self._inflight[key] = request
            self._started_at[key] = time.monotonic()
            self.storage.add(request)
            if req.get("hasPostData") and not body:
                self._submit(self._load_post_data, request, key)
        elif method == "Network.requestWillBeSentExtraInfo":
            # The headers that actually went out, cookies included.
            request = self._inflight.get(key)
            if request is not None and params.get("headers"):
                request.headers = type(request.headers)(
                    (k, v) for k, v in _headers_from_cdp(params["headers"]) if not k.startswith(":")
                )
        elif method == "Network.responseReceived":
            request = self._inflight.get(key)
            if request is not None:
                request.response = self._response_from(params["response"])
                self._responded_at[key] = time.monotonic()
                details = params["response"].get("securityDetails")
                if details:
                    request.cert = details
        elif method == "Network.responseReceivedExtraInfo":
            request = self._inflight.get(key)
            if request is not None and request.response is not None and params.get("headers"):
                request.response.headers = type(request.response.headers)(_headers_from_cdp(params["headers"]))
        elif method == "Network.loadingFinished":
            request = self._forget(key)
            if request is not None:
                if request.response is not None:
                    self._submit(self._load_body, request, key)
                else:
                    self.storage.changed()
        elif method == "Network.loadingFailed":
            request = self._forget(key)
            if request is not None:
                reason = params.get("blockedReason") or (params.get("corsErrorStatus") or {}).get("corsError")
                if params.get("canceled"):
                    reason = reason or "canceled"
                text = params.get("errorText") or ""
                request.error = f"{text} ({reason})" if text and reason else text or reason or "failed"
                self.storage.changed()
        elif method == "Network.webSocketCreated":
            if self._wanted("GET", params["url"]):
                request = Request(method="GET", url=params["url"], id=self._new_id())
                self._inflight[key] = request
                self.storage.add(request)
        elif method == "Network.webSocketHandshakeResponseReceived":
            request = self._inflight.get(key)
            if request is not None:
                resp = params["response"]
                request.response = Response(
                    status_code=resp.get("status", 101),
                    reason=resp.get("statusText", ""),
                    headers=_headers_from_cdp(resp.get("headers")),
                )
                self.storage.changed()
        elif method in ("Network.webSocketFrameSent", "Network.webSocketFrameReceived"):
            request = self._inflight.get(key)
            if request is not None:
                frame = params["response"]
                content: str | bytes = frame.get("payloadData", "")
                if frame.get("opcode") == 2:
                    content = base64.b64decode(content)
                request.ws_messages.append(
                    WebSocketMessage(
                        from_client=method.endswith("Sent"),
                        content=content,
                        date=datetime.now(),
                    )
                )
        elif method == "Network.webSocketClosed":
            self._forget(key)

    def _response_from(self, resp: dict) -> Response:
        return Response(
            status_code=resp.get("status", 0),
            reason=resp.get("statusText", ""),
            headers=_headers_from_cdp(resp.get("headers")),
        )

    def _load_body(self, request: Request, key: tuple[str, str]) -> None:
        try:
            result = self.cdp.send("Network.getResponseBody", {"requestId": key[1]}, key[0])
            body = result.get("body", "")
            request.response.body = (
                base64.b64decode(body) if result.get("base64Encoded") else body.encode("utf-8", "surrogateescape")
            )
        except CDPError:
            pass
        finally:
            request._body_loaded = True
            self.storage.changed()

    def _load_post_data(self, request: Request, key: tuple[str, str]) -> None:
        try:
            result = self.cdp.send("Network.getRequestPostData", {"requestId": key[1]}, key[0])
            request.body = result.get("postData", "").encode("utf-8", "surrogateescape")
        except CDPError:
            pass

    # ------------------------------------------------------------ interception

    def _on_auth(self, params: dict, session_id: str) -> None:
        creds = self.config.proxy_credentials
        challenge = params.get("authChallenge", {})
        if creds and challenge.get("source") == "Proxy":
            response = {"response": "ProvideCredentials", "username": creds[0], "password": creds[1]}
        else:
            response = {"response": "Default"}
        self.cdp.send(
            "Fetch.continueWithAuth",
            {"requestId": params["requestId"], "authChallengeResponse": response},
            session_id,
            wait=False,
        )

    def _on_paused(self, params: dict, session_id: str) -> None:
        request_id = params["requestId"]
        try:
            if "responseStatusCode" in params or "responseErrorReason" in params:
                self._handle_response_stage(params, session_id)
            else:
                self._handle_request_stage(params, session_id)
        except Exception:
            log.exception("netwire: interceptor failed; letting the request through unchanged")
            try:
                self.cdp.send("Fetch.continueRequest", {"requestId": request_id}, session_id, wait=False)
            except CDPError:
                pass

    def _paused_request(self, params: dict) -> Request:
        req = params["request"]
        body = b""
        if req.get("postData"):
            body = req["postData"].encode("utf-8", "surrogateescape")
        elif req.get("postDataEntries"):
            body = b"".join(base64.b64decode(e.get("bytes", "")) for e in req["postDataEntries"])
        return Request(
            method=req["method"],
            url=req["url"] + req.get("urlFragment", ""),
            headers=_headers_from_cdp(req.get("headers")),
            body=body,
        )

    def _handle_request_stage(self, params: dict, session_id: str) -> None:
        request_id = params["requestId"]
        interceptor = self.request_interceptor
        if interceptor is None:
            self.cdp.send("Fetch.continueRequest", {"requestId": request_id}, session_id, wait=False)
            return
        request = self._paused_request(params)
        before = (request.method, request.url, request.headers.items(), request.body)
        interceptor(request)
        if request._abort_code is not None:
            self.cdp.send(
                "Fetch.fulfillRequest",
                {"requestId": request_id, "responseCode": request._abort_code, "body": ""},
                session_id,
                wait=False,
            )
            return
        if request._mock is not None:
            mock = request._mock
            self.cdp.send(
                "Fetch.fulfillRequest",
                {
                    "requestId": request_id,
                    "responseCode": mock.status_code,
                    "responseHeaders": _headers_to_cdp(mock.headers),
                    "body": base64.b64encode(mock.body).decode(),
                },
                session_id,
                wait=False,
            )
            return
        changes: dict = {"requestId": request_id}
        if request.method != before[0]:
            changes["method"] = request.method
        if request.url != before[1]:
            changes["url"] = request.url
        if request.headers.items() != before[2]:
            changes["headers"] = _request_headers_to_cdp(request.headers)
        if request.body != before[3]:
            changes["postData"] = base64.b64encode(request.body).decode()
        if len(changes) == 1:
            self.cdp.send("Fetch.continueRequest", changes, session_id, wait=False)
        else:
            self._continue_changed(changes, session_id)

    def _continue_changed(self, changes: dict, session_id: str) -> None:
        """Continue a request with the interceptor's changes, waiting for the
        answer: a refused command would otherwise leave the request paused.
        Chrome refuses headers it sets itself (Host, TE, Upgrade, ...) with
        "Unsafe header: <name>"; those are dropped and the rest sent."""
        while True:
            try:
                self.cdp.send("Fetch.continueRequest", changes, session_id)
                return
            except CDPError as exc:
                match = re.search(r"Unsafe header: (.+)$", str(exc))
                headers = changes.get("headers", [])
                refused = match and [h for h in headers if h["name"].lower() == match.group(1).strip().lower()]
                if not refused:
                    log.warning("netwire: %s; sending the request unchanged", exc)
                    self.cdp.send("Fetch.continueRequest", {"requestId": changes["requestId"]}, session_id, wait=False)
                    return
                name = refused[0]["name"]
                if name.lower() not in self._refused_headers:
                    self._refused_headers.add(name.lower())
                    log.warning("netwire: the browser does not let a request set the %s header; it is left out", name)
                changes = {**changes, "headers": [h for h in headers if h not in refused]}

    def _handle_response_stage(self, params: dict, session_id: str) -> None:
        request_id = params["requestId"]
        interceptor = self.response_interceptor
        status = params.get("responseStatusCode")
        if interceptor is None or status is None or 300 <= status < 400:
            self.cdp.send("Fetch.continueRequest", {"requestId": request_id}, session_id, wait=False)
            return
        request = self._paused_request(params)
        try:
            result = self.cdp.send("Fetch.getResponseBody", {"requestId": request_id}, session_id)
            raw = result.get("body", "")
            body = base64.b64decode(raw) if result.get("base64Encoded") else raw.encode("utf-8", "surrogateescape")
        except CDPError:
            body = b""
        response = Response(
            status_code=status,
            reason=params.get("responseStatusText", ""),
            headers=_headers_from_cdp(params.get("responseHeaders")),
            body=body,
        )
        request.response = response
        before = (response.status_code, response.headers.items(), response.body)
        interceptor(request, response)
        if (response.status_code, response.headers.items(), response.body) == before:
            self.cdp.send("Fetch.continueRequest", {"requestId": request_id}, session_id, wait=False)
            return
        headers = response.headers.copy()
        if response.body != before[2]:
            # The body handed back is plain; drop headers that describe the old one.
            del headers["Content-Encoding"]
            del headers["Content-Length"]
        self.cdp.send(
            "Fetch.fulfillRequest",
            {
                "requestId": request_id,
                "responseCode": response.status_code,
                "responseHeaders": _headers_to_cdp(headers),
                "body": base64.b64encode(response.body).decode(),
            },
            session_id,
            wait=False,
        )
