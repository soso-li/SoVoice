from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
from typing import Iterator
from urllib.parse import urlparse

from ..base import DownloadError, DownloadResult
from ..urls import extract_url_from_text, normalize_media_url


def ytdlp_command() -> list[str]:
    return [sys.executable, "-m", "yt_dlp"]


@contextmanager
def ytdlp_po_token_config_args(env_name: str) -> Iterator[list[str]]:
    token = os.getenv(env_name, "").strip() if env_name else ""
    if not token:
        yield []
        return
    if any(character in token for character in ("\x00", "\r", "\n")):
        raise ValueError("yt-dlp PO token must be a single line")
    descriptor, temporary_name = tempfile.mkstemp(
        prefix="sovoice-ytdlp-", suffix=".conf"
    )
    temporary_path = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            descriptor = -1
            handle.write(
                "--extractor-args "
                + shlex.quote(f"youtube:po_token={token}")
                + "\n"
            )
        yield ["--config-locations", str(temporary_path)]
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        temporary_path.unlink(missing_ok=True)


class YtDlpProvider:
    name = "ytdlp"
    priority = 100

    def __init__(
        self,
        *,
        format_selector: str = "worstaudio[language_preference>0]/worstaudio/bestaudio",
        retries: int = 3,
        extractor_retries: int = 3,
        proxy: str | None = None,
        extractor_args: str = "",
        remote_components: str = "",
        cookies_env: str = "YTDLP_COOKIES",
        cookies_from_browser: str = "",
        impersonate: str = "",
        po_token_env: str = "YTDLP_PO_TOKEN",
    ) -> None:
        self.format_selector = format_selector
        self.retries = int(retries)
        self.extractor_retries = int(extractor_retries)
        self.proxy = proxy
        self.extractor_args = extractor_args
        self.remote_components = remote_components
        self.cookies_env = cookies_env
        self.cookies_from_browser = cookies_from_browser
        self.impersonate = impersonate
        self.po_token_env = po_token_env

    def supports(self, url: str) -> bool:
        return bool(str(url or "").strip())

    @staticmethod
    def _run(cmd: list[str]) -> tuple[int, str, str]:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        return proc.returncode, proc.stdout, proc.stderr

    @staticmethod
    def _extract_download_info(
        stdout: str, output_dir: Path
    ) -> tuple[Path | None, str | None, dict[str, object]]:
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        candidates = [Path(line) for line in lines if Path(line).exists()]
        if candidates:
            path = candidates[-1]
            if path.exists():
                output_dir_path = output_dir.resolve()
                if path.resolve().parent != output_dir_path:
                    path = None
            else:
                path = None
        else:
            path = None

        media_exts = {".m4a", ".webm", ".opus", ".mp3", ".wav", ".flac", ".ogg", ".mp4"}
        media_fallback = sorted(
            p for p in output_dir.iterdir() if p.is_file() and p.suffix.lower() in media_exts
        )
        if media_fallback:
            path = path or media_fallback[0]

        title: str | None = None
        for line in lines:
            if line.endswith((".mp3", ".m4a", ".mp4", ".webm", ".wav", ".flac", ".ogg", ".opus")):
                continue
            if title is None:
                title = line
            if title is not None:
                break

        metadata: dict[str, object] = {}
        info_path = next(iter(sorted(output_dir.glob("*.info.json"))), None)
        if info_path is not None:
            try:
                info = json.loads(info_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                info = {}
            if isinstance(info, dict):
                title = str(info.get("title") or title or "").strip() or None
                creator = str(
                    info.get("uploader")
                    or info.get("channel")
                    or info.get("creator")
                    or info.get("author")
                    or ""
                ).strip()
                timestamp = info.get("release_timestamp") or info.get("timestamp")
                published_at = None
                if isinstance(timestamp, (int, float)) and not isinstance(timestamp, bool):
                    published_at = datetime.fromtimestamp(float(timestamp), UTC).isoformat()
                elif str(info.get("release_date") or info.get("upload_date") or ""):
                    raw_date = str(
                        info.get("release_date") or info.get("upload_date")
                    )
                    try:
                        published_at = datetime.strptime(raw_date, "%Y%m%d").replace(
                            tzinfo=UTC
                        ).isoformat()
                    except ValueError:
                        pass
                duration = info.get("duration")
                language = str(info.get("language") or "").strip()
                metadata = {
                    "creator": creator or None,
                    "published_at": published_at,
                    "language": language or None,
                    "duration": (
                        float(duration)
                        if isinstance(duration, (int, float))
                        and not isinstance(duration, bool)
                        and duration > 0
                        else None
                    ),
                }

        return path, title, metadata

    def download(self, url: str, output_dir: Path) -> DownloadResult:
        raw_url = extract_url_from_text(url)
        effective_url = normalize_media_url(raw_url)
        output_template = output_dir / "%(title)s.%(ext)s"
        base_cmd = ytdlp_command() + [
            "--no-playlist",
            "--no-progress",
            "--no-update",
            "--retries",
            str(self.retries),
            "--extractor-retries",
            str(self.extractor_retries),
            "--fragment-retries",
            str(self.retries),
            "--retry-sleep",
            "http:exp=1:8",
            "--retry-sleep",
            "fragment:exp=1:8",
            "--retry-sleep",
            "extractor:exp=1:8",
            "--write-info-json",
            "--print",
            "after_move:filepath",
            "--print",
            "title",
            "-o",
            str(output_template),
        ]
        if self.proxy is not None:
            base_cmd += ["--proxy", str(self.proxy)]
        remote_components = str(self.remote_components or "").strip()
        if remote_components:
            base_cmd += ["--remote-components", remote_components]
        impersonate = str(self.impersonate or "").strip()
        if impersonate:
            base_cmd += ["--impersonate", impersonate]
        is_youtube = urlparse(effective_url).hostname in {
            "youtube.com", "www.youtube.com", "youtu.be"
        }
        if is_youtube:
            base_cmd += ["--ignore-config"]
        anonymous_cmd = base_cmd + ["-f", self.format_selector, effective_url]
        cookies_file = os.getenv(self.cookies_env, "").strip()
        if cookies_file:
            base_cmd += ["--cookies", cookies_file]
        else:
            cookies_from_browser = str(self.cookies_from_browser or "").strip()
            if cookies_from_browser:
                base_cmd += ["--cookies-from-browser", cookies_from_browser]

        with ytdlp_po_token_config_args(self.po_token_env) as po_token_args:
            attempts: list[list[str]] = [
                base_cmd + ["-f", self.format_selector, effective_url]
            ]
            extractor_args = str(self.extractor_args or "").strip()
            extractor_cmd = (
                ["--extractor-args", extractor_args] if extractor_args else []
            )
            if extractor_cmd or po_token_args:
                attempts.insert(
                    0,
                    base_cmd
                    + [
                        "-f",
                        self.format_selector,
                        *extractor_cmd,
                        *po_token_args,
                        effective_url,
                    ],
                )
            if raw_url and raw_url != effective_url:
                attempts.append(base_cmd + ["-f", self.format_selector, raw_url])
            if url and url != raw_url:
                attempts.append(base_cmd + ["-f", self.format_selector, url])

            has_cookies = any(
                flag in base_cmd for flag in ("--cookies", "--cookies-from-browser")
            )
            if is_youtube and has_cookies:
                attempts = [anonymous_cmd, attempts[0]]
            errors: list[str] = []
            for index, cmd in enumerate(attempts):
                code, stdout, stderr = self._run(cmd)
                if code != 0:
                    errors.append(
                        stderr.strip() or stdout.strip() or "unknown yt-dlp error"
                    )
                    if is_youtube and has_cookies and index == 0:
                        reason = errors[-1].lower()
                        if not any(marker in reason for marker in (
                            "sign in", "login required", "log in", "private video",
                            "members-only", "members only", "requires authentication",
                        )):
                            break
                    continue

                out, title, metadata = self._extract_download_info(stdout, output_dir)
                if out is not None:
                    return DownloadResult(
                        source_file=out,
                        effective_url=effective_url,
                        title=title,
                        provider_name=self.name,
                        metadata={
                            "format_selector": self.format_selector,
                            "warnings": errors[-3:] if errors else [],
                            **metadata,
                        },
                    )
                errors.append("yt-dlp succeeded but no output file was found")

        raise DownloadError("\n\n".join(errors))
