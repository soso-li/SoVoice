from __future__ import annotations

import gc
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import wave
from threading import Barrier, Event, Thread, get_ident
from types import SimpleNamespace
from hashlib import sha256

import pytest

import sovoice.asr.mlx_audio_backend as mlx_audio_backend
import sovoice.cli as cli_module
import sovoice.cosyvoice3_offline as cosyvoice3_offline
import sovoice.worker_runtime as worker_runtime
from sovoice.asr.base import Segment
from sovoice.config import AppConfig
from sovoice.cosyvoice3_offline import COSYVOICE3_PROFILE_BACKEND
from sovoice.platform_captions import (
    PlatformCaption,
    PlatformSourceUnavailableError,
)
from sovoice.pipeline import Pipeline
from sovoice.transient_jobs import TransientJobStore
from test_media_workflow_api import TEST_ANALYSIS_CAPABILITY


def _asr_result() -> worker_runtime.LocalAsrResult:
    return worker_runtime.LocalAsrResult("text", "srt", "job", 1.0)


def _relay_pipeline():
    return SimpleNamespace(cleanup_transient=lambda _job_id: None)


def _recovered_lease_groups(
    *,
    media: list[str] | None = None,
    voice_profile: list[str] | None = None,
    voice_generation: list[str] | None = None,
    voice_design_validation: list[str] | None = None,
    voice_design_candidate: list[str] | None = None,
) -> worker_runtime.RecoveredLeaseGroups:
    namespace = worker_runtime.RecoveredLeaseNamespace
    return {
        namespace.MEDIA: media or [],
        namespace.VOICE_PROFILE: voice_profile or [],
        namespace.VOICE_GENERATION: voice_generation or [],
        namespace.VOICE_DESIGN_VALIDATION: voice_design_validation or [],
        namespace.VOICE_DESIGN_CANDIDATE: voice_design_candidate or [],
    }


def _recovered_lease_call(
    groups: worker_runtime.RecoveredLeaseGroups,
) -> tuple[list[str], list[str], list[str]]:
    namespace = worker_runtime.RecoveredLeaseNamespace
    return (
        list(groups[namespace.MEDIA]),
        list(groups[namespace.VOICE_PROFILE]),
        list(groups[namespace.VOICE_GENERATION]),
    )


class _CheckpointStore:
    def __init__(self, job_dir: Path) -> None:
        self._job_dir = job_dir
        self.deleted: list[str] = []

    def job_dir(self, _job: dict) -> Path:
        return self._job_dir

    def delete(self, job_id: str) -> None:
        self.deleted.append(job_id)


class _InterruptedPipeline:
    def __init__(self, job_dir: Path) -> None:
        self.store = _CheckpointStore(job_dir)
        self.resume_calls: list[str] = []
        self.cleanup_calls: list[str] = []
        self.force_new_calls: list[bool] = []
        self.strategy_override_calls: list[str | None] = []
        self.completed = False

    def run(
        self,
        _url: str,
        *,
        retain_transient: bool = False,
        force_new: bool = False,
        strategy_override: str | None = None,
    ) -> dict:
        assert retain_transient is True
        self.force_new_calls.append(force_new)
        self.strategy_override_calls.append(strategy_override)
        if self.completed:
            return {
                "job_id": "checkpoint-job",
                "status": "completed",
                "duration_sec": 1,
                "artifacts": {
                    "transcript": "transcript.txt",
                    "srt": "transcript.srt",
                },
            }
        return {"job_id": "checkpoint-job", "status": "running"}

    def resume(
        self,
        job_id: str,
        *,
        retain_transient: bool = False,
        strategy_override: str | None = None,
    ) -> dict:
        assert retain_transient is True
        self.strategy_override_calls.append(strategy_override)
        self.resume_calls.append(job_id)
        self.completed = True
        return {
            "job_id": job_id,
            "status": "completed",
            "duration_sec": 1,
            "artifacts": {"transcript": "transcript.txt", "srt": "transcript.srt"},
        }

    def cleanup_transient(self, job_id: str) -> None:
        self.cleanup_calls.append(job_id)

    def cleanup_expired_transients(self) -> list[str]:
        return []


def test_pipeline_lease_resumes_persisted_job_instead_of_starting_over(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "transcript.txt").write_text("checkpoint transcript\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\ncheckpoint transcript\n",
        encoding="utf-8",
    )
    pipeline = _InterruptedPipeline(tmp_path)
    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    result = worker_runtime.process_pipeline_lease(
        pipeline,  # type: ignore[arg-type]
        {"input": {"url": "https://youtu.be/checkpoint"}},
    )

    assert pipeline.resume_calls == ["checkpoint-job"]
    assert isinstance(result, worker_runtime.LocalAsrResult)
    assert result.main_transcript == "checkpoint transcript\n"
    assert "checkpoint transcript" in result.srt


def test_pipeline_lease_uses_platform_caption_without_downloading_media(
    monkeypatch,
) -> None:
    class PipelineMustNotRun:
        def run(self, _url: str):
            raise AssertionError("platform caption should bypass media download and ASR")

    caption = PlatformCaption(
        main_transcript="Platform transcript\n",
        srt="1\n00:00:00,000 --> 00:00:02,000\nPlatform transcript\n",
        subtitle_source="platform_human",
        language="en",
        raw_subtitle="WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nPlatform transcript\n",
        raw_format="vtt",
    )
    monkeypatch.setattr(
        worker_runtime,
        "fetch_platform_caption",
        lambda **_kwargs: caption,
    )

    result = worker_runtime.process_pipeline_lease(
        PipelineMustNotRun(),  # type: ignore[arg-type]
        {
            "input": {
                "platform": "youtube",
                "url": "https://youtu.be/platform-caption",
            }
        },
    )

    assert result is caption


def test_force_local_asr_skips_platform_caption(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "transcript.txt").write_text("forced ASR\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nforced ASR\n",
        encoding="utf-8",
    )
    pipeline = _InterruptedPipeline(tmp_path)
    monkeypatch.setattr(
        worker_runtime,
        "fetch_platform_caption",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("forced local ASR must not inspect platform captions")
        ),
    )

    result = worker_runtime.process_pipeline_lease(
        pipeline,  # type: ignore[arg-type]
        {
            "input": {
                "url": "https://youtu.be/force-local-asr",
                "resolution": {"force_local_asr": True},
            }
        },
    )

    assert isinstance(result, worker_runtime.LocalAsrResult)
    assert result.main_transcript == "forced ASR\n"
    second = worker_runtime.process_pipeline_lease(
        pipeline,  # type: ignore[arg-type]
        {
            "input": {
                "url": "https://youtu.be/force-local-asr",
                "resolution": {"force_local_asr": True},
            }
        },
    )
    assert isinstance(second, worker_runtime.LocalAsrResult)
    assert pipeline.force_new_calls == [True, True]


def test_fixed_chunks_retry_forces_a_new_pipeline_attempt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "transcript.txt").write_text("fixed chunks\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nfixed chunks\n",
        encoding="utf-8",
    )
    pipeline = _InterruptedPipeline(tmp_path)
    monkeypatch.setattr(
        worker_runtime,
        "fetch_platform_caption",
        lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("fixed chunk retry must stay on local ASR")
        ),
    )

    result = worker_runtime.process_pipeline_lease(
        pipeline,  # type: ignore[arg-type]
        {
            "input": {
                "url": "https://youtu.be/fixed-chunks",
                "resolution": {"asr_strategy": "fixed_chunks"},
            }
        },
    )

    assert isinstance(result, worker_runtime.LocalAsrResult)
    assert pipeline.force_new_calls == [True]
    assert pipeline.strategy_override_calls == ["fixed_chunks", "fixed_chunks"]


def test_empty_pipeline_artifacts_fail_and_remove_transient_attempt(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "transcript.txt").write_text("\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text("", encoding="utf-8")
    pipeline = _InterruptedPipeline(tmp_path)
    failures: list[tuple[str, dict[str, object]]] = []

    class Hub:
        def heartbeat(self, _worker_id, _lease_ids, _available, _capability=None):
            return None

        def complete(self, *_args, **_kwargs):
            raise AssertionError("empty ASR artifacts must not complete")

        def fail(self, _worker_id, _lease_id, message, **metadata):
            failures.append((message, metadata))

    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    worker_runtime._process_worker_lease(  # noqa: SLF001
        Hub(),  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        "worker",
        {"lease_id": "empty-lease", "input": {"url": "https://youtu.be/empty"}},
    )

    assert pipeline.store.deleted == ["checkpoint-job"]
    assert failures == [
        (
            "pipeline produced empty transcript artifacts",
            {"error_code": "no_speech_detected", "retryable": True},
        )
    ]


def test_local_completion_validation_failure_releases_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "transcript.txt").write_text("sparse speech\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nsparse speech\n",
        encoding="utf-8",
    )
    pipeline = _InterruptedPipeline(tmp_path)
    failures: list[dict[str, object]] = []

    class Store:
        def heartbeat_worker(self, *_args, **_kwargs):
            return None

        def complete_transcribe(self, *_args, **_kwargs):
            raise ValueError("srt timeline is obviously incomplete for media duration")

        def fail_work(self, *_args, **kwargs):
            failures.append(kwargs)
            return {}

    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    worker_runtime._process_worker_lease(  # noqa: SLF001
        worker_runtime.LocalWorkerClient(Store()),  # type: ignore[arg-type]
        pipeline,  # type: ignore[arg-type]
        "worker",
        {"lease_id": "invalid-lease", "input": {"url": "https://youtu.be/sparse"}},
    )

    assert failures == [
        {
            "error_code": "asr_failed",
            "message": "srt timeline is obviously incomplete for media duration",
            "retryable": True,
        }
    ]
    assert pipeline.cleanup_calls == ["checkpoint-job"]


