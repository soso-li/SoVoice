from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from sovoice import rss
from sovoice import youtube_creator


RSSHUB_SAMPLE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>公开示例创作者 的 bilibili 空间</title>
    <ttl>5</ttl>
    <item>
      <title>New charger</title>
      <link>https://www.bilibili.com/video/BV1PublicFixtureA</link>
      <guid isPermaLink="false">https://www.bilibili.com/video/BV1PublicFixtureA</guid>
      <pubDate>Sun, 05 Jul 2026 15:41:52 GMT</pubDate>
      <description><![CDATA[<img src="https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg">]]></description>
    </item>
    <item>
      <title>Old router</title>
      <link>https://www.bilibili.com/video/BV1PublicFixtureB</link>
      <guid isPermaLink="false">https://www.bilibili.com/video/BV1PublicFixtureB</guid>
      <pubDate>Fri, 26 Jun 2026 16:16:59 GMT</pubDate>
    </item>
    <item>
      <title>Before cutoff</title>
      <link>https://www.bilibili.com/video/BV1PublicFixtureC</link>
      <guid isPermaLink="false">https://www.bilibili.com/video/BV1PublicFixtureC</guid>
      <pubDate>Mon, 22 Jun 2026 19:25:15 GMT</pubDate>
    </item>
  </channel>
