import argparse
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import videosummary.cache as cache_module
import videosummary.main as app
from videosummary.cache import CacheDir
from videosummary.errors import FetchError, SummarizeError

URL = 'https://www.youtube.com/watch?v=abcdefghijk'


def args(tmp_path):
    return app._build_parser().parse_args([URL, '--lang', 'zh', '--output', str(tmp_path / 'out')])


def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'CACHE_ROOT', tmp_path / 'cache')
    store = CacheDir(URL)
    store.write_transcript('[00:00] Hello world.', 'medium', 'zh', True)
    store.write_atomic('title.txt', 'Test Video')
    store.write_atomic('duration.txt', '10')
    store.write_atomic('transcribe_method.txt', '人工字幕')
    return store


@pytest.mark.asyncio
async def test_structured_result_and_stages_with_cached_transcript(tmp_path, monkeypatch):
    cache(tmp_path, monkeypatch)
    summarizer = type('Summarizer', (), dict(clean=AsyncMock(return_value='中文整理文章'),
                                            summarize=AsyncMock(return_value='## 核心摘要\n中文总结')))()
    monkeypatch.setattr(app, 'DeepSeekSummarizer', lambda **kwargs: summarizer)
    monkeypatch.setattr(app, 'get_api_key', lambda: 'test-key')
    stages = []
    result = await app.process_video(URL, args(tmp_path), progress=stages.append,
                                     before_transcribe=lambda model: pytest.fail('cache must not require a model'))
    assert result['cleaned'] and result['summary']
    assert Path(result['ai_path']).is_file()
    assert Path(result['transcript_path']).is_file()
    assert 'AI整理文字稿' in stages and 'AI生成总结' in stages
    assert '中文整理文章' in Path(result['ai_path']).read_text()


@pytest.mark.asyncio
async def test_ai_partial_failure_is_exposed_in_structured_result(tmp_path, monkeypatch):
    cache(tmp_path, monkeypatch)
    summarizer = type('Summarizer', (), dict(clean=AsyncMock(side_effect=SummarizeError('test clean failed')),
                                            summarize=AsyncMock(return_value='只有总结')))()
    monkeypatch.setattr(app, 'DeepSeekSummarizer', lambda **kwargs: summarizer)
    monkeypatch.setattr(app, 'get_api_key', lambda: 'test-key')
    result = await app.process_video(URL, args(tmp_path), progress=lambda stage: None)
    assert not result['cleaned'] and result['summary']
    assert any('test clean failed' in warning for warning in result['warnings'])
    assert Path(result['transcript_path']).is_file()


def test_plugin_download_options_never_expand_playlist_or_use_generic(tmp_path):
    options = args(tmp_path)
    options._single_video = True
    opts = app._build_ydl_opts(URL, options)
    assert opts['noplaylist'] is True
    assert opts['playlist_items'] == '1'
    assert opts['allowed_extractors'] == ['youtube$', 'bilibili$']
    assert 'cookiesfrombrowser' not in opts


@pytest.mark.asyncio
async def test_plugin_rejects_live_video_before_download(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'CACHE_ROOT', tmp_path / 'cache')
    class YDL:
        def __init__(self, opts):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *unused):
            pass
        def extract_info(self, url, download):
            return dict(is_live=True, title='Live')
        def download(self, urls):
            pytest.fail('must not download live stream')
    monkeypatch.setattr(app.yt_dlp, 'YoutubeDL', YDL)
    with pytest.raises(FetchError, match='直播'):
        await app.process_first_video(URL, args(tmp_path), validate_url=lambda url: url)


@pytest.mark.asyncio
async def test_plugin_validates_first_entry_before_processing(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'CACHE_ROOT', tmp_path / 'cache')
    calls = []
    class YDL:
        def __init__(self, opts):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *unused):
            pass
        def extract_info(self, url, download):
            calls.append(url)
            return dict(entries=[dict(webpage_url='https://evil.example/file')])
    def validate(url):
        if url != URL:
            raise FetchError('unsupported first entry')
        return url
    monkeypatch.setattr(app.yt_dlp, 'YoutubeDL', YDL)
    with pytest.raises(FetchError, match='unsupported first entry'):
        await app.process_first_video(URL, args(tmp_path), validate_url=validate)
    assert calls == [URL]


def test_write_outputs_reports_exact_paths(tmp_path):
    result = app._write_outputs(argparse.Namespace(stdout=False, output=str(tmp_path)), 'test',
                                'Test', URL, '00:01:00', '字幕', '[00:00] hello', '中文文章', '中文总结')
    assert result['ai_path'] == tmp_path / 'test.md'
    assert result['transcript_path'] == tmp_path / 'test_transcript.md'


def test_whitespace_ai_response_is_not_marked_complete(tmp_path):
    result = app._write_outputs(argparse.Namespace(stdout=False, output=str(tmp_path)), 'test',
                                'Test', URL, '00:01:00', '字幕', 'raw', ' \n ', '\t')
    assert result['cleaned'] is False
    assert result['summary'] is False


@pytest.mark.asyncio
async def test_first_part_is_the_only_video_extracted_and_downloaded(tmp_path, monkeypatch):
    monkeypatch.setattr(cache_module, 'CACHE_ROOT', tmp_path / 'cache')
    first = 'https://www.youtube.com/watch?v=first123456'
    second = 'https://www.youtube.com/watch?v=second12345'
    extracted, downloaded = [], []
    class YDL:
        def __init__(self, opts):
            self.opts = opts
            assert opts['playlist_items'] == '1'
            assert opts['noplaylist']
        def __enter__(self):
            return self
        def __exit__(self, *unused):
            pass
        def extract_info(self, url, download):
            extracted.append(url)
            if url == URL:
                return dict(entries=[dict(webpage_url=first), dict(webpage_url=second)])
            assert url == first
            return dict(title='First video', duration=10,
                        subtitles={'zh': [dict(ext='srt')]})
        def download(self, urls):
            assert urls == [first]
            downloaded.extend(urls)
            Path(self.opts['outtmpl'].replace('%(ext)s', 'srt')).write_text('subtitle')
    monkeypatch.setattr(app.yt_dlp, 'YoutubeDL', YDL)
    monkeypatch.setattr(app, 'passes_quality_probe', lambda *args, **kwargs: True)
    monkeypatch.setattr(app, 'parse_subtitle_to_transcript', lambda text: '[00:00] 第一P')
    monkeypatch.setattr(app, 'get_api_key', lambda: 'test-key')
    summarizer = type('Summarizer', (), dict(clean=AsyncMock(return_value='中文整理'),
                                            summarize=AsyncMock(return_value='中文总结')))()
    monkeypatch.setattr(app, 'DeepSeekSummarizer', lambda **kwargs: summarizer)
    result = await app.process_first_video(URL, args(tmp_path), validate_url=lambda url: url,
                                          before_transcribe=lambda model: pytest.fail('subtitles must not require model'))
    assert result['cleaned'] and result['summary']
    assert extracted == [URL, first]
    assert downloaded == [first]
