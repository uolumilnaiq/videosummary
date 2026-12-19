"""Model layout and installer for the local meeting pipeline."""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen

_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
ZIPFORMER = "sherpa-onnx-streaming-zipformer-zh-int8-2025-06-30"
CAMPPLUS = "speaker-parallel-probe/3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx"
PYANNOTE = "sherpa-onnx-pyannote-segmentation-3-0/model.onnx"
SENSEVOICE = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
PUNCTUATION = "sherpa-onnx-punct-ct-transformer-zh-en-vocab272727-2024-04-12-int8/model.int8.onnx"

_ARCHIVES = (
    ("asr-models", ZIPFORMER, ZIPFORMER,
     ("encoder.int8.onnx", "decoder.onnx", "joiner.int8.onnx", "tokens.txt")),
    ("speaker-segmentation-models", PYANNOTE.split("/")[0], PYANNOTE.split("/")[0], ("model.onnx",)),
    ("asr-models", "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17",
     SENSEVOICE, ("model.int8.onnx", "tokens.txt")),
    ("punctuation-models", PUNCTUATION.split("/")[0], PUNCTUATION.split("/")[0], ("model.int8.onnx",)),
)


def model_directory() -> Path:
    configured = os.getenv("VIDEOSUMMARY_MEETING_MODELS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    checkout = Path(__file__).resolve().parents[2]
    return (checkout if (checkout / "pyproject.toml").is_file() else Path.cwd()) / "models"


def required_model_files(root: Path) -> tuple[Path, ...]:
    archives = tuple(root / directory / name for _, _, directory, names in _ARCHIVES for name in names)
    return (*archives, root / CAMPPLUS)


def _present(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def missing_model_files(root: Path) -> list[Path]:
    return [path for path in required_model_files(root) if not _present(path)]


def _download(url: str, target: Path) -> None:
    print(f"[下载] {url}", flush=True)
    with urlopen(url, timeout=60) as response, target.open("wb") as output:
        shutil.copyfileobj(response, output)
        length = response.headers.get("Content-Length")
        if length and output.tell() != int(length):
            raise OSError(f"下载不完整：{url}")
    if not _present(target):
        raise OSError(f"下载结果为空：{url}")


def install_models(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    print(f"[模型目录] {root}", flush=True)
    with TemporaryDirectory(prefix=".meeting-models-", dir=root) as staging_path:
        staging = Path(staging_path)
        for release, archive_dir, install_dir, files in _ARCHIVES:
            destination = root / install_dir
            needed = [name for name in files if not _present(destination / name)]
            if not needed:
                print(f"[已有] {install_dir}", flush=True)
                continue
            archive = staging / "model.tar.bz2"
            _download(f"{_RELEASES}/{release}/{archive_dir}.tar.bz2", archive)
            with tarfile.open(archive, "r:bz2") as package:
                entries = {item.name.removeprefix("./"): item for item in package.getmembers()}
                for name in needed:
                    member = entries.get(f"{archive_dir}/{name}")
                    if member is None or not member.isfile() or member.size <= 0:
                        raise OSError(f"模型包缺少文件：{archive_dir}/{name}")
                    with package.extractfile(member) as source, (staging / name).open("wb") as output:
                        shutil.copyfileobj(source, output)
            destination.mkdir(parents=True, exist_ok=True)
            for name in needed:
                os.replace(staging / name, destination / name)
            archive.unlink()
            print(f"[完成] {install_dir}", flush=True)

        campplus = root / CAMPPLUS
        if not _present(campplus):
            target = staging / campplus.name
            _download(f"{_RELEASES}/speaker-recongition-models/{campplus.name}", target)
            campplus.parent.mkdir(parents=True, exist_ok=True)
            os.replace(target, campplus)
            print(f"[完成] {campplus.name}", flush=True)
        else:
            print(f"[已有] {campplus.name}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="下载本地会议模式的语音模型")
    parser.add_argument("--models-dir", type=Path, default=model_directory(),
                        help="安装目录，默认 videosummary 仓库内的 models/")
    args = parser.parse_args()
    root = args.models_dir.expanduser().resolve()
    try:
        install_models(root)
    except (OSError, tarfile.TarError, ValueError) as exc:
        parser.exit(1, f"[安装失败] {exc}\n")
    print(f"[就绪] {root}")


if __name__ == "__main__":
    main()
