import json
from io import StringIO
from pathlib import Path
import sys
from unittest.mock import AsyncMock, MagicMock

import pytest

from videosummary import cache, meeting
from videosummary.config import ChatSettings
from videosummary.errors import SummarizeError
from videosummary.main import _build_parser, main, process_video
from videosummary.meeting import Utterance
from videosummary.summarizer import ChatSummarizer, ContextLimitError, OutputLimitError
from videosummary.tokens import count_tokens


def _minutes():
    return dict(
        participants=[dict(speaker="说话人1", name="王宁", ref="S00001")],
        agenda=[dict(title="交付", key_info="周五交付", summary="确认交付方案",
                     disagreements="时间有分歧", refs=["S00001"])],
        decisions=[dict(text="周五交付", refs=["S00001"])],
        actions=[dict(text="整理材料", owner="", due="周四", refs=["S00001"])],
        conclusion="交付安排已确认。",
    )


def _events():
    return [
        dict(type="ready"),
        dict(type="speech", id="0:1:1", start=160, end=16000, speaker="person_1",
             text="我叫王宁，周五交付。", raw_text="我叫王宁周五交付"),
        dict(type="overlap", id="0:2:1", start=16000, end=32000),
        dict(type="speech", id="0:2:1", start=16000, end=32000, speaker="overlap",
             text="还有一个问题", raw_text="还有一个问题"),
        dict(type="overlap", id="0:3:1", start=32000, end=48000),
        dict(type="complete", samples=47999),
    ]


@pytest.mark.asyncio
async def test_meeting_cli_entry_retains_overlap_and_reuses_transcript(tmp_path, monkeypatch):
    audio = tmp_path / "meeting.wav"
    audio.touch()
    monkeypatch.setattr(cache, "CACHE_ROOT", tmp_path / "cache")
    monkeypatch.setattr(meeting, "_transcribe", lambda *args: _events())
    monkeypatch.setenv("VIDEOSUMMARY_LLM_API_KEY", "key")
    calls = AsyncMock(return_value=json.dumps(_minutes(), ensure_ascii=False))
    monkeypatch.setattr(ChatSummarizer, "_call_api", calls)
    args = _build_parser().parse_args([str(audio), "--meeting", "--output", str(tmp_path / "out")])
    result = await process_video(str(audio), args)
    transcript = Path(result["transcript_path"]).read_text()
    minutes = Path(result["ai_path"]).read_text()
    prompt = calls.await_args.args[0]
    assert transcript.count("多人重叠") == 2
    assert "多人重叠" in prompt and "还有一个问题" in prompt and "未转出可用文字" in prompt
    assert "王宁" in minutes and "会议议程与关键信息" in minutes and "核心内容" in minutes
    assert "待确认" in minutes and "S00001 00:00:00.010" in minutes
    assert json.loads((tmp_path / "out/meeting_meeting_segments.json").read_text())[1]["raw_text"]
    monkeypatch.setattr(meeting, "_transcribe", lambda *args: pytest.fail("转写缓存应命中"))
    await process_video(str(audio), args)
    calls.assert_awaited_once()


@pytest.mark.asyncio
async def test_meeting_can_transcribe_without_llm_config(tmp_path, monkeypatch, capsys):
    audio = tmp_path / "input.wav"
    audio.touch()
    monkeypatch.setattr(cache, "CACHE_ROOT", tmp_path / "cache")
    monkeypatch.setattr(meeting, "_transcribe", lambda *args: _events())
    monkeypatch.setattr(meeting, "get_chat_settings", lambda: pytest.fail("仅转写不能加载 LLM 配置"))
    args = _build_parser().parse_args([str(audio), "--meeting", "--no-clean", "--stdout"])
    result = await process_video(str(audio), args)
    assert result["summary"] is False
    assert "还有一个问题" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_long_meeting_context_retries_and_preserves_late_overlap(monkeypatch):
    chat = ChatSummarizer("test", ChatSettings(context_tokens=3000, output_tokens=512))
    rows = [
        Utterance(f"S{i:05d}", i, i + 1, "overlap" if i == 24 else "person_1",
                  f"这是第{i}个议题。" * 20, "")
        for i in range(1, 25)
    ]
    calls = []

    async def complete(prompt, **kwargs):
        if not calls:
            calls.append(prompt)
            raise ContextLimitError("provider rejected the first batch")
        calls.append(prompt)
        if "只输出 JSON" in prompt:
            return json.dumps(_minutes(), ensure_ascii=False)
        return "前面议题仍在讨论 S00001"

    monkeypatch.setattr(chat, "_call_api", complete)
    result = await meeting.summarize_meeting(chat, rows)
    assert "周五交付" in result
    assert any("S00024" in p and "多人重叠" in p for p in calls[1:])
    assert count_tokens(calls[0]) > count_tokens(calls[1])
    assert len(calls) > 5


