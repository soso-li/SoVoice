from __future__ import annotations

from dataclasses import dataclass
import json
import re
import ssl
from typing import Any, Literal
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

import certifi

from .creator import CreatorIdentity
from .rss import validate_feed_url


MAX_METADATA_BYTES = 1024 * 1024
PARSER_VERSION = "bilibili_creator_v1"
_VIDEO_RE = re.compile(r"/video/((?:BV|bv)[A-Za-z0-9]+|(?:av|AV)\d+)/?")


@dataclass(frozen=True)
class BilibiliSource:
    source_url: str
    kind: Literal["space", "video", "invalid"]
    creator_id: str = ""
    content_id: str = ""


def classify_bilibili_source(source_url: str) -> BilibiliSource | None:
    source_url = str(source_url or "").strip()
    parsed = urlparse(source_url)
    host = str(parsed.hostname or "").lower()
    if parsed.scheme not in {"http", "https"}:
        return None
    if host == "space.bilibili.com":
        match = re.fullmatch(r"/(\d+)/?", parsed.path)
        return BilibiliSource(
            source_url,
            "space" if match is not None else "invalid",
            creator_id=match.group(1) if match is not None else "",
        )
    if host == "b23.tv":
        return BilibiliSource(
            source_url,
            "video" if parsed.path.strip("/") else "invalid",
        )
    if host == "bilibili.com" or host.endswith(".bilibili.com"):
        match = _VIDEO_RE.fullmatch(parsed.path)
        content_id = match.group(1) if match is not None else ""
        if content_id[:2].lower() == "bv":
            content_id = f"BV{content_id[2:]}"
        elif content_id[:2].lower() == "av":
            content_id = f"av{content_id[2:]}"
        return BilibiliSource(
            source_url,
            "video" if content_id else "invalid",
            content_id=content_id,
        )
    return None


def resolve_bilibili_creator(
    source_url: str,
    *,
    rsshub_base_url: str,
) -> CreatorIdentity:
    source = classify_bilibili_source(source_url)
    if source is None or source.kind == "invalid":
        raise ValueError("source_url must be a Bilibili creator or video URL")
    creator_id = source.creator_id
    creator_name = ""
    if source.kind == "video":
        resolved = _resolve_video_source(source)
        creator_id, creator_name = _fetch_video_owner(resolved)
    if not creator_id.isdigit() or int(creator_id) <= 0:
        raise ValueError("Bilibili creator identity could not be resolved")
    base = validate_feed_url(rsshub_base_url).rstrip("/")
    return CreatorIdentity(
        platform="bilibili",
        creator_id=creator_id,
        creator_name=creator_name,
        creator_url=f"https://space.bilibili.com/{creator_id}",
        source_url=source.source_url,
        feed_url=f"{base}/bilibili/user/video/{creator_id}",
        feed_kind="rsshub_bilibili_user_video",
        parser_version=PARSER_VERSION,
    )


def _resolve_video_source(source: BilibiliSource) -> BilibiliSource:
    if source.content_id:
        return source
    request = Request(
        source.source_url,
        headers={"User-Agent": "SoVoice Creator Resolver/1.0"},
    )
    kwargs: dict[str, Any] = {"timeout": 10.0}
    if urlparse(source.source_url).scheme == "https":
        kwargs["context"] = ssl.create_default_context(cafile=certifi.where())
    with urlopen(request, **kwargs) as response:  # noqa: S310 - Bilibili hosts only.
        resolved_url = str(response.geturl())
    resolved = classify_bilibili_source(resolved_url)
    if resolved is None or resolved.kind != "video" or not resolved.content_id:
        raise ValueError("Bilibili video redirect did not resolve to a video")
    return resolved


def _fetch_video_owner(source: BilibiliSource) -> tuple[str, str]:
    query = (
        {"bvid": source.content_id}
        if source.content_id.startswith("BV")
        else {"aid": source.content_id[2:]}
    )
    api_url = "https://api.bilibili.com/x/web-interface/view?" + urlencode(query)
    request = Request(
        api_url,
        headers={"User-Agent": "SoVoice Creator Resolver/1.0"},
    )
    context = ssl.create_default_context(cafile=certifi.where())
    with urlopen(request, timeout=10.0, context=context) as response:  # noqa: S310
        raw = response.read(MAX_METADATA_BYTES + 1)
    if len(raw) > MAX_METADATA_BYTES:
        raise ValueError("Bilibili metadata response exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Bilibili metadata response is invalid") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    owner = data.get("owner") if isinstance(data, dict) else None
    code = payload.get("code") if isinstance(payload, dict) else None
    if code not in {None, 0} or not isinstance(owner, dict):
        raise ValueError("Bilibili metadata response did not include video owner")
    return str(owner.get("mid") or "").strip(), str(owner.get("name") or "").strip()