def test_local_worker_resolves_media_relay_and_marks_success(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "transcript.txt").write_text("relay speech\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nrelay speech\n",
        encoding="utf-8",
    )
    relay_file = tmp_path / "session-1.relay"
    relay_file.write_bytes(b"audio-bytes")
    relay_sha = sha256(b"audio-bytes").hexdigest()

    seen_urls: list[str] = []

    class RelayResolvedPipeline(_InterruptedPipeline):
        def run(self, url: str, **kwargs) -> dict:
            seen_urls.append(url)
            return super().run(url, **kwargs)

    pipeline = RelayResolvedPipeline(tmp_path)
    pipeline.completed = True
    completions: list[str] = []

    class Store:
        def heartbeat_worker(self, *_args, **_kwargs):
            return None

        def validate_relay_lease(self, worker_id, lease_id, session_id):
            assert (worker_id, lease_id, session_id) == (
                "worker",
                "relay-lease",
                "session-1",
            )
            return {
                "sha256": relay_sha,
                "filename": "episode.m4a",
                "expires_at": "2099-01-01T00:00:00+00:00",
            }

        def complete_transcribe(self, _worker_id, _lease_id, main_transcript, _srt, **_metadata):
            completions.append(main_transcript)
            return {"media": {"media_id": "m1", "relay_session_id": "session-1"}}

    class RelayStore:
        def __init__(self) -> None:
            self.grants: list[tuple[str, str, str, str | None]] = []
            self.succeeded: list[tuple[str, str]] = []

        def issue_download_grant(
            self, session_id, worker_id, lease_id, *, lease_expires_at=None
        ) -> dict:
            self.grants.append((session_id, worker_id, lease_id, lease_expires_at))
            return {"token": "grant-token"}

        def relay_path(self, _session_id: str) -> Path:
            return relay_file

        def mark_succeeded(self, session_id: str, lease_id: str) -> dict:
            assert any(
                grant[0] == session_id and grant[2] == lease_id
                for grant in self.grants
            ), "mark_succeeded requires a previously issued grant"
            self.succeeded.append((session_id, lease_id))
            return {}

    relay_store = RelayStore()
    client = worker_runtime.LocalWorkerClient(
        Store(),  # type: ignore[arg-type]
        relay_store=relay_store,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    worker_runtime._process_worker_lease(  # noqa: SLF001
        client,
        pipeline,  # type: ignore[arg-type]
        "worker",
        {
            "lease_id": "relay-lease",
            "input": {
                "platform": "local",
                "url": "relay:session-1",
                "relay_session_id": "session-1",
                "relay_filename": "episode.m4a",
            },
        },
    )

    assert seen_urls == [relay_file.as_uri()]
    assert completions == ["relay speech\n"]
    assert relay_store.grants == [
        ("session-1", "worker", "relay-lease", "2099-01-01T00:00:00+00:00")
    ]
    assert relay_store.succeeded == [("session-1", "relay-lease")]


def test_local_worker_media_relay_integrity_failure_fails_lease(
    tmp_path: Path,
    monkeypatch,
) -> None:
    relay_file = tmp_path / "session-2.relay"
    relay_file.write_bytes(b"tampered-bytes")
    failures: list[dict[str, object]] = []

    class Store:
        def heartbeat_worker(self, *_args, **_kwargs):
            return None

        def validate_relay_lease(self, _worker_id, _lease_id, _session_id):
            return {
                "sha256": sha256(b"original-bytes").hexdigest(),
                "filename": "episode.m4a",
                "expires_at": "2099-01-01T00:00:00+00:00",
            }

        def complete_transcribe(self, *_args, **_kwargs):
            raise AssertionError("corrupt relay content must not complete")

        def fail_work(self, *_args, **kwargs):
            failures.append(kwargs)
            return {}

    class RelayStore:
        def issue_download_grant(
            self, _session_id, _worker_id, _lease_id, *, lease_expires_at=None
        ) -> dict:
            return {"token": "grant-token"}

        def relay_path(self, _session_id: str) -> Path:
            return relay_file

    client = worker_runtime.LocalWorkerClient(
        Store(),  # type: ignore[arg-type]
        relay_store=RelayStore(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    worker_runtime._process_worker_lease(  # noqa: SLF001
        client,
        _relay_pipeline(),  # type: ignore[arg-type]
        "worker",
        {
            "lease_id": "relay-lease-2",
            "input": {
                "platform": "local",
                "url": "relay:session-2",
                "relay_session_id": "session-2",
                "relay_filename": "episode.m4a",
            },
        },
    )

    assert failures == [
        {
            "error_code": "asr_failed",
            "message": "local Worker media relay failed integrity validation",
            "retryable": True,
        }
    ]


def test_pipeline_force_new_bypasses_completed_job_reuse(tmp_path: Path) -> None:
    created: list[str] = []

    class Store:
        @staticmethod
        def find_reusable(**_kwargs):
            return {"job_id": "cached", "status": "completed"}

        @staticmethod
        def create(**_kwargs):
            job = {"job_id": f"new-{len(created) + 1}", "status": "queued"}
            created.append(str(job["job_id"]))
            return job

        @staticmethod
        def job_dir(job):
            return tmp_path / str(job["job_id"])

        @staticmethod
        def load(job_id):
            return {"job_id": job_id, "status": "completed"}

    pipeline = Pipeline.__new__(Pipeline)
    pipeline.store = Store()
    pipeline.config = SimpleNamespace(asr=SimpleNamespace(backend="fake"))
    pipeline.event_callback = None
    pipeline.source_identity = lambda _url: ("source", "url")
    pipeline.run_signature = lambda _backend: "signature"
    pipeline._execute = lambda _job, **_kwargs: None

    cached = pipeline.run("https://youtu.be/reuse")
    first = pipeline.run("https://youtu.be/reuse", force_new=True)
    second = pipeline.run("https://youtu.be/reuse", force_new=True)

    assert cached["job_id"] == "cached"
    assert [first["job_id"], second["job_id"]] == ["new-1", "new-2"]


def test_caption_parse_failure_falls_back_to_local_asr(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "transcript.txt").write_text("fallback ASR\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\nfallback ASR\n",
        encoding="utf-8",
    )
    pipeline = _InterruptedPipeline(tmp_path)
    monkeypatch.setattr(
        worker_runtime,
        "fetch_platform_caption",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("malformed WebVTT")),
    )

    result = worker_runtime.process_pipeline_lease(
        pipeline,  # type: ignore[arg-type]
        {"input": {"platform": "bilibili", "url": "https://b23.tv/fallback"}},
    )

    assert isinstance(result, worker_runtime.LocalAsrResult)
    assert result.main_transcript == "fallback ASR\n"


def test_pipeline_failure_removes_new_transient_attempt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = TransientJobStore(tmp_path)

    class FailingPipeline:
        def __init__(self) -> None:
            self.store = store

        def run(self, url: str, **_kwargs: object) -> dict[str, object]:
            self.store.create(url, "fake")
            raise RuntimeError("failed after transient creation")

    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    with pytest.raises(RuntimeError, match="failed after transient creation"):
        worker_runtime.process_pipeline_lease(
            FailingPipeline(),  # type: ignore[arg-type]
            {"input": {"url": "https://youtu.be/transient-failure"}},
        )

    assert store.list() == []
    assert list(store.workspace_dir.iterdir()) == []


def test_expired_transient_evicts_reusable_metadata(tmp_path: Path) -> None:
    pipeline = Pipeline.__new__(Pipeline)
    pipeline.store = TransientJobStore(tmp_path)
    job = pipeline.store.create(
        "https://youtu.be/expired-transient",
        "fake",
        source_key="youtube:expired-transient",
        run_signature="fake",
    )
    job["status"] = "failed"
    pipeline.store.save(job)
    expired = datetime.now(UTC) - timedelta(days=8)
    os.utime(pipeline.store.job_dir(job), (expired.timestamp(), expired.timestamp()))

    assert pipeline.cleanup_expired_transients(now=datetime.now(UTC)) == [job["job_id"]]
    assert pipeline.store.list() == []
    assert pipeline.store.find_reusable(
        source_key="youtube:expired-transient",
        run_signature="fake",
    ) is None


def test_idle_worker_runs_recovery_expiry_without_claiming_local_asr() -> None:
    stop = Event()

    class IdlePipeline:
        def __init__(self) -> None:
            self.cleanup_calls = 0

        def cleanup_expired_transients(self):
            self.cleanup_calls += 1
            stop.set()

    class Hub:
        def register(self, _descriptor):
            return {"leases": []}

        def claim_realtime(self, _worker_id):
            return None

        def claim(self, _worker_id):
            raise AssertionError("cleanup should run before an idle claim")

    pipeline = IdlePipeline()
    worker_runtime.run_worker_loop(
        client=Hub(),  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        descriptor={"worker_id": "idle-worker"},
        stop=stop,
    )

    assert pipeline.cleanup_calls == 1


def test_lease_heartbeat_retries_transient_error_with_bounded_wait() -> None:
    class RecordingStop:
        stopped = False
        waits: list[float] = []

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            return self.stopped

    stop = RecordingStop()

    class Hub:
        calls = 0

        def heartbeat(self, *_args):
            self.calls += 1
            if self.calls == 1:
                raise worker_runtime.TransientWorkerRequestError("temporary outage")
            stop.stopped = True

    hub = Hub()
    worker_runtime._heartbeat_lease(  # noqa: SLF001
        hub,  # type: ignore[arg-type]
        "worker",
        "lease",
        stop,  # type: ignore[arg-type]
    )

    assert hub.calls == 2
    assert stop.waits[0] == worker_runtime.WORKER_HEARTBEAT_INTERVAL_SECONDS
    assert 0 < stop.waits[1] <= worker_runtime.WORKER_MAX_RECONNECT_SECONDS


def test_lease_heartbeat_stops_after_terminal_error() -> None:
    class RecordingStop:
        waits: list[float] = []

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            return False

    stop = RecordingStop()

    class Hub:
        calls = 0

        def heartbeat(self, *_args):
            self.calls += 1
            raise worker_runtime.TerminalWorkerRequestError("stale lease")

    hub = Hub()
    worker_runtime._heartbeat_lease(  # noqa: SLF001
        hub,  # type: ignore[arg-type]
        "worker",
        "lease",
        stop,  # type: ignore[arg-type]
    )

    assert hub.calls == 1
    assert stop.waits == [worker_runtime.WORKER_HEARTBEAT_INTERVAL_SECONDS]


def test_voice_design_heartbeat_retries_transient_error(
) -> None:
    class RecordingStop:
        stopped = False
        waits: list[float] = []

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            return self.stopped

    stop = RecordingStop()

    class Hub:
        calls = 0

        def heartbeat(self, *_args):
            self.calls += 1
            if self.calls == 1:
                raise worker_runtime.TransientWorkerRequestError("temporary outage")
            stop.stopped = True

    hub = Hub()
    worker_runtime._heartbeat_voice_lease(  # noqa: SLF001
        hub.heartbeat,
        "worker",
        "voice-design-lease",
        stop,  # type: ignore[arg-type]
    )

    assert hub.calls == 2
    assert stop.waits[0] == worker_runtime.WORKER_HEARTBEAT_INTERVAL_SECONDS
    assert 0 < stop.waits[1] <= worker_runtime.WORKER_MAX_RECONNECT_SECONDS


@pytest.mark.parametrize(
    ("heartbeat_loop", "client_method"),
    [
        (worker_runtime._heartbeat_voice_profile, "heartbeat_voice_profile"),  # noqa: SLF001
        (worker_runtime._heartbeat_voice_generation, "heartbeat_voice_generation"),  # noqa: SLF001
    ],
)
def test_special_voice_heartbeat_stops_after_terminal_lease_conflict(
    heartbeat_loop, client_method: str
) -> None:
    class Stop:
        waits: list[float] = []

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            return False

    class Client:
        calls = 0

        def heartbeat(self, *_args):
            self.calls += 1
            raise worker_runtime.TerminalWorkerRequestError("lease is not current")

    client = Client()
    setattr(client, client_method, client.heartbeat)
    heartbeat_loop(client, "worker", "lease", Stop())

    assert client.calls == 1


@pytest.mark.parametrize(
    ("store_method", "client_method"),
    [
        ("heartbeat_validation", "heartbeat_voice_design_validation"),
        ("heartbeat_candidates", "heartbeat_voice_design_candidate"),
    ],
)
def test_local_voice_design_heartbeat_classifies_contention(
    store_method: str, client_method: str
) -> None:
    error = sqlite3.OperationalError("database is locked")

    class Store:
        def heartbeat_worker(self, *_args, **_kwargs):
            return None

    class VoiceDesign:
        def heartbeat(self, *_args):
            raise error

    voice_design = VoiceDesign()
    setattr(voice_design, store_method, voice_design.heartbeat)
    client = worker_runtime.LocalWorkerClient(
        Store(),  # type: ignore[arg-type]
        voice_design=voice_design,  # type: ignore[arg-type]
    )

    with pytest.raises(worker_runtime.TransientWorkerRequestError):
        args = ["worker", "voice-design-lease"]
        if client_method == "heartbeat_voice_design_validation":
            args.append(TEST_ANALYSIS_CAPABILITY)
        getattr(client, client_method)(*args)


@pytest.mark.parametrize(
    ("status", "expected_error"),
    [
        (408, worker_runtime.TransientWorkerRequestError),
        (425, worker_runtime.TransientWorkerRequestError),
        (429, worker_runtime.TransientWorkerRequestError),
        (503, worker_runtime.TransientWorkerRequestError),
        (401, worker_runtime.TerminalWorkerRequestError),
        (409, worker_runtime.TerminalWorkerRequestError),
        (422, worker_runtime.TerminalWorkerRequestError),
    ],
)
def test_hub_worker_http_error_classification(
    tmp_path: Path,
    monkeypatch,
    status: int,
    expected_error: type[RuntimeError],
) -> None:
    class ErrorBody:
        def read(self, _size: int = -1) -> bytes:
            return b'{"detail":"request rejected"}'

        def close(self) -> None:
            pass

    error = worker_runtime.HTTPError(
        "https://hub.test/api/worker/heartbeat",
        status,
        "request rejected",
        {},
        ErrorBody(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        worker_runtime,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(error),
    )
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        relay_temp_root=tmp_path / "relay",
    )

    with pytest.raises(expected_error):
        client.heartbeat("worker", [], 0)


@pytest.mark.parametrize(
    "transport_error",
    [
        worker_runtime.URLError("offline"),
        worker_runtime.HTTPException("connection closed"),
    ],
    ids=["url-error", "http-exception"],
)
def test_hub_worker_transport_error_is_transient(
    tmp_path: Path,
    monkeypatch,
    transport_error: Exception,
) -> None:
    monkeypatch.setattr(
        worker_runtime,
        "urlopen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(transport_error),
    )
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        relay_temp_root=tmp_path / "relay",
    )

    with pytest.raises(worker_runtime.TransientWorkerRequestError):
        client.heartbeat("worker", [], 0)


@pytest.mark.parametrize(
    ("outcome", "expected_error"),
    [
        ("read-timeout", worker_runtime.TransientWorkerRequestError),
        ("invalid-utf8", worker_runtime.TransientWorkerRequestError),
        ("truncated-json", worker_runtime.TransientWorkerRequestError),
        ("wrong-shape", worker_runtime.TerminalWorkerRequestError),
    ],
)
def test_hub_worker_response_error_classification(
    tmp_path: Path,
    monkeypatch,
    outcome: str,
    expected_error: type[RuntimeError],
) -> None:
    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size: int = -1) -> bytes:
            if outcome == "read-timeout":
                raise TimeoutError("response timed out")
            if outcome == "invalid-utf8":
                return b"\xff"
            if outcome == "truncated-json":
                return b'{"lease":'
            return b"[]"

    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_a, **_kw: Response())
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        relay_temp_root=tmp_path / "relay",
    )

    with pytest.raises(expected_error):
        client.heartbeat("worker", [], 0)


def test_hub_worker_response_body_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[int] = []
    body = b'{"ok": true}'

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int = -1) -> bytes:
            reads.append(size)
            return body if size < 0 else body[:size]

    monkeypatch.setattr(worker_runtime, "MAX_WORKER_RESPONSE_BODY_BYTES", 8)
    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_a, **_kw: Response())
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        relay_temp_root=tmp_path / "relay",
    )

    with pytest.raises(worker_runtime.TransientWorkerRequestError):
        client.heartbeat("worker", [], 0)

    assert reads == [9]


@pytest.mark.parametrize(
    ("status", "expected_error"),
    [
        (503, worker_runtime.TransientWorkerRequestError),
        (401, worker_runtime.TerminalWorkerRequestError),
    ],
)
@pytest.mark.parametrize("body_error", [OSError, ValueError])
def test_hub_http_status_wins_when_error_body_cannot_be_read(
    tmp_path: Path,
    monkeypatch,
    status: int,
    expected_error: type[RuntimeError],
    body_error: type[Exception],
) -> None:
    class UnreadableBody:
        def read(self, _size: int = -1) -> bytes:
            raise body_error("body read failed")

        def close(self) -> None:
            pass

    error = worker_runtime.HTTPError(
        "https://hub.test/api/worker/heartbeat",
        status,
        "request rejected",
        {},
        UnreadableBody(),  # type: ignore[arg-type]
    )

    def reject(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(worker_runtime, "urlopen", reject)
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        relay_temp_root=tmp_path / "relay",
    )

    with pytest.raises(expected_error):
        client.heartbeat("worker", [], 0)


@pytest.mark.parametrize(
    "operational_error",
    [
        pytest.param(
            sqlite3.OperationalError("database is busy"),
            id="sqlite-busy-code",
        ),
        pytest.param(
            sqlite3.OperationalError("database table is locked: media_workers"),
            id="sqlite-locked-fallback",
        ),
    ],
)
def test_local_worker_heartbeat_classifies_sqlite_contention_as_transient(
    operational_error: sqlite3.OperationalError,
) -> None:
    if "busy" in str(operational_error):
        operational_error.sqlite_errorcode = getattr(
            sqlite3,
            "SQLITE_BUSY_SNAPSHOT",
            sqlite3.SQLITE_BUSY,
        )

    class Store:
        def heartbeat_worker(self, *_args, **_kwargs):
            raise operational_error

    client = worker_runtime.LocalWorkerClient(Store())  # type: ignore[arg-type]

    with pytest.raises(worker_runtime.TransientWorkerRequestError):
        client.heartbeat("worker", ["lease"], 0)