</rss>
"""


@pytest.mark.parametrize(
    "feed_url",
    [
        "http://127.0.0.1:1200/bilibili/user/video/999999999999999999",
        "https://rsshub.example/feed?limit=20",
    ],
)
def test_validate_feed_url_accepts_valid_http_urls(feed_url: str) -> None:
    assert rss.validate_feed_url(feed_url) == feed_url


@pytest.mark.parametrize(
    "feed_url",
    [
        "http://user:secret@rsshub.example/feed",
        "https://rsshub.example/\nfeed",
        "http://rsshub.example:70000/feed",
        "http://:1200/feed",
    ],
)
def test_validate_feed_url_rejects_malformed_authorities(feed_url: str) -> None:
    with pytest.raises(ValueError):
        rss.validate_feed_url(feed_url)


def test_parse_rsshub_feed_and_cutoff() -> None:
    feed = rss.parse_feed_xml(RSSHUB_SAMPLE)

    assert feed["title"] == "公开示例创作者 的 bilibili 空间"
    assert feed["ttl_minutes"] == 5
    entries = feed["entries"]
    assert [entry["link"] for entry in entries] == [
        "https://www.bilibili.com/video/BV1PublicFixtureA",
        "https://www.bilibili.com/video/BV1PublicFixtureB",
        "https://www.bilibili.com/video/BV1PublicFixtureC",
    ]
    assert entries[0]["thumbnail_url"] == (
        "https://i0.hdslb.com/bfs/archive/watchlater-cover.jpg"
    )

    cutoff = rss.parse_datetime(rss.cutoff_from_date("2026-06-23"))
    selected = [
        entry
        for entry in entries
        if rss.parse_datetime(entry["published_at"]) >= cutoff
    ]
    assert [entry["link"] for entry in selected] == [
        "https://www.bilibili.com/video/BV1PublicFixtureA",
        "https://www.bilibili.com/video/BV1PublicFixtureB",
    ]


def test_parse_atom_feed() -> None:
    feed = rss.parse_feed_xml(
        """<feed xmlns="http://www.w3.org/2005/Atom">
          <title>Atom Videos</title>
          <entry>
            <id>tag:example.com,2026:1</id>
            <title>Atom Item</title>
            <link href="https://www.youtube.com/watch?v=abc123" />
            <updated>2026-07-01T01:02:03Z</updated>
          </entry>
        </feed>"""
    )

    assert feed["title"] == "Atom Videos"
    assert feed["entries"][0]["link"] == "https://www.youtube.com/watch?v=abc123"
    assert feed["entries"][0]["published_at"] == "2026-07-01T01:02:03+00:00"


def test_fetch_feed_xml_uses_certifi_for_https(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size: int = -1) -> bytes:
            return b"<rss />"

    def fake_context(*, cafile: str):
        return {"cafile": cafile}

    def fake_urlopen(req, **kwargs):
        calls.append((req.full_url, kwargs))
        return FakeResponse()

    monkeypatch.setattr(rss.certifi, "where", lambda: "/tmp/cacert.pem")
    monkeypatch.setattr(rss.ssl, "create_default_context", fake_context)
    monkeypatch.setattr(rss, "urlopen", fake_urlopen)

    assert rss.fetch_feed_xml("https://rsshub.example/bilibili/watchlater/1") == b"<rss />"
    assert calls[0][1]["context"] == {"cafile": "/tmp/cacert.pem"}


def test_fetch_feed_xml_keeps_http_simple(monkeypatch) -> None:
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size: int = -1) -> bytes:
            return b"<rss />"

    def fake_urlopen(req, **kwargs):
        calls.append(SimpleNamespace(url=req.full_url, kwargs=kwargs))
        return FakeResponse()

    monkeypatch.setattr(rss, "urlopen", fake_urlopen)

    assert rss.fetch_feed_xml("http://127.0.0.1:1200/bilibili/watchlater/1") == b"<rss />"
    assert "context" not in calls[0].kwargs


def test_fetch_feed_xml_rejects_response_over_limit(monkeypatch) -> None:
    reads: list[int] = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return b"12345"

    monkeypatch.setattr(rss, "MAX_FEED_BYTES", 4, raising=False)
    monkeypatch.setattr(rss, "urlopen", lambda *_args, **_kwargs: FakeResponse())

    with pytest.raises(ValueError, match="RSS feed exceeds size limit"):
        rss.fetch_feed_xml("http://127.0.0.1:1200/feed")

    assert reads == [5]


def test_due_respects_persisted_feed_retry_deadline() -> None:
    subscription = {
        "last_checked_at": "2026-07-13T00:00:00+00:00",
        "ttl_minutes": 1,
        "next_retry_at": "2026-07-13T00:10:00+00:00",
    }

    assert rss.due(
        subscription,
        now=datetime(2026, 7, 13, 0, 9, 59, tzinfo=UTC),
    ) is False
    assert rss.due(
        subscription,
        now=datetime(2026, 7, 13, 0, 10, tzinfo=UTC),
    ) is True


def test_resolve_youtube_creator_from_video_page(monkeypatch) -> None:
    source_url = "https://www.youtube.com/watch?v=video123"
    page = b"""<html><body>
      <script>{"compactVideoRenderer":{"channelId":"UCzzzzzzzzzzzzzzzzzzzzzz"}}</script>
      <script>{"videoDetails":{"videoId":"video123",
      "channelId":"UCabcdefghijklmnopqrstuv","author":"Reliable Creator"}}</script>
      </body></html>"""
    monkeypatch.setattr(
        youtube_creator,
        "fetch_youtube_creator_page",
        lambda url: page,
    )

    creator = youtube_creator.resolve_youtube_creator(source_url)

    assert creator.creator_id == "UCabcdefghijklmnopqrstuv"
    assert creator.creator_name == "Reliable Creator"
    assert creator.creator_url == "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"
    assert creator.feed_url == (
        "https://www.youtube.com/feeds/videos.xml?"
        "channel_id=UCabcdefghijklmnopqrstuv"
    )
    assert creator.source_url == source_url


def test_resolve_youtube_video_rejects_unowned_recommended_channel(monkeypatch) -> None:
    monkeypatch.setattr(
        youtube_creator,
        "fetch_youtube_creator_page",
        lambda _url: b'<script>{"channelId":"UCzzzzzzzzzzzzzzzzzzzzzz"}</script>',
    )

    with pytest.raises(ValueError, match="owner identity is missing or ambiguous"):
        youtube_creator.resolve_youtube_creator(
            "https://www.youtube.com/watch?v=video123"
        )


def test_resolve_youtube_channel_url_without_fetching_page(monkeypatch) -> None:
    monkeypatch.setattr(
        youtube_creator,
        "fetch_youtube_creator_page",
        lambda _url: (_ for _ in ()).throw(AssertionError("page fetch is unnecessary")),
        raising=False,
    )

    creator = youtube_creator.resolve_youtube_creator(
        "https://www.youtube.com/channel/UCabcdefghijklmnopqrstuv"
    )

    assert creator.creator_id == "UCabcdefghijklmnopqrstuv"
    assert creator.creator_name == ""
    assert creator.feed_url.endswith(
        "channel_id=UCabcdefghijklmnopqrstuv"
    )
