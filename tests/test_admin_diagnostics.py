from __future__ import annotations

from datetime import UTC, datetime, timedelta
from copy import deepcopy
import json
from hashlib import sha256
from pathlib import Path
import shutil
import sqlite3

from sovoice.admin_diagnostics import AdminDiagnostics, user_error_category
from sovoice.beta_gate import (
    evaluate_beta_evidence,
    evaluate_longform_tts_evidence,
    evaluate_qwen_voice_design_evidence,
)
from sovoice.media_workflow import MediaStore
from sovoice.realtime_asr import RealtimeStore
from sovoice.realtime_tts import RealtimeTTSStore
from sovoice.request_context import external_request_diagnostic_id
from sovoice.atomic_operations import AtomicOperationStore
from sovoice.file_relay import FileRelayStore
from sovoice.voice_design import VoiceDesignStore
from sovoice.voice_studio import VoiceStudioStore
from test_access_control_api import local_headers, request_json
from test_web_api import make_base_dir, running_server


def _seed_diagnostics(workspace: Path) -> None:
    MediaStore(workspace)
    RealtimeStore(workspace)
    RealtimeTTSStore(workspace)
    VoiceDesignStore(workspace)
    VoiceStudioStore(workspace)
    AtomicOperationStore(workspace).create("owner", "transcribe", b"audio", {})
    FileRelayStore(workspace / "file-relay")
    now = datetime.now(UTC)
    with sqlite3.connect(workspace / "media.sqlite3") as connection:
        connection.execute(
            "INSERT INTO media_entries(media_id, platform, content_id, normalized_url, "
            "status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("media-1", "youtube", "video-1", "https://example.invalid/video", "processing", now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "INSERT INTO processing_targets(target_id, media_id, kind, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("target-1", "media-1", "transcribe", "processing", now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "INSERT INTO processing_stages(stage_id, target_id, kind, status, lease_id, worker_id, "
            "leased_at, lease_expires_at, error_code, error_message, retryable, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "stage-1", "target-1", "download", "failed", "lease-secret-value",
                "worker-1", now.isoformat(), (now + timedelta(minutes=5)).isoformat(),
                "download_forbidden", "token sovoice_worker_verysecret and source transcript text",
                1, now.isoformat(), now.isoformat(),
            ),
        )
        connection.execute(
            "UPDATE processing_stages SET correlation_id='corr-persisted' WHERE stage_id='stage-1'"
        )
        connection.execute(
            "INSERT INTO realtime_operations(operation_id, session_id, worker_id, kind, audio_sequence, status, error_message, created_at, updated_at) "
            "VALUES ('asr-op', 'session', 'worker-1', 'partial', 0, 'failed', 'ASR timeout', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "UPDATE realtime_operations SET lease_id='asr-lease-secret' WHERE operation_id='asr-op'"
        )
        for operation_id, status in (
            ("asr-active", "leased"),
            ("asr-completed", "completed"),
        ):
            connection.execute(
                "INSERT INTO realtime_operations(operation_id, session_id, worker_id, kind, "
                "audio_sequence, status, lease_id, created_at, updated_at) "
                "VALUES (?, 'session', 'worker-1', 'partial', 1, ?, ?, ?, ?)",
                (operation_id, status, f"{operation_id}-lease", now.isoformat(), now.isoformat()),
            )
        connection.execute(
            "INSERT INTO realtime_tts_generations(generation_id, owner_id, worker_id, lease_id, profile_audit_identity, status, snapshot_json, error_message, created_at, updated_at) "
            "VALUES ('realtime-generation', 'owner', 'worker-1', 'tts-lease-secret', 'profile', 'failed', '{}', 'TTS failed', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        for generation_id, status in (
            ("realtime-active", "reserved"),
            ("realtime-completed", "completed"),
            ("realtime-canceled", "canceled"),
        ):
            connection.execute(
                "INSERT INTO realtime_tts_generations(generation_id, owner_id, worker_id, lease_id, "
                "profile_audit_identity, status, snapshot_json, created_at, updated_at) "
                "VALUES (?, 'owner', 'worker-1', ?, 'profile', ?, '{}', ?, ?)",
                (generation_id, f"{generation_id}-lease", status, now.isoformat(), now.isoformat()),
            )
        connection.execute(
            "INSERT INTO voice_profile_jobs(job_id, profile_id, owner_id, status, attempts, error_code, error_message, created_at, updated_at) "
            "VALUES ('profile-job', 'profile', 'owner', 'failed', 1, 'authorization_required', 'private evidence text', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "UPDATE voice_profile_jobs SET worker_id='worker-1', lease_id='profile-lease-secret', "
            "lease_expires_at=? WHERE job_id='profile-job'",
            ((now + timedelta(minutes=5)).isoformat(),),
        )
        connection.execute(
            "INSERT INTO voice_design_batches(batch_id, owner_id, description, language, preview_text, config_version, source_type, source_label, status, validation_requested_provider, validation_requested_model, created_at, expires_at) "
            "VALUES ('design-batch', 'owner', 'description', 'zh', 'preview', 'v1', 'ai', 'AI', 'failed', 'test_api', '', ?, ?)",
            (now.isoformat(), (now + timedelta(hours=1)).isoformat()),
        )
        connection.execute(
            "INSERT INTO voice_design_candidates(candidate_id, batch_id, ordinal, seed, status, failure_reason) "
            "VALUES ('design-candidate', 'design-batch', 1, 1, 'failed', 'model failure')"
        )
        connection.execute(
            "UPDATE voice_design_batches SET validation_worker_id='worker-1', "
            "validation_lease_id='design-validation-secret', validation_lease_expires_at=?, "
            "status='validation_queued', validation_last_error='token sovoice_user_validation-secret' "
            "WHERE batch_id='design-batch'",
            ((now + timedelta(minutes=5)).isoformat(),),
        )
        connection.execute(
            "INSERT INTO voice_design_validation_events(event_id, batch_id, event_type, worker_id, lease_id, detail, created_at) "
            "VALUES ('validation-event', 'design-batch', 'failed', 'worker-1', 'design-validation-secret', "
            "'token sovoice_user_validation-secret', ?)",
            (now.isoformat(),),
        )
        connection.execute(
            "UPDATE voice_design_candidates SET worker_id='worker-1', "
            "lease_id='design-generation-secret', lease_expires_at=? "
            "WHERE candidate_id='design-candidate'",
            ((now + timedelta(minutes=5)).isoformat(),),
        )
        connection.execute(
            "INSERT INTO voice_generations(generation_id, owner_id, profile_audit_identity, status, snapshot_json, master_path, master_sha256, sample_rate, channels, sample_width, error_code, error_message, created_at, updated_at) "
            "VALUES ('offline-generation', 'owner', 'profile', 'failed', '{}', '', '', 24000, 1, 2, 'voice_generation_failed', 'generation text', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "INSERT INTO voice_generation_segments(segment_id, generation_id, segment_index, original_start, original_end, spoken_start, spoken_end, seed, status, snapshot_sha256, created_at, updated_at) "
            "VALUES ('segment', 'offline-generation', 0, 0, 1, 0, 1, 1, 'queued', 'digest', ?, ?)",
            (now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "UPDATE voice_generations SET worker_id='worker-1', lease_id='offline-lease-secret', "
            "lease_expires_at=? WHERE generation_id='offline-generation'",
            ((now + timedelta(minutes=5)).isoformat(),),
        )
        connection.execute(
            "UPDATE voice_generation_segments SET worker_id='worker-1', lease_id='segment-lease-secret', "
            "lease_expires_at=? WHERE segment_id='segment'",
            ((now + timedelta(minutes=5)).isoformat(),),
        )
        connection.execute(
            "INSERT INTO voice_generation_segment_candidates(candidate_id, segment_id, seed, status, worker_id, lease_id, lease_expires_at, created_at, updated_at) "
            "VALUES ('segment-candidate', 'segment', 2, 'queued', 'worker-1', 'candidate-lease-secret', ?, ?, ?)",
            ((now + timedelta(minutes=5)).isoformat(), now.isoformat(), now.isoformat()),
        )
        connection.execute(
            "UPDATE atomic_operations SET status = 'failed', worker_id='worker-1', "
            "lease_id='atomic-lease-secret', lease_expires_at=?, "
            "error_message = 'atomic private input', updated_at = ?",
            ((now + timedelta(minutes=5)).isoformat(), now.isoformat()),
        )
        connection.execute(
            "INSERT INTO media_workers(worker_id, capabilities_json, software_version, model_revisions_json, "
            "slots_json, slot_capacity_json, mode, registered_at, last_seen_at, heartbeat_expires_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "worker-1", json.dumps(["transcribe", "realtime_asr", "realtime_tts"]), "1.0",
                "{}", json.dumps({"transcribe": 1}), json.dumps({"realtime_asr": 1, "realtime_tts": 1}),
                "remote", now.isoformat(), now.isoformat(), (now + timedelta(minutes=1)).isoformat(), now.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO media_subscriptions(subscription_id, platform, creator_id, payload_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                "subscription-1", "youtube", "creator-1",
                json.dumps({"id": "subscription-1", "platform": "youtube", "creator_id": "creator-1", "feed_health": "error", "last_error": "feed token=sovoice_user_hidden", "status": "active"}),
                now.isoformat(), now.isoformat(),
            ),
        )
        for resource_type, resource_id in (
            ("realtime_operation", "asr-op"),
            ("realtime_operation", "asr-active"),
            ("realtime_tts", "realtime-generation"),
        ):
            connection.execute(
                "INSERT INTO request_resource_correlations(request_id, resource_type, resource_id, correlation_id, created_at) "
                "VALUES ('request-persisted', ?, ?, 'corr-persisted', ?)",
                (resource_type, resource_id, now.isoformat()),
            )
    with sqlite3.connect(workspace / "file-relay" / "relay.sqlite3") as connection:
        connection.execute(
            "INSERT INTO relay_uploads(session_id, owner_id, filename, total_size, final_sha256, chunk_size, "
            "received_size, next_chunk, chunks_json, status, created_at, expires_at, updated_at) "
            "VALUES ('aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'owner', 'audio.wav', 10, ?, 10, 10, 1, '[]', 'bound', ?, ?, ?)",
            ("a" * 64, now.isoformat(), (now + timedelta(minutes=5)).isoformat(), now.isoformat()),
        )
        connection.execute(
            "INSERT INTO relay_grants(token, session_id, worker_id, lease_id, expires_at, created_at) "
            "VALUES ('grant-token-secret', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'worker-1', 'relay-lease-secret', ?, ?)",
            ((now + timedelta(minutes=5)).isoformat(), now.isoformat()),
        )
    (workspace / ".download.tmp").write_bytes(b"temporary")


def test_admin_diagnostics_unifies_runtime_state_without_sensitive_payloads(tmp_path: Path) -> None:
    _seed_diagnostics(tmp_path)

    payload = AdminDiagnostics(tmp_path).snapshot(request_id="request-1")

    assert payload["schema_version"] == 1
    assert payload["request_id"] == "request-1"
    assert payload["media_stages"][0]["media_id"] == "media-1"
    assert payload["leases"][0]["lease_diagnostic_id"].startswith("lease-")
    realtime_tts_leases = [
        item for item in payload["leases"] if item["resource_type"] == "realtime_tts"
    ]
    assert [item["resource_id"] for item in realtime_tts_leases] == ["realtime-active"]
    realtime_asr_leases = [
        item for item in payload["leases"] if item["resource_type"] == "realtime_asr"
    ]
    assert [item["resource_id"] for item in realtime_asr_leases] == ["asr-active"]
    assert {
        "media_stage",
        "realtime_tts",
        "offline_tts",
        "voice_profile",
        "voice_design_validation",
        "voice_design_generation",
        "atomic_operation",
        "longform_segment",
        "longform_candidate",
        "relay_grant",
    }.issubset({item["resource_type"] for item in payload["leases"]})
    assert payload["workers"][0]["capabilities"] == ["realtime_asr", "realtime_tts", "transcribe"]
    assert payload["queue_backlog"]["by_domain"]["longform_tts"] == 1
    assert payload["queue_backlog"]["by_domain"]["voice_design_validation"] == 1
    assert payload["queue_backlog"]["by_domain"]["longform_candidate"] == 1
    assert payload["feed_health"][0]["health"] == "error"
    assert payload["temporary_files"]["count"] == 1
    assert payload["realtime_slots"]["asr"]["capacity"] == 1
    assert payload["realtime_slots"]["tts"]["capacity"] == 1
    assert payload["recent_errors"][0]["user_category"] == "authorization_required"
    assert payload["recent_errors"][0]["correlation_id"]
    assert {
        "media_stage",
        "realtime_asr",
        "realtime_tts",
        "voice_profile",
        "voice_design",
        "voice_design_validation",
        "voice_generation",
        "atomic_operation",
    }.issubset({item["resource_type"] for item in payload["recent_errors"]})
    encoded = json.dumps(payload)
    assert "lease-secret-value" not in encoded
    assert "sovoice_worker_verysecret" not in encoded
    assert "sovoice_user_hidden" not in encoded
    assert "source transcript text" not in encoded
    assert "grant-token-secret" not in encoded
    assert "relay-lease-secret" not in encoded
    assert "sovoice_user_validation-secret" not in encoded
    stage = next(item for item in payload["media_stages"] if item["stage_id"] == "stage-1")
    stage_lease = next(item for item in payload["leases"] if item["resource_type"] == "media_stage")
    stage_error = next(item for item in payload["recent_errors"] if item["resource_type"] == "media_stage")
    realtime_lease = next(item for item in payload["leases"] if item["resource_type"] == "realtime_asr")
    realtime_error = next(item for item in payload["recent_errors"] if item["resource_type"] == "realtime_asr")
    assert {
        stage["correlation_id"],
        stage_lease["correlation_id"],
        stage_error["correlation_id"],
        realtime_lease["correlation_id"],
        realtime_error["correlation_id"],
    } == {"corr-persisted"}
    for raw_lease in (
        "profile-lease-secret",
        "design-validation-secret",
        "design-generation-secret",
        "offline-lease-secret",
        "atomic-lease-secret",
        "segment-lease-secret",
        "candidate-lease-secret",
    ):
        assert raw_lease not in encoded


def test_admin_diagnostics_reads_file_relay_leases(tmp_path: Path) -> None:
    _seed_diagnostics(tmp_path)
    relay = FileRelayStore(tmp_path / "file-relay")
    body = b"relay"
    upload = relay.create_upload(
        "owner", "relay.wav", len(body), sha256(body).hexdigest(), chunk_size=len(body)
    )
    relay.append_chunk(
        upload["session_id"], "owner", 0, body, sha256(body).hexdigest()
    )
    relay.finalize_upload(upload["session_id"], "owner")
    relay.mark_bound(upload["session_id"], "media")
    relay.issue_download_grant(upload["session_id"], "worker", "lease")

    leases = AdminDiagnostics(tmp_path).snapshot(request_id="relay-test")["leases"]

    assert any(
        item["resource_type"] == "relay_grant"
        and item["resource_id"] == upload["session_id"]
        for item in leases
    )


def test_admin_diagnostics_api_requires_user_and_returns_request_correlation(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    _seed_diagnostics(workspace)

    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Diagnostics reader", "role": "reader"},
            headers=local_headers(host, port),
        )
        assert status == 201
        reader_credential = str(created["credential"])

        status, denied, _ = request_json(
            host,
            port,
            "GET",
            "/api/admin/diagnostics",
            headers={"Authorization": f"Bearer {reader_credential}"},
        )
        assert status == 403
        assert denied["error"] == "forbidden"

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            logged_request_id = connection.execute(
                "SELECT request_id FROM client_access_log ORDER BY event_id DESC LIMIT 1"
            ).fetchone()[0]
        assert logged_request_id

        status, diagnostics, response_headers = request_json(
            host,
            port,
            "GET",
            "/api/admin/diagnostics",
            headers={"X-SoVoice-Request-ID": "client-request-29"},
        )
        assert status == 200
        assert diagnostics["request_id"].startswith("req-")
        assert response_headers["x-sovoice-request-id"] == diagnostics["request_id"]
        status, retried, retry_headers = request_json(
            host,
            port,
            "GET",
            "/api/admin/diagnostics",
            headers={
                "X-SoVoice-Request-ID": response_headers["x-sovoice-request-id"]
            },
        )
        assert status == 200
        assert retried["request_id"] == diagnostics["request_id"]
        assert retry_headers["x-sovoice-request-id"] == diagnostics["request_id"]

        status, safe, safe_headers = request_json(
            host,
            port,
            "GET",
            "/api/admin/diagnostics",
            headers={"X-SoVoice-Request-ID": reader_credential},
        )
        assert status == 200
        assert safe["request_id"] != reader_credential
        assert safe_headers["x-sovoice-request-id"] != reader_credential
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            persisted = json.dumps(
                connection.execute("SELECT request_id FROM client_access_log").fetchall()
            )
        assert reader_credential not in persisted


def test_admin_diagnostics_api_works_before_any_media_exists(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "empty-workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, diagnostics, _ = request_json(
            host, port, "GET", "/api/admin/diagnostics"
        )

    assert status == 200
    assert diagnostics["media_stages"] == []
    assert diagnostics["queue_backlog"]["total"] == 0
    assert all(
        count == 0
        for count in diagnostics["queue_backlog"]["by_domain"].values()
    )


def test_user_error_categories_are_stable() -> None:
    assert user_error_category("worker_timeout", "", retryable=True) == "retryable"
    assert user_error_category("analysis_configuration_failed", "", retryable=False) == "configuration_required"
    assert user_error_category("authorization_required", "", retryable=False) == "authorization_required"
    assert user_error_category("selection_required", "", retryable=False) == "selection_required"
    assert user_error_category("asr_quality_failed", "", retryable=False) == "quality_gate_failed"
    assert user_error_category("drm_protected", "", retryable=False) == "permanently_unsupported"


def test_external_request_diagnostic_id_is_idempotent_and_hashes_credentials() -> None:
    issued = external_request_diagnostic_id("client-request")
    assert external_request_diagnostic_id(issued) == issued
    credential = "sovoice_user_super-secret"
    assert external_request_diagnostic_id(credential).startswith("req-")
    assert credential not in external_request_diagnostic_id(credential)


def _passing_beta_summary() -> dict[str, object]:
    summary = json.loads(
        Path("docs/evidence/v1-beta-evidence-2026-07-14.json").read_text(
            encoding="utf-8"
        )
    )
    for entry in summary["required_capabilities"]:
        entry["status"] = "passed"
    for entry in summary["lifecycle_checks"]:
        entry["status"] = "passed"
    return summary


def test_beta_gate_blocks_incomplete_conditional_realtime_evidence() -> None:
    summary = _passing_beta_summary()
    conditional = summary["conditional_realtime"]
    assert isinstance(conditional, dict)
    evidence = conditional["evidence"]
    assert isinstance(evidence, list)
    next(item for item in evidence if item["id"] == "npm").pop("reason")

    verdict = evaluate_beta_evidence(summary)

    assert verdict["passed"] is False
    assert verdict["status"] == "blocked"
    assert verdict["conditional_realtime"]["closed"] is True
    assert verdict["conditional_realtime"]["evidence_complete"] is False
    assert "conditional_realtime:npm:reason" in verdict["blockers"]


def test_beta_gate_accepts_complete_real_model_evidence(tmp_path: Path) -> None:
    summary = _passing_beta_summary()
    for sections in (
        summary["required_capabilities"],
        summary["lifecycle_checks"],
        summary["conditional_realtime"]["evidence"],
    ):
        for entry in sections:
            for source in entry.get("sources", [entry.get("source")]):
                if not source:
                    continue
                destination = tmp_path / source
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)
    verdict = evaluate_beta_evidence(summary, repository_root=tmp_path)

    assert verdict["passed"] is True
    assert verdict["status"] == "passed_with_realtime_disabled"
    assert verdict["conditional_realtime"]["closed"] is True
    assert verdict["conditional_realtime"]["evidence_complete"] is True
    assert verdict["blockers"] == []