@pytest.mark.parametrize(
    ("message", "error_code"),
    [
        ("no such table: media_workers", None),
        ("database is locked", sqlite3.SQLITE_IOERR),
    ],
)
def test_local_worker_heartbeat_preserves_non_contention_sqlite_error(
    message: str,
    error_code: int | None,
) -> None:
    error = sqlite3.OperationalError(message)
    if error_code is not None:
        error.sqlite_errorcode = error_code

    class Store:
        def heartbeat_worker(self, *_args, **_kwargs):
            raise error

    client = worker_runtime.LocalWorkerClient(Store())  # type: ignore[arg-type]

    with pytest.raises(sqlite3.OperationalError) as raised:
        client.heartbeat("worker", ["lease"], 0)

    assert raised.value is error

    class RecordingStop:
        waits: list[float] = []

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            return False

    stop = RecordingStop()
    worker_runtime._heartbeat_lease(  # noqa: SLF001
        client,
        "worker",
        "lease",
        stop,  # type: ignore[arg-type]
    )
    assert stop.waits == [worker_runtime.WORKER_HEARTBEAT_INTERVAL_SECONDS]


def test_local_worker_heartbeat_retries_sqlite_busy_without_busy_loop() -> None:
    class RecordingStop:
        stopped = False
        waits: list[float] = []

        def wait(self, delay: float) -> bool:
            self.waits.append(delay)
            return self.stopped

    stop = RecordingStop()

    class Store:
        calls = 0

        def heartbeat_worker(self, *_args, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                error = sqlite3.OperationalError("database is locked")
                error.sqlite_errorcode = sqlite3.SQLITE_LOCKED
                raise error
            stop.stopped = True

    store = Store()
    client = worker_runtime.LocalWorkerClient(store)  # type: ignore[arg-type]
    worker_runtime._heartbeat_lease(  # noqa: SLF001
        client,
        "worker",
        "lease",
        stop,  # type: ignore[arg-type]
    )

    assert store.calls == 2
    assert stop.waits[0] == worker_runtime.WORKER_HEARTBEAT_INTERVAL_SECONDS
    assert 0 < stop.waits[1] <= worker_runtime.WORKER_MAX_RECONNECT_SECONDS


@pytest.mark.parametrize("operation", ["route", "generation", "failure"])
@pytest.mark.parametrize("contention", [True, False], ids=["busy", "terminal"])
def test_local_analysis_request_classifies_only_sqlite_contention_as_transient(
    operation: str,
    contention: bool,
) -> None:
    error = sqlite3.OperationalError(
        "database is locked" if contention else "disk I/O error"
    )
    error.sqlite_errorcode = (
        sqlite3.SQLITE_BUSY if contention else sqlite3.SQLITE_IOERR
    )

    class Store:
        calls = 0

        def _request(self):
            self.calls += 1
            if self.calls == 1:
                raise error
            return {"status": "completed"}

        def complete_analysis_route(self, *_args, **_kwargs):
            return self._request()

        def complete_analysis_generation(self, *_args, **_kwargs):
            return self._request()

        def fail_work(self, *_args, **_kwargs):
            return self._request()

    store = Store()
    client = worker_runtime.LocalWorkerClient(store)  # type: ignore[arg-type]

    def request():
        if operation == "route":
            return client.complete_analysis_route("worker", "lease", "04", 1)
        if operation == "generation":
            return client.complete_analysis_generation(
                "worker", "lease", {"markdown": "摘要"}, 1
            )
        return client.fail_analysis("worker", "lease", "failed", 1)

    expected_error = (
        worker_runtime.TransientWorkerRequestError
        if contention
        else sqlite3.OperationalError
    )
    with pytest.raises(expected_error) as raised:
        request()

    if contention:
        assert request() == ({"status": "completed"} if operation == "failure" else None)
        assert store.calls == 2
    else:
        assert raised.value is error
        assert store.calls == 1


def test_worker_loop_reconnects_and_retries_ambiguous_submit_without_redo(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "transcript.txt").write_text("checkpoint transcript\n", encoding="utf-8")
    (tmp_path / "transcript.srt").write_text(
        "1\n00:00:00,000 --> 00:00:01,000\ncheckpoint transcript\n",
        encoding="utf-8",
    )
    pipeline = _InterruptedPipeline(tmp_path)
    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)
    stop = Event()
    lease = {
        "lease_id": "durable-lease",
        "input": {"url": "https://youtu.be/checkpoint"},
    }

    class RestartingHub:
        def __init__(self) -> None:
            self.registrations = 0
            self.completions = 0

        def register(self, _descriptor):
            self.registrations += 1
            return {"leases": [] if self.registrations == 1 else [lease]}

        def claim(self, _worker_id):
            return lease

        def claim_realtime(self, _worker_id):
            return None

        def heartbeat(self, _worker_id, _lease_ids, _available, _capability=None):
            return None

        def heartbeat_recovered(self, *_args):
            return None

        def complete(self, _worker_id, _lease_id, _transcript, _srt, **metadata):
            assert metadata == {"media_duration_seconds": 1.0}
            self.completions += 1
            if self.completions == 1:
                raise RuntimeError("Hub restarted during submit")
            stop.set()

        def fail(self, _worker_id, _lease_id, _message):
            raise AssertionError("processing should not fail")

    hub = RestartingHub()
    monkeypatch.setattr(worker_runtime, "WORKER_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(worker_runtime, "WORKER_MAX_RECONNECT_SECONDS", 0.02)

    worker_runtime.run_worker_loop(
        client=hub,  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        descriptor={"worker_id": "remote-worker"},
        stop=stop,
    )

    assert hub.registrations == 2
    assert hub.completions == 2
    assert pipeline.resume_calls == ["checkpoint-job"]
    assert pipeline.cleanup_calls == ["checkpoint-job"]


def test_worker_reports_platform_404_without_running_asr(monkeypatch) -> None:
    stop = Event()
    lease = {
        "lease_id": "unavailable-lease",
        "input": {
            "platform": "youtube",
            "url": "https://youtu.be/removed",
        },
    }

    class Hub:
        def register(self, _descriptor):
            return {"leases": [lease]}

        def heartbeat_recovered(self, *_args):
            return None

        def claim_realtime(self, _worker_id):
            return None

        def claim(self, _worker_id):
            return None

        def heartbeat(self, _worker_id, _lease_ids, _available, _capability=None):
            return None

        def complete(self, *_args, **_kwargs):
            raise AssertionError("unavailable source must not complete")

        def fail(self, _worker_id, _lease_id, message, **metadata):
            assert "404" in message
            assert metadata == {
                "error_code": "source_unavailable",
                "retryable": True,
            }
            stop.set()

    class PipelineMustNotRun:
        def cleanup_expired_transients(self):
            return []

        def run(self, _url):
            raise AssertionError("unavailable source must not run ASR")

    monkeypatch.setattr(
        worker_runtime,
        "fetch_platform_caption",
        lambda **_kwargs: (_ for _ in ()).throw(
            PlatformSourceUnavailableError("HTTP Error 404")
        ),
    )

    worker_runtime.run_worker_loop(
        client=Hub(),  # type: ignore[arg-type]
        pipeline=PipelineMustNotRun(),  # type: ignore[arg-type]
        descriptor={"worker_id": "source-worker"},
        stop=stop,
    )


def test_worker_keeps_asr_model_unavailable_as_asr_failure(monkeypatch) -> None:
    lease = {
        "lease_id": "asr-unavailable-lease",
        "input": {"platform": "youtube", "url": "https://youtu.be/asr-failure"},
    }
    failures: list[tuple[str, dict[str, object]]] = []

    class Hub:
        def heartbeat(self, _worker_id, _lease_ids, _available, _capability=None):
            return None

        def complete(self, *_args, **_kwargs):
            raise AssertionError("failed ASR must not complete")

        def fail(self, _worker_id, _lease_id, message, **metadata):
            failures.append((message, metadata))

    class FailedPipeline:
        def run(self, _url, *, retain_transient=False):
            raise RuntimeError("ASR model unavailable")

    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    worker_runtime._process_worker_lease(  # noqa: SLF001
        Hub(),  # type: ignore[arg-type]
        FailedPipeline(),  # type: ignore[arg-type]
        "worker",
        lease,
    )

    assert failures == [
        (
            "ASR model unavailable",
            {"error_code": "asr_failed", "retryable": True},
        )
    ]


def test_worker_keeps_asr_http_404_as_asr_failure(monkeypatch) -> None:
    lease = {
        "lease_id": "asr-404-lease",
        "input": {"platform": "youtube", "url": "https://youtu.be/asr-404"},
    }
    failures: list[str] = []

    class Hub:
        def heartbeat(self, _worker_id, _lease_ids, _available, _capability=None):
            return None

        def fail(self, _worker_id, _lease_id, message, **_metadata):
            failures.append(message)

    class FailedPipeline:
        def run(self, _url, *, retain_transient=False):
            raise RuntimeError("ASR API HTTP Error 404: model endpoint missing")

    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)

    worker_runtime._process_worker_lease(  # noqa: SLF001
        Hub(),  # type: ignore[arg-type]
        FailedPipeline(),  # type: ignore[arg-type]
        "worker",
        lease,
    )

    assert failures == ["ASR API HTTP Error 404: model endpoint missing"]


@pytest.mark.parametrize(
    ("message", "expected_message", "truncated"),
    [
        ("short-\udcff-diagnostic", "short-\\udcff-diagnostic", False),
        ("转写诊断🙂\n" * 20_000, None, True),
        (("混合🙂\udcff\"\\\n" * 20_000), None, True),
    ],
    ids=["short-surrogate", "multibyte", "mixed-surrogate"],
)
def test_remote_worker_bounds_transcribe_failure_json(
    tmp_path: Path,
    monkeypatch,
    message: str,
    expected_message: str | None,
    truncated: bool,
) -> None:
    captured: dict[str, bytes] = {}

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size: int = -1) -> bytes:
            return b"{}"

    def fake_urlopen(request, **_kwargs):
        captured["body"] = bytes(request.data)
        return Response()

    monkeypatch.setattr(worker_runtime, "urlopen", fake_urlopen)
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        "credential",
        relay_temp_root=tmp_path / "relay",
    )
    client.fail(
        "worker",
        "lease",
        message,
        error_code="asr_failed",
        retryable=True,
    )

    assert len(captured["body"]) < worker_runtime.MAX_WORKER_FAILURE_BODY_BYTES
    payload = json.loads(captured["body"])
    assert payload["error_code"] == "asr_failed"
    if truncated:
        assert payload["message"].endswith("...[truncated]")
    else:
        assert payload["message"] == expected_message


def test_worker_cli_uses_environment_credential(
    tmp_path: Path,
    monkeypatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run_remote_worker(**kwargs) -> None:
        captured.update(kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SOVOICE_WORKER_CREDENTIAL", "worker-secret")
    monkeypatch.setattr(worker_runtime, "run_remote_worker", fake_run_remote_worker)

    result = cli_module.main(
        [
            "worker",
            "--hub",
            "https://sovoice.example.test",
            "--worker-id",
            "remote-worker",
            "--workspace",
            str(tmp_path / "worker-jobs"),
        ]
    )

    assert result == 0
    assert captured["hub_url"] == "https://sovoice.example.test"
    assert captured["worker_id"] == "remote-worker"
    assert captured["credential"] == "worker-secret"
    assert captured["config"].workspace_dir == str(tmp_path / "worker-jobs")


def test_relay_download_streams_and_rejects_corrupt_content(
    tmp_path: Path, monkeypatch
) -> None:
    body = b"corrupt"

    class Response:
        headers = {
            "Content-Length": str(len(body)),
            "X-SoVoice-SHA256": sha256(b"expected").hexdigest(),
        }

        def __enter__(self):
            self.offset = 0
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int) -> bytes:
            chunk = body[self.offset : self.offset + size]
            self.offset += len(chunk)
            return chunk

    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_args, **_kwargs: Response())
    client = worker_runtime.HubWorkerClient(
        "https://hub.test", "credential", relay_temp_root=tmp_path / "relay-temp"
    )
    with pytest.raises(RuntimeError, match="checksum"):
        client.download_relay(
            "worker", "lease", "token", "audio.wav", len(body),
            sha256(b"expected").hexdigest(),
        )


def test_relay_download_stops_when_body_exceeds_declared_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = 0

    class Response:
        headers = {
            "Content-Length": "3",
            "X-SoVoice-SHA256": sha256(b"abc").hexdigest(),
        }

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size: int) -> bytes:
            nonlocal reads
            reads += 1
            return b"abc" if reads == 1 else b"unexpected"

    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_args, **_kwargs: Response())
    root = tmp_path / "relay-temp"
    client = worker_runtime.HubWorkerClient(
        "https://hub.test", "credential", relay_temp_root=root
    )

    with pytest.raises(RuntimeError, match="exceeded declared size"):
        client.download_relay(
            "worker", "lease", "token", "audio.wav", 3, sha256(b"abc").hexdigest()
        )

    assert reads == 2
    assert not list(root.glob("sovoice-relay-*"))


