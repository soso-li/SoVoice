from __future__ import annotations

from http.client import HTTPConnection
import json
from pathlib import Path
import re
import shutil
from typing import Any
from urllib.parse import unquote

from sovoice.config import GatewayConfig
from sovoice.web import _transport_context

from test_web_api import make_base_dir, running_server


def request_json(
    host: str,
    port: int,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    request_headers = dict(headers or {})
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json")
    connection = HTTPConnection(host, port, timeout=10)
    try:
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        status = int(response.status)
        response_headers = {key.lower(): value for key, value in response.getheaders()}
        raw = response.read().decode("utf-8")
    finally:
        connection.close()
    return status, json.loads(raw) if raw else {}, response_headers


def local_headers(host: str, port: int) -> dict[str, str]:
    return {"Origin": f"http://{host}:{port}"}


def proxy_headers(
    *,
    token: str | None = None,
    cookie: str | None = None,
    forwarded_proto: str = "https",
) -> dict[str, str]:
    headers = {
        "Host": "sovoice.home.arpa",
        "Origin": "https://sovoice.home.arpa",
        "X-Forwarded-For": "192.0.2.50",
        "X-Forwarded-Proto": forwarded_proto,
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if cookie:
        headers["Cookie"] = cookie
    return headers


def service_headers(token: str) -> dict[str, str]:
    headers = proxy_headers(token=token)
    del headers["Origin"]
    return headers


def test_user_credential_is_shown_once_and_can_be_rotated_and_revoked(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Remote administrator", "role": "user"},
            headers=local_headers(host, port),
        )
        assert status == 201
        identity = created["identity"]
        identity_id = str(identity["identity_id"])
        first_credential = str(created["credential"])
        assert first_credential.startswith("sovoice_user_")
        assert identity["role"] == "user"

        status, listed, _ = request_json(host, port, "GET", "/api/identities")
        assert status == 200
        assert listed["identities"][0]["identity_id"] == identity_id
        assert "credential" not in listed["identities"][0]

        status, session, session_headers = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers=proxy_headers(token=first_credential),
        )
        assert status == 200
        assert session["identity"]["identity_id"] == identity_id
        cookie = session_headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "Secure" in cookie
        assert "SameSite=Strict" in cookie

        status, current, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/session",
            headers=proxy_headers(cookie=cookie.split(";", 1)[0]),
        )
        assert status == 200
        assert current["identity"]["identity_id"] == identity_id

        status, rotated, _ = request_json(
            host,
            port,
            "POST",
            f"/api/identities/{identity_id}/rotate",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200
        second_credential = str(rotated["credential"])
        assert second_credential.startswith("sovoice_user_")
        assert second_credential != first_credential

        status, denied, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/whoami",
            headers=proxy_headers(token=first_credential),
        )
        assert status == 401
        assert denied["error"] == "unauthorized"

        status, current, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/whoami",
            headers=proxy_headers(token=second_credential),
        )
        assert status == 200
        assert current["identity"]["identity_id"] == identity_id

        status, revoked, _ = request_json(
            host,
            port,
            "DELETE",
            f"/api/identities/{identity_id}",
            headers=local_headers(host, port),
        )
        assert status == 200
        assert revoked["identity"]["status"] == "revoked"

        status, denied, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/whoami",
            headers=proxy_headers(token=second_credential),
        )
        assert status == 401
        assert denied["error"] == "unauthorized"


