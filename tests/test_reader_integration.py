from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import shutil
import sqlite3
from threading import Event, Lock

import pytest

import sovoice.access_control as access_control
import sovoice.media_workflow as media_workflow
from sovoice.analysis_processing import load_analysis_templates

from test_access_control_api import (
    local_headers,
    proxy_headers,
    request_json,
    service_headers,
)
from test_analysis_workflow import complete_media, valid_summary
from test_media_workflow_api import worker_descriptor
from test_web_api import make_base_dir, running_server


def _base_dir(tmp_path: Path) -> Path:
    base_dir = make_base_dir(tmp_path)
    project_templates = (
        Path(__file__).resolve().parents[1] / "templates" / "archive" / "categories"
    )
    for path in project_templates.glob("*.md"):
        if path.name[:2].isdigit():
            shutil.copy2(path, base_dir / "templates" / path.name)
    (base_dir / "config.toml").write_text(
        """
[analysis.classification]
platform = "local_api"
provider = "test_api"
model = "test-analysis-model"

[analysis.summary]
platform = "local_api"
provider = "test_api"
model = "test-analysis-model"

[analysis.providers.test_api]
kind = "openai_compatible"
endpoint = "http://127.0.0.1:11434/v1/chat/completions"
models = ["test-analysis-model"]
text_egress = false
""".strip()
        + "\n",
        encoding="utf-8",
    )
    return base_dir


def _reader(host: str, port: int, name: str = "RSS Reader") -> tuple[str, str]:
    status, created, _ = request_json(
        host,
        port,
        "POST",
        "/api/identities",
        {"name": name, "role": "reader"},
        headers=local_headers(host, port),
    )
    assert status == 201, created
    return (
        str(created["identity"]["identity_id"]),
        str(created["credential"]),
    )


def _submit(
    host: str,
    port: int,
    token: str,
    *,
    external_item_id: str,
    url: str,
    action: str,
    metadata: dict[str, object] | None = None,
) -> tuple[int, dict[str, object]]:
    status, payload, _ = request_json(
        host,
        port,
        "POST",
        "/api/reader/associations",
        {
            "external_item_id": external_item_id,
            "url": url,
            "action": action,
            "metadata": metadata or {},
        },
        headers=service_headers(token),
    )
    return status, payload


def _complete_requested_summary(host: str, port: int, worker_id: str) -> None:
    status, claimed, _ = request_json(
        host, port, "POST", f"/api/workers/{worker_id}/leases/claim", {}
    )
    assert status == 200, claimed
    generation_lease = claimed["lease"]
    if generation_lease["kind"] == "analysis_route":
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/{worker_id}/leases/{generation_lease['lease_id']}/complete",
            {"route_output": "04", "execution_ms": 1},
        )
        assert status == 200, completed
        status, claimed, _ = request_json(
            host, port, "POST", f"/api/workers/{worker_id}/leases/claim", {}
        )
        assert status == 200, claimed
        generation_lease = claimed["lease"]
    assert generation_lease["kind"] == "analysis_generate"
    status, completed, _ = request_json(
        host,
        port,
        "POST",
        f"/api/workers/{worker_id}/leases/{generation_lease['lease_id']}/complete",
        {"analysis_result": valid_summary(), "execution_ms": 1},
    )
    assert status == 200, completed


def _fail_transcribe_source_unavailable(
    host: str,
    port: int,
    worker_id: str,
    message: str,
) -> None:
    status, claimed, _ = request_json(
        host, port, "POST", f"/api/workers/{worker_id}/leases/claim", {}
    )
    assert status == 200, claimed
    lease = claimed["lease"]
    assert lease["kind"] == "transcribe"
    status, failed, _ = request_json(
        host,
        port,
        "POST",
        f"/api/workers/{worker_id}/leases/{lease['lease_id']}/fail",
        {
            "error_code": "source_unavailable",
            "message": message,
            "retryable": True,
        },
    )
    assert status == 200, failed


def test_reader_association_input_has_one_domain_normalizer() -> None:
    request = access_control.normalize_reader_association_input(
        " feed/item-1 ",
        " SUMMARIZE ",
        {"title": "Reader title", "creator": None},
    )

    assert request.external_item_id == "feed/item-1"
    assert request.action == "summarize"
    assert request.metadata == {"title": "Reader title", "creator": None}
    with pytest.raises(ValueError, match="action must be"):
        access_control.normalize_reader_association_input("item", "translate", {})
    with pytest.raises(ValueError, match="metadata values must be strings"):
        access_control.normalize_reader_association_input(
            "item", "transcribe", {"title": 1}
        )


