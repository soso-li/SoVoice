from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import ip_address
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
from urllib.error import HTTPError
from urllib.parse import urlparse, urlunsplit
from urllib.request import Request, urlopen

from .secret_store import validate_secret_reference
from .subtitle_timeline import parse_srt_timeline
from .config import AnalysisConfig
from .strict_http_url import parse_strict_http_url, validate_strict_http_url


_NUMBERED_TEMPLATE_RE = re.compile(r"^(0[1-9]|1[01]).*\.md$")
_ANALYSIS_MODEL_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._:/-]*(?:\([A-Za-z0-9]+\))?"
)
_ANALYSIS_PROVIDER_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SUMMARY_TITLE = "中文总结"
_ROUTING_PROMPT = """你是 SoVoice 的内容类型分类器。

请根据媒体标题和字幕内容，从候选类型中选择最匹配的一项。
只返回两位模板 ID，例如 02。
不要解释，不要输出 Markdown。没有合适类型时返回 INVALID。

候选类型：

01｜资讯快筛型
核心问题：这条视频讲了什么？重要吗？我有没有必要继续看或继续跟踪？

02｜观点审查型
核心问题：作者到底在主张什么？证据够不够？推理有没有跳跃？哪些是事实，哪些只是观点？

03｜章节导航型
核心问题：视频哪里讲了什么？我应该跳到哪里看？哪些部分最值得看？

04｜学习笔记型
核心问题：这条视频能学到什么？知识结构是什么？哪些概念、例子和易错点需要记住？

05｜实操 SOP 型
核心问题：我能不能照着视频复现？需要准备什么？步骤、参数、检查标准是什么？

06｜访谈播客提炼型
核心问题：谁说了什么？主要问题是什么？共识、分歧和有价值的观点在哪里？

07｜会议纪要型
核心问题：会议讨论了什么？做了什么决定？谁接下来要做什么？什么时候完成？

08｜调研素材初筛型
核心问题：这份素材有没有研究价值？应该归到哪类？以后能不能引用？

10｜创作拆解型
核心问题：它为什么吸引人？标题、开头、结构、节奏、情绪和转化机制是怎么设计的？"""
# The raw worker result has a separate 8 MiB transport cap.
MAX_NORMALIZED_ANALYSIS_BYTES = 2 * 1024 * 1024
MAX_PROVIDER_RESPONSE_BYTES = 8 * 1024 * 1024
provider_urlopen = urlopen
_CONTENT_TYPES = {
    "01": "news_screening",
    "02": "viewpoint_review",
    "03": "chapter_navigation",
    "04": "study_notes",
    "05": "procedural_sop",
    "06": "interview_digest",
    "07": "meeting_minutes",
    "08": "research_screening",
    "09": "multi_media_synthesis",
    "10": "content_deconstruction",
    "11": "derivative_rewrite",
}


@dataclass(frozen=True)
class AnalysisTemplate:
    template_id: str
    content_type: str
    version: str
    name: str
    content: str


def load_analysis_templates(
    base_dir: Path,
    *,
    multi_media: bool = False,
    unattended: bool = True,
) -> list[AnalysisTemplate]:
    templates_root = base_dir / "templates"
    templates_dir = templates_root / "archive" / "categories"
    if not templates_dir.is_dir():
        templates_dir = templates_root
    found: dict[str, Path] = {}
    for path in sorted(templates_dir.glob("*.md")):
        match = _NUMBERED_TEMPLATE_RE.match(path.name)
        if match is None:
            continue
        template_id = match.group(1)
        if template_id in found:
            raise ValueError(f"duplicate analysis template id: {template_id}")
        found[template_id] = path
    missing = sorted(set(_CONTENT_TYPES) - set(found))
    if missing:
        raise FileNotFoundError(
            "numbered analysis templates are incomplete: " + ", ".join(missing)
        )
    templates: list[AnalysisTemplate] = []
    for template_id, content_type in _CONTENT_TYPES.items():
        if template_id == "09" and not multi_media:
            continue
        if template_id == "11" and unattended:
            continue
        path = found[template_id]
        content = path.read_text(encoding="utf-8").strip()
        if not content:
            raise ValueError(f"analysis template is empty: {template_id}")
        digest = sha256(content.encode("utf-8")).hexdigest()
        templates.append(
            AnalysisTemplate(
                template_id=template_id,
                content_type=content_type,
                version=f"v1-{digest[:16]}",
                name=path.stem,
                content=content,
            )
        )
    return templates