def test_worker_and_reader_credentials_are_limited_to_their_roles(tmp_path: Path) -> None:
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
    workspace = tmp_path / "workspace"

    with running_server(base_dir, workspace) as (host, port):
        status, worker_created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "M2 worker", "role": "worker"},
            headers=local_headers(host, port),
        )
        assert status == 201
        worker_id = str(worker_created["identity"]["identity_id"])
        worker_token = str(worker_created["credential"])

        status, reader_created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "RSS reader", "role": "reader"},
            headers=local_headers(host, port),
        )
        assert status == 201
        reader_token = str(reader_created["credential"])

        status, user_created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Remote user", "role": "user"},
            headers=local_headers(host, port),
        )
        assert status == 201
        user_token = str(user_created["credential"])

        status, created_media, _ = request_json(
            host,
            port,
            "POST",
            "/api/media",
            {"url": "https://youtu.be/access-control"},
            headers=local_headers(host, port),
        )
        assert status == 202
        media_id = str(created_media["media"]["media_id"])

        status, reader_identity, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/whoami",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200
        assert reader_identity["identity"]["scopes"] == [
            "reader:associations:write",
            "reader:results:read",
        ]

        denied_payloads = []
        for path in (f"/api/media/{media_id}", "/api/media/not-a-real-media-id"):
            status, denied, _ = request_json(
                host,
                port,
                "GET",
                path,
                headers=proxy_headers(token=reader_token),
            )
            assert status == 403
            denied_payloads.append(denied)
        assert denied_payloads[0] == denied_payloads[1]

        denied_registrations = []
        for capabilities in (["transcribe"], "not-a-list"):
            status, denied, _ = request_json(
                host,
                port,
                "POST",
                "/api/workers/register",
                {"worker_id": worker_id, "capabilities": capabilities},
                headers=proxy_headers(token=reader_token),
            )
            assert status == 403
            denied_registrations.append(denied)
        assert denied_registrations[0] == denied_registrations[1]

        status, hidden, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/someone-else/leases/claim",
            {},
            headers=proxy_headers(token=worker_token),
        )
        assert status == 404
        assert hidden == {"error": "worker_not_found", "detail": "worker not found"}

        status, registered, _ = request_json(
            host,
            port,
            "POST",
            "/api/workers/register",
            {
                "worker_id": worker_id,
                "software_version": "test-worker-1.0",
                "capabilities": ["transcribe"],
                "model_revisions": {"transcribe": "test-transcribe-revision"},
                "slots": {"transcribe": 1},
                "mode": "remote",
            },
            headers=proxy_headers(token=worker_token),
        )
        assert status == 200
        assert registered["worker"]["worker_id"] == worker_id

        status, claimed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/{worker_id}/leases/claim",
            {},
            headers=proxy_headers(token=worker_token),
        )
        assert status == 200
        lease_id = str(claimed["lease"]["lease_id"])

        status, completed, _ = request_json(
            host,
            port,
            "POST",
            f"/api/workers/{worker_id}/leases/{lease_id}/complete",
            {
                "main_transcript": "role isolated transcript\n",
                "srt": "1\n00:00:00,000 --> 00:00:01,000\nrole isolated transcript\n",
                "media_duration_seconds": 1.0,
            },
            headers=proxy_headers(token=worker_token),
        )
        assert status == 200
        assert completed["media"]["media_id"] == media_id

        unauthorized_payloads = []
        for candidate_id in (media_id, "not-a-real-media-id"):
            status, unauthorized, _ = request_json(
                host,
                port,
                "POST",
                f"/api/media/{candidate_id}/summarize",
                {},
                headers=proxy_headers(),
            )
            assert status == 401
            unauthorized_payloads.append(unauthorized)
        assert unauthorized_payloads[0] == unauthorized_payloads[1]

        for token in (worker_token, reader_token):
            forbidden_payloads = []
            for candidate_id in (media_id, "not-a-real-media-id"):
                status, forbidden, _ = request_json(
                    host,
                    port,
                    "POST",
                    f"/api/media/{candidate_id}/summarize",
                    {},
                    headers=proxy_headers(token=token),
                )
                assert status == 403
                forbidden_payloads.append(forbidden)
            assert forbidden_payloads[0] == forbidden_payloads[1]

        status, requested, _ = request_json(
            host,
            port,
            "POST",
            f"/api/media/{media_id}/summarize",
            {},
            headers=proxy_headers(token=user_token),
        )
        assert status == 202
        assert requested["target"]["kind"] == "summarize"
        assert requested["target"]["status"] == "queued"

        status, association, _ = request_json(
            host,
            port,
            "POST",
            "/api/reader/associations",
            {
                "external_item_id": "rss-item-42",
                "url": "https://youtu.be/access-control",
                "action": "transcribe",
            },
            headers=service_headers(reader_token),
        )
        assert status == 201
        assert association["association"]["external_item_id"] == "rss-item-42"

        status, associations, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200
        assert [item["external_item_id"] for item in associations["associations"]] == [
            "rss-item-42"
        ]

        status, result, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/rss-item-42/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 200
        assert result["result"]["media_id"] == media_id
        assert result["result"]["outputs"]["main_transcript"] == "role isolated transcript\n"
        assert result["result"]["outputs"]["srt"].startswith("1\n00:00:00,000")

        status, other_reader, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Other RSS reader", "role": "reader"},
            headers=local_headers(host, port),
        )
        assert status == 201
        other_reader_token = str(other_reader["credential"])
        hidden_payloads = []
        for external_item_id in ("rss-item-42", "not-owned"):
            status, hidden, _ = request_json(
                host,
                port,
                "GET",
                f"/api/reader/associations/{external_item_id}/result",
                headers=proxy_headers(token=other_reader_token),
            )
            assert status == 404
            hidden_payloads.append(hidden)
        assert hidden_payloads[0] == hidden_payloads[1]

        status, deleted, _ = request_json(
            host,
            port,
            "DELETE",
            "/api/reader/associations/rss-item-42",
            headers=service_headers(reader_token),
        )
        assert status == 200
        assert deleted["status"] == "deleted"
        status, hidden, _ = request_json(
            host,
            port,
            "GET",
            "/api/reader/associations/rss-item-42/result",
            headers=proxy_headers(token=reader_token),
        )
        assert status == 404
        assert hidden == hidden_payloads[0]

        status, denied, _ = request_json(
            host,
            port,
            "GET",
            "/api/settings",
            headers=proxy_headers(token=worker_token),
        )
        assert status == 403
        assert denied["error"] == "forbidden"