def test_reader_reservation_returns_only_the_effective_action(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    media_store = media_workflow.MediaStore(workspace)
    access_store = access_control.AccessStore(workspace / "media.sqlite3")
    reader, _ = access_store.create_identity("RSS Reader", "reader")
    media, _, _ = media_store.get_or_create_transcribe_target(
        "https://youtu.be/reader-reservation-command"
    )
    request = access_control.normalize_reader_association_input(
        "reservation-item",
        "transcribe",
        {"title": "Reserved item"},
    )
    normalized_url = str(media["normalized_url"])

    reserved = access_store.reserve_reader_association(
        str(reader["identity_id"]),
        normalized_url,
        request,
    )
    association, created = access_store.finalize_reader_association(
        str(reader["identity_id"]),
        request.external_item_id,
        normalized_url,
        str(media["media_id"]),
    )

    assert reserved == "transcribe"
    assert created is True
    assert association["external_item_id"] == "reservation-item"
    assert association["media_id"] == media["media_id"]


def test_reader_summarize_validates_templates_before_creating_media(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    (base_dir / "templates" / "retelling.md").unlink()

    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, rejected = _submit(
            host,
            port,
            reader_token,
            external_item_id="missing-template-item",
            url="https://youtu.be/reader-missing-template",
            action="summarize",
        )
        assert status == 400, rejected
        assert rejected["error"] == "bad_request"

        status, inbox, _ = request_json(
            host,
            port,
            "GET",
            "/api/media",
            None,
            headers=local_headers(host, port),
        )
        assert status == 200, inbox
        assert inbox == {"media": []}


def test_reader_submission_is_idempotent_and_reuses_media_across_items(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        first_identity, first_token = _reader(host, port, "Reader A")
        second_identity, second_token = _reader(host, port, "Reader B")
        url = "https://youtu.be/reader-shared"

        status, first = _submit(
            host,
            port,
            first_token,
            external_item_id="feed/item-1",
            url=url,
            action="transcribe",
            metadata={"title": "Reader title", "creator": "Reader author"},
        )
        assert status == 201, first
        association = first["association"]
        media_id = str(first["media"]["media_id"])
        assert association["identity_id"] == first_identity
        assert association["action"] == "transcribe"
        assert first["target"]["kind"] == "transcribe"
        assert first["poll_url"].endswith("/feed%2Fitem-1/result")
        assert first["detail_url"] == f"/?media_id={media_id}"
        assert first["open_url"] == first["detail_url"]
        assert first["should_open"] is True
        detail_calls = 0
        original_media_detail = media_workflow.MediaStore.media_detail

        def counted_media_detail(
            store: media_workflow.MediaStore, media_id: str
        ) -> dict[str, object]:
            nonlocal detail_calls
            detail_calls += 1
            return original_media_detail(store, media_id)

        monkeypatch.setattr(
            media_workflow.MediaStore,
            "media_detail",
            counted_media_detail,
        )
        status, initial_poll, _ = request_json(
            host,
            port,
            "GET",
            str(first["poll_url"]),
            headers=proxy_headers(token=first_token),
        )
        assert status == 200, initial_poll
        assert initial_poll["association"]["association_id"] == association[
            "association_id"
        ]
        assert detail_calls == 1
        monkeypatch.setattr(
            media_workflow.MediaStore,
            "media_detail",
            original_media_detail,
        )

        status, repeated = _submit(
            host,
            port,
            first_token,
            external_item_id="feed/item-1",
            url="https://www.youtube.com/watch?v=reader-shared&utm_source=rss",
            action="transcribe",
            metadata={"title": "Reader title", "creator": "Reader author"},
        )
        assert status == 200, repeated
        assert repeated["association"]["association_id"] == association["association_id"]
        assert repeated["media"]["media_id"] == media_id

        status, expanded = _submit(
            host,
            port,
            first_token,
            external_item_id="feed/item-1",
            url=url,
            action="summarize",
        )
        assert status == 200, expanded
        assert expanded["association"]["association_id"] == association["association_id"]
        assert expanded["association"]["action"] == "summarize"
        assert expanded["target"]["status"] == "waiting_transcript"

        status, second = _submit(
            host,
            port,
            second_token,
            external_item_id="another-item",
            url=url,
            action="transcribe",
        )
        assert status == 201, second
        assert second["association"]["identity_id"] == second_identity
        assert second["association"]["association_id"] != association["association_id"]
        assert second["media"]["media_id"] == media_id

        status, conflict = _submit(
            host,
            port,
            first_token,
            external_item_id="feed/item-1",
            url="https://youtu.be/different-video",
            action="transcribe",
        )
        assert status == 409
        assert conflict["error"] == "reader_association_conflict"


def test_reader_result_uses_a_least_privilege_media_projection(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, first_token = _reader(host, port, "Reader A")
        _, second_token = _reader(host, port, "Reader B")
        url = "https://youtu.be/reader-safe-projection"
        status, first = _submit(
            host,
            port,
            first_token,
            external_item_id="reader-a-private-item",
            url=url,
            action="transcribe",
        )
        assert status == 201, first
        status, second = _submit(
            host,
            port,
            second_token,
            external_item_id="reader-b-private-item",
            url=url,
            action="transcribe",
        )
        assert status == 201, second

        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/reader-a-private-item/result",
            headers=proxy_headers(token=first_token),
        )
        assert status == 200, polled
        assert set(polled["media"]) == {
            "media_id",
            "platform",
            "content_id",
            "normalized_url",
            "title",
            "creator",
            "published_at",
            "source_availability",
            "status",
            "created_at",
            "updated_at",
        }
        assert "reader-b-private-item" not in str(polled)
        for private_field in (
            "discoveries",
            "relay_session_id",
            "relay_filename",
            "local_file_path",
            "local_file_sha256",
            "bound_worker_id",
            "retired_to_media_id",
        ):
            assert private_field not in polled["media"]


def test_reader_concurrent_different_urls_do_not_create_orphan_media(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    original_create = media_workflow.MediaStore.get_or_create_transcribe_target
    competing_request_started = Event()
    calls_lock = Lock()
    calls = 0

    def widen_pre_reservation_race(
        store: media_workflow.MediaStore,
        url: str,
        **kwargs: object,
    ) -> tuple[dict[str, object], dict[str, object], bool]:
        nonlocal calls
        with calls_lock:
            calls += 1
            if calls == 2:
                competing_request_started.set()
        competing_request_started.wait(timeout=1)
        return original_create(store, url, **kwargs)

    monkeypatch.setattr(
        media_workflow.MediaStore,
        "get_or_create_transcribe_target",
        widen_pre_reservation_race,
    )
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        with ThreadPoolExecutor(max_workers=2) as executor:
            submissions = [
                executor.submit(
                    _submit,
                    host,
                    port,
                    reader_token,
                    external_item_id="concurrent-item",
                    url=url,
                    action="transcribe",
                )
                for url in (
                    "https://youtu.be/reader-race-first",
                    "https://youtu.be/reader-race-second",
                )
            ]
            results = [submission.result() for submission in submissions]

        assert sorted(status for status, _ in results) == [201, 409]
        status, inbox, _ = request_json(
            host,
            port,
            "GET",
            "/api/media",
            None,
            headers=local_headers(host, port),
        )
        assert status == 200, inbox
        assert len(inbox["media"]) == 1
        assert len(inbox["media"][0]["discoveries"]) == 1


def test_reader_concurrent_same_url_is_idempotent(tmp_path: Path) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        with ThreadPoolExecutor(max_workers=2) as executor:
            submissions = [
                executor.submit(
                    _submit,
                    host,
                    port,
                    reader_token,
                    external_item_id="same-url-item",
                    url="https://youtu.be/reader-race-same",
                    action="transcribe",
                )
                for _ in range(2)
            ]
            results = [submission.result() for submission in submissions]

        assert sorted(status for status, _ in results) == [200, 201]
        association_ids = {
            str(payload["association"]["association_id"])
            for _, payload in results
        }
        assert len(association_ids) == 1
        status, inbox, _ = request_json(
            host,
            port,
            "GET",
            "/api/media",
            None,
            headers=local_headers(host, port),
        )
        assert status == 200, inbox
        assert len(inbox["media"]) == 1
        assert len(inbox["media"][0]["discoveries"]) == 1


def test_reader_retry_finalizes_a_reserved_association_without_duplicate_media(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    original_finalize = access_control.AccessStore.finalize_reader_association
    failed_once = False

    def fail_first_finalize(
        store: access_control.AccessStore,
        identity_id: str,
        external_item_id: str,
        normalized_url: str,
        media_id: str,
    ) -> tuple[dict[str, object], bool]:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise sqlite3.OperationalError("database is busy")
        return original_finalize(
            store,
            identity_id,
            external_item_id,
            normalized_url,
            media_id,
        )

    monkeypatch.setattr(
        access_control.AccessStore,
        "finalize_reader_association",
        fail_first_finalize,
    )
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        first_status, failed = _submit(
            host,
            port,
            reader_token,
            external_item_id="reserved-retry-item",
            url="https://youtu.be/reader-reserved-retry",
            action="transcribe",
        )
        assert first_status == 503, failed

        retry_status, completed = _submit(
            host,
            port,
            reader_token,
            external_item_id="reserved-retry-item",
            url="https://youtu.be/reader-reserved-retry",
            action="transcribe",
        )
        assert retry_status == 201, completed
        status, inbox, _ = request_json(
            host,
            port,
            "GET",
            "/api/media",
            None,
            headers=local_headers(host, port),
        )
        assert status == 200, inbox
        assert len(inbox["media"]) == 1
        assert len(inbox["media"][0]["discoveries"]) == 1


def test_reader_retry_uses_the_effective_reserved_summary_action(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    original_create = media_workflow.MediaStore.get_or_create_transcribe_target
    failed_once = False

    def fail_first_create(
        store: media_workflow.MediaStore,
        url: str,
        **kwargs: object,
    ) -> tuple[dict[str, object], dict[str, object], bool]:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise sqlite3.OperationalError("database is busy")
        return original_create(store, url, **kwargs)

    monkeypatch.setattr(
        media_workflow.MediaStore,
        "get_or_create_transcribe_target",
        fail_first_create,
    )
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        first_status, failed = _submit(
            host,
            port,
            reader_token,
            external_item_id="reserved-summary-retry",
            url="https://youtu.be/reader-reserved-summary",
            action="summarize",
        )
        assert first_status == 503, failed

        retry_status, completed = _submit(
            host,
            port,
            reader_token,
            external_item_id="reserved-summary-retry",
            url="https://youtu.be/reader-reserved-summary",
            action="transcribe",
        )
        assert retry_status == 201, completed
        assert completed["association"]["action"] == "summarize"
        assert completed["target"]["kind"] == "summarize"
        assert completed["target"]["status"] == "waiting_transcript"


def test_reader_invalid_metadata_does_not_reserve_the_external_item(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, rejected = _submit(
            host,
            port,
            reader_token,
            external_item_id="correctable-reader-item",
            url="https://youtu.be/reader-invalid-metadata",
            action="transcribe",
            metadata={"published_at": "not-an-iso-timestamp"},
        )
        assert status == 400, rejected

        status, corrected = _submit(
            host,
            port,
            reader_token,
            external_item_id="correctable-reader-item",
            url="https://youtu.be/reader-corrected-metadata",
            action="transcribe",
            metadata={"published_at": "2026-07-13T08:30:00Z"},
        )
        assert status == 201, corrected
        assert corrected["media"]["content_id"] == "reader-corrected-metadata"


def test_media_delete_is_blocked_until_reader_association_is_removed(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="delete-guard-item",
            url="https://youtu.be/reader-delete-guard",
            action="transcribe",
        )
        assert status == 201, submitted
        media_id = str(submitted["media"]["media_id"])

        with pytest.raises(
            media_workflow.LeaseConflictError,
            match="Reader associations",
        ):
            media_workflow.MediaStore(workspace).delete_media(media_id)

        status, blocked, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/media/{media_id}",
            None,
            headers=local_headers(host, port),
        )
        assert status == 409, blocked
        assert blocked["error"] == "media_conflict"
        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/delete-guard-item/result",
            None,
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, polled

        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            "/api/reader/associations/delete-guard-item",
            None,
            headers=service_headers(reader_token),
        )
        assert status == 200, deleted
        status, deleted_media, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/media/{media_id}",
            None,
            headers=local_headers(host, port),
        )
        assert status == 200, deleted_media

        status, recreated = _submit(
            host,
            port,
            reader_token,
            external_item_id="delete-guard-item",
            url="https://youtu.be/reader-delete-guard-new",
            action="transcribe",
        )
        assert status == 201, recreated


def test_reader_delete_rolls_back_and_can_retry_when_discovery_cleanup_fails(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    external_item_id = "atomic-delete-item"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id=external_item_id,
            url="https://youtu.be/reader-atomic-delete",
            action="transcribe",
        )
        assert status == 201, submitted
        media_id = str(submitted["media"]["media_id"])

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                """
                CREATE TRIGGER fail_reader_discovery_delete
                BEFORE DELETE ON media_discoveries
                WHEN OLD.source_kind = 'reader'
                BEGIN
                    SELECT RAISE(ABORT, 'forced Reader discovery cleanup failure');
                END
                """
            )

        status, failed, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/reader/associations/{external_item_id}",
            None,
            headers=service_headers(reader_token),
        )
        assert status == 503, failed
        assert failed["error"] == "reader_association_unavailable"
        status, preserved, _ = request_json(
            host,
            port,
            "GET",
            f"/api/reader/associations/{external_item_id}/result",
            None,
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, preserved
        assert preserved["association"]["media_id"] == media_id

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute("DROP TRIGGER fail_reader_discovery_delete")

        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/reader/associations/{external_item_id}",
            None,
            headers=service_headers(reader_token),
        )
        assert status == 200, deleted
        status, detail, _ = request_json(
            host,
            port,
            "GET",
            f"/api/media/{media_id}",
            None,
            headers=local_headers(host, port),
        )
        assert status == 200, detail
        assert not any(
            discovery["kind"] == "reader"
            for discovery in detail["media"]["discoveries"]
        )

        status, recreated = _submit(
            host,
            port,
            reader_token,
            external_item_id=external_item_id,
            url="https://youtu.be/reader-atomic-delete-recreated",
            action="transcribe",
        )
        assert status == 201, recreated
        assert recreated["media"]["media_id"] != media_id


def test_reader_poll_keeps_transcript_version_and_artifacts_on_one_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    first_transcript = "first transcript\n"
    first_srt = "1\n00:00:00,000 --> 00:00:01,000\nfirst transcript\n"
    second_transcript = "second transcript\n"
    second_srt = "1\n00:00:00,000 --> 00:00:01,000\nsecond transcript\n"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="snapshot-item",
            url="https://youtu.be/reader-snapshot",
            action="transcribe",
        )
        assert status == 201, submitted
        media_id = str(submitted["media"]["media_id"])
        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            worker_descriptor("snapshot-worker"),
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host, port, "POST", "/api/workers/snapshot-worker/leases/claim", {}
        )
        first_lease = claimed["lease"]
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/snapshot-worker/leases/{first_lease['lease_id']}/complete",
            {
                "main_transcript": first_transcript,
                "srt": first_srt,
                "media_duration_seconds": 1.0,
            },
        )
        assert status == 200, completed
        status, retry, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
            headers=local_headers(host, port),
        )
        assert status == 202, retry
        status, claimed, _ = request_json(
            host, port, "POST", "/api/workers/snapshot-worker/leases/claim", {}
        )
        second_lease = claimed["lease"]

        original_media_detail = media_workflow.MediaStore.media_detail
        completed_during_poll = False

        def complete_retranscription_after_snapshot(
            store: media_workflow.MediaStore, requested_media_id: str
        ) -> dict[str, object]:
            nonlocal completed_during_poll
            detail = original_media_detail(store, requested_media_id)
            if requested_media_id == media_id and not completed_during_poll:
                completed_during_poll = True
                completion_status, completion, _ = request_json(
                    host,
                    port,
                    "POST",
                    (
                        "/api/workers/snapshot-worker/leases/"
                        f"{second_lease['lease_id']}/complete"
                    ),
                    {
                        "main_transcript": second_transcript,
                        "srt": second_srt,
                        "media_duration_seconds": 1.0,
                    },
                )
                assert completion_status == 200, completion
            return detail

        monkeypatch.setattr(
            media_workflow.MediaStore,
            "media_detail",
            complete_retranscription_after_snapshot,
        )
        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/snapshot-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, polled
        assert completed_during_poll is True
        assert polled["result"]["versions"]["transcript"]["version"] == 1
        assert polled["result"]["outputs"]["main_transcript"] == first_transcript
        assert polled["result"]["outputs"]["srt"] == first_srt


