from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
from threading import Barrier, Event, Thread
import time

import pytest

import sovoice.worker_runtime as worker_runtime
import sovoice.web as web_module
import sovoice.voice_profiles as voice_profiles_module
from sovoice.config import load_config
from sovoice.file_relay import FileRelayStore, RelayConflictError
from sovoice.media_workflow import MediaStore
from sovoice.pipeline import Pipeline
from sovoice.voice_profiles import (
    MAX_VOICE_ARTIFACT_BYTES,
    VOICE_PROFILE_LEASE_SECONDS,
    VoiceProfileConflictError,
    VoiceProfileStore,
)
from sovoice.voice_profile_relay import prepare_voice_relay_lease
from sovoice.web import _ServerConfig
from test_access_control_api import local_headers, proxy_headers, request_json
from test_media_workflow_api import worker_descriptor
from test_web_api import make_base_dir, running_server


def _future(hours: int = 1) -> str:
    return (datetime.now(UTC) + timedelta(hours=hours)).isoformat()


def _past() -> str:
    return (datetime.now(UTC) - timedelta(hours=1)).isoformat()


def _authorization(
    host: str,
    port: int,
    *,
    subject_kind: str = "self",
    purposes: list[str] | None = None,
    expires_at: str | None = None,
    evidence: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "voice_owner": "Example Speaker",
        "subject_kind": subject_kind,
        "rights_basis": (
            "self declaration" if subject_kind == "self" else "written permission"
        ),
        "purposes": purposes or ["narration", "accessibility"],
        "expires_at": expires_at or _future(),
    }
    if evidence is not None:
        payload["evidence"] = evidence
    status, body, _ = request_json(
        host,
        port,
        "POST",
        "/api/voice/authorizations",
        payload,
        headers=headers or local_headers(host, port),
    )
    assert status == 201, body
    return body["authorization"]


def _create_profile(
    host: str,
    port: int,
    authorization_id: str,
    *,
    source: dict[str, object] | None = None,
    speaker: dict[str, object] | None = None,
    purpose: str = "narration",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    status, body, _ = request_json(
        host,
        port,
        "POST",
        "/api/voice/profiles",
        {
            "authorization_id": authorization_id,
            "display_name": "Narrator voice",
            "purpose": purpose,
            "source": source
            or {"type": "download_url", "url": "https://media.example/voice.wav"},
            "speaker": speaker
            or {"count": 1, "target_id": "speaker-1", "confirmed": True},
        },
        headers=headers or local_headers(host, port),
    )
    return status, body


def _worker_result(
    *,
    speaker_id: str = "speaker-1",
    isolated: bool = True,
    source_sha256: str | None = None,
):
    reference = b"RIFF-reference-audio"
    segment = b"RIFF-clean-segment"
    feature = b"non-invertible-feature"
    cache = b"profile-cache"
    result = {
        "target_speaker_id": speaker_id,
        "isolated": isolated,
        "denoised": True,
        "reference_text": "This is the reference transcript.",
        "reference_audio": {
            "filename": "reference.wav",
            "data_base64": base64.b64encode(reference).decode(),
            "sha256": sha256(reference).hexdigest(),
        },
        "segments": [
            {
                "segment_id": "segment-1",
                "speaker_id": speaker_id,
                "start_ms": 100,
                "end_ms": 4100,
                "quality_score": 0.95,
                "recommended": True,
                "data_base64": base64.b64encode(segment).decode(),
                "sha256": sha256(segment).hexdigest(),
            }
        ],
        "feature": {
            "data_base64": base64.b64encode(feature).decode(),
            "sha256": sha256(feature).hexdigest(),
        },
        "cache": [
            {
                "name": "cosyvoice.cache",
                "data_base64": base64.b64encode(cache).decode(),
                "sha256": sha256(cache).hexdigest(),
            }
        ],
        "backend": "fake-voice-profile-worker",
        "backend_revision": "fake-voice-profile-v1",
    }
    if source_sha256 is not None:
        result["source_sha256"] = source_sha256
    return result


def _voice_worker(
    revision: str = "fake-voice-profile-v1",
) -> dict[str, object]:
    return {
        "capabilities": ["voice_profile_extraction"],
        "slots": {"voice_profile_extraction": 1},
        "model_revisions": {"voice_profile_extraction": revision},
    }


def _ready_voice_profile(store: VoiceProfileStore) -> dict[str, object]:
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None
    completed = store.complete_profile(
        "worker", str(lease["lease_id"]), _worker_result()
    )
    assert completed["status"] == "ready"
    return profile


def test_profile_job_is_claimed_only_by_its_frozen_backend_revision(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path, backend_revision="production-profile-v1")
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    worker = {
        "capabilities": ["voice_profile_extraction"],
        "slots": {"voice_profile_extraction": 1},
        "model_revisions": {
            "voice_profile_extraction": "fake-voice-profile-v1"
        },
    }

    assert store.claim_profile("fake-worker", worker) is None
    worker["model_revisions"]["voice_profile_extraction"] = "production-profile-v1"
    lease = store.claim_profile("production-worker", worker)

    assert lease is not None
    assert lease["backend_revision"] == "production-profile-v1"
    assert store.active_worker_leases(
        "production-worker", _voice_worker("fake-voice-profile-v1")
    ) == []


def test_profile_completion_rejects_a_backend_revision_other_than_the_lease(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path, backend_revision="production-profile-v1")
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = store.claim_profile(
        "production-worker",
        {
            "capabilities": ["voice_profile_extraction"],
            "slots": {"voice_profile_extraction": 1},
            "model_revisions": {
                "voice_profile_extraction": "production-profile-v1"
            },
        },
    )
    assert lease is not None

    with pytest.raises(ValueError, match="backend revision"):
        store.complete_profile(
            "production-worker", str(lease["lease_id"]), _worker_result()
        )


def _third_party_file_authorization(
    store: VoiceProfileStore,
) -> tuple[dict[str, object], Path, bytes]:
    evidence = b"signed third-party voice authorization"
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "authorization_file",
            "filename": "authorization.txt",
            "data_base64": base64.b64encode(evidence).decode(),
            "sha256": sha256(evidence).hexdigest(),
        },
    )
    evidence_path = store.evidence_dir / (
        f"{authorization['authorization_id']}.evidence"
    )
    return authorization, evidence_path, evidence


def _ready_voice_relay(
    root: Path, authorization_id: str, *, owner_id: str = "owner"
) -> tuple[FileRelayStore, dict[str, object]]:
    relay_store = FileRelayStore(root)
    body = b"relay voice reference"
    upload = relay_store.create_upload(
        owner_id,
        "reference.wav",
        len(body),
        sha256(body).hexdigest(),
        chunk_size=len(body),
        purpose="voice_reference",
        authorization_id=authorization_id,
    )
    session_id = str(upload["session_id"])
    relay_store.append_chunk(
        session_id, owner_id, 0, body, sha256(body).hexdigest()
    )
    return relay_store, relay_store.finalize_upload(session_id, owner_id)


def _voice_worker_descriptor(worker_id: str) -> dict[str, object]:
    descriptor = worker_descriptor(
        worker_id, capabilities=["voice_profile_extraction"]
    )
    descriptor["model_revisions"] = {
        "voice_profile_extraction": "fake-voice-profile-v1"
    }
    return descriptor


def _register_voice_worker(
    host: str,
    port: int,
    worker_id: str,
    *,
    headers: dict[str, str] | None = None,
) -> None:
    status, body, _ = request_json(
        host,
        port,
        "POST",
        "/api/workers/register",
        _voice_worker_descriptor(worker_id),
        headers=headers or {},
    )
    assert status == 200, body


def _claim_voice_profile(
    host: str,
    port: int,
    worker_id: str,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, object] | None:
    status, body, _ = request_json(
        host,
        port,
        "POST",
        f"/api/workers/{worker_id}/voice-profiles/claim",
        {},
        headers=headers or {},
    )
    assert status == 200, body
    return body["lease"]


def _register_voice_local_handoff(
    host: str,
    port: int,
    worker_id: str,
    owner_id: str,
    path: Path,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, object]]:
    return request_json(
        host,
        port,
        "POST",
        f"/api/workers/{worker_id}/voice-local-files",
        {
            "owner_id": owner_id,
            "path": str(path),
            "filename": path.name,
            "sha256": sha256(path.read_bytes()).hexdigest(),
            "size": path.stat().st_size,
        },
        headers=headers or {},
    )[:2]


def _read_bytes(
    host: str,
    port: int,
    path: str,
    headers: dict[str, str],
) -> tuple[int, bytes]:
    connection = HTTPConnection(host, port, timeout=10)
    try:
        connection.request("GET", path, headers=headers)
        response = connection.getresponse()
        status = int(response.status)
        body = response.read()
    finally:
        connection.close()
    return status, body


def _request_with_declared_json_size(
    host: str, port: int, path: str, content_length: int
) -> tuple[int, dict[str, object]]:
    connection = HTTPConnection(host, port, timeout=10)
    try:
        connection.putrequest("POST", path)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(content_length))
        connection.putheader("Origin", f"http://{host}:{port}")
        connection.endheaders()
        assert connection.sock is not None
        connection.sock.shutdown(1)
        response = connection.getresponse()
        return int(response.status), json.loads(response.read().decode("utf-8"))
    finally:
        connection.close()


def test_self_authorized_profile_runs_through_fake_worker_and_deletes_rebuild_assets(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        status, created = _create_profile(
            host, port, str(authorization["authorization_id"])
        )
        assert status == 202
        profile_id = str(created["profile"]["profile_id"])
        assert created["profile"]["status"] == "queued"
        assert created["profile"]["authorization"]["created_at"]
        assert created["profile"]["source"]["url"] == "https://media.example/voice.wav"
        assert created["profile"]["authorization"]["evidence"] is None

        status, second_created = _create_profile(
            host,
            port,
            str(authorization["authorization_id"]),
            source={"type": "download_url", "url": "https://media.example/second.wav"},
        )
        assert status == 202
        second_profile_id = str(second_created["profile"]["profile_id"])

        _register_voice_worker(host, port, "fake-voice-worker")
        lease = _claim_voice_profile(host, port, "fake-voice-worker")
        assert lease is not None
        assert lease["profile_id"] == profile_id
        assert "evidence" not in lease["input"]
        assert _claim_voice_profile(host, port, "fake-voice-worker") is None
        status, _, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/profiles/{second_profile_id}",
            headers=local_headers(host, port),
        )
        assert status == 200

        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/fake-voice-worker/voice-profiles/{lease['lease_id']}/complete",
            _worker_result(),
        )
        assert status == 200, completed
        assert completed["profile"]["status"] == "ready"
        assert {asset["kind"] for asset in completed["profile"]["assets"]} == {
            "reference_audio",
            "extracted_segment",
            "voice_feature",
            "profile_cache",
        }

        status, usage, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/profiles/{profile_id}/usage",
            {"purpose": "narration"},
            headers=local_headers(host, port),
        )
        assert status == 201, usage
        audit_id = usage["usage"]["usage_id"]
        assert set(usage["usage"]) == {
            "usage_id",
            "profile_audit_identity",
            "profile_display_name",
            "voice_owner",
            "purpose",
            "created_at",
        }

        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/profiles/{profile_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, deleted
        assert deleted["profile"]["status"] == "deleted"
        assert deleted["profile"]["assets"] == []
        assert deleted["profile"]["segments"] == []
        assert deleted["profile"]["source"] is None
        assert not (workspace / "voice-studio" / "profiles" / profile_id).exists()

        status, audits, _ = request_json(host, port, "GET", "/api/voice/usage-audits")
        assert status == 200
        assert audits["usages"][0]["usage_id"] == audit_id
        assert "feature" not in json.dumps(audits)
        status, denied, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/profiles/{profile_id}/usage",
            {"purpose": "narration"},
            headers=local_headers(host, port),
        )
        assert status == 409
        assert denied["error"] == "voice_profile_unavailable"


def test_profile_completion_accepts_reference_audio_within_documented_size_limit(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None
    reference = b"RIFF" + (b"\0" * 4092)
    result = _worker_result()
    result["reference_audio"] = {
        "filename": "reference.wav",
        "data_base64": base64.b64encode(reference).decode(),
        "sha256": sha256(reference).hexdigest(),
    }

    completed = store.complete_profile("worker", str(lease["lease_id"]), result)

    assert completed["status"] == "ready"
    assert next(
        asset["sha256"]
        for asset in completed["assets"]
        if asset["kind"] == "reference_audio"
    ) == sha256(reference).hexdigest()


def test_third_party_requires_distinct_evidence_and_enforces_expiry_and_purpose(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, missing, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/authorizations",
            {
                "voice_owner": "Third Party",
                "subject_kind": "third_party",
                "rights_basis": "I saw a public video",
                "purposes": ["narration"],
                "expires_at": _future(),
            },
            headers=local_headers(host, port),
        )
        assert status == 400
        assert missing["error"] == "bad_request"

        authorization = _authorization(
            host,
            port,
            subject_kind="third_party",
            evidence={
                "kind": "license_url",
                "url": "https://rights.example/license/123",
            },
        )
        assert authorization["evidence"]["url"] == "https://rights.example/license/123"
        assert "source" not in authorization

        status, same_link = _create_profile(
            host,
            port,
            str(authorization["authorization_id"]),
            source={
                "type": "download_url",
                "url": "https://rights.example/license/123",
            },
        )
        assert status == 400
        assert same_link["error"] == "bad_request"

        status, valid = _create_profile(
            host,
            port,
            str(authorization["authorization_id"]),
            source={
                "type": "download_url",
                "url": "https://rights.example/media/up-owner/video.wav",
            },
        )
        assert status == 202, valid
        assert valid["profile"]["source"]["url"] != valid["profile"]["authorization"]["evidence"]["url"]

        expired = _authorization(
            host,
            port,
            subject_kind="third_party",
            expires_at=_past(),
            evidence={
                "kind": "consent_recording",
                "filename": "consent.wav",
                "data_base64": base64.b64encode(b"I consent").decode(),
                "sha256": sha256(b"I consent").hexdigest(),
            },
        )
        status, expired_result = _create_profile(
            host, port, str(expired["authorization_id"])
        )
        assert status == 409
        assert expired_result["error"] == "authorization_expired"

        status, wrong_purpose = _create_profile(
            host,
            port,
            str(authorization["authorization_id"]),
            purpose="advertising",
        )
        assert status == 409
        assert wrong_purpose["error"] == "authorization_out_of_scope"


@pytest.mark.parametrize(
    ("source_url", "evidence_url"),
    [
        (
            "https://public.example/video",
            "https://public.example/video?utm_source=proof",
        ),
        (
            "https://public.example/video",
            "https://public.example/video#license",
        ),
        (
            "HTTPS://PUBLIC.EXAMPLE:443/%76ideo",
            "https://public.example/video",
        ),
        (
            "http://PUBLIC.EXAMPLE:80/video/",
            "http://public.example/video",
        ),
    ],
)
def test_third_party_public_source_url_variants_are_not_authorization_evidence(
    tmp_path: Path,
    source_url: str,
    evidence_url: str,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(
            host,
            port,
            subject_kind="third_party",
            evidence={"kind": "license_url", "url": evidence_url},
        )

        status, result = _create_profile(
            host,
            port,
            str(authorization["authorization_id"]),
            source={"type": "download_url", "url": source_url},
        )

        assert status == 400
        assert result["error"] == "bad_request"


@pytest.mark.parametrize(
    ("source_url", "evidence_url"),
    [
        (
            "https://例子.测试/声音/样本?id=42&utm_source=subscription",
            "https://xn--fsqu00a.xn--0zwm56d/%E5%A3%B0%E9%9F%B3/"
            "%E6%A0%B7%E6%9C%AC?utm_campaign=voice&id=42",
        ),
        (
            "HTTPS://PUBLIC.EXAMPLE:443/a/../%76ideo?v=abc&utm_medium=rss&id=42",
            "https://public.example/video?v=%61bc&id=42",
        ),
        (
            "http://[2001:0db8:0:0:0:0:0:1]:80/a/./video?utm_source=reader",
            "http://[2001:db8::1]/a/video#permission",
        ),
        (
            "https://faß.de/video",
            "https://xn--fa-hia.de/video",
        ),
        (
            "https://127.0.0.1/video",
            "https://[::ffff:127.0.0.1]/video",
        ),
        (
            "https://[::ffff:127.0.0.1]/video",
            "https://127.0.0.1/video",
        ),
        (
            "https://127.0.0.1/video",
            "https://[::ffff:7f00:1]/video",
        ),
        (
            "https://[::ffff:7f00:1]/video",
            "https://127.0.0.1/video",
        ),
        (
            "http://127.0.0.1:80/video",
            "http://[::ffff:127.0.0.1]/video",
        ),
        (
            "http://[::ffff:7f00:1]/video",
            "http://127.0.0.1:80/video",
        ),
        (
            "https://127.0.0.1:8443/video",
            "https://[::ffff:127.0.0.1]:8443/video",
        ),
        (
            "https://[::ffff:7f00:1]:8443/video",
            "https://127.0.0.1:8443/video",
        ),
        (
            "https://PUBLIC.EXAMPLE./video",
            "https://public.example。/video#proof",
        ),
        (
            "https://public.example/collection;v=1/a/../item;%6Cicense/",
            "https://public.example/collection;v=1/item;license#proof",
        ),
        (
            "https://public.example/item;license#source",
            "https://public.example/item;%6cicense#proof",
        ),
        (
            "https://public.example/item/",
            "https://public.example/item#proof",
        ),
        (
            "https://public.example//",
            "https://public.example/#proof",
        ),
        (
            "https://public.example/collection;v=1/item;#source",
            "https://public.example/collection;v=1/item;#proof",
        ),
        (
            "https://public.example/item;%65mpty",
            "https://public.example/item;empty#proof",
        ),
        (
            "https://public.example/item?#source",
            "https://public.example/item?#proof",
        ),
    ],
)
def test_voice_profile_store_rejects_equivalent_public_source_identities(
    tmp_path: Path, source_url: str, evidence_url: str
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={"kind": "license_url", "url": evidence_url},
    )

    with pytest.raises(ValueError, match="public media URL"):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Third-party voice",
            purpose="narration",
            source={"type": "download_url", "url": source_url},
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )


@pytest.mark.parametrize(
    ("source_url", "evidence_url"),
    [
        (
            "https://public.example/video?v=source",
            "https://public.example/video?v=evidence",
        ),
        (
            "https://public.example/video?source=subscription",
            "https://public.example/video",
        ),
        (
            "https://public.example/a%2Fb",
            "https://public.example/a/b",
        ),
        (
            "https://rights.example/media/video",
            "https://rights.example/licenses/123",
        ),
        (
            "https://faß.de/video",
            "https://fass.de/video",
        ),
        (
            "https://public.example/video?q=%FF",
            "https://public.example/video?q=%EF%BF%BD",
        ),
        (
            "https://public.example/video?q=a+b",
            "https://public.example/video?q=a%20b",
        ),
        (
            "https://public.example/video?tag=a&tag=b",
            "https://public.example/video?tag=b&tag=a",
        ),
        (
            "https://public.example/video?v=abc&id=42",
            "https://public.example/video?id=42&v=abc",
        ),
        (
            "https://127.0.0.1:8443/video",
            "https://[::ffff:7f00:1]:9443/video",
        ),
        (
            "https://public.example/item",
            "https://public.example/item;license",
        ),
        (
            "https://public.example/collection;v=1/item;license",
            "https://public.example/collection;v=1/item;consent",
        ),
        (
            "https://public.example/item",
            "https://public.example/item;",
        ),
        (
            "https://public.example/collection;v=1/item",
            "https://public.example/collection;v=1/item;",
        ),
        (
            "https://public.example/item/",
            "https://public.example/item//",
        ),
        (
            "https://public.example//",
            "https://public.example///",
        ),
        (
            "https://public.example/item;",
            "https://public.example/item%3B",
        ),
        (
            "https://public.example/item",
            "https://public.example/item?",
        ),
        (
            "https://public.example/item?",
            "https://public.example/item??",
        ),
        (
            "https://public.example/item%3F",
            "https://public.example/item?",
        ),
    ],
)
def test_voice_profile_store_allows_distinct_source_and_license_resources(
    tmp_path: Path, source_url: str, evidence_url: str
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={"kind": "license_url", "url": evidence_url},
    )

    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Third-party voice",
        purpose="narration",
        source={"type": "download_url", "url": source_url},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )

    assert profile["status"] == "queued"


