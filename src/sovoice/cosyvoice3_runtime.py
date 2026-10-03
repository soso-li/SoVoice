from __future__ import annotations

from functools import lru_cache
from hashlib import sha256
from importlib import metadata
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

from .cosyvoice3_hardware_gate import (
    COSYVOICE3_MODEL_REVISION,
    COSYVOICE3_MODEL_SHA256,
)


def collect_cosyvoice3_worker_identity(worker_id: str) -> dict[str, Any]:
    chip = _sysctl("machdep.cpu.brand_string") if sys.platform == "darwin" else ""
    raw_memory = _sysctl("hw.memsize") if sys.platform == "darwin" else ""
    try:
        memory_gib = int(raw_memory) / (1024**3)
    except ValueError:
        memory_gib = 0.0

    runtime_version = ""
    fork_commit = ""
    try:
        distribution = metadata.distribution("mlx-audio-plus")
        runtime_version = f"mlx-audio-plus=={distribution.version}"
        direct_url = json.loads(distribution.read_text("direct_url.json") or "{}")
        fork_commit = str(_mapping(direct_url.get("vcs_info")).get("commit_id") or "")
    except (metadata.PackageNotFoundError, json.JSONDecodeError):
        pass

    lock = Path(__file__).parents[2] / "requirements" / "cosyvoice3-macos.lock"
    try:
        lock_sha256 = sha256(lock.read_bytes()).hexdigest()
    except OSError:
        lock_sha256 = ""
    model = cosyvoice3_model_snapshot() / "model.safetensors"
    model_revision = ""
    try:
        resolved = model.resolve(strict=True)
        stat = resolved.stat()
        digest = _cached_file_sha256(
            str(resolved),
            stat.st_dev,
            stat.st_ino,
            stat.st_size,
            stat.st_mtime_ns,
            stat.st_ctime_ns,
        )
        if digest == COSYVOICE3_MODEL_SHA256:
            model_revision = COSYVOICE3_MODEL_REVISION
    except (OSError, RuntimeError):
        pass
    return {
        "worker_id": worker_id,
        "chip": chip,
        "memory_gib": memory_gib,
        "fork_commit": fork_commit,
        "runtime_version": runtime_version,
        "model_revision": model_revision,
        "dependency_lock_sha256": lock_sha256,
    }


def cosyvoice3_model_snapshot() -> Path:
    return _huggingface_cache() / (
        "models--mlx-community--Fun-CosyVoice3-0.5B-2512-fp16"
    ) / "snapshots" / COSYVOICE3_MODEL_REVISION


def _sysctl(name: str) -> str:
    try:
        result = subprocess.run(
            ["sysctl", "-n", name],
            check=True,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip()


def _huggingface_cache() -> Path:
    configured = os.environ.get("HF_HUB_CACHE")
    if configured:
        return Path(configured).expanduser()
    home = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface"))
    return home.expanduser() / "hub"


@lru_cache(maxsize=4)
def _cached_file_sha256(
    path: str,
    device: int,
    inode: int,
    size: int,
    mtime_ns: int,
    ctime_ns: int,
) -> str:
    digest = sha256()
    try:
        with Path(path).open("rb") as handle:
            opened = os.fstat(handle.fileno())
            if (
                opened.st_dev != device
                or opened.st_ino != inode
                or opened.st_size != size
                or opened.st_mtime_ns != mtime_ns
                or opened.st_ctime_ns != ctime_ns
            ):
                return ""
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
            closed = os.fstat(handle.fileno())
    except OSError:
        return ""
    if (
        closed.st_dev != device
        or closed.st_ino != inode
        or closed.st_size != size
        or closed.st_mtime_ns != mtime_ns
        or closed.st_ctime_ns != ctime_ns
    ):
        return ""
    return digest.hexdigest()


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}
