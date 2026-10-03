from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


def compact_message(message: str, limit: int = 900) -> str:
    text = " ".join(str(message or "").split())
    if len(text) <= limit:
        return text
    return f"{text[: limit - 1].rstrip()}..."


def classify_failure(step: str, message: str) -> dict[str, Any]:
    lower = str(message or "").lower()
    category = "unknown"
    hint = "查看完整错误后重试；如果重复失败，先运行后端 preflight 检查本地依赖。"
    recoverable = True

    if "missing" in lower and "parameters" in lower:
        category = "asr_model_incompatible"
        hint = (
            "ASR 模型权重与当前运行库不兼容。切换到默认 "
            "mlx_audio_4bit_bf16，或清理对应缓存后重新下载模型再重试。"
        )
    elif "asr quality failed" in lower:
        category = "asr_quality_failed"
        hint = "ASR 输出触发重复循环质量闸门。查看 asr_quality_report.json 定位具体音频 chunk 后重试。"
    elif "mlx" in lower and ("metal" in lower or "nsrangeexception" in lower):
        category = "asr_runtime_unavailable"
        hint = "MLX/Metal 运行时不可用。确认在 Apple Silicon Mac 的普通终端中启动服务，再运行 preflight。"
    elif "model" in lower and ("download" in lower or "fetch" in lower or "hugging face" in lower):
        category = "asr_model_download"
        hint = "模型下载或缓存不完整。保持网络可用后重试；如有 .incomplete 缓存，清理后重新下载。"
    elif "truncated" in lower or "max_new_tokens" in lower:
        category = "asr_truncated"
        hint = "转写可能被生成长度截断。保留 Silero VAD 分块，并提高 max_new_tokens 后重试。"
    elif "no subtitle" in lower or "no subtitle/json output" in lower:
        category = "asr_no_output"
        hint = "ASR 完成但没有产生可解析字幕。确认开启 SRT 输出，或切换到默认 mlx_audio_4bit_bf16 profile。"
    elif (
        "n challenge" in lower
        or "remote components" in lower
        or "challenge solving failed" in lower
    ):
        category = "download_challenge"
        hint = (
            "检测到 YouTube 反爬挑战。先安装 yt-dlp[default] / yt-dlp-ejs 并清空固定 "
            "extractor_args；如已明确接受远端解码，再配置 remote_components。"
        )
    elif "no module named" in lower and "yt_dlp_ejs" in lower:
        category = "download_dependency_missing"
        hint = (
            "检测到 remote-components 运行时依赖缺失。请安装 "
            "`yt-dlp[default]` 或 `yt-dlp-ejs` 后重试。"
        )
    elif (
        "requires a gvs po token" in lower
        or "no po token providers" in lower
        or "po token providers: none" in lower
    ):
        category = "download_po_token_required"
        hint = (
            "YouTube 要求 GVS PO Token。配置可用的 PO-token provider，"
            "或通过 YTDLP_PO_TOKEN / cookies_from_browser / YTDLP_COOKIES 提供访问材料后重试。"
        )
    elif (
        "error fetching po token" in lower
        or "could not get botguard challenge" in lower
        or "failed to start browser" in lower
        or "get_pot" in lower
    ):
        category = "download_po_token_provider_failed"
        hint = (
            "PO-token provider 已被调用但没有产出可用 token。检查 provider 服务、浏览器自动化、"
            "代理配置；必要时设置 proxy=\"\" 或改用 cookies。"
        )
    elif "drm protected" in lower:
        category = "download_drm_protected"
        hint = "当前 yt-dlp client 只返回 DRM/图片格式。切回默认 client，或改用 cookies/PO token 路径重试。"
        recoverable = False
    elif "requested format is not available" in lower or "only images are available" in lower:
        category = "download_unavailable"
        hint = "下载器未拿到可用音频格式。尝试清空 extractor_args（默认值），或检查 cookies/客户端参数后重试。"
    elif (
        "http error 403" in lower
        or "error 403" in lower
        or "403 forbidden" in lower
    ):
        category = "download_forbidden"
        hint = (
            "YouTube 返回 403，通常需要访问校验材料。配置 YTDLP_COOKIES、"
            "cookies_from_browser，或通过 YTDLP_PO_TOKEN 提供 PO Token 后重试；"
            "若本机代理影响 PO-token provider，可显式配置 proxy。"
        )
    elif "yt-dlp" in lower:
        category = "download_unavailable"
        hint = "下载器未拿到可用音频格式。更新 yt-dlp，必要时配置 cookies 或切换视频源后重试。"
    elif "ffmpeg" in lower or "ffprobe" in lower:
        category = "audio_tooling"
        hint = "ffmpeg/ffprobe 处理失败。确认已安装 ffmpeg，且源媒体文件能被本地解码。"

    if step == "transcribe" and category == "unknown":
        category = "asr_failed"
        hint = "本地 ASR 失败。建议先使用默认 mlx_audio_4bit_bf16 profile。"
    elif step == "download" and category == "unknown":
        category = "download_failed"
        hint = "媒体下载失败。建议更新 yt-dlp，并确认 URL 在浏览器中可访问。"

    return {
        "step": step,
        "category": category,
        "message": compact_message(message),
        "hint": hint,
        "recoverable": recoverable,
        "timestamp": now_iso(),
    }
