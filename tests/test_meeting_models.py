from io import BytesIO
from pathlib import Path
import tarfile

import pytest

from videosummary import meeting_models


def _archive(target, directory, files):
    with tarfile.open(target, "w:bz2") as package:
        for name in files:
            model = f"model sample for {name}".encode()
            item = tarfile.TarInfo(f"{directory}/{name}")
            item.size = len(model)
            package.addfile(item, BytesIO(model))


def test_default_model_directory_is_relative_to_the_checkout(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("VIDEOSUMMARY_MEETING_MODELS_DIR", raising=False)
    checkout = Path(meeting_models.__file__).resolve().parents[2]
    assert meeting_models.model_directory() == checkout / "models"
    monkeypatch.setenv("VIDEOSUMMARY_MEETING_MODELS_DIR", str(tmp_path / "other"))
    assert meeting_models.model_directory() == tmp_path / "other"


def test_installer_extracts_required_files_and_skips_repeat_downloads(tmp_path, monkeypatch):
    calls = []

    def download(url, target):
        calls.append(url)
        if url.endswith(".onnx"):
            target.write_bytes(b"campplus fixture")
            return
        releases = {archive: files for _, archive, _, files in meeting_models._ARCHIVES}
        archive = url.rsplit("/", 1)[-1].removesuffix(".tar.bz2")
        assert url.startswith("https://github.com/k2-fsa/sherpa-onnx/releases/download/")
        _archive(target, archive, releases[archive])

    root = tmp_path / "models"
    monkeypatch.setattr(meeting_models, "_download", download)
    assert len(meeting_models.missing_model_files(root)) == 9
    meeting_models.install_models(root)
    assert meeting_models.missing_model_files(root) == []
    assert len(calls) == 5
    assert (root / meeting_models.SENSEVOICE / "model.int8.onnx").is_file()
    assert not (root / "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17").exists()
    meeting_models.install_models(root)
    assert len(calls) == 5


def test_installer_leaves_incomplete_archives_uninstalled(tmp_path, monkeypatch):
    root = tmp_path / "models"
    monkeypatch.setattr(meeting_models, "_download",
                        lambda url, target: _archive(target, meeting_models.ZIPFORMER, ["encoder.int8.onnx"]))
    with pytest.raises(OSError, match="模型包缺少文件"):
        meeting_models.install_models(root)
    assert not (root / meeting_models.ZIPFORMER).exists()
    assert not list(root.iterdir())
