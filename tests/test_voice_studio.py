from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import base64
import json
import os
import shutil
import sqlite3
import subprocess
from threading import Event, Thread
import time
from types import SimpleNamespace
import wave

import pytest

import sovoice.voice_studio as voice_studio_module
import sovoice.cosyvoice3_offline as offline_module
import sovoice.worker_runtime as worker_runtime_module
from sovoice.cosyvoice3_offline import COSYVOICE3_OFFLINE_REVISION
from sovoice.voice_profiles import VoiceProfileStore
from sovoice.voice_profile_errors import VoiceProfileConflictError
from sovoice.voice_studio import VoiceStudioStore, fake_voice_generation_result
from sovoice.longform_tts import aligned_original_range, punctuation_pause_frames
from sovoice.voice_studio_catalog import (
    DEFAULT_LANGUAGE_MODE,
    DEFAULT_SPEED,
    DEFAULT_STYLE,
    voice_generation_catalog,
)
from sovoice.access_control import LOCAL_USER_ID
from sovoice.cli import main as cli_main
from sovoice.config import load_config
from sovoice.file_relay import FileRelayStore
from sovoice.media_workflow import MediaStore
from sovoice.pipeline import Pipeline
from sovoice.realtime_asr import RealtimeStore
from sovoice.realtime_tts import RealtimeTTSStore
from sovoice.spoken_text import LANGUAGE_MODES
from sovoice.worker_runtime import LocalWorkerClient, build_worker_descriptor, run_worker_loop
from test_access_control_api import local_headers, request_json
from test_voice_profiles import _read_bytes, _worker_result
from test_media_workflow_api import worker_descriptor
from test_analysis_workflow import analysis_base_dir, complete_media, complete_summary
from test_web_api import get_json, make_base_dir, running_server


def _ready_profile(
    workspace: Path,
    owner_id: str = "owner",
    *,
    purposes: list[str] | None = None,
    purpose: str = "narration",
    expires_at: str | None = None,
) -> tuple[VoiceProfileStore, dict[str, object]]:
    profiles = VoiceProfileStore(workspace)
    authorization = profiles.create_authorization(
        owner_id=owner_id,
        voice_owner="Owner",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=purposes or ["narration"],
        expires_at=expires_at or (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        created_by=owner_id,
        evidence=None,
    )
    profile = profiles.create_profile(
        owner_id=owner_id,
        authorization_id=str(authorization["authorization_id"]),
        display_name="Studio voice",
        purpose=purpose,
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = profiles.claim_profile(
        "worker",
        {
            "capabilities": ["voice_profile_extraction"],
            "slots": {"voice_profile_extraction": 1},
            "model_revisions": {
                "voice_profile_extraction": "fake-voice-profile-v1"
            },
        },
    )
    assert lease is not None
    profiles.complete_profile("worker", str(lease["lease_id"]), _worker_result())
    return profiles, profiles.get_profile(owner_id, str(profile["profile_id"]))


def test_voice_generation_catalog_owns_entrypoint_defaults() -> None:
    catalog = voice_generation_catalog()
    assert DEFAULT_LANGUAGE_MODE == "auto"
    assert DEFAULT_STYLE == "neutral"
    assert DEFAULT_SPEED == "normal"
    assert [mode["id"] for mode in catalog["language_modes"]] == list(LANGUAGE_MODES)
    assert catalog["defaults"] == {
        "language_mode": DEFAULT_LANGUAGE_MODE,
        "style": DEFAULT_STYLE,
        "speed": DEFAULT_SPEED,
    }


def test_voice_generation_yields_to_realtime_tts_and_resumes_in_queue_order(
    tmp_path: Path,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Queued studio narration",
        seed=1,
    )
    RealtimeTTSStore(tmp_path)
    now = datetime.now(UTC).isoformat()
    with sqlite3.connect(tmp_path / "media.sqlite3") as connection:
        connection.execute(
            """
            INSERT INTO realtime_tts_generations(
                generation_id, owner_id, worker_id, lease_id,
                profile_audit_identity, status, snapshot_json,
                bytes_streamed, created_at, updated_at
            ) VALUES ('realtime', 'owner', 'worker', 'realtime-lease',
                      'voice', 'reserved', '{}', 0, ?, ?)
            """,
            (now, now),
        )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }

    assert studio.claim_generation("worker", worker) is None

    with sqlite3.connect(tmp_path / "media.sqlite3") as connection:
        connection.execute(
            "UPDATE realtime_tts_generations SET status = 'canceled' WHERE generation_id = 'realtime'"
        )
    resumed = studio.claim_generation("worker", worker)
    assert resumed is not None
    assert resumed["generation_id"] == generation["generation_id"]


def test_voice_generation_authorizes_profile_usage_and_freezes_audit_snapshot(
    tmp_path: Path,
) -> None:
    profiles, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)

    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Audited narration",
        seed=1,
    )

    usages = profiles.list_usage_audits("owner")
    assert len(usages) == 1
    assert usages[0]["purpose"] == "narration"
    assert generation["snapshot"]["voice_profile"]["usage_id"] == usages[0]["usage_id"]
    assert generation["snapshot"]["voice_profile"]["audit_identity"] == usages[0]["profile_audit_identity"]
    assert len(generation["snapshot"]["voice_profile"]["snapshot_sha256"]) == 64


@pytest.mark.parametrize(
    ("invalid", "expected_message"),
    [
        ("expired", "voice authorization has expired"),
        (
            "wrong-purpose",
            "requested purpose is outside the voice authorization scope",
        ),
        (
            "corrupt",
            "voice profile is not ready for generation",
        ),
    ],
)
def test_voice_generation_rejects_invalid_profile_usage_without_usage_audit(
    tmp_path: Path,
    invalid: str,
    expected_message: str,
) -> None:
    if invalid == "expired":
        profiles, profile = _ready_profile(tmp_path)
        with sqlite3.connect(tmp_path / "media.sqlite3") as connection:
            connection.execute(
                "UPDATE voice_authorizations SET expires_at = ? WHERE authorization_id = ?",
                (
                    (datetime.now(UTC) - timedelta(seconds=1)).isoformat(),
                    profile["authorization"]["authorization_id"],
                ),
            )
    elif invalid == "wrong-purpose":
        profiles, profile = _ready_profile(
            tmp_path,
            purposes=["accessibility"],
            purpose="accessibility",
        )
    else:
        profiles, profile = _ready_profile(tmp_path)
        (tmp_path / "voice-studio" / "profiles" / str(profile["profile_id"]) / "reference.wav").write_bytes(b"corrupt")
    studio = VoiceStudioStore(tmp_path)

    with pytest.raises(VoiceProfileConflictError, match=expected_message):
        studio.create_generation(
            owner_id="owner",
            profile_id=str(profile["profile_id"]),
            text="Must not queue",
            seed=2,
        )

    assert profiles.list_usage_audits("owner") == []
    assert studio.list_generations("owner") == []


def test_generation_insert_failure_rolls_back_usage_audit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profiles, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)

    def fail_insert(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("forced generation insert failure")

    monkeypatch.setattr(studio.generations, "insert", fail_insert)
    with pytest.raises(sqlite3.OperationalError):
        studio.create_generation(
            owner_id="owner",
            profile_id=str(profile["profile_id"]),
            text="Rollback me",
            seed=3,
        )
    assert profiles.list_usage_audits("owner") == []


def _worker_wav_result() -> dict[str, object]:
    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24_000)
        audio.writeframes(b"\x00\x00" * 2_400)
    data = output.getvalue()
    return {
        "audio_base64": base64.b64encode(data).decode("ascii"),
        "sha256": sha256(data).hexdigest(),
        "sample_rate": 24_000,
        "channels": 1,
        "sample_width": 2,
        "backend": "fake-tts",
        "backend_version": "fake-tts-v1",
    }


def _tts_worker_descriptor(worker_id: str) -> dict[str, object]:
    descriptor = worker_descriptor(worker_id, capabilities=["offline_tts"])
    descriptor["model_revisions"] = {"offline_tts": "fake-tts-v1"}
    return descriptor


def _cosy_ready_profile(workspace: Path) -> dict[str, object]:
    reference = base64.b64decode(str(_worker_wav_result()["audio_base64"]))
    profiles = VoiceProfileStore(workspace)
    profile = profiles.create_ai_designed_profile(
        owner_id="owner",
        display_name="Cosy narrator",
        source={
            "type": "ai_voice_design",
            "batch_id": "batch-1",
            "preview_text": "这是参考音频。",
        },
        reference_audio=reference,
        reference_sha256=sha256(reference).hexdigest(),
        backend_revision=COSYVOICE3_OFFLINE_REVISION,
    )
    lease = profiles.claim_profile(
        "cosy-worker",
        {
            "capabilities": ["voice_profile_extraction"],
            "slots": {"voice_profile_extraction": 1},
            "model_revisions": {
                "voice_profile_extraction": COSYVOICE3_OFFLINE_REVISION
            },
        },
    )
    assert lease is not None
    result = _worker_result(
        speaker_id="synthetic-design",
        source_sha256=sha256(reference).hexdigest(),
    )
    result["reference_audio"] = {
        "filename": "reference.wav",
        "data_base64": base64.b64encode(reference).decode("ascii"),
        "sha256": sha256(reference).hexdigest(),
    }
    feature = b"\x00" * (192 * 4)
    result["feature"] = {
        "data_base64": base64.b64encode(feature).decode("ascii"),
        "sha256": sha256(feature).hexdigest(),
    }
    result["cache"] = [
        {
            "name": "cosyvoice3-speaker-embedding.f32",
            "data_base64": base64.b64encode(feature).decode("ascii"),
            "sha256": sha256(feature).hexdigest(),
        }
    ]
    result["reference_text"] = "这是参考音频。"
    result["backend"] = offline_module.COSYVOICE3_PROFILE_BACKEND
    result["backend_revision"] = COSYVOICE3_OFFLINE_REVISION
    profiles.complete_profile("cosy-worker", str(lease["lease_id"]), result)
    return profiles.get_profile("owner", str(profile["profile_id"]))


