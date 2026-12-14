"""Regression tests for the URL / feed fetch layer (2026-12 audit).

AI-4: the download cap must count decoded bytes (gzip / brotli bombs).
AI-11: SSRF blocklist gaps (CGNAT, NAT64 / 6to4 embedded IPv4, fec0::/10).

Network is faked at ``httpx.HTTPTransport.handle_request`` so the real
httpx client machinery (hooks, redirects, decoding) still runs.
"""

from __future__ import annotations

import gzip

import httpx
import pytest

from knowlet.core import url_capture
from knowlet.core.url_capture import ResponseTooLargeError, fetch_bounded


def _route(monkeypatch, handler) -> None:
    def fake_handle_request(self, request: httpx.Request) -> httpx.Response:
        return handler(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle_request)


def _fetch(url: str, max_bytes: int) -> httpx.Response:
    return fetch_bounded(
        url,
        headers={},
        timeout=5.0,
        max_bytes=max_bytes,
        max_seconds=10.0,
        block_private=False,
    )


# ------------------------------------------------------------ AI-4


def test_gzip_bomb_is_stopped_by_the_decoded_size_cap(monkeypatch) -> None:
    bomb = gzip.compress(b"\0" * (8 * 1024 * 1024))
    assert len(bomb) < 64 * 1024
    _route(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            headers={"content-type": "text/html", "content-encoding": "gzip"},
            content=bomb,
        ),
    )
    with pytest.raises(ResponseTooLargeError):
        _fetch("https://bomb.example/", max_bytes=1024 * 1024)


def test_small_gzip_body_is_decoded_normally(monkeypatch) -> None:
    html = "<html><head><title>Ok</title></head><body>héllo</body></html>"
    _route(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            headers={
                "content-type": "text/html; charset=utf-8",
                "content-encoding": "gzip",
            },
            content=gzip.compress(html.encode("utf-8")),
        ),
    )
    r = _fetch("https://ok.example/page", max_bytes=1024 * 1024)
    assert r.text == html
    assert r.content == html.encode("utf-8")
    assert str(r.url) == "https://ok.example/page"


# ------------------------------------------------------------ AI-11


@pytest.mark.parametrize(
    "addr",
    [
        "100.64.0.1",  # CGNAT / Tailscale
        "100.127.255.254",
        "64:ff9b::7f00:1",  # NAT64 -> 127.0.0.1
        "64:ff9b::a9fe:a9fe",  # NAT64 -> 169.254.169.254
        "64:ff9b::c0a8:101",  # NAT64 -> 192.168.1.1
        "2002:7f00:1::1",  # 6to4 -> 127.0.0.1
        "2002:a00:1::",  # 6to4 -> 10.0.0.1
        "fec0::1",  # deprecated site-local
    ],
)
def test_internal_addresses_hidden_in_ipv6_or_cgnat_are_blocked(addr: str) -> None:
    assert url_capture._is_blocked_ip(addr)


@pytest.mark.parametrize(
    "addr",
    [
        "93.184.216.34",
        "64:ff9b::5db8:d822",  # NAT64 -> 93.184.216.34
        "2002:5db8:d822::1",  # 6to4 -> 93.184.216.34
        "198.18.0.1",  # fake-ip proxy range must stay reachable
        "100.63.255.255",
        "100.128.0.1",
    ],
)
def test_public_addresses_stay_allowed(addr: str) -> None:
    assert not url_capture._is_blocked_ip(addr)
