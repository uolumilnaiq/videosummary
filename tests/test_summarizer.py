import pytest
from unittest.mock import AsyncMock, patch
from videosummary.summarizer import ChatSummarizer, ContextLimitError, OutputLimitError
from videosummary.errors import SummarizeError
from videosummary.config import ChatSettings, get_chat_settings

SHORT_TRANSCRIPT = "[00:00] 这是一段很短的文字稿。\n[00:15] 内容简短，不需要分块。"

LONG_TRANSCRIPT = "\n".join(
    f"[{i:02d}:00] " + "这是一段较长的内容，用于测试分块逻辑。" * 20
    for i in range(200)
)

@pytest.fixture
def summarizer():
    return ChatSummarizer(api_key="sk-test")

@pytest.mark.asyncio
async def test_summarize_short_calls_api_once(summarizer):
    with patch.object(summarizer, "_call_api", new_callable=AsyncMock) as mock_call:
        mock_call.return_value = "## 核心摘要\n测试摘要\n## 关键要点\n- 要点\n## 一句话结论\n结论"
        result = await summarizer.summarize(SHORT_TRANSCRIPT)
        assert mock_call.call_count == 1
        assert "核心摘要" in result

@pytest.mark.asyncio
async def test_summarize_long_calls_api_multiple_times(summarizer):
    summarizer.input_budget = 1200
    with patch.object(summarizer, "_call_api", new_callable=AsyncMock) as mock_call:
        mock_call.return_value = "- 要点 [01:00]"
        await summarizer.summarize(LONG_TRANSCRIPT)
        assert mock_call.call_count > 1

@pytest.mark.asyncio
async def test_summarize_raises_on_api_error(summarizer):
    with patch.object(summarizer, "_call_api", new_callable=AsyncMock) as mock_call:
        mock_call.side_effect = SummarizeError("429 rate limit")
        with pytest.raises(SummarizeError):
            await summarizer.summarize(SHORT_TRANSCRIPT)

@pytest.mark.asyncio
async def test_timestamps_validated(summarizer):
    transcript = "[00:00] 大家好。\n[01:00] 欢迎。"
    fake_response = "## 核心摘要\n摘要\n## 关键要点\n- 要点 [99:99]\n## 一句话结论\n结论"
    with patch.object(summarizer, "_call_api", new_callable=AsyncMock) as mock_call:
        mock_call.return_value = fake_response
        result = await summarizer.summarize(transcript)
        assert "[99:99]" not in result

@pytest.mark.asyncio
async def test_recursive_reduce_triggered(summarizer):
    notes = ["notes " * 28, "topics " * 28, "decisions " * 28]
    with patch.object(summarizer, "_call_api", new_callable=AsyncMock, return_value="结果") as call:
        assert await summarizer.combine_notes(notes, "合并：{notes}", "总结：{notes}", 65) == "结果"
    assert call.await_count == 3
    assert call.await_args.args[0].startswith("总结")


def test_default_chat_budget_reserves_output_tokens(monkeypatch):
    monkeypatch.delenv("VIDEOSUMMARY_LLM_CONTEXT_TOKENS", raising=False)
    monkeypatch.delenv("VIDEOSUMMARY_LLM_OUTPUT_TOKENS", raising=False)
    settings = get_chat_settings()
    assert settings.context_tokens == 1_000_000
    assert settings.output_tokens == 32_768
    assert ChatSummarizer("test", settings).input_budget == 967_168


@pytest.mark.asyncio
async def test_chat_rejects_request_over_total_budget(monkeypatch):
    chat = ChatSummarizer("test", ChatSettings(context_tokens=2048, output_tokens=1024))
    monkeypatch.setattr("videosummary.summarizer.httpx.AsyncClient",
                        lambda **_: pytest.fail("超限请求不能发送"))
    with pytest.raises(ContextLimitError, match="总和超过 2,048"):
        await chat.complete(" evidence" * 1100)


@pytest.mark.asyncio
async def test_chat_reports_output_truncation_and_requested_budget(monkeypatch):
    import httpx

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(200, json={
        "choices": [{"finish_reason": "length", "message": {"content": "不完整"}}],
        "usage": {"completion_tokens": 1024},
    }))
    monkeypatch.setattr("videosummary.summarizer.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=transport, **kwargs))
    chat = ChatSummarizer("test", ChatSettings())
    with pytest.raises(OutputLimitError, match="请求输出预算 1,024 tokens.*已用 1,024 tokens"):
        await chat.complete("输入", 1024)


@pytest.mark.asyncio
async def test_openai_chat_wire_format(monkeypatch):
    import json
    import httpx

    real_client = httpx.AsyncClient
    seen = []

    def handle(request):
        seen.append(json.loads(request.content))
        assert str(request.url) == "https://gateway.test/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer secret"
        if len(seen) == 1:
            return httpx.Response(400, json={"error": {"message": "unknown field max_completion_tokens"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "纪要"}, "finish_reason": "stop"}]})

    monkeypatch.setattr("videosummary.summarizer.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs))
    chat = ChatSummarizer("secret", ChatSettings("https://gateway.test/v1/chat/completions", "custom"))
    assert await chat.complete("输入", 512) == "纪要"
    assert seen[0] == {"model": "custom", "messages": [{"role": "user", "content": "输入"}],
                       "max_completion_tokens": 512}
    assert seen[1]["max_tokens"] == 512


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "content_type", "body", "expected"), [
    (200, "text/html", "<html>Gateway login</html>", "<html>Gateway login</html>"),
    (200, "application/json", '{"error":{"message":"model missing"}}', '"model missing"'),
    (200, "application/json", '{"choices":[null]}', '"choices":[null]'),
    (200, "application/json", '{"choices":[{"message":{"content":null}}]}', '"content":null'),
    (401, "application/json", '{"error":"rejected sk-example"}', 'rejected [已隐藏 API Key]'),
])
async def test_chat_failure_includes_response_body(monkeypatch, status, content_type, body, expected):
    import httpx

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _: httpx.Response(status, text=body, headers={"Content-Type": content_type}))
    monkeypatch.setattr("videosummary.summarizer.httpx.AsyncClient",
                        lambda **kwargs: real_client(transport=transport, **kwargs))
    chat = ChatSummarizer("sk-example", ChatSettings())
    with pytest.raises(SummarizeError) as error:
        await chat.complete("输入")
    message = str(error.value)
    assert f"HTTP {status} · Content-Type {content_type}" in message
    assert expected in message
    assert "sk-example" not in message
