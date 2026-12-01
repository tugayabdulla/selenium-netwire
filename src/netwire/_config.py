"""selenium-wire's options, read into what netwire needs."""

from __future__ import annotations

import os
import warnings
from urllib.parse import unquote, urlsplit

# Options that only configured selenium-wire's own proxy. netwire has no proxy
# of its own, so they are accepted and ignored.
_NO_LONGER_NEEDED = {
    "addr",
    "port",
    "auto_config",
    "ca_cert",
    "ca_key",
    "verify_ssl",
    "suppress_connection_errors",
    "request_storage",
    "request_storage_base_dir",
    "disable_encoding",
    "mitm_http2",
    "standalone",
}

_KNOWN = _NO_LONGER_NEEDED | {
    "proxy",
    "exclude_hosts",
    "ignore_http_methods",
    "disable_capture",
    "request_storage_max_size",
    "enable_har",
    "relay",
}


class Config:
    def __init__(self, options: dict | None) -> None:
        options = dict(options or {})
        unknown = set(options) - _KNOWN
        if unknown:
            warnings.warn(f"netwire: unknown options ignored: {sorted(unknown)}", stacklevel=3)
        self.exclude_hosts: list[str] = list(options.get("exclude_hosts", []))
        self.ignore_http_methods: set[str] = {m.upper() for m in options.get("ignore_http_methods", ["OPTIONS"])}
        self.disable_capture: bool = bool(options.get("disable_capture", False))
        self.request_storage_max_size: int | None = options.get("request_storage_max_size")
        self.enable_har: bool = bool(options.get("enable_har", False))

        proxy = options.get("proxy")
        if proxy is None:
            proxy = self._proxy_from_env()
        self.proxy_server: str | None = None
        self.proxy_bypass: str | None = None
        self.proxy_credentials: tuple[str, str] | None = None
        # A local relay is used when Chrome cannot do the proxy part alone, or
        # when asked for, so the proxy can be switched later (driver.proxy).
        self.use_relay: bool = bool(options.get("relay", False))
        self.upstream = None
        self.relay = None
        self.proxy_settings: dict = dict(proxy or {})
        if proxy:
            self._read_proxy(proxy)

    @staticmethod
    def _proxy_from_env() -> dict:
        env = {k.lower(): v for k, v in os.environ.items() if k.lower() in ("http_proxy", "https_proxy", "no_proxy")}
        proxy = {}
        if env.get("https_proxy"):
            proxy["https"] = env["https_proxy"]
        if env.get("http_proxy"):
            proxy["http"] = env["http_proxy"]
        if proxy and env.get("no_proxy"):
            proxy["no_proxy"] = env["no_proxy"]
        return proxy

    def _read_proxy(self, proxy: dict) -> None:
        from ._relay import Upstream

        url = proxy.get("https") or proxy.get("http")
        if proxy.get("no_proxy"):
            self.proxy_bypass = ";".join(h.strip() for h in proxy["no_proxy"].split(",") if h.strip())
        if not url:
            return
        if proxy.get("http") and proxy.get("https") and urlsplit(proxy["http"]).netloc != urlsplit(proxy["https"]).netloc:
            warnings.warn("netwire: different http and https proxies are not supported; using the https one", stacklevel=4)
        parts = urlsplit(url)
        scheme = (parts.scheme or "http").lower()
        if scheme.startswith("socks") and parts.username or proxy.get("custom_authorization"):
            self.use_relay = True
        if self.use_relay:
            self.upstream = Upstream.from_url(url, proxy.get("custom_authorization"))
            return
        if scheme == "socks5h":
            scheme = "socks5"  # Chrome resolves names through SOCKS5 proxies already.
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        self.proxy_server = f"{scheme}://{host}" + (f":{parts.port}" if parts.port else "")
        if parts.username:
            self.proxy_credentials = (unquote(parts.username), unquote(parts.password or ""))

    def start_relay(self) -> None:
        if self.use_relay and self.relay is None:
            from ._relay import Relay

            self.relay = Relay(self.upstream)
            self.proxy_server = self.relay.address

    def browser_arguments(self) -> list[str]:
        args = []
        if self.proxy_server:
            args.append(f"--proxy-server={self.proxy_server}")
            if self.proxy_bypass:
                args.append(f"--proxy-bypass-list={self.proxy_bypass}")
        return args
