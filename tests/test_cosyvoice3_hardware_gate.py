from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path

from sovoice.cosyvoice3_hardware_gate import (
    COSYVOICE3_DEPENDENCY_LOCK_SHA256,
    COSYVOICE3_FORK_COMMIT,
    COSYVOICE3_FORK_URL,
    COSYVOICE3_MODEL_ID,
    COSYVOICE3_MODEL_REVISION,
    COSYVOICE3_MODEL_SHA256,
    evaluate_hardware_gate,
)


def _passing_report() -> dict[str, object]:
    generation_parameters = {
        "text": "Hardware evidence must be auditable.",
        "language": "en",
        "seed": 19,
        "temperature": 0.7,
        "speed": 1.0,
    }
    sample = {
        "authorization": "authorized_human_voice",
        "profile_created": True,
        "cache_reused": True,
        "profile_deleted": True,
        "reference_deleted": True,
        "cache_deleted": True,
        "output": {
            "sha256": sha256(b"output").hexdigest(),
            "sample_rate": 24000,
            "channels": 1,
            "sample_width": 2,
            "format": "wav",
            "runtime_recorded": True,
            "model_recorded": True,
            "reference_recorded": True,
            "parameters_recorded": True,
            "runtime_version": "mlx-audio-plus==0.1.8",
            "fork_commit": COSYVOICE3_FORK_COMMIT,
            "model_revision": COSYVOICE3_MODEL_REVISION,
            "parameters": generation_parameters,
        },
    }
    samples = []
    for noise in ("clean", "light_noise"):
        for seconds in (3, 10):
            samples.append(
                {
                    **deepcopy(sample),
                    "noise": noise,
                    "seconds": seconds,
                    "reference_duration_seconds": float(seconds),
                    "reference_sha256": sha256(
                        f"{noise}-{seconds}".encode()
                    ).hexdigest(),
                    "authorization_recorded": True,
                    "authorization_id": f"authorization-{noise}-{seconds}",
                }
            )
            samples[-1]["output"]["reference_sha256"] = samples[-1][
                "reference_sha256"
            ]
    return {
        "schema_version": 1,
        "hardware": {"chip": "Apple M2 Max", "memory_gib": 32},
        "runtime": {
            "fork_url": COSYVOICE3_FORK_URL,
            "fork_commit": COSYVOICE3_FORK_COMMIT,
            "model_id": COSYVOICE3_MODEL_ID,
            "model_revision": COSYVOICE3_MODEL_REVISION,
            "model_sha256": COSYVOICE3_MODEL_SHA256,
            "mlx_audio_plus": "0.1.8",
            "dependency_lock_verified": True,
            "dependency_lock_sha256": COSYVOICE3_DEPENDENCY_LOCK_SHA256,
            "official_consistency": "passed",
            "official_consistency_evidence_id": "comparison-run-1",
            "official_consistency_evidence_sha256": sha256(
                b"official-comparison"
            ).hexdigest(),
        },
        "samples": samples,
        "generation_parameters": generation_parameters,
        "blind_evaluation": {
            "samples": [
                {
                    "label": label,
                    "source": source,
                    "naturalness_floor": 4,
                    "similarity_floor": 4,
                }
                for label, source in (
                    ("A", "light_noise_3s"),
                    ("B", "clean_10s"),
                    ("C", "long_text"),
                    ("D", "clean_3s"),
                    ("E", "light_noise_10s"),
                )
            ]
        },
        "quality": {
            "blind_naturalness": 4,
            "blind_similarity": 4,
            "short_text_stable": True,
            "long_text_stable": True,
        },
        "excluded_backends": {
            "qwen_base_registered": False,
            "dots_tts_registered": False,
        },
    }


def test_gate_passes_only_with_complete_human_hardware_evidence() -> None:
    verdict = evaluate_hardware_gate(_passing_report())

    assert verdict.passed is True
    assert verdict.failures == ()


def test_gate_rejects_synthetic_reference_and_missing_blind_scores() -> None:
    report = deepcopy(_passing_report())
    samples = report["samples"]
    assert isinstance(samples, list)
    samples[0]["authorization"] = "qwen_voice_design_synthetic"
    quality = report["quality"]
    assert isinstance(quality, dict)
    quality.pop("blind_similarity")

    verdict = evaluate_hardware_gate(report)

    assert verdict.passed is False
    assert verdict.failures == (
        "clean_3s requires authorized human reference audio",
        "blind similarity rating must be at least 4/5",
    )


def test_gate_rejects_any_blind_sample_below_four_even_when_average_passes() -> None:
    report = deepcopy(_passing_report())
    blind = report["blind_evaluation"]
    quality = report["quality"]
    assert isinstance(blind, dict)
    assert isinstance(blind["samples"], list)
    assert isinstance(quality, dict)
    blind["samples"][3]["naturalness_floor"] = 3
    quality["blind_naturalness"] = 4.0

    verdict = evaluate_hardware_gate(report)

    assert verdict.passed is False
    assert verdict.failures == (
        "blind sample D naturalness rating must be at least 4/5",
    )


