# VideoSummary

[简体中文](README.zh-CN.md) · [Detailed usage](USAGE.md)

VideoSummary turns YouTube and Bilibili videos and local media into timestamped transcripts. Standard mode uses available subtitles or transcribes locally with `mlx-whisper`. Meeting mode labels speakers and overlapping speech in local Chinese recordings and generates minutes with references to the recording. Both modes can use an OpenAI-compatible Chat Completions service.

## Requirements

- Python 3.11 or newer and [uv](https://docs.astral.sh/uv/).
- `ffmpeg` and `ffprobe` on `PATH` (`brew install ffmpeg` on macOS).
- macOS on Apple Silicon for supported use; an internet connection to download Whisper weights and process video URLs.
- An API key for transcript cleanup and summaries. Transcription alone works without one.

## Install and configure

```bash
git clone https://github.com/uolumilnaiq/videosummary.git
cd videosummary
uv sync --extra macos
uv run videosummary-update --model medium
uv run videosummary-setup
```

`videosummary-update` downloads the default Whisper model. DeepSeek is the default summarization service. Use `videosummary-setup` to store its key in `~/.ghdigest/` or set `DEEPSEEK_API_KEY`. For meeting transcription alone, run `uv sync` and follow the meeting setup below.

## Use

```bash
# Local audio transcript
uv run videosummary ./recording.m4a --no-clean

# Video URL: transcript, cleaned text, and summary
uv run videosummary 'https://www.youtube.com/watch?v=VIDEO_ID'

# Bilibili video: cleanup without a summary
uv run videosummary 'https://www.bilibili.com/video/BV_VIDEO_ID' --no-summary
```

Standard mode writes the timestamped transcript to `output/<title>_transcript.md` and any cleaned text and summary to `output/<title>.md`. When AI processing is enabled, the configured Chat Completions endpoint receives the transcript text.

For browser cookies, multi-part videos, model choices, cache controls, and the `videosummary-compare` / `videosummary-clear` commands, see [USAGE.md](USAGE.md).

## Meeting mode

Meeting mode accepts local Chinese audio or video files. It requires a `patents` checkout with its `.venv-vad` environment. Place that checkout next to `videosummary` or set `VIDEOSUMMARY_PATENTS_ROOT` to its location. Run the installer once to download the speech weights into this checkout's `models/` directory.

```bash
bash scripts/install-meeting-models.sh
uv run videosummary ./meeting.m4a --meeting --no-clean
uv run videosummary ./meeting.m4a --meeting
uv run videosummary ./meeting.m4a --meeting --redo-ai
```

The installed models use about 500 MiB. The installer skips model files already present. To use a different directory, set `VIDEOSUMMARY_MEETING_MODELS_DIR` for both installation and transcription.

Use `--no-clean` for local transcription and `--redo-ai` to regenerate minutes from a cached transcript when available. Transcription reports the percentage complete, the processed recording time, and an estimate of the time remaining.

- `_meeting_transcript.md` records utterance IDs, timestamps, speaker labels, and overlap markers.
- `_meeting_segments.json` preserves the first-pass Zipformer output and the final transcript.
- `_meeting.md` contains attendees, agenda, discussion and disagreements, decisions, action items, and a meeting summary. References point back to the recording.

The speech pipeline uses Zipformer, CAM++, pyannote, and SenseVoice. The minutes generator receives overlap markers and any recognized text in those segments. See the [meeting mode guide](USAGE.md#会议模式).

## Configure summarization

```zsh
export VIDEOSUMMARY_LLM_URL='https://api.example.com/v1'
export VIDEOSUMMARY_LLM_MODEL='your-chat-model'
read -rs 'videosummary_key?API Key: '
printf '\n'
VIDEOSUMMARY_LLM_API_KEY="$videosummary_key" uv run videosummary ./meeting.m4a --meeting
unset videosummary_key
```

This zsh example hides the key as you type and passes it to one run. Keep placeholders in shared configuration examples.

Set the API base URL or the complete `/chat/completions` endpoint. The defaults allow **1,000,000 tokens total** for input and output, with up to **32,768 output tokens**. Set `VIDEOSUMMARY_LLM_CONTEXT_TOKENS` and `VIDEOSUMMARY_LLM_OUTPUT_TOKENS` to match the model's limits. Long transcripts are processed in batches and then consolidated. See [Chat Completions settings](USAGE.md#自定义-chat-completions).

## Develop

```bash
uv sync --extra dev --extra macos
uv run --extra dev pytest -q
uv run ruff check src tests
uv build
```

Source code is in `src/videosummary/`; unit tests are in `tests/`. See [AGENTS.md](AGENTS.md) for contribution guidance.

## License

MIT. See [LICENSE](LICENSE).