def parse_srt_segments(srt: str) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    blocks = re.split(r"\n\s*\n", str(srt or "").replace("\r\n", "\n").strip())
    for expected_index, block in enumerate(blocks, start=1):
        lines = block.splitlines()
        if len(lines) < 3 or lines[0].lstrip("\ufeff").strip() != str(expected_index):
            raise ValueError("SRT timeline is not sequential")
        interval = parse_srt_timeline(lines[1])
        if interval is None:
            raise ValueError("SRT timeline contains an invalid interval")
        start_ms, end_ms = interval
        if end_ms <= start_ms:
            raise ValueError("SRT timeline contains an empty interval")
        text = " ".join(" ".join(lines[2:]).split())
        if not text:
            raise ValueError("SRT timeline contains an empty segment")
        segments.append(
            {
                "segment_id": f"segment-{expected_index}",
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
            }
        )
    if not segments:
        raise ValueError("SRT timeline is empty")
    return segments


def build_routing_prompt(
    *,
    title: str,
    main_transcript: str,
    timeline: list[dict[str, Any]],
    templates: list[AnalysisTemplate],
) -> str:
    return (
        f"{_ROUTING_PROMPT}\n\n"
        "待分类媒体：\n\n"
        f"# 标题\n\n{str(title or '').strip()}\n\n"
        f"# 正文\n\n{str(main_transcript or '').strip()}"
    )


def build_generation_prompt(
    *,
    timeline: list[dict[str, Any]],
    template: AnalysisTemplate,
) -> str:
    lines: list[str] = []
    for item in timeline:
        total_seconds = int(item["start_ms"]) // 1000
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        timestamp = (
            f"{hours:02d}:{minutes:02d}:{seconds:02d}"
            if hours
            else f"{minutes:02d}:{seconds:02d}"
        )
        lines.append(f"【{timestamp}】{str(item['text']).strip()}")
    return f"{template.content}\n\n" + "\n".join(lines)


def parse_route_output(value: str, allowed_ids: set[str]) -> str:
    selected = str(value or "").strip()
    if not re.fullmatch(r"(?:0[1-9]|1[01])", selected):
        raise ValueError("analysis routing did not return exactly one template id")
    if selected not in allowed_ids:
        raise ValueError(f"analysis routing selected a disallowed template: {selected}")
    return selected


def parse_generation_output(value: str) -> dict[str, Any]:
    return {"markdown": str(value or "")}


def validate_generation_result(
    payload: dict[str, Any],
) -> dict[str, Any]:
    if "markdown" in payload:
        return _validate_summary_markdown(payload.get("markdown"))
    raise ValueError("analysis result must contain Markdown")


def _validate_summary_markdown(
    value: object,
) -> dict[str, Any]:
    if not isinstance(value, str):
        raise ValueError("analysis Markdown result must be a string")
    markdown = value
    if not markdown.strip():
        raise ValueError("analysis Markdown result must not be empty")
    if len(markdown.encode("utf-8")) > MAX_NORMALIZED_ANALYSIS_BYTES:
        raise ValueError("analysis Markdown result exceeds size limit")
    return {
        "validator_version": "summary-markdown-v2",
        "language": "zh-CN",
        "title": _SUMMARY_TITLE,
        "summary": markdown,
    }


def validate_analysis_provider_id(value: object) -> str:
    provider = str(value or "").strip().lower()
    if not _ANALYSIS_PROVIDER_RE.fullmatch(provider):
        raise ValueError(
            "analysis provider must start with a letter and contain only "
            "lowercase letters, digits, '.', '_' or '-'"
        )
    return provider


