from __future__ import annotations

from dataclasses import dataclass
import argparse
import json
from pathlib import Path
import re
from typing import Any


COSYVOICE3_FORK_URL = "https://github.com/DePasqualeOrg/mlx-audio-plus.git"
COSYVOICE3_FORK_COMMIT = "4c9ec6a8489e790b5ba8964ab1f1d63150476f9f"
COSYVOICE3_MODEL_ID = "mlx-community/Fun-CosyVoice3-0.5B-2512-fp16"
COSYVOICE3_MODEL_REVISION = "18ccb7fbd7246e8cd3420d02f5dd28595cc0fcd9"
COSYVOICE3_MODEL_SHA256 = (
    "d7dc16402d2086e8b0996fe52462d9616e3eecd64f7cdb62f5c1acc898701374"
)
COSYVOICE3_RUNTIME_VERSION = "mlx-audio-plus==0.1.8"
COSYVOICE3_DEPENDENCY_LOCK_SHA256 = (
    "b26dfa2d9368dc7520c2f2117e83f24412e3615546393c5f2bc64a2a165ff8d3"
)


@dataclass(frozen=True)
class HardwareGateVerdict:
    passed: bool
    failures: tuple[str, ...]

    def payload(self) -> dict[str, Any]:
        return {"passed": self.passed, "failures": list(self.failures)}


def evaluate_hardware_gate(report: dict[str, Any]) -> HardwareGateVerdict:
    failures: list[str] = []
    hardware = _mapping(report.get("hardware"))
    runtime = _mapping(report.get("runtime"))
    generation_parameters = _mapping(report.get("generation_parameters"))
    blind_evaluation = _mapping(report.get("blind_evaluation"))
    quality = _mapping(report.get("quality"))
    excluded = _mapping(report.get("excluded_backends"))

    if report.get("schema_version") != 1:
        failures.append("hardware gate report schema_version must be 1")
    if hardware.get("chip") != "Apple M2 Max":
        failures.append("hardware gate must run on Apple M2 Max")
    if not _minimum_number(hardware.get("memory_gib"), 32):
        failures.append("hardware gate requires at least 32 GiB memory")
    if runtime.get("fork_url") != COSYVOICE3_FORK_URL:
        failures.append("CosyVoice 3 fork URL does not match the production pin")
    if runtime.get("fork_commit") != COSYVOICE3_FORK_COMMIT:
        failures.append("CosyVoice 3 fork commit does not match the production pin")
    if runtime.get("model_id") != COSYVOICE3_MODEL_ID:
        failures.append("CosyVoice 3 model ID does not match the production pin")
    if runtime.get("model_revision") != COSYVOICE3_MODEL_REVISION:
        failures.append("CosyVoice 3 model revision does not match the production pin")
    if runtime.get("model_sha256") != COSYVOICE3_MODEL_SHA256:
        failures.append("CosyVoice 3 model weights do not match the production pin")
    if runtime.get("mlx_audio_plus") != "0.1.8":
        failures.append("CosyVoice 3 runtime version does not match the production pin")
    if (
        runtime.get("dependency_lock_verified") is not True
        or runtime.get("dependency_lock_sha256")
        != COSYVOICE3_DEPENDENCY_LOCK_SHA256
    ):
        failures.append("CosyVoice 3 dependency lock was not verified")
    if runtime.get("official_consistency") != "passed":
        failures.append("official CosyVoice consistency evidence did not pass")
    elif (
        not str(runtime.get("official_consistency_evidence_id") or "").strip()
        or not _sha256(runtime.get("official_consistency_evidence_sha256"))
    ):
        failures.append("official CosyVoice consistency evidence is not auditable")
    if not _valid_generation_parameters(generation_parameters):
        failures.append("generation parameters audit record is incomplete")

    samples = report.get("samples")
    sample_list = samples if isinstance(samples, list) else []
    for noise in ("clean", "light_noise"):
        for seconds in (3, 10):
            name = f"{noise}_{seconds}s"
            sample = next(
                (
                    _mapping(item)
                    for item in sample_list
                    if isinstance(item, dict)
                    and item.get("noise") == noise
                    and item.get("seconds") == seconds
                ),
                {},
            )
            if not sample:
                failures.append(f"{name} hardware evidence is missing")
                continue
            duration = sample.get("reference_duration_seconds")
            minimum, maximum = ((2.5, 3.5) if seconds == 3 else (9.0, 11.0))
            if not _number_in_range(duration, minimum, maximum):
                failures.append(
                    f"{name} reference duration is outside the {seconds}-second gate"
                )
            if sample.get("authorization") != "authorized_human_voice":
                failures.append(f"{name} requires authorized human reference audio")
            if (
                sample.get("authorization_recorded") is not True
                or not str(sample.get("authorization_id") or "").strip()
            ):
                failures.append(f"{name} authorization record is missing")
            if not _sha256(sample.get("reference_sha256")):
                failures.append(f"{name} reference SHA-256 is invalid")
            _validate_lifecycle(name, sample, failures)
            _validate_output(
                name,
                _mapping(sample.get("output")),
                sample,
                generation_parameters,
                failures,
            )

    blind_samples = blind_evaluation.get("samples")
    if not isinstance(blind_samples, list) or len(blind_samples) != 5:
        failures.append("blind evaluation must contain all five rated samples")
    else:
        labels: set[str] = set()
        for raw_sample in blind_samples:
            sample = _mapping(raw_sample)
            label = str(sample.get("label") or "").strip()
            if not label or label in labels:
                failures.append("blind evaluation sample labels must be unique")
                continue
            labels.add(label)
            if not _at_least(sample.get("naturalness_floor"), 4):
                failures.append(
                    f"blind sample {label} naturalness rating must be at least 4/5"
                )
            if not _at_least(sample.get("similarity_floor"), 4):
                failures.append(
                    f"blind sample {label} similarity rating must be at least 4/5"
                )

    if not _at_least(quality.get("blind_naturalness"), 4):
        failures.append("blind naturalness rating must be at least 4/5")
    if not _at_least(quality.get("blind_similarity"), 4):
        failures.append("blind similarity rating must be at least 4/5")
    if quality.get("short_text_stable") is not True:
        failures.append("short-text quality gate did not pass")
    if quality.get("long_text_stable") is not True:
        failures.append("long-text quality gate did not pass")
    if excluded.get("qwen_base_registered") is not False:
        failures.append("Qwen Base must not be registered")
    if excluded.get("dots_tts_registered") is not False:
        failures.append("dots.tts must not be registered")
    return HardwareGateVerdict(not failures, tuple(failures))


