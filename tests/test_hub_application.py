from pathlib import Path

import pytest

from sovoice.config import load_config
from sovoice.hub_application import HubApplication
from sovoice.media_workflow import MediaStore

from test_analysis_workflow import analysis_base_dir


def test_summary_can_be_requested_without_http(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    store = MediaStore(tmp_path / "workspace")
    store.register_worker(
        "transcribe-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-asr"},
        slots={"transcribe": 1},
    )
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/hub-application-summary"
    )
    lease = store.claim_work("transcribe-worker")
    assert lease is not None
    store.complete_transcribe(
        "transcribe-worker",
        str(lease["lease_id"]),
        "第一条事实。",
        "1\n00:00:00,000 --> 00:00:01,000\n第一条事实。\n",
        media_duration_seconds=1,
    )

    application = HubApplication(
        base_dir=base_dir,
        config=load_config(base_dir),
        media_store=store,
    )
    with pytest.raises(ValueError):
        application.request_summary(
            str(media["media_id"]),
            provider="",
            model="",
        )

    application.config.analysis.classification.provider = "missing-provider"
    result = application.request_summary(str(media["media_id"]))

    assert result.reused is False
    assert result.target["kind"] == "summarize"
    assert result.target["summary_kind"] == "retelling"
    assert result.target["status"] == "queued"
    detail = store.media_detail(str(media["media_id"]))
    assert detail["classifications"] == []
    run = detail["analysis_runs"][-1]
    assert run["provider"] == "test_api"
    assert run["model"]
    assert run["template_id"] == "retelling"


def test_media_can_be_submitted_without_http(tmp_path: Path) -> None:
    base_dir = analysis_base_dir(tmp_path)
    application = HubApplication(
        base_dir=base_dir,
        config=load_config(base_dir),
        media_store=MediaStore(tmp_path / "workspace"),
    )

    result = application.submit_media(
        "https://youtu.be/hub-application-submit",
        discovery={"kind": "manual", "id": "test", "label": "Test"},
    )

    assert result.reused is False
    assert result.media["content_id"] == "hub-application-submit"
    assert result.target["kind"] == "transcribe"