def test_reader_summary_poll_keeps_the_summary_bound_transcript_after_retranscription(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    url = "https://youtu.be/reader-summary-version"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        media_id = complete_media(host, port, url=url)
        status, requested, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/summarize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 202, requested
        _complete_requested_summary(host, port, "analysis-worker")
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="summary-version-item",
            url=url,
            action="summarize",
        )
        assert status == 201, submitted
        original_text = submitted["result"]["outputs"]["main_transcript"]
        original_srt = submitted["result"]["outputs"]["srt"]
        summary_version_id = submitted["result"]["versions"]["summary"][
            "transcript_version_id"
        ]

        status, retried, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
            headers=local_headers(host, port),
        )
        assert status == 202, retried
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        assert status == 200, claimed
        lease = claimed["lease"]
        assert lease["kind"] == "transcribe"
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/analysis-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "replacement transcript\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:01,000\n"
                    "replacement transcript\n"
                ),
                "media_duration_seconds": 1.0,
            },
        )
        assert status == 200, completed

        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/summary-version-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, polled
        assert polled["result"]["versions"]["transcript"]["version_id"] == (
            summary_version_id
        )
        assert polled["result"]["versions"]["transcript"]["version"] == 1
        assert polled["result"]["outputs"]["main_transcript"] == original_text
        assert polled["result"]["outputs"]["srt"] == original_srt


