from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
import tomllib
from types import SimpleNamespace
import wave

import numpy as np

import sovoice.cosyvoice3_offline as offline
from sovoice.voice_profiles import VoiceProfileStore
from sovoice.voice_studio import VoiceStudioStore


def _reference_wav(frames: int = 2_400) -> bytes:
    output = BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(24_000)
        samples = (
            np.sin(np.arange(frames, dtype=np.float32) * (2 * np.pi * 220 / 24_000))
            * 4_000
        ).astype("<i2")
        handle.writeframes(samples.tobytes())
    return output.getvalue()


def _speaker_feature() -> bytes:
    return np.linspace(-0.5, 0.5, 192, dtype="<f4").tobytes()


def test_offline_gate_accepts_passing_report_on_matching_live_worker() -> None:
    report_path = (
        Path(__file__).parents[1]
        / "docs/evidence/cosyvoice3-m2-max-2026-07-13.json"
    )
    report = json.loads(report_path.read_text(encoding="utf-8"))
    runtime = report["runtime"]
    live = {
        "worker_id": "m2-max-worker",
        "chip": "Apple M2 Max",
        "memory_gib": 32,
        "fork_commit": runtime["fork_commit"],
        "runtime_version": f"mlx-audio-plus=={runtime['mlx_audio_plus']}",
        "model_revision": runtime["model_revision"],
        "dependency_lock_sha256": runtime["dependency_lock_sha256"],
    }

    assert offline.offline_gate_passed(
        str(report_path), "m2-max-worker", live_identity=live
    )


