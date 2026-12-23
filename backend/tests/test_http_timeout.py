"""A dead connection must not freeze the bot."""
from __future__ import annotations

import socket
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from app.core import http


def test_a_server_that_never_answers_times_out(monkeypatch):
    monkeypatch.setattr(http, "_READ_SECONDS", 0.2)
    monkeypatch.setattr(http, "_RETRY", http.Retry(total=0))
    server = socket.create_server(("127.0.0.1", 0))
    threading.Thread(target=lambda: [server.accept() for _ in range(2)], daemon=True).start()
    client = SimpleNamespace(_session=requests.Session())
    http.harden_alpaca_client(client)
    started = time.monotonic()
    with pytest.raises(requests.RequestException):
        client._session.get(f"http://127.0.0.1:{server.getsockname()[1]}/")
    assert time.monotonic() - started < 3
    server.close()


def test_orders_get_longer_and_an_explicit_limit_wins(monkeypatch):
    seen = []
    monkeypatch.setattr(http.HTTPAdapter, "send", lambda self, request, *a, timeout=None, **k: seen.append(timeout))
    adapter = http._TimeoutAdapter()
    adapter.send(SimpleNamespace(method="GET"))
    adapter.send(SimpleNamespace(method="POST"))
    adapter.send(SimpleNamespace(method="GET"), timeout=3)
    assert seen == [(5, 20), (5, 60), 3]