def test_cosyvoice_profile_freezes_real_backend_and_only_real_worker_claims(
    tmp_path: Path,
) -> None:
    profile = _cosy_ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="真实 CosyVoice 生成",
        seed=19,
    )

    assert generation["snapshot"]["backend"] == "cosyvoice3-offline"
    assert generation["snapshot"]["backend_version"] == COSYVOICE3_OFFLINE_REVISION
    assert (
        studio.claim_generation("fake-worker", _tts_worker_descriptor("fake-worker"))
        is None
    )
    lease = studio.claim_generation(
        "cosy-worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": COSYVOICE3_OFFLINE_REVISION},
        },
    )
    assert lease is not None
    assert lease["generation_id"] == generation["generation_id"]
    assert lease["input"]["snapshot"]["backend"] == "cosyvoice3-offline"


def test_cosyvoice_profile_with_unpinned_revision_never_falls_back_to_fake(
    tmp_path: Path,
) -> None:
    profile = _cosy_ready_profile(tmp_path)
    with sqlite3.connect(tmp_path / "media.sqlite3") as connection:
        connection.execute(
            "UPDATE voice_profiles SET backend_revision = 'unexpected' WHERE profile_id = ?",
            (profile["profile_id"],),
        )
    with pytest.raises(VoiceProfileConflictError, match="revision"):
        VoiceStudioStore(tmp_path).create_generation(
            owner_id="owner",
            profile_id=str(profile["profile_id"]),
            text="不能静默回退",
            seed=19,
        )


def test_longform_workers_only_claim_matching_backend_revision(tmp_path: Path) -> None:
    real_profile = _cosy_ready_profile(tmp_path)
    _, fake_profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    real_generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(real_profile["profile_id"]),
        text="真实长文句子。" * 60,
        seed=19,
    )
    fake_generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(fake_profile["profile_id"]),
        text="测试长文句子。" * 60,
        seed=20,
    )

    fake_lease = studio.claim_generation(
        "fake-worker", _tts_worker_descriptor("fake-worker")
    )
    assert fake_lease is not None
    assert fake_lease["generation_id"] == fake_generation["generation_id"]
    assert fake_lease["input"]["snapshot"]["backend"] == "fake-tts"
    real_lease = studio.claim_generation(
        "real-worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": COSYVOICE3_OFFLINE_REVISION},
        },
    )
    assert real_lease is not None
    assert real_lease["generation_id"] == real_generation["generation_id"]
    assert real_lease["input"]["snapshot"]["backend"] == "cosyvoice3-offline"


def test_cosyvoice_worker_fetches_profile_reference_for_active_generation_lease(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    profile = _cosy_ready_profile(workspace)
    reference = base64.b64decode(str(_worker_wav_result()["audio_base64"]))
    feature = b"\x00" * (192 * 4)
    generation = VoiceStudioStore(workspace).create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="跨设备生成",
        seed=19,
    )
    base_dir = make_base_dir(tmp_path)
    worker = {
        **worker_descriptor("cosy-worker", capabilities=["offline_tts"]),
        "model_revisions": {"offline_tts": COSYVOICE3_OFFLINE_REVISION},
    }

    with running_server(base_dir, workspace) as (host, port):
        status, registered, _ = request_json(
            host, port, "POST", "/api/workers/register", worker
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/cosy-worker/voice-generations/claim",
            {},
        )
        assert status == 200, claimed
        lease = claimed["lease"]
        assert lease["generation_id"] == generation["generation_id"]
        status, fetched = _read_bytes(
            host,
            port,
            "/api/workers/cosy-worker/voice-generations/"
            f"{generation['generation_id']}/reference/{lease['lease_id']}",
            {},
        )
        feature_status, fetched_feature = _read_bytes(
            host,
            port,
            "/api/workers/cosy-worker/voice-generations/"
            f"{generation['generation_id']}/feature/{lease['lease_id']}",
            {},
        )

    assert status == 200
    assert fetched == reference
    assert feature_status == 200
    assert fetched_feature == feature


def test_local_worker_completes_cosyvoice_generation_with_real_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    profile = _cosy_ready_profile(workspace)
    studio = VoiceStudioStore(workspace)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="生产链路生成",
        seed=19,
    )

    calls: list[dict[str, object]] = []

    class Model:
        def __init__(self):
            self._speaker_encoder = lambda *_args, **_kwargs: [0.0] * 192

        def _ensure_model_loaded(self):
            return None

        def _ensure_tokenizers_loaded(self):
            return None

        def generate(self, **kwargs):
            calls.append(kwargs)
            yield SimpleNamespace(audio=[0.0] * 2_400)

    monkeypatch.setattr(
        offline_module, "_load_cosyvoice3_offline_model", lambda: Model()
    )
    client = LocalWorkerClient(
        MediaStore(workspace),
        voice_store=VoiceProfileStore(workspace),
        voice_studio=studio,
    )
    descriptor = {
        **worker_descriptor("cosy-worker", capabilities=["offline_tts"]),
        "model_revisions": {"offline_tts": COSYVOICE3_OFFLINE_REVISION},
    }
    client.register(descriptor)
    lease = client.claim_voice_generation("cosy-worker")
    assert lease is not None

    worker_runtime_module._process_voice_generation_lease(
        client, "cosy-worker", lease
    )

    completed = studio.get_generation("owner", str(generation["generation_id"]))
    assert len(calls) == 1
    assert completed["status"] == "completed"
    assert completed["snapshot"]["backend"] == "cosyvoice3-offline"
    assert completed["master"]["sample_rate"] == 24_000


def _complete_store_generation(
    studio: VoiceStudioStore, generation_id: str
) -> dict[str, object]:
    lease = studio.claim_generation(
        "fake-tts-worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": "fake-tts-v1"},
        },
    )
    assert lease is not None
    assert lease["generation_id"] == generation_id
    return studio.complete_generation(
        "fake-tts-worker",
        str(lease["lease_id"]),
        fake_voice_generation_result(lease),
    )


def test_voice_studio_freezes_snapshot_and_writes_native_pcm16_wav(
    tmp_path: Path,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)

    first = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text=" Hello   世界 ",
        seed=7,
    )
    second = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text=" Hello   世界 ",
        speed="slow",
        seed=7,
    )

    assert first["generation_id"] != second["generation_id"]
    assert first["snapshot"]["original_text"] == " Hello   世界 "
    assert first["snapshot"]["spoken_text"] == "Hello 世界"
    assert first["snapshot"]["style"] == {
        "preset": "neutral",
        "instruction": "Speak clearly with a neutral, natural delivery.",
        "preset_version": "voice-style-presets-v1",
    }
    assert first["snapshot"]["speed"] == {
        "preset": "normal",
        "multiplier": 1.0,
    }
    assert second["snapshot"]["speed"]["multiplier"] == 0.9
    first = _complete_store_generation(studio, str(first["generation_id"]))
    master = tmp_path / first["master"]["path"]
    with wave.open(str(master), "rb") as audio:
        assert audio.getframerate() == 24_000
        assert audio.getnchannels() == 1
        assert audio.getsampwidth() == 2


def test_voice_studio_exports_preserve_master_and_deletion_clears_content(
    tmp_path: Path,
) -> None:
    profiles, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Export me",
        style="storytelling",
        speed="fast",
        seed=9,
    )
    generation = _complete_store_generation(studio, str(generation["generation_id"]))
    master = tmp_path / generation["master"]["path"]
    original = master.read_bytes()
    export = studio.create_export(
        owner_id="owner",
        generation_id=str(generation["generation_id"]),
        format="wav",
        sample_rate=48_000,
    )
    assert master.read_bytes() == original
    with wave.open(str(tmp_path / export["path"]), "rb") as audio:
        assert audio.getframerate() == 48_000
    for format in ("flac", "mp3"):
        derived = studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format=format,
        )
        assert (tmp_path / derived["path"]).stat().st_size > 0
    assert master.read_bytes() == original

    profiles.delete_profile("owner", str(profile["profile_id"]))
    historical = studio.get_generation("owner", str(generation["generation_id"]))
    assert historical["snapshot"]["voice_profile"]["audit_identity"]
    assert master.exists()

    deleted = studio.delete_generation("owner", str(generation["generation_id"]))
    assert not master.parent.exists()
    with pytest.raises(FileNotFoundError):
        studio.get_generation("owner", str(generation["generation_id"]))
    assert studio.deletion_events("owner") == [
        {
            "generation_id": generation["generation_id"],
            "owner_id": "owner",
            "deleted_at": deleted["deleted_at"],
        }
    ]


def test_voice_export_database_failure_removes_unpublished_audio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Do not orphan this export",
        seed=12,
    )
    generation = _complete_store_generation(
        studio, str(generation["generation_id"])
    )
    generation_dir = tmp_path / "voice-generations" / str(
        generation["generation_id"]
    )

    def fail_export_insert(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("forced export insert failure")

    monkeypatch.setattr(studio.generations, "add_export", fail_export_insert)
    with pytest.raises(sqlite3.OperationalError, match="forced export insert failure"):
        studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format="wav",
            sample_rate=48_000,
        )

    assert studio.get_generation(
        "owner", str(generation["generation_id"])
    )["exports"] == []
    assert [path.name for path in generation_dir.iterdir()] == ["master.wav"]


def test_voice_export_conversion_failure_removes_temporary_audio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Do not keep partial audio",
        seed=14,
    )
    generation = _complete_store_generation(
        studio, str(generation["generation_id"])
    )
    generation_dir = tmp_path / "voice-generations" / str(
        generation["generation_id"]
    )

    def fail_conversion(_source: Path, target: Path, _sample_rate: int) -> None:
        target.write_bytes(b"partial")
        raise OSError("forced export conversion failure")

    monkeypatch.setattr(voice_studio_module, "_derive_wav", fail_conversion)
    with pytest.raises(OSError, match="forced export conversion failure"):
        studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format="wav",
            sample_rate=48_000,
        )

    assert studio.get_generation(
        "owner", str(generation["generation_id"])
    )["exports"] == []
    assert [path.name for path in generation_dir.iterdir()] == ["master.wav"]


