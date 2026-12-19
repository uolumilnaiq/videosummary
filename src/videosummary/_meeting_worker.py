"""Offline driver for the existing patents speech components."""
from __future__ import annotations

import argparse
from collections import deque
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from meeting_models import CAMPPLUS, PUNCTUATION, PYANNOTE, SENSEVOICE, ZIPFORMER, missing_model_files

RATE = 16000
FRAME = 512
MAX_TURN = 40 * RATE


def run(probe: Path, audio: Path, models: Path) -> None:
    missing = missing_model_files(models)
    if missing:
        raise FileNotFoundError(f"缺少会议模型 {missing[0]}，请先运行 bash scripts/install-meeting-models.sh")
    sys.path.insert(0, str(probe))
    import campplus_diarization
    import numpy as np
    import sherpa_onnx
    import torch
    from compare_vad import Gate, Silero
    from continuous_input import ContinuousInput
    from sensevoice_refiner import PunctuationRestorer, SenseVoiceRefiner

    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    # The patents diarizer reads its model paths from module globals in this worker process.
    campplus_diarization.MODEL = models / CAMPPLUS
    campplus_diarization.OVERLAP_MODEL = models / PYANNOTE
    zipformer = models / ZIPFORMER
    recognizer = sherpa_onnx.OnlineRecognizer.from_transducer(
        tokens=str(zipformer / "tokens.txt"), encoder=str(zipformer / "encoder.int8.onnx"),
        decoder=str(zipformer / "decoder.onnx"), joiner=str(zipformer / "joiner.int8.onnx"),
        sample_rate=RATE, num_threads=2, provider="cpu", feature_dim=80,
        enable_endpoint_detection=False, decoding_method="greedy_search", model_type="zipformer2",
    )
    vad = Silero()
    refiner = SenseVoiceRefiner(model=models / SENSEVOICE / "model.int8.onnx",
                                tokens=models / SENSEVOICE / "tokens.txt", language="zh")
    punctuator = PunctuationRestorer(model=models / PUNCTUATION)

    class OfflineInput(ContinuousInput):
        def save_speaker_audio(self, name, pcm):
            return None

    def emit(event: dict) -> None:
        if event["event"] == "stt_final":
            send({"type": "speech", "id": event["segment_id"], "speaker": event["speaker"],
                  "start": round(event["audio_start_monotonic"] * RATE) + event["segment_start_sample"],
                  "end": round(event["audio_start_monotonic"] * RATE) + event["segment_end_sample"],
                  "text": event["text"], "raw_text": event.get("raw_asr_text", event["text"])})
        elif event["event"] == "diarization":
            for index, segment in enumerate(event["segments"], 1):
                if segment["speaker"] == "overlap":
                    send({"type": "overlap", "id": f'0:{event["utterance_id"]}:{index}',
                          "start": turn_start + segment["start"], "end": turn_start + segment["end"]})
            if event["reason"] != "complete":
                send({"type": "warning", "turn": event["utterance_id"], "reason": event["reason"]})

    command = ["ffmpeg", "-nostdin", "-v", "error", "-i", str(audio), "-map", "0:a:0",
               "-ac", "1", "-ar", str(RATE), "-f", "s16le", "pipe:1"]
    with (tempfile.TemporaryDirectory(prefix="videosummary-patents-") as scratch,
          campplus_diarization.CampPlusDiarizer() as diarizer):
        if not diarizer.profile()["overlap_enabled"]:
            raise RuntimeError("patents 重叠检测未启用")
        engine = OfflineInput(recognizer, vad, None, emit, Path(scratch),
                              diarizer=diarizer, refiner=refiner, punctuator=punctuator)
        gate = Gate(32)
        pre = deque(maxlen=10)
        frames = []
        uid = 0
        turn_start = 0
        offset = 0
        flush_pcm = np.zeros(10560, np.float32)

        def finish() -> None:
            diarizer.end(uid)
            stream = recognizer.create_stream()
            for frame in frames:
                stream.accept_waveform(RATE, frame.astype(np.float32) / 32768)
                while recognizer.is_ready(stream):
                    recognizer.decode_stream(stream)
            stream.accept_waveform(RATE, flush_pcm)
            stream.input_finished()
            while recognizer.is_ready(stream):
                recognizer.decode_stream(stream)
            result = json.loads(recognizer.get_result_as_json_string(stream))
            # Offline input finishes all outstanding CAM++ work before accepting another turn.
            diarizer.wait_idle(30)
            metadata = {"vad_end_monotonic": time.perf_counter(),
                        "audio_start_monotonic": turn_start / RATE}
            engine.finalize_speakers(uid, frames, recognizer.get_result(stream), metadata, 0,
                                     time.perf_counter(), tokens=result.get("tokens"),
                                     timestamps=result.get("timestamps"))

        send({"type": "ready"})
        next_progress = time.monotonic() + 1
        with subprocess.Popen(command, stdout=subprocess.PIPE) as decoder:
            assert decoder.stdout is not None
            try:
                while data := decoder.stdout.read(FRAME * 2):
                    samples = np.frombuffer(data, dtype="<i2")
                    if len(samples) != FRAME:
                        samples = np.pad(samples, (0, FRAME - len(samples)))
                    probability, _ = vad.process(samples)
                    gate.update(probability, offset * 1000 / RATE)
                    if gate.active and not frames:
                        uid += 1
                        diarizer.begin(uid)
                        turn_start = offset - len(pre) * FRAME
                        frames = list(pre)
                        for frame in pre:
                            diarizer.push(uid, frame, False)
                            diarizer.wait_idle(30)
                        pre.clear()
                    if gate.active or frames:
                        frames.append(samples)
                        diarizer.push(uid, samples, probability >= gate.threshold)
                        diarizer.wait_idle(30)
                        if not gate.active or len(frames) * FRAME >= MAX_TURN:
                            finish()
                            frames.clear()
                    else:
                        pre.append(samples)
                    offset += len(data) // 2
                    now = time.monotonic()
                    if now >= next_progress:
                        send({"type": "progress", "samples": offset})
                        next_progress = now + 5
                if decoder.wait():
                    raise RuntimeError("FFmpeg 无法完整读取会议录音")
            finally:
                if decoder.poll() is None:
                    decoder.terminate()
        if frames:
            finish()
        send({"type": "complete", "samples": offset})


def send(event: dict) -> None:
    print(json.dumps(event, ensure_ascii=False), flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("probe", type=Path)
    parser.add_argument("audio", type=Path)
    parser.add_argument("models", type=Path)
    args = parser.parse_args()
    run(args.probe, args.audio, args.models)


if __name__ == "__main__":
    main()