def validate_analysis_provider_config_fingerprint(value: object) -> str:
    fingerprint = str(value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
        raise ValueError("analysis provider config fingerprint is invalid")
    return fingerprint


def validate_analysis_model_id(value: object) -> str:
    model = str(value or "").strip()
    if (
        len(model) > 200
        or not _ANALYSIS_MODEL_RE.fullmatch(model)
        or model.split("(", 1)[0].lower() in {"auto", "default", "unknown"}
    ):
        raise ValueError("a concrete analysis model ID is required")
    return model


@dataclass(frozen=True)
class AnalysisProviderSpec:
    provider: str
    kind: str
    endpoint: str
    api_key_secret_ref: str
    api_key_env: str
    model: str | None
    text_egress: bool
    media_egress: bool = False

    @property
    def config_fingerprint(self) -> str:
        payload = json.dumps(
            {
                "kind": self.kind,
                "endpoint": self.endpoint,
                "model": self.model,
                "text_egress": self.text_egress,
                "media_egress": self.media_egress,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return sha256(payload.encode("utf-8")).hexdigest()

    @property
    def capability(self) -> str:
        return analysis_worker_capability(
            self.provider,
            self.config_fingerprint,
        )

    def execute(
        self,
        prompt: str,
        *,
        effort: str,
        secret_resolver: Callable[[str], str | None] | None = None,
    ) -> str:
        if self.kind != "openai_compatible":
            raise ValueError(f"unsupported analysis provider kind: {self.kind}")
        api_key = self.resolve_api_key(secret_resolver)
        return run_openai_compatible(
            prompt,
            model=validate_analysis_model_id(self.model),
            endpoint=self.endpoint,
            api_key=api_key,
        )

    def resolve_api_key(
        self,
        secret_resolver: Callable[[str], str | None] | None = None,
        *,
        environment: Mapping[str, str] | None = None,
    ) -> str:
        environment = os.environ if environment is None else environment
        api_key = ""
        if self.api_key_env:
            api_key = str(environment.get(self.api_key_env) or "").strip()
        if not api_key and self.api_key_secret_ref:
            if secret_resolver is None:
                raise RuntimeError("analysis provider SecretStore is unavailable")
            api_key = str(secret_resolver(self.api_key_secret_ref) or "").strip()
        if (self.api_key_env or self.api_key_secret_ref) and not api_key:
            raise RuntimeError(
                "analysis provider credential is missing"
                + (f": {self.api_key_env}" if self.api_key_env else " from SecretStore")
            )
        return api_key


@dataclass(frozen=True)
class AnalysisProviderConfig:
    provider: str
    kind: str
    endpoint: str
    api_key_secret_ref: str
    api_key_env: str
    models: tuple[str, ...]
    text_egress: bool
    media_egress: bool = False

    def model(self, value: object) -> AnalysisProviderSpec:
        model = validate_analysis_model_id(value)
        if model not in self.models:
            raise ValueError("selected analysis provider and model are not configured")
        return AnalysisProviderSpec(
            provider=self.provider,
            kind=self.kind,
            endpoint=self.endpoint,
            api_key_secret_ref=self.api_key_secret_ref,
            api_key_env=self.api_key_env,
            model=model,
            text_egress=self.text_egress,
            media_egress=self.media_egress,
        )


def analysis_worker_capability(
    provider: object,
    provider_config_fingerprint: object,
) -> str:
    provider_id = validate_analysis_provider_id(provider)
    fingerprint = validate_analysis_provider_config_fingerprint(
        provider_config_fingerprint
    )
    return f"analysis.{provider_id}.{fingerprint}"


def parse_analysis_worker_capability(value: object) -> tuple[str, str]:
    capability = str(value or "").strip()
    try:
        if not capability.startswith("analysis."):
            raise ValueError
        provider_value, separator, fingerprint_value = capability.removeprefix(
            "analysis."
        ).rpartition(".")
        if not separator:
            raise ValueError
        provider = validate_analysis_provider_id(provider_value)
        fingerprint = validate_analysis_provider_config_fingerprint(
            fingerprint_value
        )
        if analysis_worker_capability(provider, fingerprint) != capability:
            raise ValueError
    except ValueError as exc:
        raise ValueError("analysis capability is invalid") from exc
    return provider, fingerprint


def analysis_provider_for_selection(
    analysis: AnalysisConfig,
    provider: object,
    model: object,
) -> AnalysisProviderSpec:
    provider_id = validate_analysis_provider_id(provider)
    configured = configured_analysis_providers(analysis).get(provider_id)
    if configured is None:
        raise ValueError("selected analysis provider and model are not configured")
    return configured.model(model)


def configured_analysis_providers(
    analysis: AnalysisConfig,
) -> dict[str, AnalysisProviderConfig]:
    raw_providers = analysis.providers
    if not isinstance(raw_providers, dict):
        raise ValueError("analysis.providers must be an object")
    providers: dict[str, AnalysisProviderConfig] = {}
    for raw_provider, raw_config in sorted(raw_providers.items()):
        provider = validate_analysis_provider_id(raw_provider)
        if provider in providers:
            raise ValueError("analysis provider IDs must be unique")
        if not isinstance(raw_config, dict):
            raise ValueError(f"analysis.providers.{provider} must be an object")
        kind = str(raw_config.get("kind") or "").strip().lower()
        if kind != "openai_compatible":
            raise ValueError(
                f"analysis.providers.{provider}.kind must be openai_compatible"
            )
        endpoint = _canonical_provider_endpoint(
            raw_config.get("endpoint"),
            f"analysis.providers.{provider}.endpoint",
        )
        raw_models = raw_config.get("models")
        if not isinstance(raw_models, list) or not raw_models:
            raise ValueError(
                f"analysis.providers.{provider}.models must be a non-empty list"
            )
        models = [validate_analysis_model_id(item) for item in raw_models]
        if len(models) != len(set(models)):
            raise ValueError(
                f"analysis.providers.{provider}.models must contain unique values"
            )
        api_key_env = str(raw_config.get("api_key_env") or "").strip()
        if api_key_env and not _ENV_NAME_RE.fullmatch(api_key_env):
            raise ValueError(
                f"analysis.providers.{provider}.api_key_env is invalid"
            )
        try:
            api_key_secret_ref = validate_secret_reference(
                raw_config.get("api_key_secret_ref")
            )
        except ValueError as exc:
            raise ValueError(
                f"analysis.providers.{provider}.api_key_secret_ref is invalid"
            ) from exc
        text_egress = raw_config.get("text_egress")
        if not isinstance(text_egress, bool):
            raise ValueError(
                f"analysis.providers.{provider}.text_egress must be a boolean"
            )
        if not text_egress:
            hostname = str(urlparse(endpoint).hostname or "").lower()
            try:
                is_loopback = ip_address(hostname).is_loopback
            except ValueError:
                is_loopback = hostname == "localhost"
            if not is_loopback:
                raise ValueError(
                    f"analysis.providers.{provider} with text_egress=false "
                    "must use a loopback endpoint"
                )
        providers[provider] = AnalysisProviderConfig(
            provider=provider,
            kind=kind,
            endpoint=endpoint,
            api_key_secret_ref=api_key_secret_ref,
            api_key_env=api_key_env,
            models=tuple(models),
            text_egress=text_egress,
        )
    return providers


def validate_analysis_provider_credentials(
    analysis: AnalysisConfig,
    secret_resolver: Callable[[str], str | None],
    *,
    environment: Mapping[str, str] | None = None,
) -> None:
    for provider in configured_analysis_providers(analysis).values():
        if provider.api_key_env or provider.api_key_secret_ref:
            provider.model(provider.models[0]).resolve_api_key(
                secret_resolver,
                environment=environment,
            )


def _canonical_provider_endpoint(value: object, name: str) -> str:
    strict = parse_strict_http_url(value, name)
    parsed = strict.parsed
    port = strict.port
    default_port = 80 if parsed.scheme == "http" else 443
    authority = strict.identity_host
    if port is not None and port != default_port:
        authority = f"{authority}:{port}"
    return urlunsplit(
        (
            parsed.scheme.lower(),
            authority,
            parsed.path or "/",
            parsed.query,
            "",
        )
    )


def run_openai_compatible(
    prompt: str,
    *,
    model: str,
    endpoint: str,
    api_key: str = "",
) -> str:
    model = validate_analysis_model_id(model)
    endpoint = validate_strict_http_url(endpoint, "analysis provider endpoint")
    prompt = str(prompt or "")
    if not prompt.strip():
        raise ValueError("analysis provider prompt is empty")
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = Request(endpoint, data=body, headers=headers, method="POST")
    for attempt in range(2):
        try:
            with provider_urlopen(request, timeout=300) as response:
                raw = response.read(MAX_PROVIDER_RESPONSE_BYTES + 1)
            break
        except HTTPError as exc:
            if attempt or exc.code not in {429, 503}:
                raise
            delay = str((exc.headers or {}).get("Retry-After", "2")).strip()
            # Longer or date-based cooldowns need a later explicit retry.
            if not delay.isascii() or not delay.isdecimal() or len(delay) > 2 or int(delay) > 30:
                raise
            exc.close()
            logging.getLogger(__name__).warning(
                "analysis provider HTTP %s; retrying once after %s seconds", exc.code, delay
            )
            time.sleep(int(delay))
    if len(raw) > MAX_PROVIDER_RESPONSE_BYTES:
        raise RuntimeError("analysis provider response exceeds size limit")
    try:
        payload = json.loads(raw.decode("utf-8"))
        content = payload["choices"][0]["message"]["content"]
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("analysis provider returned an invalid response") from exc
    output = str(content or "")
    if not output.strip():
        raise RuntimeError("analysis provider returned an empty response")
    return output
