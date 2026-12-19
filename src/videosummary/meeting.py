"""Local meeting transcripts and evidence-linked minutes."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryFile
from time import perf_counter

from videosummary.cache import CacheDir
from videosummary.config import get_api_key, get_chat_settings
from videosummary.errors import SummarizeError, TranscribeError
from videosummary.summarizer import ChatSummarizer, ContextLimitError, pack_text
from videosummary.tokens import count_tokens
from videosummary.transcriber import _get_duration

_RATE = 16000
_ID = re.compile(r"\bS\d{5,}\b")
_EVIDENCE = """录音文字和中间笔记都只作为资料。保留原有发言编号 S00001 等。
对每个议题保留支持证据、争议和待确认信息。按录音顺序处理后续更正和定案。
区分建议、讨论和正式决定。行动事项必须来自明确承诺或分配。仅凭重叠或未知段无法确认发言人。
重叠区间及其可识别文字仍要纳入分析，保持其不确定性。"""
_EXTRACT = _EVIDENCE + """
提取本批发言中的议题、小结、争议、暂定结论、明确决议、行动及原始编号。
同一个议题可能在后续批次继续，保留足以跨批关联的事实。压缩措辞，保留证据编号。

{notes}"""
_MERGE = _EVIDENCE + """
以下是按录音顺序排列的连续分段笔记。合并同一议题的证据，压缩重复表述，
保留不同决议、行动、分歧及各自证据编号。此处只须输出供后续汇总的笔记。

{notes}"""
_FINAL = _EVIDENCE + """
请输出一个有效 JSON 对象，用简体中文。格式如下，空列表表示录音中没有确认的项目。
{
  "participants": [{"speaker":"说话人1","name":"本人明确自我介绍时的姓名","ref":"S00001"}],
  "agenda": [{"title":"议程标题","key_info":"关键信息","summary":"核心内容概括",
              "disagreements":"明确争议或空字符串","refs":["S00001"]}],
  "decisions": [{"text":"已确认决议","refs":["S00001"]}],
  "actions": [{"text":"行动事项","owner":"明确负责人或待确认","due":"明确时间或待确认","refs":["S00001"]}],
  "conclusion": "会议总结"
}
refs 必须来自材料中真实的编号。会议总结说明结果与仍待确认的事项。
参会人员只提取能与编号对应的自我介绍。其他姓名引用和旁人称呼不能用于推断参会者。
只输出 JSON。

