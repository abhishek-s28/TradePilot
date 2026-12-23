"""Shared HTTP transport tuning for Alpaca SDK clients.

Alpaca's edge closes idle keep-alive connections; the next request that reuses
a pooled connection then fails immediately with
``RemoteDisconnected('Remote end closed connection without response')``.
Mounting a urllib3 retry policy makes the underlying session transparently
retry on a fresh connection for idempotent HTTP methods (GET/DELETE/PUT/...).
POST is intentionally left out of urllib3's default allowed methods, so a
dropped connection during order submission is never silently retried into a
duplicate order.

alpaca-py also sends requests without a time limit. A connection that died while
the Mac slept then never answers, and the scan loop waits for it forever, as it
did on 23 December. The adapter adds a limit to every request.
"""
from __future__ import annotations

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

_RETRY = Retry(
    total=3,
    connect=3,
    read=3,
    backoff_factor=0.5,
    status_forcelist=(429, 500, 502, 503, 504),
)


_CONNECT_SECONDS = 5
_READ_SECONDS = 20
_ORDER_READ_SECONDS = 60                    # giving up early would leave an order's fate unknown


class _TimeoutAdapter(HTTPAdapter):
    def send(self, request, *args, timeout=None, **kwargs):
        if timeout is None:
            read = _ORDER_READ_SECONDS if request.method == "POST" else _READ_SECONDS
            timeout = (_CONNECT_SECONDS, read)
        return super().send(request, *args, timeout=timeout, **kwargs)


def harden_alpaca_client(client) -> None:
    """Mount an adapter with retries and time limits on an alpaca-py client's session."""
    session = getattr(client, "_session", None)
    if session is None:
        return
    adapter = _TimeoutAdapter(max_retries=_RETRY)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
