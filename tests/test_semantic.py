"""Semantic analysis (src/semantic.py) with recorded-shape model answers; no model, no server."""
import json

import pytest

from src import llm, semantic
from src.models import TranscriptSegment
from src.semantic import Candidate

CFG = {"llm": {"provider": "llamacpp"}, "clips": {"min_duration_seconds": 15, "max_duration_seconds": 180,
                                                  "minimum_score": 70}}


def segs(n=60, step=10.0):
    """One 8-second sentence every 10 seconds: 0-8, 10-18, ..."""
    return [TranscriptSegment(start=i * step, end=i * step + 8, text=f"Satz {i}.") for i in range(n)]


def cand(start, end, humor=80, education=10, excitement=20, conf=80, alone=80, title="t"):
    return Candidate(start=start, end=end, humor=humor, education=education, excitement=excitement,
                     confidence=conf, standalone_context=alone, title=title, reason="r")


def passage(start, end, **kw):
    base = dict(start=start, end=end, humor=80, education=10, excitement=20, confidence=80,
                standalone_context=75, title="Titel", reason="Grund")
    base.update(kw)
    return base


@pytest.fixture
def model(monkeypatch):
    """Fake llm.structured: answers[role] is a list popped per call, or a callable(content_text)."""
    state = {"calls": [], "answers": {"analyze": [], "refine": []}}

    def structured(*, role, content, schema, max_tokens, system, **kw):
        state["calls"].append({"role": role, "text": content[0].text, "schema": schema,
                               "system": system, "max_tokens": max_tokens})
        a = state["answers"][role]
        ans = a(content[0].text) if callable(a) else a.pop(0)
        if isinstance(ans, Exception):
            raise ans
        return ans

    monkeypatch.setattr(llm, "structured", structured)
    monkeypatch.setattr(llm, "unload", lambda cfg, role: True)
    return state


def test_windows_overlap_and_skip_silence():
    s = segs(60)                                 # speech 0..598 s
    w = semantic.windows(s, 180, 60)
    assert [(lo, hi) for lo, hi, _ in w][:3] == [(0.0, 180.0), (120.0, 300.0), (240.0, 420.0)]
    assert all(part for _, _, part in w)
    gap = segs(3) + [TranscriptSegment(start=2000, end=2008, text="spät")]
    assert [lo for lo, _, _ in semantic.windows(gap, 180, 60)] == [0.0, 1920.0]


def test_window_prompt_carries_the_rules_and_schema_caps_the_count(model):
    model["answers"]["analyze"] = lambda text: {"passages": []}
    semantic.analyze_windows(segs(20), CFG, log=lambda s: None)
    call = model["calls"][0]
    assert "zwischen 15 und 180 Sekunden" in call["system"] and "Höchstens 3" in call["system"]
    assert call["schema"]["properties"]["passages"]["maxItems"] == 3
    assert call["schema"]["properties"]["passages"]["items"]["properties"]["humor"] == {
        "type": "integer", "minimum": 0, "maximum": 100}
    assert call["text"].startswith("Ausschnitt:") and "[0.0-8.0] Satz 0." in call["text"]


def test_passages_outside_the_shown_window_are_discarded(model):
    logs = []
    # 900-940 lies outside the window, humor=140 is not a valid score; the fourth entry
    # exceeds the cap of three per window and is not even looked at
    model["answers"]["analyze"] = [{"passages": [passage(20, 58), passage(900, 940),
                                                 passage(30, 68, humor=140), passage(60, 98)]}]
    out = semantic.analyze_windows(segs(12), CFG, log=logs.append)   # one window: 0..180
    assert [(c.start, c.end) for c in out] == [(20.0, 58.0)]
    assert any("2 passages discarded" in line for line in logs)


def test_boundaries_snap_to_sentence_edges_and_minimum_length(model):
    model["answers"]["analyze"] = [{"passages": [passage(21.0, 26.5)]}]
    out = semantic.analyze_windows(segs(12), CFG, log=lambda s: None)
    # start snaps back to the sentence start at 20, the 5-second span grows to the 15 s minimum
    assert (out[0].start, out[0].end) == (20.0, 35.0)


def test_cache_resumes_at_the_first_unfinished_window(model, tmp_path):
    cache = tmp_path / "semantic.json"
    n = len(semantic.windows(segs(60), 180, 60))
    answers = [{"passages": [passage(20, 58)]}] + [llm.LLMError("boom")] * (n - 1)
    model["answers"]["analyze"] = list(answers)
    with pytest.raises(llm.LLMError):
        semantic.analyze_windows(segs(60), CFG, cache, log=lambda s: None)
    # nothing was written before the 10th window: the first answer is lost with this crash pattern,
    # so write the partial state the way a run does after ten windows
    cache.write_text(json.dumps({"params": semantic._cache_params(CFG, semantic.settings(CFG)),
                                 "windows": {"0.00": [passage(20, 58, description="")]}}), encoding="utf-8")
    model["calls"].clear()
    model["answers"]["analyze"] = lambda text: {"passages": []}
    out = semantic.analyze_windows(segs(60), CFG, cache, log=lambda s: None)
    assert len(model["calls"]) == n - 1 and len(out) == 1          # window 0 came from the cache
    assert set(json.loads(cache.read_text(encoding="utf-8"))["windows"]) >= {"0.00", "120.00"}


