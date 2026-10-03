from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .file_relay import (
    FileRelayStore,
    RelayBindingMismatchError,
    RelayBindingPendingError,
    RelayConflictError,
    RelayLeaseExpiredError,
)
from .voice_profile_errors import VoiceProfileLeaseError
from .voice_profile_sources import VoiceSourceKind


VOICE_RELAY_READY = "ready"
VOICE_RELAY_UNAVAILABLE = "unavailable"
VOICE_RELAY_RETRYABLE = "retryable"
VOICE_RELAY_BINDING_PENDING = "binding_pending"
VOICE_RELAY_MISMATCH = "binding_mismatch"


def enrich_voice_relay_lease(
    relay_store: FileRelayStore,
    worker_id: str,
    lease: dict[str, Any],
) -> None:
    source = lease["input"]["source"]
    if VoiceSourceKind.from_source(source) is not VoiceSourceKind.RELAY_UPLOAD:
        return
    grant = relay_store.issue_download_grant(
        str(source["session_id"]),
        worker_id,
        str(lease["lease_id"]),
        lease_expires_at=str(lease["expires_at"]),
        expected_voice_profile_id=str(lease["profile_id"]),
    )
    upload = relay_store.get_upload(str(source["session_id"]))
    source.update(
        {
            "relay_token": grant["token"],
            "size": upload["total_size"],
            "sha256": upload["final_sha256"],
            "relay_recovery_expires_at": grant["recovery_expires_at"],
        }
    )


def prepare_voice_relay_lease(
    relay_store: FileRelayStore | None,
    voice_store: Any,
    worker_id: str,
    lease: dict[str, Any],
    *,
    reconcile_relays: Callable[[], None],
) -> str:
    try:
        source = lease["input"]["source"]
        if VoiceSourceKind.from_source(source) is not VoiceSourceKind.RELAY_UPLOAD:
            return VOICE_RELAY_READY
        if relay_store is None:
            raise RuntimeError("local Worker relay store is unavailable")
        enrich_voice_relay_lease(relay_store, worker_id, lease)
    except RelayBindingPendingError:
        _compensate_voice_relay_claim(
            voice_store,
            worker_id,
            lease,
            error_code="relay_binding_pending",
            message="relay Voice Profile binding is pending",
            retryable=True,
        )
        return VOICE_RELAY_BINDING_PENDING
    except RelayBindingMismatchError:
        _compensate_voice_relay_claim(
            voice_store,
            worker_id,
            lease,
            error_code="relay_binding_mismatch",
            message="relay is bound to another Voice Profile",
            retryable=False,
        )
        return VOICE_RELAY_MISMATCH
    except RelayLeaseExpiredError:
        _compensate_voice_relay_claim(
            voice_store,
            worker_id,
            lease,
            error_code="relay_lease_expired",
            message="relay grant lease expired before it could be issued",
            retryable=True,
        )
        return VOICE_RELAY_RETRYABLE
    except (FileNotFoundError, RelayConflictError):
        _compensate_voice_relay_claim(
            voice_store,
            worker_id,
            lease,
            error_code="relay_expired",
            message="relay file is unavailable",
            retryable=False,
        )
        reconcile_relays()
        return VOICE_RELAY_UNAVAILABLE
    except Exception as exc:  # noqa: BLE001
        _compensate_voice_relay_claim(
            voice_store,
            worker_id,
            lease,
            error_code="relay_grant_failed",
            message=f"relay grant failed: {type(exc).__name__}",
            retryable=True,
        )
        return VOICE_RELAY_RETRYABLE
    return VOICE_RELAY_READY


def _compensate_voice_relay_claim(
    voice_store: Any,
    worker_id: str,
    lease: dict[str, Any],
    *,
    error_code: str,
    message: str,
    retryable: bool,
) -> None:
    try:
        voice_store.fail_profile(
            worker_id,
            str(lease["lease_id"]),
            error_code=error_code,
            message=message,
            retryable=retryable,
        )
    except VoiceProfileLeaseError:
        pass
