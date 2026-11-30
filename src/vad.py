"""Voice activity detection: find the speech in a WAV and pack it into blocks for Whisper.

Why this runs in the app and not in the whisper.cpp server (measured 2026-11-30,
MODEL_COMPATIBILITY.md section 3):

* Without VAD, Whisper large-v3 loops on silence and music (one sentence 179 times
  in ten minutes).
* The server's own `--vad` puts the word timestamps on a shortened timeline, so
  they cannot be used for cutting.

So the speech blocks are cut here, sent one by one, and each block's offset is
added back: segment and word times stay on the original timeline.

The detector is Silero VAD as bundled with faster-whisper (ONNX, numpy only, no
PyTorch); the import is lazy so this module stays importable without it.
"""
from __future__ import annotations

import io
import wave
from pathlib import Path

SAMPLE_RATE = 16000

DEFAULTS = {
    "threshold": 0.5,
    "min_silence_ms": 500,     # shorter gaps do not end a speech span
    "speech_pad_ms": 200,      # kept around each span so first/last words are not clipped
    "max_block_seconds": 28.0,  # one Whisper window is 30 s
    "merge_gap_seconds": 1.0,  # neighbouring spans this close share a block (context for Whisper)
}


def options(cfg: dict | None) -> dict:
    o = dict(DEFAULTS)
    o.update(((cfg or {}).get("transcription") or {}).get("vad_options") or {})
    return o


def pack(spans: list[tuple[float, float]], max_block: float, merge_gap: float) -> list[tuple[float, float]]:
    """Merge speech spans (seconds) into blocks of at most `max_block` seconds.

    Neighbouring spans join one block while the gap between them is at most
    `merge_gap` and the block stays within `max_block`. A single span longer than
    `max_block` is split into equal parts. Order is kept, nothing overlaps.
    """
    blocks: list[tuple[float, float]] = []
    for start, end in sorted(spans):
        if end <= start:
            continue
        if end - start > max_block:
            n = int((end - start) // max_block) + 1
            step = (end - start) / n
            blocks.extend((start + i * step, start + (i + 1) * step) for i in range(n))
            continue
        if blocks and start - blocks[-1][1] <= merge_gap and end - blocks[-1][0] <= max_block:
            blocks[-1] = (blocks[-1][0], end)
        else:
            blocks.append((start, end))
    return [(round(s, 3), round(e, 3)) for s, e in blocks]


def read_wav(path: Path):
    """16 kHz mono 16-bit WAV → float32 samples in [-1, 1]."""
    import numpy as np
    with wave.open(str(path)) as w:
        if w.getframerate() != SAMPLE_RATE or w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError(f"{path.name}: need 16 kHz mono 16-bit WAV")
        pcm = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return pcm.astype(np.float32) / 32768.0


def speech_spans(samples, opts: dict) -> list[tuple[float, float]]:
    """Silero VAD over the samples → [(start_s, end_s)]."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    vo = VadOptions(threshold=float(opts["threshold"]),
                    min_silence_duration_ms=int(opts["min_silence_ms"]),
                    speech_pad_ms=int(opts["speech_pad_ms"]),
                    max_speech_duration_s=float(opts["max_block_seconds"]))
    return [(t["start"] / SAMPLE_RATE, t["end"] / SAMPLE_RATE)
            for t in get_speech_timestamps(samples, vo, sampling_rate=SAMPLE_RATE)]


def blocks_of(path: Path, opts: dict | None = None):
    """(samples, [(start_s, end_s)]) for one WAV: the speech blocks to transcribe."""
    opts = opts or DEFAULTS
    samples = read_wav(path)
    spans = speech_spans(samples, opts)
    return samples, pack(spans, float(opts["max_block_seconds"]), float(opts["merge_gap_seconds"]))


def wav_bytes(samples, start: float, end: float) -> bytes:
    """Cut [start, end) seconds out of float32 samples as a 16 kHz mono WAV in memory."""
    import numpy as np
    part = samples[int(start * SAMPLE_RATE):int(end * SAMPLE_RATE)]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(part, -1.0, 1.0) * 32767.0).astype(np.int16).tobytes())
    return buf.getvalue()
