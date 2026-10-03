from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
from typing import Any, NamedTuple

from .voice_profile_storage import managed_path


COSYVOICE3_REFERENCE_PROFILE_BACKEND = "cosyvoice3-reference-profile"


class VoiceProfileAssetSnapshot(NamedTuple):
    reference_only: bool
    assets: tuple[tuple[str, str, str, str, Any], ...]
    segments: tuple[tuple[str, str, str], ...]


class VoiceProfileAssetIntegrity:
    def __init__(self, profiles_dir: Path) -> None:
        self.profiles_dir = profiles_dir

    def snapshot(
        self, connection: sqlite3.Connection, profile_id: str
    ) -> VoiceProfileAssetSnapshot:
        profile = connection.execute(
            "SELECT backend FROM voice_profiles WHERE profile_id = ?",
            (profile_id,),
        ).fetchone()
        assets = connection.execute(
            """
            SELECT asset_id, kind, relative_path, sha256, size_bytes
            FROM voice_profile_assets WHERE profile_id = ?
            ORDER BY kind, relative_path, asset_id
            """,
            (profile_id,),
        ).fetchall()
        segments = connection.execute(
            """
            SELECT segment_id, relative_path, sha256 FROM voice_profile_segments
            WHERE profile_id = ? ORDER BY relative_path, segment_id
            """,
            (profile_id,),
        ).fetchall()
        return VoiceProfileAssetSnapshot(
            reference_only=(
                profile is not None
                and str(profile["backend"] or "")
                == COSYVOICE3_REFERENCE_PROFILE_BACKEND
            ),
            assets=tuple(
                (
                    str(row["asset_id"]),
                    str(row["kind"]),
                    str(row["relative_path"]),
                    str(row["sha256"]),
                    row["size_bytes"],
                )
                for row in assets
            ),
            segments=tuple(
                (
                    str(row["segment_id"]),
                    str(row["relative_path"]),
                    str(row["sha256"]),
                )
                for row in segments
            ),
        )

    def check(
        self, profile_id: str, snapshot: VoiceProfileAssetSnapshot
    ) -> str | None:
        kinds = [row[1] for row in snapshot.assets]
        if snapshot.reference_only:
            if kinds != ["reference_audio"] or snapshot.segments:
                return "asset_collection_incomplete"
        elif (
            kinds.count("reference_audio") != 1
            or kinds.count("voice_feature") != 1
            or kinds.count("extracted_segment") < 1
            or kinds.count("profile_cache") < 1
        ):
            return "asset_collection_incomplete"
        allowed = {
            "reference_audio",
            "voice_feature",
            "extracted_segment",
            "profile_cache",
        }
        if any(kind not in allowed for kind in kinds):
            return "asset_collection_incomplete"
        segment_assets = sorted(
            (row[2], row[3])
            for row in snapshot.assets
            if row[1] == "extracted_segment"
        )
        if segment_assets != sorted((row[1], row[2]) for row in snapshot.segments):
            return "segment_collection_mismatch"
        try:
            root = managed_path(self.profiles_dir / profile_id, self.profiles_dir)
        except (OSError, RuntimeError, ValueError):
            return "profile_path_invalid"
        seen_paths: set[Path] = set()
        for _, _, relative_path, expected_sha256, raw_size in snapshot.assets:
            try:
                path = managed_path(root / relative_path, root)
                if path in seen_paths:
                    return "duplicate_asset_path"
                seen_paths.add(path)
                expected_size = int(raw_size)
                if expected_size < 1:
                    return "asset_content_mismatch"
                digest = sha256()
                total = 0
                with path.open("rb") as handle:
                    opened = os.fstat(handle.fileno())
                    if (
                        not stat.S_ISREG(opened.st_mode)
                        or opened.st_size != expected_size
                    ):
                        return "asset_content_mismatch"
                    remaining = expected_size + 1
                    while remaining > 0:
                        chunk = handle.read(min(1024 * 1024, remaining))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > expected_size:
                            return "asset_content_mismatch"
                        digest.update(chunk)
                        remaining = expected_size + 1 - total
                if total != expected_size or digest.hexdigest() != expected_sha256:
                    return "asset_content_mismatch"
            except (OSError, RuntimeError, ValueError):
                return "asset_path_invalid"
        return None

    def error(self, connection: sqlite3.Connection, profile_id: str) -> str | None:
        return self.check(profile_id, self.snapshot(connection, profile_id))