def test_changed_settings_invalidate_the_cache(model, tmp_path):
    cache = tmp_path / "semantic.json"
    cache.write_text(json.dumps({"params": {"prompt": -1}, "windows": {"0.00": []}}), encoding="utf-8")
    model["answers"]["analyze"] = lambda text: {"passages": []}
    semantic.analyze_windows(segs(12), CFG, cache, log=lambda s: None)
    assert len(model["calls"]) == 1


def test_merge_joins_overlapping_passages_from_neighbouring_windows():
    out = semantic.merge([cand(100, 140, humor=70, title="schwach"), cand(120, 160, humor=90, title="stark"),
                          cand(400, 430, humor=60)], max_len=180)
    assert [(c.start, c.end, c.title, c.humor) for c in out] == [(100, 160, "stark", 90), (400, 430, "t", 60)]


def test_merge_does_not_grow_beyond_the_maximum_length():
    out = semantic.merge([cand(0, 150, humor=90), cand(60, 200, humor=80)], max_len=180)
    assert [(c.start, c.end) for c in out] == [(0, 150)]


def test_merge_limit_keeps_the_strongest():
    out = semantic.merge([cand(i * 100, i * 100 + 30, humor=50 + i) for i in range(5)], 180, limit=2)
    assert [c.humor for c in out] == [54, 53]


def test_rating_replaces_scores_drops_the_unmentioned_and_keeps_boundaries_near_the_evidence(model):
    cands = [cand(100, 138, humor=85), cand(300, 338, humor=80), cand(500, 538, humor=75)]
    model["answers"]["refine"] = [{"ratings": [
        {**passage(90, 148, humor=40, education=88), "index": 0, "description": "Erklärung."},
        {**passage(2000, 2040), "index": 2, "description": "weit weg"},    # far from candidate 2: discarded
        {**passage(10, 50), "index": 9, "description": "kein Kandidat"},
    ]}]
    out = semantic.rate(cands, segs(60), CFG, log=lambda s: None)
    assert len(out) == 1
    assert (out[0].start, out[0].end, out[0].humor, out[0].education) == (90.0, 148.0, 40, 88)
    call = model["calls"][0]
    assert call["role"] == "refine" and "### Kandidat 2" in call["text"]
    assert call["schema"]["properties"]["ratings"]["items"]["properties"]["index"]["maximum"] == 2


def test_rating_failure_keeps_the_window_scores(model):
    cands = [cand(100, 138)]
    model["answers"]["refine"] = [llm.LLMError("server down")]
    logs = []
    assert semantic.rate(cands, segs(60), CFG, log=logs.append) == cands
    assert any("keeping the per-window scores" in line for line in logs)


def test_rating_prompt_drops_the_weakest_until_it_fits():
    long = [TranscriptSegment(start=i * 10.0, end=i * 10.0 + 8, text="wort " * 40) for i in range(200)]
    cands = [cand(i * 100, i * 100 + 60, humor=90 - i) for i in range(10)]
    kept, blocks = semantic._fit_context(cands, long, pad=15, budget_chars=6000)
    assert 1 <= len(kept) < 10 and kept == cands[:len(kept)] and len(blocks) == len(kept)


def test_assemble_computes_totals_and_selects(model):
    audio = [(100.0, 1.0), (110.0, 0.2)]
    rated = [cand(100, 138, humor=95), cand(300, 338, humor=60)]
    hs = semantic.assemble(rated, segs(60), CFG, audio=audio)
    assert len(hs) == 1 and hs[0].id == "highlight_0001"          # 60 falls under the minimum of 70
    h = hs[0]
    assert h.scores.speech == 95 and h.scores.audio == 60.0        # loudness alone is capped at 60
    assert h.scores.visual is None and "visual" not in h.weights
    assert h.scores.total == pytest.approx(95 * 0.89 + 60 * 0.11, abs=0.01)
    # the cut carries the lead-in (2 s) and lead-out (3 s, stopped by the next sentence at 140)
    assert h.transcript.startswith("Satz 10.") and (h.start_ms, h.end_ms) == (98000, 140000)


def test_assemble_without_audio_signal_leaves_audio_unavailable():
    hs = semantic.assemble([cand(100, 138, humor=90)], segs(60), CFG, audio=[])
    assert hs[0].scores.audio is None and hs[0].weights == {"speech": 1.0} and hs[0].scores.total == 90


