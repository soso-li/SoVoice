from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import sovoice.cosyvoice3_realtime as cosyvoice3_realtime
import sovoice.cosyvoice3_runtime as cosyvoice3_runtime
import sovoice.worker_runtime as worker_runtime
from sovoice.config import AppConfig
from sovoice.cosyvoice3_realtime import (
    LOW_LEVEL_STREAM_METHOD,
    _pcm_chunks,
    evaluate_realtime_gate,
    realtime_gate_passed,
)
from sovoice.cosyvoice3_hardware_gate import (
    COSYVOICE3_DEPENDENCY_LOCK_SHA256,
    COSYVOICE3_FORK_COMMIT,
    COSYVOICE3_MODEL_REVISION,
    COSYVOICE3_MODEL_SHA256,
    COSYVOICE3_RUNTIME_VERSION,
)
from sovoice.voice_studio_catalog import SPEEDS


def _passing_report(worker_id: str = "worker") -> dict[str, object]:
    return {
        "schema_version": 1,
        "worker_id": worker_id,
        "hardware": {"chip": "Apple M2 Max", "memory_gib": 32},
        "runtime": {
            "fork_commit": COSYVOICE3_FORK_COMMIT,
            "model_revision": COSYVOICE3_MODEL_REVISION,
            "runtime_version": COSYVOICE3_RUNTIME_VERSION,
            "dependency_lock_verified": True,
            "dependency_lock_sha256": COSYVOICE3_DEPENDENCY_LOCK_SHA256,
        },
        "streaming": {
            "low_level_method": LOW_LEVEL_STREAM_METHOD,
            "playable_chunk_count": 3,
            "first_chunk_ms": [700.0, 750.0],
            "rtf": [0.5, 0.8, 0.9],
        },
        "speed_presets": {
            name: {
                "multiplier": definition[1],
                "streaming_verified": True,
                "first_chunk_ms": 700.0,
                "rtf_p95": 0.8,
            }
            for name, definition in SPEEDS.items()
        },
        "stability": {
            "duration_seconds": 1800,
            "crashes": 0,
            "slot_leaks": 0,
            "unbounded_memory_growth": False,
        },
        "npm_https": {
            "url": "https://voice.example.test",
            "proxy_buffering": False,
            "playable_chunk_count": 3,
            "disconnect_canceled": True,
        },
        "offline_checkpoint_load": {
            "checkpoint_yielded": True,
            "checkpoint_resumed": True,
            "first_chunk_ms": 780.0,
            "rtf_p95": 0.95,
            "stability_passed": True,
        },
        "concurrent_asr_tts": {
            "interim_transcript_latency_passed": True,
            "first_chunk_ms": 790.0,
            "rtf_p95": 0.98,
            "memory_passed": True,
            "duration_seconds": 1800,
            "crashes": 0,
            "slot_leaks": 0,
        },
        "fallbacks": {
            "qwen_base": False,
            "dots_tts": False,
            "whole_response": False,
            "offline_generation": False,
        },
    }


def _matching_identity(worker_id: str = "worker") -> dict[str, object]:
    return {
        "worker_id": worker_id,
        "chip": "Apple M2 Max",
        "memory_gib": 32,
        "fork_commit": COSYVOICE3_FORK_COMMIT,
        "runtime_version": COSYVOICE3_RUNTIME_VERSION,
        "model_revision": COSYVOICE3_MODEL_REVISION,
        "dependency_lock_sha256": COSYVOICE3_DEPENDENCY_LOCK_SHA256,
    }


def test_pcm_conversion_preserves_low_level_chunk_boundaries() -> None:
    calls: list[str] = []

    def low_level_chunks():
        calls.append("first")
        yield np.array([-1.0, 0.5], dtype=np.float32)
        calls.append("second")
        yield np.array([1.0], dtype=np.float32)

    chunks = _pcm_chunks(low_level_chunks())
    first = next(chunks)

    assert calls == ["first"]
    assert first == np.array([-32767, 16383], dtype="<i2").tobytes()
    assert list(chunks) == [np.array([32767], dtype="<i2").tobytes()]
    assert calls == ["first", "second"]


def test_realtime_gate_passes_only_with_every_real_scenario() -> None:
    verdict = evaluate_realtime_gate(_passing_report())

    assert verdict.passed is True
    assert verdict.failures == ()