def test_voice_profile_store_rejects_invalid_idna_host(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "license_url",
            "url": "https://rights.example/licenses/123",
        },
    )

    with pytest.raises(ValueError, match="valid IDNA"):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Third-party voice",
            purpose="narration",
            source={"type": "download_url", "url": "https://-bad.example/video"},
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )


@pytest.mark.parametrize(
    "url",
    [
        123,
        None,
        "https://:443/reference.wav",
        "https://-bad.example/reference.wav",
        "https://example.test:bad/reference.wav",
        "https://example.test:0/reference.wav",
        "https://example.test:65536/reference.wav",
        "https://user@example.test/reference.wav",
        "https://user:secret@example.test/reference.wav",
        "https://[2001:db8::1/reference.wav",
        "https://example.test/reference wav",
        "https://example.test/reference\n.wav",
        "http://127.1/reference.wav",
        "http://2130706433/reference.wav",
        "http://0x7f000001/reference.wav",
        "http://017700000001/reference.wav",
        "http://0x7f.0.0.1/reference.wav",
        "http://127.000.0.1/reference.wav",
        "http://２１３０７０６４３３/reference.wav",
        "http://１２７。１/reference.wav",
        "http://127。1/reference.wav",
        "http://127．1/reference.wav",
        "http://127｡1/reference.wav",
        "http://０ｘ７ｆ。０。０。１/reference.wav",
        "https://example.test../reference.wav",
        "https://example.test。。/reference.wav",
        "https://example.test。./reference.wav",
        "https://example..test/reference.wav",
        "https://.example.test/reference.wav",
    ],
)
def test_self_voice_download_source_rejects_invalid_http_authority(
    tmp_path: Path, url: object
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Owner",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )

    with pytest.raises(ValueError, match="source.url"):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Voice",
            purpose="narration",
            source={"type": "download_url", "url": url},
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )


@pytest.mark.parametrize(
    "url",
    [
        123,
        None,
        "https://:443/license",
        "https://-bad.example/license",
        "https://example.test:bad/license",
        "https://example.test:0/license",
        "https://example.test:65536/license",
        "https://user@example.test/license",
        "https://user:secret@example.test/license",
        "https://[2001:db8::1/license",
        "https://example.test/license terms",
        "https://example.test/license\tterms",
        "https://rights.example/" + "a" * 8192,
        "http://127.1/license",
        "http://2130706433/license",
        "http://0x7f000001/license",
        "http://017700000001/license",
        "http://0x7f.0.0.1/license",
        "http://127.000.0.1/license",
        "http://２１３０７０６４３３/license",
        "http://１２７。１/license",
        "http://127。1/license",
        "http://127．1/license",
        "http://127｡1/license",
        "http://０ｘ７ｆ。０。０。１/license",
        "https://example.test../license",
        "https://example.test。。/license",
        "https://example.test。./license",
        "https://example..test/license",
        "https://.example.test/license",
    ],
)
def test_standalone_license_authorization_rejects_invalid_http_authority(
    tmp_path: Path, url: object
) -> None:
    store = VoiceProfileStore(tmp_path)

    with pytest.raises(ValueError, match="evidence.url"):
        store.create_authorization(
            owner_id="owner",
            voice_owner="Third Party",
            subject_kind="third_party",
            rights_basis="written permission",
            purposes=["narration"],
            expires_at=_future(),
            created_by="owner",
            evidence={"kind": "license_url", "url": url},
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://例子.测试/声音/样本.wav",
        "https://xn--fsqu00a.xn--0zwm56d/reference.wav",
        "http://127.0.0.1/reference.wav",
        "http://192.0.2.10:8080/reference.wav",
        "https://[2001:db8::1]:443/reference.wav",
        "https://[::ffff:127.0.0.1]/reference.wav",
        "https://[::ffff:7f00:1]:8443/reference.wav",
        "https://example.test./reference.wav",
        "https://example.test。/reference.wav",
        "http://127.0.0.1．/reference.wav",
        "https://123.example/reference.wav",
        "https://files.example.test/reference.wav?X-Amz-Signature=" + "a" * 7000,
    ],
)
def test_voice_http_urls_preserve_valid_unicode_ip_and_signed_resources(
    tmp_path: Path, url: str
) -> None:
    store = VoiceProfileStore(tmp_path)
    self_authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Owner",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(self_authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": url},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    third_party = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={"kind": "license_url", "url": url},
    )

    assert profile["source"]["url"] == url
    assert third_party["evidence"]["url"] == url


def test_voice_profile_store_ignores_only_explicit_utm_tracking_parameters(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "license_url",
            "url": "https://public.example/video?v=abc&%75tm_CAMPAIGN=voice&id=42",
        },
    )

    with pytest.raises(ValueError, match="public media URL"):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Third-party voice",
            purpose="narration",
            source={
                "type": "download_url",
                "url": "https://public.example/video?utm_source=rss&v=%61bc&id=42",
            },
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )


def test_voice_profile_source_url_limit_and_linear_percent_scanner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VoiceProfileStore(tmp_path)
    self_authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Owner",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    with pytest.raises(ValueError, match="source.url is too long"):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(self_authorization["authorization_id"]),
            display_name="Voice",
            purpose="narration",
            source={
                "type": "download_url",
                "url": "https://media.example/" + "a" * 8192,
            },
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )

    third_party = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "license_url",
            "url": "https://public.example/" + "a" * 512,
        },
    )

    def reject_per_character_regex(*_args, **_kwargs):
        raise AssertionError("URL identity scanner must not regex-match sliced suffixes")

    monkeypatch.setattr(voice_profiles_module.re, "match", reject_per_character_regex)
    with pytest.raises(ValueError, match="public media URL"):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(third_party["authorization_id"]),
            display_name="Third-party voice",
            purpose="narration",
            source={
                "type": "download_url",
                "url": "https://public.example/" + "%61" * 512,
            },
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )


def test_authorization_file_accepts_base64_larger_than_short_text_limit(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path)
    evidence = b"x" * 1537

    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "authorization_file",
            "filename": "authorization.bin",
            "data_base64": base64.b64encode(evidence).decode(),
            "sha256": sha256(evidence).hexdigest(),
        },
    )

    assert store.read_evidence(
        "owner", str(authorization["authorization_id"])
    ) == ("authorization.bin", evidence)


@pytest.mark.parametrize("length", [2049, 8192])
def test_authorization_accepts_long_signed_license_urls(
    tmp_path: Path, length: int
) -> None:
    store = VoiceProfileStore(tmp_path)
    prefix = "https://rights.example/license?signature="
    url = prefix + "a" * (length - len(prefix))

    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={"kind": "license_url", "url": url},
    )

    assert authorization["evidence"]["url"] == url


def test_authorization_rejects_oversized_evidence_inputs_before_base64_decode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VoiceProfileStore(tmp_path)

    class SizedBase64(str):
        def __new__(cls, declared_length: int):
            instance = super().__new__(cls, "eA==")
            instance.declared_length = declared_length
            return instance

        def __len__(self) -> int:
            return self.declared_length

        def strip(self, *_args, **_kwargs):
            return self

    decode_calls: list[str] = []

    def decode_boundary(value: str, **_kwargs):
        decode_calls.append(value)
        return b"x"

    monkeypatch.setattr(base64, "b64decode", decode_boundary)
    common = {
        "owner_id": "owner",
        "voice_owner": "Third Party",
        "subject_kind": "third_party",
        "rights_basis": "written permission",
        "purposes": ["narration"],
        "expires_at": _future(),
        "created_by": "owner",
    }
    encoded_limit = 4 * ((MAX_VOICE_ARTIFACT_BYTES + 2) // 3)
    authorization = store.create_authorization(
        **common,
        evidence={
            "kind": "authorization_file",
            "filename": "authorization.bin",
            "data_base64": SizedBase64(encoded_limit),
            "sha256": sha256(b"x").hexdigest(),
        },
    )
    assert authorization["evidence"]["size"] == 1
    assert len(decode_calls) == 1

    with pytest.raises(ValueError, match="data_base64 is too long"):
        store.create_authorization(
            **common,
            evidence={
                "kind": "authorization_file",
                "filename": "authorization.bin",
                "data_base64": SizedBase64(encoded_limit + 1),
                "sha256": sha256(b"x").hexdigest(),
            },
        )
    assert len(decode_calls) == 1
    with pytest.raises(ValueError, match="data_base64 must be a string"):
        store.create_authorization(
            **common,
            evidence={
                "kind": "authorization_file",
                "filename": "authorization.bin",
                "data_base64": b"eA==",
                "sha256": sha256(b"x").hexdigest(),
            },
        )

    prefix = "https://rights.example/license?signature="
    with pytest.raises(ValueError, match="evidence.url is too long"):
        store.create_authorization(
            **common,
            evidence={
                "kind": "license_url",
                "url": prefix + "a" * (8193 - len(prefix)),
            },
        )


def test_voice_profile_json_routes_reject_oversized_bodies_before_parsing(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        status, profile, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/profiles",
            {
                "authorization_id": authorization["authorization_id"],
                "display_name": "Voice",
                "purpose": "narration",
                "source": {
                    "type": "download_url",
                    "url": "https://media.example/voice.wav",
                },
                "speaker": {
                    "count": 1,
                    "target_id": "speaker-1",
                    "confirmed": True,
                },
                "padding": "x" * (64 * 1024),
            },
            headers=local_headers(host, port),
        )
        assert status == 400, profile
        assert profile == {
            "error": "bad_request",
            "detail": "JSON body exceeds size limit",
        }

        status, authorization_error = _request_with_declared_json_size(
            host,
            port,
            "/api/voice/authorizations",
            96 * 1024 * 1024,
        )
        assert status == 400, authorization_error
        assert authorization_error == {
            "error": "bad_request",
            "detail": "JSON body exceeds size limit",
        }


@pytest.mark.parametrize(
    "path",
    [
        "/api/voice/profiles",
        "/api/voice/profiles/missing/usage",
        "/api/workers/local-worker/voice-profiles/claim",
        "/api/workers/local-worker/voice-local-files",
        "/api/workers/local-worker/voice-local-files/missing/cancel",
    ],
)
def test_small_voice_json_routes_reject_declared_oversize_before_reading(
    tmp_path: Path, path: str
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, body = _request_with_declared_json_size(
            host, port, path, 64 * 1024 + 1
        )

    assert status == 400
    assert body == {
        "error": "bad_request",
        "detail": "JSON body exceeds size limit",
    }


def test_voice_completion_and_failure_preflight_lease_before_body_read(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        for action, declared_size in (
            ("complete", 200 * 1024 * 1024),
            ("fail", 64 * 1024 + 1),
        ):
            status, body = _request_with_declared_json_size(
                host,
                port,
                f"/api/workers/worker/voice-profiles/missing/{action}",
                declared_size,
            )
            assert status == 409, body
            assert body["error"] == "voice_lease_conflict"

        authorization = _authorization(host, port)
        status, created = _create_profile(
            host, port, str(authorization["authorization_id"])
        )
        assert status == 202, created
        _register_voice_worker(host, port, "worker")
        lease = _claim_voice_profile(host, port, "worker")
        assert lease is not None
        store = VoiceProfileStore(workspace)
        with sqlite3.connect(store.database_path) as connection:
            connection.execute(
                "UPDATE voice_profile_jobs SET lease_expires_at = ? WHERE lease_id = ?",
                (_past(), str(lease["lease_id"])),
            )
        for action, declared_size in (
            ("complete", 200 * 1024 * 1024),
            ("fail", 64 * 1024 + 1),
        ):
            status, body = _request_with_declared_json_size(
                host,
                port,
                f"/api/workers/worker/voice-profiles/{lease['lease_id']}/{action}",
                declared_size,
            )
            assert status == 409, body
            assert body["error"] == "voice_lease_conflict"


def test_authorization_evidence_reader_never_uses_unbounded_path_read_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VoiceProfileStore(tmp_path)
    data = b"signed authorization evidence"
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "authorization_file",
            "filename": "authorization.txt",
            "data_base64": base64.b64encode(data).decode(),
            "sha256": sha256(data).hexdigest(),
        },
    )

    def reject_read_bytes(_path: Path) -> bytes:
        raise AssertionError("authorization evidence must use a bounded fd reader")

    monkeypatch.setattr(Path, "read_bytes", reject_read_bytes)
    filename, loaded = store.read_evidence(
        "owner", str(authorization["authorization_id"])
    )

    assert filename == "authorization.txt"
    assert loaded == data


@pytest.mark.parametrize(
    ("mutation_timing", "mutation"),
    [
        ("before_open", "replace"),
        ("before_open", "grow"),
        ("before_open", "shrink"),
        ("before_open", "oversize"),
        ("after_open", "replace"),
        ("after_open", "grow"),
        ("after_open", "shrink"),
    ],
)
def test_authorization_evidence_reader_is_fd_stable_and_bounded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation_timing: str,
    mutation: str,
) -> None:
    store = VoiceProfileStore(tmp_path)
    data = b"signed authorization evidence"
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence={
            "kind": "authorization_file",
            "filename": "authorization.txt",
            "data_base64": base64.b64encode(data).decode(),
            "sha256": sha256(data).hexdigest(),
        },
    )
    evidence_path = store.evidence_dir / (
        f"{authorization['authorization_id']}.evidence"
    )
    original_open = Path.open
    read_sizes: list[int] = []

    def mutate() -> None:
        if mutation == "replace":
            replacement = tmp_path / "replacement.evidence"
            with original_open(replacement, "wb") as output:
                output.write(b"x" * len(data))
            os.replace(replacement, evidence_path)
        elif mutation == "grow":
            with original_open(evidence_path, "ab") as output:
                output.write(b"extra")
        elif mutation == "shrink":
            with original_open(evidence_path, "r+b") as output:
                output.truncate(len(data) - 1)
        else:
            with original_open(evidence_path, "r+b") as output:
                output.truncate(MAX_VOICE_ARTIFACT_BYTES + 1)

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
            path == evidence_path
            and "rb" in mode
            and mutation_timing == "before_open"
        ):
            mutate()
        handle = original_open(path, *args, **kwargs)
        if path == evidence_path and "rb" in mode:
            return MutatingFile(handle)
        return handle

    monkeypatch.setattr(Path, "open", mutating_open)
    if mutation == "replace" and mutation_timing == "after_open":
        _, loaded = store.read_evidence(
            "owner", str(authorization["authorization_id"])
        )
        assert loaded == data
    else:
        with pytest.raises(RuntimeError, match="authorization evidence"):
            store.read_evidence("owner", str(authorization["authorization_id"]))
    if mutation_timing == "before_open" and mutation in {"grow", "shrink", "oversize"}:
        assert read_sizes == []
    else:
        assert read_sizes
        assert all(0 < size <= 1024 * 1024 for size in read_sizes)


