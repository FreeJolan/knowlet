"""Regression tests (2026-12 audit, AI-5): feed entries that carry only a
short description / summary must keep their text. trafilatura returns None
for such fragments, and the tag-strip fallback only ran when it raised."""

from __future__ import annotations

import httpx

from knowlet.core.mining import sources
from knowlet.core.mining.task import SourceSpec


def _route(monkeypatch, handler) -> None:
    def fake_handle_request(self, request: httpx.Request) -> httpx.Response:
        return handler(request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_handle_request)


_SHORT_RSS = b"""<?xml version="1.0"?>
<rss version="2.0"><channel><title>t</title><link>https://feeds.example/</link>
<item><title>Entry A</title><link>https://feeds.example/a</link><guid>g1</guid>
<description>&lt;p&gt;A short teaser about &lt;b&gt;new&lt;/b&gt; results &amp;amp; more.&lt;/p&gt;</description></item>
</channel></rss>"""


def test_feed_entry_with_only_a_short_description_keeps_its_text(monkeypatch) -> None:
    _route(
        monkeypatch,
        lambda req: httpx.Response(
            200, headers={"content-type": "application/rss+xml"}, content=_SHORT_RSS
        ),
    )
    items = sources.fetch_source(SourceSpec(type="rss", url="https://feeds.example/rss"))
    assert len(items) == 1
    assert items[0].content == "A short teaser about new results & more."


def test_entry_text_falls_back_when_extraction_finds_nothing() -> None:
    entry = {"summary": "<p>First line.</p><p>Second line.</p>"}
    text = sources._entry_text(entry)
    assert "First line." in text and "Second line." in text
    assert "<" not in text
