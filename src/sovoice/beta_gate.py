from __future__ import annotations

import argparse
from datetime import UTC, datetime
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re
from typing import Any


CONDITIONAL_REALTIME_EVIDENCE = {
    "realtime_pcm",
    "npm",
    "stability_30m",
    "shared_asr_tts",
}
REQUIRED_CAPABILITIES = (
    "hub_fake_worker",
    "real_platform_adapters",
    "browser_journeys",
    "http_cli_mcp",
    "permission_negatives",
    "cosyvoice_offline",
    "qwen_voice_design",
    "longform_tts",
)
LIFECYCLE_CHECKS = (
    "temporary_and_orphan_cleanup",
    "authorization_and_owner_isolation",
    "generation_deletion_audit",
)

ALLOWED_SOURCES: dict[str, tuple[str, ...]] = {
    "required_capabilities:hub_fake_worker": ("tests/test_fake_api_flow.py",),
    "required_capabilities:real_platform_adapters": (
        "tests/test_ytdlp.py",
        "tests/test_bilibili_creator.py",
        "tests/test_platform_captions.py",
        "tests/test_rss_api.py",
        "tests/test_watchlater.py",
    ),
    "required_capabilities:browser_journeys": (
        "tests/test_media_workflow_api.py",
        "tests/test_rss_api.py",
        "tests/test_voice_studio.py",
        "tests/validate-extension.mjs",
        "tests/test-voice-studio-ui.mjs",
    ),
    "required_capabilities:http_cli_mcp": (
        "tests/test_fake_api_flow.py",
        "tests/test_cli_direct.py",
        "tests/test_voice_studio.py",
    ),
    "required_capabilities:permission_negatives": (
        "tests/test_access_control_api.py",
        "tests/test_voice_profiles.py",
        "tests/test_admin_diagnostics.py",
    ),
    "required_capabilities:cosyvoice_offline": (
        "docs/evidence/cosyvoice3-m2-max-2026-07-13.json",
    ),
    "required_capabilities:qwen_voice_design": (
        "docs/evidence/qwen-voice-design-m2-max-2026-07-14.json",
    ),
    "required_capabilities:longform_tts": (
        "docs/evidence/longform-tts-m2-max-2026-07-14.json",
    ),
    "lifecycle_checks:temporary_and_orphan_cleanup": (
        "tests/test_atomic_operations.py",
        "tests/test_file_relay.py",
        "tests/test_realtime_asr.py",
        "tests/test_voice_profiles.py",
        "tests/test_voice_studio.py",
    ),
    "lifecycle_checks:authorization_and_owner_isolation": (
        "tests/test_access_control_api.py",
        "tests/test_voice_profiles.py",
        "tests/test_voice_studio.py",
        "tests/test_admin_diagnostics.py",
    ),
    "lifecycle_checks:generation_deletion_audit": ("tests/test_voice_studio.py",),
    **{
        f"conditional_realtime:{evidence_id}": (
            "docs/evidence/cosyvoice3-realtime-m2-max-2026-07-14.json",
        )
        for evidence_id in CONDITIONAL_REALTIME_EVIDENCE
    },
}

REAL_MODEL_CAPABILITIES = {
    "required_capabilities:cosyvoice_offline",
    "required_capabilities:qwen_voice_design",
    "required_capabilities:longform_tts",
}

QWEN_VOICE_DESIGN_MODEL = "mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-8bit"
QWEN_VOICE_DESIGN_PROMPTS = {
    "warm_storyteller",
    "neutral_news",
    "expressive_character",
}
LONGFORM_MODEL = "mlx-community/Fun-CosyVoice3-0.5B-2512-fp16"
LONGFORM_MODEL_REVISION = "18ccb7fbd7246e8cd3420d02f5dd28595cc0fcd9"
LONGFORM_SCENARIOS = {"short", "long_5m", "restart_resume", "segment_regeneration"}


def evaluate_qwen_voice_design_evidence(report: dict[str, Any]) -> list[str]:
    failures = _model_environment_failures(
        report,
        model_id=QWEN_VOICE_DESIGN_MODEL,
        runtime_name="mlx-audio",
        runtime_version="0.4.5",
    )
    candidates = report.get("candidates")
    candidates = candidates if isinstance(candidates, list) else []
    if {str(item.get("prompt_id")) for item in candidates if isinstance(item, dict)} != QWEN_VOICE_DESIGN_PROMPTS:
        failures.append("required voice-design candidates are missing")
    for candidate in candidates:
        if not isinstance(candidate, dict):
            failures.append("candidate must be an object")
            continue
        _validate_measured_output(candidate.get("output"), failures)
        lifecycle = candidate.get("lifecycle")
        lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
        if not all(lifecycle.get(field) is True for field in ("artifact_recorded", "audit_recorded", "cleanup_verified")):
            failures.append("candidate lifecycle evidence is incomplete")
    metrics = report.get("metrics")
    metrics = metrics if isinstance(metrics, dict) else {}
    if not _at_least(metrics.get("blind_naturalness"), 4):
        failures.append("blind naturalness must be at least 4")
    if not _at_least(metrics.get("instruction_following"), 4):
        failures.append("instruction following must be at least 4")
    return failures


