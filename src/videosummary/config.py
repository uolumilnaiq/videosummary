import os
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from videosummary.errors import SummarizeError
from videosummary.keystore import Keystore

_KEY_NAME = "DEEPSEEK_API_KEY"
_KEYSTORE_DIR = Path.home() / ".ghdigest"
DEFAULT_LLM_URL = "https://api.deepseek.com/chat/completions"
DEFAULT_LLM_MODEL = "deepseek-chat"


@dataclass(frozen=True)
class ChatSettings:
    url: str = DEFAULT_LLM_URL
    model: str = DEFAULT_LLM_MODEL
    context_tokens: int = 1_000_000
    output_tokens: int = 32_768


def get_chat_settings() -> ChatSettings:
    url = os.getenv("VIDEOSUMMARY_LLM_URL", DEFAULT_LLM_URL).strip().rstrip("/")
    model = os.getenv("VIDEOSUMMARY_LLM_MODEL", DEFAULT_LLM_MODEL).strip()
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ValueError
        if parts.query or parts.fragment or not model:
            raise ValueError
        context = int(os.getenv("VIDEOSUMMARY_LLM_CONTEXT_TOKENS", str(ChatSettings.context_tokens)))
        output = int(os.getenv("VIDEOSUMMARY_LLM_OUTPUT_TOKENS", str(ChatSettings.output_tokens)))
        if output < 256 or context - output < 1024:
            raise ValueError
    except ValueError as exc:
        raise SummarizeError("LLM 配置无效，请检查 URL、模型和上下文/输出预算。") from exc
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    return ChatSettings(url, model, context, output)


def ai_cache_model(asr_model: str, settings: ChatSettings) -> str:
    if settings == ChatSettings():
        return asr_model
    variant = sha256(repr(settings).encode()).hexdigest()[:16]
    return f"{asr_model}:chat:{variant}"


def get_api_key() -> str:
    url = get_chat_settings().url
    value = os.getenv("VIDEOSUMMARY_LLM_API_KEY")
    if not value and urlsplit(url).hostname == "api.openai.com":
        value = os.getenv("OPENAI_API_KEY")
    if value:
        return value
    if url == DEFAULT_LLM_URL:
        value = Keystore(_KEYSTORE_DIR).load(_KEY_NAME) or os.environ.get(_KEY_NAME)
    if not value:
        raise SummarizeError(
            f"请设置 VIDEOSUMMARY_LLM_API_KEY。默认服务也支持 {_KEY_NAME}。"
        )
    return value