def _completed_generation_for_deletion(
    tmp_path: Path,
) -> tuple[VoiceStudioStore, dict[str, object], Path]:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Delete this safely",
        seed=13,
    )
    generation = _complete_store_generation(
        studio, str(generation["generation_id"])
    )
    generation_dir = tmp_path / "voice-generations" / str(
        generation["generation_id"]
    )
    return studio, generation, generation_dir


def test_voice_generation_delete_rename_failure_preserves_record_and_audio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, generation_dir = _completed_generation_for_deletion(
        tmp_path
    )
    original_replace = Path.replace

    def fail_generation_stage(source: Path, target: Path) -> Path:
        if source == generation_dir:
            raise OSError("forced delete staging failure")
        return original_replace(source, target)

    monkeypatch.setattr(Path, "replace", fail_generation_stage)
    with pytest.raises(OSError, match="forced delete staging failure"):
        studio.delete_generation("owner", str(generation["generation_id"]))

    assert studio.get_generation(
        "owner", str(generation["generation_id"])
    )["status"] == "completed"
    assert generation_dir.joinpath("master.wav").exists()
    assert studio.deletion_events("owner") == []


def test_voice_generation_delete_database_failure_restores_staged_audio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, generation_dir = _completed_generation_for_deletion(
        tmp_path
    )

    def fail_delete(*args: object, **kwargs: object) -> None:
        raise sqlite3.OperationalError("forced generation delete failure")

    monkeypatch.setattr(studio.generations, "delete", fail_delete)
    with pytest.raises(sqlite3.OperationalError, match="forced generation delete failure"):
        studio.delete_generation("owner", str(generation["generation_id"]))

    assert studio.get_generation(
        "owner", str(generation["generation_id"])
    )["status"] == "completed"
    assert generation_dir.joinpath("master.wav").exists()
    assert not list((tmp_path / "voice-generations").glob(".delete-*"))
    assert studio.deletion_events("owner") == []


def test_voice_generation_delete_cleanup_failure_is_persisted_and_reconciled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, generation_dir = _completed_generation_for_deletion(
        tmp_path
    )
    real_rmtree = shutil.rmtree

    def fail_cleanup(path: object, *args: object, **kwargs: object) -> None:
        raise OSError("forced staged cleanup failure")

    monkeypatch.setattr(shutil, "rmtree", fail_cleanup)
    deleted = studio.delete_generation("owner", str(generation["generation_id"]))
    assert deleted["generation_id"] == generation["generation_id"]
    assert deleted["cleanup_pending"] is True

    with pytest.raises(FileNotFoundError):
        studio.get_generation("owner", str(generation["generation_id"]))
    assert not generation_dir.exists()
    assert len(list((tmp_path / "voice-generations").glob(".delete-*"))) == 1
    assert studio.deletion_events("owner") == [
        {
            "generation_id": generation["generation_id"],
            "owner_id": "owner",
            "deleted_at": studio.deletion_events("owner")[0]["deleted_at"],
        }
    ]

    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    restarted = VoiceStudioStore(tmp_path)
    assert not list((tmp_path / "voice-generations").glob(".delete-*"))
    assert restarted.reconcile_deletions() == 0


def test_voice_generation_delete_cleanup_failure_returns_http_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    studio = VoiceStudioStore(workspace)
    generation = studio.create_generation(
        owner_id=LOCAL_USER_ID,
        profile_id=str(profile["profile_id"]),
        text="Delete over HTTP",
        seed=17,
    )
    generation = _complete_store_generation(
        studio, str(generation["generation_id"])
    )
    base_dir = make_base_dir(tmp_path)
    real_rmtree = shutil.rmtree

    def fail_cleanup(path: object, *args: object, **kwargs: object) -> None:
        raise OSError("forced HTTP cleanup failure")

    with running_server(base_dir, workspace) as (host, port):
        monkeypatch.setattr(shutil, "rmtree", fail_cleanup)
        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/generations/{generation['generation_id']}",
            headers=local_headers(host, port),
        )
        monkeypatch.setattr(shutil, "rmtree", real_rmtree)

    assert status == 200, deleted
    assert deleted["status"] == "deleted"
    assert deleted["deletion"]["cleanup_pending"] is True
    with pytest.raises(FileNotFoundError):
        studio.get_generation(LOCAL_USER_ID, str(generation["generation_id"]))


def test_voice_studio_http_and_cli_share_neutral_normal_contract(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, studio_html = _read_bytes(host, port, "/voice-studio", {})
        assert status == 200
        assert b'id="voice-form"' in studio_html
        assert b'id="voice-style"' in studio_html
        assert b'id="voice-speed"' in studio_html
        assert b'<option value="neutral">' not in studio_html
        status, catalog, _ = request_json(
            host,
            port,
            "GET",
            "/api/voice/generation-catalog",
            headers=local_headers(host, port),
        )
        assert status == 200, catalog
        assert [item["id"] for item in catalog["catalog"]["styles"]] == [
            "neutral",
            "storytelling",
            "calm",
            "energetic",
            "custom",
        ]
        status, payload, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {"profile_id": profile["profile_id"], "text": "HTTP voice", "seed": 3},
            headers=local_headers(host, port),
        )
        assert status == 201, payload
        generation = payload["generation"]
        assert generation["snapshot"]["style"]["preset"] == "neutral"
        assert generation["snapshot"]["speed"]["preset"] == "normal"
        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            _tts_worker_descriptor("http-tts-worker"),
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/http-tts-worker/voice-generations/claim",
            {},
        )
        assert status == 200, claimed
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/http-tts-worker/voice-generations/{claimed['lease']['lease_id']}/complete",
            _worker_wav_result(),
        )
        assert status == 200, completed
        status, audio = _read_bytes(
            host,
            port,
            f"/api/voice/generations/{generation['generation_id']}/assets/master",
            local_headers(host, port),
        )
        assert status == 200
        assert audio.startswith(b"RIFF")
        status, exported, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation['generation_id']}/exports",
            {"format": "wav", "sample_rate": 48_000},
            headers=local_headers(host, port),
        )
        assert status == 201, exported
        assert exported["export"]["sample_rate"] == 48_000
        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/generations/{generation['generation_id']}",
            headers=local_headers(host, port),
        )
        assert status == 200, deleted
        assert deleted["status"] == "deleted"
        assert (
            cli_main(
                [
                    "voice-generate",
                    "--profile-id",
                    str(profile["profile_id"]),
                    "--text",
                    "CLI voice",
                    "--seed",
                    "4",
                    "--hub",
                    f"http://{host}:{port}",
                ]
            )
            == 0
        )
        cli_payload = json.loads(capsys.readouterr().out)
        assert cli_payload["generation"]["snapshot"]["style"]["preset"] == "neutral"
        assert cli_payload["generation"]["snapshot"]["speed"]["preset"] == "normal"
        assert cli_payload["generation"]["snapshot"]["request_id"]
        assert cli_payload["generation"]["snapshot"]["correlation_id"].startswith("corr-")
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert connection.execute(
                "SELECT 1 FROM request_resource_correlations "
                "WHERE resource_type='voice_generation' AND resource_id=?",
                (cli_payload["generation"]["generation_id"],),
            ).fetchone()


def test_longform_segment_revision_is_operable_through_public_hub_contract(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    studio = VoiceStudioStore(workspace)
    generation = studio.create_generation(
        owner_id=LOCAL_USER_ID,
        profile_id=str(profile["profile_id"]),
        text="".join(f"主题{index}包含完整论点、证据和结论。" for index in range(40)),
        seed=4100,
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    while generation["status"] != "completed":
        lease = studio.claim_generation("worker", worker)
        assert lease is not None
        generation = studio.complete_generation(
            "worker", str(lease["lease_id"]), fake_voice_generation_result(lease)
        )

    generation_id = str(generation["generation_id"])
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation_id}/segments/0/candidates",
            {"seed": 9999},
            headers=local_headers(host, port),
        )
        assert status == 202, created
        candidate_id = str(created["candidate"]["candidate_id"])

        lease = studio.claim_generation("worker", worker)
        assert lease is not None
        studio.complete_generation(
            "worker", str(lease["lease_id"]), fake_voice_generation_result(lease)
        )
        status, candidate_audio = _read_bytes(
            host,
            port,
            f"/api/voice/generations/{generation_id}/segments/0/candidates/{candidate_id}/audio",
            local_headers(host, port),
        )
        assert status == 200
        assert candidate_audio.startswith(b"RIFF")

        status, accepted, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation_id}/segments/0/candidates/{candidate_id}/accept",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200, accepted
        assert accepted["generation"]["segments"][0]["seed"] == 9999
        status, current_audio = _read_bytes(
            host,
            port,
            f"/api/voice/generations/{generation_id}/segments/0/audio",
            local_headers(host, port),
        )
        assert status == 200
        assert current_audio == candidate_audio

        status, second, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation_id}/segments/0/candidates",
            {"seed": 9998},
            headers=local_headers(host, port),
        )
        assert status == 202, second
        second_id = str(second["candidate"]["candidate_id"])
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation_id}/segments/0/candidates/{second_id}/reject",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200, rejected
        assert rejected["generation"]["segments"][0]["candidates"] == []


