from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
from threading import Barrier
from time import sleep

from sovoice.access_control import AccessStore
from sovoice.client_gateway import media_detail, media_list_item
from sovoice.media_workflow import MediaStore

from test_access_control_api import local_headers, proxy_headers, request_json
from test_web_api import make_base_dir, running_server


CLIENT_SCOPES = [
    "media:read",
    "media:import",
    "media:summarize",
    "media:retry",
    "media:complete",
]


def test_client_media_projection_never_falls_back_to_internal_values() -> None:
    item = media_list_item(
        {
            "media_id": "media-test",
            "title": None,
            "platform": "upload",
            "normalized_url": "relay://private/path.wav",
            "inbox_status": "needs_attention",
            "completed_at": None,
            "retry_available": False,
            "attention": {
                "reason": "unrecoverable",
                "message": "/private/workspace/internal-error",
                "retryable": False,
            },
            "created_at": "2026-09-01T00:00:00+00:00",
            "updated_at": "2026-09-01T00:00:00+00:00",
            "client_projection": {
                "transcript": {"available": False},
                "summaries": {
                    kind: {"available": False}
                    for kind in ("retelling", "standard", "chapter")
                },
            },
        }
    )

    assert item["title"] == "Uploaded media"
    assert item["attention"]["message"] == "处理出错，无法自动重试"
    assert "private" not in json.dumps(item)


def test_client_summary_projection_keeps_old_content_during_regeneration() -> None:
    projection = {
        "transcribe": {"status": "completed"},
        "transcript": {
            "available": True,
            "language": "auto",
            "timeline_available": True,
        },
        "summaries": {
            "retelling": {"available": True, "status": "queued"},
            "standard": {"available": False, "status": "not_requested"},
            "chapter": {"available": False, "status": "not_requested"},
        },
    }
    media = {
        "media_id": "media-summary-regeneration",
        "title": "Summary regeneration",
        "platform": "youtube",
        "normalized_url": "https://youtu.be/summary-regeneration",
        "inbox_status": "readable",
        "completed_at": None,
        "retry_available": False,
        "attention": None,
        "created_at": "2026-09-01T00:00:00+00:00",
        "updated_at": "2026-09-01T00:00:00+00:00",
        "client_projection": projection,
    }
    detail = {
        "media": media,
        "client_projection": projection,
        "summaries": [
            {
                "summary_kind": "retelling",
                "is_current": True,
                "title": "Existing",
                "summary": "Existing content",
                "needs_refresh": False,
                "created_at": "2026-09-01T00:00:00+00:00",
            }
        ],
        "transcript_versions": [],
    }

    regenerating = media_detail(detail)
    retelling = regenerating["summaries"][0]
    assert retelling["status"] == "queued"
    assert retelling["content"] == "Existing content"
    assert "request_retelling" not in regenerating["item"]["allowed_actions"]

    projection["summaries"]["retelling"]["status"] = "completed"
    available = media_detail(detail)
    assert available["summaries"][0]["status"] == "available"
    assert "request_retelling" in available["item"]["allowed_actions"]

    for internal, expected in [
        ("not_requested", "not_requested"), ("queued", "queued"),
        ("processing", "generating"), ("completed", "available"), ("failed", "failed"),
    ]:
        projection["transcribe"]["status"] = internal
        projection["transcript"]["available"] = internal != "not_requested"
        projected = media_detail(detail)
        assert projected["transcript"]["status"] == expected
        assert projected["summaries"][0]["status"] == "available"
        assert projected["transcript"]["available"] == (internal != "not_requested")


