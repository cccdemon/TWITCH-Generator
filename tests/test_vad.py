"""Speech blocks for Whisper (src/vad.py) and per-block transcription (no model, no server)."""
import json
import wave

import pytest

from src import transcribe, vad


def test_pack_merges_close_spans_up_to_the_block_limit():
    spans = [(1.0, 5.0), (5.5, 12.0), (12.4, 26.0), (26.5, 31.0), (50.0, 53.0)]
    assert vad.pack(spans, max_block=28.0, merge_gap=1.0) == [(1.0, 26.0), (26.5, 31.0), (50.0, 53.0)]


def test_pack_keeps_spans_apart_when_the_gap_is_long():
    assert vad.pack([(0.0, 2.0), (4.0, 6.0)], max_block=28.0, merge_gap=1.0) == [(0.0, 2.0), (4.0, 6.0)]


def test_pack_splits_one_long_span_evenly_without_gaps():
    blocks = vad.pack([(10.0, 80.0)], max_block=28.0, merge_gap=1.0)
    assert len(blocks) == 3 and blocks[0][0] == 10.0 and blocks[-1][1] == 80.0
    assert all(e - s <= 28.0 for s, e in blocks)
    assert all(a[1] == b[0] for a, b in zip(blocks, blocks[1:]))


def test_pack_ignores_empty_and_unsorted_input():
    assert vad.pack([(9.0, 9.0), (5.0, 6.0), (1.0, 2.0)], 28.0, 0.5) == [(1.0, 2.0), (5.0, 6.0)]


def test_options_come_from_config_over_defaults():
    o = vad.options({"transcription": {"vad_options": {"threshold": 0.6}}})
    assert o["threshold"] == 0.6 and o["max_block_seconds"] == 28.0


def test_wav_bytes_cuts_the_requested_range():
    np = pytest.importorskip("numpy")
    samples = np.linspace(-1, 1, vad.SAMPLE_RATE * 4, dtype=np.float32)
    import io
    with wave.open(io.BytesIO(vad.wav_bytes(samples, 1.0, 2.5))) as w:
        assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (16000, 1, 2)
        assert w.getnframes() == int(1.5 * 16000)


def test_blocks_are_transcribed_separately_and_times_return_to_the_chunk_timeline(tmp_path, monkeypatch):
    monkeypatch.setattr(vad, "blocks_of", lambda path, opts: ("samples", [(10.0, 14.0), (100.0, 103.0)]))
    monkeypatch.setattr(vad, "wav_bytes", lambda samples, s, e: f"{s}-{e}".encode())
    sent = []

    def post(name, audio):
        sent.append((name, audio))
        # whisper answers relative to the block it received
        return [(0.5, 2.0, " Hallo zusammen.", [[0.5, 0.9, "Hallo"], [1.0, 2.0, "zusammen."]]),
                (2.0, 9.0, " Ende.", None)]   # runs past the 3 s / 4 s block: must be clamped

    out = transcribe._transcribe_blocks(tmp_path / "chunk_0001.wav", post, vad.DEFAULTS)
    assert [a for _, a in sent] == [b"10.0-14.0", b"100.0-103.0"]
    assert out[0] == (10.5, 12.0, " Hallo zusammen.", [[10.5, 10.9, "Hallo"], [11.0, 12.0, "zusammen."]])
    assert out[1][:2] == (12.0, 14.0)
    assert out[2][:2] == (100.5, 102.0) and out[3][:2] == (102.0, 103.0)


def test_transcribe_adds_chunk_offsets_to_block_times(tmp_path, monkeypatch):
    chunk_dir = tmp_path / "audio_chunks"
    chunk_dir.mkdir()
    for i in range(2):
        (chunk_dir / f"chunk_{i:04d}.wav").write_bytes(b"x")
    transcribe.write_chunks_meta(chunk_dir, 1800)
    monkeypatch.setattr(transcribe, "_server_transcriber", lambda url, lang, timeout: "post")
    monkeypatch.setattr(transcribe, "_transcribe_blocks",
                        lambda chunk, post, opts: [(5.0, 7.0, " Satz.", [[5.0, 7.0, "Satz."]])])
    segs = transcribe.transcribe(tmp_path / "v.mp4", tmp_path / "transcript.json", backend=transcribe.BACKEND_SERVER,
                                 server_url="http://whisper:8080", vad=True, log=lambda s: None)
    assert [(s.start, s.end) for s in segs] == [(5.0, 7.0), (1805.0, 1807.0)]
    assert segs[1].words == [[1805.0, 1807.0, "Satz."]]
    assert json.loads((tmp_path / "transcript.json").read_text(encoding="utf-8"))[1]["words"] == [[1805.0, 1807.0, "Satz."]]