def test_worker_relay_cleanup_failure_is_audited_and_retried(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-stale"
    directory.mkdir(parents=True)
    (directory / "audio.wav").write_bytes(b"audio")
    original_rmtree = worker_runtime.shutil.rmtree
    calls = 0

    def fail_once(path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("busy")
        original_rmtree(path)

    monkeypatch.setattr(worker_runtime.shutil, "rmtree", fail_once)
    client = worker_runtime.HubWorkerClient(
        "https://hub.test", "credential", relay_temp_root=root
    )
    assert directory.exists()
    assert '"event": "cleanup_failed"' in (root / "cleanup-audit.jsonl").read_text()

    client.cleanup_relay_temp(directory)
    assert not directory.exists()
    audit = (root / "cleanup-audit.jsonl").read_text()
    assert '"event": "cleanup_completed"' in audit


def test_worker_relay_cleanup_is_idempotent_after_directory_was_removed(
    tmp_path: Path,
) -> None:
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-already-removed"
    directory.mkdir(parents=True)
    client = worker_runtime.HubWorkerClient(
        "https://hub.test", "credential", relay_temp_root=root
    )
    directory.mkdir()
    (root / "relay-recovery.json").write_text(
        json.dumps(
            {
                "records": {
                    "session-a": {
                        "session_id": "session-a",
                        "path": directory.name,
                        "status": "downloaded",
                        "recovery_expires_at": (
                            datetime.now(UTC) + timedelta(seconds=30)
                        ).isoformat(),
                    }
                }
            }
        )
    )
    directory.rmdir()

    assert client.cleanup_relay_temp(directory, session_id="session-a") is True
    assert json.loads((root / "relay-recovery.json").read_text())["records"] == {}
    assert '"event": "cleanup_completed"' in (
        root / "cleanup-audit.jsonl"
    ).read_text()


def _relay_response(body: bytes):
    class Response:
        headers = {
            "Content-Length": str(len(body)),
            "X-SoVoice-SHA256": sha256(body).hexdigest(),
        }

        def __enter__(self):
            self.offset = 0
            return self

        def __exit__(self, *_args):
            return None

        def read(self, size: int) -> bytes:
            chunk = body[self.offset : self.offset + size]
            self.offset += len(chunk)
            return chunk

    return Response()


def _relay_lease(body: bytes) -> dict:
    return {
        "lease_id": "lease-a",
        "input": {
            "url": "relay://pending",
            "relay_session_id": "session-a",
            "relay_token": "grant-a",
            "relay_filename": "audio.wav",
            "relay_size": len(body),
            "relay_sha256": sha256(body).hexdigest(),
        },
    }


def test_relay_source_is_deleted_only_after_hub_accepts_completion(
    tmp_path: Path, monkeypatch
) -> None:
    body = b"valid audio"
    root = tmp_path / "relay-temp"
    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_a, **_kw: _relay_response(body))

    class Hub(worker_runtime.HubWorkerClient):
        def heartbeat(self, *_args):
            return None

        def complete(self, *_args, **_kwargs):
            return None

        def fail(self, *_args):
            raise AssertionError("success must not fail")

    monkeypatch.setattr(worker_runtime, "process_pipeline_lease", lambda *_a: _asr_result())
    client = Hub("https://hub.test", relay_temp_root=root)
    worker_runtime._process_worker_lease(
        client, _relay_pipeline(), "worker-a", _relay_lease(body)
    )

    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert "session-a" not in records


@pytest.mark.parametrize("failure", ["asr", "complete_rejected", "complete_network"])
def test_relay_source_is_retained_for_recoverable_processing_failures(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    body = b"valid audio"
    root = tmp_path / "relay-temp"
    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_a, **_kw: _relay_response(body))

    class Hub(worker_runtime.HubWorkerClient):
        def heartbeat(self, *_args):
            return None

        def complete(self, *_args, **_kwargs):
            if failure == "complete_rejected":
                raise RuntimeError("Hub rejected worker request (409): stale lease")
            if failure == "complete_network":
                raise RuntimeError("Hub worker request failed: offline")

        def fail(self, *_args, **_kwargs):
            return None

    def process(*_args):
        if failure == "asr":
            raise RuntimeError("ASR failed")
        return _asr_result()

    monkeypatch.setattr(worker_runtime, "process_pipeline_lease", process)
    client = Hub("https://hub.test", relay_temp_root=root)
    if failure.startswith("complete_"):
        with pytest.raises(RuntimeError):
            worker_runtime._process_worker_lease(
                client, _relay_pipeline(), "worker-a", _relay_lease(body)
            )
    else:
        worker_runtime._process_worker_lease(
            client, _relay_pipeline(), "worker-a", _relay_lease(body)
        )

    record = json.loads((root / "relay-recovery.json").read_text())["records"]["session-a"]
    assert record["status"] == "recovery_pending"
    assert (root / record["path"] / "audio.wav").read_bytes() == body
    assert record["lease_id"] == "lease-a"
    assert record["recovery_expires_at"]


def test_first_relay_failure_tightens_local_deadline_from_hub_response(
    tmp_path: Path, monkeypatch
) -> None:
    body = b"valid audio"
    worker_now = datetime(2026, 1, 1, 0, 1, tzinfo=UTC)
    hub_deadline = datetime(2026, 1, 1, 0, 0, 20, tzinfo=UTC)
    root = tmp_path / "relay-temp"
    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_a, **_kw: _relay_response(body))
    monkeypatch.setattr(
        worker_runtime,
        "process_pipeline_lease",
        lambda *_a: (_ for _ in ()).throw(RuntimeError("ASR failed")),
    )

    class Hub(worker_runtime.HubWorkerClient):
        def heartbeat(self, *_args):
            return None

        def fail(self, *_args, **_kwargs):
            return {"relay": {"recovery_expires_at": hub_deadline.isoformat()}}

    client = Hub(
        "https://hub.test",
        relay_temp_root=root,
        relay_recovery_ttl_seconds=120,
        clock=lambda: worker_now,
    )
    worker_runtime._process_worker_lease(
        client, _relay_pipeline(), "worker-a", _relay_lease(body)
    )

    record = json.loads((root / "relay-recovery.json").read_text())["records"][
        "session-a"
    ]
    assert record["recovery_expires_at"] == hub_deadline.isoformat()
    audit = (root / "cleanup-audit.jsonl").read_text()
    assert '"event": "recovery_deadline_reconciled"' in audit


def test_downloaded_relay_survives_restart_and_reuses_valid_download(
    tmp_path: Path, monkeypatch
) -> None:
    body = b"valid audio"
    root = tmp_path / "relay-temp"
    downloads = 0

    def open_relay(*_args, **_kwargs):
        nonlocal downloads
        downloads += 1
        return _relay_response(body)

    monkeypatch.setattr(worker_runtime, "urlopen", open_relay)
    first = worker_runtime.HubWorkerClient("https://hub.test", relay_temp_root=root)
    path = first.download_relay(
        "worker-a", "lease-a", "grant-a", "audio.wav",
        len(body), sha256(body).hexdigest(), session_id="session-a",
    )
    restarted = worker_runtime.HubWorkerClient("https://hub.test", relay_temp_root=root)
    reused = restarted.download_relay(
        "worker-a", "lease-a", "grant-b", "audio.wav",
        len(body), sha256(body).hexdigest(), session_id="session-a",
    )

    assert reused == path
    assert downloads == 1


def test_restarted_worker_retries_retained_relay_then_cleans_after_acceptance(
    tmp_path: Path, monkeypatch
) -> None:
    body = b"valid audio"
    root = tmp_path / "relay-temp"
    downloads = 0

    def open_relay(*_args, **_kwargs):
        nonlocal downloads
        downloads += 1
        return _relay_response(body)

    monkeypatch.setattr(worker_runtime, "urlopen", open_relay)
    monkeypatch.setattr(worker_runtime, "process_pipeline_lease", lambda *_a: _asr_result())

    class Hub(worker_runtime.HubWorkerClient):
        reject_completion = True

        def heartbeat(self, *_args):
            return None

        def complete(self, *_args, **_kwargs):
            if self.reject_completion:
                raise RuntimeError("Hub worker request failed: offline")

        def fail(self, *_args):
            raise AssertionError("processing must succeed")

    first = Hub("https://hub.test", relay_temp_root=root)
    with pytest.raises(RuntimeError, match="offline"):
        worker_runtime._process_worker_lease(
            first, _relay_pipeline(), "worker-a", _relay_lease(body)
        )

    restarted = Hub("https://hub.test", relay_temp_root=root)
    restarted.reject_completion = False
    worker_runtime._process_worker_lease(
        restarted, _relay_pipeline(), "worker-a", _relay_lease(body)
    )

    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert "session-a" not in records
    assert downloads == 1