def test_cross_device_http_is_rejected_and_forwarded_scheme_is_only_trusted_from_proxy(
    tmp_path: Path,
) -> None:
    direct_remote = _transport_context("192.0.2.10", {}, GatewayConfig())
    assert direct_remote.allowed is False
    assert direct_remote.mode == "direct_remote"

    spoofed = _transport_context(
        "192.0.2.10",
        {"X-Forwarded-For": "198.51.100.20", "X-Forwarded-Proto": "https"},
        GatewayConfig(),
    )
    assert spoofed.allowed is False
    assert spoofed.mode == "untrusted_forwarder"

    trusted = _transport_context(
        "192.0.2.10",
        {"X-Forwarded-For": "198.51.100.20", "X-Forwarded-Proto": "https"},
        GatewayConfig(trusted_proxies=["192.0.2.0/24"]),
    )
    assert trusted.allowed is True
    assert trusted.mode == "trusted_proxy"
    assert trusted.client_ip == "198.51.100.20"

    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, denied, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/whoami",
            headers=proxy_headers(forwarded_proto="http"),
        )
        assert status == 426
        assert denied["error"] == "https_required"
        assert denied["detail"] == "cross-device access requires HTTPS"
        assert denied["diagnostics"]["checks"]["https_boundary"]["ok"] is False
        assert "HTTPS" in " ".join(denied["diagnostics"]["warnings"])

        status, denied, _ = request_json(
            host,
            port,
            "OPTIONS",
            "/api/auth/whoami",
            headers=proxy_headers(forwarded_proto="http"),
        )
        assert status == 426
        assert denied["error"] == "https_required"

        connection = HTTPConnection(host, port, timeout=10)
        try:
            connection.request("OPTIONS", "/api/auth/whoami")
            response = connection.getresponse()
            assert response.status == 501
            response.read()
        finally:
            connection.close()

        status, denied, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/whoami",
            headers=proxy_headers(),
        )
        assert status == 401
        assert denied["error"] == "unauthorized"

        status, _settings, _ = request_json(host, port, "GET", "/api/settings")
        assert status == 200