def evaluate_longform_tts_evidence(report: dict[str, Any]) -> list[str]:
    failures = _model_environment_failures(
        report,
        model_id=LONGFORM_MODEL,
        runtime_name="mlx-audio-plus",
        runtime_version="0.1.8",
        exact_revision=LONGFORM_MODEL_REVISION,
    )
    scenarios = report.get("scenarios")
    scenarios = scenarios if isinstance(scenarios, list) else []
    if {str(item.get("id")) for item in scenarios if isinstance(item, dict)} != LONGFORM_SCENARIOS:
        failures.append("required long-form scenarios are missing")
    for scenario in scenarios:
        if not isinstance(scenario, dict) or scenario.get("passed") is not True:
            failures.append("long-form scenario did not pass")
            continue
        output = scenario.get("output")
        output = output if isinstance(output, dict) else {}
        _validate_measured_output(output, failures)
        if scenario.get("id") == "long_5m" and not _at_least(
            output.get("duration_seconds"), 300
        ):
            failures.append("long-form duration must be at least five minutes")
    lifecycle = report.get("lifecycle")
    lifecycle = lifecycle if isinstance(lifecycle, dict) else {}
    if not all(lifecycle.get(field) is True for field in ("temporary_cleanup", "orphan_cleanup", "audit_recorded")):
        failures.append("long-form lifecycle evidence is incomplete")
    return failures


def _model_environment_failures(
    report: dict[str, Any],
    *,
    model_id: str,
    runtime_name: str,
    runtime_version: str,
    exact_revision: str | None = None,
) -> list[str]:
    failures: list[str] = []
    hardware = report.get("hardware")
    model = report.get("model")
    runtime = report.get("runtime")
    hardware = hardware if isinstance(hardware, dict) else {}
    model = model if isinstance(model, dict) else {}
    runtime = runtime if isinstance(runtime, dict) else {}
    revision = str(model.get("revision") or "")
    if report.get("schema_version") != 1 or report.get("status") != "passed":
        failures.append("evidence status is not passed")
    if hardware.get("chip") != "Apple M2 Max":
        failures.append("evidence must run on Apple M2 Max")
    if model.get("id") != model_id:
        failures.append("model ID does not match")
    if not re.fullmatch(r"[0-9a-f]{40}", revision) or (
        exact_revision is not None and revision != exact_revision
    ):
        failures.append("model revision is not a real pinned revision")
    if runtime != {"name": runtime_name, "version": runtime_version}:
        failures.append("runtime pin does not match")
    return failures


def _validate_measured_output(value: object, failures: list[str]) -> None:
    output = value if isinstance(value, dict) else {}
    if not re.fullmatch(r"[0-9a-f]{64}", str(output.get("sha256") or "")):
        failures.append("output digest is invalid")
    if not all(
        _at_least(output.get(field), 0.000001)
        for field in ("duration_seconds", "generation_seconds", "rtf")
    ):
        failures.append("measured output timings are missing")
    if output.get("sample_rate") != 24_000 or output.get("channels") != 1:
        failures.append("output audio format does not match")


def _at_least(value: object, minimum: float) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and isfinite(value)
        and value >= minimum
    )