def test_repository_beta_evidence_records_the_passed_offline_gate() -> None:
    summary = json.loads(
        Path("docs/evidence/v1-beta-evidence-2026-07-14.json").read_text(
            encoding="utf-8"
        )
    )

    verdict = evaluate_beta_evidence(summary)

    assert verdict["passed"] is True
    assert verdict["status"] == "passed_with_realtime_disabled"
    assert verdict["conditional_realtime"] == {
        "closed": True,
        "eligible": False,
        "evidence_complete": True,
    }
    assert verdict["blockers"] == []


def test_beta_gate_rejects_missing_source_unknown_and_duplicate_ids() -> None:
    summary = json.loads(
        Path("docs/evidence/v1-beta-evidence-2026-07-14.json").read_text(
            encoding="utf-8"
        )
    )
    broken = deepcopy(summary)
    broken["required_capabilities"][0]["source"] = "docs/evidence/deleted.json"
    broken["required_capabilities"][1]["id"] = "fabricated_capability"
    broken["lifecycle_checks"].append(deepcopy(broken["lifecycle_checks"][0]))

    verdict = evaluate_beta_evidence(broken)

    assert "required_capabilities:hub_fake_worker:source" in verdict["blockers"]
    assert "required_capabilities:fabricated_capability:unknown" in verdict["blockers"]
    assert "required_capabilities:real_platform_adapters:missing" in verdict["blockers"]
    assert "lifecycle_checks:temporary_and_orphan_cleanup:duplicate" in verdict["blockers"]