def test_reader_summarize_waits_for_transcript_then_polls_complete_result(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="summary-item",
            url="https://youtu.be/reader-summary",
            action="summarize",
            metadata={"title": "需要总结的视频"},
        )
        assert status == 201, submitted
        media_id = str(submitted["media"]["media_id"])
        assert submitted["association"]["action"] == "summarize"
        assert submitted["target"]["kind"] == "summarize"
        assert submitted["target"]["status"] == "waiting_transcript"
        assert submitted["result"]["outputs"] == {}

        descriptor = worker_descriptor(
            "reader-worker", capabilities=["transcribe", "analysis"]
        )
        status, registered, _ = request_json(
            host, port, "POST", "/api/workers/register", descriptor
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host, port, "POST", "/api/workers/reader-worker/leases/claim", {}
        )
        assert status == 200
        transcribe_lease = claimed["lease"]
        assert transcribe_lease["kind"] == "transcribe"
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/reader-worker/leases/{transcribe_lease['lease_id']}/complete",
            {
                "main_transcript": "第一条事实。\n这是最后结论。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n第一条事实。\n\n"
                    "2\n00:00:02,000 --> 00:00:04,000\n这是最后结论。\n"
                ),
                "media_duration_seconds": 4.0,
            },
        )
        assert status == 200, completed

        status, claimed, _ = request_json(
            host, port, "POST", "/api/workers/reader-worker/leases/claim", {}
        )
        generation_lease = claimed["lease"]
        assert generation_lease["kind"] == "analysis_generate"
        assert generation_lease["summary_kind"] == "retelling"
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/reader-worker/leases/{generation_lease['lease_id']}/complete",
            {
                "analysis_result": {"markdown": "读者摘要【00:00】。"},
                "execution_ms": 1,
            },
        )
        assert status == 200

        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/summary-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, polled
        result = polled["result"]
        assert result["media_id"] == media_id
        assert result["target"]["status"] == "completed"
        assert result["source_status"] == "available"
        assert result["outputs"]["main_transcript"] == "第一条事实。\n这是最后结论。\n"
        assert result["outputs"]["srt"].startswith("1\n00:00:00,000")
        assert result["outputs"]["summary"]["title"] == "中文总结"
        assert result["outputs"]["summary"]["summary_kind"] == "retelling"
        assert "claims" not in result["outputs"]["summary"]
        assert "citations" not in result["outputs"]
        assert result["versions"]["transcript"]["version"] == 1
        assert result["versions"]["summary"]["version"] == 1
        assert result["version_updated_at"]
        assert polled["should_open"] is False
        assert polled["open_url"] == f"/?media_id={media_id}"

        status, immediate = _submit(
            host,
            port,
            reader_token,
            external_item_id="summary-item",
            url="https://youtu.be/reader-summary",
            action="summarize",
        )
        assert status == 200
        assert immediate["result"]["outputs"]["summary"]["title"] == "中文总结"
        assert immediate["result"]["version_updated_at"] == result[
            "version_updated_at"
        ]
        assert immediate["should_open"] is False

        status, reused_result = _submit(
            host,
            port,
            reader_token,
            external_item_id="summary-item-copy",
            url="https://www.youtube.com/watch?v=reader-summary",
            action="summarize",
        )
        assert status == 201
        assert reused_result["media"]["media_id"] == media_id
        assert reused_result["association"]["association_id"] != immediate["association"][
            "association_id"
        ]
        assert reused_result["target"]["status"] == "completed"
        assert reused_result["result"]["outputs"]["summary"]["title"] == "中文总结"
        assert reused_result["should_open"] is False


