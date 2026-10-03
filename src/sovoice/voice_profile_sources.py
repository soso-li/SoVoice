from __future__ import annotations

from enum import StrEnum
import re
from typing import Any

from .strict_http_url import (
    MAX_STRICT_HTTP_URL_CHARS,
    validate_strict_http_url,
)


MAX_VOICE_SOURCE_URL_CHARS = MAX_STRICT_HTTP_URL_CHARS


class VoiceSourceKind(StrEnum):
    AI_VOICE_DESIGN = "ai_voice_design"
    MEDIA_INBOX = "media_inbox"
    SUBSCRIPTION_VIDEO = "subscription_video"
    WORKER_LOCAL = "worker_local"
    RELAY_UPLOAD = "relay_upload"
    DOWNLOAD_URL = "download_url"

    @property
    def needs_media_lookup(self) -> bool:
        return self in {self.MEDIA_INBOX, self.SUBSCRIPTION_VIDEO}

    @property
    def is_remote_download(self) -> bool:
        return self in {
            self.MEDIA_INBOX,
            self.SUBSCRIPTION_VIDEO,
            self.DOWNLOAD_URL,
        }

    @classmethod
    def from_source(cls, source: Any) -> VoiceSourceKind:
        if not isinstance(source, dict):
            raise ValueError("source must be an object")
        try:
            return cls(str(source.get("type") or "").strip().lower())
        except ValueError as exc:
            choices = ", ".join(item.value for item in cls)
            raise ValueError(f"source.type must be {choices}") from exc


def normalize_voice_source(source: Any) -> dict[str, Any]:
    kind = VoiceSourceKind.from_source(source)
    if kind is VoiceSourceKind.AI_VOICE_DESIGN:
        raise ValueError("ai_voice_design is reserved for system-created profiles")
    normalized: dict[str, Any] = {"type": kind.value}
    if kind.needs_media_lookup:
        normalized["media_id"] = _required_text(source.get("media_id"), "source.media_id")
        normalized["url"] = _http_url(source.get("url"), "source.url")
    elif kind is VoiceSourceKind.WORKER_LOCAL:
        if any(
            key in source for key in ("worker_id", "path", "filename", "sha256", "size")
        ):
            raise ValueError("worker_local source accepts only handoff_id")
        handoff_id = _required_text(source.get("handoff_id"), "source.handoff_id")
        if not re.fullmatch(r"[0-9a-f]{32}", handoff_id):
            raise ValueError("source.handoff_id is invalid")
        normalized["handoff_id"] = handoff_id
    elif kind is VoiceSourceKind.RELAY_UPLOAD:
        session_id = _required_text(source.get("session_id"), "source.session_id")
        if not re.fullmatch(r"[0-9a-f]{32}", session_id):
            raise ValueError("source.session_id is invalid")
        normalized["session_id"] = session_id
        for key in ("filename", "sha256"):
            if source.get(key):
                normalized[key] = str(source[key])
    else:
        normalized["url"] = _http_url(source.get("url"), "source.url")
    normalized["mixed_audio"] = bool(source.get("mixed_audio", False))
    return normalized


def public_voice_source(source: dict[str, Any] | None) -> dict[str, Any] | None:
    if source is None:
        return None
    public = dict(source)
    public.pop("_target_segments", None)
    public.pop("_speaker_candidates", None)
    if VoiceSourceKind.from_source(public) is VoiceSourceKind.WORKER_LOCAL:
        public.pop("path", None)
    return public


def _required_text(value: Any, name: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        raise ValueError(f"{name} is required")
    return normalized


def _http_url(value: Any, name: str) -> str:
    return validate_strict_http_url(value, name)
