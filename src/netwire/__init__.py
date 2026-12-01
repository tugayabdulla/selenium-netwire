"""Capture and modify the browser's network traffic in Selenium.

A drop-in successor to selenium-wire, built on the browser's DevTools protocol
instead of a man-in-the-middle proxy::

    from netwire import webdriver

    driver = webdriver.Chrome()
    driver.get("https://example.com")
    for request in driver.requests:
        print(request.method, request.url, request.response.status_code)
"""

from .request import HTTPHeaders, Request, Response, WebSocketMessage

__version__ = "0.1.0.dev0"
__all__ = ["HTTPHeaders", "Request", "Response", "WebSocketMessage", "__version__"]