def test_client_list_orders_attention_without_changing_shared_store_order(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    for index in range(4):
        store.get_or_create_transcribe_target(f"https://www.youtube.com/watch?v=testvideo{index:02d}")
    with store._connect() as connection:
        rows = connection.execute("SELECT media_id FROM media_entries ORDER BY media_id").fetchall()
        for index, row in enumerate(rows):
            connection.execute(
                "UPDATE media_entries SET created_at = ?, completed_at = ? WHERE media_id = ?",
                (f"2026-09-0{index + 1}T00:00:00+00:00", "2026-09-05T00:00:00+00:00" if index == 3 else None, row["media_id"]),
            )
    # Exercise the actual HTTP adapter with a fixed server-authoritative projection.
    from unittest.mock import patch
    original = store.list_media()
    fixed = copy.deepcopy(original)
    fixed[-1]["inbox_status"] = "needs_attention"
    fixed[-1]["attention"] = {"reason": "source_unavailable", "retryable": False}
    fixed[0]["inbox_status"] = "processing"
    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        with patch.object(MediaStore, "list_media", return_value=fixed):
            status, listed, _ = request_json(host, port, "GET", "/client/v1/media", headers=proxy_headers(token=credential))
            web_status, web, _ = request_json(host, port, "GET", "/api/media", headers=local_headers(host, port))
    assert status == web_status == 200
    assert [item["media_id"] for item in listed["media"]] == [fixed[-1]["media_id"], *[item["media_id"] for item in fixed[:-1]]]
    assert [item["media_id"] for item in web["media"]] == [item["media_id"] for item in fixed]
    assert fixed[0]["completed_at"] is not None and listed["media"][1]["state"] == "processing"
    assert [item["media_id"] for item in store.list_media()] == [item["media_id"] for item in original]


def create_device(host: str, port: int, name: str = "Test device") -> str:
    status, created, _ = request_json(
        host,
        port,
        "POST",
        "/api/identities",
        {"name": name, "role": "client"},
        headers=local_headers(host, port),
    )
    assert status == 201
    return str(created["credential"])


def request_raw(
    host: str,
    port: int,
    method: str,
    path: str,
    body: bytes,
    headers: dict[str, str],
) -> tuple[int, dict[str, object]]:
    connection = HTTPConnection(host, port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        status = int(response.status)
        raw = response.read().decode("utf-8")
    finally:
        connection.close()
    return status, json.loads(raw) if raw else {}


def test_device_credential_reads_its_allowlisted_client_identity(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Test iPhone", "role": "client"},
            headers=local_headers(host, port),
        )
        assert status == 201
        credential = str(created["credential"])
        identity = created["identity"]
        assert credential.startswith("sovoice_client_")
        assert identity["role"] == "client"
        assert identity["scopes"] == CLIENT_SCOPES

        status, current, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/me",
            headers=proxy_headers(token=credential),
        )

    assert status == 200
    assert current == {
        "api_version": "1",
        "identity": {
            "identity_id": identity["identity_id"],
            "name": "Test iPhone",
            "scopes": CLIENT_SCOPES,
        },
    }


def test_client_identity_is_bearer_only_https_and_self_revoke_is_idempotent(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        _, device, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Test iPad", "role": "client"},
            headers=local_headers(host, port),
        )
        credential = str(device["credential"])
        _, admin, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Administrator", "role": "user"},
            headers=local_headers(host, port),
        )

        status, insecure, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/me",
            headers={"Authorization": f"Bearer {credential}"},
        )
        assert status == 426
        assert insecure["code"] == "https_required"

        status, forwarded_http, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/me",
            headers={
                **proxy_headers(token=credential, forwarded_proto="http"),
            },
        )
        assert status == 426
        assert forwarded_http == {
            "code": "https_required",
            "message": "HTTPS is required",
            "recovery_action": None,
        }

        status, cookie_only, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/me",
            headers=proxy_headers(cookie="sovoice_session=not-a-session"),
        )
        assert status == 401
        assert cookie_only["code"] == "invalid_credential"

        status, forbidden, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/me",
            headers=proxy_headers(token=str(admin["credential"])),
        )
        assert status == 403
        assert forbidden["code"] == "insufficient_scope"

        headers = {
            **proxy_headers(token=credential),
            "Idempotency-Key": "same-sign-out-operation",
        }
        first_status, first, _ = request_json(
            host,
            port,
            "DELETE",
            "/client/v1/me",
            headers=headers,
        )
        second_status, second, _ = request_json(
            host,
            port,
            "DELETE",
            "/client/v1/me",
            headers=headers,
        )
        assert (first_status, first) == (204, {})
        assert (second_status, second) == (204, {})

        status, revoked, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/me",
            headers=proxy_headers(token=credential),
        )

    assert status == 401
    assert revoked["code"] == "invalid_credential"