def _validate_lifecycle(
    name: str, sample: dict[str, Any], failures: list[str]
) -> None:
    for field, label in (
        ("profile_created", "profile creation"),
        ("cache_reused", "cache reuse"),
        ("profile_deleted", "profile deletion"),
        ("reference_deleted", "reference deletion"),
        ("cache_deleted", "cache deletion"),
    ):
        if sample.get(field) is not True:
            failures.append(f"{name} {label} evidence did not pass")


def _validate_output(
    name: str,
    output: dict[str, Any],
    sample: dict[str, Any],
    generation_parameters: dict[str, Any],
    failures: list[str],
) -> None:
    if not _sha256(output.get("sha256")):
        failures.append(f"{name} output SHA-256 is invalid")
    if (
        output.get("format") != "wav"
        or output.get("sample_rate") != 24_000
        or output.get("channels") != 1
        or output.get("sample_width") != 2
    ):
        failures.append(f"{name} output is not native 24 kHz mono PCM16 WAV")
    for field, label in (
        ("runtime_recorded", "runtime"),
        ("model_recorded", "model"),
        ("reference_recorded", "reference audio"),
        ("parameters_recorded", "generation parameters"),
    ):
        if output.get(field) is not True:
            failures.append(f"{name} did not record {label}")
    if output.get("runtime_version") != COSYVOICE3_RUNTIME_VERSION:
        failures.append(f"{name} runtime audit linkage does not match")
    if output.get("fork_commit") != COSYVOICE3_FORK_COMMIT:
        failures.append(f"{name} fork audit linkage does not match")
    if output.get("model_revision") != COSYVOICE3_MODEL_REVISION:
        failures.append(f"{name} model audit linkage does not match")
    if output.get("reference_sha256") != sample.get("reference_sha256"):
        failures.append(f"{name} reference audit linkage does not match")
    if output.get("parameters") != generation_parameters:
        failures.append(f"{name} generation parameters audit linkage does not match")


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _at_least(value: object, minimum: float) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and minimum <= value <= 5
    )


def _minimum_number(value: object, minimum: float) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and value >= minimum
    )


def _number_in_range(value: object, minimum: float, maximum: float) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and minimum <= value <= maximum
    )


def _sha256(value: object) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{64}", str(value or "")))


def _valid_generation_parameters(parameters: dict[str, Any]) -> bool:
    return (
        bool(str(parameters.get("text") or "").strip())
        and bool(str(parameters.get("language") or "").strip())
        and isinstance(parameters.get("seed"), int)
        and not isinstance(parameters.get("seed"), bool)
        and _minimum_number(parameters.get("temperature"), 0)
        and _minimum_number(parameters.get("speed"), 0)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Evaluate a fail-closed CosyVoice 3 M2 Max hardware report."
    )
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    try:
        report = json.loads(args.report.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    if not isinstance(report, dict):
        parser.error("hardware gate report must be a JSON object")
    verdict = evaluate_hardware_gate(report)
    print(json.dumps(verdict.payload(), ensure_ascii=False, indent=2))
    return 0 if verdict.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
