from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from typing import Any

from .analysis_processing import AnalysisTemplate
from .config import AnalysisAutomationConfig

DIRECT_SUMMARY_TEMPLATE_IDS = {
    "retelling": "retelling",
    "standard": "bibigpt",
    "chapter": "chapter",
}


def validate_summary_automation(automation: AnalysisAutomationConfig) -> None:
    kinds = automation.summary_kinds
    if not isinstance(kinds, list) or not all(isinstance(kind, str) for kind in kinds):
        raise ValueError("自动摘要类型必须是列表")
    if len(kinds) != len(set(kinds)):
        raise ValueError("自动摘要类型不能重复")
    if automation.retelling_enabled and not kinds:
        raise ValueError("请至少选择一种自动摘要")
    if any(kind not in DIRECT_SUMMARY_TEMPLATE_IDS for kind in kinds):
        raise ValueError("所选自动摘要类型不存在")


def direct_summary_template(base_dir: Path, summary_kind: str) -> AnalysisTemplate:
    template_id = DIRECT_SUMMARY_TEMPLATE_IDS[summary_kind]
    preset = next(
        (
            item
            for item in load_prompt_presets(base_dir)["promptPresets"]
            if item["id"] == template_id
        ),
        None,
    )
    if preset is None:
        raise FileNotFoundError(f"{summary_kind} summary template is not configured")
    content = str(preset["content"])
    digest = sha256(content.encode("utf-8")).hexdigest()
    return AnalysisTemplate(
        template_id=template_id,
        content_type=summary_kind,
        version=f"v1-{digest[:16]}",
        name=str(preset["name"]),
        content=content,
    )


def load_prompt_presets(base_dir: Path) -> dict[str, Any]:
    templates_dir = base_dir / "templates"
    prompts = [_prompt_from_markdown(path) for path in sorted(templates_dir.glob("*.md"))]
    prompts = [item for item in prompts if item is not None]
    prompts.sort(key=lambda item: (item["order"], item["name"].lower(), item["id"]))
    prompt_presets = [
        {
            "id": item["id"],
            "name": item["name"],
            "content": item["content"],
            "source": item["source"],
        }
        for item in prompts
    ]
    selected = prompt_presets[0]["id"] if prompt_presets else ""
    return {
        "selectedPromptId": selected,
        "promptPresets": prompt_presets,
    }


def _prompt_from_markdown(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
    except Exception:
        return None
    content, metadata = _split_front_matter(raw)
    content = content.strip()
    if not content:
        return None
    name = str(metadata.get("name") or path.stem).strip() or path.stem
    return {
        "id": path.stem,
        "name": name,
        "content": content,
        "order": _parse_order(metadata.get("order")),
        "source": f"templates/{path.name}",
    }


def _split_front_matter(text: str) -> tuple[str, dict[str, str]]:
    lines = str(text or "").splitlines()
    if not lines or lines[0].strip() != "---":
        return text, {}

    metadata: dict[str, str] = {}
    for idx, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            return "\n".join(lines[idx + 1 :]), metadata
        key, sep, value = line.partition(":")
        if sep:
            metadata[key.strip().lower()] = value.strip().strip("\"'")
    return text, {}


def _parse_order(value: str | None) -> float:
    if value is None or str(value).strip() == "":
        return 1000.0
    try:
        return float(value)
    except ValueError:
        return 1000.0