def test_expired_relay_recovery_is_cleaned_and_failure_is_audited(
    tmp_path: Path, monkeypatch
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-expired"
    directory.mkdir(parents=True)
    (directory / "audio.wav").write_bytes(b"audio")
    index = {
        "records": {
            "session-a": {
                "session_id": "session-a",
                "lease_id": "lease-a",
                "path": directory.name,
                "filename": "audio.wav",
                "status": "recovery_pending",
                "recovery_expires_at": (now - timedelta(seconds=1)).isoformat(),
            }
        }
    }
    (root / "relay-recovery.json").write_text(json.dumps(index))
    monkeypatch.setattr(worker_runtime.shutil, "rmtree", lambda _path: (_ for _ in ()).throw(OSError("busy")))

    worker_runtime.HubWorkerClient(
        "https://hub.test", relay_temp_root=root, clock=lambda: now
    )

    record = json.loads((root / "relay-recovery.json").read_text())["records"]["session-a"]
    assert record["status"] == "cleanup_failed"
    audit = (root / "cleanup-audit.jsonl").read_text()
    assert '"event": "cleanup_failed"' in audit
    assert '"session_id": "session-a"' in audit


def test_expired_relay_recovery_is_removed_by_startup_janitor(tmp_path: Path) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-expired"
    directory.mkdir(parents=True)
    (directory / "audio.wav").write_bytes(b"audio")
    (root / "relay-recovery.json").write_text(
        json.dumps(
            {
                "records": {
                    "session-a": {
                        "session_id": "session-a",
                        "lease_id": "lease-a",
                        "path": directory.name,
                        "filename": "audio.wav",
                        "status": "recovery_pending",
                        "recovery_expires_at": (
                            now - timedelta(seconds=1)
                        ).isoformat(),
                    }
                }
            }
        )
    )

    worker_runtime.HubWorkerClient(
        "https://hub.test", relay_temp_root=root, clock=lambda: now
    )

    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert "session-a" not in records
    assert not directory.exists()
    audit = (root / "cleanup-audit.jsonl").read_text()
    assert '"event": "cleanup_completed"' in audit
    assert '"session_id": "session-a"' in audit


def test_relay_recovery_deadline_is_never_extended_and_hub_deadline_wins(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-retained"
    directory.mkdir(parents=True)
    path = directory / "audio.wav"
    path.write_bytes(b"audio")
    first_deadline = now + timedelta(seconds=20)
    (root / "relay-recovery.json").write_text(
        json.dumps(
            {
                "records": {
                    "session-a": {
                        "session_id": "session-a",
                        "lease_id": "lease-a",
                        "path": directory.name,
                        "filename": path.name,
                        "status": "downloaded",
                        "recovery_expires_at": first_deadline.isoformat(),
                    }
                }
            }
        )
    )
    client = worker_runtime.HubWorkerClient(
        "https://hub.test",
        relay_temp_root=root,
        relay_recovery_ttl_seconds=60,
        clock=lambda: now,
    )

    client.retain_relay_temp(
        "session-a",
        "lease-b",
        path,
        reason="processing_failed",
        hub_recovery_expires_at=(now + timedelta(seconds=10)).isoformat(),
    )
    record = json.loads((root / "relay-recovery.json").read_text())["records"][
        "session-a"
    ]
    assert record["recovery_expires_at"] == (now + timedelta(seconds=10)).isoformat()

    now += timedelta(seconds=5)
    client.retain_relay_temp(
        "session-a", "lease-c", path, reason="processing_failed"
    )
    record = json.loads((root / "relay-recovery.json").read_text())["records"][
        "session-a"
    ]
    assert record["recovery_expires_at"] == (now + timedelta(seconds=5)).isoformat()


def test_voice_failure_uses_earlier_hub_recovery_deadline_without_extending_on_retry(
    tmp_path: Path,
) -> None:
    worker_now = datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-voice"
    directory.mkdir(parents=True)
    path = directory / "voice.wav"
    path.write_bytes(b"voice")
    worker_deadline = worker_now + timedelta(seconds=60)
    hub_deadline = worker_now + timedelta(seconds=8)
    (root / "relay-recovery.json").write_text(
        json.dumps(
            {
                "records": {
                    "voice-session": {
                        "session_id": "voice-session",
                        "lease_id": "lease-a",
                        "path": directory.name,
                        "filename": path.name,
                        "status": "recovery_pending",
                        "recovery_expires_at": worker_deadline.isoformat(),
                    }
                }
            }
        )
    )

    class Hub(worker_runtime.HubWorkerClient):
        returned_deadline = hub_deadline.isoformat()
        network_uncertain = False

        def _post(self, _path, _payload):
            if self.network_uncertain:
                raise RuntimeError("connection closed before response")
            return {
                "profile": {"profile_id": "profile-a", "status": "failed"},
                "relay": {
                    "session_id": "voice-session",
                    "status": "recoverable",
                    "recovery_expires_at": self.returned_deadline,
                },
            }

    client = Hub("https://hub.test", relay_temp_root=root, clock=lambda: worker_now)
    failed = client.fail_voice_profile(
        "worker-a", "lease-a", "failed", retryable=False
    )
    assert failed["relay"]["recovery_expires_at"] == hub_deadline.isoformat()
    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert records["voice-session"]["recovery_expires_at"] == hub_deadline.isoformat()

    client.network_uncertain = True
    with pytest.raises(RuntimeError, match="connection closed"):
        client.fail_voice_profile(
            "worker-a", "lease-a", "unknown result", retryable=False
        )
    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert records["voice-session"]["recovery_expires_at"] == hub_deadline.isoformat()

    client.network_uncertain = False
    client.returned_deadline = (worker_now + timedelta(seconds=120)).isoformat()
    client.fail_voice_profile("worker-a", "lease-a", "failed again", retryable=False)
    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert records["voice-session"]["recovery_expires_at"] == hub_deadline.isoformat()


def test_first_voice_failure_response_loss_keeps_hub_grant_deadline(
    tmp_path: Path,
) -> None:
    worker_now = datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    hub_deadline = worker_now + timedelta(seconds=8)
    root = tmp_path / "relay-temp"
    directory = root / "sovoice-relay-first-loss"
    directory.mkdir(parents=True)
    path = directory / "voice.wav"
    path.write_bytes(b"voice")
    (root / "relay-recovery.json").write_text(
        json.dumps(
            {
                "records": {
                    "voice-session": {
                        "session_id": "voice-session",
                        "lease_id": "lease-a",
                        "path": directory.name,
                        "filename": path.name,
                        "status": "recovery_pending",
                        "recovery_expires_at": hub_deadline.isoformat(),
                    }
                }
            }
        )
    )

    class LostResponseHub(worker_runtime.HubWorkerClient):
        def _post(self, _path, _payload):
            raise RuntimeError("connection closed after Hub accepted failure")

    client = LostResponseHub(
        "https://hub.test", relay_temp_root=root, clock=lambda: worker_now
    )
    with pytest.raises(RuntimeError, match="connection closed"):
        client.fail_voice_profile(
            "worker-a", "lease-a", "failed", retryable=False
        )
    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert records["voice-session"]["recovery_expires_at"] == hub_deadline.isoformat()


@pytest.mark.parametrize("source_kind", ["worker_local", "relay_upload"])
@pytest.mark.parametrize("mutation", ["grow", "replace"])
@pytest.mark.parametrize("mutation_timing", ["before_open", "after_open"])
def test_voice_file_read_is_single_open_bounded_and_fd_stable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_kind: str,
    mutation: str,
    mutation_timing: str,
) -> None:
    original = b"1234"
    source_path = tmp_path / "voice.wav"
    source_path.write_bytes(original)
    expected_sha256 = sha256(original).hexdigest()
    source = {
        "type": source_kind,
        "size": len(original),
        "sha256": expected_sha256,
    }
    if source_kind == "worker_local":
        source.update(
            {
                "worker_id": "worker-a",
                "path": str(source_path),
                "filename": source_path.name,
            }
        )
    else:
        source.update(
            {
                "session_id": "session-a",
                "filename": source_path.name,
            }
        )
    lease = {
        "lease_id": "lease-a",
        "input": {"source": source},
    }

    class Client:
        def fetch_voice_relay(self, _worker_id, _lease_id, _source):
            return source_path

    original_open = Path.open
    read_sizes: list[int] = []

    def mutate() -> None:
        if mutation == "grow":
            with original_open(source_path, "ab") as output:
                output.write(b"567890")
        else:
            replacement = tmp_path / "replacement.wav"
            with original_open(replacement, "wb") as output:
                output.write(b"zzzz")
            os.replace(replacement, source_path)

    class MutatingFile:
        def __init__(self, handle) -> None:
            self.handle = handle
            self.mutated = False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            read_sizes.append(size)
            if not self.mutated and mutation_timing == "after_open":
                self.mutated = True
                mutate()
            return self.handle.read(size)

    def mutating_open(path: Path, *args, **kwargs):
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if (
            path == source_path
            and "rb" in mode
            and mutation_timing == "before_open"
        ):
            mutate()
        handle = original_open(path, *args, **kwargs)
        if path == source_path and "rb" in mode:
            return MutatingFile(handle)
        return handle

    monkeypatch.setattr(worker_runtime, "MAX_VOICE_SOURCE_BYTES", 8)
    monkeypatch.setattr(Path, "open", mutating_open)

    if mutation == "grow" or mutation_timing == "before_open":
        with pytest.raises((ValueError, RuntimeError)):
            worker_runtime._voice_source_bytes(  # noqa: SLF001
                Client(), "worker-a", lease
            )
    else:
        data, _, _ = worker_runtime._voice_source_bytes(  # noqa: SLF001
            Client(), "worker-a", lease
        )
        assert data == original
    if mutation == "grow" and mutation_timing == "before_open":
        assert read_sizes == []
        return
    assert read_sizes
    assert all(0 < size <= 9 for size in read_sizes)


def test_worker_loop_periodically_retries_relay_janitor_without_download(
    tmp_path: Path,
    monkeypatch,
) -> None:
    stop = Event()

    class Hub(worker_runtime.HubWorkerClient):
        def __init__(self) -> None:
            super().__init__("https://hub.test", relay_temp_root=tmp_path / "relay")
            self.janitor_calls = 0

        def run_relay_janitor(self) -> None:
            self.janitor_calls += 1
            if self.janitor_calls == 2:
                stop.set()

        def register(self, _descriptor):
            return {"leases": []}

        def claim(self, _worker_id):
            return None

        def claim_realtime(self, _worker_id):
            return None

        def heartbeat(self, _worker_id, _lease_ids, _available, _capability=None):
            return None

    hub = Hub()
    monkeypatch.setattr(worker_runtime, "WORKER_POLL_INTERVAL_SECONDS", 0.001)
    worker_runtime.run_worker_loop(
        client=hub,  # type: ignore[arg-type]
        pipeline=SimpleNamespace(cleanup_expired_transients=lambda: []),
        descriptor={"worker_id": "remote-worker"},
        stop=stop,
    )

    assert hub.janitor_calls == 2


@pytest.mark.parametrize("janitor_error", [RuntimeError, OSError])
@pytest.mark.parametrize("claim_kind", ["offline", "realtime"])
def test_worker_claims_continue_when_relay_janitor_fails(
    tmp_path: Path,
    monkeypatch,
    janitor_error: type[Exception],
    claim_kind: str,
) -> None:
    stop = Event()

    class Hub(worker_runtime.HubWorkerClient):
        registrations = 0
        offline_claims = 0
        realtime_claims = 0
        heartbeats = 0
        completed = False

        def run_relay_janitor(self):
            raise janitor_error("janitor unavailable")

        def register(self, _descriptor):
            self.registrations += 1
            return {"leases": []}

        def claim_realtime(self, _worker_id):
            self.realtime_claims += 1
            if claim_kind == "realtime" and self.realtime_claims == 1:
                return {"operation_id": "op", "lease_id": "realtime-lease"}
            return None

        def claim(self, _worker_id):
            self.offline_claims += 1
            if claim_kind == "offline" and self.offline_claims == 1:
                return {
                    "lease_id": "offline-lease",
                    "input": {"url": "https://example.test/media"},
                }
            return None

        def heartbeat(self, *_args):
            self.heartbeats += 1

        def complete(self, *_args, **_kwargs):
            self.completed = True
            stop.set()

        def fail(self, *_args, **_kwargs):
            raise AssertionError("offline claim must not fail")

    client = Hub("https://hub.test", relay_temp_root=tmp_path / "relay")
    pipeline = SimpleNamespace(
        config=AppConfig(),
        cleanup_expired_transients=lambda: [],
    )
    monkeypatch.setattr(worker_runtime, "fetch_platform_caption", lambda **_kwargs: None)
    monkeypatch.setattr(
        worker_runtime, "process_pipeline_lease", lambda *_args: _asr_result()
    )

    def process_realtime(*_args):
        client.completed = True
        stop.set()

    monkeypatch.setattr(worker_runtime, "process_realtime_operation", process_realtime)
    monkeypatch.setattr(worker_runtime, "WORKER_POLL_INTERVAL_SECONDS", 0.001)

    worker_runtime.run_worker_loop(
        client=client,
        pipeline=pipeline,  # type: ignore[arg-type]
        descriptor={"worker_id": "worker"},
        stop=stop,
    )

    assert client.registrations == 1
    assert client.completed is True
    assert client.realtime_claims >= 1
    if claim_kind == "offline":
        assert client.offline_claims == 1
    assert client.heartbeats >= 1


@pytest.mark.parametrize(
    ("arrival_order", "expected_realtime"),
    [
        (("realtime_asr", "realtime_tts"), ["realtime_asr", "realtime_tts"]),
        (("realtime_tts", "realtime_asr"), ["realtime_tts", "realtime_asr"]),
    ],
)
def test_fake_worker_preempts_offline_checkpoints_in_realtime_arrival_order(
    monkeypatch: pytest.MonkeyPatch,
    arrival_order: tuple[str, str],
    expected_realtime: list[str],
) -> None:
    stop = Event()
    processed: list[str] = []

    class Client:
        voice_claims = 0
        realtime_asr_pending = False
        realtime_tts_pending = False
        media = ["manual_media", "automatic_subscription"]

        def register(self, _descriptor):
            return {"leases": [], "voice_generation_leases": []}

        def run_relay_janitor(self):
            return None

        def heartbeat(self, *_args):
            return None

        def claim_realtime_tts(self, _worker_id):
            if not self.realtime_tts_pending:
                return None
            self.realtime_tts_pending = False
            return {"generation_id": "realtime-tts", "lease_id": "tts-lease"}

        def claim_realtime(self, _worker_id):
            if not self.realtime_asr_pending:
                return None
            self.realtime_asr_pending = False
            return {"operation_id": "realtime-asr", "lease_id": "asr-lease"}

        def claim_realtime_top_tier(self, worker_id):
            for kind in arrival_order:
                operation = (
                    self.claim_realtime(worker_id)
                    if kind == "realtime_asr"
                    else self.claim_realtime_tts(worker_id)
                )
                if operation is not None:
                    return {"kind": kind, "operation": operation}
            return None

        def claim_voice_generation(self, _worker_id):
            self.voice_claims += 1
            if self.voice_claims <= 2:
                return {
                    "generation_id": "longform",
                    "segment_index": self.voice_claims - 1,
                    "lease_id": f"segment-{self.voice_claims}",
                }
            return None

        def claim(self, _worker_id):
            if not self.media:
                return None
            kind = self.media.pop(0)
            return {"lease_id": kind, "kind": "transcribe"}

    client = Client()

    def process_voice(_client, _worker_id, lease, *, config=None):
        processed.append(f"longform_{lease['segment_index']}")
        if lease["segment_index"] == 0:
            client.realtime_asr_pending = True
            client.realtime_tts_pending = True

    def process_media(_client, _pipeline, _worker_id, lease):
        processed.append(str(lease["lease_id"]))
        if lease["lease_id"] == "automatic_subscription":
            stop.set()

    monkeypatch.setattr(
        worker_runtime, "_process_voice_generation_lease", process_voice
    )
    monkeypatch.setattr(
        worker_runtime,
        "_process_realtime_tts_operation",
        lambda *_args: processed.append("realtime_tts"),
    )
    monkeypatch.setattr(
        worker_runtime,
        "process_realtime_operation",
        lambda *_args: processed.append("realtime_asr"),
    )
    monkeypatch.setattr(worker_runtime, "_process_worker_lease", process_media)

    worker_runtime.run_worker_loop(
        client=client,  # type: ignore[arg-type]
        pipeline=SimpleNamespace(
            cleanup_expired_transients=lambda: None,
            config=AppConfig(),
        ),  # type: ignore[arg-type]
        descriptor={
            "worker_id": "fake-worker",
            "capabilities": [
                worker_runtime.OFFLINE_TTS_CAPABILITY,
                worker_runtime.REALTIME_TTS_CAPABILITY,
            ],
        },
        stop=stop,
    )

    assert processed == [
        "longform_0",
        *expected_realtime,
        "longform_1",
        "manual_media",
        "automatic_subscription",
    ]


@pytest.mark.parametrize(
    ("asr_created_at", "tts_created_at", "expected"),
    [
        ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00", "realtime_asr"),
        ("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:00+00:00", "realtime_tts"),
    ],
)
def test_realtime_claim_order_uses_durable_enqueue_time(
    asr_created_at: str,
    tts_created_at: str,
    expected: str,
) -> None:
    connection = sqlite3.connect(":memory:")
    connection.executescript(
        """
        CREATE TABLE realtime_sessions(session_id TEXT, status TEXT);
        CREATE TABLE realtime_operations(
            operation_id TEXT, session_id TEXT, worker_id TEXT,
            status TEXT, created_at TEXT, lease_expires_at TEXT
        );
        CREATE TABLE realtime_tts_generations(
            generation_id TEXT, worker_id TEXT, status TEXT, created_at TEXT
        );
        INSERT INTO realtime_sessions VALUES ('session', 'finalizing');
        """
    )
    connection.execute(
        "INSERT INTO realtime_operations VALUES ('asr', 'session', 'worker', 'pending', ?, NULL)",
        (asr_created_at,),
    )
    connection.execute(
        "INSERT INTO realtime_tts_generations VALUES ('tts', 'worker', 'reserved', ?)",
        (tts_created_at,),
    )

    assert worker_runtime.realtime_claim_order(connection, "worker")[0] == expected
    connection.close()


def test_local_realtime_poll_closes_database_connections_without_gc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = worker_runtime.LocalWorkerClient(worker_runtime.MediaStore(tmp_path))
    connections: list[sqlite3.Connection] = []
    connect = worker_runtime.connect_sqlite
    test_thread = get_ident()

    def tracked_connect(database, *args, **kwargs) -> sqlite3.Connection:
        connection = connect(database, *args, **kwargs)
        if get_ident() == test_thread and Path(database) == client.store.database_path:
            connections.append(connection)
        return connection

    monkeypatch.setattr(worker_runtime, "connect_sqlite", tracked_connect)
    gc.collect()
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        for _ in range(20):
            assert client.claim_realtime_top_tier("worker") is None
        assert len(connections) == 20
        for connection in connections:
            with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                connection.execute("SELECT 1")
    finally:
        for connection in connections:
            connection.close()
        if gc_was_enabled:
            gc.enable()
        gc.collect()


def test_long_running_lease_heartbeat_retries_expired_relay_cleanup(
    tmp_path: Path,
    monkeypatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay"

    class Hub(worker_runtime.HubWorkerClient):
        def heartbeat(self, *_args):
            return None

        def complete(self, *_args, **_kwargs):
            return None

        def fail(self, *_args):
            raise AssertionError("processing should succeed")

    client = Hub("https://hub.test", relay_temp_root=root, clock=lambda: now)
    directory = root / "sovoice-relay-expired"
    directory.mkdir()
    (directory / "audio.wav").write_bytes(b"audio")
    (root / "relay-recovery.json").write_text(
        json.dumps(
            {
                "records": {
                    "expired-session": {
                        "session_id": "expired-session",
                        "path": directory.name,
                        "filename": "audio.wav",
                        "status": "cleanup_failed",
                        "recovery_expires_at": (
                            now - timedelta(seconds=1)
                        ).isoformat(),
                    }
                }
            }
        )
    )
    original_rmtree = worker_runtime.shutil.rmtree
    cleanup_finished = Event()
    attempts = 0

    def fail_once(path: Path) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("busy")
        original_rmtree(path)
        cleanup_finished.set()

    def blocking_process(*_args):
        assert cleanup_finished.wait(1)
        return _asr_result()

    monkeypatch.setattr(worker_runtime.shutil, "rmtree", fail_once)
    monkeypatch.setattr(worker_runtime, "process_pipeline_lease", blocking_process)
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.005)

    worker_runtime._process_worker_lease(
        client,
        _relay_pipeline(),
        "worker-a",
        {"lease_id": "lease-a", "input": {"url": "https://example.test/media"}},
    )

    assert attempts == 2
    assert json.loads((root / "relay-recovery.json").read_text())["records"] == {}
    audit = (root / "cleanup-audit.jsonl").read_text()
    assert '"event": "cleanup_failed"' in audit
    assert '"event": "cleanup_completed"' in audit


@pytest.mark.parametrize("janitor_error", [RuntimeError, OSError])
def test_offline_janitor_error_does_not_stop_heartbeats_or_completion(
    tmp_path: Path,
    monkeypatch,
    janitor_error: type[Exception],
) -> None:
    heartbeat_count = 0
    continued_heartbeats = Event()

    class Hub(worker_runtime.HubWorkerClient):
        completed = False

        def run_relay_janitor(self):
            raise janitor_error("janitor failed")

        def heartbeat(self, *_args):
            nonlocal heartbeat_count
            heartbeat_count += 1
            if heartbeat_count >= 3:
                continued_heartbeats.set()

        def complete(self, *_args, **_kwargs):
            self.completed = True

        def fail(self, *_args, **_kwargs):
            raise AssertionError("offline task must not fail")

    def blocking_process(*_args):
        assert continued_heartbeats.wait(1)
        return _asr_result()

    def broken_diagnostic(*_args, **_kwargs):
        raise OSError("diagnostic stream unavailable")

    client = Hub("https://hub.test", relay_temp_root=tmp_path / "relay")
    monkeypatch.setattr(worker_runtime, "process_pipeline_lease", blocking_process)
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.005)
    monkeypatch.setattr("builtins.print", broken_diagnostic)

    worker_runtime._process_worker_lease(
        client,
        _relay_pipeline(),
        "worker-a",
        {"lease_id": "lease-a", "input": {"url": "https://example.test/media"}},
    )

    assert client.completed is True
    assert heartbeat_count >= 3