def test_beta_gate_rejects_source_substitution_and_incomplete_model_metadata() -> None:
    summary = json.loads(
        Path("docs/evidence/v1-beta-evidence-2026-07-14.json").read_text(
            encoding="utf-8"
        )
    )
    broken = deepcopy(summary)
    hub = next(item for item in broken["required_capabilities"] if item["id"] == "hub_fake_worker")
    hub["source"] = "README.md"
    adapters = next(item for item in broken["required_capabilities"] if item["id"] == "real_platform_adapters")
    adapters["sources"] = ["tests/test_rss_api.py"]
    qwen = next(item for item in broken["required_capabilities"] if item["id"] == "qwen_voice_design")
    qwen["kind"] = "evidence_gap"
    qwen["status"] = "passed"
    qwen.pop("model_revision")
    qwen.pop("runtime_version")

    verdict = evaluate_beta_evidence(broken)

    assert "required_capabilities:hub_fake_worker:source" in verdict["blockers"]
    assert "required_capabilities:real_platform_adapters:source" in verdict["blockers"]
    assert "required_capabilities:qwen_voice_design:kind" in verdict["blockers"]
    assert "required_capabilities:qwen_voice_design:model_revision" in verdict["blockers"]
    assert "required_capabilities:qwen_voice_design:runtime_version" in verdict["blockers"]


