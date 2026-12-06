"""Read-only GETs pinned to one host: no cookies, no redirects, a timeout.

Every signal request goes through ``get_bytes`` (a body as sent: the NBA's injury report PDF)
or ``get_json`` over it. It refuses a URL on any other host before anything is sent, and it
never follows a redirect, so a response can't move it elsewhere.
"""

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit

__all__ = ["USER_AGENT", "SourceError", "Transport", "get_bytes", "get_json", "recording"]

USER_AGENT = "fantasy-lineups-agent"

# Sends one request and returns the body; raises urllib's errors or OSError.
Transport = Callable[[urllib.request.Request, float], bytes]


class SourceError(Exception):
    """A signal source could not be read. The message is short and safe to log; ``status``
    is the HTTP status when the server answered with an error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, "redirect refused", headers, fp)


# No HTTPCookieProcessor: nothing is stored or sent back. An empty ProxyHandler replaces
# urllib's default, which reads https_proxy and the macOS proxy settings, so every request
# connects to its pinned host itself.
def _build_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


_OPENER = _build_opener()


def _urlopen(req: urllib.request.Request, timeout_s: float) -> bytes:
    with _OPENER.open(req, timeout=timeout_s) as resp:
        return resp.read()


def recording(sink: Callable[[str, str], None], transport: Transport | None = None) -> Transport:
    """``transport`` (the network by default), telling ``sink`` the method and URL of each
    request before it is sent: the request log of a watch pass."""
    send = transport or _urlopen

    def record(req: urllib.request.Request, timeout_s: float) -> bytes:
        sink(req.get_method(), req.full_url)
        return send(req, timeout_s)

    return record


def _check_url(url: str, host: str) -> None:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != host
        or parts.port is not None
        or parts.username is not None  # "" for "https://:pw@host", so a password too
    ):
        raise SourceError(f"refused {parts.scheme}://{parts.hostname}: only https://{host}")


def get_bytes(
    url: str,
    *,
    host: str,
    timeout_s: float,
    retries: int = 0,
    headers: Mapping[str, str] | None = None,
    transport: Transport | None = None,
) -> bytes:
    """GET ``url`` from ``host`` and return the body as sent, or raise ``SourceError``.

    Retries only a timeout, a network error or a 5xx, at most ``retries`` times.
    """
    _check_url(url, host)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, **(headers or {})})
    send = transport or _urlopen
    attempt = 0
    while True:
        last = attempt >= retries
        try:
            return send(req, timeout_s)
        except urllib.error.HTTPError as e:
            if e.code < 500 or last:
                raise SourceError(f"HTTP {e.code}", status=e.code) from None
        # URLError, timeouts, a broken connection; a body cut short or a bad status line
        except (OSError, ValueError, http.client.HTTPException) as e:
            if last:
                raise SourceError(_describe(e)) from None
        attempt += 1


def get_json(
    url: str,
    *,
    host: str,
    timeout_s: float,
    retries: int = 0,
    headers: Mapping[str, str] | None = None,
    transport: Transport | None = None,
) -> Any:
    """GET ``url`` from ``host`` (``get_bytes``) and parse it as JSON, or raise
    ``SourceError``."""
    body = get_bytes(
        url, host=host, timeout_s=timeout_s, retries=retries, headers=headers, transport=transport
    )
    try:
        return json.loads(body)
    except ValueError:
        raise SourceError("response is not JSON") from None


def _describe(e: Exception) -> str:
    reason = e.reason if isinstance(e, urllib.error.URLError) else e
    if isinstance(reason, TimeoutError):
        return "timed out"
    return f"{type(reason).__name__}: {reason}"[:200]