def test_relay_index_mutations_preserve_concurrent_sessions_and_same_session_minimum(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay"
    client = worker_runtime.HubWorkerClient(
        "https://hub.test", relay_temp_root=root, clock=lambda: now
    )
    records: dict[str, dict] = {}
    paths: dict[str, Path] = {}
    for session_id in ("session-a", "session-b"):
        directory = root / f"sovoice-relay-{session_id}"
        directory.mkdir()
        path = directory / "audio.wav"
        path.write_bytes(b"audio")
        paths[session_id] = path
        records[session_id] = {
            "session_id": session_id,
            "lease_id": "lease-a",
            "path": directory.name,
            "filename": path.name,
            "status": "downloaded",
            "recovery_expires_at": (now + timedelta(seconds=60)).isoformat(),
        }
    client._write_relay_records(records)
    start = Barrier(3)

    def retain(session_id: str) -> None:
        start.wait()
        client.retain_relay_temp(
            session_id,
            "lease-b",
            paths[session_id],
            reason="processing_failed",
        )

    threads = [Thread(target=retain, args=(session_id,)) for session_id in records]
    for thread in threads:
        thread.start()
    start.wait()
    for thread in threads:
        thread.join(timeout=1)
        assert not thread.is_alive()
    persisted = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert set(persisted) == {"session-a", "session-b"}
    assert {record["status"] for record in persisted.values()} == {"recovery_pending"}

    same_start = Barrier(3)
    earlier = (now + timedelta(seconds=10)).isoformat()
    later = (now + timedelta(seconds=20)).isoformat()

    def tighten(deadline: str) -> None:
        same_start.wait()
        client.reconcile_relay_recovery_deadline(
            "session-a", paths["session-a"], deadline
        )

    same_threads = [Thread(target=tighten, args=(deadline,)) for deadline in (later, earlier)]
    for thread in same_threads:
        thread.start()
    same_start.wait()
    for thread in same_threads:
        thread.join(timeout=1)
        assert not thread.is_alive()
    persisted = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert persisted["session-a"]["recovery_expires_at"] == earlier


def test_relay_download_creation_is_atomic_against_janitor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    body = b"valid audio"
    root = tmp_path / "relay"
    read_started = Event()
    release_read = Event()
    janitor_finished = Event()
    heartbeat_sent = Event()

    class Response:
        headers = {
            "Content-Length": str(len(body)),
            "X-SoVoice-SHA256": sha256(body).hexdigest(),
        }

        def __enter__(self):
            self.sent = False
            return self

        def __exit__(self, *_args):
            return None

        def read(self, _size: int) -> bytes:
            if self.sent:
                return b""
            read_started.set()
            assert release_read.wait(1)
            self.sent = True
            return body

    monkeypatch.setattr(worker_runtime, "urlopen", lambda *_a, **_kw: Response())
    class Hub(worker_runtime.HubWorkerClient):
        def heartbeat(self, *_args):
            heartbeat_sent.set()

    client = Hub("https://hub.test", relay_temp_root=root)
    heartbeat_stop = Event()
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.005)
    heartbeat = Thread(
        target=worker_runtime._heartbeat_lease,
        args=(client, "worker-a", "lease-a", heartbeat_stop),
    )
    result: list[Path] = []
    download = Thread(
        target=lambda: result.append(
            client.download_relay(
                "worker-a",
                "lease-a",
                "grant-a",
                "audio.wav",
                len(body),
                sha256(body).hexdigest(),
                session_id="session-a",
            )
        )
    )
    download.start()
    assert read_started.wait(1)
    heartbeat.start()
    with pytest.raises(RuntimeError, match="already active"):
        client.download_relay(
            "worker-a",
            "lease-b",
            "grant-b",
            "audio.wav",
            len(body),
            sha256(body).hexdigest(),
            session_id="session-a",
        )

    def run_janitor() -> None:
        client.run_relay_janitor()
        janitor_finished.set()

    janitor = Thread(target=run_janitor)
    janitor.start()
    assert janitor_finished.wait(0.2)
    assert heartbeat_sent.wait(0.2)
    active = json.loads((root / "relay-recovery.json").read_text())["records"][
        "session-a"
    ]
    assert active["status"] == "in_use"
    assert active["phase"] == "downloading"
    assert (root / active["path"]).is_dir()
    release_read.set()
    download.join(timeout=1)
    janitor.join(timeout=1)
    heartbeat_stop.set()
    heartbeat.join(timeout=1)

    assert result[0].read_bytes() == body
    record = json.loads((root / "relay-recovery.json").read_text())["records"][
        "session-a"
    ]
    assert record["status"] == "in_use"
    assert record["phase"] == "downloaded"


def test_janitor_skips_active_relay_past_deadline_and_restart_recovers_it(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay"
    client = worker_runtime.HubWorkerClient(
        "https://hub.test", relay_temp_root=root, clock=lambda: now
    )
    directory = root / "sovoice-relay-active"
    directory.mkdir()
    path = directory / "audio.wav"
    path.write_bytes(b"audio")
    recoverable_directory = root / "sovoice-relay-recoverable"
    recoverable_directory.mkdir()
    recoverable_path = recoverable_directory / "audio.wav"
    recoverable_path.write_bytes(b"audio")
    client._write_relay_records(
        {
            "session-a": {
                "session_id": "session-a",
                "path": directory.name,
                "filename": path.name,
                "status": "in_use",
                "recovery_expires_at": (now - timedelta(seconds=1)).isoformat(),
            },
            "session-b": {
                "session_id": "session-b",
                "path": recoverable_directory.name,
                "filename": recoverable_path.name,
                "status": "in_use",
                "recovery_expires_at": (now + timedelta(seconds=30)).isoformat(),
            },
        }
    )
    client._active_relay_sessions.update({"session-a", "session-b"})

    client.run_relay_janitor()
    assert path.is_file()
    assert json.loads((root / "relay-recovery.json").read_text())["records"][
        "session-a"
    ]["status"] == "in_use"

    worker_runtime.HubWorkerClient(
        "https://hub.test", relay_temp_root=root, clock=lambda: now
    )
    assert not directory.exists()
    records = json.loads((root / "relay-recovery.json").read_text())["records"]
    assert records["session-b"]["status"] == "recovery_pending"
    assert recoverable_path.is_file()
    assert '"event": "in_use_recovered"' in (
        root / "cleanup-audit.jsonl"
    ).read_text()


def test_realtime_operation_runs_on_worker_and_submits_authoritative_srt(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"\0\0" * 16_000)

    class FakeHub:
        completed: dict[str, object] | None = None

        def fetch_realtime_audio(self, _worker_id, _operation, destination):
            destination.write_bytes(source.read_bytes())

        def complete_realtime(self, _worker_id, _operation, result):
            self.completed = result

        def fail_realtime(self, _worker_id, _operation, message):
            raise AssertionError(message)

        def heartbeat_realtime(self, _worker_id, _lease_id):
            return None

    config = AppConfig()
    config.asr.backend = "fake"
    hub = FakeHub()
    worker_runtime.process_realtime_operation(
        hub,  # type: ignore[arg-type]
        config,
        "remote-worker",
        {"operation_id": "final-op", "lease_id": "lease", "kind": "final"},
    )

    assert hub.completed is not None
    assert "Fake transcript" in str(hub.completed["main_transcript"])
    assert "-->" in str(hub.completed["srt"])
    assert hub.completed["provenance"] == {
        "backend": "fake",
        "model_revision": "fake-test",
        "aligner_revision": "fake-align",
    }


def test_long_realtime_operation_retries_expired_relay_cleanup(
    tmp_path: Path,
    monkeypatch,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    root = tmp_path / "relay"
    cleanup_finished = Event()

    class Hub(worker_runtime.HubWorkerClient):
        completed = False

        def fetch_realtime_audio(self, _worker_id, _operation, destination):
            destination.write_bytes(b"audio")

        def heartbeat_realtime(self, _worker_id, _lease_id):
            return None

        def complete_realtime(self, _worker_id, _operation, _result):
            self.completed = True

        def fail_realtime(self, _worker_id, _operation, message):
            raise AssertionError(message)

    class BlockingBackend:
        name = "blocking"

        def transcribe(self, _audio, language=None):
            assert cleanup_finished.wait(1)
            return [Segment(0, 1, "done")]

    client = Hub("https://hub.test", relay_temp_root=root, clock=lambda: now)
    directory = root / "sovoice-relay-expired"
    directory.mkdir()
    (directory / "audio.wav").write_bytes(b"audio")
    client._write_relay_records(
        {
            "relay-session": {
                "session_id": "relay-session",
                "path": directory.name,
                "filename": "audio.wav",
                "status": "cleanup_failed",
                "recovery_expires_at": (now - timedelta(seconds=1)).isoformat(),
            }
        }
    )
    original_rmtree = worker_runtime.shutil.rmtree
    attempts = 0

    def fail_realtime_relay_once(path: Path, *args, **kwargs) -> None:
        nonlocal attempts
        if Path(path) == directory:
            attempts += 1
            if attempts == 1:
                raise OSError("busy")
            original_rmtree(path, *args, **kwargs)
            cleanup_finished.set()
            return
        original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(
        worker_runtime.shutil, "rmtree", fail_realtime_relay_once
    )
    monkeypatch.setattr(worker_runtime, "build_backend", lambda _config: BlockingBackend())
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.005)

    worker_runtime.process_realtime_operation(
        client,
        AppConfig(),
        "worker",
        {"operation_id": "op", "lease_id": "lease", "kind": "partial"},
    )

    assert client.completed is True
    assert attempts == 2
    assert json.loads((root / "relay-recovery.json").read_text())["records"] == {}
    audit = (root / "cleanup-audit.jsonl").read_text()
    assert '"event": "cleanup_failed"' in audit
    assert '"event": "cleanup_completed"' in audit


@pytest.mark.parametrize("janitor_error", [RuntimeError, OSError])
def test_realtime_janitor_error_does_not_stop_lease_heartbeats(
    tmp_path: Path,
    monkeypatch,
    janitor_error: type[Exception],
) -> None:
    heartbeat_count = 0
    two_heartbeats = Event()

    class Hub(worker_runtime.HubWorkerClient):
        completed = False

        def fetch_realtime_audio(self, _worker_id, _operation, destination):
            destination.write_bytes(b"audio")

        def run_relay_janitor(self):
            raise janitor_error("broken recovery index")

        def heartbeat_realtime(self, _worker_id, _lease_id):
            nonlocal heartbeat_count
            heartbeat_count += 1
            if heartbeat_count >= 2:
                two_heartbeats.set()

        def complete_realtime(self, _worker_id, _operation, _result):
            self.completed = True

        def fail_realtime(self, _worker_id, _operation, message):
            raise AssertionError(message)

    class BlockingBackend:
        name = "blocking"

        def transcribe(self, _audio, language=None):
            assert two_heartbeats.wait(1)
            return [Segment(0, 1, "done")]

    client = Hub("https://hub.test", relay_temp_root=tmp_path / "relay")
    monkeypatch.setattr(worker_runtime, "build_backend", lambda _config: BlockingBackend())
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.005)

    worker_runtime.process_realtime_operation(
        client,
        AppConfig(),
        "worker",
        {"operation_id": "op", "lease_id": "lease", "kind": "partial"},
    )

    assert client.completed is True
    assert heartbeat_count >= 2