def test_reader_reuses_current_summary_after_later_reanalysis_failure(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    url = "https://youtu.be/reader-existing-summary"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        media_id = complete_media(host, port, url=url)
        status, requested, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/summarize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 202, requested
        _complete_requested_summary(host, port, "analysis-worker")

        status, requested, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/summarize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 202, requested
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/analysis-worker/leases/claim",
            {},
        )
        failed_lease = claimed["lease"]
        assert failed_lease["kind"] == "analysis_generate"
        status, failed, _ = request_json(
            host,
            port,
            "POST",
            (
                "/api/workers/analysis-worker/leases/"
                f"{failed_lease['lease_id']}/fail"
            ),
            {
                "error_code": "analysis_failed",
                "message": "later reanalysis failed",
                "retryable": True,
            },
        )
        assert status == 200, failed
        assert len(failed["analysis_runs"]) == 2
        assert failed["targets"][1]["status"] == "failed"
        assert failed["summaries"][0]["is_current"] is True

        store = media_workflow.MediaStore(workspace)
        assert store.ensure_reader_summary(
            media_id,
            lambda: load_analysis_templates(base_dir),
        ) is None
        for path in (base_dir / "templates").glob("*.md"):
            if path.name[:2].isdigit():
                path.unlink()

        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="existing-summary-item",
            url=url,
            action="summarize",
        )
        assert status == 201, submitted
        assert submitted["media"]["media_id"] == media_id
        assert submitted["result"]["outputs"]["summary"]["title"] == "中文总结"
        assert submitted["should_open"] is False
        status, detail, _ = request_json(
            host,
            port,
            "GET",
            f"/api/media/{media_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, detail
        assert len(detail["analysis_runs"]) == 2
        assert detail["targets"][1]["status"] == "failed"


def test_reader_source_unavailable_before_transcript_restores_same_association(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    url = "https://youtu.be/reader-source-restores"
    metadata = {
        "title": "Reader retained title",
        "creator": "Reader retained creator",
        "published_at": "2026-07-01T08:00:00+00:00",
    }
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="source-restores-item",
            url=url,
            action="summarize",
            metadata=metadata,
        )
        assert status == 201, submitted
        association_id = str(submitted["association"]["association_id"])
        media_id = str(submitted["media"]["media_id"])
        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            worker_descriptor(
                "source-restores-worker", capabilities=["transcribe", "analysis"]
            ),
        )
        assert status == 200, registered
        _fail_transcribe_source_unavailable(
            host,
            port,
            "source-restores-worker",
            "platform returned 404",
        )

        status, unavailable, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/source-restores-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, unavailable
        assert unavailable["association"]["association_id"] == association_id
        assert unavailable["association"]["metadata"] == metadata
        assert unavailable["media"]["media_id"] == media_id
        assert unavailable["media"]["title"] == metadata["title"]
        assert unavailable["result"]["source_status"] == "unavailable"
        assert unavailable["result"]["versions"] == {
            "transcript": None,
            "summary": None,
        }
        assert unavailable["result"]["outputs"] == {}
        assert unavailable["target"]["status"] == "waiting_transcript"

        status, rediscovered, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {"url": url, "metadata": {"source_availability": "available"}},
            headers=local_headers(host, port),
        )
        assert status == 200, rediscovered
        assert rediscovered["media"]["media_id"] == media_id
        status, retried, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/retry",
            {},
            headers=local_headers(host, port),
        )
        assert status == 202, retried
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/source-restores-worker/leases/claim",
            {},
        )
        restored_lease = claimed["lease"]
        assert restored_lease["kind"] == "transcribe"
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            (
                "/api/workers/source-restores-worker/leases/"
                f"{restored_lease['lease_id']}/complete"
            ),
            {
                "main_transcript": "第一条事实。\n这是最后结论。\n",
                "srt": (
                    "1\n00:00:00,000 --> 00:00:02,000\n第一条事实。\n\n"
                    "2\n00:00:02,000 --> 00:00:04,000\n这是最后结论。\n"
                ),
                "media_duration_seconds": 4.0,
            },
        )
        assert status == 200, completed
        _complete_requested_summary(host, port, "source-restores-worker")

        status, restored, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/source-restores-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, restored
        assert restored["association"]["association_id"] == association_id
        assert restored["association"]["metadata"] == metadata
        assert restored["media"]["media_id"] == media_id
        assert restored["result"]["source_status"] == "available"
        assert restored["result"]["versions"]["transcript"]["version"] == 1
        assert restored["result"]["versions"]["summary"]["version"] == 1
        assert restored["result"]["outputs"]["main_transcript"] == (
            "第一条事实。\n这是最后结论。\n"
        )
        assert restored["result"]["outputs"]["summary"]["title"] == "中文总结"
        assert "citations" not in restored["result"]["outputs"]
        assert "claims" not in restored["result"]["outputs"]["summary"]
        assert restored["should_open"] is False