def test_gate_rejects_unpinned_runtime_and_forbidden_fallbacks() -> None:
    report = _passing_report()
    runtime = report["runtime"]
    excluded = report["excluded_backends"]
    assert isinstance(runtime, dict)
    assert isinstance(excluded, dict)
    runtime["fork_url"] = "https://example.com/fork.git"
    runtime["fork_commit"] = "main"
    runtime["model_id"] = "example/model"
    runtime["model_revision"] = "main"
    excluded["qwen_base_registered"] = True
    excluded["dots_tts_registered"] = True

    verdict = evaluate_hardware_gate(report)

    assert verdict.passed is False
    assert verdict.failures == (
        "CosyVoice 3 fork URL does not match the production pin",
        "CosyVoice 3 fork commit does not match the production pin",
        "CosyVoice 3 model ID does not match the production pin",
        "CosyVoice 3 model revision does not match the production pin",
        "Qwen Base must not be registered",
        "dots.tts must not be registered",
    )


def test_gate_rejects_unverified_reference_duration_and_audit() -> None:
    report = _passing_report()
    samples = report["samples"]
    assert isinstance(samples, list)
    sample = samples[0]
    sample["reference_duration_seconds"] = 1.0
    sample["authorization_recorded"] = False
    sample["authorization_id"] = ""
    sample["reference_sha256"] = "not-a-hash"

    verdict = evaluate_hardware_gate(report)

    assert verdict.passed is False
    assert verdict.failures == (
        "clean_3s reference duration is outside the 3-second gate",
        "clean_3s authorization record is missing",
        "clean_3s reference SHA-256 is invalid",
        "clean_3s reference audit linkage does not match",
    )


def test_gate_rejects_output_without_auditable_hash() -> None:
    report = _passing_report()
    samples = report["samples"]
    assert isinstance(samples, list)
    output = samples[0]["output"]
    assert isinstance(output, dict)
    output["sha256"] = ""

    verdict = evaluate_hardware_gate(report)

    assert verdict.failures == ("clean_3s output SHA-256 is invalid",)


def test_gate_rejects_self_asserted_consistency_and_missing_audit_links() -> None:
    report = _passing_report()
    runtime = report["runtime"]
    samples = report["samples"]
    assert isinstance(runtime, dict)
    assert isinstance(samples, list)
    runtime["official_consistency_evidence_id"] = ""
    runtime["official_consistency_evidence_sha256"] = ""
    output = samples[0]["output"]
    assert isinstance(output, dict)
    output.pop("parameters")
    output["reference_sha256"] = sha256(b"other-reference").hexdigest()

    verdict = evaluate_hardware_gate(report)

    assert verdict.failures == (
        "official CosyVoice consistency evidence is not auditable",
        "clean_3s reference audit linkage does not match",
        "clean_3s generation parameters audit linkage does not match",
    )


def test_dependency_lock_content_matches_the_production_pin() -> None:
    lock = Path(__file__).parents[1] / "requirements" / "cosyvoice3-macos.lock"

    assert sha256(lock.read_bytes()).hexdigest() == COSYVOICE3_DEPENDENCY_LOCK_SHA256


def test_repository_hardware_report_links_real_consistency_and_lifecycle_evidence(
) -> None:
    root = Path(__file__).parents[1]
    report = json.loads(
        (root / "docs/evidence/cosyvoice3-m2-max-2026-07-13.json").read_text()
    )

    consistency_path = (
        root
        / "docs/evidence/cosyvoice3-official-mlx-consistency-m2-max-2026-07-14.json"
    )
    consistency = json.loads(consistency_path.read_text())
    runtime = report["runtime"]
    assert runtime["official_consistency_evidence_id"] == consistency["evidence_id"]
    assert runtime["official_consistency_evidence_sha256"] == sha256(
        consistency_path.read_bytes()
    ).hexdigest()
    assert consistency["status"] == "passed"
    assert all(consistency["checks"].values())

    lifecycle = report["lifecycle_evidence"]
    lifecycle_path = root / lifecycle["source"]
    lifecycle_report = json.loads(lifecycle_path.read_text())
    assert lifecycle["source_sha256"] == sha256(lifecycle_path.read_bytes()).hexdigest()
    assert all(
        lifecycle_report[field]
        for field in (
            "profile_created",
            "cache_reused",
            "profile_deleted",
            "reference_deleted",
            "cache_deleted",
        )
    )
    verdict = evaluate_hardware_gate(report)
    assert verdict.passed is True
    assert verdict.failures == ()