@pytest.mark.parametrize("mutation", ["corrupt", "replace", "grow", "oversize"])
def test_authorization_evidence_api_returns_stable_integrity_error(
    tmp_path: Path, mutation: str
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    data = b"signed authorization evidence"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(
            host,
            port,
            subject_kind="third_party",
            evidence={
                "kind": "authorization_file",
                "filename": "authorization.txt",
                "data_base64": base64.b64encode(data).decode(),
                "sha256": sha256(data).hexdigest(),
            },
        )
        evidence_path = workspace / "voice-studio" / "evidence" / (
            f"{authorization['authorization_id']}.evidence"
        )
        if mutation == "corrupt":
            evidence_path.write_bytes(b"x" * len(data))
        elif mutation == "replace":
            replacement = tmp_path / "api-replacement.evidence"
            replacement.write_bytes(b"y" * len(data))
            os.replace(replacement, evidence_path)
        elif mutation == "grow":
            with evidence_path.open("ab") as output:
                output.write(b"extra")
        else:
            with evidence_path.open("r+b") as output:
                output.truncate(MAX_VOICE_ARTIFACT_BYTES + 1)

        status, body = _read_bytes(
            host,
            port,
            f"/api/voice/authorizations/{authorization['authorization_id']}/evidence",
            local_headers(host, port),
        )

        assert status == 409
        payload = json.loads(body.decode("utf-8"))
        assert payload["error"] == "voice_evidence_integrity_failed"
        assert "authorization evidence" in payload["detail"]


def test_multi_speaker_requires_confirmation_and_worker_cannot_submit_mixed_voice(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        status, unconfirmed = _create_profile(
            host,
            port,
            authorization_id,
            speaker={"count": 2, "target_id": "speaker-a", "confirmed": False},
        )
        assert status == 409
        assert unconfirmed["error"] == "speaker_confirmation_required"

        status, ambiguous = _create_profile(
            host,
            port,
            authorization_id,
            source={
                "type": "download_url",
                "url": "https://media.example/group.wav",
                "mixed_audio": True,
            },
            speaker={"count": 1, "target_id": "speaker-a", "confirmed": True},
        )
        assert status == 409
        assert ambiguous["error"] == "speaker_confirmation_required"

        status, created = _create_profile(
            host,
            port,
            authorization_id,
            source={
                "type": "download_url",
                "url": "https://media.example/group.wav",
                "mixed_audio": True,
            },
            speaker={
                "count": 2,
                "target_id": "speaker-a",
                "confirmed": True,
            },
        )
        assert status == 202, created
        _register_voice_worker(host, port, "fake-speaker-worker")
        lease = _claim_voice_profile(host, port, "fake-speaker-worker")
        assert lease is not None
        assert "segments" not in lease["input"]["speaker"]

        status, mixed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/fake-speaker-worker/voice-profiles/{lease['lease_id']}/complete",
            _worker_result(speaker_id="speaker-a", isolated=False),
        )
        assert status == 400
        assert mixed["error"] == "bad_request"

        status, wrong, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/fake-speaker-worker/voice-profiles/{lease['lease_id']}/complete",
            _worker_result(speaker_id="speaker-b"),
        )
        assert status == 400
        assert wrong["error"] == "bad_request"

        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/fake-speaker-worker/voice-profiles/{lease['lease_id']}/complete",
            _worker_result(speaker_id="speaker-a"),
        )
        assert status == 200, completed
        assert completed["profile"]["segments"][0]["recommended"] is True
        assert completed["profile"]["segments"][0]["speaker_id"] == "speaker-a"


def test_profile_discovers_speakers_before_user_selects_without_manual_fields(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    preview = b"RIFF-system-speaker-preview"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/voice/profiles",
            {
                "authorization_id": authorization["authorization_id"],
                "display_name": "Discovered voice",
                "purpose": "narration",
                "source": {
                    "type": "download_url",
                    "url": "https://media.example/group.wav",
                    "mixed_audio": True,
                },
            },
            headers=local_headers(host, port),
        )
        assert status == 202, created
        profile_id = str(created["profile"]["profile_id"])
        assert created["profile"]["speaker"] is None

        _register_voice_worker(host, port, "speaker-worker")
        lease = _claim_voice_profile(host, port, "speaker-worker")
        assert lease is not None
        assert lease["input"]["speaker_selection_required"] is True
        assert "speaker" not in lease["input"]

        candidate_result = {
            "speaker_candidates": [
                {
                    "candidate_id": "speaker-1",
                    "ordinal": 1,
                    "segments": [{"start_ms": 100, "end_ms": 2100}],
                    "data_base64": base64.b64encode(preview).decode("ascii"),
                    "sha256": sha256(preview).hexdigest(),
                },
                {
                    "candidate_id": "speaker-2",
                    "ordinal": 2,
                    "segments": [{"start_ms": 2200, "end_ms": 4200}],
                    "data_base64": base64.b64encode(preview + b"2").decode("ascii"),
                    "sha256": sha256(preview + b"2").hexdigest(),
                },
            ],
            "source_sha256": sha256(b"source").hexdigest(),
            "backend_revision": "fake-voice-profile-v1",
        }
        status, discovered, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/speaker-worker/voice-profiles/{lease['lease_id']}/complete",
            candidate_result,
        )
        assert status == 200, discovered
        assert discovered["profile"]["status"] == "selection_required"
        assert [
            candidate["candidate_id"]
            for candidate in discovered["profile"]["speaker_candidates"]
        ] == ["speaker-1", "speaker-2"]
        assert all(
            "data_base64" not in candidate
            for candidate in discovered["profile"]["speaker_candidates"]
        )

        preview_status, preview_body = _read_bytes(
            host,
            port,
            f"/api/voice/profiles/{profile_id}/speaker-candidates/speaker-2/audio",
            local_headers(host, port),
        )
        assert preview_status == 200
        assert preview_body == preview + b"2"

        status, selected, _ = request_json(
            host,
            port,
            "POST",
            f"/api/voice/profiles/{profile_id}/speaker-selection",
            {"candidate_id": "speaker-2"},
            headers=local_headers(host, port),
        )
        assert status == 200, selected
        assert selected["profile"]["status"] == "queued"
        assert selected["profile"]["speaker"] == {
            "count": 2,
            "target_id": "speaker-2",
            "confirmed": True,
            "segments": [{"start_ms": 2200, "end_ms": 4200}],
        }

        extraction = _claim_voice_profile(host, port, "speaker-worker")
        assert extraction is not None
        assert extraction["input"]["speaker"] == selected["profile"]["speaker"]
        assert not (
            workspace / "voice-studio/speaker-candidates" / profile_id
        ).exists()
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/speaker-worker/voice-profiles/{extraction['lease_id']}/complete",
            _worker_result(
                speaker_id="speaker-2",
                source_sha256=sha256(b"source").hexdigest(),
            ),
        )
        assert status == 200, completed
        assert completed["profile"]["status"] == "ready"


def test_media_subscription_worker_local_and_relay_sources_use_one_profile_contract(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    local_original = tmp_path / "worker-original.wav"
    local_original.write_bytes(b"worker-owned-original")
    original_digest = sha256(local_original.read_bytes()).hexdigest()

    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])

        status, media, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {
                "url": "https://www.youtube.com/watch?v=voiceprofile1",
                "discovery": {"kind": "rss", "id": "feed-item-1", "label": "Feed"},
            },
            headers=local_headers(host, port),
        )
        assert status == 202
        media_id = str(media["media"]["media_id"])
        timed_segments = json.dumps(
            [
                {"start": 0.0, "end": 1.5, "text": "Other", "speaker": "speaker-b"},
                {"start": 1.5, "end": 4.0, "text": "Target", "speaker": "speaker-a"},
                {"start": 4.0, "end": 6.0, "text": "Target", "speaker": "speaker-a"},
            ]
        ).encode()
        timed_path = (
            workspace / "media_artifacts" / media_id / "timed_segments.json"
        )
        timed_path.parent.mkdir(parents=True, exist_ok=True)
        timed_path.write_bytes(timed_segments)
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            stage = connection.execute(
                """
                SELECT s.stage_id FROM processing_stages AS s
                JOIN processing_targets AS t ON t.target_id = s.target_id
                WHERE t.media_id = ? AND s.kind = 'transcribe'
                """,
                (media_id,),
            ).fetchone()
            assert stage is not None
            connection.execute(
                """
                INSERT INTO media_artifacts (
                    artifact_id, media_id, stage_id, kind, relative_path,
                    sha256, size_bytes, created_at
                ) VALUES (?, ?, ?, 'timed_segments', ?, ?, ?, ?)
                """,
                (
                    "voice-profile-timed-segments",
                    media_id,
                    str(stage[0]),
                    str(timed_path.relative_to(workspace)),
                    sha256(timed_segments).hexdigest(),
                    len(timed_segments),
                    datetime.now(UTC).isoformat(),
                ),
            )
        for source_type in ("media_inbox", "subscription_video"):
            status, profile = _create_profile(
                host,
                port,
                authorization_id,
                source={"type": source_type, "media_id": media_id},
                speaker=(
                    {
                        "count": 2,
                        "target_id": "speaker-a",
                        "confirmed": True,
                    }
                    if source_type == "media_inbox"
                    else None
                ),
            )
            assert status == 202, profile
            assert profile["profile"]["source"]["media_id"] == media_id
            assert profile["profile"]["source"]["url"].startswith("https://www.youtube.com/")
            if source_type == "media_inbox":
                assert profile["profile"]["speaker"]["segments"] == [
                    {"start_ms": 1500, "end_ms": 6000}
                ]

        _register_voice_worker(host, port, "other-worker")
        _register_voice_worker(host, port, "local-file-worker")
        status, registered = _register_voice_local_handoff(
            host,
            port,
            "local-file-worker",
            str(authorization["created_by"]),
            local_original,
        )
        assert status == 201, registered
        handoff = registered["handoff"]
        assert "path" not in handoff
        status, local_profile = _create_profile(
            host,
            port,
            authorization_id,
            source={
                "type": "worker_local",
                "handoff_id": str(handoff["handoff_id"]),
            },
        )
        assert status == 202, local_profile
        assert "path" not in local_profile["profile"]["source"]
        # The two earlier media profiles are claimable by any Worker. Drain them first.
        for index in range(2):
            lease = _claim_voice_profile(host, port, "other-worker")
            assert lease is not None
            if index == 0:
                assert lease["input"]["speaker"]["segments"] == [
                    {"start_ms": 1500, "end_ms": 6000}
                ]
            status, _, _ = request_json(
                host,
                port,
                "POST",
                f"/api/workers/other-worker/voice-profiles/{lease['lease_id']}/complete",
                _worker_result(
                    speaker_id=str(lease["input"]["speaker"]["target_id"])
                ),
            )
            assert status == 200
        assert _claim_voice_profile(host, port, "other-worker") is None
        local_lease = _claim_voice_profile(host, port, "local-file-worker")
        assert local_lease is not None
        assert local_lease["input"]["source"]["path"] == str(local_original)
        assert local_lease["input"]["source"]["sha256"] == original_digest
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/local-file-worker/voice-profiles/{local_lease['lease_id']}/complete",
            _worker_result(source_sha256=original_digest),
        )
        assert status == 200
        assert local_original.read_bytes() == b"worker-owned-original"
        assert sha256(local_original.read_bytes()).hexdigest() == original_digest

        # A third device uploads through #14's relay, explicitly for voice reference use.
        relay_body = b"third-device-reference"
        status, relay_created, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "third.wav",
                "total_size": len(relay_body),
                "sha256": sha256(relay_body).hexdigest(),
                "chunk_size": len(relay_body),
                "purpose": "voice_reference",
                "authorization_id": authorization_id,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, relay_created
        relay_id = str(relay_created["upload"]["session_id"])
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{relay_id}/chunks",
            {
                "chunk_number": 0,
                "data_base64": base64.b64encode(relay_body).decode(),
                "sha256": sha256(relay_body).hexdigest(),
            },
            headers=local_headers(host, port),
        )
        assert status == 200
        status, finalized, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{relay_id}/finalize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200, finalized
        assert finalized["upload"]["purpose"] == "voice_reference"
        assert "media" not in finalized

        status, relay_profile = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": relay_id},
        )
        assert status == 202, relay_profile
        status, relay_worker_identity, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Relay voice worker", "role": "worker"},
            headers=local_headers(host, port),
        )
        assert status == 201
        relay_worker_id = str(relay_worker_identity["identity"]["identity_id"])
        relay_worker_headers = proxy_headers(
            token=str(relay_worker_identity["credential"])
        )
        _register_voice_worker(
            host,
            port,
            relay_worker_id,
            headers=relay_worker_headers,
        )
        relay_lease = _claim_voice_profile(
            host,
            port,
            relay_worker_id,
            headers=relay_worker_headers,
        )
        assert relay_lease is not None
        assert relay_lease["input"]["source"]["relay_token"]
        assert relay_lease["input"]["source"]["session_id"] == relay_id
        relay_download_headers = dict(relay_worker_headers)
        relay_download_headers.pop("Origin", None)
        relay_download_headers["X-SoVoice-Lease"] = str(relay_lease["lease_id"])
        relay_download_headers["X-SoVoice-Relay-Grant"] = str(
            relay_lease["input"]["source"]["relay_token"]
        )
        status, downloaded = _read_bytes(
            host, port, "/api/relay/download", relay_download_headers
        )
        assert status == 200
        assert downloaded == relay_body
        status, failed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/{relay_worker_id}/voice-profiles/{relay_lease['lease_id']}/fail",
            {
                "error_code": "voice_extraction_failed",
                "message": "test failure",
                "retryable": False,
            },
            headers=relay_worker_headers,
        )
        assert status == 200, failed
        assert failed["profile"]["status"] == "failed"
        assert failed["relay"]["status"] == "recoverable"
        assert failed["relay"]["recovery_expires_at"]
        assert (workspace / "file-relay" / "files" / f"{relay_id}.relay").exists()


