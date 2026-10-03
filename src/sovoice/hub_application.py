"""Hub application intents that do not depend on HTTP."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

from . import watchlater as watchlater_module
from .analysis_processing import (
    AnalysisProviderSpec,
    AnalysisTemplate,
    analysis_provider_for_selection,
    load_analysis_templates,
)
from .config import AppConfig
from .media_workflow import LeaseConflictError, MediaStore
from .prompt_presets import (
    DIRECT_SUMMARY_TEMPLATE_IDS,
    direct_summary_template,
    load_prompt_presets,
    validate_summary_automation,
)

_AUTO_SUMMARY_RECONCILE_LIMIT = 100
_UNSET = object()


@dataclass(frozen=True)
class MediaIntentResult:
    media: dict[str, Any]
    target: dict[str, Any]
    reused: bool


@dataclass(frozen=True)
class HubApplication:
    base_dir: Path
    config: AppConfig
    media_store: MediaStore
    watchlater_lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def submit_media(
        self,
        url: str,
        *,
        metadata: dict[str, Any] | None = None,
        discovery: dict[str, Any] | None = None,
    ) -> MediaIntentResult:
        media, target, reused = self.media_store.get_or_create_transcribe_target(
            url,
            metadata=metadata,
            discovery=discovery,
        )
        return MediaIntentResult(media, target, reused)

    def refresh_watchlater(
        self,
        *,
        platform: str = "all",
        limit: int | None = None,
    ) -> dict[str, Any]:
        if limit is not None and limit <= 0:
            raise ValueError("limit must be positive")

        def ingest(
            url: str,
            entry: dict[str, Any],
            source_platform: str,
        ) -> tuple[str, str, bool]:
            result = watchlater_module.ingest_media_entry(
                media_store=self.media_store,
                url=url,
                entry=entry,
                platform=source_platform,
                automatic_summary_enabled=False,
            )
            if not result[2]:
                self.request_new_automatic_retelling(result[0])
            return result

        with self.watchlater_lock:
            result = watchlater_module.refresh(
                workspace_dir=self.media_store.workspace_dir,
                config=self.config,
                platform=platform,
                limit=limit
                or int(self.config.watchlater.max_new_items_per_refresh or 20),
                ingest_media=ingest,
                backfill_thumbnail=self.media_store.backfill_thumbnail_url,
            )
            self.reconcile_auto_summaries()
            return result

    def request_classification(self, media_id: str) -> MediaIntentResult:
        media, target, reused = self.media_store.request_classification(
            media_id,
            load_analysis_templates(self.base_dir),
            provider_spec=_configured_analysis_selection(
                self.config, "classification"
            ),
            replace_pending=True,
        )
        return MediaIntentResult(media, target, reused)

    def request_summary(
        self,
        media_id: str,
        *,
        summary_kind: str = "retelling",
        provider: object = _UNSET,
        model: object = _UNSET,
        prompt_id: object = None,
        custom_prompt: object = None,
        prompt_name: object = None,
    ) -> MediaIntentResult:
        provider_spec = _configured_analysis_selection(self.config, "summary")
        if (provider is _UNSET) != (model is _UNSET):
            raise ValueError("summary provider and model must be selected together")
        if provider is not _UNSET:
            provider_spec = analysis_provider_for_selection(
                self.config.analysis,
                provider,
                model,
            )
        selected_prompt_id = str(prompt_id or "").strip()
        selected_custom_prompt = str(custom_prompt or "").strip()
        if selected_prompt_id and selected_custom_prompt:
            raise ValueError("choose a saved prompt or a custom prompt, not both")
        if (selected_prompt_id or selected_custom_prompt) and summary_kind != "legacy":
            raise ValueError("custom prompts require summary_kind=legacy")
        templates = (
            [direct_summary_template(self.base_dir, summary_kind)]
            if summary_kind in DIRECT_SUMMARY_TEMPLATE_IDS
            else load_analysis_templates(self.base_dir)
        )
        selected_template = None
        if selected_prompt_id:
            preset = next(
                (
                    item
                    for item in load_prompt_presets(self.base_dir)["promptPresets"]
                    if item["id"] == selected_prompt_id
                ),
                None,
            )
            if preset is None:
                raise ValueError("selected summary prompt does not exist")
            selected_template = next(
                (item for item in templates if item.name == selected_prompt_id),
                None,
            ) or _manual_analysis_template(
                str(preset["name"]), str(preset["content"])
            )
        elif selected_custom_prompt:
            selected_template = _manual_analysis_template(
                str(prompt_name or "一次性自定义提示词"),
                selected_custom_prompt,
            )
        classification_provider_spec = (
            None
            if summary_kind in DIRECT_SUMMARY_TEMPLATE_IDS
            else _configured_analysis_selection(
                self.config, "classification"
            )
        )
        media, target, reused = self.media_store.request_summary(
            media_id,
            templates,
            summary_kind=summary_kind,
            provider_spec=provider_spec,
            classification_provider_spec=classification_provider_spec,
            selected_template=selected_template,
            replace_pending=True,
        )
        return MediaIntentResult(media, target, reused)

    def request_automatic_summary(self, media_id: str) -> bool:
        intents = [
            intent for intent in self.media_store.list_auto_summary_intents(media_id)
            if intent["summary_kind"] in DIRECT_SUMMARY_TEMPLATE_IDS
        ]
        requested = False
        for intent in intents or [{"summary_kind": "retelling"}]:
            kind = str(intent["summary_kind"])
            if not self.media_store.automatic_retelling_needed(media_id, kind):
                continue
            try:
                summary_provider = (
                    self.media_store.automatic_summary_provider(media_id, kind)
                    or _configured_analysis_selection(self.config, "summary")
                )
                template = direct_summary_template(self.base_dir, kind)
                self.media_store.request_summary(
                    media_id,
                    [template],
                    summary_kind=kind,
                    provider_spec=summary_provider,
                    reuse_completed=True,
                )
                requested = True
            except (LeaseConflictError, OSError, ValueError):
                continue
        return requested

    def request_new_automatic_retelling(self, media_id: str) -> bool:
        automation = self.config.analysis.automation
        if not automation.retelling_enabled:
            return False
        validate_summary_automation(automation)
        summary_provider = _configured_analysis_selection(self.config, "summary")
        self.media_store.ensure_auto_summary_selection(media_id, summary_provider, automation.summary_kinds)
        return self.request_automatic_summary(media_id)

    def retry_pending_automatic_summaries(self) -> None:
        for media_id in self.media_store.pending_automatic_summary_media_ids():
            self.request_automatic_summary(media_id)

    def reconcile_auto_summaries(self) -> None:
        requests = self.media_store.actionable_auto_summary_media_ids(
            _AUTO_SUMMARY_RECONCILE_LIMIT,
            include_requests=True,
        )
        if not requests:
            return
        try:
            default_summary_provider = _configured_analysis_selection(self.config, "summary")
        except ValueError:
            default_summary_provider = None
        recorded_failures: set[tuple[str, str]] = set()
        for request in requests:
            media_id = request["media_id"]
            kind = request["summary_kind"]
            try:
                template = direct_summary_template(self.base_dir, kind)
            except (OSError, ValueError) as exc:
                message = f"自动总结分析模板配置不可用：{exc}"
                if (kind, message) not in recorded_failures:
                    self.media_store.record_auto_summary_configuration_failure(
                        self.media_store.actionable_auto_summary_media_ids(
                            _AUTO_SUMMARY_RECONCILE_LIMIT,
                            skip_configuration_failure_message=message,
                            summary_kind=kind,
                        ),
                        message,
                        summary_kind=kind,
                    )
                    recorded_failures.add((kind, message))
                continue
            provider = request["provider_spec"] or default_summary_provider
            if provider is None:
                continue
            try:
                self.media_store.request_summary(
                    media_id, [template], summary_kind=kind, provider_spec=provider,
                )
            except (FileNotFoundError, LeaseConflictError, ValueError):
                continue


def _configured_analysis_selection(
    config: AppConfig,
    kind: str,
) -> AnalysisProviderSpec:
    selection = getattr(config.analysis, kind)
    return analysis_provider_for_selection(
        config.analysis,
        selection.provider,
        selection.model,
    )


def _manual_analysis_template(name: str, content: str) -> AnalysisTemplate:
    prompt = str(content or "").strip()
    if not prompt:
        raise ValueError("summary prompt must not be empty")
    digest = sha256(prompt.encode("utf-8")).hexdigest()
    return AnalysisTemplate(
        template_id=f"manual-{digest[:12]}",
        content_type="manual_prompt",
        version=f"v1-{digest[:16]}",
        name=str(name or "一次性提示词").strip() or "一次性提示词",
        content=prompt,
    )
