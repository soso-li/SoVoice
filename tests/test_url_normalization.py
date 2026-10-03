from __future__ import annotations

import pytest

from sovoice.download import urls
from sovoice.download.urls import normalize_media_url


def test_backend_normalizes_youtube_and_bilibili_urls() -> None:
    assert (
        normalize_media_url("https://youtu.be/abc123?t=42")
        == "https://www.youtube.com/watch?v=abc123&t=42"
    )
    assert (
        normalize_media_url("https://www.youtube.com/watch?v=abc123&list=WL&index=7")
        == "https://www.youtube.com/watch?v=abc123"
    )
    assert (
        normalize_media_url("https://www.bilibili.com/video/BV1PubFixtBB/?spm_id_from=333.788&p=2")
        == "https://www.bilibili.com/video/BV1PubFixtBB/?p=2"
    )


def test_bilibili_identity_response_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[int] = []
    body = b'{"data":{"bvid":"BV1PubFixtBB"}}'

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return body if size < 0 else body[:size]

    monkeypatch.setattr(urls, "MAX_BILIBILI_RESPONSE_BYTES", 8)
    monkeypatch.setattr(urls, "_open_bilibili_url", lambda _url: Response())

    with pytest.raises(ValueError, match="exceeds size limit"):
        urls.resolve_remote_media_url("https://www.bilibili.com/video/av1/")

    assert reads == [9]
