from __future__ import annotations

import json
import re
import ssl
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import certifi

from .creator import CreatorIdentity


MAX_CREATOR_PAGE_BYTES = 4 * 1024 * 1024
PARSER_VERSION = "youtube_creator_v1"
YOUTUBE_HOSTS = frozenset(
    {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
        "music.youtube.com",
        "youtu.be",
    }
)
_CHANNEL_ID_RE = re.compile(r"UC[A-Za-z0-9_-]{22}")


def is_youtube_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and str(
        parsed.hostname or ""
    ).lower() in YOUTUBE_HOSTS


def fetch_youtube_creator_page(url: str, *, timeout: float = 15.0) -> bytes:
    source_url = str(url or "").strip()
    if not is_youtube_url(source_url):
        raise ValueError("source_url must be a YouTube creator or video URL")
    req = Request(
        source_url,
        headers={
            "User-Agent": "SoVoice Creator Resolver/1.0",
            "Accept": "text/html,application/xhtml+xml",
        },
    )
    parsed = urlparse(source_url)
    kwargs: dict[str, Any] = {"timeout": timeout}
    if parsed.scheme == "https":
        kwargs["context"] = ssl.create_default_context(cafile=certifi.where())
    with urlopen(req, **kwargs) as resp:  # noqa: S310 - hosts are validated above.
        final_url = (
            str(resp.geturl())
            if callable(getattr(resp, "geturl", None))
            else source_url
        )
        if not is_youtube_url(final_url):
            raise ValueError("YouTube creator lookup redirected to an unsupported host")
        data = resp.read(MAX_CREATOR_PAGE_BYTES + 1)
    if len(data) > MAX_CREATOR_PAGE_BYTES:
        raise ValueError("YouTube creator page exceeds size limit")
    return data


def resolve_youtube_creator(source_url: str) -> CreatorIdentity:
    source_url = str(source_url or "").strip()
    if not is_youtube_url(source_url):
        raise ValueError("source_url must be a YouTube creator or video URL")
    parsed = urlparse(source_url)
    host = str(parsed.hostname or "").lower()
    path_parts = [part for part in parsed.path.split("/") if part]
    channel_id = _direct_channel_id(host, path_parts)
    creator_name = ""
    if not channel_id:
        if not _is_creator_or_video_url(parsed, host, path_parts):
            raise ValueError("source_url must identify a YouTube creator or video")
        try:
            page = fetch_youtube_creator_page(source_url).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("YouTube creator page is not valid UTF-8") from exc
        channel_id, creator_name = _owner_identity(page)
    if not channel_id:
        raise ValueError("YouTube creator owner identity is missing or ambiguous")
    creator_url = f"https://www.youtube.com/channel/{channel_id}"
    return CreatorIdentity(
        platform="youtube",
        creator_id=channel_id,
        creator_name=creator_name,
        creator_url=creator_url,
        source_url=source_url,
        feed_url="https://www.youtube.com/feeds/videos.xml?"
        + urlencode({"channel_id": channel_id}),
        feed_kind="youtube_atom",
        parser_version=PARSER_VERSION,
    )


def _direct_channel_id(host: str, path_parts: list[str]) -> str:
    if host == "youtu.be" or len(path_parts) != 2 or path_parts[0] != "channel":
        return ""
    candidate = path_parts[1]
    return candidate if _CHANNEL_ID_RE.fullmatch(candidate) else ""


def _is_creator_or_video_url(parsed: Any, host: str, path_parts: list[str]) -> bool:
    if host == "youtu.be":
        return bool(path_parts and path_parts[0])
    is_video = (
        parsed.path == "/watch" and bool(parse_qs(parsed.query).get("v", [""])[0])
    ) or (len(path_parts) >= 2 and path_parts[0] in {"shorts", "live", "embed"})
    is_creator = bool(path_parts) and (
        path_parts[0].startswith("@") or path_parts[0] in {"channel", "c", "user"}
    )
    return is_video or is_creator


def _owner_identity(page: str) -> tuple[str, str]:
    video_details = _embedded_object(page, "videoDetails")
    if video_details is not None:
        channel_id = str(video_details.get("channelId") or "")
        if _CHANNEL_ID_RE.fullmatch(channel_id):
            return channel_id, str(video_details.get("author") or "").strip()

    channel_metadata = _embedded_object(page, "channelMetadataRenderer")
    if channel_metadata is not None:
        channel_id = str(channel_metadata.get("externalId") or "")
        if _CHANNEL_ID_RE.fullmatch(channel_id):
            return channel_id, str(channel_metadata.get("title") or "").strip()

    canonical = re.search(
        r'<link\b(?=[^>]*\brel=["\']canonical["\'])(?=[^>]*\bhref=["\']([^"\']+)["\'])[^>]*>',
        page,
        flags=re.IGNORECASE,
    )
    if canonical is not None:
        parsed = urlparse(canonical.group(1))
        parts = [part for part in parsed.path.split("/") if part]
        channel_id = _direct_channel_id(str(parsed.hostname or "").lower(), parts)
        if channel_id:
            return channel_id, ""
    return "", ""


def _embedded_object(page: str, key: str) -> dict[str, Any] | None:
    marker = f'"{key}"'
    start = page.find(marker)
    while start >= 0:
        colon = page.find(":", start + len(marker))
        if colon < 0:
            return None
        payload = page[colon + 1 :].lstrip()
        try:
            value, _ = json.JSONDecoder().raw_decode(payload)
        except json.JSONDecodeError:
            start = page.find(marker, start + len(marker))
            continue
        return value if isinstance(value, dict) else None
    return None
