from __future__ import annotations

import json
import math
import sqlite3
import subprocess
from typing import Any
from urllib.parse import unquote_plus, urlparse

from ..download.providers.local import safe_filename
from ..file_relay import RelayConflictError
from ..realtime_tts import (
    REALTIME_TTS_CAPABILITY,
    REALTIME_TTS_RETRY_AFTER_SECONDS,
    RealtimeTTSBusyError,
    RealtimeTTSConflictError,
)
from ..spoken_text import UnverifiedLanguageError
from ..voice_design import VoiceDesignConflictError
from ..voice_profile_errors import VoiceEvidenceIntegrityError
from ..voice_profile_sources import VoiceSourceKind
from ..voice_profiles import MAX_VOICE_ARTIFACT_BYTES, VoiceProfileConflictError
from ..voice_studio_catalog import (
    DEFAULT_LANGUAGE_MODE,
    DEFAULT_SPEED,
    DEFAULT_STYLE,
    voice_generation_catalog,
)


MAX_VOICE_SMALL_BODY_BYTES = 64 * 1024
MAX_VOICE_AUTHORIZATION_BODY_BYTES = (
    4 * ((MAX_VOICE_ARTIFACT_BYTES + 2) // 3) + 1024 * 1024
)


def is_voice_route(segments: list[str]) -> bool:
    return segments[:2] == ["api", "voice"]


class VoiceHttpAdapter:
    """User-facing Voice Studio HTTP routes using the shared web primitives."""

    def __init__(self, handler: Any) -> None:
        self.handler = handler

    @property
    def state(self) -> Any:
        return self.handler._state

    def identity(self) -> dict[str, Any] | None:
        return self.handler._require_user_identity()

    def get(self, segments: list[str]) -> bool:
        if not is_voice_route(segments):
            return False
        identity = self.identity()
        if identity is None:
            return True
        owner_id = str(identity["identity_id"])

        if segments == ["api", "voice", "authorizations"]:
            self.handler._send_json(
                {"authorizations": self.state.voice_store().list_authorizations(owner_id)}
            )
            return True
        if segments == ["api", "voice", "profiles"]:
            self.handler._send_json(
                {"profiles": self.state.voice_store().list_profiles(owner_id)}
            )
            return True
        if segments == ["api", "voice", "generation-catalog"]:
            self.handler._send_json({"catalog": voice_generation_catalog()})
            return True
        if segments == ["api", "voice", "pronunciation-dictionary"]:
            self.handler._send_json(
                {"dictionary": self.state.voice_studio().pronunciation_dictionary(owner_id)}
            )
            return True
        if segments == ["api", "voice", "design-batches"]:
            self.handler._send_json(
                {"batches": self.state.voice_design().list_batches(owner_id)}
            )
            return True
        if len(segments) == 4 and segments[:3] == ["api", "voice", "design-batches"]:
            try:
                batch = self.state.voice_design().get_batch(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_design_batch_not_found", "Voice design batch not found"
                )
                return True
            self.handler._send_json({"batch": batch})
            return True
        if (
            len(segments) == 7
            and segments[:3] == ["api", "voice", "design-batches"]
            and segments[4] == "candidates"
            and segments[6] == "audio"
        ):
            try:
                audio = self.state.voice_design().candidate_audio(
                    owner_id,
                    unquote_plus(segments[3]),
                    unquote_plus(segments[5]),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404,
                    "voice_design_candidate_not_found",
                    "Voice design candidate not found",
                )
                return True
            self.handler._send_bytes(audio, content_type="audio/wav")
            return True
        if (
            len(segments) == 4
            and segments[:3] == ["api", "voice", "realtime-generations"]
        ):
            try:
                generation = self.state.realtime_tts_store().get(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404,
                    "realtime_tts_generation_not_found",
                    "Realtime TTS generation not found",
                )
                return True
            self.handler._send_json({"generation": generation})
            return True
        if segments == ["api", "voice", "generations"]:
            self.handler._send_json(
                {"generations": self.state.voice_studio().list_generations(owner_id)}
            )
            return True
        if len(segments) == 4 and segments[:3] == ["api", "voice", "generations"]:
            try:
                generation = self.state.voice_studio().get_generation(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            self.handler._send_json({"generation": generation})
            return True
        current_segment_audio = (
            len(segments) == 7
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "segments"
            and segments[6] == "audio"
        )
        candidate_segment_audio = (
            len(segments) == 9
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "segments"
            and segments[6] == "candidates"
            and segments[8] == "audio"
        )
        if current_segment_audio or candidate_segment_audio:
            try:
                audio = self.state.voice_studio().preview_segment(
                    owner_id,
                    unquote_plus(segments[3]),
                    int(segments[5]),
                    unquote_plus(segments[7]) if candidate_segment_audio else None,
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            except ValueError as exc:
                self.handler._send_error(409, "voice_segment_unavailable", str(exc))
                return True
            self.handler._send_bytes(audio, content_type="audio/wav")
            return True
        if (
            len(segments) == 6
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "assets"
        ):
            try:
                content_type, data = self.state.voice_studio().asset(
                    owner_id,
                    unquote_plus(segments[3]),
                    unquote_plus(segments[5]),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404,
                    "voice_generation_asset_not_found",
                    "Voice generation asset not found",
                )
                return True
            self.handler._send_bytes(data, content_type=content_type)
            return True
        if segments == ["api", "voice", "usage-audits"]:
            self.handler._send_json(
                {"usages": self.state.voice_store().list_usage_audits(owner_id)}
            )
            return True
        if len(segments) == 4 and segments[:3] == ["api", "voice", "profiles"]:
            try:
                profile = self.state.voice_store().get_profile(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_profile_not_found", "Voice Profile not found"
                )
                return True
            self.handler._send_json({"profile": profile})
            return True
        if (
            len(segments) == 7
            and segments[:3] == ["api", "voice", "profiles"]
            and segments[4] == "speaker-candidates"
            and segments[6] == "audio"
        ):
            try:
                audio = self.state.voice_store().speaker_candidate_audio(
                    owner_id,
                    unquote_plus(segments[3]),
                    unquote_plus(segments[5]),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "speaker_candidate_not_found", "Speaker candidate not found"
                )
                return True
            except VoiceProfileConflictError as exc:
                self.handler._send_error(409, exc.code, str(exc))
                return True
            self.handler._send_bytes(audio, content_type="audio/wav")
            return True
        if (
            len(segments) == 5
            and segments[:3] == ["api", "voice", "authorizations"]
            and segments[4] == "evidence"
        ):
            try:
                filename, data = self.state.voice_store().read_evidence(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_evidence_not_found", "authorization evidence not found"
                )
                return True
            except VoiceEvidenceIntegrityError as exc:
                self.handler._send_error(
                    409, "voice_evidence_integrity_failed", str(exc)
                )
                return True
            self.handler.send_response(200)
            self.handler.send_header("Content-Type", "application/octet-stream")
            self.handler.send_header("Content-Length", str(len(data)))
            self.handler.send_header(
                "Content-Disposition",
                f'attachment; filename="{safe_filename(filename)}"',
            )
            self.handler.send_header("Cache-Control", "no-store")
            self.handler.end_headers()
            self.handler.wfile.write(data)
            return True
        self.handler.send_error(404, "Not Found")
        return True

    def post(self, segments: list[str]) -> bool:
        if not is_voice_route(segments):
            return False
        identity = self.identity()
        if identity is None:
            return True
        owner_id = str(identity["identity_id"])
        if self._post_design(segments, owner_id):
            return True
        if self._post_generation(segments, owner_id):
            return True
        if segments == ["api", "voice", "authorizations"]:
            self._post_authorization(owner_id)
            return True
        if segments == ["api", "voice", "profiles"]:
            self._post_profile(owner_id)
            return True
        if (
            len(segments) == 5
            and segments[:3] == ["api", "voice", "profiles"]
            and segments[4] == "speaker-selection"
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                profile = self.state.voice_store().select_speaker(
                    owner_id,
                    unquote_plus(segments[3]),
                    str(payload.get("candidate_id") or ""),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_profile_not_found", "Voice Profile not found"
                )
                return True
            except VoiceProfileConflictError as exc:
                self.handler._send_error(409, exc.code, str(exc))
                return True
            except ValueError as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"profile": profile})
            return True
        if (
            len(segments) == 5
            and segments[:3] == ["api", "voice", "profiles"]
            and segments[4] == "usage"
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                usage = self.state.voice_store().authorize_usage(
                    owner_id,
                    unquote_plus(segments[3]),
                    str(payload.get("purpose") or ""),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_profile_not_found", "Voice Profile not found"
                )
                return True
            except VoiceProfileConflictError as exc:
                self.handler._send_error(409, exc.code, str(exc))
                return True
            except ValueError as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"usage": usage}, status=201)
            return True
        self.handler.send_error(404, "Not Found")
        return True

    def _post_design(self, segments: list[str], owner_id: str) -> bool:
        if segments == ["api", "voice", "design-batches"]:
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                if ("validation_provider" in payload) != (
                    "validation_model" in payload
                ):
                    raise ValueError(
                        "validation provider and model must be selected together"
                    )
                selection = self.state.load_config().analysis.summary
                batch = self.state.voice_design().create_batch(
                    owner_id,
                    description=payload.get("description"),
                    tags=payload.get("tags", []),
                    language=str(payload.get("language") or ""),
                    preview_text=payload.get("preview_text"),
                    validation_provider=(
                        payload.get("validation_provider") or selection.provider
                    ),
                    validation_model=(
                        payload.get("validation_model") or selection.model
                    ),
                )
            except ValueError as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"batch": batch}, status=201)
            return True
        if (
            len(segments) == 5
            and segments[:3] == ["api", "voice", "design-batches"]
            and segments[4] in {"select", "abandon"}
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                if segments[4] == "select":
                    batch = self.state.voice_design().select_candidate(
                        owner_id,
                        unquote_plus(segments[3]),
                        str(payload.get("candidate_id") or ""),
                        display_name=payload.get("display_name"),
                    )
                    status = 202
                else:
                    batch = self.state.voice_design().abandon_batch(
                        owner_id, unquote_plus(segments[3])
                    )
                    status = 200
            except FileNotFoundError:
                self.handler._send_error(
                    404,
                    "voice_design_not_found",
                    "Voice design batch or candidate not found",
                )
                return True
            except VoiceDesignConflictError as exc:
                self.handler._send_error(409, "voice_design_conflict", str(exc))
                return True
            except ValueError as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"batch": batch}, status=status)
            return True
        return False

    def _post_generation(self, segments: list[str], owner_id: str) -> bool:
        if segments == ["api", "voice", "generation-previews"]:
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                preview = self.state.voice_studio().preview_generation(
                    owner_id=owner_id,
                    text=payload.get("text"),
                    spoken_text=payload.get("spoken_text"),
                    language_mode=str(
                        payload.get("language_mode") or DEFAULT_LANGUAGE_MODE
                    ),
                )
            except ValueError as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"preview": preview})
            return True
        if segments == ["api", "voice", "pronunciation-dictionary"]:
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                dictionary = self.state.voice_studio().replace_pronunciation_dictionary(
                    owner_id, payload.get("entries")
                )
            except ValueError as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"dictionary": dictionary})
            return True
        if segments == ["api", "voice", "realtime-generations"]:
            self._post_realtime_generation(owner_id)
            return True
        if segments == ["api", "voice", "generations"]:
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                generation = self.state.voice_studio().create_generation(
                    owner_id=owner_id,
                    profile_id=str(payload.get("profile_id") or ""),
                    text=payload.get("text"),
                    spoken_text=payload.get("spoken_text"),
                    language_mode=str(
                        payload.get("language_mode") or DEFAULT_LANGUAGE_MODE
                    ),
                    dictionary_revision=payload.get("dictionary_revision"),
                    style=str(payload.get("style") or DEFAULT_STYLE),
                    style_instruction=payload.get("style_instruction"),
                    speed=str(payload.get("speed") or DEFAULT_SPEED),
                    seed=payload.get("seed"),
                    allow_unverified_language=payload.get(
                        "allow_unverified_language", False
                    ),
                    request_id=getattr(self.handler, "_request_id", None),
                )
            except UnverifiedLanguageError as exc:
                self.handler._send_error(
                    400, "unverified_language_not_allowed", str(exc)
                )
                return True
            except (ValueError, FileNotFoundError) as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"generation": generation}, status=201)
            return True
        if (
            len(segments) == 7
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "segments"
            and segments[6] == "candidates"
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                if set(payload) != {"seed"}:
                    raise ValueError("segment candidate requires only seed")
                candidate = self.state.voice_studio().create_segment_candidate(
                    owner_id,
                    unquote_plus(segments[3]),
                    int(segments[5]),
                    payload.get("seed"),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            except (TypeError, ValueError) as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"candidate": candidate}, status=202)
            return True
        if (
            len(segments) == 9
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "segments"
            and segments[6] == "candidates"
            and segments[8] in {"accept", "reject"}
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                if payload:
                    raise ValueError("segment candidate action accepts no fields")
                if segments[8] == "accept":
                    generation = self.state.voice_studio().accept_segment_candidate(
                        owner_id,
                        unquote_plus(segments[3]),
                        int(segments[5]),
                        unquote_plus(segments[7]),
                        owner_id,
                    )
                else:
                    generation = self.state.voice_studio().reject_segment_candidate(
                        owner_id,
                        unquote_plus(segments[3]),
                        int(segments[5]),
                        unquote_plus(segments[7]),
                    )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            except (OSError, ValueError) as exc:
                self.handler._send_error(
                    409, "voice_segment_revision_conflict", str(exc)
                )
                return True
            self.handler._send_json({"generation": generation})
            return True
        if (
            len(segments) == 5
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "retry"
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                if payload:
                    raise ValueError("voice generation retry accepts no fields")
                generation = self.state.voice_studio().retry_generation(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            except ValueError as exc:
                self.handler._send_error(
                    409, "voice_generation_retry_conflict", str(exc)
                )
                return True
            self.handler._send_json({"generation": generation})
            return True
        if (
            len(segments) == 5
            and segments[:3] == ["api", "voice", "generations"]
            and segments[4] == "exports"
        ):
            try:
                payload = self.handler._read_json_body(
                    max_bytes=MAX_VOICE_SMALL_BODY_BYTES
                )
                export = self.state.voice_studio().create_export(
                    owner_id=owner_id,
                    generation_id=unquote_plus(segments[3]),
                    format=str(payload.get("format") or "wav"),
                    sample_rate=payload.get("sample_rate"),
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
                self.handler._send_error(400, "bad_request", str(exc))
                return True
            self.handler._send_json({"export": export}, status=201)
            return True
        return False

    def _post_realtime_generation(self, owner_id: str) -> None:
        payload: dict[str, Any] = {}
        try:
            payload = self.handler._read_json_body(
                max_bytes=MAX_VOICE_SMALL_BODY_BYTES
            )
            allowed = {
                "worker_id",
                "profile_id",
                "text",
                "language_mode",
                "dictionary_revision",
                "style",
                "style_instruction",
                "speed",
                "seed",
                "allow_unverified_language",
            }
            unknown = set(payload) - allowed
            if unknown:
                raise ValueError(
                    "unsupported realtime TTS fields: " + ", ".join(sorted(unknown))
                )
            required = {
                "profile_id",
                "text",
                "language_mode",
                "style",
                "speed",
                "seed",
                "allow_unverified_language",
            }
            missing = required - set(payload)
            if missing:
                raise ValueError(
                    "realtime TTS requires explicit fields: "
                    + ", ".join(sorted(missing))
                )
            allow_unverified = payload["allow_unverified_language"]
            if not isinstance(allow_unverified, bool):
                raise ValueError("allow_unverified_language must be a boolean")
            generation = self.state.realtime_tts_store().create(
                owner_id=owner_id,
                worker_id=(
                    str(payload["worker_id"])
                    if payload.get("worker_id") is not None
                    else None
                ),
                profile_id=payload.get("profile_id"),
                text=payload.get("text"),
                language_mode=str(payload.get("language_mode") or ""),
                dictionary_revision=(
                    str(payload["dictionary_revision"])
                    if payload.get("dictionary_revision") is not None
                    else None
                ),
                style=str(payload.get("style") or ""),
                style_instruction=(
                    str(payload["style_instruction"])
                    if payload.get("style_instruction") is not None
                    else None
                ),
                speed=str(payload.get("speed") or ""),
                seed=payload.get("seed"),
                allow_unverified_language=allow_unverified,
                request_id=getattr(self.handler, "_request_id", None),
            )
        except RealtimeTTSBusyError as exc:
            identity = self.identity()
            if identity is None:
                return
            self.state.access_store().record_access(
                identity,
                method=self.handler.command,
                path=urlparse(self.handler.path).path,
                client_ip=self.handler._transport().client_ip,
                capability=REALTIME_TTS_CAPABILITY,
                target_worker=str(payload.get("worker_id") or "auto"),
                outcome="worker_busy",
                request_id=getattr(self.handler, "_request_id", None),
            )
            self.handler._send_json(
                {"error": "worker_busy", "detail": str(exc)},
                status=429,
                headers={"Retry-After": str(REALTIME_TTS_RETRY_AFTER_SECONDS)},
            )
            return
        except UnverifiedLanguageError as exc:
            self.handler._send_error(400, "unverified_language", str(exc))
            return
        except VoiceProfileConflictError as exc:
            self.handler._send_error(409, exc.code, str(exc))
            return
        except (FileNotFoundError, ValueError) as exc:
            self.handler._send_error(400, "bad_request", str(exc))
            return
        self.handler._stream_realtime_tts(generation)

    def _post_authorization(self, owner_id: str) -> None:
        try:
            payload = self.handler._read_json_body(
                max_bytes=MAX_VOICE_AUTHORIZATION_BODY_BYTES
            )
            evidence = payload.get("evidence")
            if evidence is not None and not isinstance(evidence, dict):
                raise ValueError("evidence must be an object")
            authorization = self.state.voice_store().create_authorization(
                owner_id=owner_id,
                voice_owner=str(payload.get("voice_owner") or ""),
                subject_kind=str(payload.get("subject_kind") or ""),
                rights_basis=str(payload.get("rights_basis") or ""),
                purposes=payload.get("purposes"),
                expires_at=str(payload.get("expires_at") or ""),
                created_by=owner_id,
                evidence=evidence,
            )
        except ValueError as exc:
            self.handler._send_error(400, "bad_request", str(exc))
            return
        self.handler._send_json({"authorization": authorization}, status=201)

    def _post_profile(self, owner_id: str) -> None:
        profile: dict[str, Any] | None = None
        profile_outcome: str | None = None

        def compensate_created_profile() -> None:
            if profile_outcome != "created" or profile is None:
                return
            try:
                self.state.voice_store().delete_profile(
                    owner_id, str(profile["profile_id"])
                )
            except (
                FileNotFoundError,
                OSError,
                sqlite3.Error,
                VoiceProfileConflictError,
            ):
                pass

        def reconcile_after_profile_error() -> None:
            if profile_outcome is None:
                return
            try:
                self.state.reconcile_relays()
            except (
                FileNotFoundError,
                OSError,
                sqlite3.Error,
                RelayConflictError,
                VoiceProfileConflictError,
            ):
                pass

        try:
            payload = self.handler._read_json_body(
                max_bytes=MAX_VOICE_SMALL_BODY_BYTES
            )
            authorization_id = str(payload.get("authorization_id") or "")
            source = payload.get("source")
            speaker = payload.get("speaker")
            if not isinstance(source, dict):
                raise ValueError("source must be an object")
            if speaker is not None and not isinstance(speaker, dict):
                raise ValueError("speaker must be an object")
            source = dict(source)
            speaker = dict(speaker) if isinstance(speaker, dict) else None
            source_kind = VoiceSourceKind.from_source(source)
            if source_kind.needs_media_lookup:
                media_id = str(source.get("media_id") or "")
                detail = self.state.media_store().media_detail(
                    media_id
                )
                media = detail["media"]
                if source_kind is VoiceSourceKind.SUBSCRIPTION_VIDEO and not any(
                    str(discovery.get("kind") or "") in {"rss", "subscription"}
                    for discovery in media.get("discoveries", [])
                ):
                    raise ValueError("media is not linked to a creator subscription")
                source["url"] = str(media["normalized_url"])
                if speaker is not None and _speaker_needs_target_segments(
                    speaker, source
                ):
                    try:
                        _, timed_segments = self.state.media_store().read_artifact(
                            media_id, "timed_segments"
                        )
                        derived_segments = _target_segments_from_timed_artifact(
                            timed_segments,
                            str(speaker.get("target_id") or ""),
                        )
                    except (FileNotFoundError, UnicodeDecodeError, ValueError):
                        derived_segments = []
                    if derived_segments:
                        speaker["segments"] = derived_segments
            elif source_kind is VoiceSourceKind.RELAY_UPLOAD:
                existing = self.state.voice_store().lookup_relay_profile_request(
                    owner_id=owner_id,
                    authorization_id=authorization_id,
                    display_name=str(payload.get("display_name") or ""),
                    purpose=str(payload.get("purpose") or ""),
                    source=source,
                    speaker=speaker,
                )
                if existing is not None:
                    profile, profile_outcome = existing
                try:
                    upload = self.state.relay_store().get_upload(
                        str(source.get("session_id") or "")
                    )
                except FileNotFoundError:
                    if profile is not None and str(profile["status"]) == "ready":
                        self.handler._send_json({"profile": profile}, status=202)
                        return
                    raise
                if str(upload["owner_id"]) != owner_id:
                    raise FileNotFoundError("relay upload not found")
                if str(upload.get("purpose") or "media_transcribe") != "voice_reference":
                    raise ValueError("relay upload is not a voice reference")
                if str(upload.get("authorization_id") or "") != authorization_id:
                    raise ValueError(
                        "relay upload authorization does not match the profile"
                    )
                upload_status = str(upload["status"])
                bound_profile_id = str(upload.get("voice_profile_id") or "")
                if profile is not None and str(profile["status"]) == "ready":
                    if bound_profile_id and bound_profile_id != str(
                        profile["profile_id"]
                    ):
                        raise VoiceProfileConflictError(
                            "voice_source_conflict",
                            "relay upload is bound to another Voice Profile",
                        )
                    if (
                        upload_status in {"bound", "recoverable"}
                        and bound_profile_id != str(profile["profile_id"])
                    ):
                        raise VoiceProfileConflictError(
                            "voice_source_conflict",
                            "relay upload is bound to another Voice Profile",
                        )
                    if upload_status not in {
                        "ready",
                        "bound",
                        "recoverable",
                        "cleanup_pending",
                        "deleted",
                        "expired",
                        "missing",
                    }:
                        raise VoiceProfileConflictError(
                            "voice_source_unavailable",
                            f"voice reference upload is {upload_status}",
                        )
                    self.handler._send_json({"profile": profile}, status=202)
                    return
                if upload_status not in {"ready", "bound", "recoverable"}:
                    raise VoiceProfileConflictError(
                        "voice_source_unavailable",
                        "voice reference upload is not ready",
                    )
                if profile is None:
                    if upload_status != "ready" or bound_profile_id:
                        raise VoiceProfileConflictError(
                            "voice_source_unavailable",
                            "voice reference upload is not ready for a new Voice Profile",
                        )
                    source["filename"] = str(upload["filename"])
                    source["sha256"] = str(upload["final_sha256"])
            if profile is None:
                profile, profile_outcome = (
                    self.state.voice_store().create_profile_with_outcome(
                        owner_id=owner_id,
                        authorization_id=authorization_id,
                        display_name=str(payload.get("display_name") or ""),
                        purpose=str(payload.get("purpose") or ""),
                        source=source,
                        speaker=speaker,
                    )
                )
            if source_kind is VoiceSourceKind.RELAY_UPLOAD:
                profile = self.state.voice_store().get_profile(
                    owner_id, str(profile["profile_id"])
                )
                upload = self.state.relay_store().get_upload(str(source["session_id"]))
                profile_status = str(profile["status"])
                if profile_status in {"deleting", "deleted"}:
                    raise VoiceProfileConflictError(
                        "voice_profile_gone",
                        "the Voice Profile for this relay upload was deleted",
                    )
                if profile_status == "failed":
                    raise VoiceProfileConflictError(
                        "voice_profile_failed",
                        "the Voice Profile for this relay upload has failed",
                    )
                profile_source = profile.get("source")
                if (
                    profile_status
                    not in {"queued", "processing", "selection_required", "ready"}
                    or not isinstance(profile_source, dict)
                    or str(profile_source.get("type") or "") != "relay_upload"
                    or str(profile_source.get("session_id") or "")
                    != str(source["session_id"])
                ):
                    raise VoiceProfileConflictError(
                        "voice_source_conflict",
                        "Voice Profile relay source changed before binding",
                    )
                if (
                    str(upload["owner_id"]) != owner_id
                    or str(upload.get("purpose") or "media_transcribe")
                    != "voice_reference"
                    or str(upload.get("authorization_id") or "")
                    != authorization_id
                ):
                    raise VoiceProfileConflictError(
                        "voice_source_conflict",
                        "voice reference upload changed before binding",
                    )
                upload_status = str(upload["status"])
                bound_profile_id = str(upload.get("voice_profile_id") or "")
                if upload_status in {"bound", "recoverable"}:
                    if bound_profile_id != str(profile["profile_id"]):
                        raise VoiceProfileConflictError(
                            "voice_source_conflict",
                            "relay upload is bound to another Voice Profile",
                        )
                elif upload_status == "ready":
                    if bound_profile_id:
                        raise VoiceProfileConflictError(
                            "voice_source_conflict",
                            "relay upload is bound to another Voice Profile",
                        )
                    if profile_status in {
                        "queued",
                        "processing",
                        "selection_required",
                    }:
                        try:
                            self.state.relay_store().mark_voice_bound(
                                str(source["session_id"]),
                                str(profile["profile_id"]),
                            )
                        except (OSError, sqlite3.Error):
                            self.handler._send_error(
                                503,
                                "voice_source_binding_pending",
                                "Voice Profile was saved; relay binding can be retried",
                            )
                            return
                else:
                    raise VoiceProfileConflictError(
                        "voice_source_unavailable",
                        f"voice reference upload is {upload_status}",
                    )
        except FileNotFoundError:
            compensate_created_profile()
            reconcile_after_profile_error()
            self.handler._send_error(
                404,
                "voice_source_not_found",
                "voice authorization or source not found",
            )
            return
        except VoiceProfileConflictError as exc:
            compensate_created_profile()
            reconcile_after_profile_error()
            self.handler._send_error(409, exc.code, str(exc))
            return
        except RelayConflictError as exc:
            compensate_created_profile()
            reconcile_after_profile_error()
            self.handler._send_error(409, "voice_source_conflict", str(exc))
            return
        except ValueError as exc:
            self.handler._send_error(400, "bad_request", str(exc))
            return
        self.handler._send_json({"profile": profile}, status=202)

    def delete(self, segments: list[str]) -> bool:
        if not is_voice_route(segments):
            return False
        identity = self.identity()
        if identity is None:
            return True
        owner_id = str(identity["identity_id"])
        if len(segments) == 4 and segments[:3] == ["api", "voice", "generations"]:
            try:
                deleted = self.state.voice_studio().delete_generation(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_generation_not_found", "Voice generation not found"
                )
                return True
            self.handler._send_json({"status": "deleted", "deletion": deleted})
            return True
        if (
            len(segments) == 4
            and segments[:3] == ["api", "voice", "realtime-generations"]
        ):
            try:
                deleted = self.state.realtime_tts_store().delete(
                    owner_id, unquote_plus(segments[3])
                )
            except FileNotFoundError:
                self.handler._send_error(
                    404,
                    "realtime_tts_generation_not_found",
                    "Realtime TTS generation not found",
                )
                return True
            except RealtimeTTSConflictError as exc:
                self.handler._send_error(
                    409, "realtime_tts_generation_active", str(exc)
                )
                return True
            self.handler._send_json({"status": "deleted", "deletion": deleted})
            return True
        if len(segments) == 4 and segments[:3] == ["api", "voice", "profiles"]:
            try:
                existing = self.state.voice_store().get_profile(
                    owner_id, unquote_plus(segments[3])
                )
                profile = self.state.voice_store().delete_profile(
                    owner_id, unquote_plus(segments[3])
                )
                source = existing.get("source")
                if (
                    isinstance(source, dict)
                    and VoiceSourceKind.from_source(source) is VoiceSourceKind.RELAY_UPLOAD
                ):
                    try:
                        self.state.relay_store().delete_voice_reference(
                            str(source["session_id"]),
                            owner_id,
                            str(profile["profile_id"]),
                        )
                    except (OSError, FileNotFoundError, RelayConflictError) as exc:
                        print(
                            "voice profile deleted; relay cleanup will be reconciled:",
                            exc,
                        )
            except FileNotFoundError:
                self.handler._send_error(
                    404, "voice_profile_not_found", "Voice Profile not found"
                )
                return True
            except VoiceProfileConflictError as exc:
                self.handler._send_error(409, exc.code, str(exc))
                return True
            except OSError as exc:
                self.handler._send_error(500, "voice_profile_delete_failed", str(exc))
                return True
            self.handler._send_json({"profile": profile, "status": "deleted"})
            return True
        self.handler.send_error(404, "Not Found")
        return True


def _speaker_needs_target_segments(
    speaker: dict[str, Any], source: dict[str, Any]
) -> bool:
    if speaker.get("segments"):
        return False
    count = speaker.get("count")
    return (
        isinstance(count, int)
        and not isinstance(count, bool)
        and count > 1
    ) or bool(source.get("mixed_audio"))


def _target_segments_from_timed_artifact(
    artifact: bytes, target_id: str
) -> list[dict[str, int]]:
    target_id = target_id.strip()
    if not target_id:
        return []
    raw_segments = json.loads(artifact.decode("utf-8"))
    if not isinstance(raw_segments, list):
        raise ValueError("timed_segments must be a list")
    matching: list[tuple[int, int]] = []
    for raw in raw_segments:
        if not isinstance(raw, dict) or str(raw.get("speaker") or "") != target_id:
            continue
        start = raw.get("start")
        end = raw.get("end")
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
            or not math.isfinite(start)
            or not math.isfinite(end)
        ):
            continue
        start_ms = round(float(start) * 1000)
        end_ms = round(float(end) * 1000)
        if start_ms < 0 or end_ms <= start_ms or end_ms > 24 * 60 * 60 * 1000:
            continue
        matching.append((start_ms, end_ms))
    merged: list[dict[str, int]] = []
    for start_ms, end_ms in sorted(matching):
        if merged and start_ms <= merged[-1]["end_ms"]:
            merged[-1]["end_ms"] = max(merged[-1]["end_ms"], end_ms)
        elif len(merged) < 100:
            merged.append({"start_ms": start_ms, "end_ms": end_ms})
    return merged