def test_cosyvoice3_optional_extra_pins_qualified_runtime() -> None:
    pyproject = tomllib.loads(
        (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    )

    assert pyproject["project"]["optional-dependencies"]["cosyvoice3"] == [
        "mlx-audio==0.4.5",
        "mlx-audio-plus @ git+https://github.com/DePasqualeOrg/"
        "mlx-audio-plus.git@4c9ec6a8489e790b5ba8964ab1f1d63150476f9f",
    ]


def test_cosyvoice3_offline_generates_native_wav_with_frozen_inputs(
    monkeypatch,
) -> None:
    calls: list[dict[str, object]] = []
    embeddings: list[np.ndarray] = []

    class Model:
        def __init__(self):
            self._speaker_encoder = lambda *_args, **_kwargs: np.zeros((1, 192))

        def _ensure_model_loaded(self):
            return None

        def _ensure_tokenizers_loaded(self):
            return None

        def generate(self, **kwargs):
            calls.append(kwargs)
            embeddings.append(np.asarray(self._speaker_encoder(None)))
            yield SimpleNamespace(audio=np.linspace(-0.25, 0.25, 2_400))

    monkeypatch.setattr(offline, "_load_cosyvoice3_offline_model", lambda: Model())
    snapshot = {
        "backend": offline.COSYVOICE3_OFFLINE_BACKEND,
        "backend_version": offline.COSYVOICE3_OFFLINE_REVISION,
        "spoken_text": "真实离线生成",
        "voice_profile": {"reference_text": "这是参考音频。"},
        "style": {"instruction": "Use a warm storytelling delivery."},
        "speed": {"preset": "normal", "multiplier": 1.0},
        "seed": 19,
    }

    result = offline.cosyvoice3_voice_generation_result(
        {"input": {"snapshot": snapshot}}, _reference_wav(), _speaker_feature()
    )

    assert calls[0]["text"] == "真实离线生成"
    assert calls[0]["instruct_text"] == "Use a warm storytelling delivery."
    assert calls[0]["seed"] == 19
    assert calls[0]["ref_text"] == "这是参考音频。"
    np.testing.assert_allclose(
        embeddings[0], np.frombuffer(_speaker_feature(), dtype="<f4").reshape(1, 192)
    )
    assert result["backend"] == offline.COSYVOICE3_OFFLINE_BACKEND
    assert result["backend_version"] == offline.COSYVOICE3_OFFLINE_REVISION
    audio = base64.b64decode(result["audio_base64"])
    with wave.open(BytesIO(audio), "rb") as handle:
        assert (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) == (
            24_000,
            1,
            2,
        )
        assert handle.getnframes() == 2_400


def test_cosyvoice3_offline_applies_frozen_speed_without_changing_sample_rate(
    monkeypatch,
) -> None:
    class Model:
        def __init__(self):
            self._speaker_encoder = lambda *_args, **_kwargs: np.zeros((1, 192))

        def _ensure_model_loaded(self):
            return None

        def _ensure_tokenizers_loaded(self):
            return None

        def generate(self, **_kwargs):
            yield SimpleNamespace(audio=np.linspace(-0.25, 0.25, 24_000))

    monkeypatch.setattr(offline, "_load_cosyvoice3_offline_model", lambda: Model())
    snapshot = {
        "backend": offline.COSYVOICE3_OFFLINE_BACKEND,
        "backend_version": offline.COSYVOICE3_OFFLINE_REVISION,
        "spoken_text": "慢速生成",
        "voice_profile": {"reference_text": "这是参考音频。"},
        "style": {"instruction": "Speak clearly."},
        "speed": {"preset": "slow", "multiplier": 0.9},
        "seed": 19,
    }

    result = offline.cosyvoice3_voice_generation_result(
        {"input": {"snapshot": snapshot}}, _reference_wav(), _speaker_feature()
    )

    with wave.open(BytesIO(base64.b64decode(result["audio_base64"])), "rb") as handle:
        assert handle.getframerate() == 24_000
        assert handle.getnframes() > 24_000


def test_cosyvoice3_profile_prepares_confirmed_single_speaker_reference(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        offline, "_cosyvoice3_speaker_embedding", lambda _audio: _speaker_feature()
    )
    source = _reference_wav(frames=72_000)
    lease = {
        "input": {
            "speaker": {"count": 1, "target_id": "speaker-1", "confirmed": True},
            "source": {
                "type": "download_url",
                "url": "https://example.test/a.wav",
                "reference_text": "这是参考音频。",
            },
        }
    }

    result = offline.cosyvoice3_voice_profile_result(lease, source)

    assert result["target_speaker_id"] == "speaker-1"
    assert result["isolated"] is True
    assert result["denoised"] is True
    assert result["backend"] == offline.COSYVOICE3_PROFILE_BACKEND
    assert result["backend_revision"] == offline.COSYVOICE3_OFFLINE_REVISION
    assert base64.b64decode(result["feature"]["data_base64"]) == _speaker_feature()
    assert base64.b64decode(result["cache"][0]["data_base64"]) == _speaker_feature()
    reference = base64.b64decode(result["reference_audio"]["data_base64"])
    with wave.open(BytesIO(reference), "rb") as handle:
        assert (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) == (
            24_000,
            1,
            2,
        )


def test_cosyvoice3_profile_extracts_only_confirmed_target_segments(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        offline, "_cosyvoice3_speaker_embedding", lambda _audio: _speaker_feature()
    )
    lease = {
        "input": {
            "speaker": {
                "count": 2,
                "target_id": "speaker-1",
                "confirmed": True,
                "segments": [{"start_ms": 1000, "end_ms": 2500}],
            },
            "source": {
                "type": "download_url",
                "url": "https://example.test/a.wav",
                "mixed_audio": True,
                "reference_text": "目标说话人的参考文本。",
            },
        }
    }

    result = offline.cosyvoice3_voice_profile_result(
        lease, _reference_wav(frames=72_000)
    )

    reference = base64.b64decode(result["reference_audio"]["data_base64"])
    with wave.open(BytesIO(reference), "rb") as handle:
        assert 35_000 <= handle.getnframes() <= 37_000
    assert result["isolated"] is True
    assert 0 < result["segments"][0]["quality_score"] <= 1


def test_cosyvoice3_profile_automatically_finds_confirmed_target_segments(
    monkeypatch,
) -> None:
    calls: list[tuple[str, int]] = []

    def automatic(_source: bytes, target_id: str, *, expected_speakers: int):
        calls.append((target_id, expected_speakers))
        return [{"start_ms": 1000, "end_ms": 2500}]

    monkeypatch.setattr(offline, "_automatic_target_segments", automatic)
    monkeypatch.setattr(
        offline, "_cosyvoice3_speaker_embedding", lambda _audio: _speaker_feature()
    )
    lease = {
        "input": {
            "speaker": {
                "count": 2,
                "target_id": "speaker-2",
                "confirmed": True,
            },
            "source": {
                "type": "download_url",
                "url": "https://example.test/group.wav",
                "mixed_audio": True,
                "reference_text": "自动分离出的目标说话人。",
            },
        }
    }

    result = offline.cosyvoice3_voice_profile_result(
        lease, _reference_wav(frames=72_000)
    )

    assert calls == [("speaker-2", 2)]
    assert result["target_speaker_id"] == "speaker-2"
    assert result["isolated"] is True


def test_cosyvoice3_discovers_system_speaker_candidates_without_user_fields(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        offline,
        "_diarized_speaker_segments",
        lambda _source: [
            [{"start_ms": 0, "end_ms": 1200}],
            [{"start_ms": 1400, "end_ms": 2900}],
        ],
    )
    source = _reference_wav(frames=72_000)

    result = offline.cosyvoice3_speaker_candidate_result(
        {
            "input": {
                "speaker_selection_required": True,
                "source": {"type": "download_url"},
            }
        },
        source,
    )

    assert result["source_sha256"]
    assert [candidate["candidate_id"] for candidate in result["speaker_candidates"]] == [
        "speaker-1",
        "speaker-2",
    ]
    for candidate in result["speaker_candidates"]:
        with wave.open(
            BytesIO(base64.b64decode(candidate["data_base64"])), "rb"
        ) as audio:
            assert audio.getframerate() == 24_000


def test_automatic_diarization_maps_confirmed_speaker_by_first_appearance(
    monkeypatch,
) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class Model:
        def generate(self, audio: str, **kwargs):
            assert Path(audio).is_file()
            calls.append((audio, kwargs))
            return SimpleNamespace(
                segments=[
                    SimpleNamespace(start=0.2, end=0.8, speaker=3),
                    SimpleNamespace(start=1.0, end=2.0, speaker=1),
                    SimpleNamespace(start=2.0, end=2.8, speaker=1),
                ]
            )

    monkeypatch.setattr(
        offline, "_load_cosyvoice3_diarization_model", lambda: Model()
    )

    segments = offline._automatic_target_segments(
        _reference_wav(frames=72_000), "speaker-b", expected_speakers=2
    )

    assert len(calls) == 1
    assert calls[0][1] == {
        "threshold": 0.5,
        "min_duration": 0.25,
        "merge_gap": 0.5,
        "verbose": False,
    }
    assert segments == [{"start_ms": 1000, "end_ms": 2800}]


def test_cosyvoice3_speaker_embedding_uses_real_encoder_shape(monkeypatch) -> None:
    import mlx.core as mx

    calls: list[tuple[tuple[int, ...], int]] = []

    class Model:
        def _ensure_model_loaded(self):
            return None

        def _ensure_tokenizers_loaded(self):
            return None

        def _speaker_encoder(self, audio, *, sample_rate: int):
            calls.append((tuple(audio.shape), sample_rate))
            return mx.array(np.linspace(-0.5, 0.5, 192).reshape(1, 192))

    monkeypatch.setattr(offline, "_load_cosyvoice3_offline_model", lambda: Model())

    feature = offline._cosyvoice3_speaker_embedding(
        _reference_wav(frames=24_000)
    )

    assert calls == [((16_000,), 16_000)]
    assert len(feature) == 192 * 4
    assert np.isfinite(np.frombuffer(feature, dtype="<f4")).all()


def test_cosyvoice3_profile_result_completes_production_profile(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        offline, "_cosyvoice3_speaker_embedding", lambda _audio: _speaker_feature()
    )
    profiles = VoiceProfileStore(
        tmp_path, backend_revision=offline.COSYVOICE3_OFFLINE_REVISION
    )
    authorization = profiles.create_authorization(
        owner_id="owner",
        voice_owner="Owner",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        created_by="owner",
        evidence=None,
    )
    profile = profiles.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Production voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/a.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = profiles.claim_profile(
        "worker",
        {
            "capabilities": ["voice_profile_extraction"],
            "slots": {"voice_profile_extraction": 1},
            "model_revisions": {
                "voice_profile_extraction": offline.COSYVOICE3_OFFLINE_REVISION
            },
        },
    )
    assert lease is not None

    completed = profiles.complete_profile(
        "worker",
        str(lease["lease_id"]),
        offline.cosyvoice3_voice_profile_result(
            lease,
            _reference_wav(72_000),
            reference_transcriber=lambda _audio: "这是参考音频。",
        ),
    )

    assert completed["profile_id"] == profile["profile_id"]
    assert completed["status"] == "ready"
    assert completed["backend"] == offline.COSYVOICE3_PROFILE_BACKEND
    assert completed["backend_revision"] == offline.COSYVOICE3_OFFLINE_REVISION
    assert completed["reference_text"] == "这是参考音频。"
    generation = VoiceStudioStore(tmp_path).create_generation(
        owner_id="owner",
        profile_id=str(profile["profile_id"]),
        text="生产音色可生成",
        seed=19,
    )
    assert generation["snapshot"]["backend"] == offline.COSYVOICE3_OFFLINE_BACKEND
    assert generation["snapshot"]["voice_profile"]["reference_text"] == "这是参考音频。"
