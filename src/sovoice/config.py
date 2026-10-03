from __future__ import annotations

from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any
import tomllib


QWEN_ASR_8BIT_MODEL = "mlx-community/Qwen3-ASR-1.7B-8bit"
QWEN_ASR_4BIT_MODEL = "mlx-community/Qwen3-ASR-1.7B-4bit"
QWEN_FORCED_ALIGNER_BF16 = "mlx-community/Qwen3-ForcedAligner-0.6B-bf16"

BUILTIN_PROFILE_OVERRIDES: dict[str, dict[str, Any]] = {
    "mlx_audio_8bit_bf16": {
        "asr": {
            "backend": "mlx_audio",
            "mlx_audio": {
                "model": QWEN_ASR_8BIT_MODEL,
                "forced_aligner": QWEN_FORCED_ALIGNER_BF16,
                "language": "auto",
                "output_format": "srt",
                "max_tokens": 8192,
            },
        }
    },
    "mlx_audio_4bit_bf16": {
        "asr": {
            "backend": "mlx_audio",
            "mlx_audio": {
                "model": QWEN_ASR_4BIT_MODEL,
                "forced_aligner": QWEN_FORCED_ALIGNER_BF16,
                "language": "auto",
                "output_format": "srt",
                "max_tokens": 8192,
            },
        }
    },
}
@dataclass
class MLXAudioASRConfig:
    model: str = QWEN_ASR_4BIT_MODEL
    forced_aligner: str | None = QWEN_FORCED_ALIGNER_BF16
    language: str = "auto"
    output_format: str = "srt"
    max_tokens: int = 8192


@dataclass
class ASRStrategyConfig:
    mode: str = "silero_vad"
    max_chunk_sec: float = 60.0
    parallel_chunks: int = 1
    silero_threshold: float = 0.5
    silero_min_speech_duration_ms: int = 250
    silero_min_silence_duration_ms: int = 500
    silero_speech_pad_ms: int = 30
    silero_max_gap_sec: float = 3.0


@dataclass
class ASRQualityConfig:
    enabled: bool = True
    strict: bool = True
    retry_attempts: int = 1
    max_same_char_run: int = 24
    max_repeated_unit_repeats: int = 12
    max_chars_per_sec: float = 12.0
    save_debug_artifacts: bool = True


@dataclass
class ASRConfig:
    backend: str = "mlx_audio"
    mlx_audio: MLXAudioASRConfig = field(default_factory=MLXAudioASRConfig)
    strategy: ASRStrategyConfig = field(default_factory=ASRStrategyConfig)
    quality: ASRQualityConfig = field(default_factory=ASRQualityConfig)


@dataclass
class YtDlpDownloadConfig:
    format: str = "worstaudio[language_preference>0]/worstaudio/bestaudio"
    retries: int = 3
    extractor_retries: int = 3
    proxy: str | None = None
    extractor_args: str = ""
    remote_components: str = ""
    cookies_env: str = "YTDLP_COOKIES"
    cookies_from_browser: str = ""
    impersonate: str = ""
    po_token_env: str = "YTDLP_PO_TOKEN"


@dataclass
class DownloadProvidersConfig:
    ytdlp: YtDlpDownloadConfig = field(default_factory=YtDlpDownloadConfig)


@dataclass
class DownloadConfig:
    provider: str = "auto"
    providers: DownloadProvidersConfig = field(default_factory=DownloadProvidersConfig)


@dataclass
class SegmentationConfig:
    enabled: bool = True
    length_limits_enabled: bool = False
    min_chars: int = 12
    max_chars: int = 160
    padding_enabled: bool = True
    pad_start_sec: float = 0.2
    pad_end_sec: float = 0.2


@dataclass
class GatewayConfig:
    api_token_env: str = "SOVOICE_API_TOKEN"
    public_origin: str = ""
    trusted_proxies: list[str] = field(
        default_factory=lambda: ["127.0.0.1/32", "::1/128"]
    )
    realtime_proxy_buffering_disabled: bool = False


@dataclass
class WorkerConfig:
    mode: str = "all_in_one"
    worker_id: str = "local-worker"


@dataclass
class SecretsConfig:
    backend: str = "file"
    file: str = "~/.config/sovoice/secrets.toml"


@dataclass
class OfflineTTSConfig:
    gate_report: str = ""


@dataclass
class RealtimeTTSConfig:
    gate_report: str = ""


@dataclass
class AnalysisAutomationConfig:
    retelling_enabled: bool = False
    summary_kinds: list[str] = field(default_factory=lambda: ["retelling"])


@dataclass
class AnalysisSelectionConfig:
    platform: str = "local_api"
    provider: str = ""
    model: str = ""


