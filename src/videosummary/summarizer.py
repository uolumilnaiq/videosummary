from __future__ import annotations
import asyncio
import re
import httpx
from videosummary.config import DEFAULT_LLM_URL, ChatSettings, get_chat_settings
from videosummary.errors import SummarizeError
from videosummary.tokens import count_tokens, split_by_tokens

_MAX_CONCURRENCY = 5
_MAX_RETRIES = 3
_RESPONSE_PREVIEW_CHARS = 4000
_CHAT_OVERHEAD_TOKENS = 64
_MAX_REDUCE_DEPTH = 3

_CLEAN_PROMPT = """你是专业的视频内容编辑。以下是由 Whisper 自动识别的视频文字稿，包含时间戳标记和可能的识别错误。

请将其整理为一篇流畅的文章：
1. **去除噪声**：删除明显的幻觉内容（如大量重复的词：AI AI AI 或 agent agent agent）
2. **去除时间戳**：删除所有 [mm:ss] 标记
3. **修正断句**：将零碎短句合并为完整自然的句子
4. **语义分段**：按话题自动分段，每段之间空一行
5. **翻译**：若原文为英文或其他语言，翻译为简体中文，要求信达雅；专有名词（人名、产品名、技术术语等）可保留原文
6. **保持原意**：不改写内容，不添加未提及的信息

直接输出整理后的文章正文，不要加任何标题或说明。

文字稿：
{transcript}"""

_SINGLE_PROMPT = """你是专业的视频内容分析师。请对以下视频文字稿进行总结，**输出必须为简体中文**。输出格式严格为：

## 核心摘要
（2-3 句话概括主要内容）

## 关键要点
- 要点1 [mm:ss]
- 要点2 [mm:ss]

## 一句话结论
（最核心的 takeaway）

要求：每个关键要点末尾用 [mm:ss] 标注对应原视频时间戳（必须是文字稿中实际出现的时间戳）。关键要点总数不超过 15 条。

文字稿：
{transcript}"""

_MAP_PROMPT = """以下是一段视频文字稿的片段（第 {i}/{n} 段，时间范围 {start}-{end}）。
请提炼这一段的核心要点（最多 5 条 bullet），保留时间戳，**输出必须为简体中文**。
不要给最终结论，只做事实性提炼。

文字稿：
{chunk}"""

_REDUCE_PROMPT = """以下是一个视频按时间顺序的分段要点。请整合成最终总结，**输出必须为简体中文**，格式：

## 核心摘要
## 关键要点（按 [mm:ss] 升序排列，总数不超过 15 条）
## 一句话结论

分段要点：
{summaries}"""

_TS_PATTERN = re.compile(r"\[(\d{2,}:\d{2})\]")


def _validate_timestamps(summary: str, transcript: str) -> str:
    valid_ts = set(_TS_PATTERN.findall(transcript))
    return _TS_PATTERN.sub(lambda m: m.group(0) if m.group(1) in valid_ts else "", summary)


class _TokenBucket:
    def __init__(self):
        self._delay = 0.0

    async def acquire(self):
        if self._delay > 0:
            await asyncio.sleep(self._delay)

    def slow_down(self):
        self._delay = min(self._delay + 2.0, 30.0)

    def reset(self):
        self._delay = max(0.0, self._delay - 0.5)


class ContextLimitError(SummarizeError):
    """A request cannot fit within the context window."""


class OutputLimitError(SummarizeError):
    """The endpoint truncated the generated output."""


def pack_text(parts: list[str], budget: int) -> list[str]:
    """Group contiguous input while keeping each section intact."""
    groups: list[str] = []
    pending: list[str] = []
    used = 0
    for part in parts:
        size = count_tokens(part) + 2
        if size > budget:
            raise ContextLimitError("单条记录超过当前上下文预算。")
        if pending and used + size > budget:
            groups.append("\n\n".join(pending))
            pending = []
            used = 0
        pending.append(part)
        used += size
    if pending:
        groups.append("\n\n".join(pending))
    return groups