def test_client_reads_allowlisted_media_detail_and_transcript(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target(
        "https://www.youtube.com/watch?v=client-readable",
        metadata={
            "title": "Client readable title",
            "creator": "Client creator",
            "published_at": "2026-08-30T12:00:00+00:00",
            "thumbnail_url": "https://i.ytimg.com/vi/client-readable/hqdefault.jpg",
        },
    )
    store.register_worker(
        "client-test-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("client-test-worker")
    assert lease is not None
    store.complete_transcribe(
        "client-test-worker",
        str(lease["lease_id"]),
        "Readable transcript.\n",
        "1\n00:00:00,000 --> 00:00:01,000\nReadable transcript.\n",
        media_duration_seconds=1,
    )

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        headers = proxy_headers(token=credential)
        list_status, listed, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/media",
            headers=headers,
        )
        detail_status, detail, _ = request_json(
            host,
            port,
            "GET",
            f"/client/v1/media/{media['media_id']}",
            headers=headers,
        )
        transcript_status, transcript, _ = request_json(
            host,
            port,
            "GET",
            f"/client/v1/media/{media['media_id']}/transcript",
            headers=headers,
        )

    assert (list_status, detail_status, transcript_status) == (200, 200, 200)
    assert set(listed) == {"media"}
    assert len(listed["media"]) == 1
    item = listed["media"][0]
    assert set(item) == {
        "media_id",
        "title",
        "creator",
        "thumbnail_url",
        "published_at",
        "duration_seconds",
        "source",
        "state",
        "completed_at",
        "available_results",
        "attention",
        "allowed_actions",
        "created_at",
        "updated_at",
    }
    assert item["title"] == "Client readable title"
    assert item["source"] == {
        "kind": "youtube",
        "canonical_url": "https://www.youtube.com/watch?v=client-readable",
        "playback_id": "client-readable",
    }
    assert item["state"] == "readable"
    assert item["available_results"] == ["transcript"]
    assert item["allowed_actions"] == [
        "request_retelling",
        "request_standard",
        "request_chapter",
        "complete",
    ]

    assert set(detail) == {"media"}
    assert set(detail["media"]) == {"item", "summaries", "transcript"}
    assert detail["media"]["item"] == item
    assert [summary["kind"] for summary in detail["media"]["summaries"]] == [
        "retelling",
        "standard",
        "chapter",
    ]
    assert all(summary["status"] == "not_requested" for summary in detail["media"]["summaries"])
    transcript_metadata = detail["media"]["transcript"]
    assert set(transcript_metadata) == {
        "status",
        "available",
        "language",
        "timeline_available",
        "updated_at",
    }
    assert transcript_metadata["available"] is True
    assert transcript_metadata["status"] == "available"
    assert transcript_metadata["language"] == "auto"
    assert transcript_metadata["timeline_available"] is True
    assert isinstance(transcript_metadata["updated_at"], str)

    assert transcript == {
        "transcript": {
            "media_id": media["media_id"],
            "language": "auto",
            "segments": [
                {
                    "index": 0,
                    "start_ms": 0,
                    "end_ms": 1000,
                    "approximate": False,
                    "text": "Readable transcript.",
                }
            ],
        }
    }


def test_client_url_import_is_allowlisted_and_idempotent(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        headers = {
            **proxy_headers(token=credential),
            "Idempotency-Key": "import-one",
        }
        first_status, first, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/imports/url",
            {"url": "https://youtu.be/client-import-one"},
            headers=headers,
        )
        replay_status, replay, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/imports/url",
            {"url": "https://youtu.be/client-import-one"},
            headers=headers,
        )
        conflict_status, conflict, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/imports/url",
            {"url": "https://youtu.be/client-import-two"},
            headers=headers,
        )
        invalid_status, invalid, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/imports/url",
            {"url": "https://youtu.be/client-import-three", "metadata": {}},
            headers={
                **proxy_headers(token=credential),
                "Idempotency-Key": "import-invalid",
            },
        )

    assert first_status == 200, first
    assert set(first) == {"media", "reused"}
    assert first["reused"] is False
    assert set(first["media"]) == {"item", "summaries", "transcript"}
    assert (replay_status, replay) == (200, first)
    assert conflict_status == 409
    assert conflict["code"] == "idempotency_conflict"
    assert invalid_status == 400
    assert invalid["code"] == "invalid_request"