@dataclass
class AnalysisConfig:
    automation: AnalysisAutomationConfig = field(
        default_factory=AnalysisAutomationConfig
    )
    classification: AnalysisSelectionConfig = field(
        default_factory=AnalysisSelectionConfig
    )
    summary: AnalysisSelectionConfig = field(default_factory=AnalysisSelectionConfig)
    providers: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class WatchLaterFiltersConfig:
    since: str = ""


@dataclass
class WatchLaterYouTubeConfig:
    enabled: bool = False
    playlist_url: str = "https://www.youtube.com/playlist?list=WL"
    filters: WatchLaterFiltersConfig = field(default_factory=WatchLaterFiltersConfig)


@dataclass
class WatchLaterBilibiliConfig:
    enabled: bool = False
    feed_url: str = ""
    filters: WatchLaterFiltersConfig = field(default_factory=WatchLaterFiltersConfig)


@dataclass
class WatchLaterConfig:
    enabled: bool = False
    ttl_minutes: int = 15
    max_new_items_per_refresh: int = 20
    youtube: WatchLaterYouTubeConfig = field(default_factory=WatchLaterYouTubeConfig)
    bilibili: WatchLaterBilibiliConfig = field(default_factory=WatchLaterBilibiliConfig)


@dataclass
class SubscriptionsConfig:
    rsshub_base_url: str = "http://127.0.0.1:1200"
    max_queued_items_per_subscription: int = 20


@dataclass
class DictionaryConfig:
    terms: dict[str, str] = field(default_factory=dict)


@dataclass
class DiarizationConfig:
    enabled: bool = True
    backend: str = "sherpa_onnx"
    model: str = ""


@dataclass
class AppConfig:
    workspace_dir: str = "jobs"
    download: DownloadConfig = field(default_factory=DownloadConfig)
    asr: ASRConfig = field(default_factory=ASRConfig)
    segmentation: SegmentationConfig = field(default_factory=SegmentationConfig)
    gateway: GatewayConfig = field(default_factory=GatewayConfig)
    worker: WorkerConfig = field(default_factory=WorkerConfig)
    secrets: SecretsConfig = field(default_factory=SecretsConfig)
    offline_tts: OfflineTTSConfig = field(default_factory=OfflineTTSConfig)
    realtime_tts: RealtimeTTSConfig = field(default_factory=RealtimeTTSConfig)
    analysis: AnalysisConfig = field(default_factory=AnalysisConfig)
    watchlater: WatchLaterConfig = field(default_factory=WatchLaterConfig)
    subscriptions: SubscriptionsConfig = field(default_factory=SubscriptionsConfig)
    dictionary: DictionaryConfig = field(default_factory=DictionaryConfig)
    diarization: DiarizationConfig = field(default_factory=DiarizationConfig)


DEFAULT_CONFIG_FILE = "config.toml"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _profile_overrides(raw: dict[str, Any], profile: str) -> dict[str, Any]:
    profiles = raw.get("profiles", {})
    if isinstance(profiles, dict) and isinstance(profiles.get(profile), dict):
        return profiles[profile]
    return BUILTIN_PROFILE_OVERRIDES.get(profile, {})


def _coerce_config_value(value: Any, current: Any) -> Any:
    if current is None:
        return None if value is None else str(value)
    if isinstance(current, bool):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in {"true", "1", "yes", "on"}:
                return True
            if lowered in {"false", "0", "no", "off"}:
                return False
        return bool(value)
    if isinstance(current, int) and not isinstance(current, bool):
        return int(value)
    if isinstance(current, float):
        return float(value)
    if isinstance(current, str):
        return str(value)
    return value


def _apply_config_values(target: Any, raw: dict[str, Any]) -> Any:
    if not isinstance(raw, dict):
        return target
    for item in fields(target):
        if item.name not in raw:
            continue
        current = getattr(target, item.name)
        value = raw[item.name]
        if is_dataclass(current):
            _apply_config_values(current, value)
        else:
            setattr(target, item.name, _coerce_config_value(value, current))
    return target


def load_config(base_dir: Path, profile: str = "default") -> AppConfig:
    cfg_path = base_dir / DEFAULT_CONFIG_FILE
    raw: dict[str, Any] = {}

    if cfg_path.exists():
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)

    if profile != "default":
        raw = _deep_merge(raw, _profile_overrides(raw, profile))

    analysis = raw.get("analysis")
    automation = analysis.get("automation") if isinstance(analysis, dict) else None
    if (
        isinstance(automation, dict)
        and "retelling_enabled" not in automation
        and "summary_enabled" in automation
    ):
        automation["retelling_enabled"] = automation["summary_enabled"]

    return _apply_config_values(AppConfig(), raw)
