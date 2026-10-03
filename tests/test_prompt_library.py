from pathlib import Path

from sovoice.analysis_processing import load_analysis_templates

from test_web_api import get_json, running_server


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_prompt_library_exposes_only_three_focused_templates(tmp_path: Path) -> None:
    with running_server(PROJECT_ROOT, tmp_path / "workspace") as (host, port):
        status, payload = get_json(host, port, "/api/prompt-presets")

    assert status == 200
    assert payload["selectedPromptId"] == "retelling"
    assert [item["id"] for item in payload["promptPresets"]] == [
        "retelling",
        "bibigpt",
        "chapter",
    ]

    prompts = {item["id"]: item["content"] for item in payload["promptPresets"]}
    assert "像一个靠谱朋友的转述" in prompts["retelling"]
    assert "普通摘要不输出时间戳" in prompts["bibigpt"]
    assert "【时间戳】" not in prompts["bibigpt"]
    assert "完整覆盖" in prompts["chapter"]
    assert "### 亮点" not in prompts["chapter"]
    assert "### 思考" not in prompts["chapter"]
    assert "### 术语解释" not in prompts["chapter"]


def test_legacy_templates_are_separately_archived_and_categories_still_load() -> None:
    archive = PROJECT_ROOT / "templates" / "archive"
    category_files = sorted((archive / "categories").glob("*.md"))
    general_files = sorted((archive / "general").glob("*.md"))

    assert [path.name[:2] for path in category_files] == [
        f"{template_id:02d}" for template_id in range(1, 12)
    ]
    assert len(general_files) == 10
    assert any(path.name == "questions.default.md" for path in general_files)
    assert not any(path.name[:2].isdigit() for path in general_files)

    templates = load_analysis_templates(
        PROJECT_ROOT,
        multi_media=True,
        unattended=False,
    )
    assert [template.template_id for template in templates] == [
        f"{template_id:02d}" for template_id in range(1, 12)
    ]
