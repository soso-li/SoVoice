from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen


_URL_IN_TEXT_RE = re.compile(r"(https?://[^\s<>'\"]+)")
_URL_TRAILING_PUNCT = ".,;:!?)]}\"'"
MAX_BILIBILI_RESPONSE_BYTES = 1024 * 1024


@dataclass(frozen=True)
class RemoteMediaIdentity:
    platform: str
    platform_content_id: str
    content_id: str
    canonical_url: str
    normalized_url: str
    page: int | None = None


def extract_url_from_text(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""

    match = _URL_IN_TEXT_RE.search(raw)
    if match:
        return match.group(1).rstrip(_URL_TRAILING_PUNCT)

    for part in raw.split():
        candidate = part.strip().rstrip(_URL_TRAILING_PUNCT)
        lower = candidate.lower()
        if lower.startswith("www.youtube.com/") or lower.startswith("youtube.com/"):
            return f"https://{candidate}"
        if lower.startswith("m.youtube.com/") or lower.startswith("music.youtube.com/"):
            return f"https://{candidate}"
        if lower.startswith("youtu.be/"):
            return f"https://{candidate}"
        if lower.startswith("www.bilibili.com/") or lower.startswith("bilibili.com/"):
            return f"https://{candidate}"
        if lower.startswith("b23.tv/"):
            return f"https://{candidate}"

    return raw


def looks_like_http_url(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def is_supported_remote_media_url(url: str) -> bool:
    parsed = urlparse(extract_url_from_text(url))
    if parsed.scheme in {"http", "https"} and parsed.hostname == "b23.tv":
        return bool(parsed.path.strip("/"))
    return parse_remote_media(url) is not None


def parse_remote_media(url: str) -> RemoteMediaIdentity | None:
    cleaned_url = extract_url_from_text(url)
    parsed = urlparse(cleaned_url)
    host = parsed.hostname.lower() if parsed.hostname else ""
    if parsed.scheme not in {"http", "https"} or not host:
        return None
    if host == "youtu.be":
        content_id = parsed.path.strip("/").split("/")[0]
        platform = "youtube"
    elif host in {"www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/watch":
            content_id = parse_qs(parsed.query).get("v", [""])[0]
        elif parsed.path.startswith(("/shorts/", "/live/", "/embed/")):
            parts = parsed.path.split("/")
            content_id = parts[2] if len(parts) >= 3 else ""
        else:
            content_id = ""
        platform = "youtube"
    elif host == "bilibili.com" or host.endswith(".bilibili.com"):
        match = re.search(r"/video/((?:BV|bv)[A-Za-z0-9]+|(?:av|AV)\d+)/?", parsed.path)
        if match:
            raw_id = match.group(1)
            content_id = (
                f"BV{raw_id[2:]}" if raw_id[:2].lower() == "bv" else f"av{raw_id[2:]}"
            )
            platform = "bilibili"
        else:
            return None
    else:
        return None
    if not content_id:
        return None

    if platform == "youtube":
        start_time = parse_qs(parsed.query).get("t", [None])[0]
        return RemoteMediaIdentity(
            platform=platform,
            platform_content_id=content_id,
            content_id=content_id,
            canonical_url=canonical_remote_media_url(platform, content_id),
            normalized_url=canonical_remote_media_url(
                platform,
                content_id,
                start_time=start_time,
            ),
        )

    page = bilibili_page(cleaned_url)
    canonical_url = canonical_remote_media_url(
        platform,
        content_id,
        page=str(page) if page > 1 else None,
    )
    return RemoteMediaIdentity(
        platform=platform,
        platform_content_id=content_id,
        content_id=f"{content_id}:p{page}" if page > 1 else content_id,
        canonical_url=canonical_url,
        normalized_url=canonical_url,
        page=page,
    )


def canonical_remote_media_url(
    platform: str,
    platform_content_id: str,
    *,
    start_time: str | None = None,
    page: str | None = None,
) -> str:
    if platform == "youtube":
        query = {"v": platform_content_id}
        if start_time:
            query["t"] = start_time
        return urlunparse(
            ("https", "www.youtube.com", "/watch", "", urlencode(query), "")
        )
    if platform == "bilibili":
        query = {"p": page} if page else {}
        return urlunparse(
            (
                "https",
                "www.bilibili.com",
                f"/video/{platform_content_id}/",
                "",
                urlencode(query),
                "",
            )
        )
    raise ValueError(f"unsupported media platform: {platform}")


def resolve_remote_media_url(url: str) -> str:
    resolved_url = extract_url_from_text(url)
    parsed = urlparse(resolved_url)
    if parsed.hostname == "b23.tv":
        with _open_bilibili_url(resolved_url) as response:
            resolved_url = str(response.geturl())

    identity = parse_remote_media(resolved_url)
    if identity is None:
        return resolved_url
    if identity.platform != "bilibili" or not identity.platform_content_id.startswith("av"):
        return resolved_url

    api_url = "https://api.bilibili.com/x/web-interface/view?" + urlencode(
        {"aid": identity.platform_content_id[2:]}
    )
    with _open_bilibili_url(api_url) as response:
        raw = response.read(MAX_BILIBILI_RESPONSE_BYTES + 1)
    if len(raw) > MAX_BILIBILI_RESPONSE_BYTES:
        raise ValueError("Bilibili av identity response exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("unable to resolve Bilibili av identity") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    bvid = str(data.get("bvid") or "") if isinstance(data, dict) else ""
    if not re.fullmatch(r"BV[A-Za-z0-9]+", bvid):
        raise ValueError("Bilibili av identity response did not include a valid BV id")
    return canonical_remote_media_url(
        "bilibili",
        bvid,
        page=str(identity.page) if identity.page and identity.page > 1 else None,
    )


def normalize_media_url(url: str) -> str:
    cleaned_url = extract_url_from_text(url)
    identity = parse_remote_media(cleaned_url)
    if identity is None:
        return cleaned_url
    return identity.normalized_url


def bilibili_page(url: str) -> int:
    value = parse_qs(urlparse(url).query).get("p", ["1"])[0]
    try:
        page = int(value)
    except ValueError:
        return 1
    return page if page > 0 else 1


def _open_bilibili_url(url: str) -> Any:
    request = Request(
        url,
        headers={"User-Agent": "SoVoice/0.1 (+local media inbox)"},
    )
    try:
        return urlopen(request, timeout=5)  # noqa: S310 - fixed Bilibili hosts only
    except OSError as exc:
        raise ValueError("unable to contact Bilibili") from exc