def test_media_summary_narration_is_a_separate_storytelling_generation(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = analysis_base_dir(tmp_path)

    with running_server(base_dir, workspace) as (host, port):
        media_url = "https://youtu.be/narrated-summary"
        media_id = complete_media(host, port, url=media_url)
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            original_context = connection.execute(
                "SELECT request_id, correlation_id FROM media_entries WHERE media_id = ?",
                (media_id,),
            ).fetchone()
        assert original_context and all(original_context)
        status, repeated, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {"url": media_url},
            headers={
                **local_headers(host, port),
                "X-SoVoice-Request-ID": "repeated-media-request",
            },
        )
        assert status == 200, repeated
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert connection.execute(
                "SELECT request_id, correlation_id FROM media_entries WHERE media_id = ?",
                (media_id,),
            ).fetchone() == original_context
            media_links = connection.execute(
                "SELECT request_id, correlation_id FROM request_resource_correlations "
                "WHERE resource_type='media' AND resource_id=?",
                (media_id,),
            ).fetchall()
        assert len(media_links) >= 2
        assert len({row[0] for row in media_links}) == len(media_links)
        detail = complete_summary(host, port, media_id, summary_kind="retelling")
        summary = next(item for item in detail["summaries"] if item["is_current"])

        request_id = "summary-narration-request"
        status, created, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/summary-narrations",
            {"profile_id": profile["profile_id"]},
            headers={
                **local_headers(host, port),
                "X-SoVoice-Request-ID": request_id,
            },
        )
        assert status == 201, created
        generation = created["generation"]
        assert generation["snapshot"]["original_text"] == summary["summary"]
        assert generation["snapshot"]["style"]["preset"] == "storytelling"
        assert generation["snapshot"]["speed"]["preset"] == "normal"
        assert generation["snapshot"]["request_id"].startswith("req-")
        assert generation["snapshot"]["request_id"] != request_id
        assert generation["snapshot"]["source"] == {
            "kind": "media_summary",
            "media_id": media_id,
            "summary_id": summary["summary_id"],
            "summary_version": summary["version"],
        }

        status, refreshed = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert [item["generation_id"] for item in refreshed["summary_narrations"]] == [
            generation["generation_id"]
        ]

        status, diagnostics, _ = request_json(
            host, port, "GET", "/api/admin/diagnostics"
        )
        assert status == 200
        correlation = next(
            item
            for item in diagnostics["correlations"]
            if item["generation_id"] == generation["generation_id"]
        )
        assert correlation["request_id"] == generation["snapshot"]["request_id"]
        assert correlation["media_id"] == media_id
        assert correlation["stage_ids"]
        assert correlation["lease_diagnostic_ids"]
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            summary_stage = connection.execute(
                "SELECT stage.stage_id, stage.correlation_id "
                "FROM processing_stages AS stage "
                "JOIN media_summary_versions AS summary ON summary.run_id = stage.analysis_run_id "
                "WHERE summary.summary_id = ?",
                (summary["summary_id"],),
            ).fetchone()
        assert summary_stage is not None
        assert correlation["stage_ids"] == [summary_stage[0]]
        assert correlation["correlation_id"] == summary_stage[1]
        assert correlation["correlation_id"] not in {row[1] for row in media_links}
        assert summary["summary"] not in json.dumps(diagnostics)

        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            _tts_worker_descriptor("summary-tts-worker"),
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/summary-tts-worker/voice-generations/claim",
            {},
        )
        assert status == 200, claimed
        assert claimed["lease"]["generation_id"] == generation["generation_id"]
        status, failed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/summary-tts-worker/voice-generations/{claimed['lease']['lease_id']}/fail",
            {"message": "temporary model failure", "retryable": False},
        )
        assert status == 200, failed
        assert failed["generation"]["status"] == "failed"

        status, retried, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation['generation_id']}/retry",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200, retried
        assert retried["generation"]["status"] == "queued"
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/summary-tts-worker/voice-generations/claim",
            {},
        )
        assert status == 200, claimed
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/summary-tts-worker/voice-generations/{claimed['lease']['lease_id']}/complete",
            _worker_wav_result(),
        )
        assert status == 200, completed
        assert completed["generation"]["status"] == "completed"

        status, audio = _read_bytes(
            host,
            port,
            f"/api/voice/generations/{generation['generation_id']}/assets/master",
            local_headers(host, port),
        )
        assert status == 200
        assert audio.startswith(b"RIFF")
        status, exported, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/generations/{generation['generation_id']}/exports",
            {"format": "wav", "sample_rate": 48_000},
            headers=local_headers(host, port),
        )
        assert status == 201, exported

        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/generations/{generation['generation_id']}",
            headers=local_headers(host, port),
        )
        assert status == 200, deleted
        status, after_delete = get_json(host, port, f"/api/media/{media_id}")
        assert status == 200
        assert after_delete["summaries"][0]["summary_id"] == summary["summary_id"]
        assert after_delete["summary_narrations"] == []


def test_summary_narration_long_text_reuses_recoverable_segments(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    summary = "".join(
        f"第{index}段总结说明一个完整主题，并给出证据和结论。"
        for index in range(1, 45)
    )

    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text=summary,
        style="storytelling",
        speed="normal",
        source={
            "kind": "media_summary",
            "media_id": "youtube:long-summary",
            "summary_id": "summary-long",
            "summary_version": 1,
        },
        seed=22,
    )

    assert len(generation["segments"]) > 1
    first = studio.claim_generation(
        "worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": "fake-tts-v1"},
        },
    )
    assert first is not None
    partial = studio.complete_generation(
        "worker", first["lease_id"], fake_voice_generation_result(first)
    )
    verified_sha = partial["segments"][0]["sha256"]
    restarted = VoiceStudioStore(tmp_path)
    next_lease = restarted.claim_generation(
        "worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": "fake-tts-v1"},
        },
    )
    assert next_lease is not None
    assert next_lease["segment_index"] == 1
    assert restarted.get_generation("owner", generation["generation_id"])["segments"][0][
        "sha256"
    ] == verified_sha


def test_browser_media_summary_narration_drives_hub_and_fake_worker(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = analysis_base_dir(tmp_path)

    with running_server(base_dir, workspace) as (host, port):
        media_id = complete_media(
            host,
            port,
            url="https://youtu.be/browser-summary-narration",
        )
        complete_summary(host, port, media_id, summary_kind="retelling")
        worker = _tts_worker_descriptor("browser-summary-tts-worker")
        browser_result = subprocess.run(
            [
                "node",
                "tests/media_summary_narration_browser.mjs",
                json.dumps(
                    {
                        "baseUrl": f"http://{host}:{port}",
                        "mediaId": media_id,
                        "worker": worker,
                        "workerResult": _worker_wav_result(),
                    }
                ),
            ],
            check=False,
            capture_output=True,
            text=True,
        )
        assert browser_result.returncode == 0, (
            browser_result.stderr or browser_result.stdout
        )


def test_voice_generation_mutations_reject_cross_origin_requests(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {"profile_id": profile["profile_id"], "text": "Blocked request"},
            headers={"Origin": "https://evil.example"},
        )
        assert status == 403, rejected
        assert rejected["error"] == "forbidden"

        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            _tts_worker_descriptor("origin-worker"),
        )
        assert status == 200, registered
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/origin-worker/voice-generations/claim",
            {},
            headers={"Origin": "https://evil.example"},
        )
        assert status == 403, rejected
        assert rejected["error"] == "forbidden"


def test_voice_studio_mcp_uses_same_defaults(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "MCP user", "role": "user"},
            headers=local_headers(host, port),
        )
        assert status == 201, created
        identity = created["identity"]
        credential = str(created["credential"])
        _, profile = _ready_profile(workspace, str(identity["identity_id"]))
        status, payload, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "generate_voice",
                    "arguments": {
                        "profile_id": profile["profile_id"],
                        "text": "MCP voice",
                        "seed": 5,
                    },
                },
            },
            headers={"Authorization": f"Bearer {credential}"},
        )
        assert status == 200, payload
        result = json.loads(payload["result"]["content"][0]["text"])
        assert result["generation"]["snapshot"]["style"]["preset"] == "neutral"
        assert result["generation"]["snapshot"]["speed"]["preset"] == "normal"
        assert result["generation"]["snapshot"]["request_id"]
        assert result["generation"]["snapshot"]["correlation_id"].startswith("corr-")
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert connection.execute(
                "SELECT 1 FROM request_resource_correlations "
                "WHERE resource_type='voice_generation' AND resource_id=?",
                (result["generation"]["generation_id"],),
            ).fetchone()
        generation = _complete_store_generation(
            VoiceStudioStore(workspace),
            str(result["generation"]["generation_id"]),
        )
        generation_id = str(generation["generation_id"])

        def call_tool(name: str, arguments: dict[str, object]) -> dict[str, object]:
            tool_status, tool_payload, _ = request_json(
                host,
                port,
                "POST",
                "/mcp",
                {
                    "jsonrpc": "2.0",
                    "id": name,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                },
                headers={"Authorization": f"Bearer {credential}"},
            )
            assert tool_status == 200, tool_payload
            assert "error" not in tool_payload, tool_payload
            return json.loads(tool_payload["result"]["content"][0]["text"])

        listed = call_tool("list_voice_generations", {})
        assert [item["generation_id"] for item in listed["generations"]] == [
            generation_id
        ]
        fetched = call_tool(
            "get_voice_generation", {"generation_id": generation_id}
        )
        assert fetched["generation"]["generation_id"] == generation_id
        exported = call_tool(
            "export_voice_generation",
            {
                "generation_id": generation_id,
                "format": "wav",
                "sample_rate": 48_000,
            },
        )
        assert exported["export"]["sample_rate"] == 48_000
        asset = call_tool(
            "get_voice_generation_asset", {"generation_id": generation_id}
        )
        assert base64.b64decode(asset["audio_base64"]).startswith(b"RIFF")
        deleted = call_tool(
            "delete_voice_generation", {"generation_id": generation_id}
        )
        assert deleted["status"] == "deleted"
        assert deleted["cleanup_pending"] is False