def test_reader_source_unavailable_after_summary_keeps_results_and_association(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    url = "https://youtu.be/reader-completed-source"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        media_id = complete_media(host, port, url=url)
        status, requested, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/summarize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 202, requested
        _complete_requested_summary(host, port, "analysis-worker")
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="completed-source-item",
            url=url,
            action="summarize",
            metadata={"title": "Reader completed title"},
        )
        assert status == 201, submitted
        association_id = str(submitted["association"]["association_id"])
        assert submitted["should_open"] is False

        status, retried, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/retry",
            {"resolution": {"force_local_asr": True}},
            headers=local_headers(host, port),
        )
        assert status == 202, retried
        _fail_transcribe_source_unavailable(
            host,
            port,
            "analysis-worker",
            "video removed after processing",
        )

        status, unavailable, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/completed-source-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, unavailable
        assert unavailable["association"]["association_id"] == association_id
        assert unavailable["association"]["metadata"] == {
            "title": "Reader completed title"
        }
        assert unavailable["media"]["media_id"] == media_id
        assert unavailable["result"]["source_status"] == "unavailable"
        assert unavailable["result"]["versions"]["transcript"]["version"] == 1
        assert unavailable["result"]["versions"]["summary"]["version"] == 1
        assert unavailable["result"]["outputs"]["main_transcript"] == (
            "第一条事实。\n这是最后结论。\n"
        )
        assert unavailable["result"]["outputs"]["summary"]["title"] == "中文总结"
        assert "citations" not in unavailable["result"]["outputs"]
        assert "claims" not in unavailable["result"]["outputs"]["summary"]
        assert unavailable["should_open"] is False

        status, rediscovered, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {"url": url, "metadata": {"source_availability": "available"}},
            headers=local_headers(host, port),
        )
        assert status == 200, rediscovered
        assert rediscovered["media"]["media_id"] == media_id
        status, restored, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/completed-source-item/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, restored
        assert restored["association"]["association_id"] == association_id
        assert restored["result"]["source_status"] == "available"
        assert restored["result"]["outputs"] == unavailable["result"]["outputs"]
        assert restored["should_open"] is False