def test_realtime_gate_speed_contract_matches_product_catalog() -> None:
    assert cosyvoice3_realtime.REQUIRED_SPEED_PRESETS == {
        name: definition[1] for name, definition in SPEEDS.items()
    }


def test_realtime_gate_fails_closed_for_missing_npm_and_bad_latency() -> None:
    report = deepcopy(_passing_report())
    report["npm_https"] = {}
    streaming = report["streaming"]
    assert isinstance(streaming, dict)
    streaming["first_chunk_ms"] = [801.0]

    verdict = evaluate_realtime_gate(report)

    assert verdict.passed is False
    assert "hot first playable chunk exceeds 800 ms" in verdict.failures
    assert "real NPM HTTPS evidence is missing" in verdict.failures


@pytest.mark.parametrize("preset", list(SPEEDS))
def test_realtime_gate_requires_every_speed_preset(preset: str) -> None:
    report = _passing_report()
    speeds = report["speed_presets"]
    assert isinstance(speeds, dict)
    del speeds[preset]

    verdict = evaluate_realtime_gate(report)

    assert f"{preset} speed preset evidence did not pass" in verdict.failures


def test_realtime_gate_rejects_mixed_invalid_metric_arrays() -> None:
    report = _passing_report()
    streaming = report["streaming"]
    assert isinstance(streaming, dict)
    streaming["first_chunk_ms"] = [700.0, "invalid"]
    streaming["rtf"] = [0.5, float("nan")]

    verdict = evaluate_realtime_gate(report)

    assert (
        "hot first playable chunks must be a non-empty finite numeric array"
        in verdict.failures
    )
    assert "streaming RTF must be a non-empty finite numeric array" in verdict.failures


def test_copied_passing_report_is_disabled_on_nonmatching_worker_host(
    tmp_path: Path,
) -> None:
    report = tmp_path / "gate.json"
    report.write_text(json.dumps(_passing_report()), encoding="utf-8")
    mismatched = _matching_identity()
    mismatched["chip"] = "not-the-evidenced-host"

    assert (
        realtime_gate_passed(
            str(report), "worker", live_identity=mismatched
        )
        is False
    )


def test_named_huggingface_blob_with_wrong_contents_stays_disabled(
    tmp_path: Path, monkeypatch,
) -> None:
    class Distribution:
        version = "0.1.8"

        @staticmethod
        def read_text(_name: str) -> str:
            return json.dumps(
                {"vcs_info": {"commit_id": COSYVOICE3_FORK_COMMIT}}
            )

    cache = tmp_path / "hub"
    snapshot = (
        cache
        / "models--mlx-community--Fun-CosyVoice3-0.5B-2512-fp16"
        / "snapshots"
        / COSYVOICE3_MODEL_REVISION
    )
    blob = cache / "blobs" / COSYVOICE3_MODEL_SHA256
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"wrong model contents")
    snapshot.mkdir(parents=True)
    (snapshot / "model.safetensors").symlink_to(blob)
    monkeypatch.setattr(cosyvoice3_runtime, "_huggingface_cache", lambda: cache)
    monkeypatch.setattr(
        cosyvoice3_runtime,
        "_sysctl",
        lambda name: "Apple M2 Max" if name.startswith("machdep") else str(32 * 1024**3),
    )
    monkeypatch.setattr(
        cosyvoice3_runtime.metadata,
        "distribution",
        lambda _name: Distribution(),
    )
    report = tmp_path / "gate.json"
    report.write_text(json.dumps(_passing_report()), encoding="utf-8")

    identity = cosyvoice3_runtime.collect_cosyvoice3_worker_identity("worker")

    assert identity["model_revision"] == ""
    assert realtime_gate_passed(str(report), "worker", live_identity=identity) is False


def test_model_digest_cache_invalidates_when_file_metadata_changes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "model.safetensors"
    path.write_bytes(b"first")
    first_stat = path.stat()
    first = cosyvoice3_runtime._cached_file_sha256(
        str(path),
        first_stat.st_dev,
        first_stat.st_ino,
        first_stat.st_size,
        first_stat.st_mtime_ns,
        first_stat.st_ctime_ns,
    )

    path.write_bytes(b"changed contents")
    changed_stat = path.stat()
    changed = cosyvoice3_runtime._cached_file_sha256(
        str(path),
        changed_stat.st_dev,
        changed_stat.st_ino,
        changed_stat.st_size,
        changed_stat.st_mtime_ns,
        changed_stat.st_ctime_ns,
    )

    assert changed != first