class ChatSummarizer:
    def __init__(self, api_key: str, settings: ChatSettings | None = None):
        self._api_key = api_key
        self.settings = settings or get_chat_settings()
        self._bucket = _TokenBucket()
        self._sem = asyncio.Semaphore(_MAX_CONCURRENCY)
        self.input_budget = self.settings.context_tokens - self.settings.output_tokens - _CHAT_OVERHEAD_TOKENS
        self._output_field = "max_tokens" if self.settings.url == DEFAULT_LLM_URL else "max_completion_tokens"

    async def clean(self, transcript: str) -> str:
        budget = min(self.input_budget - count_tokens(_CLEAN_PROMPT), self.settings.output_tokens // 2)
        return await self._clean_chunks(transcript, budget)

    async def _clean_chunks(self, text: str, budget: int) -> str:
        results = []
        for part in split_by_tokens(text, budget):
            try:
                results.append(await self._call_api(_CLEAN_PROMPT.format(transcript=part)))
            except (ContextLimitError, OutputLimitError):
                if budget <= 128:
                    raise
                results.append(await self._clean_chunks(part, budget // 2))
        return "\n\n".join(results)

    async def summarize(self, transcript: str) -> str:
        if count_tokens(transcript) + count_tokens(_SINGLE_PROMPT) <= self.input_budget:
            try:
                raw = await self._call_api(_SINGLE_PROMPT.format(transcript=transcript))
                return _validate_timestamps(raw, transcript)
            except ContextLimitError:
                pass
        budget = self.input_budget - count_tokens(_MAP_PROMPT) - 48
        while budget >= 256:
            try:
                return _validate_timestamps(await self._map_reduce(transcript, budget), transcript)
            except ContextLimitError:
                budget //= 2
        raise SummarizeError("模型上下文或输出空间不足，请检查模型预算配置。")

    async def _map_reduce(self, transcript: str, budget: int) -> str:
        chunks = split_by_tokens(transcript, budget, min(256, budget // 8))
        notes = []
        for i, chunk in enumerate(chunks, 1):
            lines = chunk.splitlines()
            prompt = _MAP_PROMPT.format(i=i, n=len(chunks), start=lines[0][:7], end=lines[-1][:7], chunk=chunk)
            notes.append(await self._call_api(prompt))
        merge = "合并以下连续分段要点、去重并压缩，保留原事实与时间戳。\n{notes}"
        return await self.combine_notes(notes, merge, _REDUCE_PROMPT.replace("{summaries}", "{notes}"), budget)

    async def combine_notes(self, notes: list[str], merge_prompt: str, final_prompt: str, budget: int,
                            *, merge_output_tokens: int | None = None) -> str:
        while True:
            text = "\n\n".join(notes)
            if count_tokens(text) <= budget:
                return await self._call_api(final_prompt.replace("{notes}", text))
            groups = pack_text(notes, budget)
            combined = [await self.complete(merge_prompt.replace("{notes}", group), merge_output_tokens)
                        for group in groups]
            if count_tokens("\n\n".join(combined)) >= count_tokens(text):
                raise SummarizeError("模型无法继续压缩分段整理结果，未生成完整总结。")
            notes = combined

    async def complete(self, prompt: str, output_tokens: int | None = None) -> str:
        if output_tokens is None:
            return await self._call_api(prompt)
        return await self._call_api(prompt, output_tokens=output_tokens)

    def _response_details(self, response: httpx.Response) -> str:
        content_type = response.headers.get("Content-Type", "未提供")
        body = response.text.strip()
        if self._api_key:
            body = body.replace(self._api_key, "[已隐藏 API Key]")
        preview = body[:_RESPONSE_PREVIEW_CHARS] or "（空响应体）"
        preview = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", lambda ch: repr(ch[0])[1:-1], preview)
        if len(body) > _RESPONSE_PREVIEW_CHARS:
            preview += "\n…（响应体过长，已截断）"
        return f"HTTP {response.status_code} · Content-Type {content_type}\n返回内容\n{preview}"

    async def _call_api(self, prompt: str, *, output_tokens: int | None = None) -> str:
        headers = {"Authorization": f"Bearer {self._api_key}"}
        body = {"model": self.settings.model, "messages": [{"role": "user", "content": prompt}]}
        limit = self.settings.output_tokens if output_tokens is None else output_tokens
        input_tokens = count_tokens(prompt) + _CHAT_OVERHEAD_TOKENS
        if input_tokens + limit > self.settings.context_tokens:
            raise ContextLimitError(
                f"估算输入 {input_tokens:,} 与输出预算 {limit:,} 冲突，总和超过 "
                f"{self.settings.context_tokens:,} tokens"
            )
        async with self._sem, httpx.AsyncClient(timeout=120) as client:
            await self._bucket.acquire()
            for attempt in range(_MAX_RETRIES):
                try:
                    field = self._output_field
                    response = await client.post(
                        self.settings.url, headers=headers, json={**body, field: limit},
                    )
                    if response.status_code in {400, 422} and field in response.text.lower():
                        detail = response.text.lower()
                        if any(word in detail for word in ("unsupported", "unknown", "not supported", "extra_forbidden")):
                            self._output_field = "max_tokens" if field == "max_completion_tokens" else "max_completion_tokens"
                            response = await client.post(
                                self.settings.url, headers=headers,
                                json={**body, self._output_field: limit},
                            )
                    if response.status_code in {400, 413, 422}:
                        detail = response.text.lower()
                        if response.status_code == 413 or any(
                            term in detail for term in (
                                "context_length_exceeded", "maximum context length", "context window",
                                "context length", "prompt is too long", "too many tokens",
                            )
                        ):
                            raise ContextLimitError("服务端拒绝了当前上下文长度。")
                    if response.status_code == 429:
                        self._bucket.slow_down()
                    response.raise_for_status()
                    try:
                        payload = response.json()
                        choice = payload["choices"][0]
                        if choice.get("finish_reason") == "length":
                            usage = payload.get("usage")
                            used = usage.get("completion_tokens") if isinstance(usage, dict) else None
                            detail = f"，服务端报告已用 {used:,} tokens" if isinstance(used, int) else ""
                            raise OutputLimitError(
                                f"模型输出被截断（finish_reason=length，请求输出预算 {limit:,} tokens{detail}）"
                            )
                        content = choice["message"]["content"]
                    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
                        raise SummarizeError(
                            f"服务端未返回有效的 Chat Completions 响应（{type(exc).__name__}）\n"
                            f"{self._response_details(response)}"
                        ) from exc
                    if not isinstance(content, str) or not content.strip():
                        raise SummarizeError(f"Chat Completions 返回了空文本\n{self._response_details(response)}")
                    self._bucket.reset()
                    return content
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    if status < 500 and status != 429 or attempt == _MAX_RETRIES - 1:
                        raise SummarizeError(f"Chat Completions 请求失败\n{self._response_details(exc.response)}") from exc
                except httpx.RequestError as exc:
                    if attempt == _MAX_RETRIES - 1:
                        raise SummarizeError(f"Chat Completions 连接失败（{type(exc).__name__}）。") from exc
                await asyncio.sleep(2 ** attempt)
        raise SummarizeError("Chat Completions 重试耗尽。")
