"""HAR 1.2 export of captured requests (http://www.softwareishard.com/blog/har-12-spec/)."""

from __future__ import annotations

import base64
import json
from datetime import timezone
from urllib.parse import parse_qsl

from . import __version__
from .request import Request


def _headers(headers) -> list[dict]:
    return [{"name": k, "value": v} for k, v in headers.items()]


def _content(body: bytes, mime_type: str) -> dict:
    content = {"size": len(body), "mimeType": mime_type}
    if not body:
        return content
    try:
        content["text"] = body.decode("utf-8")
    except UnicodeDecodeError:
        content["text"] = base64.b64encode(body).decode()
        content["encoding"] = "base64"
    return content


def _entry(request: Request) -> dict:
    started = request.date.astimezone(timezone.utc) if request.date.tzinfo else request.date.astimezone()
    entry_request = {
        "method": request.method,
        "url": request.url,
        "httpVersion": "HTTP/1.1",
        "cookies": [],
        "headers": _headers(request.headers),
        "queryString": [{"name": k, "value": v} for k, v in parse_qsl(request.querystring, keep_blank_values=True)],
        "headersSize": -1,
        "bodySize": len(request.body),
    }
    if request.body:
        entry_request["postData"] = {
            "mimeType": request.headers.get("Content-Type") or "",
            "text": request.body.decode("utf-8", "replace"),
        }
    response = request.response
    if response is not None:
        entry_response = {
            "status": response.status_code,
            "statusText": response.reason,
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": _headers(response.headers),
            "content": _content(response.body, response.headers.get("Content-Type") or ""),
            "redirectURL": response.headers.get("Location") or "",
            "headersSize": -1,
            "bodySize": len(response.body),
        }
        elapsed = max((response.date - request.date).total_seconds() * 1000, 0)
    else:
        entry_response = {
            "status": 0,
            "statusText": request.error or "",
            "httpVersion": "",
            "cookies": [],
            "headers": [],
            "content": {"size": 0, "mimeType": ""},
            "redirectURL": "",
            "headersSize": -1,
            "bodySize": -1,
        }
        elapsed = 0
    return {
        "startedDateTime": started.isoformat(),
        "time": elapsed,
        "request": entry_request,
        "response": entry_response,
        "cache": {},
        "timings": {"send": 0, "wait": elapsed, "receive": 0},
    }


def to_har(requests: list[Request]) -> str:
    har = {
        "log": {
            "version": "1.2",
            "creator": {"name": "selenium-netwire", "version": __version__},
            "entries": [_entry(r) for r in requests if r.method and not r.url.startswith(("ws:", "wss:"))],
        }
    }
    return json.dumps(har, indent=2)
