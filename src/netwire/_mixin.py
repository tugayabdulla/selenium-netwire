"""The selenium-wire API on a webdriver."""

from __future__ import annotations

import re
from typing import Callable, Iterator

from selenium.common.exceptions import TimeoutException

from ._backend import Backend
from .request import Request


def _complete(request: Request) -> bool:
    """A request whose response (and body) has arrived, or that failed."""
    if request.error:
        return True
    response = request.response
    if response is None:
        return False
    return request._body_loaded or 300 <= response.status_code < 400 or response.status_code == 101


class InspectRequestsMixin:
    _netwire: Backend

    @property
    def requests(self) -> list[Request]:
        """Every captured request, oldest first."""
        return self._netwire.storage.all()

    @requests.deleter
    def requests(self) -> None:
        self._netwire.storage.clear()

    def iter_requests(self) -> Iterator[Request]:
        yield from self._netwire.storage.all()

    @property
    def last_request(self) -> Request | None:
        captured = self._netwire.storage.all()
        return captured[-1] if captured else None

    def wait_for_request(self, pat: str, timeout: float = 10) -> Request:
        """Wait until a request whose URL matches ``pat`` (a regex or substring)
        has its response, and return it."""
        pattern = re.compile(pat)
        found = self._netwire.storage.wait_for_latest(lambda r: bool(pattern.search(r.url)), _complete, timeout)
        if found is None:
            raise TimeoutException(f"Timed out after {timeout}s waiting for request matching {pat}")
        return found

    @property
    def scopes(self) -> list[str]:
        """Only capture requests whose URL matches one of these regexes."""
        return list(self._netwire.scopes)

    @scopes.setter
    def scopes(self, scopes: list[str]) -> None:
        self._netwire.scopes = list(scopes)

    @scopes.deleter
    def scopes(self) -> None:
        self._netwire.scopes = []

    @property
    def request_interceptor(self) -> Callable | None:
        return self._netwire.request_interceptor

    @request_interceptor.setter
    def request_interceptor(self, interceptor: Callable) -> None:
        self._netwire.request_interceptor = interceptor
        self._netwire.refresh_interception()

    @request_interceptor.deleter
    def request_interceptor(self) -> None:
        self._netwire.request_interceptor = None
        self._netwire.refresh_interception()

    @property
    def response_interceptor(self) -> Callable | None:
        return self._netwire.response_interceptor

    @response_interceptor.setter
    def response_interceptor(self, interceptor: Callable) -> None:
        self._netwire.response_interceptor = interceptor
        self._netwire.refresh_interception()

    @response_interceptor.deleter
    def response_interceptor(self) -> None:
        self._netwire.response_interceptor = None
        self._netwire.refresh_interception()

    @property
    def har(self) -> str:
        """The captured requests as a HAR 1.2 archive (a JSON string)."""
        from ._har import to_har

        return to_har(self._netwire.storage.all())

    @property
    def proxy(self) -> dict:
        """The upstream proxy settings, in selenium-wire's format."""
        return dict(self._netwire.config.proxy_settings)

    @proxy.setter
    def proxy(self, proxy: dict) -> None:
        """Switch the upstream proxy; ``{}`` connects directly.

        Needs the relay: create the driver with ``netwire_options={"relay": True}``
        (it is on already for SOCKS logins and custom_authorization).
        """
        from ._relay import Upstream

        config = self._netwire.config
        if config.relay is None:
            raise RuntimeError(
                "netwire: switching the proxy needs the relay; create the driver with "
                "netwire_options={'relay': True}"
            )
        url = (proxy or {}).get("https") or (proxy or {}).get("http")
        upstream = Upstream.from_url(url, proxy.get("custom_authorization")) if url else None
        config.relay.set_upstream(upstream)
        config.proxy_settings = dict(proxy or {})

    @proxy.deleter
    def proxy(self) -> None:
        self.proxy = {}

    def quit(self) -> None:
        backend = getattr(self, "_netwire", None)
        if backend is not None:
            backend.close()
        super().quit()
