"""Drop-in replacement for ``seleniumwire.webdriver``.

    from netwire import webdriver

    driver = webdriver.Chrome(seleniumwire_options={...})

Everything else in ``selenium.webdriver`` is re-exported unchanged.
"""

from __future__ import annotations

from selenium.webdriver import *  # noqa: F401,F403
from selenium.webdriver import Chrome as _Chrome
from selenium.webdriver import ChromeOptions
from selenium.webdriver import Edge as _Edge
from selenium.webdriver import EdgeOptions
from selenium.webdriver import Firefox as _Firefox
from selenium.webdriver import FirefoxOptions

from ._backend import Backend
from ._config import Config
from ._firefox import FirefoxBackend
from ._mixin import InspectRequestsMixin


def _prepare(kwargs: dict, options_class, seleniumwire_options, netwire_options) -> Config:
    config = Config({**(seleniumwire_options or {}), **(netwire_options or {})})
    config.start_relay()
    options = kwargs.get("options")
    if options is None:
        options = kwargs["options"] = options_class()
    for argument in config.browser_arguments():
        if argument not in options.arguments:
            options.add_argument(argument)
    return config


class Chrome(InspectRequestsMixin, _Chrome):
    """``selenium.webdriver.Chrome`` that captures and can modify network traffic."""

    def __init__(self, *args, seleniumwire_options: dict | None = None, netwire_options: dict | None = None, **kwargs):
        if args:
            kwargs.setdefault("options", args[0])
            args = args[1:]
        config = _prepare(kwargs, ChromeOptions, seleniumwire_options, netwire_options)
        super().__init__(*args, **kwargs)
        try:
            address = self.capabilities["goog:chromeOptions"]["debuggerAddress"]
            self._netwire = Backend(address, config)
        except Exception:
            if config.relay is not None:
                config.relay.close()
            super().quit()
            raise


class Edge(InspectRequestsMixin, _Edge):
    """``selenium.webdriver.Edge`` that captures and can modify network traffic."""

    def __init__(self, *args, seleniumwire_options: dict | None = None, netwire_options: dict | None = None, **kwargs):
        if args:
            kwargs.setdefault("options", args[0])
            args = args[1:]
        config = _prepare(kwargs, EdgeOptions, seleniumwire_options, netwire_options)
        super().__init__(*args, **kwargs)
        try:
            address = self.capabilities["ms:edgeOptions"]["debuggerAddress"]
            self._netwire = Backend(address, config)
        except Exception:
            if config.relay is not None:
                config.relay.close()
            super().quit()
            raise


class Firefox(InspectRequestsMixin, _Firefox):
    """``selenium.webdriver.Firefox`` that captures and can modify network traffic.

    Works over WebDriver BiDi. Differences from Chrome: websocket messages are
    not captured, and a response interceptor can replace a response's body but
    not read it.
    """

    def __init__(self, *args, seleniumwire_options: dict | None = None, netwire_options: dict | None = None, **kwargs):
        if args:
            kwargs.setdefault("options", args[0])
            args = args[1:]
        config = Config({**(seleniumwire_options or {}), **(netwire_options or {})}, relay_for_logins=True)
        config.start_relay()
        options = kwargs.get("options")
        if options is None:
            options = kwargs["options"] = FirefoxOptions()
        options.enable_bidi = True
        for name, value in config.firefox_preferences().items():
            options.set_preference(name, value)
        try:
            super().__init__(*args, **kwargs)
        except Exception:
            if config.relay is not None:
                config.relay.close()
            raise
        try:
            self._netwire = FirefoxBackend(self.capabilities["webSocketUrl"], config)
        except Exception:
            if config.relay is not None:
                config.relay.close()
            super().quit()
            raise
