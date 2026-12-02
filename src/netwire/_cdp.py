"""A small client for the browser's DevTools protocol (CDP).

Firefox's WebDriver BiDi uses the same message shape (id, method, params),
so the same client talks to both.

netwire talks to the browser directly instead of through chromedriver.
chromedriver runs one command at a time per session, so a request that is
paused while ``driver.get()`` waits for the page could never be continued
through it. The browser's own DevTools socket accepts commands from any client
at any time.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
from typing import Any, Callable

import websocket

log = logging.getLogger("netwire")

Listener = Callable[[str, dict, "str | None"], None]


class CDPError(Exception):
    """A DevTools command failed or the connection was lost."""


class _Waiter:
    __slots__ = ("event", "message")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.message: dict | None = None


class CDPConnection:
    """One websocket to the browser target, shared by all attached sessions.

    Events are delivered to listeners on the reader thread, so a listener must
    not wait for a command's reply there; it can send fire-and-forget commands
    (``wait=False``) or hand the work to another thread.
    """

    def __init__(self, ws_url: str) -> None:
        self._ws = websocket.create_connection(ws_url, suppress_origin=True, enable_multithread=True)
        self._ids = itertools.count(1)
        self._pending: dict[int, _Waiter] = {}
        self._lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._listeners: list[Listener] = []
        self.closed = False
        self._thread = threading.Thread(target=self._read, name="netwire-cdp", daemon=True)
        self._thread.start()

    def add_listener(self, listener: Listener) -> None:
        self._listeners.append(listener)

    def send(
        self,
        method: str,
        params: dict | None = None,
        session_id: str | None = None,
        wait: bool = True,
        timeout: float = 30,
    ) -> dict[str, Any]:
        if self.closed:
            raise CDPError("the DevTools connection is closed")
        message_id = next(self._ids)
        message: dict[str, Any] = {"id": message_id, "method": method, "params": params or {}}
        if session_id:
            message["sessionId"] = session_id
        waiter = None
        if wait:
            waiter = _Waiter()
            with self._lock:
                self._pending[message_id] = waiter
        try:
            with self._send_lock:
                self._ws.send(json.dumps(message))
        except Exception as exc:
            with self._lock:
                self._pending.pop(message_id, None)
            raise CDPError(f"{method}: {exc}") from exc
        if waiter is None:
            return {}
        if not waiter.event.wait(timeout):
            with self._lock:
                self._pending.pop(message_id, None)
            raise CDPError(f"{method}: no reply within {timeout} s")
        reply = waiter.message
        if reply is None:
            raise CDPError(f"{method}: the DevTools connection closed")
        if "error" in reply:
            error = reply["error"]
            if isinstance(error, dict):  # DevTools
                raise CDPError(f"{method}: {error.get('message', error)}")
            raise CDPError(f"{method}: {error}: {reply.get('message', '')}")  # WebDriver BiDi
        return reply.get("result", {})

    def close(self) -> None:
        self.closed = True
        try:
            self._ws.close()
        except Exception:
            pass

    def _read(self) -> None:
        while not self.closed:
            try:
                raw = self._ws.recv()
            except Exception:
                break
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except ValueError:
                continue
            if "id" in message:
                with self._lock:
                    waiter = self._pending.pop(message["id"], None)
                if waiter is not None:
                    waiter.message = message
                    waiter.event.set()
            elif "method" in message:
                for listener in self._listeners:
                    try:
                        listener(message["method"], message.get("params", {}), message.get("sessionId"))
                    except Exception:
                        log.exception("netwire: error handling %s", message["method"])
        self.closed = True
        with self._lock:
            waiters, self._pending = list(self._pending.values()), {}
        for waiter in waiters:
            waiter.event.set()