def _measured_output(*, duration: float = 8.0) -> dict[str, object]:
    return {
        "sha256": "a" * 64,
        "duration_seconds": duration,
        "generation_seconds": 4.0,
        "rtf": 0.5,
        "sample_rate": 24_000,
        "channels": 1,
    }


def test_qwen_voice_design_evidence_requires_real_candidates_metrics_and_lifecycle() -> None:
    report = {
        "schema_version": 1,
        "status": "passed",
        "hardware": {"chip": "Apple M2 Max"},
        "model": {
            "id": "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit",
            "revision": "f90d617701d9f7f4ca499291e0b57f2b3c2fd2ee",
        },
        "runtime": {"name": "mlx-audio", "version": "0.4.5"},
        "candidates": [
            {
                "prompt_id": prompt_id,
                "seed": index,
                "output": _measured_output(),
                "lifecycle": {
                    "artifact_recorded": True,
                    "audit_recorded": True,
                    "cleanup_verified": True,
                },
            }
            for index, prompt_id in enumerate(
                ("warm_storyteller", "neutral_news", "expressive_character"), start=1
            )
        ],
        "metrics": {"blind_naturalness": 4.2, "instruction_following": 4.1},
    }
    assert evaluate_qwen_voice_design_evidence(report) == []

    persisted = json.loads(
        Path("docs/evidence/qwen-voice-design-m2-max-2026-07-14.json").read_text()
    )
    assert evaluate_qwen_voice_design_evidence(persisted) == []
    persisted["metrics"]["blind_naturalness"] = 3.9
    assert evaluate_qwen_voice_design_evidence(persisted)

    for field, value in (
        ("blind_naturalness", True),
        ("instruction_following", float("inf")),
    ):
        invalid_metrics = deepcopy(report)
        invalid_metrics["metrics"][field] = value
        assert evaluate_qwen_voice_design_evidence(invalid_metrics)
    invalid_output = deepcopy(report)
    invalid_output["candidates"][0]["output"]["rtf"] = float("nan")
    assert evaluate_qwen_voice_design_evidence(invalid_output)