def test_voice_cli_uses_remote_hub_user_credential(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "CLI user", "role": "user"},
            headers=local_headers(host, port),
        )
        assert status == 201, created
        identity = created["identity"]
        _, profile = _ready_profile(workspace, str(identity["identity_id"]))
        monkeypatch.setenv("SOVOICE_HUB_URL", f"http://{host}:{port}")
        monkeypatch.setenv("SOVOICE_USER_CREDENTIAL", str(created["credential"]))

        assert (
            cli_main(
                [
                    "voice-generate",
                    "--profile-id",
                    str(profile["profile_id"]),
                    "--text",
                    "Remote CLI voice",
                    "--seed",
                    "16",
                ]
            )
            == 0
        )
        generation = json.loads(capsys.readouterr().out)["generation"]
        generation = _complete_store_generation(
            VoiceStudioStore(workspace), str(generation["generation_id"])
        )
        generation_id = str(generation["generation_id"])
        assert cli_main(["voice-list"]) == 0
        listed = json.loads(capsys.readouterr().out)
        assert [item["generation_id"] for item in listed["generations"]] == [
            generation_id
        ]
        assert cli_main(["voice-get", generation_id]) == 0
        assert json.loads(capsys.readouterr().out)["generation"][
            "generation_id"
        ] == generation_id
        assert (
            cli_main(
                [
                    "voice-export",
                    generation_id,
                    "--format",
                    "wav",
                    "--sample-rate",
                    "48000",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["export"]["sample_rate"] == 48_000
        output = tmp_path / "master.wav"
        assert (
            cli_main(
                ["voice-download", generation_id, "--output", str(output)]
            )
            == 0
        )
        downloaded = json.loads(capsys.readouterr().out)
        assert downloaded["bytes"] == output.stat().st_size
        assert output.read_bytes().startswith(b"RIFF")
        assert cli_main(["voice-delete", generation_id]) == 0
        deleted = json.loads(capsys.readouterr().out)
        assert deleted["status"] == "deleted"
        assert deleted["deletion"]["cleanup_pending"] is False

    assert generation["status"] == "completed"
    assert generation["snapshot"]["seed"] == 16


def test_mcp_voice_generation_requires_user_role(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        credentials: dict[str, str] = {}
        identities: dict[str, dict[str, object]] = {}
        for role in ("user", "worker"):
            status, created, _ = request_json(
                host,
                port,
                "POST",
                "/api/identities",
                {"name": f"MCP {role}", "role": role},
                headers=local_headers(host, port),
            )
            assert status == 201, created
            credentials[role] = str(created["credential"])
            identities[role] = created["identity"]
        _, profile = _ready_profile(
            workspace, str(identities["user"]["identity_id"])
        )
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "generate_voice",
                "arguments": {
                    "profile_id": profile["profile_id"],
                    "text": "Role protected voice",
                },
            },
        }
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            request,
            headers={"Authorization": "Bearer unscoped-token"},
        )
        assert status == 401, rejected
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            request,
            headers={"Authorization": f"Bearer {credentials['worker']}"},
        )
        assert status == 403, rejected
        status, accepted, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            request,
            headers={"Authorization": f"Bearer {credentials['user']}"},
        )
        assert status == 200, accepted
        result = json.loads(accepted["result"]["content"][0]["text"])
        assert result["generation"]["status"] == "queued"


def test_external_http_requires_explicit_unverified_language_trial(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {
                "profile_id": profile["profile_id"],
                "text": "こんにちは",
                "language_mode": "zh",
                "seed": 6,
            },
            headers=local_headers(host, port),
        )
        assert status == 400, rejected
        assert rejected["error"] == "unverified_language_not_allowed"

        status, accepted, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {
                "profile_id": profile["profile_id"],
                "text": "こんにちは",
                "allow_unverified_language": True,
                "seed": 6,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, accepted

        status, rejected_again, _ = request_json(
            host, port, "POST", "/api/voice/generations",
            {"profile_id": profile["profile_id"], "text": "こんにちは", "seed": 7},
            headers=local_headers(host, port),
        )
        assert status == 400, rejected_again
        assert rejected_again["error"] == "unverified_language_not_allowed"

    snapshot = accepted["generation"]["snapshot"]
    assert snapshot["detected_language"] == "unverified"
    assert snapshot["language_verified"] is False
    assert snapshot["allow_unverified_language"] is True


def test_voice_studio_previews_spoken_text_language_and_complete_controls(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, preview, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generation-previews",
            {"text": " こんにちは  ", "language_mode": "auto"},
            headers=local_headers(host, port),
        )
        assert status == 200, preview
        assert preview["preview"]["spoken_text"] == "こんにちは"
        assert preview["preview"]["detected_language"] == "unverified"
        assert preview["preview"]["language_verified"] is False
        assert preview["preview"]["warning"]

        status, first_use, _ = request_json(
            host, port, "POST", "/api/voice/generations",
            {
                "profile_id": profile["profile_id"],
                "text": "こんにちは",
                "spoken_text": preview["preview"]["spoken_text"],
                "language_mode": "auto",
                "dictionary_revision": preview["preview"]["dictionary_revision"],
                "allow_unverified_language": True,
                "seed": 7,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, first_use

        status, generated, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {
                "profile_id": profile["profile_id"],
                "text": "Original text",
                "spoken_text": "Confirmed spoken text",
                "style": "custom",
                "style_instruction": "Read this like a quiet documentary.",
                "speed": "normal",
                "seed": 8,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, generated

        status, studio_html = _read_bytes(host, port, "/voice-studio", {})
        assert status == 200
        assert b'id="voice-preview"' in studio_html
        assert b'id="voice-spoken-text"' in studio_html
        assert b'id="voice-language-result"' in studio_html
        assert b'id="voice-normalization-warnings"' in studio_html
        assert b'id="voice-custom-style"' in studio_html
        assert b'id="voice-export-format"' in studio_html
        assert b'id="voice-delete-confirm"' in studio_html

    snapshot = generated["generation"]["snapshot"]
    assert snapshot["original_text"] == "Original text"
    assert snapshot["spoken_text"] == "Confirmed spoken text"
    assert snapshot["style"] == {
        "preset": "custom",
        "instruction": "Read this like a quiet documentary.",
        "preset_version": "voice-style-presets-v1",
    }


def test_http_pronunciation_dictionary_drives_preview_and_generation_snapshot(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    entries = [
        {"written": "SoVoice", "spoken": "搜沃伊斯", "language": "zh"},
        {"written": "API", "spoken": "应用接口", "language": None},
    ]
    with running_server(base_dir, workspace) as (host, port):
        status, updated, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/pronunciation-dictionary",
            {"entries": entries},
            headers=local_headers(host, port),
        )
        assert status == 200, updated
        assert updated["dictionary"] == {"revision": "1", "entries": entries}
        status, invalid, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/pronunciation-dictionary",
            {"entries": [{"written": "API", "spoken": "接口", "language": []}]},
            headers=local_headers(host, port),
        )
        assert status == 400, invalid
        assert invalid["error"] == "bad_request"
        status, listed, _ = request_json(
            host,
            port,
            "GET",
            "/api/voice/pronunciation-dictionary",
            headers=local_headers(host, port),
        )
        assert status == 200 and listed == updated
        status, preview, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generation-previews",
            {"text": "SoVoice API 42", "language_mode": "zh"},
            headers=local_headers(host, port),
        )
        assert status == 200, preview
        assert preview["preview"]["spoken_text"] == "搜沃伊斯 应用接口 四十二"
        status, changed, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/pronunciation-dictionary",
            {"entries": []},
            headers=local_headers(host, port),
        )
        assert status == 200 and changed["dictionary"]["revision"] == "2"
        status, generated, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {
                "profile_id": profile["profile_id"],
                "text": "SoVoice API 42",
                "spoken_text": preview["preview"]["spoken_text"],
                "language_mode": "zh",
                "dictionary_revision": preview["preview"]["dictionary_revision"],
                "seed": 18,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, generated
    snapshot = generated["generation"]["snapshot"]
    assert snapshot["spoken_text"] == "搜沃伊斯 应用接口 四十二"
    assert snapshot["dictionary_revision"] == "1"
    assert snapshot["normalization_warnings"] == []


def test_voice_generation_stays_queued_until_capable_worker_completes(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/generations",
            {"profile_id": profile["profile_id"], "text": "Worker voice", "seed": 9},
            headers=local_headers(host, port),
        )
        assert status == 201, created
        generation = created["generation"]
        assert generation["status"] == "queued"
        assert generation["master"] is None

        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            _tts_worker_descriptor("fake-tts-worker"),
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/fake-tts-worker/voice-generations/claim",
            {},
        )
        assert status == 200, claimed
        lease = claimed["lease"]
        assert lease["generation_id"] == generation["generation_id"]
        assert lease["input"]["snapshot"]["spoken_text"] == "Worker voice"

        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/fake-tts-worker/voice-generations/{lease['lease_id']}/complete",
            _worker_wav_result(),
        )
        assert status == 200, completed
        assert completed["generation"]["status"] == "completed"

        status, fetched, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/generations/{generation['generation_id']}",
            headers=local_headers(host, port),
        )
        assert status == 200, fetched
        assert fetched["generation"]["master"]["sample_rate"] == 24_000


def test_fake_worker_runtime_claims_and_completes_offline_voice_generation(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    studio = VoiceStudioStore(workspace)
    generation = studio.create_generation(
        owner_id=LOCAL_USER_ID,
        profile_id=str(profile["profile_id"]),
        text="Runtime voice",
        seed=10,
    )
    assert generation["status"] == "queued"

    base_dir = make_base_dir(tmp_path)
    config = load_config(base_dir=base_dir, profile="default")
    config.workspace_dir = str(workspace)
    config.asr.backend = "fake"
    descriptor = build_worker_descriptor(
        config, worker_id="fake-runtime-worker", mode="all_in_one"
    )
    assert "offline_tts" in descriptor["capabilities"]
    assert descriptor["slots"]["offline_tts"] == 1

    stop = Event()
    thread = Thread(
        target=run_worker_loop,
        kwargs={
            "client": LocalWorkerClient(
                MediaStore(workspace),
                RealtimeStore(workspace),
                VoiceProfileStore(workspace),
                FileRelayStore(workspace / "file-relay"),
                studio,
            ),
            "pipeline": Pipeline(base_dir=base_dir, config=config),
            "descriptor": descriptor,
            "stop": stop,
        },
        daemon=True,
    )
    thread.start()
    try:
        for _ in range(50):
            completed = studio.get_generation(
                LOCAL_USER_ID, str(generation["generation_id"])
            )
            if completed["status"] == "completed":
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"Fake Worker did not complete generation: {completed}")
    finally:
        stop.set()
        thread.join(timeout=5)

    assert completed["master"]["sample_rate"] == 24_000