@pytest.mark.parametrize(
    "failure_mode",
    [
        "before_claim",
        "during_grant",
        "runtime_error",
        "registration_unavailable",
        "registration_runtime_error",
    ],
)
def test_voice_profile_claim_expires_relay_without_leaking_worker_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_mode: str
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    relay_stores: list[FileRelayStore] = []

    class ExpiringRelayStore(FileRelayStore):
        failed_once = False
        grant_calls = 0

        def issue_download_grant(self, *args, **kwargs):
            self.grant_calls += 1
            if failure_mode == "during_grant":
                now[0] += timedelta(seconds=11)
            if failure_mode == "runtime_error" and not self.failed_once:
                self.failed_once = True
                raise RuntimeError("simulated relay database outage")
            if failure_mode == "registration_unavailable" and self.grant_calls == 2:
                now[0] += timedelta(seconds=11)
            if (
                failure_mode == "registration_runtime_error"
                and self.grant_calls == 2
            ):
                raise RuntimeError("simulated registration re-grant outage")
            return super().issue_download_grant(*args, **kwargs)

    def relay_store(root: Path) -> FileRelayStore:
        store = ExpiringRelayStore(
            root,
            clock=lambda: now[0],
            upload_ttl_seconds=10,
            grant_ttl_seconds=60,
        )
        relay_stores.append(store)
        return store

    monkeypatch.setattr(web_module, "FileRelayStore", relay_store)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = b"expiring-voice-reference"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "expiring.wav",
                "total_size": len(body),
                "sha256": sha256(body).hexdigest(),
                "chunk_size": len(body),
                "purpose": "voice_reference",
                "authorization_id": authorization_id,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, created
        session_id = str(created["upload"]["session_id"])
        status, chunked, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/chunks",
            {
                "chunk_number": 0,
                "data_base64": base64.b64encode(body).decode(),
                "sha256": sha256(body).hexdigest(),
            },
            headers=local_headers(host, port),
        )
        assert status == 200, chunked
        status, finalized, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/finalize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200, finalized
        status, created_profile = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, created_profile
        profile_id = str(created_profile["profile"]["profile_id"])
        _register_voice_worker(host, port, "expired-relay-worker")

        if failure_mode.startswith("registration_"):
            assert _claim_voice_profile(host, port, "expired-relay-worker") is not None
            status, registered, _ = request_json(
                host,
                port,
                "POST",
                "/api/workers/register",
                _voice_worker_descriptor("expired-relay-worker"),
            )
            assert status == 200, registered
            assert registered["voice_profile_leases"] == []
            status, profile, _ = request_json(
                host,
                port,
                "GET",
                f"/api/voice/profiles/{profile_id}",
                headers=local_headers(host, port),
            )
            assert status == 200, profile
            if failure_mode == "registration_unavailable":
                assert profile["profile"]["status"] == "failed"
                assert profile["profile"]["job"]["error_code"] == "relay_expired"
                assert relay_stores[0].get_upload(session_id)["status"] == "expired"
                assert not relay_stores[0].relay_path(session_id).exists()
            else:
                assert profile["profile"]["status"] == "queued"
                assert profile["profile"]["job"]["error_code"] == "relay_grant_failed"
                assert relay_stores[0].get_upload(session_id)["status"] == "bound"
                assert relay_stores[0].relay_path(session_id).exists()
                assert _claim_voice_profile(
                    host, port, "expired-relay-worker"
                ) is not None
            return

        if failure_mode == "before_claim":
            now[0] += timedelta(seconds=11)
        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/expired-relay-worker/voice-profiles/claim",
            {},
        )
        if failure_mode == "before_claim":
            assert status == 200, claimed
            assert claimed["lease"] is None
        elif failure_mode == "runtime_error":
            assert status == 503, claimed
            assert claimed["error"] == "relay_grant_failed"
        else:
            assert status == 409, claimed
            assert claimed["error"] == "relay_unavailable"
        status, profile, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/profiles/{profile_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, profile
        if failure_mode == "runtime_error":
            assert profile["profile"]["status"] == "queued"
            assert profile["profile"]["job"]["error_code"] == "relay_grant_failed"
            assert relay_stores[0].get_upload(session_id)["status"] == "bound"
            assert relay_stores[0].relay_path(session_id).exists()
            assert _claim_voice_profile(host, port, "expired-relay-worker") is not None
        else:
            assert profile["profile"]["status"] == "failed"
            assert profile["profile"]["job"]["error_code"] == "relay_expired"
            assert relay_stores[0].get_upload(session_id)["status"] == "expired"
            assert not relay_stores[0].relay_path(session_id).exists()


@pytest.mark.parametrize(
    "failure_mode",
    [
        "before_claim",
        "during_grant",
        "runtime_error",
        "os_error",
        "sqlite_error",
        "registration_unavailable",
        "registration_runtime_error",
    ],
)
def test_local_worker_claim_expires_relay_without_leaking_worker_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    workspace = tmp_path / "workspace"
    media_store = MediaStore(workspace)
    voice_store = VoiceProfileStore(workspace)
    relay_store = FileRelayStore(
        workspace / "file-relay",
        clock=lambda: now[0],
        upload_ttl_seconds=10,
        grant_ttl_seconds=60,
    )
    client = worker_runtime.LocalWorkerClient(
        media_store,
        voice_store=voice_store,
        relay_store=relay_store,
    )
    config = load_config(base_dir=make_base_dir(tmp_path), profile="default")
    config.asr.backend = "fake"
    descriptor = worker_runtime.build_worker_descriptor(
        config, worker_id="local-expired-worker", mode="all_in_one"
    )
    client.register(descriptor)
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    body = b"local-expiring-relay"
    upload = relay_store.create_upload(
        "owner",
        "expiring.wav",
        len(body),
        sha256(body).hexdigest(),
        chunk_size=len(body),
        purpose="voice_reference",
        authorization_id=str(authorization["authorization_id"]),
    )
    session_id = str(upload["session_id"])
    relay_store.append_chunk(
        session_id, "owner", 0, body, sha256(body).hexdigest()
    )
    relay_store.finalize_upload(session_id, "owner")
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Expiring local relay",
        purpose="narration",
        source={
            "type": "relay_upload",
            "session_id": session_id,
            "filename": "expiring.wav",
            "sha256": sha256(body).hexdigest(),
        },
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    relay_store.mark_voice_bound(session_id, str(profile["profile_id"]))
    original_issue = relay_store.issue_download_grant

    def fail_during_grant(*args, **kwargs):
        if failure_mode in {"during_grant", "registration_unavailable"}:
            now[0] += timedelta(seconds=11)
            return original_issue(*args, **kwargs)
        if failure_mode in {"runtime_error", "registration_runtime_error"}:
            raise RuntimeError("simulated grant runtime failure")
        if failure_mode == "os_error":
            raise OSError("simulated grant storage failure")
        raise sqlite3.OperationalError("simulated grant database failure")

    if failure_mode.startswith("registration_"):
        assert client.claim_voice_profile("local-expired-worker") is not None
        monkeypatch.setattr(relay_store, "issue_download_grant", fail_during_grant)
        restarted = worker_runtime.LocalWorkerClient(
            media_store,
            voice_store=voice_store,
            relay_store=relay_store,
        )
        registration = restarted.register(descriptor)
        assert registration["voice_profile_leases"] == []
        failed = voice_store.get_profile("owner", str(profile["profile_id"]))
        assert voice_store.active_worker_leases("local-expired-worker") == []
        if failure_mode == "registration_unavailable":
            assert failed["status"] == "failed"
            assert failed["job"]["error_code"] == "relay_expired"
            assert relay_store.get_upload(session_id)["status"] == "expired"
            assert not relay_store.relay_path(session_id).exists()
        else:
            assert failed["status"] == "queued"
            assert failed["job"]["error_code"] == "relay_grant_failed"
            assert relay_store.get_upload(session_id)["status"] == "bound"
            assert relay_store.relay_path(session_id).exists()
            monkeypatch.setattr(relay_store, "issue_download_grant", original_issue)
            assert restarted.claim_voice_profile("local-expired-worker") is not None
        return
    if failure_mode == "before_claim":
        now[0] += timedelta(seconds=11)
    else:
        monkeypatch.setattr(relay_store, "issue_download_grant", fail_during_grant)

    assert client.claim_voice_profile("local-expired-worker") is None
    failed = voice_store.get_profile("owner", str(profile["profile_id"]))
    assert voice_store.active_worker_leases("local-expired-worker") == []
    if failure_mode in {"before_claim", "during_grant"}:
        assert failed["status"] == "failed"
        assert failed["job"]["status"] == "failed"
        assert failed["job"]["error_code"] == "relay_expired"
        assert relay_store.get_upload(session_id)["status"] == "expired"
        assert not relay_store.relay_path(session_id).exists()
    else:
        assert failed["status"] == "queued"
        assert failed["job"]["status"] == "queued"
        assert failed["job"]["error_code"] == "relay_grant_failed"
        assert relay_store.get_upload(session_id)["status"] == "bound"
        assert relay_store.relay_path(session_id).exists()
        monkeypatch.setattr(relay_store, "issue_download_grant", original_issue)
        assert client.claim_voice_profile("local-expired-worker") is not None


def test_worker_local_handoff_rejects_user_paths_other_owners_and_replay(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    local_file = tmp_path / "private-worker-file.wav"
    local_file.write_bytes(b"private-worker-audio")

    with running_server(base_dir, workspace) as (host, port):
        owner_authorization = _authorization(host, port)
        owner_id = str(owner_authorization["created_by"])
        status, worker_identity, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Voice handoff Worker", "role": "worker"},
            headers=local_headers(host, port),
        )
        assert status == 201
        worker_id = str(worker_identity["identity"]["identity_id"])
        worker_headers = proxy_headers(token=str(worker_identity["credential"]))
        _register_voice_worker(host, port, worker_id, headers=worker_headers)
        status, registered = _register_voice_local_handoff(
            host,
            port,
            worker_id,
            owner_id,
            local_file,
            headers=worker_headers,
        )
        assert status == 201
        handoff_id = str(registered["handoff"]["handoff_id"])
        assert "path" not in registered["handoff"]

        status, forged_path = _create_profile(
            host,
            port,
            str(owner_authorization["authorization_id"]),
            source={
                "type": "worker_local",
                "worker_id": worker_id,
                "path": "/tmp/forged.wav",
                "filename": "forged.wav",
                "sha256": "0" * 64,
            },
        )
        assert status == 400
        assert forged_path["error"] == "bad_request"

        status, forged_handoff = _create_profile(
            host,
            port,
            str(owner_authorization["authorization_id"]),
            source={"type": "worker_local", "handoff_id": "f" * 32},
        )
        assert status == 404
        assert forged_handoff["error"] == "voice_source_not_found"

        status, other_identity, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Other user", "role": "user"},
            headers=local_headers(host, port),
        )
        assert status == 201
        other_headers = proxy_headers(token=str(other_identity["credential"]))
        other_authorization = _authorization(host, port, headers=other_headers)
        status, other_owner = _create_profile(
            host,
            port,
            str(other_authorization["authorization_id"]),
            source={"type": "worker_local", "handoff_id": handoff_id},
            headers=other_headers,
        )
        assert status == 404
        assert other_owner["error"] == "voice_source_not_found"

        status, created = _create_profile(
            host,
            port,
            str(owner_authorization["authorization_id"]),
            source={"type": "worker_local", "handoff_id": handoff_id},
        )
        assert status == 202
        assert created["profile"]["source"]["handoff_id"] == handoff_id
        assert "path" not in created["profile"]["source"]

        status, replayed = _create_profile(
            host,
            port,
            str(owner_authorization["authorization_id"]),
            source={"type": "worker_local", "handoff_id": handoff_id},
        )
        assert status == 409
        assert replayed["error"] == "voice_source_unavailable"

        status, cancellable = _register_voice_local_handoff(
            host,
            port,
            worker_id,
            owner_id,
            local_file,
            headers=worker_headers,
        )
        assert status == 201
        cancellable_id = str(cancellable["handoff"]["handoff_id"])
        status, cancelled, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/{worker_id}/voice-local-files/{cancellable_id}/cancel",
            {},
            headers=worker_headers,
        )
        assert status == 200
        assert cancelled["handoff"]["status"] == "cancelled"
        assert "path" not in cancelled["handoff"]
        status, cancelled_use = _create_profile(
            host,
            port,
            str(owner_authorization["authorization_id"]),
            source={"type": "worker_local", "handoff_id": cancellable_id},
        )
        assert status == 409
        assert cancelled_use["error"] == "voice_source_unavailable"

        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            events = [
                row[0]
                for row in connection.execute(
                    """
                    SELECT event FROM voice_profile_audit_events
                    WHERE owner_id = ? ORDER BY event_id
                    """,
                    (owner_id,),
                ).fetchall()
            ]
        assert "voice_local_handoff_consumed" in events
        assert "voice_local_handoff_cancelled" in events


def test_worker_can_cancel_handoff_and_expired_handoff_stays_unusable(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    workspace = tmp_path / "workspace"
    media_store = MediaStore(workspace)
    media_store.register_worker(
        "voice-worker",
        ["voice_profile_extraction"],
        software_version="test",
        model_revisions={"voice_profile_extraction": "fake-v1"},
        slots={"voice_profile_extraction": 1},
        mode="all_in_one",
    )
    store = VoiceProfileStore(workspace, clock=lambda: now[0])
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Owner",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=(now[0] + timedelta(hours=1)).isoformat(),
        created_by="owner",
        evidence=None,
    )
    handoff = store.create_local_file_handoff(
        worker_id="voice-worker",
        owner_id="owner",
        path="/worker/private/reference.wav",
        filename="reference.wav",
        sha256_digest="a" * 64,
        size=123,
    )
    cancelled = store.cancel_local_file_handoff(
        "voice-worker", str(handoff["handoff_id"])
    )
    assert cancelled["status"] == "cancelled"
    assert "path" not in cancelled
    with pytest.raises(VoiceProfileConflictError):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Cancelled",
            purpose="narration",
            source={"type": "worker_local", "handoff_id": handoff["handoff_id"]},
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )

    expiring = store.create_local_file_handoff(
        worker_id="voice-worker",
        owner_id="owner",
        path="/worker/private/expiring.wav",
        filename="expiring.wav",
        sha256_digest="b" * 64,
        size=456,
    )
    now[0] += timedelta(minutes=11)
    with pytest.raises(VoiceProfileConflictError):
        store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Expired",
            purpose="narration",
            source={"type": "worker_local", "handoff_id": expiring["handoff_id"]},
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )
    assert store.get_local_file_handoff(
        "voice-worker", str(expiring["handoff_id"])
    )["status"] == "expired"


def test_profile_owner_isolation_and_restart_recovery(tmp_path: Path) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        users: list[tuple[str, str]] = []
        for name in ("owner-a", "owner-b"):
            status, created, _ = request_json(
                host,
                port,
                "POST",
                "/api/identities",
                {"name": name, "role": "user"},
                headers=local_headers(host, port),
            )
            assert status == 201
            users.append((str(created["identity"]["identity_id"]), str(created["credential"])))
        owner_a_headers = proxy_headers(token=users[0][1])
        owner_b_headers = proxy_headers(token=users[1][1])
        authorization = _authorization(host, port, headers=owner_a_headers)
        status, created = _create_profile(
            host,
            port,
            str(authorization["authorization_id"]),
            headers=owner_a_headers,
        )
        assert status == 202
        profile_id = str(created["profile"]["profile_id"])

        status, hidden, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/profiles/{profile_id}",
            headers=owner_b_headers,
        )
        assert status == 404
        assert hidden["error"] == "voice_profile_not_found"
        status, _, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/profiles/{profile_id}",
            headers=owner_b_headers,
        )
        assert status == 404

    # State is SQLite-backed and queued work survives a Hub restart.
    with running_server(base_dir, workspace) as (host, port):
        status, profile, _ = request_json(
            host,
            port,
            "GET",
            f"/api/voice/profiles/{profile_id}",
            headers=owner_a_headers,
        )
        assert status == 200, profile
        assert profile["profile"]["status"] == "queued"