def test_model_digest_cache_detects_same_size_rewrite_with_restored_mtime(
    tmp_path: Path,
) -> None:
    path = tmp_path / "model.safetensors"
    path.write_bytes(b"original")
    original_stat = path.stat()
    original = cosyvoice3_runtime._cached_file_sha256(
        str(path),
        original_stat.st_dev,
        original_stat.st_ino,
        original_stat.st_size,
        original_stat.st_mtime_ns,
        original_stat.st_ctime_ns,
    )

    path.write_bytes(b"modified")
    os.utime(
        path,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )
    rewritten_stat = path.stat()
    rewritten = cosyvoice3_runtime._cached_file_sha256(
        str(path),
        rewritten_stat.st_dev,
        rewritten_stat.st_ino,
        rewritten_stat.st_size,
        rewritten_stat.st_mtime_ns,
        rewritten_stat.st_ctime_ns,
    )

    assert rewritten_stat.st_ino == original_stat.st_ino
    assert rewritten_stat.st_size == original_stat.st_size
    assert rewritten_stat.st_mtime_ns == original_stat.st_mtime_ns
    assert rewritten_stat.st_ctime_ns != original_stat.st_ctime_ns
    assert rewritten != original


def test_repository_evidence_keeps_realtime_capability_disabled() -> None:
    report = json.loads(
        Path("docs/evidence/cosyvoice3-realtime-m2-max-2026-07-14.json").read_text(
            encoding="utf-8"
        )
    )

    verdict = evaluate_realtime_gate(report)

    assert verdict.passed is False
    assert "real NPM HTTPS evidence is missing" in verdict.failures


def test_worker_keeps_cosyvoice_disabled_while_speed_contract_is_unsupported(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(
        worker_runtime,
        "build_backend",
        lambda _config: SimpleNamespace(name="mlx_audio", model_revision="asr-rev"),
    )
    monkeypatch.setattr(worker_runtime.shutil, "which", lambda _binary: None)
    monkeypatch.setattr(
        cosyvoice3_runtime,
        "collect_cosyvoice3_worker_identity",
        lambda _worker_id: _matching_identity(),
    )
    config = AppConfig()

    disabled = worker_runtime.build_worker_descriptor(
        config, worker_id="worker", mode="remote"
    )

    assert "realtime_tts" not in disabled["capabilities"]

    report = tmp_path / "gate.json"
    report.write_text(json.dumps(_passing_report()), encoding="utf-8")
    config.realtime_tts.gate_report = str(report)
    still_disabled = worker_runtime.build_worker_descriptor(
        config,
        worker_id="worker",
        mode="remote",
    )

    assert "realtime_tts" not in still_disabled["capabilities"]


def test_worker_sends_each_real_cosyvoice_low_level_chunk(monkeypatch) -> None:
    observed: list[bytes] = []

    class Client:
        completed = False

        def fetch_realtime_tts_reference(self, _worker, _operation, destination):
            destination.write_bytes(b"reference-wav")

        def push_realtime_tts_chunk(self, _worker, _operation, chunk):
            observed.append(chunk)

        def complete_realtime_tts(self, _worker, _operation):
            self.completed = True

        def fail_realtime_tts(self, *_args):
            raise AssertionError("real low-level stream must not fail")

    def real_chunks(snapshot, reference):
        assert snapshot["backend"] == "cosyvoice3-realtime"
        assert reference == b"reference-wav"
        yield b"\x01\x02"
        yield b"\x03\x04"

    monkeypatch.setattr(
        worker_runtime, "cosyvoice3_realtime_pcm_chunks", real_chunks
    )
    client = Client()

    worker_runtime._process_realtime_tts_operation(
        client,  # type: ignore[arg-type]
        "worker",
        {
            "generation_id": "generation",
            "lease_id": "lease",
            "snapshot": {"backend": "cosyvoice3-realtime"},
        },
    )

    assert observed == [b"\x01\x02", b"\x03\x04"]
    assert client.completed is True
