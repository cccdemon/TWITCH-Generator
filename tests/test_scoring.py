"""Deterministic 0..100 scoring (specification sections 4 and 10)."""
import pytest
from pydantic import ValidationError

from src import scoring
from src.scoring import DEFAULT_WEIGHTS, build_highlight, select, total_score


def test_spec_example_total():
    # humor 94 / education 12 / excitement 72, audio 86, visual 40 → 90.59
    total, applied = total_score({"speech": 94, "audio": 86, "visual": 40})
    assert total == 90.59
    assert applied == {"speech": 0.847619, "audio": 0.104762, "visual": 0.047619}


def test_default_weights_sum_to_one_without_chat():
    assert sum(DEFAULT_WEIGHTS.values()) == pytest.approx(1.0)
    assert DEFAULT_WEIGHTS["chat"] == 0.0


def test_missing_component_is_renormalised_not_zero():
    total, applied = total_score({"speech": 90, "audio": 60, "visual": None})
    # 90 * 0.89 + 60 * 0.11 with the two weights scaled to sum 1
    assert total == pytest.approx(86.7, abs=0.01)
    assert set(applied) == {"speech", "audio"} and sum(applied.values()) == pytest.approx(1.0)
    as_zero = 90 * DEFAULT_WEIGHTS["speech"] + 60 * DEFAULT_WEIGHTS["audio"]
    assert total > as_zero  # counting the missing picture as 0 would have cost points


def test_speech_only():
    assert total_score({"speech": 80, "audio": None, "visual": None}) == (80.0, {"speech": 1.0})


def test_nothing_available():
    assert total_score({"speech": None, "audio": None}) == (None, {})


def test_chat_counts_only_with_a_weight():
    assert total_score({"speech": 80, "chat": 100})[0] == 80.0
    w = dict(DEFAULT_WEIGHTS, chat=0.2)
    total, applied = total_score({"speech": 80, "chat": 100}, w)
    assert total > 80 and "chat" in applied


def test_visual_never_lowers_is_opt_in():
    comp = {"speech": 94, "audio": 86, "visual": 40}
    assert total_score(comp)[0] == 90.59                                  # plain formula
    total, applied = total_score(comp, visual_never_lowers=True)
    assert total == pytest.approx(93.12, abs=0.01) and "visual" not in applied
    high = {"speech": 70, "audio": None, "visual": 95}
    assert total_score(high, visual_never_lowers=True)[0] > 70             # a strong picture still helps


def test_weights_from_config_accepts_spec_key_names():
    w = scoring.weights_from({"scoring": {"weights": {"speech_weight": 0.5, "audio_weight": 0.5, "visual_weight": 0}}})
    assert (w["speech"], w["audio"], w["visual"]) == (0.5, 0.5, 0.0)
    assert total_score({"speech": 100, "audio": 0, "visual": 100}, w)[0] == 50.0


def _h(i, total_parts, **kw):
    base = dict(index=i, start=10.0 * i, end=10.0 * i + 30, humor=total_parts, education=10, excitement=20,
                confidence=80, standalone_context=80, title=f"t{i}")
    base.update(kw)
    return build_highlight(**base)


def test_build_highlight_matches_spec_shape():
    h = build_highlight(index=1, start=5052.0, end=5087.0, humor=94, education=12, excitement=72,
                        confidence=91, standalone_context=88, audio=86, visual=40,
                        title="Der denkbar schlechteste Pull", audio_events=["laughter"])
    d = h.model_dump()
    assert d["id"] == "highlight_0001" and d["start_ms"] == 5052000 and d["end_ms"] == 5087000
    assert d["duration_seconds"] == 35 and d["primary_category"] == "humor"
    assert d["categories"] == ["humor", "excitement"]
    assert d["scores"]["speech"] == 94 and d["scores"]["total"] == 90.59


def test_scores_outside_0_100_are_rejected():
    with pytest.raises(ValidationError):
        _h(1, 140)


def test_end_before_start_is_rejected():
    with pytest.raises(ValidationError):
        _h(1, 80, start=50.0, end=40.0)


def test_select_applies_thresholds_and_renumbers_by_total():
    hs = [_h(1, 60), _h(2, 95), _h(3, 75), _h(4, 90, confidence=20)]
    out = select(hs, minimum_score=70, min_confidence=50)
    assert [h.title for h in out] == ["t2", "t3"]
    assert [h.id for h in out] == ["highlight_0001", "highlight_0002"]


def test_select_max_count_and_tie_break_by_standalone_then_confidence():
    hs = [_h(1, 80, standalone_context=60), _h(2, 80, standalone_context=90), _h(3, 80, standalone_context=90, confidence=95),
          _h(4, 75)]
    out = select(hs, minimum_score=70, max_count=3)
    assert [h.title for h in out] == ["t3", "t2", "t1"]
    assert len(select(hs, minimum_score=70, max_count=0)) == 4