def test_to_moments_keeps_the_old_shape_for_the_clips_page():
    hs = semantic.assemble([cand(100, 138, humor=10, education=92)], segs(60), CFG, audio=[(100.0, 0.5)])
    m = semantic.to_moments(hs)[0]
    assert (m.start, m.end, m.category) == (98.0, 140.0, "interesting")
    assert m.text_score == 0.92 and m.audio_score == 0.3 and 0 < m.score <= 1 and m.hints == "highlight=highlight_0001"


def worded():
    """Two sentences with word times; the segment edges include silence around the words."""
    return [
        TranscriptSegment(start=90.0, end=99.5, text="Davor.", words=[[90.4, 91.0, "Davor."]]),
        TranscriptSegment(start=100.0, end=120.0, text="Erster Satz.",
                          words=[[100.8, 101.5, "Erster"], [101.6, 118.9, "Satz."]]),
        TranscriptSegment(start=120.0, end=140.0, text="Zweiter Satz.",
                          words=[[121.0, 122.0, "Zweiter"], [122.1, 138.6, "Satz."]]),
        TranscriptSegment(start=140.5, end=150.0, text="Danach.", words=[[140.9, 141.5, "Danach."]]),
    ]


def test_word_edges_drop_the_silence_inside_segment_times():
    assert semantic.word_edges(100.0, 140.0, worded()) == (100.8, 138.6)
    assert semantic.word_edges(100.0, 138.0, segs(20)) == (100.0, 138.0)     # no word times: unchanged
    assert semantic.word_edges(500.0, 520.0, worded()) == (500.0, 520.0)     # nothing spoken there


def test_roll_stops_at_neighbouring_speech():
    # 2 s before 100.8 is free (the word before ends at 91.0); after 138.6 the next word starts at 140.9
    assert semantic.with_roll(100.8, 138.6, worded(), 2, 3) == (98.8, 140.9)
    # start of the video, and nothing after the last word
    assert semantic.with_roll(0.5, 30.0, [], 2, 3) == (0.0, 33.0)


def test_roll_is_shortened_at_the_maximum_length_lead_out_first():
    assert semantic.with_roll(100.0, 279.0, [], 2, 3, max_len=180) == (99.0, 279.0)
    assert semantic.with_roll(100.0, 280.0, [], 2, 3, max_len=180) == (100.0, 280.0)


def test_assemble_cuts_on_word_edges_with_roll(model):
    hs = semantic.assemble([cand(100, 140, humor=90)], worded(), CFG, audio=[])
    assert (hs[0].start_ms, hs[0].end_ms) == (98800, 140900)
    assert hs[0].transcript == "Erster Satz. Zweiter Satz."
    no_roll = {**CFG, "clips": {**CFG["clips"], "pre_roll_seconds": 0, "post_roll_seconds": 0}}
    hs = semantic.assemble([cand(100, 140, humor=90)], worded(), no_roll, audio=[])
    assert (hs[0].start_ms, hs[0].end_ms) == (100800, 138600)


def test_engine_moments_are_cut_without_the_legacy_padding():
    from src import clip
    from src.models import Moment
    cfg = {"clip": {"pad_start": 1.5, "pad_end": 1.5}}
    engine = semantic.to_moments(semantic.assemble([cand(100, 138, humor=90)], segs(60), CFG, audio=[]))[0]
    assert clip.pads(cfg, engine) == (0.0, 0.0) and clip.pads(cfg, engine.to_dict()) == (0.0, 0.0)
    legacy = Moment(start=1, end=2, category="funny", score=0.5, title="t", reason="r", hints="vision: x")
    assert clip.pads(cfg, legacy) == (1.5, 1.5) and clip.pads({}, legacy) == (1.0, 1.0)


def test_run_writes_highlights_and_candidates(model, tmp_path):
    model["answers"]["analyze"] = lambda text: {"passages": [passage(20, 58)]} if "[20.0-28.0]" in text else {"passages": []}
    model["answers"]["refine"] = [{"ratings": [{**passage(20, 58, humor=91), "index": 0, "description": "d"}]}]
    stages = []
    hs = semantic.run(segs(30), CFG, tmp_path, log=lambda s: None, on_stage=stages.append)
    assert [h.scores.humor for h in hs] == [91] and stages == ["refine"]
    saved = json.loads((tmp_path / "highlights.json").read_text(encoding="utf-8"))
    assert saved[0]["scores"]["total"] == 91 and saved[0]["weights"] == {"speech": 1.0}
    cj = json.loads((tmp_path / "semantic_candidates.json").read_text(encoding="utf-8"))
    assert len(cj["merged"]) == 1 and len(cj["rated"]) == 1
