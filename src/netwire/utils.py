"""Helpers kept for code written against ``seleniumwire.utils``."""

from __future__ import annotations

import gzip
import zlib


def decode(data: bytes, encoding: str | None) -> bytes:
    """Decompress ``data`` sent with the given Content-Encoding.

    netwire hands out bodies already decompressed, so code that still calls
    ``decode(response.body, response.headers.get('Content-Encoding'))`` gets
    the body back unchanged when it is not compressed.
    """
    encoding = (encoding or "identity").lower().strip()
    try:
        if encoding in ("gzip", "x-gzip"):
            return gzip.decompress(data)
        if encoding == "deflate":
            try:
                return zlib.decompress(data)
            except zlib.error:
                return zlib.decompress(data, -zlib.MAX_WBITS)
        if encoding == "br":
            try:
                import brotli  # type: ignore
            except ImportError:
                return data
            return brotli.decompress(data)
        if encoding == "zstd":
            try:
                import zstandard  # type: ignore
            except ImportError:
                return data
            return zstandard.ZstdDecompressor().decompress(data)
    except Exception:
        return data
    return data