def test_deleting_profile_reconciles_after_filesystem_crash(tmp_path: Path, monkeypatch) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = VoiceProfileStore(tmp_path, clock=lambda: now)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=(now + timedelta(days=1)).isoformat(),
        created_by="owner",
        evidence=None,
    )
    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    profile_dir = store.profiles_dir / str(profile["profile_id"])
    profile_dir.mkdir(parents=True)
    (profile_dir / "orphan.bin").write_bytes(b"asset")

    original_rmtree = __import__("shutil").rmtree
    monkeypatch.setattr(
        "sovoice.voice_profiles.shutil.rmtree",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("busy")),
    )
    with pytest.raises(OSError, match="busy"):
        store.delete_profile("owner", str(profile["profile_id"]))
    assert store.get_profile("owner", str(profile["profile_id"]))["status"] == "deleting"

    monkeypatch.setattr("sovoice.voice_profiles.shutil.rmtree", original_rmtree)
    restarted = VoiceProfileStore(tmp_path, clock=lambda: now)
    assert restarted.get_profile("owner", str(profile["profile_id"]))["status"] == "deleted"
    assert not profile_dir.exists()


def test_generation_permission_rechecks_scope_and_expiry_after_profile_is_ready(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = VoiceProfileStore(tmp_path, clock=lambda: now)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=(now + timedelta(hours=1)).isoformat(),
        created_by="owner",
        evidence=None,
    )
    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    worker = _voice_worker()
    lease = store.claim_profile("worker", worker)
    assert lease is not None
    store.complete_profile("worker", str(lease["lease_id"]), _worker_result())

    with pytest.raises(VoiceProfileConflictError) as out_of_scope:
        store.authorize_usage("owner", str(profile["profile_id"]), "advertising")
    assert getattr(out_of_scope.value, "code", None) == "authorization_out_of_scope"

    now += timedelta(hours=2)
    with pytest.raises(VoiceProfileConflictError) as expired:
        store.authorize_usage("owner", str(profile["profile_id"]), "narration")
    assert getattr(expired.value, "code", None) == "authorization_expired"
    assert store.list_usage_audits("owner") == []


def test_restart_reconciles_voice_relay_from_profile_tombstone_after_delete_crash(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    state = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    voice_store = state.voice_store()
    relay_store = state.relay_store()
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    body = b"relay-reference"
    upload = relay_store.create_upload(
        "owner",
        "voice.wav",
        len(body),
        sha256(body).hexdigest(),
        chunk_size=len(body),
        purpose="voice_reference",
        authorization_id=str(authorization["authorization_id"]),
    )
    relay_store.append_chunk(
        str(upload["session_id"]),
        "owner",
        0,
        body,
        sha256(body).hexdigest(),
    )
    relay_store.finalize_upload(str(upload["session_id"]), "owner")
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={
            "type": "relay_upload",
            "session_id": str(upload["session_id"]),
            "filename": "voice.wav",
            "sha256": sha256(body).hexdigest(),
        },
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    relay_store.mark_voice_bound(
        str(upload["session_id"]), str(profile["profile_id"])
    )

    # Crash boundary: the profile tombstone committed, but relay cleanup never ran.
    deleted = voice_store.delete_profile("owner", str(profile["profile_id"]))
    assert deleted["status"] == "deleted"
    assert deleted["source"] is None
    assert relay_store.get_upload(str(upload["session_id"]))["status"] == "bound"
    assert relay_store.relay_path(str(upload["session_id"])).exists()

    restarted = _ServerConfig(
        base_dir=base_dir,
        profile="default",
        workspace_override=str(workspace),
    )
    restarted.reconcile_relays()
    reconciled = restarted.relay_store().get_upload(str(upload["session_id"]))
    assert reconciled["status"] == "deleted"
    assert not restarted.relay_store().relay_path(str(upload["session_id"])).exists()
    # Reconciliation is idempotent across subsequent restarts.
    restarted.reconcile_relays()
    assert restarted.relay_store().get_upload(str(upload["session_id"]))["status"] == "deleted"


@pytest.mark.parametrize("mutation", ["missing", "same_size_tamper"])
def test_usage_atomically_fails_and_audits_corrupt_profile_assets(
    tmp_path: Path, mutation: str
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None
    ready = store.complete_profile(
        "worker", str(lease["lease_id"]), _worker_result()
    )
    assert ready["status"] == "ready"
    with sqlite3.connect(store.database_path) as connection:
        relative_path = str(
            connection.execute(
                """
                SELECT relative_path FROM voice_profile_assets
                WHERE profile_id = ? AND kind = 'reference_audio'
                """,
                (profile["profile_id"],),
            ).fetchone()[0]
        )
    asset_path = store.profiles_dir / str(profile["profile_id"]) / relative_path
    if mutation == "missing":
        asset_path.unlink()
    else:
        original = asset_path.read_bytes()
        asset_path.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])
        assert asset_path.stat().st_size == len(original)

    with pytest.raises(VoiceProfileConflictError) as rejected:
        store.authorize_usage("owner", str(profile["profile_id"]), "narration")
    assert rejected.value.code == "voice_profile_assets_invalid"
    assert store.get_profile("owner", str(profile["profile_id"]))["status"] == "failed"
    assert store.list_usage_audits("owner") == []
    with sqlite3.connect(store.database_path) as connection:
        connection.row_factory = sqlite3.Row
        job = connection.execute(
            "SELECT status, error_code FROM voice_profile_jobs WHERE profile_id = ?",
            (profile["profile_id"],),
        ).fetchone()
        events = connection.execute(
            """
            SELECT event FROM voice_profile_audit_events
            WHERE profile_id = ? ORDER BY event_id
            """,
            (profile["profile_id"],),
        ).fetchall()
    assert dict(job) == {"status": "failed", "error_code": "asset_integrity_failed"}
    assert events[-1]["event"] == "voice_profile_asset_integrity_failed"


def test_authorization_evidence_hash_does_not_block_other_database_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization, evidence_path, _ = _third_party_file_authorization(store)
    started = Event()
    release = Event()
    original_open = Path.open

    class BlockingRead:
        def __init__(self, handle) -> None:
            self.handle = handle
            self.blocked = False

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            if not self.blocked:
                self.blocked = True
                started.set()
                assert release.wait(5)
            return self.handle.read(size)

    def blocking_open(path: Path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == evidence_path and "rb" in mode:
            return BlockingRead(handle)
        return handle

    monkeypatch.setattr(Path, "open", blocking_open)
    profiles: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def create() -> None:
        try:
            profiles.append(
                store.create_profile(
                    owner_id="owner",
                    authorization_id=str(authorization["authorization_id"]),
                    display_name="Third-party Voice",
                    purpose="narration",
                    source={
                        "type": "download_url",
                        "url": "https://media.example/third-party.wav",
                    },
                    speaker={
                        "count": 1,
                        "target_id": "speaker-1",
                        "confirmed": True,
                    },
                )
            )
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=create)
    thread.start()
    assert started.wait(5)
    try:
        with sqlite3.connect(store.database_path, timeout=1) as connection:
            connection.execute(
                """
                INSERT INTO voice_profile_audit_events (
                    owner_id, event, detail_json, created_at
                ) VALUES ('other-writer', 'concurrent_write', '{}', ?)
                """,
                (datetime.now(UTC).isoformat(),),
            )
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert errors == []
    assert len(profiles) == 1


@pytest.mark.parametrize("operation", ["create", "authorize", "complete", "claim"])
@pytest.mark.parametrize("mutation", ["metadata_drift", "corrupt_file"])
def test_authorization_evidence_cas_rejects_drift_and_corruption_across_voice_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    mutation: str,
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization, evidence_path, evidence = _third_party_file_authorization(store)
    worker = _voice_worker()

    def create_profile() -> dict[str, object]:
        return store.create_profile(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Third-party Voice",
            purpose="narration",
            source={
                "type": "download_url",
                "url": "https://media.example/third-party.wav",
            },
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )

    profile = create_profile() if operation != "create" else None
    lease = (
        store.claim_profile("worker", worker)
        if operation in {"complete", "authorize"}
        else None
    )
    if operation == "authorize":
        assert lease is not None
        store.complete_profile("worker", str(lease["lease_id"]), _worker_result())

    started = Event()
    release = Event()
    original_open = Path.open

    class BlockingRead:
        def __init__(self, handle) -> None:
            self.handle = handle
            self.blocked = False

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            if not self.blocked:
                self.blocked = True
                started.set()
                assert release.wait(5)
            return self.handle.read(size)

    def blocking_open(path: Path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == evidence_path and "rb" in mode:
            return BlockingRead(handle)
        return handle

    monkeypatch.setattr(Path, "open", blocking_open)
    results: list[object] = []
    errors: list[BaseException] = []

    def run_operation() -> None:
        try:
            if operation == "create":
                results.append(create_profile())
            elif operation == "authorize":
                assert profile is not None
                results.append(
                    store.authorize_usage(
                        "owner", str(profile["profile_id"]), "narration"
                    )
                )
            elif operation == "complete":
                assert lease is not None
                results.append(
                    store.complete_profile(
                        "worker", str(lease["lease_id"]), _worker_result()
                    )
                )
            else:
                results.append(store.claim_profile("worker", worker))
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=run_operation)
    thread.start()
    assert started.wait(5)
    try:
        if mutation == "metadata_drift":
            with sqlite3.connect(store.database_path, timeout=1) as connection:
                connection.execute(
                    """
                    UPDATE voice_authorizations SET rights_basis = 'updated permission'
                    WHERE authorization_id = ?
                    """,
                    (authorization["authorization_id"],),
                )
        else:
            evidence_path.write_bytes(b"x" * len(evidence))
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    if operation == "claim":
        assert errors == []
        assert results == [None]
        assert store.active_worker_leases("worker") == []
    else:
        assert len(errors) == 1
        assert isinstance(errors[0], VoiceProfileConflictError)
        expected_code = (
            "authorization_changed"
            if mutation == "metadata_drift"
            else "authorization_unavailable"
        )
        assert errors[0].code == expected_code
    if operation == "create":
        assert store.list_profiles("owner") == []
    elif operation == "authorize":
        assert store.list_usage_audits("owner") == []
    elif operation == "complete":
        assert profile is not None
        assert store.get_profile("owner", str(profile["profile_id"]))["status"] == "processing"


