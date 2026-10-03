from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .access_control import (
    AccessStore,
    ReaderAssociationConflictError,
    ReaderAssociationInput,
)
from .analysis_processing import AnalysisProviderSpec, AnalysisTemplate
from .download.urls import parse_remote_media, resolve_remote_media_url
from .media_workflow import MediaStore, normalize_media_metadata


@dataclass(frozen=True)
class ReaderAssociationSubmission:
    association: dict[str, Any]
    created: bool


class ReaderAssociationService:
    def __init__(
        self,
        access_store: AccessStore,
        media_store: MediaStore,
        template_loader: Callable[[], list[AnalysisTemplate]],
        provider_spec: AnalysisProviderSpec | None = None,
    ) -> None:
        self.access_store = access_store
        self.media_store = media_store
        self.template_loader = template_loader
        self.provider_spec = provider_spec

    def submit(
        self,
        identity_id: str,
        url: str,
        request: ReaderAssociationInput,
    ) -> ReaderAssociationSubmission:
        identity = parse_remote_media(resolve_remote_media_url(url))
        if identity is None:
            raise ValueError("only YouTube and Bilibili media URLs are supported")
        normalized_url = identity.canonical_url
        normalize_media_metadata(request.metadata)
        templates = (
            self.template_loader()
            if request.action == "summarize"
            and self.media_store.reader_summary_requires_templates(normalized_url)
            else None
        )

        try:
            existing = self.access_store.get_reader_association(
                identity_id,
                request.external_item_id,
            )
        except FileNotFoundError:
            existing = None
        if existing is not None and not self.media_store.media_matches_url(
            str(existing["media_id"]),
            normalized_url,
        ):
            raise ReaderAssociationConflictError(
                "external_item_id is already associated with another media URL"
            )

        effective_action = self.access_store.reserve_reader_association(
            identity_id,
            normalized_url,
            request,
        )
        if (
            effective_action == "summarize"
            and templates is None
            and self.media_store.reader_summary_requires_templates(normalized_url)
        ):
            templates = self.template_loader()
        media, _, _ = self.media_store.get_or_create_transcribe_target(
            normalized_url,
            metadata=request.metadata,
            discovery={
                "kind": "reader",
                "id": _reader_discovery_source_id(
                    identity_id,
                    request.external_item_id,
                ),
                "label": str(
                    request.metadata.get("title") or request.external_item_id
                ),
            },
        )
        if effective_action == "summarize":
            self.media_store.ensure_reader_summary(
                str(media["media_id"]),
                lambda: templates or [],
                provider_spec=self.provider_spec,
            )
        association, created = self.access_store.finalize_reader_association(
            identity_id,
            request.external_item_id,
            normalized_url,
            str(media["media_id"]),
        )
        return ReaderAssociationSubmission(association, created)

    def delete(self, identity_id: str, external_item_id: str) -> None:
        self.access_store.delete_reader_association(
            identity_id,
            external_item_id,
            _reader_discovery_source_id(identity_id, external_item_id),
        )


def _reader_discovery_source_id(identity_id: str, external_item_id: str) -> str:
    return f"{identity_id}:{external_item_id}"
