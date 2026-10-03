from __future__ import annotations


GENERIC_WORKER_FAILURE_MESSAGE = "处理出错"

_PUBLIC_ERROR_CODES = frozenset(
    {
        "analysis_failed",
        "asr_failed",
        "authorization_required",
        "conflict",
        "download_failed",
        "no_speech_detected",
        "relay_expired",
        "selection_required",
        "source_unavailable",
        "temporary_failure",
        "unrecoverable",
        "worker_failed",
    }
)


def public_worker_error_code(value: object) -> str:
    code = str(value or "").strip()
    return code if code in _PUBLIC_ERROR_CODES else "worker_failed"