def test_voice_claim_uses_fresh_time_after_slow_evidence_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    store = VoiceProfileStore(tmp_path, clock=lambda: now[0])
    evidence = b"signed authorization"
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Third Party",
        subject_kind="third_party",
        rights_basis="written permission",
        purposes=["narration"],
        expires_at=(now[0] + timedelta(days=1)).isoformat(),
        created_by="owner",
        evidence={
            "kind": "authorization_file",
            "filename": "authorization.txt",
            "data_base64": base64.b64encode(evidence).decode(),
            "sha256": sha256(evidence).hexdigest(),
        },
    )
    store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    evidence_path = store.evidence_dir / (
        f"{authorization['authorization_id']}.evidence"
    )
    original_open = Path.open

    class AdvancingRead:
        def __init__(self, handle) -> None:
            self.handle = handle
            self.advanced = False

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            if not self.advanced:
                self.advanced = True
                now[0] += timedelta(seconds=VOICE_PROFILE_LEASE_SECONDS + 1)
            return self.handle.read(size)

    def advancing_open(path: Path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == evidence_path and "rb" in mode:
            return AdvancingRead(handle)
        return handle

    monkeypatch.setattr(Path, "open", advancing_open)

    lease = store.claim_profile(
        "worker",
        _voice_worker(),
    )

    assert lease is not None
    assert datetime.fromisoformat(str(lease["expires_at"])) == now[0] + timedelta(
        seconds=VOICE_PROFILE_LEASE_SECONDS
    )
    with sqlite3.connect(store.database_path) as connection:
        leased_at, updated_at = connection.execute(
            """
            SELECT leased_at, updated_at FROM voice_profile_jobs
            WHERE lease_id = ?
            """,
            (lease["lease_id"],),
        ).fetchone()
    assert leased_at == now[0].isoformat()
    assert updated_at == now[0].isoformat()


def test_relay_claim_between_profile_commit_and_binding_requeues_cleanly(
    tmp_path: Path,
) -> None:
    voice_store = VoiceProfileStore(tmp_path / "workspace")
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    relay_store, upload = _ready_voice_relay(
        tmp_path / "relay", str(authorization["authorization_id"])
    )
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Relay Voice",
        purpose="narration",
        source={"type": "relay_upload", "session_id": upload["session_id"]},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = voice_store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None

    outcome = prepare_voice_relay_lease(
        relay_store,
        voice_store,
        "worker",
        lease,
        reconcile_relays=lambda: None,
    )

    assert outcome == "binding_pending"
    queued = voice_store.get_profile("owner", str(profile["profile_id"]))
    assert queued["status"] == "queued"
    assert queued["job"]["error_code"] == "relay_binding_pending"
    assert voice_store.active_worker_leases("worker") == []
    with sqlite3.connect(relay_store.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM relay_grants").fetchone()[0] == 0


@pytest.mark.parametrize("reconciler", ["hub", "local"])
def test_unbound_expired_voice_relay_sync_uses_durable_session_identity(
    tmp_path: Path, reconciler: str
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]

    class BindingFailingRelayStore(FileRelayStore):
        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            raise OSError("simulated persistent relay binding failure")

    workspace = tmp_path / "workspace"
    voice_store = VoiceProfileStore(workspace, clock=lambda: now[0])
    relay_store = BindingFailingRelayStore(
        workspace / "file-relay",
        clock=lambda: now[0],
        upload_ttl_seconds=1,
    )
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=(now[0] + timedelta(days=1)).isoformat(),
        created_by="owner",
        evidence=None,
    )
    authorization_id = str(authorization["authorization_id"])
    body = b"unbound expiring relay"

    def ready_upload() -> dict[str, object]:
        upload = relay_store.create_upload(
            "owner",
            "reference.wav",
            len(body),
            sha256(body).hexdigest(),
            chunk_size=len(body),
            purpose="voice_reference",
            authorization_id=authorization_id,
        )
        session_id = str(upload["session_id"])
        relay_store.append_chunk(
            session_id, "owner", 0, body, sha256(body).hexdigest()
        )
        return relay_store.finalize_upload(session_id, "owner")

    def profile_for(upload: dict[str, object]) -> dict[str, object]:
        return voice_store.create_profile(
            owner_id="owner",
            authorization_id=authorization_id,
            display_name=f"Voice {upload['session_id']}",
            purpose="narration",
            source={
                "type": "relay_upload",
                "session_id": str(upload["session_id"]),
                "filename": str(upload["filename"]),
                "sha256": str(upload["final_sha256"]),
            },
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )

    unbound_upload = ready_upload()
    unbound_profile = profile_for(unbound_upload)
    with pytest.raises(OSError, match="persistent relay binding failure"):
        relay_store.mark_voice_bound(
            str(unbound_upload["session_id"]),
            str(unbound_profile["profile_id"]),
        )
    assert relay_store.get_upload(str(unbound_upload["session_id"]))[
        "voice_profile_id"
    ] is None

    no_profile_upload = ready_upload()
    ready_profile_upload = ready_upload()
    ready_profile = profile_for(ready_profile_upload)
    with sqlite3.connect(voice_store.database_path) as connection:
        connection.execute(
            "UPDATE voice_profiles SET status = 'ready' WHERE profile_id = ?",
            (ready_profile["profile_id"],),
        )
        connection.execute(
            "UPDATE voice_profile_jobs SET status = 'completed' WHERE profile_id = ?",
            (ready_profile["profile_id"],),
        )
    deleted_profile_upload = ready_upload()
    deleted_profile = profile_for(deleted_profile_upload)
    voice_store.delete_profile("owner", str(deleted_profile["profile_id"]))
    mismatch_upload = ready_upload()
    mismatch_profile = profile_for(mismatch_upload)
    with sqlite3.connect(voice_store.database_path) as connection:
        source = json.loads(
            str(
                connection.execute(
                    "SELECT source_json FROM voice_profiles WHERE profile_id = ?",
                    (unbound_profile["profile_id"],),
                ).fetchone()[0]
            )
        )
        source["session_id"] = "f" * 32
        connection.execute(
            "UPDATE voice_profiles SET source_json = ? WHERE profile_id = ?",
            (json.dumps(source), unbound_profile["profile_id"]),
        )
    with sqlite3.connect(relay_store.database_path) as connection:
        connection.execute(
            "UPDATE relay_uploads SET voice_profile_id = ? WHERE session_id = ?",
            ("different-profile", mismatch_upload["session_id"]),
        )

    state = _ServerConfig(
        base_dir=make_base_dir(tmp_path),
        profile="default",
        workspace_override=str(workspace),
    )
    state._relay_store_instance = relay_store
    state._relay_store_workspace = workspace
    state._voice_store_instance = voice_store
    state._voice_store_workspace = workspace
    local = worker_runtime.LocalWorkerClient(
        MediaStore(workspace),
        voice_store=voice_store,
        relay_store=relay_store,
    )

    now[0] += timedelta(seconds=2)
    if reconciler == "hub":
        state.reconcile_relays()
    else:
        local._reconcile_relay_expiry()

    for profile in (unbound_profile, mismatch_profile):
        failed = voice_store.get_profile("owner", str(profile["profile_id"]))
        assert failed["status"] == "failed"
        assert failed["job"]["status"] == "failed"
        assert failed["job"]["error_code"] == "relay_expired"
    assert voice_store.get_profile(
        "owner", str(ready_profile["profile_id"])
    )["status"] == "ready"
    assert voice_store.get_profile(
        "owner", str(deleted_profile["profile_id"])
    )["status"] == "deleted"
    assert len(voice_store.list_profiles("owner")) == 4
    uploads = [
        unbound_upload,
        no_profile_upload,
        ready_profile_upload,
        deleted_profile_upload,
        mismatch_upload,
    ]
    assert relay_store.pending_expired_voice_syncs() == []
    for upload in uploads:
        synced = relay_store.get_upload(str(upload["session_id"]))
        assert synced["status"] == "expired"
        assert synced["voice_expiry_synced_at"] is not None

    if reconciler == "hub":
        state.reconcile_relays()
    else:
        local._reconcile_relay_expiry()
    for upload in uploads:
        events = relay_store.lifecycle_events(str(upload["session_id"]))
        assert [event["event"] for event in events].count(
            "voice_expiry_synced"
        ) == 1


def test_expired_relay_grant_deadline_requeues_voice_claim_without_a_token(
    tmp_path: Path,
) -> None:
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    voice_store = VoiceProfileStore(tmp_path / "workspace", clock=lambda: now[0])
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=(now[0] + timedelta(days=1)).isoformat(),
        created_by="owner",
        evidence=None,
    )
    relay_store, upload = _ready_voice_relay(
        tmp_path / "relay", str(authorization["authorization_id"])
    )
    relay_store.clock = lambda: now[0]
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Relay Voice",
        purpose="narration",
        source={"type": "relay_upload", "session_id": upload["session_id"]},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    relay_store.mark_voice_bound(
        str(upload["session_id"]), str(profile["profile_id"])
    )
    lease = voice_store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None
    now[0] += timedelta(seconds=VOICE_PROFILE_LEASE_SECONDS + 1)

    outcome = prepare_voice_relay_lease(
        relay_store,
        voice_store,
        "worker",
        lease,
        reconcile_relays=lambda: None,
    )

    assert outcome == "retryable"
    queued = voice_store.get_profile("owner", str(profile["profile_id"]))
    assert queued["status"] == "queued"
    assert queued["job"]["error_code"] == "relay_lease_expired"
    assert voice_store.active_worker_leases("worker") == []
    with sqlite3.connect(relay_store.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM relay_grants").fetchone()[0] == 0


def test_relay_grant_never_crosses_voice_profile_binding(
    tmp_path: Path,
) -> None:
    relay_store, upload = _ready_voice_relay(tmp_path, "authorization-1")
    session_id = str(upload["session_id"])
    relay_store.mark_voice_bound(session_id, "profile-1")

    with pytest.raises(RelayConflictError, match="expected Voice Profile"):
        relay_store.issue_download_grant(
            session_id,
            "worker",
            "lease-without-profile",
        )
    with pytest.raises(RelayConflictError, match="another Voice Profile"):
        relay_store.issue_download_grant(
            session_id,
            "worker",
            "lease-2",
            expected_voice_profile_id="profile-2",
        )
    with sqlite3.connect(relay_store.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM relay_grants").fetchone()[0] == 0
    with pytest.raises(FileNotFoundError, match="voice reference"):
        relay_store.delete_voice_reference(session_id, "owner", "profile-2")
    assert relay_store.get_upload(session_id)["status"] == "bound"
    assert relay_store.relay_path(session_id).exists()

    grant = relay_store.issue_download_grant(
        session_id,
        "worker",
        "lease-1",
        expected_voice_profile_id="profile-1",
    )
    assert grant["token"]


def test_relay_binding_mismatch_fails_claim_without_issuing_a_token(
    tmp_path: Path,
) -> None:
    voice_store = VoiceProfileStore(tmp_path / "workspace")
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    relay_store, upload = _ready_voice_relay(
        tmp_path / "relay", str(authorization["authorization_id"])
    )
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Relay Voice",
        purpose="narration",
        source={"type": "relay_upload", "session_id": upload["session_id"]},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    relay_store.mark_voice_bound(str(upload["session_id"]), "different-profile")
    lease = voice_store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None

    outcome = prepare_voice_relay_lease(
        relay_store,
        voice_store,
        "worker",
        lease,
        reconcile_relays=lambda: None,
    )

    assert outcome == "binding_mismatch"
    failed = voice_store.get_profile("owner", str(profile["profile_id"]))
    assert failed["status"] == "failed"
    assert failed["job"]["error_code"] == "relay_binding_mismatch"
    assert voice_store.active_worker_leases("worker") == []
    with sqlite3.connect(relay_store.database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM relay_grants").fetchone()[0] == 0


@pytest.mark.parametrize("entrypoint", ["claim", "register"])
@pytest.mark.parametrize("binding", ["pending", "mismatch"])
def test_local_worker_relay_saga_distinguishes_pending_and_mismatch(
    tmp_path: Path, entrypoint: str, binding: str
) -> None:
    workspace = tmp_path / "workspace"
    media_store = MediaStore(workspace)
    voice_store = VoiceProfileStore(workspace)
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    relay_store, upload = _ready_voice_relay(
        tmp_path / "relay", str(authorization["authorization_id"])
    )
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Relay Voice",
        purpose="narration",
        source={"type": "relay_upload", "session_id": upload["session_id"]},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    if binding == "mismatch":
        relay_store.mark_voice_bound(
            str(upload["session_id"]), "different-profile"
        )
    config = load_config(base_dir=make_base_dir(tmp_path), profile="default")
    config.asr.backend = "fake"
    descriptor = worker_runtime.build_worker_descriptor(
        config, worker_id="local-saga-worker", mode="all_in_one"
    )
    client = worker_runtime.LocalWorkerClient(
        media_store,
        voice_store=voice_store,
        relay_store=relay_store,
    )
    client.register(descriptor)

    if entrypoint == "claim":
        assert client.claim_voice_profile("local-saga-worker") is None
    else:
        worker = next(
            item
            for item in media_store.list_workers()
            if item["worker_id"] == "local-saga-worker"
        )
        assert voice_store.claim_profile("local-saga-worker", worker) is not None
        restarted = worker_runtime.LocalWorkerClient(
            media_store,
            voice_store=voice_store,
            relay_store=relay_store,
        )
        assert restarted.register(descriptor)["voice_profile_leases"] == []

    reconciled = voice_store.get_profile("owner", str(profile["profile_id"]))
    if binding == "pending":
        assert reconciled["status"] == "queued"
        assert reconciled["job"]["error_code"] == "relay_binding_pending"
    else:
        assert reconciled["status"] == "failed"
        assert reconciled["job"]["error_code"] == "relay_binding_mismatch"
    assert voice_store.active_worker_leases("local-saga-worker") == []


def test_concurrent_relay_profile_creation_returns_one_durable_profile(
    tmp_path: Path,
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    barrier = Barrier(3)
    profiles: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def create() -> None:
        barrier.wait()
        try:
            profiles.append(
                store.create_profile(
                    owner_id="owner",
                    authorization_id=str(authorization["authorization_id"]),
                    display_name="Relay Voice",
                    purpose="narration",
                    source={"type": "relay_upload", "session_id": "a" * 32},
                    speaker={
                        "count": 1,
                        "target_id": "speaker-1",
                        "confirmed": True,
                    },
                )
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [Thread(target=create), Thread(target=create)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join(timeout=5)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(profiles) == 2
    assert profiles[0]["profile_id"] == profiles[1]["profile_id"]
    assert len(store.list_profiles("owner")) == 1


@pytest.mark.parametrize("difference", ["authorization", "purpose", "speaker", "source"])
def test_relay_profile_retry_rejects_a_different_request_fingerprint(
    tmp_path: Path, difference: str
) -> None:
    store = VoiceProfileStore(tmp_path)

    def authorization() -> dict[str, object]:
        return store.create_authorization(
            owner_id="owner",
            voice_owner="Speaker",
            subject_kind="self",
            rights_basis="self declaration",
            purposes=["narration", "accessibility"],
            expires_at=_future(),
            created_by="owner",
            evidence=None,
        )

    first_authorization = authorization()
    second_authorization = authorization()
    session_id = "b" * 32
    store.create_profile(
        owner_id="owner",
        authorization_id=str(first_authorization["authorization_id"]),
        display_name="Relay Voice",
        purpose="narration",
        source={"type": "relay_upload", "session_id": session_id},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    authorization_id = str(first_authorization["authorization_id"])
    purpose = "narration"
    source = {"type": "relay_upload", "session_id": session_id}
    speaker = {"count": 1, "target_id": "speaker-1", "confirmed": True}
    if difference == "authorization":
        authorization_id = str(second_authorization["authorization_id"])
    elif difference == "purpose":
        purpose = "accessibility"
    elif difference == "speaker":
        speaker["target_id"] = "speaker-2"
    else:
        source["filename"] = "different.wav"

    with pytest.raises(VoiceProfileConflictError) as rejected:
        store.create_profile(
            owner_id="owner",
            authorization_id=authorization_id,
            display_name="Relay Voice",
            purpose=purpose,
            source=source,
            speaker=speaker,
        )

    assert rejected.value.code == "voice_source_conflict"
    assert len(store.list_profiles("owner")) == 1


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        ("queued", None),
        ("processing", None),
        ("ready", None),
        ("failed", "voice_profile_failed"),
        ("deleting", "voice_profile_gone"),
        ("deleted", "voice_profile_gone"),
    ],
)
def test_relay_profile_retry_respects_existing_profile_status(
    tmp_path: Path, status: str, error_code: str | None
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    session_id = "c" * 32
    profile, outcome = store.create_profile_with_outcome(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Relay Voice",
        purpose="narration",
        source={"type": "relay_upload", "session_id": session_id},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    assert outcome == "created"
    with sqlite3.connect(store.database_path) as connection:
        connection.execute(
            "UPDATE voice_profiles SET status = ? WHERE profile_id = ?",
            (status, profile["profile_id"]),
        )

    if error_code is None:
        retried, outcome = store.create_profile_with_outcome(
            owner_id="owner",
            authorization_id=str(authorization["authorization_id"]),
            display_name="Relay Voice",
            purpose="narration",
            source={"type": "relay_upload", "session_id": session_id},
            speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
        )
        assert outcome == "reused"
        assert retried["profile_id"] == profile["profile_id"]
        assert retried["status"] == status
    else:
        with pytest.raises(VoiceProfileConflictError) as rejected:
            store.create_profile(
                owner_id="owner",
                authorization_id=str(authorization["authorization_id"]),
                display_name="Relay Voice",
                purpose="narration",
                source={"type": "relay_upload", "session_id": session_id},
                speaker={
                    "count": 1,
                    "target_id": "speaker-1",
                    "confirmed": True,
                },
            )
        assert rejected.value.code == error_code
    assert store.get_profile("owner", str(profile["profile_id"]))["status"] == status


def test_relay_binding_failure_retries_the_same_committed_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class FlakyBindingRelayStore(FileRelayStore):
        failures_remaining = 2

        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            if type(self).failures_remaining:
                type(self).failures_remaining -= 1
                raise OSError("simulated relay binding outage")
            return super().mark_voice_bound(session_id, voice_profile_id)

    monkeypatch.setattr(web_module, "FileRelayStore", FlakyBindingRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = b"relay retry reference"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "reference.wav",
                "total_size": len(body),
                "sha256": sha256(body).hexdigest(),
                "chunk_size": len(body),
                "purpose": "voice_reference",
                "authorization_id": authorization_id,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, created
        session_id = str(created["upload"]["session_id"])
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/chunks",
            {
                "chunk_number": 0,
                "data_base64": base64.b64encode(body).decode(),
                "sha256": sha256(body).hexdigest(),
            },
            headers=local_headers(host, port),
        )
        assert status == 200
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/finalize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200

        status, pending = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 503
        assert pending["error"] == "voice_source_binding_pending"
        status, listed, _ = request_json(host, port, "GET", "/api/voice/profiles")
        assert status == 200
        assert len(listed["profiles"]) == 1
        profile_id = str(listed["profiles"][0]["profile_id"])
        _register_voice_worker(host, port, "binding-worker")
        status, pending_claim, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/binding-worker/voice-profiles/claim",
            {},
        )
        assert status == 503
        assert pending_claim["error"] == "relay_binding_pending"
        pending_profile = request_json(
            host, port, "GET", f"/api/voice/profiles/{profile_id}"
        )[1]["profile"]
        assert pending_profile["status"] == "queued"
        assert pending_profile["job"]["error_code"] == "relay_binding_pending"

        status, retried = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, retried
        assert retried["profile"]["profile_id"] == profile_id
        assert len(
            request_json(host, port, "GET", "/api/voice/profiles")[1]["profiles"]
        ) == 1

    upload = FileRelayStore(workspace / "file-relay").get_upload(session_id)
    assert upload["status"] == "bound"
    assert upload["voice_profile_id"] == profile_id


def test_recoverable_relay_profile_retry_reuses_p1_and_next_claim_gets_a_grant(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        _, upload = _ready_voice_relay(
            workspace / "file-relay",
            authorization_id,
            owner_id="local-loopback-user",
        )
        session_id = str(upload["session_id"])
        status, created = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, created
        profile_id = str(created["profile"]["profile_id"])
        _register_voice_worker(host, port, "retry-worker")
        lease = _claim_voice_profile(host, port, "retry-worker")
        assert lease is not None
        status, failed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/retry-worker/voice-profiles/{lease['lease_id']}/fail",
            {
                "error_code": "temporary_failure",
                "message": "retry locally",
                "retryable": True,
            },
        )
        assert status == 200, failed
        assert failed["profile"]["status"] == "queued"
        assert failed["relay"]["status"] == "recoverable"

        status, retried = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, retried
        assert retried["profile"]["profile_id"] == profile_id
        assert retried["profile"]["status"] == "queued"
        assert request_json(
            host, port, "GET", f"/api/voice/profiles/{profile_id}"
        )[1]["profile"]["status"] == "queued"

        next_lease = _claim_voice_profile(host, port, "retry-worker")
        assert next_lease is not None
        assert next_lease["profile_id"] == profile_id
        assert next_lease["input"]["source"]["relay_token"]


def test_ready_relay_profile_retry_survives_cleanup_and_missing_relay_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CountingRelayStore(FileRelayStore):
        binding_calls = 0

        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            type(self).binding_calls += 1
            return super().mark_voice_bound(session_id, voice_profile_id)

    monkeypatch.setattr(web_module, "FileRelayStore", CountingRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        _, upload = _ready_voice_relay(
            workspace / "file-relay",
            authorization_id,
            owner_id="local-loopback-user",
        )
        session_id = str(upload["session_id"])
        status, created = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, created
        profile_id = str(created["profile"]["profile_id"])
        _register_voice_worker(host, port, "complete-worker")
        lease = _claim_voice_profile(host, port, "complete-worker")
        assert lease is not None
        source_sha256 = str(lease["input"]["source"]["sha256"])
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/complete-worker/voice-profiles/{lease['lease_id']}/complete",
            _worker_result(source_sha256=source_sha256),
        )
        assert status == 200, completed
        assert completed["profile"]["status"] == "ready"
        relay_store = CountingRelayStore(workspace / "file-relay")
        assert relay_store.get_upload(session_id)["status"] == "deleted"
        assert not relay_store.relay_path(session_id).exists()

        status, retried = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, retried
        assert retried["profile"]["profile_id"] == profile_id
        assert retried["profile"]["status"] == "ready"

        with sqlite3.connect(relay_store.database_path) as connection:
            connection.execute(
                """
                UPDATE relay_uploads
                SET status = 'bound', voice_profile_id = 'different-profile'
                WHERE session_id = ?
                """,
                (session_id,),
            )
        status, mismatch = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 409, mismatch
        assert mismatch["error"] == "voice_source_conflict"
        assert "profile" not in mismatch

        with sqlite3.connect(relay_store.database_path) as connection:
            connection.execute(
                """
                UPDATE relay_uploads
                SET status = 'deleted', voice_profile_id = ?
                WHERE session_id = ?
                """,
                (profile_id, session_id),
            )
            connection.execute(
                "DELETE FROM relay_uploads WHERE session_id = ?", (session_id,)
            )
        status, missing_relay = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, missing_relay
        assert missing_relay["profile"]["profile_id"] == profile_id
        assert missing_relay["profile"]["status"] == "ready"

        status, different_request = _create_profile(
            host,
            port,
            authorization_id,
            purpose="accessibility",
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 409, different_request
        assert different_request["error"] == "voice_source_conflict"
        assert "profile" not in different_request
        assert CountingRelayStore.binding_calls == 1
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            assert connection.execute(
                "SELECT COUNT(*) FROM voice_profiles WHERE relay_session_id = ?",
                (session_id,),
            ).fetchone()[0] == 1
        persisted = request_json(
            host, port, "GET", f"/api/voice/profiles/{profile_id}"
        )[1]["profile"]
        assert persisted["status"] == "ready"


def test_ready_relay_profile_retry_accepts_expired_exact_binding_after_cleanup_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CleanupFailingRelayStore(FileRelayStore):
        binding_calls = 0
        cleanup_failed = False

        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            type(self).binding_calls += 1
            return super().mark_voice_bound(session_id, voice_profile_id)

        def mark_succeeded(self, session_id: str, lease_id: str):
            if not type(self).cleanup_failed:
                type(self).cleanup_failed = True
                raise OSError("simulated relay cleanup callback failure")
            return super().mark_succeeded(session_id, lease_id)

    monkeypatch.setattr(web_module, "FileRelayStore", CleanupFailingRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        _, upload = _ready_voice_relay(
            workspace / "file-relay",
            authorization_id,
            owner_id="local-loopback-user",
        )
        session_id = str(upload["session_id"])
        status, created = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, created
        profile_id = str(created["profile"]["profile_id"])
        _register_voice_worker(host, port, "expired-ready-worker")
        lease = _claim_voice_profile(host, port, "expired-ready-worker")
        assert lease is not None
        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/expired-ready-worker/voice-profiles/{lease['lease_id']}/complete",
            _worker_result(
                source_sha256=str(lease["input"]["source"]["sha256"])
            ),
        )
        assert status == 200, completed
        assert completed["profile"]["status"] == "ready"
        relay_store = CleanupFailingRelayStore(workspace / "file-relay")
        assert relay_store.get_upload(session_id)["status"] == "bound"
        with sqlite3.connect(relay_store.database_path) as connection:
            connection.execute(
                "UPDATE relay_uploads SET expires_at = ? WHERE session_id = ?",
                (_past(), session_id),
            )
        assert relay_store.expire() == [session_id]
        assert relay_store.get_upload(session_id)["status"] == "expired"
        assert not relay_store.relay_path(session_id).exists()

        status, retried = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, retried
        assert retried["profile"]["profile_id"] == profile_id
        assert retried["profile"]["status"] == "ready"

        with sqlite3.connect(relay_store.database_path) as connection:
            connection.execute(
                "UPDATE relay_uploads SET voice_profile_id = ? WHERE session_id = ?",
                ("different-profile", session_id),
            )
        status, mismatch = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 409, mismatch
        assert mismatch["error"] == "voice_source_conflict"
        assert "profile" not in mismatch

        with sqlite3.connect(relay_store.database_path) as connection:
            connection.execute(
                "UPDATE relay_uploads SET voice_profile_id = ? WHERE session_id = ?",
                (profile_id, session_id),
            )
        status, different_request = _create_profile(
            host,
            port,
            authorization_id,
            purpose="accessibility",
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 409, different_request
        assert different_request["error"] == "voice_source_conflict"
        assert "profile" not in different_request

        for relay_status in ("recoverable", "missing", "deleted"):
            with sqlite3.connect(relay_store.database_path) as connection:
                connection.execute(
                    """
                    UPDATE relay_uploads
                    SET status = ?, voice_profile_id = ?, recovery_expires_at = ?
                    WHERE session_id = ?
                    """,
                    (relay_status, profile_id, _future(), session_id),
                )
            status, baseline = _create_profile(
                host,
                port,
                authorization_id,
                source={"type": "relay_upload", "session_id": session_id},
            )
            assert status == 202, baseline
            assert baseline["profile"]["profile_id"] == profile_id
            assert baseline["profile"]["status"] == "ready"

        assert CleanupFailingRelayStore.binding_calls == 1
        persisted = request_json(
            host, port, "GET", f"/api/voice/profiles/{profile_id}"
        )[1]["profile"]
        assert persisted["status"] == "ready"


@pytest.mark.parametrize(
    ("race", "error_code"),
    [("mismatch", "voice_source_conflict"), ("expired", "voice_source_unavailable")],
)
def test_processing_relay_retry_preserves_p1_across_binding_races(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    race: str,
    error_code: str,
) -> None:
    class RacingRelayStore(FileRelayStore):
        race: str | None = None
        raced = False

        def get_upload(self, session_id: str):
            upload = super().get_upload(session_id)
            if type(self).race and not type(self).raced:
                type(self).raced = True
                with sqlite3.connect(self.database_path) as connection:
                    if type(self).race == "mismatch":
                        connection.execute(
                            """
                            UPDATE relay_uploads SET voice_profile_id = ?
                            WHERE session_id = ?
                            """,
                            ("different-profile", session_id),
                        )
                    else:
                        connection.execute(
                            "UPDATE relay_uploads SET status = 'expired' WHERE session_id = ?",
                            (session_id,),
                        )
            return upload

    monkeypatch.setattr(web_module, "FileRelayStore", RacingRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        _, upload = _ready_voice_relay(
            workspace / "file-relay",
            authorization_id,
            owner_id="local-loopback-user",
        )
        session_id = str(upload["session_id"])
        status, created = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, created
        profile_id = str(created["profile"]["profile_id"])
        _register_voice_worker(host, port, "busy-worker")
        assert _claim_voice_profile(host, port, "busy-worker") is not None
        assert request_json(
            host, port, "GET", f"/api/voice/profiles/{profile_id}"
        )[1]["profile"]["status"] == "processing"
        RacingRelayStore.race = race

        status, rejected = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )

        assert status == 409, rejected
        assert rejected["error"] == error_code
        status, persisted, _ = request_json(
            host, port, "GET", f"/api/voice/profiles/{profile_id}"
        )
        assert status == 200
        assert persisted["profile"]["status"] != "deleted"


def test_ready_relay_profile_retry_does_not_rebind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class CountingRelayStore(FileRelayStore):
        binding_calls = 0

        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            type(self).binding_calls += 1
            return super().mark_voice_bound(session_id, voice_profile_id)

    monkeypatch.setattr(web_module, "FileRelayStore", CountingRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        _, upload = _ready_voice_relay(
            workspace / "file-relay",
            authorization_id,
            owner_id="local-loopback-user",
        )
        session_id = str(upload["session_id"])
        status, created = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 202, created
        profile_id = str(created["profile"]["profile_id"])
        assert CountingRelayStore.binding_calls == 1
        with sqlite3.connect(workspace / "media.sqlite3") as connection:
            connection.execute(
                "UPDATE voice_profiles SET status = 'ready' WHERE profile_id = ?",
                (profile_id,),
            )
            connection.execute(
                "UPDATE voice_profile_jobs SET status = 'completed' WHERE profile_id = ?",
                (profile_id,),
            )

        status, retried = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )

        assert status == 202, retried
        assert retried["profile"]["status"] == "ready"
        assert CountingRelayStore.binding_calls == 1
        bound = CountingRelayStore(workspace / "file-relay").get_upload(session_id)
        assert bound["status"] == "bound"
        assert bound["voice_profile_id"] == profile_id


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [("deleted", "voice_profile_gone"), ("source", "voice_source_conflict")],
)
def test_relay_binding_revalidates_profile_state_and_source_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
    error_code: str,
) -> None:
    class RacingVoiceProfileStore(VoiceProfileStore):
        profile_reads = 0

        def get_profile(self, owner_id: str, profile_id: str):
            type(self).profile_reads += 1
            if type(self).profile_reads == 2:
                with sqlite3.connect(self.database_path) as connection:
                    if mutation == "deleted":
                        connection.execute(
                            """
                            UPDATE voice_profiles
                            SET status = 'deleted', source_json = NULL
                            WHERE profile_id = ?
                            """,
                            (profile_id,),
                        )
                    else:
                        connection.execute(
                            "UPDATE voice_profiles SET source_json = ? WHERE profile_id = ?",
                            (
                                json.dumps(
                                    {
                                        "type": "relay_upload",
                                        "session_id": "d" * 32,
                                        "mixed_audio": False,
                                    }
                                ),
                                profile_id,
                            ),
                        )
            return super().get_profile(owner_id, profile_id)

    class CountingRelayStore(FileRelayStore):
        binding_calls = 0

        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            type(self).binding_calls += 1
            return super().mark_voice_bound(session_id, voice_profile_id)

    monkeypatch.setattr(web_module, "VoiceProfileStore", RacingVoiceProfileStore)
    monkeypatch.setattr(web_module, "FileRelayStore", CountingRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        _, upload = _ready_voice_relay(
            workspace / "file-relay",
            authorization_id,
            owner_id="local-loopback-user",
        )
        session_id = str(upload["session_id"])

        status, rejected = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )

        assert status == 409, rejected
        assert rejected["error"] == error_code
        assert CountingRelayStore.binding_calls == 0
        cleaned = CountingRelayStore(workspace / "file-relay").get_upload(session_id)
        assert cleaned["status"] == "deleted"
        assert cleaned["voice_profile_id"] is None
        profile = request_json(host, port, "GET", "/api/voice/profiles")[1][
            "profiles"
        ][0]
        assert profile["status"] == "deleted"


@pytest.mark.parametrize("delete_outage", [False, True])
def test_delete_cleans_unbound_relay_immediately_or_from_deleted_tombstone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    delete_outage: bool,
) -> None:
    class PendingDeleteRelayStore(FileRelayStore):
        binding_failed = False
        deletion_failed = False

        def mark_voice_bound(self, session_id: str, voice_profile_id: str):
            if not type(self).binding_failed:
                type(self).binding_failed = True
                raise OSError("simulated binding outage")
            return super().mark_voice_bound(session_id, voice_profile_id)

        def delete_voice_reference(
            self, session_id: str, owner_id: str, voice_profile_id: str
        ):
            if delete_outage and not type(self).deletion_failed:
                type(self).deletion_failed = True
                raise OSError("simulated delete outage")
            return super().delete_voice_reference(
                session_id, owner_id, voice_profile_id
            )

    monkeypatch.setattr(web_module, "FileRelayStore", PendingDeleteRelayStore)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    body = b"pending relay deletion"
    with running_server(base_dir, workspace) as (host, port):
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "reference.wav",
                "total_size": len(body),
                "sha256": sha256(body).hexdigest(),
                "chunk_size": len(body),
                "purpose": "voice_reference",
                "authorization_id": authorization_id,
            },
            headers=local_headers(host, port),
        )
        assert status == 201, created
        session_id = str(created["upload"]["session_id"])
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/chunks",
            {
                "chunk_number": 0,
                "data_base64": base64.b64encode(body).decode(),
                "sha256": sha256(body).hexdigest(),
            },
            headers=local_headers(host, port),
        )
        assert status == 200
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{session_id}/finalize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200
        status, pending = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": session_id},
        )
        assert status == 503, pending
        profile = request_json(host, port, "GET", "/api/voice/profiles")[1][
            "profiles"
        ][0]
        profile_id = str(profile["profile_id"])

        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/voice/profiles/{profile_id}",
            headers=local_headers(host, port),
        )
        assert status == 200, deleted
        assert deleted["profile"]["status"] == "deleted"
        upload = FileRelayStore(workspace / "file-relay").get_upload(session_id)
        if delete_outage:
            assert upload["status"] == "ready"
            assert FileRelayStore(workspace / "file-relay").relay_path(
                session_id
            ).exists()
            status, rejected = _create_profile(
                host,
                port,
                authorization_id,
                source={"type": "relay_upload", "session_id": session_id},
            )
            assert status in {409, 410}, rejected
            assert rejected["error"] == "voice_profile_gone"
            persisted = request_json(
                host, port, "GET", f"/api/voice/profiles/{profile_id}"
            )[1]["profile"]
            assert persisted["status"] == "deleted"
            upload = FileRelayStore(workspace / "file-relay").get_upload(session_id)
            assert upload["status"] == "ready"
            assert upload["voice_profile_id"] is None
        else:
            assert upload["status"] == "deleted"
            assert not FileRelayStore(workspace / "file-relay").relay_path(
                session_id
            ).exists()

    if delete_outage:
        restarted = _ServerConfig(
            base_dir=base_dir,
            profile="default",
            workspace_override=str(workspace),
        )
        restarted.reconcile_relays()
        upload = restarted.relay_store().get_upload(session_id)
        assert upload["status"] == "deleted"
        assert not restarted.relay_store().relay_path(session_id).exists()