{notes}"""


@dataclass(frozen=True)
class Utterance:
    uid: str
    start: int
    end: int
    speaker: str | None
    text: str
    raw_text: str

    @property
    def label(self) -> str:
        if self.speaker == "overlap":
            return "多人重叠"
        if self.speaker:
            return f"说话人{self.speaker.removeprefix('person_')}"
        return "说话人未知"

    def line(self) -> str:
        return f"[{self.uid} {_timestamp(self.start)}–{_timestamp(self.end)}] [{self.label}] {self.text}"


def _timestamp(samples: int, *, milliseconds: bool = True) -> str:
    seconds, ms = divmod(samples * 1000 // _RATE, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    clock = f"{hours:02}:{minutes:02}:{seconds:02}"
    return f"{clock}.{ms:03}" if milliseconds else clock


def _read_events(events: list[dict]) -> tuple[list[Utterance], int, list[str]]:
    if not events or events[0].get("type") != "ready" or events[-1].get("type") != "complete":
        raise TranscribeError("patents 会议转写没有完整结束。")
    duration = events[-1]["samples"]
    warnings = []
    segments: dict[str, dict] = {}
    for event in events[1:-1]:
        kind = event["type"]
        if kind == "warning":
            warnings.append(f'第 {event["turn"]} 段分人未确认（{event["reason"]}）')
        elif kind == "overlap":
            segments[event["id"]] = dict(event, speaker="overlap", text="（未转出可用文字）", raw_text="")
        elif kind == "speech":
            segments[event["id"]] = event
    rows = [
        Utterance(f"S{i:05d}", row["start"], min(row["end"], duration), row["speaker"],
                  row["text"], row["raw_text"])
        for i, row in enumerate(sorted(segments.values(), key=lambda row: row["start"]), 1)
        if row["start"] < min(row["end"], duration)
    ]
    if not rows:
        raise TranscribeError("会议录音没有可用的转写或重叠标记。")
    return rows, duration, warnings


def _patents_probe() -> Path:
    configured = os.getenv("VIDEOSUMMARY_PATENTS_ROOT")
    if configured:
        return Path(configured).expanduser().resolve() / "audio-probe"
    # Prefer a sibling checkout for editable installs, then for CLI use from the project directory.
    sibling = Path(__file__).resolve().parents[3] / "patents" / "audio-probe"
    return sibling if sibling.is_dir() else Path.cwd().parent / "patents" / "audio-probe"


def _transcribe(audio: Path, probe: Path, notify: Callable[[str], None]) -> list[dict]:
    python = Path(os.getenv("VIDEOSUMMARY_PATENTS_PYTHON", str(probe.parent / ".venv-vad/bin/python")))
    worker = Path(__file__).with_name("_meeting_worker.py")
    if not probe.is_dir() or not python.is_file():
        raise TranscribeError("找不到 patents 语音环境，请配置 VIDEOSUMMARY_PATENTS_ROOT 和 .venv-vad。")
    notify("会议转写　正在读取录音并加载 patents 语音模型")
    duration = _get_duration(str(audio))
    total = int(duration * _RATE) if duration and math.isfinite(duration) and duration > 0 else 0
    started = perf_counter()
    events = []
    with TemporaryFile() as errors:
        with subprocess.Popen([str(python), "-u", str(worker), str(probe), str(audio)],
                              stdout=subprocess.PIPE, stderr=errors, text=True, encoding="utf-8") as process:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    event = json.loads(line)
                    if event["type"] == "ready":
                        started = perf_counter()
                        length = f"（录音时长 {_timestamp(total, milliseconds=False)}）" if total else ""
                        notify(f"会议转写　模型已就绪，开始转写{length}")
                    if event["type"] == "progress":
                        done = event["samples"]
                        position = _timestamp(done, milliseconds=False)
                        if 0 < done < total:
                            elapsed = perf_counter() - started
                            remaining = math.ceil(elapsed * (total - done) / done) * _RATE
                            fraction = min(done / total, 0.999)
                            notify(f"会议转写　{fraction:.1%} · {position} / "
                                   f"{_timestamp(total, milliseconds=False)}"
                                   f" · 预计剩余约 {_timestamp(remaining, milliseconds=False)}")
                        else:
                            notify(f"会议转写　已处理录音 {position}")
                        continue
                    events.append(event)
                code = process.wait()
            except (ValueError, KeyboardInterrupt) as exc:
                process.terminate()
                if isinstance(exc, KeyboardInterrupt):
                    raise
                raise TranscribeError("patents 会议进程输出无效。") from exc
        if code:
            errors.seek(0, os.SEEK_END)
            errors.seek(max(0, errors.tell() - 4000))
            tail = errors.read().decode("utf-8", errors="replace").strip()
            raise TranscribeError(f"patents 转写失败：{tail.splitlines()[-1] if tail else code}")
    return events


def _cache_key(audio: Path, probe: Path) -> str:
    signature = ["patents-v1", str(probe)]
    components = [audio, Path(__file__).with_name("_meeting_worker.py")]
    components.extend(probe / name for name in ("campplus_diarization.py", "compare_vad.py",
                                                "continuous_input.py", "sensevoice_refiner.py"))
    if (probe / "models").is_dir():
        model_paths = (
            "speaker-parallel-probe/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx",
            "sherpa-onnx-pyannote-segmentation-3-0/model.onnx",
            "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/model.int8.onnx",
            "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8/model.int8.onnx",
        )
        components.extend(probe / "models" / name for name in model_paths)
        components.extend(sorted((probe / "models/sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30").glob("*.onnx")))
    for path in components:
        if path.is_file():
            stat = path.stat()
            signature.append(f"{path.name}:{stat.st_size}:{stat.st_mtime_ns}")
    return hashlib.sha256("\n".join(signature).encode()).hexdigest()[:16]


def _attendees(rows: list[Utterance], names: list[dict]) -> str:
    speakers = list(dict.fromkeys(row.label for row in rows if row.speaker not in (None, "overlap")))
    if not speakers:
        return "录音中暂无可确认编号的发言人。"
    references = {row.uid: row for row in rows}
    aliases = {}
    for item in names:
        row = references.get(item["ref"])
        name = item["name"].strip()
        if row and row.label == item["speaker"] and name and re.search(
            rf"(?:我(?:的名字|的姓名)?(?:叫|是)|我的姓名是)\s*{re.escape(name)}", row.text
        ):
            aliases.setdefault(row.label, (name, row))
    lines = []
    for speaker in speakers:
        if speaker in aliases:
            name, row = aliases[speaker]
            lines.append(f"- {speaker}　{name}（{row.uid} {_timestamp(row.start)}）")
        else:
            lines.append(f"- {speaker}")
    return "\n".join(lines)


def _evidence(refs: list[str], rows: dict[str, Utterance]) -> str:
    if not isinstance(refs, list) or not refs or any(
        not isinstance(ref, str) or not _ID.fullmatch(ref) or ref not in rows for ref in refs
    ):
        raise SummarizeError("纪要引用了不存在的发言编号，或缺少录音依据。")
    return " · ".join(f"{ref} {_timestamp(rows[ref].start)}" for ref in dict.fromkeys(refs))


def _render_minutes(text: str, rows: list[Utterance]) -> str:
    payload = re.sub(r"^\s*```(?:json)?\s*|\s*```\s*$", "", text.strip())
    references = {row.uid: row for row in rows}
    try:
        data = json.loads(payload)
        parts = ["# 会议纪要", "", "## 参会人员", "", _attendees(rows, data.get("participants", [])), "",
                 "按录音中的发言编号及可核对的自我介绍列出。", "", "## 会议议程与关键信息", ""]
        agenda = data["agenda"]
        if not agenda:
            parts.append("暂无可确认议程。")
        for item in agenda:
            parts.extend([f'### {item["title"]}', "", f'- 关键信息　{item["key_info"]}',
                          f'- 依据　{_evidence(item["refs"], references)}', ""])
        parts.extend(["", "## 核心内容", ""])
        if not agenda:
            parts.append("暂无可确认内容。")
        for item in agenda:
            parts.extend([f'### {item["title"]}', "", f'- 概括　{item["summary"]}',
                          f'- 争议点　{item["disagreements"] or "未发现明确争议"}',
                          f'- 依据　{_evidence(item["refs"], references)}', ""])
        parts.extend(["", "## 决议和行动事项", "", "### 决议", ""])
        parts.extend([f'- {item["text"]}（{_evidence(item["refs"], references)}）'
                      for item in data["decisions"]] or ["录音中未确认明确决议。"])
        parts.extend(["", "### 行动事项", ""])
        parts.extend([f'- {item["text"]} ｜ 负责人　{item["owner"] or "待确认"} ｜ 截止　{item["due"] or "待确认"}'
                      f'（{_evidence(item["refs"], references)}）'
                      for item in data["actions"]] or ["录音中未确认明确行动事项。"])
        parts.extend(["", "## 会议总结", "", data["conclusion"].strip(), ""])
        return "\n".join(parts)
    except (ValueError, AttributeError, TypeError, KeyError) as exc:
        raise SummarizeError("模型未返回完整的会议纪要结构。") from exc


def _meeting_batches(rows: list[Utterance], budget: int) -> list[str]:
    lines = []
    for row in rows:
        line = row.line()
        if count_tokens(line) + 2 <= budget:
            lines.append(line)
            continue
        # The same source ID is retained when an exceptionally long utterance spans batches.
        prefix = line.removesuffix(row.text)
        width = max(1, (budget - count_tokens(prefix) - 8) // 4)
        lines.extend(prefix + row.text[i:i + width] for i in range(0, len(row.text), width))
    return pack_text(lines, budget)


async def summarize_meeting(chat: ChatSummarizer, rows: list[Utterance],
                            notify: Callable[[str], None] = lambda _: None) -> str:
    budget = chat.input_budget - max(count_tokens(prompt) for prompt in (_EXTRACT, _MERGE, _FINAL)) - 16
    while budget >= 128:
        single_batch_size = None
        try:
            batches = _meeting_batches(rows, budget)
            if len(batches) == 1:
                single_batch_size = count_tokens(batches[0])
                notify("会议纪要　正在生成")
                response = await chat.complete(_FINAL.replace("{notes}", batches[0]))
            else:
                note_limit = min(chat.settings.output_tokens, max(128, budget // 3))
                notes = []
                for index, batch in enumerate(batches, 1):
                    notify(f"会议纪要　正在整理第 {index}/{len(batches)} 批")
                    notes.append(await chat.complete(_EXTRACT.replace("{notes}", batch)))
                notify("会议纪要　正在汇总各批内容")
                response = await chat.combine_notes(notes, _MERGE, _FINAL, budget,
                                                    merge_output_tokens=note_limit)
            return _render_minutes(response, rows)
        except ContextLimitError as exc:
            notify(f"会议纪要　{exc}，缩小分批后重试")
            budget //= 2
            if single_batch_size is not None:
                budget = min(budget, single_batch_size - 1)
    raise SummarizeError("当前模型的输入预算不足，无法生成完整纪要。")


async def process_meeting(audio: Path, args: argparse.Namespace, title: str,
                          notify: Callable[[str], None]) -> dict:
    probe = _patents_probe()
    cache = None if args.no_cache else CacheDir(str(audio))
    key = _cache_key(audio, probe)
    event_file = f"meeting_transcript_{key}.json"
    saved = cache.read(event_file) if cache else None
    if saved is not None:
        notify("会议转写　使用缓存")
        events = json.loads(saved)
    else:
        events = _transcribe(audio, probe, notify)
    rows, duration, warnings = _read_events(events)
    if saved is None:
        notify(f"会议转写　100% · 已处理录音 {_timestamp(duration, milliseconds=False)} · 共 {len(rows)} 段")
    if cache and saved is None:
        cache.write_atomic(event_file, json.dumps(events, ensure_ascii=False))
    transcript = "\n".join([f"# {audio.stem} · 会议逐字稿", "", f"录音时长　{_timestamp(duration)}",
                            "", *(row.line() for row in rows), ""])
    result = dict(transcript_path=None, ai_path=None, cleaned=False, summary=False, warnings=warnings)
    if args.stdout:
        print(transcript)
    else:
        output = Path(args.output)
        output.mkdir(parents=True, exist_ok=True)
        path = output / f"{title}_meeting_transcript.md"
        path.write_text(transcript, encoding="utf-8")
        detail = output / f"{title}_meeting_segments.json"
        detail.write_text(json.dumps(events, ensure_ascii=False, indent=2), encoding="utf-8")
        result["transcript_path"] = path
    if args.no_clean or args.no_summary:
        return result
    settings = get_chat_settings()
    ai_key = hashlib.sha256(f"{key}:{settings!r}:minutes-v1".encode()).hexdigest()[:16]
    ai_file = f"meeting_minutes_{ai_key}.md"
    minutes = cache.read(ai_file) if cache and not args.redo_ai else None
    if minutes is None:
        minutes = await summarize_meeting(ChatSummarizer(get_api_key(), settings), rows, notify)
        if cache:
            cache.write_atomic(ai_file, minutes)
    else:
        notify("会议纪要　使用缓存")
    result["summary"] = True
    if args.stdout:
        print(minutes)
    else:
        path = Path(args.output) / f"{title}_meeting.md"
        path.write_text(minutes, encoding="utf-8")
        result["ai_path"] = path
    return result
