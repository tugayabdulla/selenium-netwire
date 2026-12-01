"""Request, Response and header objects, compatible with selenium-wire's."""

from __future__ import annotations

from datetime import datetime
from typing import Iterable, Iterator
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit


class HTTPHeaders:
    """Case-insensitive headers that keep duplicates, like selenium-wire's.

    Assigning a header adds it, even if one with that name exists already, so
    to replace a header delete it first::

        del request.headers["Referer"]
        request.headers["Referer"] = "https://example.com/"

    Reading a missing header returns ``None``.
    """

    def __init__(self, items: Iterable[tuple[str, str]] = ()) -> None:
        self._items: list[tuple[str, str]] = [(str(k), str(v)) for k, v in items]

    def __getitem__(self, name: str) -> str | None:
        return self.get(name)

    def __setitem__(self, name: str, value: str) -> None:
        self._items.append((str(name), str(value)))

    def __delitem__(self, name: str) -> None:
        lowered = name.lower()
        self._items = [(k, v) for k, v in self._items if k.lower() != lowered]

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and any(k.lower() == name.lower() for k, _ in self._items)

    def __iter__(self) -> Iterator[str]:
        return iter(self.keys())

    def __len__(self) -> int:
        return len(self._items)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, HTTPHeaders):
            return self._items == other._items
        if isinstance(other, dict):
            return dict(self.items()) == other
        return NotImplemented

    def get(self, name: str, default: str | None = None) -> str | None:
        lowered = name.lower()
        for k, v in self._items:
            if k.lower() == lowered:
                return v
        return default

    def get_all(self, name: str, default: list[str] | None = None) -> list[str] | None:
        lowered = name.lower()
        values = [v for k, v in self._items if k.lower() == lowered]
        return values or default

    def replace_header(self, name: str, value: str) -> None:
        """Replace the first header called ``name``; raises KeyError if there is none."""
        lowered = name.lower()
        for i, (k, _) in enumerate(self._items):
            if k.lower() == lowered:
                self._items[i] = (k, str(value))
                return
        raise KeyError(name)

    def keys(self) -> list[str]:
        return [k for k, _ in self._items]

    def values(self) -> list[str]:
        return [v for _, v in self._items]

    def items(self) -> list[tuple[str, str]]:
        return list(self._items)

    def copy(self) -> "HTTPHeaders":
        return HTTPHeaders(self._items)

    def __repr__(self) -> str:
        return f"HTTPHeaders({self._items!r})"

    def __str__(self) -> str:
        return "".join(f"{k}: {v}\n" for k, v in self._items)


class WebSocketMessage:
    """One websocket frame sent or received on a websocket request."""

    def __init__(self, from_client: bool, content: str | bytes, date: datetime) -> None:
        self.from_client = from_client
        self.content = content
        self.date = date

    def __repr__(self) -> str:
        direction = "sent" if self.from_client else "received"
        return f"WebSocketMessage({direction}, {self.content!r:.60})"


class Response:
    """An HTTP response. ``body`` is already decompressed."""

    def __init__(
        self,
        *,
        status_code: int,
        reason: str = "",
        headers: Iterable[tuple[str, str]] = (),
        body: bytes = b"",
        date: datetime | None = None,
    ) -> None:
        self.status_code = status_code
        self.reason = reason
        self.headers = HTTPHeaders(headers)
        self.body = body
        self.date = date or datetime.now()

    def __repr__(self) -> str:
        return f"Response(status_code={self.status_code!r}, reason={self.reason!r})"

    def __str__(self) -> str:
        return f"{self.status_code} {self.reason}".strip()


class Request:
    """An HTTP request made by the browser, and its response once it has one."""

    def __init__(
        self,
        *,
        method: str,
        url: str,
        headers: Iterable[tuple[str, str]] = (),
        body: bytes = b"",
        date: datetime | None = None,
        id: str | None = None,
    ) -> None:
        self.id = id
        self.method = method
        self.url = url
        self.headers = HTTPHeaders(headers)
        self.body = body
        self.date = date or datetime.now()
        self.response: Response | None = None
        self.ws_messages: list[WebSocketMessage] = []
        self.cert: dict = {}
        self.error: str | None = None
        self._body_loaded = False
        # Set by abort() and create_response() inside a request interceptor.
        self._abort_code: int | None = None
        self._mock: Response | None = None

    @property
    def host(self) -> str:
        return urlsplit(self.url).netloc

    @property
    def path(self) -> str:
        return urlsplit(self.url).path

    @path.setter
    def path(self, path: str) -> None:
        parts = urlsplit(self.url)
        self.url = urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))

    @property
    def querystring(self) -> str:
        return urlsplit(self.url).query

    @querystring.setter
    def querystring(self, query: str) -> None:
        parts = urlsplit(self.url)
        self.url = urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))

    @property
    def params(self) -> dict[str, str | list[str]]:
        """Query string parameters, or form fields for a form-encoded body.

        A name that appears more than once maps to a list of its values.
        """
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if content_type == "application/x-www-form-urlencoded" and self.method in ("POST", "PUT", "PATCH"):
            source = self.body.decode("utf-8", "replace")
        else:
            source = self.querystring
        parsed = parse_qs(source, keep_blank_values=True)
        return {k: v[0] if len(v) == 1 else v for k, v in parsed.items()}

    @params.setter
    def params(self, params: dict) -> None:
        encoded = urlencode(params, doseq=True)
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip()
        if content_type == "application/x-www-form-urlencoded" and self.method in ("POST", "PUT", "PATCH"):
            self.body = encoded.encode()
        else:
            self.querystring = encoded

    def abort(self, error_code: int = 403) -> None:
        """Answer the request at once with ``error_code``; nothing is sent to the server.

        For use inside a request interceptor.
        """
        self._abort_code = error_code

    def create_response(
        self,
        status_code: int,
        headers: Iterable[tuple[str, str]] | dict = (),
        body: bytes | str = b"",
    ) -> None:
        """Answer the request with this response; nothing is sent to the server.

        For use inside a request interceptor.
        """
        if isinstance(headers, dict):
            headers = headers.items()
        if isinstance(body, str):
            body = body.encode()
        self._mock = Response(status_code=status_code, headers=headers, body=body)

    def __repr__(self) -> str:
        return f"Request(method={self.method!r}, url={self.url!r})"

    def __str__(self) -> str:
        return self.url