def evaluate_beta_evidence(
    summary: dict[str, Any], *, repository_root: Path | None = None
) -> dict[str, Any]:
    blockers: list[str] = []
    root = (repository_root or Path.cwd()).resolve()
    if summary.get("schema_version") != 1:
        blockers.append("schema_version")
    evidence_version = str(summary.get("evidence_version") or "").strip()
    if not evidence_version.startswith("sovoice-v1-beta-"):
        blockers.append("evidence_version")

    _validate_exact_section(
        summary.get("required_capabilities"),
        section="required_capabilities",
        expected=REQUIRED_CAPABILITIES,
        repository_root=root,
        blockers=blockers,
        require_passed=True,
    )
    _validate_exact_section(
        summary.get("lifecycle_checks"),
        section="lifecycle_checks",
        expected=LIFECYCLE_CHECKS,
        repository_root=root,
        blockers=blockers,
        require_passed=True,
    )

    conditional = summary.get("conditional_realtime")
    conditional = conditional if isinstance(conditional, dict) else {}
    closed = (
        conditional.get("enabled") is False
        and conditional.get("capability_advertised") is False
    )
    evidence = conditional.get("evidence")
    evidence = evidence if isinstance(evidence, list) else []
    by_id = {
        str(entry.get("id")): entry
        for entry in evidence
        if isinstance(entry, dict) and entry.get("id")
    }
    _validate_ids(
        evidence,
        section="conditional_realtime",
        expected=tuple(sorted(CONDITIONAL_REALTIME_EVIDENCE)),
        blockers=blockers,
    )
    complete = True
    for evidence_id in sorted(CONDITIONAL_REALTIME_EVIDENCE):
        entry = by_id.get(evidence_id)
        if entry is None:
            blockers.append(f"conditional_realtime:{evidence_id}")
            complete = False
            continue
        status = entry.get("status")
        _validate_source(
            entry,
            section=f"conditional_realtime:{evidence_id}",
            repository_root=root,
            blockers=blockers,
        )
        _validate_real_model_evidence(
            entry,
            section=f"conditional_realtime:{evidence_id}",
            repository_root=root,
            blockers=blockers,
            required=False,
        )
        if status not in {"passed", "failed", "not_run"}:
            blockers.append(f"conditional_realtime:{evidence_id}:status")
            complete = False
        if status in {"failed", "not_run"} and not str(entry.get("reason") or "").strip():
            blockers.append(f"conditional_realtime:{evidence_id}:reason")
            complete = False
        if status == "not_run" and not str(entry.get("blocked_by") or "").strip():
            blockers.append(f"conditional_realtime:{evidence_id}:blocked_by")
            complete = False
        if evidence_id == "realtime_pcm":
            for field in ("model_revision", "runtime_version"):
                if not str(entry.get(field) or "").strip():
                    blockers.append(f"conditional_realtime:{evidence_id}:{field}")
                    complete = False

    eligible = complete and all(
        by_id[evidence_id].get("status") == "passed"
        for evidence_id in CONDITIONAL_REALTIME_EVIDENCE
    )
    if conditional.get("enabled") is True and not eligible:
        blockers.append("conditional_realtime:enabled_without_passing_evidence")
    if not eligible and not closed:
        blockers.append("conditional_realtime:not_fail_closed")
    if closed and not complete:
        blockers.append("conditional_realtime:closure_evidence_incomplete")

    passed = not blockers
    status = (
        "passed"
        if passed and eligible
        else "passed_with_realtime_disabled"
        if passed and closed
        else "blocked"
    )
    return {
        "schema_version": 1,
        "evaluated_at": datetime.now(UTC).isoformat(),
        "evidence_version": summary.get("evidence_version"),
        "passed": passed,
        "status": status,
        "blockers": blockers,
        "conditional_realtime": {
            "closed": closed,
            "eligible": eligible,
            "evidence_complete": complete,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Evaluate the SoVoice V1 Beta evidence manifest")
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        summary = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        parser.error(str(exc))
    if not isinstance(summary, dict):
        parser.error("manifest must be a JSON object")
    verdict = evaluate_beta_evidence(summary)
    rendered = json.dumps(verdict, ensure_ascii=False, indent=2) + "\n"
    if args.output:
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0 if verdict["passed"] else 1


def _entry_id(entry: object) -> str:
    return str(entry.get("id") or "unknown") if isinstance(entry, dict) else "invalid"


def _validate_exact_section(
    value: object,
    *,
    section: str,
    expected: tuple[str, ...],
    repository_root: Path,
    blockers: list[str],
    require_passed: bool,
) -> None:
    entries = value if isinstance(value, list) else []
    _validate_ids(entries, section=section, expected=expected, blockers=blockers)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_id = _entry_id(entry)
        if entry_id not in expected:
            continue
        _validate_source(
            entry,
            section=f"{section}:{entry_id}",
            repository_root=repository_root,
            blockers=blockers,
        )
        _validate_real_model_evidence(
            entry,
            section=f"{section}:{entry_id}",
            repository_root=repository_root,
            blockers=blockers,
            required=f"{section}:{entry_id}" in REAL_MODEL_CAPABILITIES,
        )
        status = entry.get("status")
        if require_passed and status != "passed":
            blockers.append(f"{section}:{entry_id}")
        if status == "failed" and not str(entry.get("reason") or "").strip():
            blockers.append(f"{section}:{entry_id}:reason")
        if entry_id == "cosyvoice_offline":
            for field in ("model_revision", "runtime_version"):
                if not str(entry.get(field) or "").strip():
                    blockers.append(f"{section}:{entry_id}:{field}")


def _validate_ids(
    entries: list[Any],
    *,
    section: str,
    expected: tuple[str, ...],
    blockers: list[str],
) -> None:
    counts: dict[str, int] = {}
    for entry in entries:
        entry_id = _entry_id(entry)
        counts[entry_id] = counts.get(entry_id, 0) + 1
    expected_ids = set(expected)
    for entry_id in sorted(counts.keys() - expected_ids):
        blockers.append(f"{section}:{entry_id}:unknown")
    for entry_id in expected:
        count = counts.get(entry_id, 0)
        if count == 0:
            blockers.append(f"{section}:{entry_id}:missing")
        elif count > 1:
            blockers.append(f"{section}:{entry_id}:duplicate")


def _validate_source(
    entry: dict[str, Any],
    *,
    section: str,
    repository_root: Path,
    blockers: list[str],
) -> None:
    configured = entry.get("sources")
    sources = (
        tuple(str(value).strip() for value in configured)
        if isinstance(configured, list)
        else (str(entry.get("source") or "").strip(),)
    )
    expected = ALLOWED_SOURCES.get(section)
    if not expected or sources != expected:
        blockers.append(f"{section}:source")
        return
    for source in sources:
        candidate = (repository_root / source).resolve()
        try:
            candidate.relative_to(repository_root)
        except ValueError:
            blockers.append(f"{section}:source")
            return
        if not candidate.is_file():
            blockers.append(f"{section}:source")
            return


def _validate_real_model_evidence(
    entry: dict[str, Any],
    *,
    section: str,
    repository_root: Path,
    blockers: list[str],
    required: bool,
) -> None:
    if not required and section != "conditional_realtime:realtime_pcm":
        return
    if entry.get("kind") != "real_hardware":
        blockers.append(f"{section}:kind")
    for field in ("model_revision", "runtime_version"):
        if not str(entry.get(field) or "").strip():
            blockers.append(f"{section}:{field}")
    manifest_revision = str(entry.get("model_revision") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", manifest_revision):
        blockers.append(f"{section}:model_revision")
    source = str(entry.get("source") or "").strip()
    if not source.endswith(".json"):
        blockers.append(f"{section}:evidence")
        return
    path = (repository_root / source).resolve()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        blockers.append(f"{section}:evidence")
        return
    digest = str(entry.get("source_sha256") or "").strip()
    if len(digest) != 64 or digest != sha256(path.read_bytes()).hexdigest():
        blockers.append(f"{section}:source_sha256")
    model = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    runtime = payload.get("runtime") if isinstance(payload.get("runtime"), dict) else {}
    evidence_revision = str(
        model.get("revision")
        or payload.get("model_revision")
        or runtime.get("model_revision")
        or ""
    )
    evidence_runtime = str(
        payload.get("runtime_version") or runtime.get("runtime_version") or ""
    )
    if not evidence_runtime and runtime.get("name") and runtime.get("version"):
        evidence_runtime = f"{runtime['name']}=={runtime['version']}"
    if not evidence_runtime and runtime.get("mlx_audio_plus"):
        evidence_runtime = f"mlx-audio-plus=={runtime['mlx_audio_plus']}"
    if manifest_revision != evidence_revision:
        blockers.append(f"{section}:model_revision_mismatch")
    if str(entry.get("runtime_version") or "") != evidence_runtime:
        blockers.append(f"{section}:runtime_version_mismatch")
    if entry.get("status") != "passed":
        return
    if section == "required_capabilities:cosyvoice_offline":
        from .cosyvoice3_hardware_gate import evaluate_hardware_gate

        passed = evaluate_hardware_gate(payload).passed
    elif section == "conditional_realtime:realtime_pcm":
        from .cosyvoice3_realtime import evaluate_realtime_gate

        passed = evaluate_realtime_gate(payload).passed
    elif section == "required_capabilities:qwen_voice_design":
        passed = not evaluate_qwen_voice_design_evidence(payload)
    elif section == "required_capabilities:longform_tts":
        passed = not evaluate_longform_tts_evidence(payload)
    else:
        passed = payload.get("status") == "passed"
    if not passed:
        blockers.append(f"{section}:verdict")


if __name__ == "__main__":
    raise SystemExit(main())