def test_longform_evidence_requires_all_measured_scenarios_and_cleanup() -> None:
    report = {
        "schema_version": 1,
        "status": "passed",
        "hardware": {"chip": "Apple M2 Max"},
        "model": {
            "id": "mlx-community/Fun-CosyVoice3-0.5B-2512-fp16",
            "revision": "18ccb7fbd7246e8cd3420d02f5dd28595cc0fcd9",
        },
        "runtime": {"name": "mlx-audio-plus", "version": "0.1.8"},
        "scenarios": [
            {
                "id": scenario_id,
                "passed": True,
                "output": _measured_output(duration=301 if scenario_id == "long_5m" else 8),
            }
            for scenario_id in (
                "short",
                "long_5m",
                "restart_resume",
                "segment_regeneration",
            )
        ],
        "lifecycle": {
            "temporary_cleanup": True,
            "orphan_cleanup": True,
            "audit_recorded": True,
        },
    }
    assert evaluate_longform_tts_evidence(report) == []

    persisted = json.loads(
        Path("docs/evidence/longform-tts-m2-max-2026-07-14.json").read_text()
    )
    assert evaluate_longform_tts_evidence(persisted) == []
    persisted["scenarios"][1]["output"]["duration_seconds"] = 299
    assert evaluate_longform_tts_evidence(persisted)

    for field, value in (
        ("duration_seconds", True),
        ("generation_seconds", float("inf")),
        ("rtf", float("nan")),
    ):
        invalid_metrics = deepcopy(report)
        invalid_metrics["scenarios"][0]["output"][field] = value
        assert evaluate_longform_tts_evidence(invalid_metrics)


