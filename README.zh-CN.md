# VideoSummary

[English](README.md) · [详细使用手册](USAGE.md)

VideoSummary 是一个 Python 命令行工具，可为 YouTube、Bilibili 视频和本地音视频生成带时间戳的文字稿。普通模式优先使用可用字幕，或用本地 `mlx-whisper` 转录。会议模式为本地中文录音标记说话人和重叠发言，并生成可回听核对的纪要。两种模式都支持 OpenAI 兼容的 Chat Completions 服务。

## 环境要求

- Python 3.11 或更新版本，以及 [uv](https://docs.astral.sh/uv/)。
- `PATH` 中可用的 `ffmpeg` 和 `ffprobe`；macOS 可运行 `brew install ffmpeg`。
- 受支持的运行环境是 Apple Silicon Mac 上的 macOS；下载 Whisper 权重和处理视频链接需要网络。
- AI 整理及总结需要所选服务的 API Key；仅转录不需要。

## 安装与配置

```bash
git clone https://github.com/uolumilnaiq/videosummary.git
cd videosummary
uv sync --extra macos
uv run videosummary-update --model medium
uv run videosummary-setup
```

`videosummary-update` 下载默认 Whisper 模型。默认总结服务是 DeepSeek，`videosummary-setup` 将 Key 保存在 `~/.ghdigest/`，也可使用 `DEEPSEEK_API_KEY`。自定义服务见下方配置。只用会议转写时，运行 `uv sync` 并配置 `patents` 环境即可。

## 使用示例

```bash
# 本地音频，只生成文字稿
uv run videosummary ./recording.m4a --no-clean

# 视频链接：生成文字稿、整理稿和总结
uv run videosummary 'https://www.youtube.com/watch?v=VIDEO_ID'

# Bilibili：整理文字稿，但跳过总结
uv run videosummary 'https://www.bilibili.com/video/BV_VIDEO_ID' --no-summary
```

普通模式默认将带时间戳的文字稿写到 `output/<标题>_transcript.md`，并将 AI 整理稿和总结写到 `output/<标题>.md`。开启 AI 处理时，文字稿会发送到配置的 Chat Completions 端点。

浏览器 Cookie、多 P 视频、模型选择、缓存控制，以及 `videosummary-compare`、`videosummary-clear` 等命令详见 [USAGE.md](USAGE.md)。

## 会议模式

会议模式读取本地中文录音或视频。请准备 `patents` 仓库的 `.venv-vad` 环境及语音模型。程序默认查找相邻的 `patents` 目录，也可通过 `VIDEOSUMMARY_PATENTS_ROOT` 指定位置。

```bash
uv run videosummary ./meeting.m4a --meeting --no-clean
uv run videosummary ./meeting.m4a --meeting
uv run videosummary ./meeting.m4a --meeting --redo-ai
```

第一条只做本地转写。第二条同时生成纪要。第三条复用已有转写缓存重新生成纪要。转写期间会显示百分比、已处理录音时长和预计剩余时间。

- `_meeting_transcript.md` 保存发言编号、时间戳、说话人和重叠标记。
- `_meeting_segments.json` 保留 Zipformer 首遍识别与最终转写。
- `_meeting.md` 保存参会人员、议程、核心内容与争议、决议和行动事项、会议总结。纪要中的引用可用于回听。

语音识别使用 Zipformer、CAM++、pyannote 和 SenseVoice。开启纪要时，重叠标记和可识别文字也会送入模型。 [会议模式使用说明](USAGE.md#会议模式)

## 配置总结服务

```bash
export VIDEOSUMMARY_LLM_URL='https://api.example.com/v1'
export VIDEOSUMMARY_LLM_MODEL='your-chat-model'
export VIDEOSUMMARY_LLM_API_KEY='your-api-key'
```

URL 可填 API 基址或完整的 `/chat/completions` 端点。默认预算为输入与输出合计 **1,000,000 tokens**，其中最多 **32,768 tokens** 用于输出。用 `VIDEOSUMMARY_LLM_CONTEXT_TOKENS` 和 `VIDEOSUMMARY_LLM_OUTPUT_TOKENS` 可按模型限制覆盖。长文会分批提取后汇总。 [Chat Completions 配置](USAGE.md#自定义-chat-completions)

## 开发

```bash
uv sync --extra dev --extra macos
uv run --extra dev pytest -q
uv run ruff check src tests
uv build
```

源码位于 `src/videosummary/`，单元测试位于 `tests/`。贡献说明见 [AGENTS.md](AGENTS.md)。

## 许可证

采用 MIT 许可证，详见 [LICENSE](LICENSE)。
