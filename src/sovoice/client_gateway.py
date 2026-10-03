from __future__ import annotations

from typing import Any


SUMMARY_KINDS = ("retelling", "standard", "chapter")


def media_list(media: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # MediaStore supplies newest-first order; stable partition preserves it in each group.
    items = [media_list_item(item) for item in media]
    return sorted(
        items,
        key=lambda item: not (
            item["completed_at"] is None and item["state"] == "needs_attention"
        ),
    )


def media_list_item(media: dict[str, Any]) -> dict[str, Any]:
    projection = media["client_projection"]
    transcript_available = bool(projection["transcript"]["available"])
    available_results = ["transcript"] if transcript_available else []
    for kind in SUMMARY_KINDS:
        if projection["summaries"][kind]["available"]:
            available_results.append(kind)
    attention = _attention(media.get("attention"), media.get("discoveries"))
    allowed_actions = []
    if transcript_available:
        for kind in SUMMARY_KINDS:
            if _summary_status(projection["summaries"][kind]["status"]) in {
                "not_requested",
                "available",
                "failed",
            }:
                allowed_actions.append(f"request_{kind}")
    recovery_action = (attention or {}).get("recovery_action")
    if media.get("retry_available") and (
        recovery_action is None or recovery_action["action"] == "retry"
    ):
        allowed_actions.append("retry")
    if media.get("completed_at") is None:
        allowed_actions.append("complete")
    else:
        allowed_actions.append("uncomplete")
    return {
        "media_id": str(media["media_id"]),
        "title": str(
            media.get("title")
            or (
                media.get("normalized_url")
                if str(media.get("platform") or "") in {"youtube", "bilibili"}
                else "Uploaded media"
            )
        ),
        "creator": _optional_text(media.get("creator")),
        "thumbnail_url": _optional_text(media.get("thumbnail_url")),
        "published_at": _optional_text(media.get("published_at")),
        "duration_seconds": _duration(media.get("duration_seconds")),
        "source": _source(media),
        "state": _state(media.get("inbox_status")),
        "completed_at": _optional_text(media.get("completed_at")),
        "available_results": available_results,
        "attention": attention,
        "allowed_actions": allowed_actions,
        "created_at": str(media["created_at"]),
        "updated_at": str(media["updated_at"]),
    }


def media_detail(detail: dict[str, Any]) -> dict[str, Any]:
    media = detail["media"]
    projection = detail["client_projection"]
    current_summaries = {
        str(summary["summary_kind"]): summary
        for summary in detail["summaries"]
        if summary["is_current"] and summary["summary_kind"] in SUMMARY_KINDS
    }
    summaries = []
    for kind in SUMMARY_KINDS:
        current = current_summaries.get(kind)
        status = _summary_status(projection["summaries"][kind]["status"])
        if current is not None and status == "not_requested":
            status = "available"
        summaries.append(
            {
                "kind": kind,
                "status": status,
                "title": _optional_text((current or {}).get("title")),
                "content": _optional_text((current or {}).get("summary")),
                "needs_refresh": bool((current or {}).get("needs_refresh")),
                "updated_at": _optional_text((current or {}).get("created_at")),
            }
        )
    transcript_version = next(
        (
            version
            for version in reversed(detail["transcript_versions"])
            if version["is_current"]
        ),
        None,
    )
    transcript = projection["transcript"]
    transcript_status = _summary_status(projection["transcribe"]["status"])
    if transcript["available"] and transcript_status == "not_requested":
        transcript_status = "available"
    return {
        "item": media_list_item(media),
        "summaries": summaries,
        "transcript": {
            "status": transcript_status,
            "available": bool(transcript["available"]),
            "language": _optional_text(transcript.get("language")),
            "timeline_available": bool(transcript["timeline_available"]),
            "updated_at": _optional_text((transcript_version or {}).get("created_at")),
        },
    }


def transcript(
    media_id: str,
    language: object,
    segments: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "media_id": media_id,
        "language": _optional_text(language),
        "segments": [
            {
                "index": index,
                "start_ms": segment.get("start_ms"),
                "end_ms": segment.get("end_ms"),
                "approximate": False,
                "text": str(segment["text"]),
            }
            for index, segment in enumerate(segments)
        ],
    }


def upload_session(upload: dict[str, Any]) -> dict[str, Any]:
    return {
        "upload_id": str(upload["session_id"]),
        "chunk_size": int(upload["chunk_size"]),
        "next_offset": int(upload["received_size"]),
        "expires_at": str(upload["expires_at"]),
    }


def _source(media: dict[str, Any]) -> dict[str, Any]:
    platform = str(media.get("platform") or "")
    if platform in {"youtube", "bilibili"}:
        return {
            "kind": platform,
            "canonical_url": _optional_text(media.get("normalized_url")),
            "playback_id": _optional_text(media.get("content_id")),
        }
    return {"kind": "upload", "canonical_url": None, "playback_id": None}


def _attention(
    value: object,
    discoveries: object,
) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    code = str(value.get("reason") or "needs_attention")
    message = {
        "authorization_required": "需要补充媒体授权后重试",
        "conflict": "处理发生冲突，需要确认后重试",
        "no_speech_detected": "未检测到可转写语音",
        "selection_required": "需要选择处理方式后重试",
        "source_unavailable": "源媒体暂时不可用",
        "unrecoverable": "处理出错，无法自动重试",
    }.get(code, "处理没有完成")
    options = []
    if code == "selection_required" and isinstance(discoveries, list):
        seen = set()
        for discovery in discoveries:
            if not isinstance(discovery, dict):
                continue
            option_id = _optional_text(discovery.get("id"))
            if option_id is None or option_id in seen:
                continue
            seen.add(option_id)
            options.append(
                {
                    "id": option_id,
                    "label": _optional_text(discovery.get("label")) or "Source",
                }
            )
    action = {
        "selection_required": "choose_source",
        "source_unavailable": "use_local_transcript",
        "conflict": "confirm_source_identity",
    }.get(code, "retry")
    return {
        "code": code,
        "message": message,
        "recovery_action": (
            ({
                "action": action,
                "label": {
                    "choose_source": "Choose source",
                    "use_local_transcript": "Use local transcript",
                    "confirm_source_identity": "Confirm source identity",
                    "retry": "Retry",
                }[action],
                "options": options,
            })
            if value.get("retryable") and (action != "choose_source" or options)
            else None
        ),
    }


def _state(value: object) -> str:
    state = str(value or "")
    return state if state in {"unprocessed", "processing", "readable", "needs_attention"} else "needs_attention"


def _summary_status(value: object) -> str:
    return {
        "not_requested": "not_requested",
        "waiting_transcript": "queued",
        "waiting_classification": "queued",
        "queued": "queued",
        "processing": "generating",
        "leased": "generating",
        "running": "generating",
        "failed": "failed",
        "completed": "available",
    }.get(str(value or ""), "not_requested")


def _duration(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return max(0, round(float(value)))
    except (TypeError, ValueError, OverflowError):
        return None


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