def test_insecure_lan_mode_only_accepts_private_network_peers() -> None:
    direct_lan = _transport_context(
        "192.168.1.25",
        {},
        GatewayConfig(),
        allow_insecure_lan=True,
    )
    assert direct_lan.allowed is True
    assert direct_lan.mode == "direct_lan"
    assert direct_lan.client_ip == "192.168.1.25"

    spoofed_lan = _transport_context(
        "10.0.0.25",
        {"X-Forwarded-For": "8.8.8.8", "X-Forwarded-Proto": "https"},
        GatewayConfig(trusted_proxies=[]),
        allow_insecure_lan=True,
    )
    assert spoofed_lan.allowed is True
    assert spoofed_lan.mode == "direct_lan"
    assert spoofed_lan.client_ip == "10.0.0.25"

    public = _transport_context(
        "8.8.8.8",
        {},
        GatewayConfig(),
        allow_insecure_lan=True,
    )
    assert public.allowed is False
    assert public.mode == "direct_remote"


def test_security_diagnostics_report_proxy_checks_without_exposing_credentials(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, created, _ = request_json(
            host,
            port,
            "POST",
            "/api/identities",
            {"name": "Diagnostics administrator", "role": "user"},
            headers=local_headers(host, port),
        )
        assert status == 201
        identity_id = str(created["identity"]["identity_id"])
        credential = str(created["credential"])

        status, diagnostics, _ = request_json(
            host,
            port,
            "GET",
            "/api/security/diagnostics",
            headers={
                **proxy_headers(token=credential),
                "X-Forwarded-For": credential,
            },
        )
        assert status == 200
        assert diagnostics["transport"]["mode"] == "trusted_proxy"
        assert diagnostics["transport"]["original_scheme"] == "https"
        assert diagnostics["transport"]["client_ip"] == "127.0.0.1"
        assert diagnostics["checks"]["https_boundary"]["ok"] is True
        assert diagnostics["checks"]["trusted_proxy"]["ok"] is True
        assert diagnostics["checks"]["realtime_proxy_buffering"]["ok"] is False
        assert diagnostics["identities"]["active_by_role"]["user"] == 1
        assert any(
            entry["identity_id"] == identity_id
            and entry["path"] == "/api/security/diagnostics"
            for entry in diagnostics["recent_access"]
        )
        assert credential not in json.dumps(diagnostics)


def test_loopback_browser_can_exchange_a_local_session_but_proxy_requires_user_credential(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(base_dir, workspace) as (host, port):
        status, denied, _ = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers=proxy_headers(),
        )
        assert status == 401
        assert denied["error"] == "unauthorized"

        status, stale_cookie_session, _ = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers={
                **local_headers(host, port),
                "Cookie": "sovoice_session=expired",
            },
        )
        assert status == 200
        assert stale_cookie_session["identity"]["identity_id"] == "local-loopback-user"

        status, session, response_headers = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200
        assert session["identity"]["identity_id"] == "local-loopback-user"
        cookie = response_headers["set-cookie"]
        assert "HttpOnly" in cookie
        assert "Secure" not in cookie

        status, current, _ = request_json(
            host,
            port,
            "GET",
            "/api/auth/session",
            headers={"Cookie": cookie.split(";", 1)[0]},
        )
        assert status == 200
        assert current["identity"]["role"] == "user"

        session_cookie = cookie.split(";", 1)[0]
        authenticated_local_headers = {
            **local_headers(host, port),
            "Cookie": session_cookie,
        }
        status, identities, _ = request_json(
            host,
            port,
            "GET",
            "/api/identities",
            headers={"Cookie": session_cookie},
        )
        assert status == 200
        assert all(
            identity["identity_id"] != "local-loopback-user"
            for identity in identities["identities"]
        )

        status, denied, _ = request_json(
            host,
            port,
            "DELETE",
            "/api/identities/local-loopback-user",
            headers=authenticated_local_headers,
        )
        assert status == 409
        assert denied["error"] == "identity_not_managed"

        status, replacement_session, _ = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers=local_headers(host, port),
        )
        assert status == 200
        assert replacement_session["identity"]["identity_id"] == "local-loopback-user"