def test_reader_rejects_callbacks_and_cannot_access_privileged_surfaces(
    tmp_path: Path,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        for index, (field, value) in enumerate(
            (
                ("callback_url", "https://reader.test/hook"),
                ("webhook_url", "https://reader.test/webhook"),
                ("database_url", "sqlite:///reader.db"),
                ("client_identity", "another-reader"),
            )
        ):
            status, rejected, _ = request_json(
                host,
                port,
                "POST",
                "/api/reader/associations",
                {
                    "external_item_id": f"rejected-item-{index}",
                    "url": "https://youtu.be/no-callback",
                    "action": "transcribe",
                    field: value,
                },
                headers=service_headers(reader_token),
            )
            assert status == 400
            assert field in rejected["detail"]

        for method, path, body in (
            ("GET", "/api/settings", None),
            ("GET", "/api/rss/subscriptions", None),
            ("POST", "/api/workers/register", {}),
        ):
            status, denied, _ = request_json(
                host,
                port,
                method,
                path,
                body,
                headers=proxy_headers(token=reader_token),
            )
            assert status == 403, (path, denied)
            assert denied["error"] == "forbidden"


def test_waiting_reader_summary_survives_hub_restart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_dir = _base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        _, reader_token = _reader(host, port)
        status, submitted = _submit(
            host,
            port,
            reader_token,
            external_item_id="restart-summary",
            url="https://youtu.be/reader-restart",
            action="summarize",
        )
        assert status == 201, submitted

    with running_server(base_dir, workspace) as (host, port):
        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/restart-summary/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, polled
        assert polled["target"]["status"] == "waiting_transcript"
        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            worker_descriptor("restart-worker", capabilities=["transcribe", "analysis"]),
        )
        assert status == 200, registered
        status, claimed, _ = request_json(
            host, port, "POST", "/api/workers/restart-worker/leases/claim", {}
        )
        lease = claimed["lease"]
        assert lease["kind"] == "transcribe"
        original_activate = media_workflow.MediaStore.activate_waiting_summary

        def fail_activation(*_args: object) -> None:
            raise sqlite3.OperationalError("database is busy")

        monkeypatch.setattr(
            media_workflow.MediaStore,
            "activate_waiting_summary",
            fail_activation,
        )
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/restart-worker/leases/{lease['lease_id']}/complete",
            {
                "main_transcript": "重启后继续。\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\n重启后继续。\n",
                "media_duration_seconds": 1.0,
            },
        )
        assert status == 200, completed
        monkeypatch.setattr(
            media_workflow.MediaStore,
            "activate_waiting_summary",
            original_activate,
        )
        status, polled, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/restart-summary/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200, polled
        assert polled["target"]["status"] == "queued"
        status, claimed, _ = request_json(
            host, port, "POST", "/api/workers/restart-worker/leases/claim", {}
        )
        assert status == 200
        assert claimed["lease"]["kind"] == "analysis_generate"
        assert claimed["lease"]["summary_kind"] == "retelling"