def test_cli_and_mcp_require_explicit_unverified_language_trial(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    command = [
        "voice-generate",
        "--profile-id",
        str(profile["profile_id"]),
        "--text",
        "こんにちは",
    ]
    base_dir = make_base_dir(tmp_path)
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "generate_voice",
            "arguments": {
                "profile_id": profile["profile_id"],
                "text": "こんにちは",
            },
        },
    }
    with running_server(base_dir, workspace) as (host, port):
        hub_command = [*command, "--hub", f"http://{host}:{port}"]
        assert cli_main(hub_command) == 1
        assert "allow_unverified_language=true" in capsys.readouterr().err
        assert cli_main([*hub_command, "--allow-unverified-language"]) == 0
        cli_generation = json.loads(capsys.readouterr().out)["generation"]
        assert cli_generation["snapshot"]["language_verified"] is False
        assert cli_generation["snapshot"]["allow_unverified_language"] is True

        status, rejected, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            request,
        )
        assert status == 200, rejected
        assert "allow_unverified_language=true" in rejected["error"]["message"]

        request["params"]["arguments"]["allow_unverified_language"] = True
        status, accepted, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            request,
        )
        assert status == 200, accepted

    mcp_generation = json.loads(accepted["result"]["content"][0]["text"])[
        "generation"
    ]
    assert mcp_generation["snapshot"]["language_verified"] is False
    assert mcp_generation["snapshot"]["allow_unverified_language"] is True


def test_cli_and_mcp_share_the_current_spoken_text_dictionary(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    workspace = tmp_path / "workspace"
    _, profile = _ready_profile(workspace, LOCAL_USER_ID)
    base_dir = make_base_dir(tmp_path)
    entries = [
        {"written": "SoVoice", "spoken": "搜沃伊斯", "language": "zh"},
        {"written": "API", "spoken": "应用接口", "language": None},
    ]
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": "generate_voice",
            "arguments": {
                "profile_id": profile["profile_id"],
                "text": "SoVoice API 42",
                "language_mode": "zh",
                "dictionary_revision": "1",
            },
        },
    }
    with running_server(base_dir, workspace) as (host, port):
        status, _, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/pronunciation-dictionary",
            {"entries": entries},
            headers=local_headers(host, port),
        )
        assert status == 200
        assert (
            cli_main(
                [
                    "voice-generate",
                    "--profile-id",
                    str(profile["profile_id"]),
                    "--text",
                    "SoVoice API 42",
                    "--language-mode",
                    "zh",
                    "--dictionary-revision",
                    "1",
                    "--hub",
                    f"http://{host}:{port}",
                ]
            )
            == 0
        )
        cli_snapshot = json.loads(capsys.readouterr().out)["generation"]["snapshot"]
        status, accepted, _ = request_json(
            host,
            port,
            "POST",
            "/mcp",
            request,
        )
        assert status == 200, accepted
        mcp_snapshot = json.loads(accepted["result"]["content"][0]["text"])[
            "generation"
        ]["snapshot"]
    assert cli_snapshot["spoken_text"] == "搜沃伊斯 应用接口 四十二"
    assert mcp_snapshot["spoken_text"] == cli_snapshot["spoken_text"]
    assert mcp_snapshot["dictionary_revision"] == "1"


def test_expired_voice_generation_lease_is_requeued_for_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Recover me",
        seed=11,
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    monkeypatch.setattr(voice_studio_module, "VOICE_GENERATION_LEASE_SECONDS", -1)
    first = studio.claim_generation("worker-a", worker)
    assert first is not None
    second = studio.claim_generation("worker-b", worker)
    assert second is not None
    assert second["generation_id"] == generation["generation_id"]
    assert second["lease_id"] != first["lease_id"]


def test_expired_worker_completion_cannot_remove_replacement_master(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Keep the accepted master",
        seed=12,
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    lease_seconds = voice_studio_module.VOICE_GENERATION_LEASE_SECONDS
    monkeypatch.setattr(voice_studio_module, "VOICE_GENERATION_LEASE_SECONDS", 0.05)
    first = studio.claim_generation("worker-a", worker)
    assert first is not None

    first_write_started = Event()
    release_first_write = Event()
    original_write = studio.assets.write_master
    writes = 0

    def pause_first_write(generation_id: str, data: bytes) -> Path:
        nonlocal writes
        writes += 1
        if writes == 1:
            first_write_started.set()
            assert release_first_write.wait(5)
        return original_write(generation_id, data)

    monkeypatch.setattr(studio.assets, "write_master", pause_first_write)
    stale_errors: list[Exception] = []

    def finish_expired_lease() -> None:
        try:
            studio.complete_generation(
                "worker-a",
                str(first["lease_id"]),
                fake_voice_generation_result(first),
            )
        except Exception as exc:  # noqa: BLE001
            stale_errors.append(exc)

    stale_thread = Thread(target=finish_expired_lease)
    stale_thread.start()
    assert first_write_started.wait(5)
    time.sleep(0.06)
    monkeypatch.setattr(voice_studio_module, "VOICE_GENERATION_LEASE_SECONDS", lease_seconds)
    second = studio.claim_generation("worker-b", worker)
    assert second is not None
    completed = studio.complete_generation(
        "worker-b",
        str(second["lease_id"]),
        fake_voice_generation_result(second),
    )
    master = tmp_path / str(completed["master"]["path"])
    assert master.exists()

    release_first_write.set()
    stale_thread.join(timeout=5)

    assert stale_errors
    assert master.exists()
    assert studio.get_generation("owner", str(generation["generation_id"]))[
        "status"
    ] == "completed"


def test_completed_reclaimed_generation_clears_expiry_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Recovered without an error banner",
        seed=13,
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    monkeypatch.setattr(voice_studio_module, "VOICE_GENERATION_LEASE_SECONDS", -1)
    assert studio.claim_generation("worker-a", worker) is not None
    monkeypatch.setattr(voice_studio_module, "VOICE_GENERATION_LEASE_SECONDS", 120)
    replacement = studio.claim_generation("worker-b", worker)
    assert replacement is not None
    reclaimed = studio.get_generation("owner", str(generation["generation_id"]))
    assert reclaimed["status"] == "processing"
    assert reclaimed["error"] is None

    completed = studio.complete_generation(
        "worker-b",
        str(replacement["lease_id"]),
        fake_voice_generation_result(replacement),
    )

    assert completed["status"] == "completed"
    assert completed["error"] is None


def test_worker_completion_rejects_truncated_wav(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Reject truncated audio",
        seed=14,
    )
    lease = studio.claim_generation(
        "worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": "fake-tts-v1"},
        },
    )
    assert lease is not None
    result = fake_voice_generation_result(lease)
    truncated = base64.b64decode(str(result["audio_base64"]))[:-100]
    result["audio_base64"] = base64.b64encode(truncated).decode("ascii")
    result["sha256"] = sha256(truncated).hexdigest()

    with pytest.raises(ValueError, match="invalid|truncated"):
        studio.complete_generation("worker", str(lease["lease_id"]), result)

    assert studio.get_generation("owner", str(generation["generation_id"]))[
        "status"
    ] == "processing"


def test_master_publish_crash_is_finalized_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Recover published master",
        seed=15,
    )
    lease = studio.claim_generation(
        "worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": "fake-tts-v1"},
        },
    )
    assert lease is not None
    original_publish = studio.assets.publish

    def crash_after_publish(temporary: Path, final: Path) -> None:
        original_publish(temporary, final)
        raise SystemExit("simulated process crash")

    monkeypatch.setattr(studio.assets, "publish", crash_after_publish)
    with pytest.raises(SystemExit, match="simulated process crash"):
        studio.complete_generation(
            "worker", str(lease["lease_id"]), fake_voice_generation_result(lease)
        )

    restarted = VoiceStudioStore(tmp_path)
    recovered = restarted.get_generation("owner", str(generation["generation_id"]))
    assert recovered["status"] == "completed"
    assert recovered["error"] is None
    assert (tmp_path / str(recovered["master"]["path"])).exists()


def test_master_write_crash_is_swept_and_delete_leaves_no_audio_residue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="Crash while staging master",
        seed=18,
    )
    lease = studio.claim_generation(
        "worker",
        {
            "capabilities": ["offline_tts"],
            "slots": {"offline_tts": 1},
            "model_revisions": {"offline_tts": "fake-tts-v1"},
        },
    )
    assert lease is not None
    real_fsync = voice_studio_module.os.fsync

    def crash_during_fsync(file_descriptor: int) -> None:
        raise SystemExit("simulated process crash")

    monkeypatch.setattr(voice_studio_module.os, "fsync", crash_during_fsync)
    with pytest.raises(SystemExit, match="simulated process crash"):
        studio.complete_generation(
            "worker", str(lease["lease_id"]), fake_voice_generation_result(lease)
        )
    monkeypatch.setattr(voice_studio_module.os, "fsync", real_fsync)

    operation_root = tmp_path / "voice-generations" / ".operations"
    assert len(list(operation_root.iterdir())) == 1
    restarted = VoiceStudioStore(tmp_path)
    assert list(operation_root.iterdir()) == []
    deleted = restarted.delete_generation(
        "owner", str(generation["generation_id"])
    )
    assert deleted["cleanup_pending"] is False
    assert list((tmp_path / "voice-generations").iterdir()) == [operation_root]


def test_export_publish_crash_is_registered_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, _ = _completed_generation_for_deletion(tmp_path)
    original_publish = studio.assets.publish

    def crash_after_publish(temporary: Path, final: Path) -> None:
        original_publish(temporary, final)
        raise SystemExit("simulated process crash")

    monkeypatch.setattr(studio.assets, "publish", crash_after_publish)
    with pytest.raises(SystemExit, match="simulated process crash"):
        studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format="wav",
            sample_rate=48_000,
        )

    restarted = VoiceStudioStore(tmp_path)
    recovered = restarted.get_generation("owner", str(generation["generation_id"]))
    assert len(recovered["exports"]) == 1
    export = recovered["exports"][0]
    assert export["format"] == "wav"
    assert export["sample_rate"] == 48_000
    assert str(export["path"]).endswith("-48000.wav")
    export_path = tmp_path / str(export["path"])
    assert export_path.exists()
    assert export["sha256"] == sha256(export_path.read_bytes()).hexdigest()