def test_usage_hash_does_not_block_other_media_database_writers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VoiceProfileStore(tmp_path)
    profile = _ready_voice_profile(store)
    profile_id = str(profile["profile_id"])
    with sqlite3.connect(store.database_path) as connection:
        relative_path = str(
            connection.execute(
                """
                SELECT relative_path FROM voice_profile_assets
                WHERE profile_id = ? AND kind = 'reference_audio'
                """,
                (profile_id,),
            ).fetchone()[0]
        )
    target = store.profiles_dir / profile_id / relative_path
    started = Event()
    release = Event()
    original_open = Path.open

    class BlockingRead:
        def __init__(self, handle) -> None:
            self.handle = handle
            self.blocked = False

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            if not self.blocked:
                self.blocked = True
                started.set()
                assert release.wait(5)
            return self.handle.read(size)

    def blocking_open(path: Path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == target and "rb" in mode:
            return BlockingRead(handle)
        return handle

    monkeypatch.setattr(Path, "open", blocking_open)
    usages: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def authorize() -> None:
        try:
            usages.append(store.authorize_usage("owner", profile_id, "narration"))
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=authorize)
    thread.start()
    assert started.wait(5)
    try:
        with sqlite3.connect(store.database_path, timeout=1) as connection:
            connection.execute(
                """
                INSERT INTO voice_profile_audit_events (
                    owner_id, event, detail_json, created_at
                ) VALUES ('other-writer', 'concurrent_write', '{}', ?)
                """,
                (datetime.now(UTC).isoformat(),),
            )
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert errors == []
    assert len(usages) == 1


