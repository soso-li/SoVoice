from __future__ import annotations

from pathlib import Path
import shutil
from urllib.parse import unquote, urlparse

from ..base import DownloadResult


class LocalFileDownloadProvider:
    name = "local_file"
    priority = 100

    def supports(self, url: str) -> bool:
        return urlparse(str(url or "")).scheme == "file"

    def download(self, url: str, output_dir: Path) -> DownloadResult:
        source = _path_from_file_url(url)
        if not source.exists() or not source.is_file():
            raise FileNotFoundError(f"local media file not found: {source}")

        output_dir.mkdir(parents=True, exist_ok=True)
        target = output_dir / safe_filename(source.name)
        if source.resolve() != target.resolve():
            target = _unique_target(target)
            shutil.copy2(source, target)
        else:
            target = source

        return DownloadResult(
            source_file=target,
            effective_url=source.resolve().as_uri(),
            title=source.stem,
            provider_name=self.name,
            metadata={"local_path": str(source.resolve())},
        )


def _path_from_file_url(url: str) -> Path:
    parsed = urlparse(str(url or ""))
    if parsed.scheme != "file":
        raise ValueError("local file provider only supports file:// URLs")
    return Path(unquote(parsed.path)).expanduser().resolve()


def safe_filename(name: str, *, default: str = "local-media") -> str:
    text = "".join(ch if ch.isalnum() or ch in "._- " else "-" for ch in str(name or ""))
    text = " ".join(text.split()).strip(" .")
    return text or default


def _unique_target(target: Path) -> Path:
    if not target.exists():
        return target
    stem = target.stem or "local-media"
    suffix = target.suffix
    for idx in range(2, 10_000):
        candidate = target.with_name(f"{stem}-{idx}{suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"could not choose unique local media target for {target}")