def test_realtime_final_explicitly_runs_backend_alignment(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16_000)
        audio.writeframes(b"\0\0" * 16_000)

    calls: list[str] = []

    class Backend:
        name = "contract"
        model_revision = "asr-r1"
        aligner_revision = "align-r2"

        def transcribe(self, _audio, language=None):
            calls.append("transcribe")
            return [Segment(0, 1, "hello")]

        def align_text(self, _audio, text, language=None):
            calls.append(f"align:{text}")
            return [Segment(1, 1, text)]

    class FakeHub:
        completed = None

        def fetch_realtime_audio(self, _worker_id, _operation, destination):
            destination.write_bytes(source.read_bytes())

        def complete_realtime(self, _worker_id, _operation, result):
            self.completed = result

        def fail_realtime(self, _worker_id, _operation, message):
            raise AssertionError(message)

        def heartbeat_realtime(self, _worker_id, _lease_id):
            return None

    monkeypatch.setattr(worker_runtime, "build_backend", lambda _config: Backend())
    hub = FakeHub()
    worker_runtime.process_realtime_operation(
        hub,  # type: ignore[arg-type]
        AppConfig(),
        "worker",
        {"operation_id": "op", "lease_id": "lease", "kind": "final"},
    )

    assert calls == ["transcribe", "align:hello"]
    assert hub.completed["provenance"] == {
        "backend": "contract",
        "model_revision": "asr-r1",
        "aligner_revision": "align-r2",
    }
    assert "00:00:01,000 --> 00:00:01,200" in hub.completed["srt"]


def test_realtime_backend_build_failure_uses_existing_failure_path(monkeypatch, capsys) -> None:
    failures: list[str] = []

    class Hub:
        def fail_realtime(self, _worker_id, _operation, message):
            failures.append(message)

        def heartbeat_realtime(self, _worker_id, _lease_id):
            return None

    def fail_to_build(_config):
        raise RuntimeError("backend unavailable")

    monkeypatch.setattr(worker_runtime, "build_backend", fail_to_build)
    worker_runtime.process_realtime_operation(
        Hub(),  # type: ignore[arg-type]
        AppConfig(),
        "worker",
        {"operation_id": "op", "lease_id": "lease", "kind": "partial"},
    )

    assert failures == ["backend unavailable"]
    assert "realtime operation failed kind=partial" in capsys.readouterr().err


def test_realtime_partial_pins_mlx_until_final_unpins(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source.wav"
    source.write_bytes(b"audio")
    events: list[str] = []

    class Backend:
        name = "mlx_audio"
        model_name = "asr-r1"
        forced_aligner_name = "align-r1"

        def _pin_realtime_session(self, session_id, seconds):
            events.append(f"pin:{session_id}:{seconds}")

        def _unpin_realtime_session(self, session_id):
            events.append(f"unpin:{session_id}")

        def transcribe(self, _audio, language=None):
            return [Segment(0, 1, "hello")]

        def align_text(self, _audio, text, language=None):
            return [Segment(0, 1, text)]

    class Hub:
        def fetch_realtime_audio(self, _worker_id, _operation, destination):
            destination.write_bytes(source.read_bytes())

        def complete_realtime(self, _worker_id, _operation, _result):
            return None

        def fail_realtime(self, _worker_id, _operation, message):
            raise AssertionError(message)

        def heartbeat_realtime(self, _worker_id, _lease_id):
            return None

    monkeypatch.setattr(worker_runtime, "build_backend", lambda _config: Backend())
    hub = Hub()
    worker_runtime.process_realtime_operation(
        hub,  # type: ignore[arg-type]
        AppConfig(),
        "worker",
        {
            "operation_id": "partial-op",
            "lease_id": "lease",
            "session_id": "session-a",
            "kind": "partial",
        },
    )
    worker_runtime.process_realtime_operation(
        hub,  # type: ignore[arg-type]
        AppConfig(),
        "worker",
        {
            "operation_id": "final-op",
            "lease_id": "lease",
            "session_id": "session-a",
            "kind": "final",
        },
    )

    assert events == ["pin:session-a:120", "unpin:session-a"]

    class FailingHub(Hub):
        def fetch_realtime_audio(self, _worker_id, _operation, _destination):
            raise RuntimeError("download failed")

        def fail_realtime(self, _worker_id, _operation, message):
            assert message == "download failed"

    worker_runtime.process_realtime_operation(
        FailingHub(),  # type: ignore[arg-type]
        AppConfig(),
        "worker",
        {
            "operation_id": "failed-partial",
            "lease_id": "lease",
            "session_id": "session-b",
            "kind": "partial",
        },
    )
    assert events[-2:] == ["pin:session-b:120", "unpin:session-b"]


def test_worker_descriptor_does_not_advertise_realtime_without_backend_alignment(
    monkeypatch,
) -> None:
    class TranscribeOnlyBackend:
        name = "transcribe-only"
        model_revision = "r1"

        def transcribe(self, _audio, language=None):
            return []

    monkeypatch.setattr(
        worker_runtime, "build_backend", lambda _config: TranscribeOnlyBackend()
    )
    monkeypatch.setattr(worker_runtime.sys, "platform", "darwin")
    monkeypatch.setattr(worker_runtime.platform, "machine", lambda: "arm64")
    descriptor = worker_runtime.build_worker_descriptor(
        AppConfig(), worker_id="worker", mode="remote"
    )

    assert "transcribe" in descriptor["capabilities"]
    assert "align" not in descriptor["capabilities"]
    assert "realtime_asr" not in descriptor["capabilities"]
    assert "voice_profile_extraction" not in descriptor["capabilities"]
    assert descriptor["model_revisions"]["transcribe"] == "r1"
    assert descriptor["slots"]["realtime_asr"] == 0
    assert descriptor["model_revisions"][worker_runtime.VOICE_DESIGN_CAPABILITY] == (
        f"{worker_runtime.QWEN_VOICE_DESIGN_MODEL}@"
        f"{worker_runtime.QWEN_VOICE_DESIGN_REVISION}"
    )
    assert descriptor["slots"][worker_runtime.VOICE_DESIGN_CAPABILITY] == 1


def test_mlx_worker_descriptor_does_not_start_subprocess(monkeypatch) -> None:
    monkeypatch.setattr(mlx_audio_backend, "_SHARED_CLIENT", None)

    descriptor = worker_runtime.build_worker_descriptor(
        AppConfig(),
        worker_id="worker",
        mode="remote",
    )

    assert descriptor["model_revisions"]["transcribe"].endswith(
        "Qwen3-ASR-1.7B-4bit"
    )
    assert "realtime_asr" in descriptor["capabilities"]
    assert mlx_audio_backend._SHARED_CLIENT is None


def test_real_worker_advertises_offline_cosyvoice_only_after_gate_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Backend:
        name = "mlx_audio"
        model_revision = "asr-r1"

        def transcribe(self, _audio, language=None):
            return []

    monkeypatch.setattr(worker_runtime, "build_backend", lambda _config: Backend())
    monkeypatch.setattr(
        worker_runtime,
        "offline_gate_passed",
        lambda _path, _worker_id: True,
        raising=False,
    )

    descriptor = worker_runtime.build_worker_descriptor(
        AppConfig(), worker_id="m2-max-worker", mode="remote"
    )

    assert worker_runtime.VOICE_PROFILE_CAPABILITY in descriptor["capabilities"]
    assert worker_runtime.OFFLINE_TTS_CAPABILITY in descriptor["capabilities"]
    assert descriptor["model_revisions"][worker_runtime.OFFLINE_TTS_CAPABILITY] == (
        "mlx-community/Fun-CosyVoice3-0.5B-2512-fp16@"
        "18ccb7fbd7246e8cd3420d02f5dd28595cc0fcd9+"
        "4c9ec6a8489e790b5ba8964ab1f1d63150476f9f+mlx-audio-plus==0.1.8"
    )
    assert descriptor["slots"][worker_runtime.VOICE_PROFILE_CAPABILITY] == 1
    assert descriptor["slots"][worker_runtime.OFFLINE_TTS_CAPABILITY] == 1


def test_real_worker_prepares_voice_profile_with_cosyvoice_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        cosyvoice3_offline,
        "_cosyvoice3_speaker_embedding",
        lambda _audio: b"\x00" * (192 * 4),
    )
    source = tmp_path / "source.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24_000)
        audio.writeframes(b"\x10\x27\xf0\xd8" * 36_000)
    completed: list[dict[str, object]] = []

    class Client:
        def heartbeat_voice_profile(self, _worker_id, _lease_id):
            return None

        def complete_voice_profile(self, _worker_id, _lease_id, result):
            completed.append(result)

        def fail_voice_profile(self, *_args, **_kwargs):
            raise AssertionError("real voice profile preparation should succeed")

    lease = {
        "lease_id": "lease-1",
        "backend_revision": worker_runtime.COSYVOICE3_OFFLINE_REVISION,
        "input": {
            "speaker": {"count": 1, "target_id": "speaker-1", "confirmed": True},
            "source": {
                "type": "worker_local",
                "worker_id": "worker",
                "path": str(source),
                "filename": source.name,
                "sha256": sha256(source.read_bytes()).hexdigest(),
                "size": source.stat().st_size,
                "reference_text": "Reference transcript.",
            },
        },
    }

    worker_runtime._process_voice_profile_lease(
        Client(), "worker", lease  # type: ignore[arg-type]
    )

    assert completed[0]["backend"] == COSYVOICE3_PROFILE_BACKEND
    assert completed[0]["backend_revision"] == worker_runtime.COSYVOICE3_OFFLINE_REVISION