def test_usage_stops_reading_when_an_asset_grows_during_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = VoiceProfileStore(tmp_path)
    profile = _ready_voice_profile(store)
    profile_id = str(profile["profile_id"])
    with sqlite3.connect(store.database_path) as connection:
        relative_path = str(
            connection.execute(
                """
                SELECT relative_path FROM voice_profile_assets
                WHERE profile_id = ? AND kind = 'reference_audio'
                """,
                (profile_id,),
            ).fetchone()[0]
        )
    target = store.profiles_dir / profile_id / relative_path
    expected_size = target.stat().st_size
    original_open = Path.open
    read_sizes: list[int] = []

    class GrowingRead:
        def __init__(self, handle) -> None:
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            read_sizes.append(size)
            if len(read_sizes) > 2:
                raise AssertionError("growing asset read was not bounded")
            if len(read_sizes) == 1:
                return self.handle.read(size) + b"x"
            return b"x"

    def growing_open(path: Path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == target and "rb" in mode:
            return GrowingRead(handle)
        return handle

    monkeypatch.setattr(Path, "open", growing_open)

    with pytest.raises(VoiceProfileConflictError) as rejected:
        store.authorize_usage("owner", profile_id, "narration")

    assert rejected.value.code == "voice_profile_assets_invalid"
    assert read_sizes == [expected_size + 1]
    assert store.get_profile("owner", profile_id)["status"] == "failed"


@pytest.mark.parametrize("metadata_kind", ["asset", "segment"])
def test_usage_rejects_asset_metadata_drift_after_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata_kind: str
) -> None:
    store = VoiceProfileStore(tmp_path)
    profile = _ready_voice_profile(store)
    profile_id = str(profile["profile_id"])
    with sqlite3.connect(store.database_path) as connection:
        asset_id, relative_path = connection.execute(
            """
            SELECT asset_id, relative_path FROM voice_profile_assets
            WHERE profile_id = ? AND kind = 'reference_audio'
            """,
            (profile_id,),
        ).fetchone()
        segment_id = str(
            connection.execute(
                """
                SELECT segment_id FROM voice_profile_segments
                WHERE profile_id = ? LIMIT 1
                """,
                (profile_id,),
            ).fetchone()[0]
        )
    target = store.profiles_dir / profile_id / str(relative_path)
    started = Event()
    release = Event()
    original_open = Path.open

    class BlockingRead:
        def __init__(self, handle) -> None:
            self.handle = handle
            self.blocked = False

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *args):
            return self.handle.__exit__(*args)

        def fileno(self):
            return self.handle.fileno()

        def read(self, size=-1):
            if not self.blocked:
                self.blocked = True
                started.set()
                assert release.wait(5)
            return self.handle.read(size)

    def blocking_open(path: Path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        mode = str(args[0] if args else kwargs.get("mode", "r"))
        if path == target and "rb" in mode:
            return BlockingRead(handle)
        return handle

    monkeypatch.setattr(Path, "open", blocking_open)
    errors: list[BaseException] = []

    def authorize() -> None:
        try:
            store.authorize_usage("owner", profile_id, "narration")
        except BaseException as exc:
            errors.append(exc)

    thread = Thread(target=authorize)
    thread.start()
    assert started.wait(5)
    try:
        with sqlite3.connect(store.database_path, timeout=1) as connection:
            if metadata_kind == "asset":
                connection.execute(
                    "UPDATE voice_profile_assets SET sha256 = ? WHERE asset_id = ?",
                    ("0" * 64, str(asset_id)),
                )
            else:
                connection.execute(
                    """
                    UPDATE voice_profile_segments SET sha256 = ?
                    WHERE profile_id = ? AND segment_id = ?
                    """,
                    ("0" * 64, profile_id, segment_id),
                )
    finally:
        release.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], VoiceProfileConflictError)
    assert errors[0].code == "voice_profile_changed"
    assert store.list_usage_audits("owner") == []


@pytest.mark.parametrize(
    "mutation", ["missing_segment", "duplicate_segment", "escaped_segment", "corrupt_segment"]
)
def test_restart_fails_and_cleans_invalid_segment_collections(
    tmp_path: Path, mutation: str
) -> None:
    store = VoiceProfileStore(tmp_path)
    authorization = store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    profile = store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Voice",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/voice.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    lease = store.claim_profile(
        "worker",
        _voice_worker(),
    )
    assert lease is not None
    store.complete_profile("worker", str(lease["lease_id"]), _worker_result())
    profile_id = str(profile["profile_id"])
    with sqlite3.connect(store.database_path) as connection:
        segment_asset = connection.execute(
            """
            SELECT * FROM voice_profile_assets
            WHERE profile_id = ? AND kind = 'extracted_segment'
            """,
            (profile_id,),
        ).fetchone()
        assert segment_asset is not None
        if mutation == "missing_segment":
            connection.execute(
                "DELETE FROM voice_profile_segments WHERE profile_id = ?",
                (profile_id,),
            )
        elif mutation == "duplicate_segment":
            connection.execute(
                """
                INSERT INTO voice_profile_assets (
                    asset_id, profile_id, kind, relative_path, sha256,
                    size_bytes, created_at
                ) SELECT ?, profile_id, kind, relative_path, sha256,
                         size_bytes, created_at
                  FROM voice_profile_assets WHERE asset_id = ?
                """,
                ("duplicate-segment", str(segment_asset[0])),
            )
        elif mutation == "escaped_segment":
            connection.execute(
                """
                UPDATE voice_profile_assets SET relative_path = '../escaped.wav'
                WHERE asset_id = ?
                """,
                (str(segment_asset[0]),),
            )
            connection.execute(
                """
                UPDATE voice_profile_segments SET relative_path = '../escaped.wav'
                WHERE profile_id = ?
                """,
                (profile_id,),
            )
        else:
            relative_path = str(segment_asset[3])
            segment_path = store.profiles_dir / profile_id / relative_path
            original = segment_path.read_bytes()
            segment_path.write_bytes(bytes([original[0] ^ 0xFF]) + original[1:])

    restarted = VoiceProfileStore(tmp_path)

    failed = restarted.get_profile("owner", profile_id)
    assert failed["status"] == "failed"
    assert failed["assets"] == []
    assert failed["segments"] == []
    assert not (restarted.profiles_dir / profile_id).exists()
    with sqlite3.connect(restarted.database_path) as connection:
        job = connection.execute(
            """
            SELECT status, error_code FROM voice_profile_jobs
            WHERE profile_id = ?
            """,
            (profile_id,),
        ).fetchone()
    assert job == ("failed", "asset_integrity_failed")


def test_bundled_fake_worker_completes_all_five_sources_through_real_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class SourceResponse:
        def __init__(self, body: bytes) -> None:
            self.body = body
            self.offset = 0
            self.headers = {"Content-Length": str(len(body))}

        def __enter__(self):
            return self

        def __exit__(self, *_args) -> None:
            return None

        def read(self, size: int = -1) -> bytes:
            if size < 0:
                size = len(self.body) - self.offset
            chunk = self.body[self.offset : self.offset + size]
            self.offset += len(chunk)
            return chunk

    def open_voice_source(request, timeout=30):
        del timeout
        url = str(getattr(request, "full_url", request))
        if "inboxsrc001" in url:
            return SourceResponse(b"media-inbox-source")
        if "subsrc00001" in url:
            return SourceResponse(b"subscription-source")
        if url == "https://files.example.test/reference.wav":
            return SourceResponse(b"download-link-source")
        if url == "https://files.example.test/empty.wav":
            return SourceResponse(b"")
        raise AssertionError(f"unexpected Voice Profile source URL: {url}")

    monkeypatch.setattr(worker_runtime, "voice_source_urlopen", open_voice_source)
    monkeypatch.setattr(worker_runtime, "WORKER_POLL_INTERVAL_SECONDS", 0.01)
    monkeypatch.setattr(worker_runtime, "WORKER_HEARTBEAT_INTERVAL_SECONDS", 0.05)
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    worker_workspace = tmp_path / "worker-workspace"
    local_source = tmp_path / "worker-local.wav"
    local_source.write_bytes(b"worker-local-source")
    tampered_source = tmp_path / "worker-local-tampered.wav"
    tampered_source.write_bytes(b"worker-local-tampered")

    with running_server(base_dir, workspace) as (host, port):
        status, worker_identity, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Bundled Fake Voice Worker", "role": "worker"},
            headers=local_headers(host, port),
        )
        assert status == 201
        worker_id = str(worker_identity["identity"]["identity_id"])
        worker_credential = str(worker_identity["credential"])
        authorization = _authorization(host, port)
        authorization_id = str(authorization["authorization_id"])
        config = load_config(base_dir=base_dir, profile="default")
        config.asr.backend = "fake"
        config.workspace_dir = str(worker_workspace)
        descriptor = worker_runtime.build_worker_descriptor(
            config, worker_id=worker_id, mode="remote"
        )
        descriptor["slots"]["transcribe"] = 0
        client = worker_runtime.HubWorkerClient(
            f"http://{host}:{port}",
            worker_credential,
            relay_temp_root=tmp_path / "worker-relay",
        )
        client.register(descriptor)
        local_handoff = client.register_voice_local_file(
            worker_id, str(authorization["created_by"]), local_source
        )
        tampered_handoff = client.register_voice_local_file(
            worker_id, str(authorization["created_by"]), tampered_source
        )

        status, inbox_media, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {"url": "https://www.youtube.com/watch?v=inboxsrc001"},
            headers=local_headers(host, port),
        )
        assert status == 202
        status, subscription_media, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {
                "url": "https://www.youtube.com/watch?v=subsrc00001",
                "discovery": {"kind": "rss", "id": "creator-feed-item", "label": "Feed"},
            },
            headers=local_headers(host, port),
        )
        assert status == 202

        sources = [
            {
                "type": "media_inbox",
                "media_id": str(inbox_media["media"]["media_id"]),
            },
            {
                "type": "subscription_video",
                "media_id": str(subscription_media["media"]["media_id"]),
            },
            {
                "type": "download_url",
                "url": "https://files.example.test/reference.wav",
            },
            {
                "type": "worker_local",
                "handoff_id": str(local_handoff["handoff_id"]),
            },
        ]
        profile_ids: list[str] = []
        for source in sources:
            status, created = _create_profile(
                host, port, authorization_id, source=source
            )
            assert status == 202, created
            profile_ids.append(str(created["profile"]["profile_id"]))

        status, tampered_profile = _create_profile(
            host,
            port,
            authorization_id,
            source={
                "type": "worker_local",
                "handoff_id": str(tampered_handoff["handoff_id"]),
            },
        )
        assert status == 202
        tampered_profile_id = str(tampered_profile["profile"]["profile_id"])
        tampered_source.write_bytes(b"Worker-local-tampered")
        assert tampered_source.stat().st_size == len(b"worker-local-tampered")

        relay_body = b"third-device-relay-source"
        status, relay_created, _ = request_json(
            host,
            port,
            "POST",
            "/api/relay/uploads",
            {
                "filename": "relay.wav",
                "total_size": len(relay_body),
                "sha256": sha256(relay_body).hexdigest(),
                "chunk_size": len(relay_body),
                "purpose": "voice_reference",
                "authorization_id": authorization_id,
            },
            headers=local_headers(host, port),
        )
        assert status == 201
        relay_id = str(relay_created["upload"]["session_id"])
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{relay_id}/chunks",
            {
                "chunk_number": 0,
                "data_base64": base64.b64encode(relay_body).decode(),
                "sha256": sha256(relay_body).hexdigest(),
            },
            headers=local_headers(host, port),
        )
        assert status == 200
        status, _, _ = request_json(
            host,
            port,
            "POST",
            f"/api/relay/uploads/{relay_id}/finalize",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200
        status, relay_profile = _create_profile(
            host,
            port,
            authorization_id,
            source={"type": "relay_upload", "session_id": relay_id},
        )
        assert status == 202
        profile_ids.append(str(relay_profile["profile"]["profile_id"]))
        status, failed_profile = _create_profile(
            host,
            port,
            authorization_id,
            source={
                "type": "download_url",
                "url": "https://files.example.test/empty.wav",
            },
        )
        assert status == 202
        failed_profile_id = str(failed_profile["profile"]["profile_id"])

        status, multi_rejected = _create_profile(
            host,
            port,
            authorization_id,
            source={
                "type": "download_url",
                "url": "https://files.example.test/reference.wav",
                "mixed_audio": True,
            },
            speaker={"count": 2, "target_id": "speaker-a", "confirmed": False},
        )
        assert status == 409
        assert multi_rejected["error"] == "speaker_confirmation_required"

        assert descriptor["model_revisions"]["voice_profile_extraction"] == (
            "fake-voice-profile-v1"
        )
        assert descriptor["slots"]["voice_profile_extraction"] == 1
        stop = Event()
        thread = Thread(
            target=worker_runtime.run_worker_loop,
            kwargs={
                "client": client,
                "pipeline": Pipeline(base_dir=base_dir, config=config),
                "descriptor": descriptor,
                "stop": stop,
            },
            daemon=True,
        )
        thread.start()
        profiles: dict[str, dict[str, object]] = {}
        for _ in range(300):
            status, listed, _ = request_json(host, port, "GET", "/api/voice/profiles")
            assert status == 200
            profiles = {
                str(item["profile_id"]): item for item in listed["profiles"]
            }
            if (
                all(
                    profiles.get(profile_id, {}).get("status") == "ready"
                    for profile_id in profile_ids
                )
                and profiles.get(failed_profile_id, {}).get("status") == "failed"
                and profiles.get(tampered_profile_id, {}).get("status") == "failed"
            ):
                break
            time.sleep(0.02)
        stop.set()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert all(profiles[profile_id]["status"] == "ready" for profile_id in profile_ids)
        assert profiles[failed_profile_id]["status"] == "failed"
        assert profiles[tampered_profile_id]["status"] == "failed"
        assert {
            profiles[profile_id]["source"]["type"] for profile_id in profile_ids
        } == {
            "media_inbox",
            "subscription_video",
            "download_url",
            "worker_local",
            "relay_upload",
        }
        assert all(
            profiles[profile_id]["backend_revision"] == "fake-voice-profile-v1"
            for profile_id in profile_ids
        )
        assert all(
            len(str(profiles[profile_id]["source_sha256"])) == 64
            for profile_id in profile_ids
        )
        assert local_source.read_bytes() == b"worker-local-source"
        assert not (workspace / "file-relay" / "files" / f"{relay_id}.relay").exists()


def test_bundled_fake_local_client_covers_voice_relay_and_failure_protocol(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    media_store = MediaStore(workspace)
    voice_store = VoiceProfileStore(workspace)
    relay_store = FileRelayStore(workspace / "file-relay")
    client = worker_runtime.LocalWorkerClient(
        media_store,
        voice_store=voice_store,
        relay_store=relay_store,
    )
    config = load_config(base_dir=make_base_dir(tmp_path), profile="default")
    config.asr.backend = "fake"
    descriptor = worker_runtime.build_worker_descriptor(
        config, worker_id="local-fake-worker", mode="all_in_one"
    )
    client.register(descriptor)
    authorization = voice_store.create_authorization(
        owner_id="owner",
        voice_owner="Speaker",
        subject_kind="self",
        rights_basis="self declaration",
        purposes=["narration"],
        expires_at=_future(),
        created_by="owner",
        evidence=None,
    )
    body = b"local-relay-source"
    upload = relay_store.create_upload(
        "owner",
        "relay.wav",
        len(body),
        sha256(body).hexdigest(),
        chunk_size=len(body),
        purpose="voice_reference",
        authorization_id=str(authorization["authorization_id"]),
    )
    relay_store.append_chunk(
        str(upload["session_id"]),
        "owner",
        0,
        body,
        sha256(body).hexdigest(),
    )
    relay_store.finalize_upload(str(upload["session_id"]), "owner")
    profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Local voice",
        purpose="narration",
        source={
            "type": "relay_upload",
            "session_id": str(upload["session_id"]),
            "filename": "relay.wav",
            "sha256": sha256(body).hexdigest(),
        },
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    relay_store.mark_voice_bound(
        str(upload["session_id"]), str(profile["profile_id"])
    )
    lease = client.claim_voice_profile("local-fake-worker")
    assert lease is not None
    first_relay_token = str(lease["input"]["source"]["relay_token"])
    restarted_client = worker_runtime.LocalWorkerClient(
        media_store,
        voice_store=voice_store,
        relay_store=relay_store,
    )
    registration = restarted_client.register(descriptor)
    resumed_leases = registration["voice_profile_leases"]
    assert len(resumed_leases) == 1
    assert resumed_leases[0]["lease_id"] == lease["lease_id"]
    assert resumed_leases[0]["input"]["source"]["relay_token"] != first_relay_token
    client = restarted_client
    lease = resumed_leases[0]
    source_path = client.fetch_voice_relay(
        "local-fake-worker", str(lease["lease_id"]), lease["input"]["source"]
    )
    assert source_path.read_bytes() == body
    client.heartbeat_voice_profile("local-fake-worker", str(lease["lease_id"]))
    completed = client.complete_voice_profile(
        "local-fake-worker",
        str(lease["lease_id"]),
        worker_runtime.fake_voice_profile_result(lease, body),
    )
    assert completed["status"] == "ready"
    assert relay_store.get_upload(str(upload["session_id"]))["status"] == "deleted"
    client.heartbeat("local-fake-worker", [], 1)

    failed_profile = voice_store.create_profile(
        owner_id="owner",
        authorization_id=str(authorization["authorization_id"]),
        display_name="Failure contract",
        purpose="narration",
        source={"type": "download_url", "url": "https://example.test/fail.wav"},
        speaker={"count": 1, "target_id": "speaker-1", "confirmed": True},
    )
    failed_lease = client.claim_voice_profile("local-fake-worker")
    assert failed_lease is not None
    failed = client.fail_voice_profile(
        "local-fake-worker",
        str(failed_lease["lease_id"]),
        "deterministic failure",
        retryable=False,
    )
    assert failed["profile_id"] == failed_profile["profile_id"]
    assert failed["status"] == "failed"
