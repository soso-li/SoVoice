from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import rss


@dataclass(frozen=True)
class CreatorIdentity:
    platform: str
    creator_id: str
    creator_name: str
    creator_url: str
    source_url: str
    feed_url: str
    feed_kind: str
    parser_version: str

    def subscription_fields(self) -> dict[str, str]:
        return {
            "platform": self.platform,
            "creator_id": self.creator_id,
            "creator_name": self.creator_name,
            "creator_url": self.creator_url,
            "source_url": self.source_url,
            "feed_url": self.feed_url,
            "feed_kind": self.feed_kind,
            "parser_version": self.parser_version,
        }


def new_creator_subscription(
    creator: CreatorIdentity,
    *,
    title: str,
    cutoff_at: str,
    ttl_minutes: int | None,
) -> dict[str, Any]:
    subscription = rss.new_subscription(
        feed_url=creator.feed_url,
        title=title,
        cutoff_at=cutoff_at,
        ttl_minutes=ttl_minutes,
    )
    subscription.update(creator.subscription_fields())
    subscription.update(
        {
            "creator_name": creator.creator_name or title,
            "feed_health": "unknown",
            "automatic_feed_resolution_failed": False,
            "feed_overridden": False,
            "auto_summarize": True,
            "status": "active",
        }
    )
    return subscription