def test_export_render_crash_discards_unvalidated_partial_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, generation_dir = _completed_generation_for_deletion(
        tmp_path
    )

    def crash_during_render(source: Path, target: Path, sample_rate: int) -> None:
        target.write_bytes(b"partial WAV")
        raise SystemExit("simulated process crash")

    monkeypatch.setattr(voice_studio_module, "_derive_wav", crash_during_render)
    with pytest.raises(SystemExit, match="simulated process crash"):
        studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format="wav",
            sample_rate=48_000,
        )

    restarted = VoiceStudioStore(tmp_path)
    recovered = restarted.get_generation("owner", str(generation["generation_id"]))
    assert recovered["exports"] == []
    assert [path.name for path in generation_dir.iterdir()] == ["master.wav"]


def test_export_power_crash_cleans_consistent_master_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    studio, generation, _ = _completed_generation_for_deletion(tmp_path)

    def crash_with_source(master_data: bytes, plan: object) -> dict[str, object]:
        temporary = tmp_path / plan.temporary_path
        temporary.with_suffix(".source.wav").write_bytes(master_data)
        raise SystemExit("power loss during export")

    monkeypatch.setattr(studio.assets, "write_export", crash_with_source)
    with pytest.raises(SystemExit, match="power loss"):
        studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format="wav",
        )
    operation_root = tmp_path / "voice-generations" / ".operations"
    assert list(operation_root.glob("*.source.wav"))
    VoiceStudioStore(tmp_path)
    assert not list(operation_root.glob("*.source.wav"))


def test_longform_segments_resume_without_repeating_verified_audio(
    tmp_path: Path,
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    text = "".join(
        f"第{index}段说明一个完整主题，并给出足够细节来形成自然的语义片段。"
        for index in range(1, 19)
    )
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text=text,
        seed=2100,
    )
    assert len(generation["segments"]) >= 2
    assert "segments" not in studio.list_generations("owner")[0]
    assert all(
        segment["spoken_range"][1] - segment["spoken_range"][0] <= 480
        for segment in generation["segments"]
    )
    first = generation["segments"][0]
    assert first["original_range"][0] == 0
    assert first["spoken_range"][0] == 0
    assert first["seed"] == 2100
    assert first["status"] == "queued"
    assert first["attempts"] == []
    snapshot_hashes = {item["snapshot_sha256"] for item in generation["segments"]}
    assert len(snapshot_hashes) == 1

    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    lease = studio.claim_generation("worker", worker)
    assert lease["segment_index"] == 0
    assert lease["kind"] == "offline_tts"
    assert studio.claim_generation("worker", worker) is None
    partial = studio.complete_generation(
        "worker", lease["lease_id"], fake_voice_generation_result(lease)
    )
    verified = partial["segments"][0]
    assert verified["status"] == "verified"
    assert verified["sha256"]
    assert verified["attempts"][0]["status"] == "verified"

    restarted = VoiceStudioStore(tmp_path)
    next_lease = restarted.claim_generation("worker", worker)
    assert next_lease["segment_index"] == 1
    persisted = restarted.get_generation("owner", generation["generation_id"])
    assert persisted["segments"][0]["sha256"] == verified["sha256"]
    assert len(persisted["segments"][0]["attempts"]) == 1
    assert list((tmp_path / "voice-generations" / ".operations").iterdir()) == []


def test_longform_claim_respects_active_shortform_worker_slot(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="短文任务",
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    shortform_lease = studio.claim_generation("worker", worker)
    assert "segment_id" not in shortform_lease
    studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"长文主题{index}有完整论点和结论。" for index in range(40)),
    )
    assert studio.claim_generation("worker", worker) is None


def test_longform_master_and_segment_candidate_are_atomic(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"主题{index}包含完整论点、证据和结论。" for index in range(40)),
        seed=4100,
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    while generation["status"] != "completed":
        lease = studio.claim_generation("worker", worker)
        assert lease is not None
        generation = studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    master_path = tmp_path / generation["master"]["path"]
    original_master = master_path.read_bytes()
    assert all(
        10 <= segment["frame_count"] / generation["master"]["sample_rate"] <= 30
        for segment in generation["segments"]
    )
    ranges = [segment["audio_range"] for segment in generation["segments"]]
    assert all(left[1] <= right[0] for left, right in zip(ranges, ranges[1:]))
    assert not (tmp_path / "voice-studio" / ".segments" / generation["generation_id"]).exists()

    candidate = studio.create_segment_candidate(
        "owner", generation["generation_id"], 0, 9999
    )
    lease = studio.claim_generation("worker", worker)
    assert lease["candidate_id"] == candidate["candidate_id"]
    after_failure = studio.fail_generation(
        "worker", lease["lease_id"], "candidate interrupted", retryable=True
    )
    assert after_failure["status"] == "completed"
    assert after_failure["segments"][0]["status"] == "verified"
    assert master_path.read_bytes() == original_master
    lease = studio.claim_generation("worker", worker)
    assert lease["candidate_id"] == candidate["candidate_id"]
    studio.complete_generation(
        "worker", lease["lease_id"], fake_voice_generation_result(lease)
    )
    assert master_path.read_bytes() == original_master
    candidate_path = (
        tmp_path
        / "voice-studio"
        / ".segments"
        / generation["generation_id"]
        / f"candidate-{candidate['candidate_id']}.wav"
    )
    candidate_path.write_bytes(candidate_path.read_bytes()[:-2])
    with pytest.raises(ValueError, match="candidate checksum changed"):
        studio.accept_segment_candidate(
            "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
        )
    assert master_path.read_bytes() == original_master
    studio.reject_segment_candidate(
        "owner", generation["generation_id"], 0, candidate["candidate_id"]
    )
    assert master_path.read_bytes() == original_master

    candidate = studio.create_segment_candidate(
        "owner", generation["generation_id"], 0, 9998
    )
    lease = studio.claim_generation("worker", worker)
    studio.complete_generation(
        "worker", lease["lease_id"], fake_voice_generation_result(lease)
    )
    candidate_preview = studio.preview_segment(
        "owner", generation["generation_id"], 0, candidate["candidate_id"]
    )
    monkeypatch = pytest.MonkeyPatch()
    original_replace = os.replace

    def fail_candidate_publish(source: object, target: object) -> None:
        if Path(source).name.endswith(".candidate") and Path(target) == master_path:
            raise OSError("candidate publish temporarily unavailable")
        original_replace(source, target)

    monkeypatch.setattr(os, "replace", fail_candidate_publish)
    with pytest.raises(OSError, match="candidate publish temporarily unavailable"):
        studio.accept_segment_candidate(
            "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
        )
    monkeypatch.undo()
    retryable = studio.get_generation("owner", generation["generation_id"])
    assert retryable["segments"][0]["candidates"][0]["status"] == "verified"
    assert master_path.read_bytes() == original_master
    monkeypatch.setattr(
        studio.longform,
        "_after_master_backup",
        lambda: (_ for _ in ()).throw(SystemExit("crash between master transitions")),
    )
    with pytest.raises(SystemExit, match="between master transitions"):
        studio.accept_segment_candidate(
            "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
        )
    assert master_path.read_bytes() == original_master
    backups = list(master_path.parent.glob("*.backup"))
    assert len(backups) == 1 and backups[0].read_bytes() == original_master
    monkeypatch.undo()
    studio = VoiceStudioStore(tmp_path)
    assert master_path.read_bytes() == original_master
    staged_exports: list[bytes] = []

    def export_then_crash() -> None:
        export = studio.create_export(
            owner_id="owner",
            generation_id=generation["generation_id"],
            format="wav",
        )
        staged_exports.append(
            studio.asset(
                "owner", generation["generation_id"], export["export_id"]
            )[1]
        )
        raise SystemExit("crash after replace")

    monkeypatch.setattr(
        studio.longform,
        "_after_candidate_publish",
        export_then_crash,
    )
    with pytest.raises(SystemExit, match="crash after replace"):
        studio.accept_segment_candidate(
            "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
        )
    assert master_path.read_bytes() != original_master
    monkeypatch.undo()
    studio = VoiceStudioStore(tmp_path)
    rolled_back = studio.get_generation("owner", generation["generation_id"])
    assert master_path.read_bytes() == original_master
    assert staged_exports == [original_master]
    assert rolled_back["segments"][0]["seed"] == 4100
    assert rolled_back["revisions"] == []
    monkeypatch.setattr(
        studio.longform,
        "_after_candidate_commit",
        lambda: (_ for _ in ()).throw(SystemExit("crash after commit")),
    )
    with pytest.raises(SystemExit, match="crash after commit"):
        studio.accept_segment_candidate(
            "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
        )
    monkeypatch.undo()
    studio = VoiceStudioStore(tmp_path)
    accepted = studio.get_generation("owner", generation["generation_id"])
    assert accepted["segments"][0]["seed"] == 9998
    assert accepted["revisions"][0]["old_seed"] == 4100
    assert accepted["revisions"][0]["new_seed"] == 9998
    assert studio.preview_segment("owner", generation["generation_id"], 0) == candidate_preview
    assert master_path.read_bytes() != original_master
    assert not list(master_path.parent.glob("*.backup"))
    leftover = studio.create_segment_candidate(
        "owner", generation["generation_id"], 0, 8888
    )
    lease = studio.claim_generation("worker", worker)
    assert lease["candidate_id"] == leftover["candidate_id"]
    studio.complete_generation(
        "worker", lease["lease_id"], fake_voice_generation_result(lease)
    )
    segment_dir = tmp_path / "voice-studio" / ".segments" / generation["generation_id"]
    assert segment_dir.exists()
    real_rmtree = shutil.rmtree

    def fail_longform_cleanup(path: object, *args: object, **kwargs: object) -> None:
        if Path(path) == segment_dir:
            raise OSError("long-form cleanup unavailable")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", fail_longform_cleanup)
    deleted = studio.delete_generation("owner", generation["generation_id"])
    assert deleted["cleanup_pending"] is True
    assert segment_dir.exists()
    monkeypatch.undo()
    VoiceStudioStore(tmp_path)
    assert not segment_dir.exists()


