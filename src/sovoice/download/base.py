from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


class DownloadError(RuntimeError):
    """Raised when media download fails."""


@dataclass
class DownloadResult:
    source_file: Path
    effective_url: str
    title: str | None
    provider_name: str
    metadata: dict[str, Any] = field(default_factory=dict)


class DownloadProvider(Protocol):
    name: str
    priority: int

    def supports(self, url: str) -> bool:
        ...

    def download(self, url: str, output_dir: Path) -> DownloadResult:
        ...
