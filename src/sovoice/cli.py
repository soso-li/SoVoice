from __future__ import annotations

import argparse
from collections.abc import Iterable
import json
import os
from pathlib import Path
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from .config import load_config
from .hub_application import HubApplication
from .media_workflow import MediaStore
from .spoken_text import LANGUAGE_MODES
from .voice_studio_catalog import (
    DEFAULT_LANGUAGE_MODE,
    DEFAULT_SPEED,
    DEFAULT_STYLE,
    SPEEDS,
    STYLES,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sovoice",
        description="Single URL -> ASR -> prompt packs -> summary/analysis reports",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    watchlater = sub.add_parser("watchlater-refresh", help="refresh configured Watch Later sources")
    watchlater.add_argument(
        "--platform",
        choices=["all", "youtube", "bilibili"],
        default="all",
        help="source platform to refresh",
    )
    watchlater.add_argument("--limit", type=int, default=None, help="max new items to inspect")
    watchlater.add_argument("--profile", default="default", help="config profile name")

    def add_hub_arguments(command: argparse.ArgumentParser) -> None:
        command.add_argument(
            "--hub",
            default=None,
            help="Hub base URL (default: SOVOICE_HUB_URL or http://127.0.0.1:8765)",
        )

    transcribe = sub.add_parser("transcribe", help="transcribe a local audio/video file")
    transcribe.add_argument("file", help="local audio/video file")
    transcribe.add_argument("--asr", dest="asr_backend", default=None, help="ASR backend")
    transcribe.add_argument("--profile", default="default", help="config profile name")
    transcribe.add_argument(
        "--dictionary",
        action="append",
        default=[],
        help="dictionary correction as OLD=NEW, JSON object, or JSON file; repeatable",
    )
    add_hub_arguments(transcribe)

    align = sub.add_parser("align", help="align text against a local audio file")
    align.add_argument("file", help="local audio file")
    align.add_argument("--text", required=True, help="text to align")
    align.add_argument("--asr", dest="asr_backend", default=None, help="ASR backend")
    align.add_argument("--language", default=None, help="language hint")
    align.add_argument("--profile", default="default", help="config profile name")
    add_hub_arguments(align)

    segment = sub.add_parser("segment", help="split text into semantic segments")
    segment.add_argument("--text", required=True, help="text to segment")
    add_hub_arguments(segment)

    models = sub.add_parser("models", help="list built-in ASR model profiles")
    add_hub_arguments(models)

    web = sub.add_parser("web", help="start browser-based media dashboard")
    web.add_argument("--host", default="127.0.0.1", help="listen host (default: 127.0.0.1)")
    web.add_argument("--port", type=int, default=8765, help="listen port (default: 8765)")
    web.add_argument(
        "--allow-insecure-lan",
        action="store_true",
        help="allow credentialless browser access from private LAN peers",
    )
    web.add_argument(
        "--profile",
        default="default",
        help="config profile name for media processing (default: default)",
    )
    web.add_argument("--workspace", default=None, help="override workspace directory")
    web.add_argument("--base-dir", default=None, help=argparse.SUPPRESS)

    gateway = sub.add_parser("gateway", help="start the local Web, /v1, and /mcp gateway")
    gateway.add_argument("--host", default="127.0.0.1", help="listen host (default: 127.0.0.1)")
    gateway.add_argument("--port", type=int, default=8765, help="listen port (default: 8765)")
    gateway.add_argument(
        "--allow-insecure-lan",
        action="store_true",
        help="allow credentialless browser access from private LAN peers",
    )
    gateway.add_argument(
        "--profile",
        default="default",
        help="config profile name for media processing (default: default)",
    )
    gateway.add_argument("--workspace", default=None, help="override workspace directory")
    gateway.add_argument("--base-dir", default=None, help=argparse.SUPPRESS)

    worker = sub.add_parser("worker", help="run a distributed Worker against a Hub")
    worker.add_argument("--hub", required=True, help="Hub base URL")
    worker.add_argument("--worker-id", required=True, help="Worker identity ID")
    worker.add_argument("--profile", default="default", help="config profile name")
    worker.add_argument("--workspace", default=None, help="override workspace directory")

    voice_generate = sub.add_parser(
        "voice-generate", help="generate a short offline Voice Studio WAV"
    )
    voice_generate.add_argument("--profile-id", required=True)
    voice_generate.add_argument("--text", required=True)
    voice_generate.add_argument("--spoken-text", default=None)
    voice_generate.add_argument(
        "--language-mode", choices=list(LANGUAGE_MODES), default=DEFAULT_LANGUAGE_MODE
    )
    voice_generate.add_argument("--dictionary-revision", default=None)
    voice_generate.add_argument(
        "--style",
        choices=list(STYLES),
        default=DEFAULT_STYLE,
    )
    voice_generate.add_argument("--style-instruction", default=None)
    voice_generate.add_argument(
        "--speed", choices=list(SPEEDS), default=DEFAULT_SPEED
    )
    voice_generate.add_argument("--seed", type=int, default=None)
    voice_generate.add_argument("--allow-unverified-language", action="store_true")
    voice_generate.add_argument(
        "--hub",
        default=None,
        help="Hub base URL (default: SOVOICE_HUB_URL or http://127.0.0.1:8765)",
    )

    voice_list = sub.add_parser("voice-list", help="list Voice Studio generations")
    add_hub_arguments(voice_list)
    voice_get = sub.add_parser("voice-get", help="get a Voice Studio generation")
    voice_get.add_argument("generation_id")
    add_hub_arguments(voice_get)
    voice_export = sub.add_parser("voice-export", help="export generated voice audio")
    voice_export.add_argument("generation_id")
    voice_export.add_argument("--format", choices=["wav", "flac", "mp3"], required=True)
    voice_export.add_argument("--sample-rate", type=int, default=None)
    add_hub_arguments(voice_export)
    voice_download = sub.add_parser("voice-download", help="download generated voice audio")
    voice_download.add_argument("generation_id")
    voice_download.add_argument("--asset-id", default="master")
    voice_download.add_argument("--output", required=True)
    add_hub_arguments(voice_download)
    voice_delete = sub.add_parser("voice-delete", help="delete a Voice Studio generation")
    voice_delete.add_argument("generation_id")
    add_hub_arguments(voice_delete)

    media_submit = sub.add_parser("media-submit", help="submit a URL to the media inbox")
    media_submit.add_argument("url")
    add_hub_arguments(media_submit)
    media_list = sub.add_parser("media-list", help="list media inbox entries")
    add_hub_arguments(media_list)
    media_get = sub.add_parser("media-get", help="get one media inbox entry")
    media_get.add_argument("media_id")
    add_hub_arguments(media_get)
    media_retry = sub.add_parser("media-retry", help="retry one failed media entry")
    media_retry.add_argument("media_id")
    add_hub_arguments(media_retry)
    media_artifact = sub.add_parser(
        "media-artifact", help="download one media transcript or summary artifact"
    )
    media_artifact.add_argument("media_id")
    media_artifact.add_argument("kind")
    media_artifact.add_argument("--output", required=True)
    add_hub_arguments(media_artifact)

    return parser


def _create_voice_generation(
    hub_url: str,
    credential: str,
    payload: dict[str, object],
) -> dict[str, object]:
    result = _voice_hub_json(
        hub_url, credential, "POST", "/api/voice/generations", payload
    )
    if not isinstance(result.get("generation"), dict):
        raise RuntimeError("Hub voice generation response is invalid")
    return result


MAX_HUB_RESPONSE_BYTES = 256 * 1024 * 1024
MAX_HUB_ERROR_BYTES = 64 * 1024


def _read_hub_response(response: object, *, max_bytes: int) -> bytes:
    body = response.read(max_bytes + 1)  # type: ignore[attr-defined]
    if len(body) > max_bytes:
        raise RuntimeError("Hub response exceeds size limit")
    return body


def _hub_request(
    hub_url: str,
    credential: str,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    *,
    body: bytes | Iterable[bytes] | None = None,
    content_type: str = "application/json",
    content_length: int | None = None,
    timeout: float | None = 30,
) -> bytes:
    hub_url = hub_url.strip().rstrip("/")
    parsed = urlparse(hub_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Hub URL must start with http:// or https://")
    if payload is not None and body is not None:
        raise ValueError("Hub request cannot contain both JSON and raw body")
    headers = {"Content-Type": content_type}
    if content_length is not None:
        headers["Content-Length"] = str(content_length)
    if credential:
        headers["Authorization"] = f"Bearer {credential}"
    else:
        headers["Origin"] = f"{parsed.scheme}://{parsed.netloc}"
    request = Request(
        f"{hub_url}{path}",
        data=body if body is not None else (
            json.dumps(payload, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        ),
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return _read_hub_response(response, max_bytes=MAX_HUB_RESPONSE_BYTES)
    except HTTPError as exc:
        try:
            error = json.loads(
                _read_hub_response(exc, max_bytes=MAX_HUB_ERROR_BYTES).decode("utf-8")
            )
        except (UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
            error = {}
        detail = str(error.get("detail") or error.get("error") or exc.reason)
        raise RuntimeError(detail) from exc
    except URLError as exc:
        raise RuntimeError(f"Hub request failed: {exc.reason}") from exc


def _hub_multipart_json(
    hub_url: str,
    credential: str,
    path: str,
    fields: dict[str, str],
    *,
    file_field: str,
    file_path: Path,
) -> dict[str, object]:
    parsed = urlparse(hub_url.strip().rstrip("/"))
    local_hub = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if local_hub:
        fields = {**fields, "file_path": str(file_path.expanduser().resolve())}
    boundary = f"----sovoice-cli-{uuid4().hex}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
                value.encode("utf-8"),
                b"\r\n",
            ]
        )
    closing = f"--{boundary}--\r\n".encode()
    if local_hub:
        chunks.append(closing)
        body: bytes | Iterable[bytes] = b"".join(chunks)
        content_length = None
    else:
        chunks.extend(
            [
                f"--{boundary}\r\n".encode(),
                (
                    f'Content-Disposition: form-data; name="{file_field}"; '
                    f'filename="{file_path.name}"\r\n'
                    "Content-Type: application/octet-stream\r\n\r\n"
                ).encode(),
            ]
        )
        prefix = b"".join(chunks)
        suffix = b"\r\n" + closing

        def stream_upload() -> Iterable[bytes]:
            yield prefix
            with file_path.open("rb") as source:
                while chunk := source.read(1024 * 1024):
                    yield chunk
            yield suffix

        body = stream_upload()
        content_length = len(prefix) + file_path.stat().st_size + len(suffix)
    try:
        result = json.loads(
            _hub_request(
                hub_url,
                credential,
                "POST",
                path,
                body=body,
                content_type=f"multipart/form-data; boundary={boundary}",
                content_length=content_length,
                timeout=None,
            ).decode("utf-8")
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("Hub JSON response is invalid") from exc
    if not isinstance(result, dict):
        raise RuntimeError("Hub JSON response is invalid")
    return result


def _hub_json(
    hub_url: str,
    credential: str,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
    *,
    invalid_response_error: str = "Hub JSON response is invalid",
) -> dict[str, object]:
    try:
        result = json.loads(
            _hub_request(hub_url, credential, method, path, payload).decode(
                "utf-8"
            )
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(invalid_response_error) from exc
    if not isinstance(result, dict):
        raise RuntimeError(invalid_response_error)
    return result


def _voice_hub_json(
    hub_url: str,
    credential: str,
    method: str,
    path: str,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    return _hub_json(
        hub_url,
        credential,
        method,
        path,
        payload,
        invalid_response_error="Hub voice response is invalid",
    )


def _hub_settings(args: argparse.Namespace) -> tuple[str, str]:
    return (
        str(args.hub or os.getenv("SOVOICE_HUB_URL") or "http://127.0.0.1:8765"),
        str(os.getenv("SOVOICE_USER_CREDENTIAL") or ""),
    )


def _workspace_dir(base_dir: Path, config: object) -> Path:
    workspace = Path(str(getattr(config, "workspace_dir")))
    if not workspace.is_absolute():
        workspace = base_dir / workspace
    return workspace.resolve()


def _configure_runtime_path() -> None:
    preferred = [
        Path(sys.prefix) / "bin",
        Path.home() / ".local" / "bin",
        Path("/opt/homebrew/bin"),
        Path("/usr/local/bin"),
    ]
    existing = [Path(item) for item in os.environ.get("PATH", "").split(os.pathsep) if item]
    paths = preferred + [
        item
        for item in existing
        if not any(name in str(item).lower() for name in ("anaconda", "miniconda", "miniforge"))
    ]
    os.environ["PATH"] = os.pathsep.join(
        dict.fromkeys(str(item) for item in paths if item.is_dir())
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    _configure_runtime_path()
    base_dir = Path(getattr(args, "base_dir", None) or Path.cwd()).expanduser().resolve()

    if args.command in {"web", "gateway"}:
        from .web import run_server

    try:
        if args.command in {"web", "gateway"}:
            return run_server(
                base_dir=base_dir,
                host=args.host,
                port=args.port,
                profile=args.profile,
                workspace_override=args.workspace,
                allow_insecure_lan=args.allow_insecure_lan,
            )

        if args.command == "worker":
            from .worker_runtime import run_remote_worker

            cfg = load_config(base_dir=base_dir, profile=args.profile)
            if args.workspace:
                cfg.workspace_dir = args.workspace
            run_remote_worker(
                base_dir=base_dir,
                config=cfg,
                hub_url=args.hub,
                worker_id=args.worker_id,
                credential=os.getenv("SOVOICE_WORKER_CREDENTIAL"),
            )
            return 0

        if args.command == "voice-generate":
            hub_url, credential = _hub_settings(args)
            result = _create_voice_generation(
                hub_url,
                credential,
                {
                    "profile_id": args.profile_id,
                    "text": args.text,
                    "spoken_text": args.spoken_text,
                    "language_mode": args.language_mode,
                    "dictionary_revision": args.dictionary_revision,
                    "style": args.style,
                    "style_instruction": args.style_instruction,
                    "speed": args.speed,
                    "seed": args.seed,
                    "allow_unverified_language": args.allow_unverified_language,
                },
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command in {
            "voice-list",
            "voice-get",
            "voice-export",
            "voice-download",
            "voice-delete",
        }:
            hub_url, credential = _hub_settings(args)
            generation_id = quote(str(getattr(args, "generation_id", "")), safe="")
            if args.command == "voice-list":
                result = _voice_hub_json(
                    hub_url, credential, "GET", "/api/voice/generations"
                )
            elif args.command == "voice-get":
                result = _voice_hub_json(
                    hub_url,
                    credential,
                    "GET",
                    f"/api/voice/generations/{generation_id}",
                )
            elif args.command == "voice-export":
                result = _voice_hub_json(
                    hub_url,
                    credential,
                    "POST",
                    f"/api/voice/generations/{generation_id}/exports",
                    {"format": args.format, "sample_rate": args.sample_rate},
                )
            elif args.command == "voice-delete":
                result = _voice_hub_json(
                    hub_url,
                    credential,
                    "DELETE",
                    f"/api/voice/generations/{generation_id}",
                )
            else:
                asset_id = quote(str(args.asset_id), safe="")
                audio = _hub_request(
                    hub_url,
                    credential,
                    "GET",
                    f"/api/voice/generations/{generation_id}/assets/{asset_id}",
                )
                output = Path(args.output).expanduser()
                output.write_bytes(audio)
                result = {"output": str(output), "bytes": len(audio)}
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command in {
            "media-submit",
            "media-list",
            "media-get",
            "media-retry",
            "media-artifact",
        }:
            hub_url, credential = _hub_settings(args)
            media_id = quote(str(getattr(args, "media_id", "")), safe="")
            if args.command == "media-submit":
                result = _hub_json(
                    hub_url,
                    credential,
                    "POST",
                    "/api/media",
                    {
                        "url": args.url,
                        "discovery": {
                            "kind": "manual",
                            "id": "cli",
                            "label": "CLI",
                        },
                    },
                )
            elif args.command == "media-list":
                result = _hub_json(hub_url, credential, "GET", "/api/media")
            elif args.command == "media-get":
                result = _hub_json(
                    hub_url, credential, "GET", f"/api/media/{media_id}"
                )
            elif args.command == "media-retry":
                result = _hub_json(
                    hub_url,
                    credential,
                    "POST",
                    f"/api/media/{media_id}/retry",
                    {},
                )
            else:
                kind = quote(str(args.kind), safe="")
                artifact = _hub_request(
                    hub_url,
                    credential,
                    "GET",
                    f"/api/media/{media_id}/artifacts/{kind}",
                )
                output = Path(args.output).expanduser()
                output.write_bytes(artifact)
                result = {"output": str(output), "bytes": len(artifact)}
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

        if args.command in {"transcribe", "align", "segment", "models"}:
            hub_url, credential = _hub_settings(args)
            if args.command == "segment":
                payload = _hub_json(
                    hub_url,
                    credential,
                    "POST",
                    "/api/asr/segment",
                    {"text": args.text},
                )
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            if args.command == "models":
                payload = _hub_json(
                    hub_url, credential, "GET", "/api/asr/models"
                )
                print(json.dumps(payload, ensure_ascii=False, indent=2))
                return 0

            if args.command == "transcribe":
                from .asr.dictionary import parse_dictionary_entries

                fields = {
                    "profile": str(args.profile),
                    "dictionary": json.dumps(
                        parse_dictionary_entries(args.dictionary), ensure_ascii=False
                    ),
                }
                if args.asr_backend:
                    fields["asr"] = str(args.asr_backend)
                payload = _hub_multipart_json(
                    hub_url,
                    credential,
                    "/api/asr/transcribe",
                    fields,
                    file_field="media",
                    file_path=Path(args.file),
                )
            else:
                fields = {
                    "text": args.text,
                    "profile": str(args.profile),
                }
                if args.asr_backend:
                    fields["asr"] = str(args.asr_backend)
                if args.language:
                    fields["language"] = str(args.language)
                payload = _hub_multipart_json(
                    hub_url,
                    credential,
                    "/api/asr/align",
                    fields,
                    file_field="audio",
                    file_path=Path(args.file),
                )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0

        cfg = load_config(base_dir=base_dir, profile=args.profile)

        if args.command == "watchlater-refresh":
            media_store = MediaStore(_workspace_dir(base_dir, cfg))
            application = HubApplication(base_dir, cfg, media_store)
            result = application.refresh_watchlater(
                platform=args.platform,
                limit=args.limit,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0

    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
