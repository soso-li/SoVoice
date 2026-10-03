from __future__ import annotations

from dataclasses import FrozenInstanceError
from inspect import signature

import pytest

from sovoice.bilibili_creator import (
    classify_bilibili_source,
    resolve_bilibili_creator,
)


def test_bilibili_source_classifier_covers_space_video_short_and_invalid_urls() -> None:
    space = classify_bilibili_source("https://space.bilibili.com/999999999999999999")
    assert space is not None
    assert (space.kind, space.creator_id, space.content_id) == (
        "space",
        "999999999999999999",
        "",
    )

    video = classify_bilibili_source(
        "https://www.bilibili.com/video/BV1PublicFixtureA"
    )
    assert video is not None
    assert (video.kind, video.creator_id, video.content_id) == (
        "video",
        "",
        "BV1PublicFixtureA",
    )

    short = classify_bilibili_source("https://b23.tv/reliable")
    assert short is not None
    assert short.kind == "video"
    assert short.content_id == ""

    invalid = classify_bilibili_source("https://www.bilibili.com/read/cv1")
    assert invalid is not None
    assert invalid.kind == "invalid"
    assert classify_bilibili_source("https://example.com/video/BV1PublicFixtureA") is None


def test_space_creator_identity_is_frozen_and_has_one_subscription_mapping() -> None:
    creator = resolve_bilibili_creator(
        "https://space.bilibili.com/999999999999999999",
        rsshub_base_url="http://127.0.0.1:1200/",
    )

    assert creator.subscription_fields() == {
        "platform": "bilibili",
        "creator_id": "999999999999999999",
        "creator_name": "",
        "creator_url": "https://space.bilibili.com/999999999999999999",
        "source_url": "https://space.bilibili.com/999999999999999999",
        "feed_url": "http://127.0.0.1:1200/bilibili/user/video/999999999999999999",
        "feed_kind": "rsshub_bilibili_user_video",
        "parser_version": "bilibili_creator_v1",
    }
    with pytest.raises(FrozenInstanceError):
        creator.feed_url = "https://changed.example/feed"  # type: ignore[misc]


def test_creator_resolver_has_no_feed_override_input() -> None:
    assert "feed_url_override" not in signature(resolve_bilibili_creator).parameters
