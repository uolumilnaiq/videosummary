import os
import pytest
from unittest.mock import patch
from videosummary.config import get_api_key
from videosummary.errors import SummarizeError
from videosummary.keystore import Keystore


@pytest.fixture(autouse=True)
def isolated_keystore(tmp_path, monkeypatch):
    monkeypatch.setattr("videosummary.config._KEYSTORE_DIR", tmp_path)

def test_get_api_key_from_env():
    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-test-123"}):
        assert get_api_key() == "sk-test-123"

def test_get_api_key_raises_when_missing():
    with patch.dict(os.environ, {}, clear=True):
        with pytest.raises(SummarizeError, match="DEEPSEEK_API_KEY"):
            get_api_key()

def test_get_api_key_prefers_keystore_over_env(tmp_path, monkeypatch):
    Keystore(tmp_path).store("DEEPSEEK_API_KEY", "sk-from-keystore")
    with patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-from-env"}):
        assert get_api_key() == "sk-from-keystore"


def test_custom_chat_config_and_scoped_key(monkeypatch):
    from videosummary.config import get_chat_settings

    monkeypatch.setenv("VIDEOSUMMARY_LLM_URL", "http://127.0.0.1:9000/v1/")
    monkeypatch.setenv("VIDEOSUMMARY_LLM_MODEL", "custom-model")
    monkeypatch.setenv("VIDEOSUMMARY_LLM_CONTEXT_TOKENS", "16384")
    monkeypatch.setenv("VIDEOSUMMARY_LLM_OUTPUT_TOKENS", "2048")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "old-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    monkeypatch.delenv("VIDEOSUMMARY_LLM_API_KEY", raising=False)
    settings = get_chat_settings()
    assert (settings.url, settings.model, settings.context_tokens, settings.output_tokens) == (
        "http://127.0.0.1:9000/v1/chat/completions", "custom-model", 16384, 2048,
    )
    with pytest.raises(SummarizeError, match="VIDEOSUMMARY_LLM_API_KEY"):
        get_api_key()
    monkeypatch.setenv("VIDEOSUMMARY_LLM_API_KEY", "custom-key")
    assert get_api_key() == "custom-key"