def test_beta_gate_rejects_trivial_status_flip_even_with_updated_digest(
    tmp_path: Path,
) -> None:
    summary = json.loads(
        Path("docs/evidence/v1-beta-evidence-2026-07-14.json").read_text()
    )
    sections = [summary["required_capabilities"], summary["lifecycle_checks"]]
    sections.append(summary["conditional_realtime"]["evidence"])
    for entries in sections:
        for entry in entries:
            for source in entry.get("sources", [entry.get("source")]):
                if not source:
                    continue
                destination = tmp_path / source
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, destination)

    cosyvoice_entry = next(
        item
        for item in summary["required_capabilities"]
        if item["id"] == "cosyvoice_offline"
    )
    cosyvoice_path = tmp_path / cosyvoice_entry["source"]
    cosyvoice_report = json.loads(cosyvoice_path.read_text())
    cosyvoice_report["status"] = "passed"
    cosyvoice_report["quality"]["blind_naturalness"] = None
    rendered = json.dumps(cosyvoice_report, indent=2).encode()
    cosyvoice_path.write_bytes(rendered)
    cosyvoice_entry["status"] = "passed"
    cosyvoice_entry["source_sha256"] = sha256(rendered).hexdigest()

    verdict = evaluate_beta_evidence(summary, repository_root=tmp_path)

    assert "required_capabilities:cosyvoice_offline:verdict" in verdict["blockers"]