@pytest.mark.asyncio
async def test_rejected_single_batch_is_split_without_resending(monkeypatch):
    rows = [Utterance(f"S{i:05d}", i, i + 1, "person_1", "讨论交付时间。" * 20, "")
            for i in range(1, 4)]
    chat = ChatSummarizer("test", ChatSettings())
    call = AsyncMock(side_effect=[ContextLimitError("输入超限"), "笔记 S00001", "笔记 S00003",
                                  json.dumps(_minutes(), ensure_ascii=False)])
    monkeypatch.setattr(chat, "_call_api", call)
    await meeting.summarize_meeting(chat, rows)
    prompts = [item.args[0] for item in call.await_args_list]
    assert len(prompts) == 4
    assert "只输出 JSON" in prompts[0] and "只输出 JSON" in prompts[-1]
    assert "提取本批发言" in prompts[1] and "提取本批发言" in prompts[2]


@pytest.mark.asyncio
async def test_meeting_does_not_split_on_output_truncation(monkeypatch):
    rows, _, _ = meeting._read_events(_events())
    chat = ChatSummarizer("test", ChatSettings())
    call = AsyncMock(side_effect=OutputLimitError("模型输出被截断"))
    monkeypatch.setattr(chat, "_call_api", call)
    with pytest.raises(OutputLimitError, match="输出被截断"):
        await meeting.summarize_meeting(chat, rows)
    call.assert_awaited_once()


def test_meeting_rejects_unknown_evidence():
    rows, _, _ = meeting._read_events(_events())
    data = _minutes()
    data["actions"][0]["refs"] = ["S99999"]
    with pytest.raises(SummarizeError, match="不存在"):
        meeting._render_minutes(json.dumps(data), rows)


@pytest.mark.parametrize("total, expected", [
    (100, "25.0% · 00:00:25 / 00:01:40 · 预计剩余约 00:00:30"),
    (None, "已处理录音 00:00:25"),
])
def test_meeting_progress_estimates_from_processed_samples(tmp_path, monkeypatch, total, expected):
    start = 16000 * 25
    wire = [dict(type="ready"), dict(type="progress", samples=start), dict(type="complete", samples=1600000)]
    child = MagicMock(stdout=StringIO("\n".join(map(json.dumps, wire))))
    child.wait.return_value = 0
    context = MagicMock()
    context.__enter__.return_value = child
    models = tmp_path / "models"

    def open_worker(command, **kwargs):
        assert command[-1] == str(models)
        return context

    monkeypatch.setattr(meeting.subprocess, "Popen", open_worker)
    monkeypatch.setattr(meeting, "_get_duration", lambda _: total)
    clock = iter((0, 1, 11))
    monkeypatch.setattr(meeting, "perf_counter", lambda: next(clock))
    monkeypatch.setenv("VIDEOSUMMARY_PATENTS_PYTHON", sys.executable)
    messages = []
    assert meeting._transcribe(tmp_path / "audio.wav", tmp_path, models, messages.append) == [wire[0], wire[2]]
    assert expected in messages[-1]


def test_meeting_cli_stdout_does_not_include_progress(tmp_path, monkeypatch, capsys):
    audio = tmp_path / "demo.wav"
    audio.touch()
    monkeypatch.setattr(sys, "argv", ["videosummary", str(audio), "--meeting", "--no-cache", "--no-clean", "--stdout"])
    monkeypatch.setattr(meeting, "_transcribe", lambda *args: _events())
    main()
    captured = capsys.readouterr()
    assert "会议转写　100%" in captured.err
    assert "会议转写" not in captured.out
    assert "周五交付" in captured.out
