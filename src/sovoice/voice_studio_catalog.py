from __future__ import annotations

from typing import Any

from .spoken_text import LANGUAGE_MODES


LANGUAGE_MODE_LABELS = {
    "auto": "自动检测",
    "zh": "普通话中文",
    "en": "英语",
    "mixed": "中英混排",
}
DEFAULT_LANGUAGE_MODE = "auto"
STYLE_PRESET_VERSION = "voice-style-presets-v1"
STYLES = {
    "neutral": ("中性", "Speak clearly with a neutral, natural delivery."),
    "storytelling": ("讲述", "Use a warm, engaging storytelling delivery."),
    "calm": ("平静", "Use a calm, composed delivery."),
    "energetic": ("活力", "Use a lively, energetic delivery."),
    "custom": ("自定义", None),
}
DEFAULT_STYLE = "neutral"
SPEEDS = {
    "slow": ("慢速 0.9×", 0.9),
    "normal": ("正常 1.0×", 1.0),
    "fast": ("快速 1.1×", 1.1),
}
DEFAULT_SPEED = "normal"


def voice_generation_catalog() -> dict[str, Any]:
    return {
        "language_modes": [
            {"id": key, "label": LANGUAGE_MODE_LABELS[key]}
            for key in LANGUAGE_MODES
        ],
        "styles": [
            {"id": key, "label": value[0], "custom": key == "custom"}
            for key, value in STYLES.items()
        ],
        "speeds": [
            {"id": key, "label": value[0], "multiplier": value[1]}
            for key, value in SPEEDS.items()
        ],
        "defaults": {
            "language_mode": DEFAULT_LANGUAGE_MODE,
            "style": DEFAULT_STYLE,
            "speed": DEFAULT_SPEED,
        },
    }
