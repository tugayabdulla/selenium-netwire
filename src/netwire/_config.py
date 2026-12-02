"""selenium-wire's options, read into what netwire needs."""

from __future__ import annotations

import base64
import json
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
    def __init__(self, options: dict | None, relay_for_logins: bool = False) -> None:
        options = dict(options or {})
        # Firefox asks for a proxy login on its own background traffic before
        # netwire is attached, with a prompt that blocks the browser, so there
        # any proxy login goes through the relay.
        self._relay_for_logins = relay_for_logins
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
        if (scheme.startswith("socks") or self._relay_for_logins) and parts.username or proxy.get("custom_authorization"):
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

    def firefox_preferences(self) -> dict:
        """The same proxy settings as Firefox preferences."""
        if not self.proxy_server:
            return {}
        parts = urlsplit(self.proxy_server)
        scheme, host = parts.scheme, parts.hostname or ""
        port = parts.port or {"http": 80, "https": 443}.get(scheme, 1080)
        bypass = [h.strip() for h in (self.proxy_bypass or "").replace(",", ";").split(";") if h.strip()]
        # Like Chrome, Firefox never proxies localhost unless told to;
        # "<-loopback>" is Chrome's way of telling it.
        hijack_localhost = "<-loopback>" in bypass
        bypass = [h for h in bypass if h != "<-loopback>"]
        prefs: dict = {"network.proxy.allow_hijacking_localhost": True} if hijack_localhost else {}
        if scheme == "https":
            # Firefox only speaks TLS to a proxy when a PAC script says so.
            hosts = json.dumps([h.lstrip("*").lstrip(".") for h in bypass])
            pac = (
                "function FindProxyForURL(url, host) {"
                f" var bypass = {hosts};"
                " for (var i = 0; i < bypass.length; i++)"
                "  if (host == bypass[i] || dnsDomainIs(host, '.' + bypass[i])) return 'DIRECT';"
                f" return 'HTTPS {host}:{port}'; }}"
            )
            prefs.update({
                "network.proxy.type": 2,
                "network.proxy.autoconfig_url": "data:application/x-ns-proxy-autoconfig;base64,"
                + base64.b64encode(pac.encode()).decode(),
            })
            return prefs
        prefs.update({"network.proxy.type": 1, "network.proxy.no_proxies_on": ", ".join(bypass)})
        if scheme.startswith("socks"):
            prefs.update({
                "network.proxy.socks": host,
                "network.proxy.socks_port": port,
                "network.proxy.socks_version": 4 if scheme.startswith("socks4") else 5,
                "network.proxy.socks_remote_dns": not scheme.startswith("socks4"),
            })
        else:
            prefs.update({
                "network.proxy.http": host,
                "network.proxy.http_port": port,
                "network.proxy.ssl": host,
                "network.proxy.ssl_port": port,
            })
        return prefs