def test_longform_restart_finalizes_all_verified_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"恢复主题{index}包含完整论点和结论。" for index in range(40)),
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    while True:
        lease = studio.claim_generation("worker", worker)
        assert lease is not None
        remaining = len(generation["segments"]) - lease["segment_index"] - 1
        if remaining == 0:
            break
        generation = studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )

    monkeypatch.setattr(
        studio.longform,
        "finalize",
        lambda *args: (_ for _ in ()).throw(SystemExit("crash before publish")),
    )
    with pytest.raises(SystemExit, match="crash before publish"):
        studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )

    recovered = VoiceStudioStore(tmp_path).get_generation(
        "owner", generation["generation_id"]
    )
    assert recovered["status"] == "completed"
    assert recovered["master"]["sha256"]
    assert all(segment["status"] == "verified" for segment in recovered["segments"])


def test_longform_retries_transient_master_publish_without_redoing_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"发布主题{index}有完整论点和结论。" for index in range(40)),
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    while True:
        lease = studio.claim_generation("worker", worker)
        if lease["segment_index"] == len(generation["segments"]) - 1:
            break
        generation = studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    monkeypatch.setattr(
        studio.longform,
        "finalize",
        lambda *args: (_ for _ in ()).throw(OSError("disk temporarily unavailable")),
    )
    with pytest.raises(OSError, match="temporarily unavailable"):
        studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    pending = studio.get_generation("owner", generation["generation_id"])
    attempt_counts = [len(segment["attempts"]) for segment in pending["segments"]]
    assert pending["status"] == "finalize_pending"
    assert pending["error"]["code"] == "voice_finalize_publish_failed"
    monkeypatch.undo()
    restarted = VoiceStudioStore(tmp_path)
    recovered = restarted.get_generation("owner", generation["generation_id"])
    assert recovered["status"] == "completed"
    assert [len(segment["attempts"]) for segment in recovered["segments"]] == attempt_counts
    assert restarted.claim_generation("worker", worker) is None


def test_longform_restart_cleans_segments_after_committed_finalize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"清理主题{index}有完整论点和结论。" for index in range(40)),
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    while True:
        lease = studio.claim_generation("worker", worker)
        if lease["segment_index"] == len(generation["segments"]) - 1:
            break
        generation = studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    monkeypatch.setattr(
        studio.longform,
        "_after_finalize_commit",
        lambda: (_ for _ in ()).throw(SystemExit("crash before segment cleanup")),
    )
    with pytest.raises(SystemExit, match="before segment cleanup"):
        studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    segment_dir = tmp_path / "voice-studio" / ".segments" / generation["generation_id"]
    assert segment_dir.exists()
    monkeypatch.undo()
    restarted = VoiceStudioStore(tmp_path)
    recovered = restarted.get_generation("owner", generation["generation_id"])
    assert recovered["status"] == "completed"
    assert not segment_dir.exists()
    assert all(segment["status"] == "verified" for segment in recovered["segments"])


def test_longform_cleanup_error_does_not_block_store_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        voice_studio_module.LongFormStore,
        "cleanup_completed_segments",
        lambda _store: (_ for _ in ()).throw(OSError("cleanup unavailable")),
    )
    assert VoiceStudioStore(tmp_path).list_generations("owner") == []


def test_longform_original_range_aligns_nonuniform_spoken_replacement() -> None:
    original = "甲API乙。下一段"
    spoken = "甲应用程序接口乙。下一段"
    spoken_end = spoken.index("。") + 1
    assert aligned_original_range(original, spoken, 0, spoken_end) == (
        0,
        original.index("。") + 1,
    )
    assert punctuation_pause_frames("段落。\n\n") == 14_400
    assert punctuation_pause_frames("句子。") == 7_200


def test_longform_refuses_to_merge_corrupted_verified_segment(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"校验主题{index}有完整证据和结论。" for index in range(40)),
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    lease = studio.claim_generation("worker", worker)
    generation = studio.complete_generation(
        "worker", lease["lease_id"], fake_voice_generation_result(lease)
    )
    segment_path = (
        tmp_path
        / "voice-studio"
        / ".segments"
        / generation["generation_id"]
        / "00000.wav"
    )
    segment_path.write_bytes(segment_path.read_bytes()[:-2])
    while True:
        lease = studio.claim_generation("worker", worker)
        assert lease is not None
        if lease["segment_index"] == len(generation["segments"]) - 1:
            with pytest.raises(ValueError, match="checksum changed"):
                studio.complete_generation(
                    "worker", lease["lease_id"], fake_voice_generation_result(lease)
                )
            break
        generation = studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    assert not (tmp_path / "voice-generations" / generation["generation_id"] / "master.wav").exists()
    failed = studio.get_generation("owner", generation["generation_id"])
    assert failed["status"] == "queued"
    assert failed["error"]["code"] == "voice_segment_integrity_failed"
    assert failed["segments"][0]["status"] == "queued"
    assert failed["segments"][0]["attempts"][-1]["status"] == "integrity_failed"
    assert all(segment["status"] == "verified" for segment in failed["segments"][1:])
    restarted = VoiceStudioStore(tmp_path)
    assert restarted.preview_generation(owner_id="owner", text="另一条任务可用")[
        "spoken_text"
    ]
    retry = restarted.claim_generation("worker", worker)
    assert retry["segment_index"] == 0
    recovered = restarted.complete_generation(
        "worker", retry["lease_id"], fake_voice_generation_result(retry)
    )
    assert recovered["status"] == "completed"
    assert [attempt["status"] for attempt in recovered["segments"][0]["attempts"]] == [
        "integrity_failed",
        "verified",
    ]


def test_longform_allows_only_one_concurrent_candidate_accept(tmp_path: Path) -> None:
    _, profile = _ready_profile(tmp_path)
    studio = VoiceStudioStore(tmp_path)
    generation = studio.create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="".join(f"并发主题{index}有完整论点和结论。" for index in range(40)),
        seed=5100,
    )
    worker = {
        "capabilities": ["offline_tts"],
        "slots": {"offline_tts": 1},
        "model_revisions": {"offline_tts": "fake-tts-v1"},
    }
    while generation["status"] != "completed":
        lease = studio.claim_generation("worker", worker)
        generation = studio.complete_generation(
            "worker", lease["lease_id"], fake_voice_generation_result(lease)
        )
    old_current = studio.preview_segment("owner", generation["generation_id"], 0)
    old_later = studio.preview_segment("owner", generation["generation_id"], 1)
    _, old_master = studio.asset("owner", generation["generation_id"], "master")
    candidate = studio.create_segment_candidate(
        "owner", generation["generation_id"], 0, 7777
    )
    lease = studio.claim_generation("worker", worker)
    studio.complete_generation(
        "worker", lease["lease_id"], fake_voice_generation_result(lease)
    )
    published = Event()
    release = Event()
    staged_reads: list[bool] = []

    def read_while_staged() -> None:
        staged_reads.append(
            studio.preview_segment("owner", generation["generation_id"], 0)
            == old_current
            and studio.preview_segment("owner", generation["generation_id"], 1)
            == old_later
            and studio.asset("owner", generation["generation_id"], "master")[1]
            == old_master
        )

    studio.longform._after_accept_staged = read_while_staged
    studio.longform._after_candidate_publish = lambda: (
        published.set(),
        release.wait(timeout=5),
    )
    errors: list[BaseException] = []

    def accept() -> None:
        try:
            studio.accept_segment_candidate(
                "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
            )
        except BaseException as error:
            errors.append(error)

    thread = Thread(target=accept)
    thread.start()
    assert published.wait(timeout=5)
    assert studio.preview_segment("owner", generation["generation_id"], 0) == old_current
    assert studio.preview_segment("owner", generation["generation_id"], 1) == old_later
    assert studio.asset("owner", generation["generation_id"], "master")[1] == old_master
    with pytest.raises(ValueError, match="verified candidate"):
        studio.accept_segment_candidate(
            "owner", generation["generation_id"], 0, candidate["candidate_id"], "owner"
        )
    release.set()
    thread.join(timeout=5)
    assert errors == []
    assert staged_reads == [True]
    accepted = studio.get_generation("owner", generation["generation_id"])
    assert accepted["segments"][0]["seed"] == 7777
    assert len(accepted["revisions"]) == 1


def test_export_crash_before_journal_update_discards_rendered_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, generation_dir = _completed_generation_for_deletion(
        tmp_path
    )

    def crash_before_update(operation_id: str, payload: dict[str, object]) -> None:
        raise SystemExit("simulated process crash")

    monkeypatch.setattr(
        studio.generations, "update_operation_payload", crash_before_update
    )
    with pytest.raises(SystemExit, match="simulated process crash"):
        studio.create_export(
            owner_id="owner",
            generation_id=str(generation["generation_id"]),
            format="wav",
            sample_rate=48_000,
        )

    operation_root = tmp_path / "voice-generations" / ".operations"
    assert len(list(operation_root.iterdir())) == 1
    restarted = VoiceStudioStore(tmp_path)
    recovered = restarted.get_generation("owner", str(generation["generation_id"]))
    assert recovered["exports"] == []
    assert [path.name for path in generation_dir.iterdir()] == ["master.wav"]
    assert list(operation_root.iterdir()) == []


def test_delete_staging_crash_is_completed_after_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    studio, generation, generation_dir = _completed_generation_for_deletion(
        tmp_path
    )
    original_stage = studio.assets.stage_delete

    def crash_after_staging(
        generation_id: str, staged: Path | None = None
    ) -> Path | None:
        original_stage(generation_id, staged)
        raise SystemExit("simulated process crash")

    monkeypatch.setattr(studio.assets, "stage_delete", crash_after_staging)
    with pytest.raises(SystemExit, match="simulated process crash"):
        studio.delete_generation("owner", str(generation["generation_id"]))

    restarted = VoiceStudioStore(tmp_path)
    with pytest.raises(FileNotFoundError):
        restarted.get_generation("owner", str(generation["generation_id"]))
    assert not generation_dir.exists()
    assert not list((tmp_path / "voice-generations").glob(".delete-*"))
    assert restarted.deletion_events("owner") == [
        {
            "generation_id": generation["generation_id"],
            "owner_id": "owner",
            "deleted_at": restarted.deletion_events("owner")[0]["deleted_at"],
        }
    ]