def test_concurrent_mutation_replays_one_result_for_one_idempotency_key(
    tmp_path: Path,
    monkeypatch,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    idempotency_result = AccessStore.idempotency_result

    def widen_missing_result_window(self, *args, **kwargs):
        result = idempotency_result(self, *args, **kwargs)
        if result is None:
            sleep(0.05)
        return result

    monkeypatch.setattr(AccessStore, "idempotency_result", widen_missing_result_window)

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        barrier = Barrier(4)

        def create_upload_once() -> tuple[int, dict[str, object]]:
            barrier.wait()
            status, response, _ = request_json(
                host,
                port,
                "POST",
                "/client/v1/uploads",
                {
                    "filename": "concurrent.wav",
                    "total_size": 6,
                    "content_type": "audio/wav",
                },
                headers={
                    **proxy_headers(token=credential),
                    "Idempotency-Key": "concurrent-upload",
                },
            )
            return status, response

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _index: create_upload_once(), range(4)))

    assert {status for status, _response in results} == {200}
    assert {
        response["upload"]["upload_id"]
        for _status, response in results
    } == {results[0][1]["upload"]["upload_id"]}


def test_client_requests_one_summary_kind_idempotently(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    (base_dir / "config.toml").write_text(
        """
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
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/client-summary"
    )
    store.register_worker(
        "summary-test-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("summary-test-worker")
    assert lease is not None
    store.complete_transcribe(
        "summary-test-worker",
        str(lease["lease_id"]),
        "Summary source.\n",
        "1\n00:00:00,000 --> 00:00:01,000\nSummary source.\n",
        media_duration_seconds=1,
    )

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        headers = proxy_headers(token=credential)
        media_id = str(media["media_id"])
        summary_headers = {**headers, "Idempotency-Key": "summary-retelling"}
        first_status, first, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/summaries/retelling",
            headers=summary_headers,
        )
        replay_status, replay, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/summaries/retelling",
            headers=summary_headers,
        )
        invalid_status, invalid, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/summaries/standard",
            {"provider": "not-allowed"},
            headers={**headers, "Idempotency-Key": "summary-invalid"},
        )
        missing_status, missing, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/summaries/legacy",
            headers={**headers, "Idempotency-Key": "summary-missing"},
        )

    assert first_status == 200, first
    assert set(first) == {"media", "reused"}
    assert first["reused"] is False
    summaries = {item["kind"]: item for item in first["media"]["summaries"]}
    assert summaries["retelling"]["status"] == "queued"
    assert summaries["standard"]["status"] == "not_requested"
    assert (replay_status, replay) == (200, first)
    assert invalid_status == 400
    assert invalid["code"] == "invalid_request"
    assert missing_status == 404
    assert missing["code"] == "endpoint_not_found"


def test_client_validates_recovery_action_and_marks_media_complete(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/client-recovery"
    )
    store.register_worker(
        "recovery-test-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("recovery-test-worker")
    assert lease is not None
    store.fail_transcribe(
        "recovery-test-worker",
        str(lease["lease_id"]),
        error_code="source_unavailable",
        message="private worker detail must not escape",
        retryable=True,
    )
    media_id = str(media["media_id"])

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        headers = proxy_headers(token=credential)
        _, before, _ = request_json(
            host,
            port,
            "GET",
            f"/client/v1/media/{media_id}",
            headers=headers,
        )
        wrong_status, wrong, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/retry",
            {"action": "retry", "option_id": None},
            headers={**headers, "Idempotency-Key": "retry-wrong-action"},
        )
        retry_headers = {**headers, "Idempotency-Key": "retry-current-action"}
        retry_status, retried, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/retry",
            {"action": "use_local_transcript", "option_id": None},
            headers=retry_headers,
        )
        replay_status, replay, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/retry",
            {"action": "use_local_transcript", "option_id": None},
            headers=retry_headers,
        )
        complete_headers = {**headers, "Idempotency-Key": "complete-media"}
        complete_status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/complete",
            headers=complete_headers,
        )
        complete_replay_status, complete_replay, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/complete",
            headers=complete_headers,
        )

    attention = before["media"]["item"]["attention"]
    assert attention["code"] == "source_unavailable"
    assert attention["message"] == "源媒体暂时不可用"
    assert attention["recovery_action"] == {
        "action": "use_local_transcript",
        "label": "Use local transcript",
        "options": [],
    }
    assert "retry" not in before["media"]["item"]["allowed_actions"]
    assert (wrong_status, wrong["code"]) == (409, "action_conflict")
    assert retry_status == 200
    assert retried["reused"] is False
    assert retried["media"]["item"]["state"] == "unprocessed"
    assert (replay_status, replay) == (200, retried)
    assert complete_status == 200
    assert completed["media"]["item"]["completed_at"] is not None
    assert "complete" not in completed["media"]["item"]["allowed_actions"]
    assert (complete_replay_status, complete_replay) == (200, completed)


def test_client_uncompletes_media_idempotently_without_changing_processing(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target("https://youtu.be/client-undo")
    media_id = str(media["media_id"])
    path = f"/client/v1/media/{media_id}"

    with running_server(base_dir, workspace) as (host, port):
        headers = proxy_headers(token=create_device(host, port))
        early_status, early, _ = request_json(
            host,
            port,
            "POST",
            f"{path}/uncomplete",
            headers={**headers, "Idempotency-Key": "uncomplete-early"},
        )
        _, completed, _ = request_json(
            host,
            port,
            "POST",
            f"{path}/complete",
            headers={**headers, "Idempotency-Key": "complete-before-undo"},
        )
        undo_headers = {**headers, "Idempotency-Key": "uncomplete-media"}
        undo_status, undone, _ = request_json(
            host, port, "POST", f"{path}/uncomplete", headers=undo_headers
        )
        replay_status, replay, _ = request_json(
            host, port, "POST", f"{path}/uncomplete", headers=undo_headers
        )
        body_status, body_error, _ = request_json(
            host,
            port,
            "POST",
            f"{path}/uncomplete",
            {"unexpected": True},
            headers={**headers, "Idempotency-Key": "uncomplete-body"},
        )
        missing_status, missing, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/media/not-real/uncomplete",
            headers={**headers, "Idempotency-Key": "uncomplete-missing"},
        )

    assert early_status == 200
    assert early["reused"] is True
    assert early["media"]["item"]["completed_at"] is None
    completed_item = completed["media"]["item"]
    assert "uncomplete" in completed_item["allowed_actions"]
    assert "complete" not in completed_item["allowed_actions"]
    assert undo_status == 200
    assert undone["reused"] is False
    item = undone["media"]["item"]
    assert item["completed_at"] is None
    assert "complete" in item["allowed_actions"]
    assert "uncomplete" not in item["allowed_actions"]
    assert (item["state"], item["attention"]) == (
        completed_item["state"],
        completed_item["attention"],
    )
    assert (replay_status, replay) == (200, undone)
    assert (body_status, body_error["code"]) == (400, "invalid_request")
    assert (missing_status, missing["code"]) == (404, "media_not_found")


def test_client_selection_recovery_uses_a_current_opaque_option(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    store = MediaStore(workspace)
    media, _, _ = store.get_or_create_transcribe_target(
        "https://youtu.be/client-selection",
        discovery={"kind": "subscription", "id": "source-one", "label": "Source one"},
    )
    store.get_or_create_transcribe_target(
        "https://youtu.be/client-selection",
        discovery={"kind": "subscription", "id": "source-two", "label": "Source two"},
    )
    store.register_worker(
        "selection-test-worker",
        ["transcribe"],
        software_version="test-worker-1.0",
        model_revisions={"transcribe": "test-transcribe-revision"},
        slots={"transcribe": 1},
    )
    lease = store.claim_work("selection-test-worker")
    assert lease is not None
    store.fail_transcribe(
        "selection-test-worker",
        str(lease["lease_id"]),
        error_code="selection_required",
        message="private selection detail",
        retryable=True,
    )
    media_id = str(media["media_id"])

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        headers = proxy_headers(token=credential)
        _, before, _ = request_json(
            host,
            port,
            "GET",
            f"/client/v1/media/{media_id}",
            headers=headers,
        )
        invalid_status, invalid, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/retry",
            {"action": "choose_source", "option_id": "stale-source"},
            headers={**headers, "Idempotency-Key": "selection-stale"},
        )
        selected_status, selected, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/media/{media_id}/retry",
            {"action": "choose_source", "option_id": "source-two"},
            headers={**headers, "Idempotency-Key": "selection-current"},
        )

    assert before["media"]["item"]["attention"]["recovery_action"] == {
        "action": "choose_source",
        "label": "Choose source",
        "options": [
            {"id": "source-one", "label": "Source one"},
            {"id": "source-two", "label": "Source two"},
        ],
    }
    assert (invalid_status, invalid["code"]) == (409, "action_conflict")
    assert selected_status == 200
    assert selected["media"]["item"]["state"] == "unprocessed"


def test_client_uploads_raw_ranges_then_completes_or_cancels(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = b"abcdef"

    with running_server(base_dir, workspace) as (host, port):
        credential = create_device(host, port)
        headers = proxy_headers(token=credential)
        create_status, created, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/uploads",
            {
                "filename": "client.wav",
                "total_size": len(body),
                "content_type": "audio/wav",
            },
            headers={**headers, "Idempotency-Key": "upload-create"},
        )
        upload_id = created["upload"]["upload_id"]
        range_headers = {
            **headers,
            "Content-Type": "application/octet-stream",
            "Content-Range": "bytes 0-5/6",
            "Idempotency-Key": "upload-range",
        }
        range_status, accepted = request_raw(
            host,
            port,
            "PUT",
            f"/client/v1/uploads/{upload_id}",
            body,
            range_headers,
        )
        duplicate_status, duplicate = request_raw(
            host,
            port,
            "PUT",
            f"/client/v1/uploads/{upload_id}",
            body,
            {**range_headers, "Idempotency-Key": "upload-range-duplicate"},
        )
        conflict_status, conflict = request_raw(
            host,
            port,
            "PUT",
            f"/client/v1/uploads/{upload_id}",
            b"abcdeg",
            {**range_headers, "Idempotency-Key": "upload-range-conflict"},
        )
        complete_headers = {**headers, "Idempotency-Key": "upload-complete"}
        complete_status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/uploads/{upload_id}/complete",
            headers=complete_headers,
        )
        complete_replay_status, complete_replay, _ = request_json(
            host,
            port,
            "POST",
            f"/client/v1/uploads/{upload_id}/complete",
            headers=complete_headers,
        )

        _, cancellable, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/uploads",
            {"filename": "cancel.wav", "total_size": 1, "content_type": None},
            headers={**headers, "Idempotency-Key": "upload-create-cancel"},
        )
        cancel_headers = {**headers, "Idempotency-Key": "upload-cancel"}
        cancel_status, cancelled, _ = request_json(
            host,
            port,
            "DELETE",
            f"/client/v1/uploads/{cancellable['upload']['upload_id']}",
            headers=cancel_headers,
        )
        cancel_replay_status, cancel_replay, _ = request_json(
            host,
            port,
            "DELETE",
            f"/client/v1/uploads/{cancellable['upload']['upload_id']}",
            headers=cancel_headers,
        )

    assert create_status == 200
    assert set(created["upload"]) == {
        "upload_id",
        "chunk_size",
        "next_offset",
        "expires_at",
    }
    assert created["upload"]["next_offset"] == 0
    assert (range_status, accepted["upload"]["next_offset"]) == (200, 6)
    assert (duplicate_status, duplicate) == (200, accepted)
    assert (conflict_status, conflict["code"]) == (409, "upload_conflict")
    assert complete_status == 200
    assert completed["reused"] is False
    assert completed["media"]["item"]["source"] == {
        "kind": "upload",
        "canonical_url": None,
        "playback_id": None,
    }
    assert (complete_replay_status, complete_replay) == (200, completed)
    assert (cancel_status, cancelled) == (204, {})
    assert (cancel_replay_status, cancel_replay) == (204, {})


def test_three_devices_share_media_and_one_revocation_does_not_affect_others(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        credentials = [create_device(host, port, f"Device {index}") for index in range(3)]
        _, imported, _ = request_json(
            host,
            port,
            "POST",
            "/client/v1/imports/url",
            {"url": "https://youtu.be/client-shared"},
            headers={
                **proxy_headers(token=credentials[0]),
                "Idempotency-Key": "shared-import",
            },
        )
        media_id = imported["media"]["item"]["media_id"]
        visible_ids = []
        for credential in credentials:
            status, listed, _ = request_json(
                host,
                port,
                "GET",
                "/client/v1/media",
                headers=proxy_headers(token=credential),
            )
            assert status == 200
            visible_ids.append([item["media_id"] for item in listed["media"]])

        revoke_status, _, _ = request_json(
            host,
            port,
            "DELETE",
            "/client/v1/me",
            headers={
                **proxy_headers(token=credentials[0]),
                "Idempotency-Key": "revoke-one-device",
            },
        )
        revoked_status, _, _ = request_json(
            host,
            port,
            "GET",
            "/client/v1/media",
            headers=proxy_headers(token=credentials[0]),
        )
        survivor_statuses = [
            request_json(
                host,
                port,
                "GET",
                "/client/v1/media",
                headers=proxy_headers(token=credential),
            )[0]
            for credential in credentials[1:]
        ]

    assert visible_ids == [[media_id], [media_id], [media_id]]
    assert revoke_status == 204
    assert revoked_status == 401
    assert survivor_statuses == [200, 200]


def test_non_device_roles_fail_every_client_scope_before_resource_lookup(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        for role in ("user", "worker", "reader"):
            _, created, _ = request_json(
                host,
                port,
                "POST",
                "/api/identities",
                {"name": f"Not a device {role}", "role": role},
                headers=local_headers(host, port),
            )
            headers = proxy_headers(token=str(created["credential"]))
            requests = [
                ("GET", "/client/v1/media", None),
                (
                    "POST",
                    "/client/v1/imports/url",
                    {"url": "https://youtu.be/scope-hidden"},
                ),
                (
                    "POST",
                    "/client/v1/media/not-real/summaries/retelling",
                    None,
                ),
                (
                    "POST",
                    "/client/v1/media/not-real/retry",
                    {"action": "retry", "option_id": None},
                ),
                ("POST", "/client/v1/media/not-real/complete", None),
                ("POST", "/client/v1/media/not-real/uncomplete", None),
            ]
            for method, path, payload in requests:
                status, denied, _ = request_json(
                    host,
                    port,
                    method,
                    path,
                    payload,
                    headers=headers,
                )
                assert status == 403
                assert denied["code"] == "insufficient_scope"