def test_private_lan_browser_through_trusted_https_proxy_can_exchange_local_session(
    tmp_path: Path,
) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    with running_server(
        base_dir,
        workspace,
        allow_insecure_lan=True,
    ) as (host, port):
        lan_headers = proxy_headers()
        lan_headers["X-Forwarded-For"] = "192.168.1.50"
        status, session, response_headers = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers=lan_headers,
        )
        assert status == 200
        assert session["identity"]["identity_id"] == "local-loopback-user"
        assert "Secure" in response_headers["set-cookie"]

        status, denied, _ = request_json(
            host,
            port,
            "POST",
            "/api/auth/session",
            {},
            headers=proxy_headers(),
        )
        assert status == 401
        assert denied["error"] == "unauthorized"


def test_web_ui_uses_session_gate_and_supports_identity_administration() -> None:
    static_root = Path(__file__).parents[1] / "src" / "sovoice" / "web" / "static"
    html = (static_root / "index.html").read_text(encoding="utf-8")
    script = (static_root / "app.js").read_text(encoding="utf-8")

    assert 'id="auth-gate"' in html
    assert 'id="identity-create-btn"' in html
    assert '<option value="client">Apple 设备</option>' in html
    assert 'id="settings-trusted-proxies"' in html
    assert 'id="settings-api-token"' not in html
    assert "/api/auth/session" in script
    assert "/api/identities" in script
    assert "/api/security/diagnostics" in script
    # Browser storage may remember only the reading size preference, never a credential.
    storage_uses = re.findall(r"localStorage(\.\w+\('[^']*')?", script)
    assert all(
        use in {".getItem('sovoice-reading-text-size'", ".setItem('sovoice-reading-text-size'"}
        for use in storage_uses
    )


def test_http_logs_never_include_full_client_credentials(tmp_path: Path, capsys: Any) -> None:
    base_dir = make_base_dir(tmp_path)
    workspace = tmp_path / "workspace"
    credentials = []
    encoded_credentials = []
    with running_server(base_dir, workspace) as (host, port):
        for role in ("user", "client", "worker", "reader"):
            status, created, _ = request_json(
                host,
                port,
                "POST",
                "/api/identities",
                {"name": f"Log test {role}", "role": role},
                headers=local_headers(host, port),
            )
            assert status == 201
            credential = str(created["credential"])
            credentials.append(credential)
            status, _identity, _ = request_json(
                host,
                port,
                "GET",
                f"/api/auth/whoami?credential={credential}",
                headers=proxy_headers(token=credential),
            )
            assert status == 200

            connection = HTTPConnection(host, port, timeout=10)
            try:
                connection.request(
                    "GET",
                    f"/api/{credential}",
                    headers=proxy_headers(token=credential),
                )
                response = connection.getresponse()
                response.read()
            finally:
                connection.close()

            encoded = credential.replace("s", "%73", 1).replace("_", "%5F")
            encoded_nested = encoded
            for _ in range(12):
                encoded_nested = encoded_nested.replace("%", "%25")
            encoded_credentials.append(encoded_nested)
            connection = HTTPConnection(host, port, timeout=10)
            try:
                connection.request(
                    "GET",
                    f"/api/{encoded_nested}",
                    headers=proxy_headers(token=credential),
                )
                response = connection.getresponse()
                response.read()
            finally:
                connection.close()

        status, diagnostics, _ = request_json(
            host,
            port,
            "GET",
            "/api/security/diagnostics",
            headers=proxy_headers(token=credentials[0]),
        )
        assert status == 200
        encoded_diagnostics = json.dumps(diagnostics)
        decoded_diagnostics = encoded_diagnostics
        while (next_value := unquote(decoded_diagnostics)) != decoded_diagnostics:
            decoded_diagnostics = next_value
        assert all(credential not in encoded_diagnostics for credential in credentials)
        assert all(credential not in decoded_diagnostics for credential in credentials)
        assert all(encoded not in encoded_diagnostics for encoded in encoded_credentials)

    stderr = capsys.readouterr().err
    decoded_stderr = stderr
    while (next_value := unquote(decoded_stderr)) != decoded_stderr:
        decoded_stderr = next_value
    assert all(credential not in stderr for credential in credentials)
    assert all(credential not in decoded_stderr for credential in credentials)
    assert all(encoded not in stderr for encoded in encoded_credentials)
