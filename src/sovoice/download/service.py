from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from .base import DownloadResult
from .providers import FakeDownloadProvider, LocalFileDownloadProvider, YtDlpProvider
from .urls import normalize_media_url

if TYPE_CHECKING:
    from sovoice.config import AppConfig


def _normalize_provider_name(name: str) -> str:
    return str(name or "").strip().lower().replace("-", "_")


def _providers(config: AppConfig | None) -> list[object]:
    if config is not None:
        ytdlp_cfg = config.download.providers.ytdlp
        ytdlp = YtDlpProvider(
            format_selector=ytdlp_cfg.format,
            retries=ytdlp_cfg.retries,
            extractor_retries=ytdlp_cfg.extractor_retries,
            proxy=ytdlp_cfg.proxy,
            extractor_args=ytdlp_cfg.extractor_args,
            remote_components=ytdlp_cfg.remote_components,
            cookies_env=ytdlp_cfg.cookies_env,
            cookies_from_browser=ytdlp_cfg.cookies_from_browser,
            impersonate=ytdlp_cfg.impersonate,
            po_token_env=ytdlp_cfg.po_token_env,
        )
    else:
        ytdlp = YtDlpProvider()
    return [LocalFileDownloadProvider(), FakeDownloadProvider(), ytdlp]


def download_media(
    url: str,
    output_dir: Path,
    *,
    config: AppConfig | None = None,
    provider_override: str | None = None,
) -> DownloadResult:
    preferred = provider_override or (config.download.provider if config is not None else "auto")
    providers = _providers(config)
    preferred_name = _normalize_provider_name(preferred)
    if preferred_name and preferred_name != "auto":
        provider = next(
            (item for item in providers if _normalize_provider_name(item.name) == preferred_name),
            None,
        )
        if provider is None:
            available = ", ".join(sorted(str(item.name) for item in providers))
            raise ValueError(f"unsupported download provider: {preferred}. Available providers: {available}")
        return provider.download(url, output_dir)

    matches = [item for item in providers if item.supports(url)]
    if not matches:
        available = ", ".join(sorted(str(item.name) for item in providers))
        raise ValueError(f"no download provider matched URL: {url}. Available providers: {available}")
    matches.sort(key=lambda item: (-int(getattr(item, "priority", 0)), str(item.name)))
    provider = matches[0]
    return provider.download(url, output_dir)


__all__ = ["download_media", "normalize_media_url"]