def test_hub_special_heartbeats_preserve_all_registered_slots(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    class Hub(worker_runtime.HubWorkerClient):
        def _post(self, path, payload, **_kwargs):
            calls.append((path, payload))
            return {}

    client = Hub("https://hub.test", relay_temp_root=tmp_path)
    descriptor = {
        "worker_id": "combined-worker",
        "capabilities": [
            "transcribe",
            TEST_ANALYSIS_CAPABILITY,
            "realtime_asr",
            worker_runtime.VOICE_PROFILE_CAPABILITY,
            worker_runtime.OFFLINE_TTS_CAPABILITY,
            worker_runtime.VOICE_DESIGN_CAPABILITY,
        ],
        "slots": {
            "transcribe": 1,
            TEST_ANALYSIS_CAPABILITY: 1,
            "realtime_asr": 1,
            worker_runtime.VOICE_PROFILE_CAPABILITY: 1,
            worker_runtime.OFFLINE_TTS_CAPABILITY: 1,
            worker_runtime.VOICE_DESIGN_CAPABILITY: 1,
        },
    }
    client.register(descriptor)
    client.heartbeat_realtime("combined-worker", "realtime-lease")
    client.heartbeat_voice_profile("combined-worker", "voice-lease")
    client.heartbeat_voice_design_validation(
        "combined-worker", "validation-lease", TEST_ANALYSIS_CAPABILITY
    )
    client.heartbeat_voice_design_candidate("combined-worker", "candidate-lease")

    assert calls[1][1]["slots"] == {"realtime_asr": 0}
    assert calls[2][1]["slots"] == {
        worker_runtime.VOICE_PROFILE_CAPABILITY: 0
    }
    assert calls[3][1] == {
        "lease_ids": [],
        "voice_design_validation_lease_ids": ["validation-lease"],
        "slots": {TEST_ANALYSIS_CAPABILITY: 0},
    }
    assert calls[4][1] == {
        "lease_ids": [],
        "voice_design_lease_ids": ["candidate-lease"],
        "slots": {worker_runtime.VOICE_DESIGN_CAPABILITY: 0},
    }


def test_recovered_heartbeat_uses_one_three_namespace_contract(
    tmp_path: Path,
) -> None:
    payloads: list[dict[str, object]] = []

    class Hub(worker_runtime.HubWorkerClient):
        def _post(self, _path, payload, **_kwargs):
            payloads.append(payload)
            return {}

    client = Hub("https://hub.test", relay_temp_root=tmp_path)
    client.heartbeat_recovered(
        "combined-worker",
        _recovered_lease_groups(
            media=["media-lease"],
            voice_profile=["profile-lease"],
            voice_generation=["generation-lease"],
            voice_design_validation=["validation-lease"],
            voice_design_candidate=["candidate-lease"],
        ),
    )

    assert payloads == [
        {
            "lease_ids": ["media-lease"],
            "voice_profile_lease_ids": ["profile-lease"],
            "voice_generation_lease_ids": ["generation-lease"],
            "voice_design_validation_lease_ids": ["validation-lease"],
            "voice_design_lease_ids": ["candidate-lease"],
        }
    ]


def test_hub_voice_failure_payload_stays_within_small_body_cap(tmp_path: Path) -> None:
    payloads: list[dict[str, object]] = []

    class Hub(worker_runtime.HubWorkerClient):
        def _post(self, _path, payload, **_kwargs):
            payloads.append(payload)
            return {"profile": {"status": "failed"}}

    client = Hub("https://hub.test", relay_temp_root=tmp_path)
    client.fail_voice_profile("worker", "lease", "错误" * 100_000, retryable=False)

    encoded = json.dumps(payloads[0], ensure_ascii=True).encode("utf-8")
    assert len(encoded) < worker_runtime.MAX_WORKER_FAILURE_BODY_BYTES
    assert str(payloads[0]["message"]).endswith("...[truncated]")


def test_reconnect_processes_all_restored_lease_groups_before_new_claims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stop = Event()
    processed: list[str] = []

    class Client:
        def register(self, _descriptor):
            return {
                "leases": [{"lease_id": "media", "kind": "transcribe"}],
                "voice_profile_leases": [{"lease_id": "voice"}],
                "voice_generation_leases": [{"lease_id": "generation"}],
                "voice_design_validation_leases": [
                    {"lease_id": "validation"}
                ],
                "voice_design_leases": [{"lease_id": "candidate"}],
            }

        def heartbeat(self, *_args):
            return None

        def heartbeat_recovered(self, *_args):
            return None

        def run_relay_janitor(self):
            return None

        def claim_realtime(self, _worker_id):
            raise AssertionError("new realtime claim ran before restored leases")

        def claim_voice_profile(self, _worker_id):
            raise AssertionError("new voice claim ran before restored leases")

        def claim_voice_generation(self, _worker_id):
            raise AssertionError("new generation claim ran before restored leases")

        def claim_voice_design_validation(self, _worker_id):
            raise AssertionError("new validation claim ran before restored leases")

        def claim_voice_design_candidate(self, _worker_id):
            raise AssertionError("new candidate claim ran before restored leases")

    def process_media(_client, _pipeline, _worker_id, lease):
        processed.append(str(lease["lease_id"]))

    def process_voice(_client, _worker_id, lease, *, config=None):
        processed.append(str(lease["lease_id"]))

    def process_generation(_client, _worker_id, lease):
        processed.append(str(lease["lease_id"]))

    def process_validation(_client, _worker_id, lease, *, config, base_dir=None):
        assert isinstance(config, AppConfig)
        assert base_dir == Path.cwd()
        processed.append(str(lease["lease_id"]))

    def process_candidate(_client, _worker_id, lease):
        processed.append(str(lease["lease_id"]))
        stop.set()

    monkeypatch.setattr(worker_runtime, "_process_worker_lease", process_media)
    monkeypatch.setattr(worker_runtime, "_process_voice_profile_lease", process_voice)
    monkeypatch.setattr(
        worker_runtime,
        "_process_voice_generation_lease",
        process_generation,
    )
    monkeypatch.setattr(
        worker_runtime,
        "_process_voice_design_validation_lease",
        process_validation,
    )
    monkeypatch.setattr(
        worker_runtime,
        "_process_voice_design_candidate_lease",
        process_candidate,
    )
    pipeline = SimpleNamespace(
        cleanup_expired_transients=lambda: None,
        config=AppConfig(),
        base_dir=Path.cwd(),
    )
    worker_runtime.run_worker_loop(
        client=Client(),  # type: ignore[arg-type]
        pipeline=pipeline,  # type: ignore[arg-type]
        descriptor={
            "worker_id": "combined-worker",
            "capabilities": [
                worker_runtime.VOICE_PROFILE_CAPABILITY,
                worker_runtime.OFFLINE_TTS_CAPABILITY,
                TEST_ANALYSIS_CAPABILITY,
                worker_runtime.VOICE_DESIGN_CAPABILITY,
            ],
        },
        stop=stop,
    )

    assert processed == [
        "media",
        "voice",
        "generation",
        "validation",
        "candidate",
    ]


def test_recovered_keepalive_resnapshots_waiting_leases_after_transient(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(worker_runtime, "WORKER_POLL_INTERVAL_SECONDS", 0.01)
    first_attempt = Event()
    calls: list[tuple[list[str], list[str], list[str]]] = []

    class Client:
        def heartbeat_recovered(self, _worker_id, groups):
            calls.append(_recovered_lease_call(groups))
            if len(calls) == 3:
                first_attempt.set()
                raise worker_runtime.TransientWorkerRequestError("retry")

    keepalive = worker_runtime._RecoveredLeaseKeepalive(  # noqa: SLF001
        Client(),  # type: ignore[arg-type]
        "worker",
        _recovered_lease_groups(
            media=["media-waiting"],
            voice_profile=["voice-waiting"],
        ),
    )
    assert first_attempt.wait(1)
    keepalive.take(worker_runtime.RecoveredLeaseNamespace.MEDIA, "media-waiting")
    for _ in range(100):
        if ([], ["voice-waiting"], []) in calls:
            break
        Event().wait(0.01)
    keepalive.stop()

    assert calls[:2] == [
        (["media-waiting"], [], []),
        ([], ["voice-waiting"], []),
    ]
    assert calls[-1] == ([], ["voice-waiting"], [])


@pytest.mark.parametrize("relay_voice_first", [False, True])
def test_run_loop_keepalive_renews_only_waiting_recovered_lease(
    monkeypatch: pytest.MonkeyPatch,
    relay_voice_first: bool,
) -> None:
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    stop = Event()
    renewed = Event()
    processed: list[str] = []
    renewals: list[tuple[list[str], list[str], list[str]]] = []
    renewal_counts = {"media": 0, "voice": 0}
    voice_source = (
        {
            "relay_recovery_expires_at": (
                datetime.now(UTC) + timedelta(minutes=5)
            ).isoformat()
        }
        if relay_voice_first
        else {}
    )

    class Client:
        def register(self, _descriptor):
            return {
                "leases": [{"lease_id": "media", "kind": "transcribe"}],
                "voice_profile_leases": [
                    {"lease_id": "voice", "input": {"source": voice_source}}
                ],
            }

        def heartbeat(self, *_args):
            return None

        def heartbeat_recovered(self, _worker_id, groups):
            media = groups["media"]
            voice = groups["voice_profile"]
            renewals.append(_recovered_lease_call(groups))
            if media:
                renewal_counts["media"] += 1
            if voice:
                renewal_counts["voice"] += 1
            waiting_kind = "media" if relay_voice_first else "voice"
            if renewal_counts[waiting_kind] >= 3:
                renewed.set()

        def run_relay_janitor(self):
            return None

        def claim(self, _worker_id):
            raise AssertionError("new claim ran before recovered leases drained")

        def claim_voice_profile(self, _worker_id):
            raise AssertionError("new claim ran before recovered leases drained")

        def claim_realtime(self, _worker_id):
            raise AssertionError("new claim ran before recovered leases drained")

    def finish(kind: str) -> None:
        assert renewed.wait(1)
        processed.append(kind)
        if len(processed) == 2:
            stop.set()

    monkeypatch.setattr(
        worker_runtime,
        "_process_worker_lease",
        lambda *_args: finish("media"),
    )
    monkeypatch.setattr(
        worker_runtime,
        "_process_voice_profile_lease",
        lambda *_args, **_kwargs: finish("voice"),
    )
    worker_runtime.run_worker_loop(
        client=Client(),  # type: ignore[arg-type]
        pipeline=SimpleNamespace(
            cleanup_expired_transients=lambda: None,
            config=AppConfig(),
        ),  # type: ignore[arg-type]
        descriptor={
            "worker_id": "worker",
            "capabilities": [worker_runtime.VOICE_PROFILE_CAPABILITY],
        },
        stop=stop,
    )

    if relay_voice_first:
        assert processed == ["voice", "media"]
        assert renewal_counts["voice"] == 2
        assert renewal_counts["media"] >= 3
    else:
        assert processed == ["media", "voice"]
        assert renewal_counts["media"] == 2
        assert renewal_counts["voice"] >= 3
    assert renewals[:2] == [(["media"], [], []), ([], ["voice"], [])]


def test_recovered_keepalive_renews_synchronously_before_constructor_returns() -> None:
    calls: list[tuple[list[str], list[str], list[str]]] = []

    class Client:
        def heartbeat_recovered(self, _worker_id, groups):
            calls.append(_recovered_lease_call(groups))

    keepalive = worker_runtime._RecoveredLeaseKeepalive(  # noqa: SLF001
        Client(),  # type: ignore[arg-type]
        "worker",
        _recovered_lease_groups(
            media=["media"],
            voice_profile=["voice"],
            voice_generation=["generation"],
        ),
    )
    keepalive.stop()

    assert calls == [
        (["media"], [], []),
        ([], ["voice"], []),
        ([], [], ["generation"]),
    ]


@pytest.mark.parametrize(
    ("media", "voice_profile", "stale", "expected_valid_call"),
    [
        (
            ["a-stale"],
            ["voice-valid"],
            (worker_runtime.RecoveredLeaseNamespace.MEDIA, "a-stale"),
            ([], ["voice-valid"], []),
        ),
        (
            ["a-stale", "b-valid"],
            [],
            (worker_runtime.RecoveredLeaseNamespace.MEDIA, "a-stale"),
            (["b-valid"], [], []),
        ),
        (
            [],
            ["a-stale", "b-valid"],
            (worker_runtime.RecoveredLeaseNamespace.VOICE_PROFILE, "a-stale"),
            ([], ["b-valid"], []),
        ),
    ],
)
def test_constructor_isolates_stale_lease_and_renews_valid_peers(
    media: list[str],
    voice_profile: list[str],
    stale: tuple[worker_runtime.RecoveredLeaseNamespace, str],
    expected_valid_call: tuple[list[str], list[str], list[str]],
) -> None:
    calls: list[tuple[list[str], list[str], list[str]]] = []
    stale_call = (
        ([stale[1]], [], [])
        if stale[0] == worker_runtime.RecoveredLeaseNamespace.MEDIA
        else ([], [stale[1]], [])
    )

    class Client:
        def heartbeat_recovered(self, _worker_id, groups):
            call = _recovered_lease_call(groups)
            calls.append(call)
            if call == stale_call:
                raise RuntimeError("stale lease")

    keepalive = worker_runtime._RecoveredLeaseKeepalive(  # noqa: SLF001
        Client(),  # type: ignore[arg-type]
        "worker",
        _recovered_lease_groups(media=media, voice_profile=voice_profile),
    )
    assert expected_valid_call in calls
    assert stale in keepalive.failures
    with pytest.raises(RuntimeError, match="stale lease"):
        keepalive.take(stale[0], stale[1])
    keepalive.stop()


def test_constructor_with_only_stale_lease_defers_failure_until_take() -> None:
    class Client:
        def heartbeat_recovered(self, _worker_id, _groups):
            raise RuntimeError("stale lease")

    keepalive = worker_runtime._RecoveredLeaseKeepalive(  # noqa: SLF001
        Client(),  # type: ignore[arg-type]
        "worker",
        _recovered_lease_groups(media=["stale"]),
    )
    with pytest.raises(RuntimeError, match="stale lease"):
        keepalive.take(worker_runtime.RecoveredLeaseNamespace.MEDIA, "stale")
    keepalive.stop()


def test_terminal_waiting_lease_does_not_stop_valid_peer_renewal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(worker_runtime, "WORKER_POLL_INTERVAL_SECONDS", 0.01)
    stop = Event()
    valid_renewed = Event()
    registrations = 0
    renewal_counts = {"media": 0, "stale": 0, "valid": 0}

    class Client:
        def register(self, _descriptor):
            nonlocal registrations
            registrations += 1
            if registrations == 2:
                stop.set()
                return {"leases": [], "voice_profile_leases": []}
            return {
                "leases": [{"lease_id": "media", "kind": "transcribe"}],
                "voice_profile_leases": [
                    {"lease_id": "stale"},
                    {"lease_id": "valid"},
                ],
            }

        def heartbeat_recovered(self, _worker_id, groups):
            lease_id = str(
                (
                    groups["media"]
                    or groups["voice_profile"]
                    or groups["voice_generation"]
                )[0]
            )
            renewal_counts[lease_id] += 1
            if lease_id == "stale" and renewal_counts[lease_id] >= 3:
                raise RuntimeError("stale recovered voice lease")
            if lease_id == "valid" and renewal_counts[lease_id] >= 4:
                valid_renewed.set()

        def heartbeat(self, *_args):
            return None

        def run_relay_janitor(self):
            return None

        def claim(self, _worker_id):
            raise AssertionError("new claim ran after terminal keepalive failure")

        def claim_voice_profile(self, _worker_id):
            raise AssertionError("new claim ran after terminal keepalive failure")

        def claim_realtime(self, _worker_id):
            raise AssertionError("new claim ran after terminal keepalive failure")

    def process_media(*_args):
        assert valid_renewed.wait(1)

    monkeypatch.setattr(worker_runtime, "_process_worker_lease", process_media)
    monkeypatch.setattr(
        worker_runtime,
        "_process_voice_profile_lease",
        lambda *_args: pytest.fail("stale waiting lease must force reconnect"),
    )
    worker_runtime.run_worker_loop(
        client=Client(),  # type: ignore[arg-type]
        pipeline=SimpleNamespace(
            cleanup_expired_transients=lambda: None,
            config=AppConfig(),
        ),  # type: ignore[arg-type]
        descriptor={
            "worker_id": "worker",
            "capabilities": [worker_runtime.VOICE_PROFILE_CAPABILITY],
        },
        stop=stop,
    )

    assert registrations == 2
    assert renewal_counts["valid"] >= 4


def test_keepalive_stop_waits_for_blocked_heartbeat_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.01)
    entered = Event()
    release = Event()
    stopped = Event()
    calls = 0

    class Client:
        def heartbeat_recovered(self, _worker_id, _groups):
            nonlocal calls
            calls += 1
            if calls == 2:
                entered.set()
                assert release.wait(1)

    keepalive = worker_runtime._RecoveredLeaseKeepalive(  # noqa: SLF001
        Client(),  # type: ignore[arg-type]
        "worker",
        _recovered_lease_groups(media=["media"]),
    )
    assert entered.wait(1)
    stopper = Thread(target=lambda: (keepalive.stop(), stopped.set()))
    stopper.start()
    assert not stopped.wait(0.05)
    release.set()
    stopper.join(timeout=1)

    assert stopped.is_set()
    assert not keepalive.thread.is_alive()


def test_download_failure_is_not_reported_as_asr_failure(monkeypatch):
    from sovoice.download.base import DownloadError
    failures = []
    class Client:
        def heartbeat(self, *args):
            pass
        def fail(self, worker, lease, message, **kwargs):
            failures.append(kwargs)
    def fail(*args, **kwargs):
        raise DownloadError('HTTP Error 403: Forbidden')
    monkeypatch.setattr(worker_runtime, 'process_pipeline_lease', fail)
    worker_runtime._process_worker_lease(Client(), object(), 'worker', {'lease_id': 'lease', 'input': {}})
    assert failures == [{'error_code': 'download_failed', 'retryable': True}]
