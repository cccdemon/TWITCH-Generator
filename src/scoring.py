"""Deterministic highlight scoring on the 0..100 scale and the highlight output format.

The language model only delivers category scores. Everything derived from them
(speech score, total, selection) is computed here, so the same inputs always give
the same total and every total can be recomputed from the stored parts.

    total = speech * w_speech + audio * w_audio + visual * w_visual (+ chat * w_chat)

A component that is switched off, failed or was not computed is ``None``. It is
never counted as 0: its weight is removed and the remaining weights are scaled
back to sum 1.

Pure logic, no ffmpeg / model imports: testable on its own.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, field_validator

Category = Literal["humor", "education", "excitement"]
COMPONENTS = ("speech", "audio", "visual", "chat")

# Defaults from the specification: 89/105, 11/105, 5/105. Chat is ClipBox's extra
# signal (Twitch only) and stays out of the total unless a weight is configured.
DEFAULT_WEIGHTS = {
    "speech": 0.8476190476190476,
    "audio": 0.10476190476190476,
    "visual": 0.047619047619047616,
    "chat": 0.0,
}


class Scores(BaseModel):
    """All scores of one highlight, 0..100. None = not available (never 0)."""
    humor: float = Field(ge=0, le=100)
    education: float = Field(ge=0, le=100)
    excitement: float = Field(ge=0, le=100)
    speech: float = Field(ge=0, le=100)
    audio: float | None = Field(default=None, ge=0, le=100)
    visual: float | None = Field(default=None, ge=0, le=100)
    chat: float | None = Field(default=None, ge=0, le=100)
    total: float = Field(ge=0, le=100)
    confidence: float = Field(ge=0, le=100)
    standalone_context: float = Field(ge=0, le=100)


class Highlight(BaseModel):
    """One entry of highlights.json (specification section 10, plus `weights`)."""
    id: str
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)
    duration_seconds: float
    primary_category: Category
    categories: list[Category]
    scores: Scores
    weights: dict[str, float]          # the weights actually applied, after renormalisation
    title: str
    description: str = ""
    reason: str = ""
    transcript: str = ""
    audio_events: list[str] = []

    @field_validator("end_ms")
    @classmethod
    def _end_after_start(cls, v: int, info):
        if "start_ms" in info.data and v <= info.data["start_ms"]:
            raise ValueError("end_ms must be greater than start_ms")
        return v


def weights_from(cfg: dict | None) -> dict[str, float]:
    """Configured weights (`scoring.weights` with speech_weight, audio_weight, ...) over the defaults."""
    raw = ((cfg or {}).get("scoring") or {}).get("weights") or {}
    out = dict(DEFAULT_WEIGHTS)
    for name in COMPONENTS:
        for key in (f"{name}_weight", name):
            if key in raw:
                out[name] = max(0.0, float(raw[key]))
                break
    return out


def speech_score(humor: float, education: float, excitement: float) -> float:
    """The spoken content is as strong as its strongest category."""
    return max(humor, education, excitement)


def total_score(components: dict[str, float | None], weights: dict[str, float] | None = None,
                *, visual_never_lowers: bool = False) -> tuple[float | None, dict[str, float]]:
    """Weighted total and the weights that were applied.

    components: speech / audio / visual / chat → 0..100 or None.
    Returns (None, {}) when nothing with a positive weight is available.
    visual_never_lowers: drop the visual component for this highlight when
    counting it would reduce the total (an unremarkable picture must not
    devalue what was said).
    """
    weights = weights or DEFAULT_WEIGHTS

    def calc(names: list[str]) -> tuple[float | None, dict[str, float]]:
        s = sum(weights[n] for n in names)
        if s <= 0:
            return None, {}
        applied = {n: weights[n] / s for n in names}
        return sum(float(components[n]) * w for n, w in applied.items()), applied

    present = [n for n in COMPONENTS if components.get(n) is not None and weights.get(n, 0.0) > 0]
    total, applied = calc(present)
    if visual_never_lowers and "visual" in present and len(present) > 1:
        t2, a2 = calc([n for n in present if n != "visual"])
        if t2 is not None and total is not None and t2 > total:
            total, applied = t2, a2
    if total is None:
        return None, {}
    return round(total, 2), {n: round(w, 6) for n, w in applied.items()}


def categories_of(humor: float, education: float, excitement: float,
                  threshold: float = 60.0) -> tuple[Category, list[Category]]:
    """Primary category (highest score) and every category at or above the threshold."""
    vals: dict[Category, float] = {"humor": humor, "education": education, "excitement": excitement}
    primary = max(vals, key=lambda k: vals[k])
    cats = [c for c in sorted(vals, key=lambda k: -vals[k]) if vals[c] >= threshold]
    return primary, cats or [primary]


def build_highlight(
    *, index: int, start: float, end: float, humor: float, education: float, excitement: float,
    confidence: float, standalone_context: float, audio: float | None = None,
    visual: float | None = None, chat: float | None = None, title: str, description: str = "",
    reason: str = "", transcript: str = "", audio_events: list[str] | None = None,
    weights: dict[str, float] | None = None, visual_never_lowers: bool = False,
) -> Highlight:
    """Assemble one validated highlight; start/end in seconds from the start of the video."""
    speech = speech_score(humor, education, excitement)
    total, applied = total_score({"speech": speech, "audio": audio, "visual": visual, "chat": chat},
                                 weights, visual_never_lowers=visual_never_lowers)
    primary, cats = categories_of(humor, education, excitement)
    start_ms, end_ms = int(round(start * 1000)), int(round(end * 1000))
    return Highlight(
        id=f"highlight_{index:04d}", start_ms=start_ms, end_ms=end_ms,
        duration_seconds=round((end_ms - start_ms) / 1000, 2),
        primary_category=primary, categories=cats,
        scores=Scores(humor=humor, education=education, excitement=excitement, speech=speech,
                      audio=audio, visual=visual, chat=chat, total=total or 0.0,
                      confidence=confidence, standalone_context=standalone_context),
        weights=applied, title=title, description=description, reason=reason,
        transcript=transcript, audio_events=audio_events or [],
    )


def select(highlights: list[Highlight], *, minimum_score: float = 70.0, min_confidence: float = 0.0,
           min_standalone: float = 0.0, max_count: int | None = None) -> list[Highlight]:
    """Highlights that pass the thresholds, best first, ids renumbered in that order.

    Equal totals are ordered by standalone context, then confidence, then time.
    max_count keeps only the best N (None or 0 = no limit)."""
    kept = [h for h in highlights
            if h.scores.total >= minimum_score and h.scores.confidence >= min_confidence
            and h.scores.standalone_context >= min_standalone]
    kept.sort(key=lambda h: (-h.scores.total, -h.scores.standalone_context, -h.scores.confidence, h.start_ms))
    if max_count:
        kept = kept[:max_count]
    return [h.model_copy(update={"id": f"highlight_{i:04d}"}) for i, h in enumerate(kept, 1)]
