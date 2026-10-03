from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
import re
import ssl
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from uuid import uuid4
import xml.etree.ElementTree as ET

import certifi

from .strict_http_url import validate_strict_http_url


DEFAULT_TTL_MINUTES = 15
MAX_FEED_BACKOFF_MINUTES = 24 * 60
MAX_FEED_BYTES = 8 * 1024 * 1024
_IMAGE_SRC_RE = re.compile(r'<img\b[^>]*\bsrc\s*=\s*["\']([^"\']+)["\']', re.IGNORECASE)


def utcnow() -> datetime:
    return datetime.now(UTC)


def utc_iso(value: datetime | None = None) -> str:
    dt = value or utcnow()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def cutoff_from_date(value: str) -> str:
    day = date.fromisoformat(str(value or "").strip())
    return datetime(day.year, day.month, day.day, tzinfo=UTC).isoformat()


def parse_datetime(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def fetch_feed_xml(url: str, *, timeout: float = 15.0) -> bytes:
    feed_url = str(url)
    req = Request(
        feed_url,
        headers={
            "User-Agent": "SoVoice RSS/1.0",
            "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml;q=0.9, */*;q=0.1",
        },
    )
    kwargs: dict[str, Any] = {"timeout": timeout}
    if urlparse(feed_url).scheme == "https":
        kwargs["context"] = ssl.create_default_context(cafile=certifi.where())
    with urlopen(req, **kwargs) as resp:  # noqa: S310 - user-provided local RSS URLs are expected.
        data = resp.read(MAX_FEED_BYTES + 1)
    if len(data) > MAX_FEED_BYTES:
        raise ValueError("RSS feed exceeds size limit")
    return data


def validate_feed_url(feed_url: str) -> str:
    return validate_strict_http_url(feed_url, "feed_url")


def parse_feed_xml(raw: bytes | str) -> dict[str, Any]:
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"invalid RSS XML: {exc}") from exc

    root_name = _name(root.tag)
    if root_name == "rss":
        channel = _first_child(root, "channel")
        if channel is None:
            raise ValueError("RSS channel is missing")
        return {
            "title": _child_text(channel, "title"),
            "ttl_minutes": _positive_int(_child_text(channel, "ttl")) or DEFAULT_TTL_MINUTES,
            "entries": [_rss_item(item) for item in _children(channel, "item")],
        }
    if root_name == "feed":
        return {
            "title": _child_text(root, "title"),
            "ttl_minutes": DEFAULT_TTL_MINUTES,
            "entries": [_atom_entry(entry) for entry in _children(root, "entry")],
        }
    raise ValueError(f"unsupported feed root: {root_name}")


def due(subscription: dict[str, Any], *, now: datetime | None = None) -> bool:
    retry_at = parse_datetime(subscription.get("next_retry_at"))
    if retry_at is not None:
        return (now or utcnow()) >= retry_at
    checked_at = parse_datetime(subscription.get("last_checked_at"))
    if checked_at is None:
        return True
    ttl = _positive_int(subscription.get("ttl_minutes")) or DEFAULT_TTL_MINUTES
    return (now or utcnow()) >= checked_at + timedelta(minutes=ttl)


def backoff_retry_at(
    consecutive_failure_count: int,
    ttl_minutes: int | None,
    *,
    now: datetime | None = None,
) -> str:
    failures = max(1, int(consecutive_failure_count))
    ttl = _positive_int(ttl_minutes) or DEFAULT_TTL_MINUTES
    multiplier = 2 ** min(failures - 1, 16)
    delay_minutes = min(ttl * multiplier, MAX_FEED_BACKOFF_MINUTES)
    return utc_iso((now or utcnow()) + timedelta(minutes=delay_minutes))


def new_subscription(
    *,
    feed_url: str,
    title: str,
    cutoff_at: str,
    ttl_minutes: int | None,
) -> dict[str, Any]:
    now = utc_iso()
    subscription = {
        "id": f"rss_{uuid4().hex[:10]}",
        "feed_url": feed_url,
        "title": title or feed_url,
        "created_at": now,
        "cutoff_at": cutoff_at,
        "last_checked_at": None,
        "last_error": None,
        "consecutive_failure_count": 0,
        "next_retry_at": None,
        "ttl_minutes": ttl_minutes or DEFAULT_TTL_MINUTES,
        "seen_ids": [],
        "last_result": None,
    }
    return subscription


def _name(tag: str) -> str:
    return str(tag).rsplit("}", 1)[-1]


def _children(node: ET.Element, name: str) -> list[ET.Element]:
    return [child for child in list(node) if _name(child.tag) == name]


def _first_child(node: ET.Element, name: str) -> ET.Element | None:
    for child in list(node):
        if _name(child.tag) == name:
            return child
    return None


def _child_text(node: ET.Element, name: str) -> str:
    child = _first_child(node, name)
    return "".join(child.itertext()).strip() if child is not None else ""


def _positive_int(value: Any) -> int | None:
    try:
        parsed = int(str(value or "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _rss_item(item: ET.Element) -> dict[str, Any]:
    pub_date = _child_text(item, "pubDate")
    published = parse_datetime(pub_date)
    thumbnail_url = None
    match = _IMAGE_SRC_RE.search(_child_text(item, "description"))
    if match is not None:
        try:
            thumbnail_url = validate_strict_http_url(match.group(1), "thumbnail_url")
        except ValueError:
            pass
    return {
        "id": _child_text(item, "guid") or _child_text(item, "link"),
        "title": _child_text(item, "title"),
        "link": _child_text(item, "link") or _child_text(item, "guid"),
        "published_at": utc_iso(published) if published else None,
        "thumbnail_url": thumbnail_url,
    }


def _atom_entry(entry: ET.Element) -> dict[str, Any]:
    published = _child_text(entry, "published") or _child_text(entry, "updated")
    published_at = parse_datetime(published)
    link = _atom_link(entry)
    return {
        "id": _child_text(entry, "id") or link,
        "title": _child_text(entry, "title"),
        "link": link or _child_text(entry, "id"),
        "published_at": utc_iso(published_at) if published_at else None,
    }


def _atom_link(entry: ET.Element) -> str:
    fallback = ""
    for child in _children(entry, "link"):
        href = str(child.attrib.get("href") or "").strip()
        if not href:
            continue
        if not fallback:
            fallback = href
        rel = str(child.attrib.get("rel") or "alternate").strip()
        if rel in {"alternate", ""}:
            return href
    return fallback
