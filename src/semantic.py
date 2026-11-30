"""Semantic analysis of the highlight engine: transcript → scored highlights.

Three steps, each on the spoken word:

1. windows   The transcript is read in overlapping windows (180 s / 60 s overlap).
             Per window the model names at most a few coherent passages and scores
             them per category (humor, education, excitement). Cached per window in
             semantic.json, so an interrupted run resumes at the next window.
2. merge     Overlapping passages from neighbouring windows become one candidate.
3. rate      One call sees all candidates side by side and gives the final scores on
             one shared scale, corrects the boundaries and writes title and
             description. Window scores are not comparable with each other (measured:
             the model scores every window on its own scale); these are.

The model never computes a total. `assemble()` hands its category scores to
src/scoring.py, which derives speech score, total and the selection.

Everything the model returns is validated (pydantic); a passage whose timestamps
lie outside the text it was shown is discarded, never repaired by guessing.
"""
from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from . import llm, scoring
from .llm import TextPart
from .models import Moment, TranscriptSegment
from .refine import context_text, snap_to_segments
from .signals import Signal, max_in

PROMPT_VERSION = 2          # part of the cache key: bump when a prompt changes
_LEGACY_CATEGORY = {"humor": "funny", "education": "interesting", "excitement": "exciting"}


class Candidate(BaseModel):
    """A passage with the model's category scores (0..100). Seconds from the start of the video."""
    start: float
    end: float
    humor: int = Field(ge=0, le=100)
    education: int = Field(ge=0, le=100)
    excitement: int = Field(ge=0, le=100)
    confidence: int = Field(ge=0, le=100)
    standalone_context: int = Field(ge=0, le=100)
    title: str
    description: str = ""
    reason: str = ""

    @property
    def speech(self) -> float:
        return scoring.speech_score(self.humor, self.education, self.excitement)


# ------------------------------------------------------------------ settings ----
def settings(cfg: dict | None) -> dict:
    cfg = cfg or {}
    s, c = cfg.get("semantic_analysis") or {}, cfg.get("clips") or {}
    return {
        "window": float(s.get("window_seconds", 180)),
        "overlap": float(s.get("overlap_seconds", 60)),
        "max_per_window": int(s.get("max_candidates_per_window", 3)),
        "max_tokens": int(s.get("max_tokens", 1200)),
        "max_candidates": int(s.get("max_candidates", 40)),
        "context_pad": float(s.get("context_pad_seconds", 15)),
        "min_len": float(c.get("min_duration_seconds", 15)),
        "max_len": float(c.get("max_duration_seconds", 180)),
        "minimum_score": float(c.get("minimum_score", 70)),
        "max_count": int(c.get("max_count", 0) or 0),
        "pre_roll": float(c.get("pre_roll_seconds", 2)),
        "post_roll": float(c.get("post_roll_seconds", 3)),
    }


def _score_props() -> dict:
    return {k: {"type": "integer", "minimum": 0, "maximum": 100}
            for k in ("humor", "education", "excitement", "confidence", "standalone_context")}


def _window_schema(max_items: int) -> dict:
    props = {"start": {"type": "number"}, "end": {"type": "number"}, **_score_props(),
             "title": {"type": "string"}, "reason": {"type": "string"}}
    return {"type": "object", "required": ["passages"], "properties": {"passages": {
        "type": "array", "maxItems": max_items,
        "items": {"type": "object", "properties": props, "required": list(props)}}}}


def _rate_schema(n: int) -> dict:
    props = {"index": {"type": "integer", "minimum": 0, "maximum": max(0, n - 1)},
             "start": {"type": "number"}, "end": {"type": "number"}, **_score_props(),
             "title": {"type": "string"}, "description": {"type": "string"}, "reason": {"type": "string"}}
    return {"type": "object", "required": ["ratings"], "properties": {"ratings": {
        "type": "array", "maxItems": n,
        "items": {"type": "object", "properties": props, "required": list(props)}}}}


_SCALE = (
    "Skala für jede Bewertung (0 bis 100), streng anwenden:\n"
    "  90-100  außergewöhnlich: würde auch Fremde sofort fesseln\n"
    "  70-89   klar clip-würdig, Pointe oder Erkenntnis ist im Abschnitt enthalten\n"
    "  40-69   nett, aber mild oder nur mit Vorwissen verständlich\n"
    "  0-39    Füllmaterial, Smalltalk, abgebrochene Gedanken\n"
    "humor = Pointe, Ironie, Sarkasmus, Situationskomik, schlagfertige Antwort.\n"
    "education = zusammenhängende Erklärung, Problemlösung, Hintergrundwissen, Erfahrungsbericht.\n"
    "excitement = Spannung, Überraschung, Konflikt, starke emotionale Reaktion.\n"
    "confidence = wie sicher du dir bei dieser Bewertung bist.\n"
    "standalone_context = wie gut jemand den Abschnitt versteht, der den Rest des Videos nicht kennt.\n"
)


def _window_system(s: dict) -> str:
    return (
        "Du liest einen Ausschnitt aus dem maschinell erzeugten Transkript eines Streams oder Videos "
        "(Zeilen: [Start-Ende in Sekunden] Text; Erkennungsfehler sind möglich).\n"
        "Aufgabe: Finde zusammenhängende Gesprächsabschnitte, die als eigenständiger Clip funktionieren. "
        "Ein Abschnitt umfasst mehrere aufeinanderfolgende Zeilen: Aufbau UND Auflösung, Frage UND Antwort, "
        "die ganze Erklärung. Einzelne Sätze oder Ausrufe sind keine Abschnitte.\n"
        f"Regeln:\n- Jeder Abschnitt dauert zwischen {s['min_len']:.0f} und {s['max_len']:.0f} Sekunden.\n"
        f"- Höchstens {s['max_per_window']} Abschnitte, die besten zuerst. Die meisten Ausschnitte enthalten "
        "nichts Clip-würdiges: dann eine leere Liste.\n"
        "- start und end sind Zeitstempel, die im Ausschnitt stehen: start = Beginn der ersten Zeile des "
        "Abschnitts, end = Ende der letzten.\n"
        "- Erfinde nichts. Bewerte nur, was im Text steht.\n"
        "- title (kurz) und reason (ein Satz: worin liegt die Pointe, die Erkenntnis oder die Spannung) "
        "in der Sprache des Transkripts.\n" + _SCALE
    )


def _rate_system(s: dict) -> str:
    return (
        "Du bist die Schlussredaktion für Highlight-Clips. Du bekommst nummerierte Kandidaten aus EINEM "
        "Video, jeweils mit Transkript und etwas Kontext davor und danach. Ein erster Durchgang hat sie "
        "einzeln und zu großzügig bewertet. Bewerte jetzt alle auf derselben Skala gegeneinander.\n"
        "Für jeden Kandidaten, der einen Clip trägt, gib einen Eintrag zurück. Kandidaten ohne Pointe, ohne "
        "Erkenntnis oder ohne verständlichen Zusammenhang lässt du weg.\n"
        "Schnittgrenzen: start am Anfang des Satzes, der den Abschnitt einleitet (nötige Vorgeschichte "
        "mitnehmen), end nach der Pointe, der Antwort oder der Reaktion darauf. Nie mitten im Satz. "
        f"Dauer {s['min_len']:.0f} bis {s['max_len']:.0f} Sekunden; lieber vollständig als kurz. "
        "Verwende nur Zeitstempel aus dem gezeigten Transkript.\n"
        "title: kurz und konkret. description: ein Satz, was passiert. reason: ein Satz, warum es trägt. "
        "Alles in der Sprache des Transkripts. Erfinde nichts.\n" + _SCALE +
        # Measured 2026-11-30: without this the model gave 80 or 90 to 31 of 34 candidates.
        "Vergleiche streng. Gewöhnlicher Stream-Inhalt (nette Unterhaltung, solide Erklärung ohne Aha-Moment) "
        "liegt bei 40 bis 60. Werte ab 70 sind die Ausnahme: höchstens etwa jeder dritte Kandidat. "
        "Werte ab 85 nur für die ein bis drei besten Stellen des ganzen Videos. "
        "Vergib unterschiedliche Werte, keine Zehnerschritte aus Gewohnheit: zwei Kandidaten sind fast nie "
        "genau gleich gut. Spielfiguren, Zwischensequenzen oder eingespielte Videos, die im Transkript wie "
        "Sprache aussehen, sind kein Gesprächsinhalt: niedrig bewerten.\n"
    )


# ------------------------------------------------------------------- windows ----
def windows(segments: list[TranscriptSegment], window: float, overlap: float
            ) -> list[tuple[float, float, list[TranscriptSegment]]]:
    """Overlapping time windows over the transcript; windows without speech are skipped."""
    if not segments:
        return []
    step = max(1.0, window - overlap)
    out, t, last = [], segments[0].start, segments[-1].end
    while t < last:
        part = [s for s in segments if s.end > t and s.start < t + window]
        if part:
            out.append((round(t, 2), round(t + window, 2), part))
        t += step
    return out


def _render(part: list[TranscriptSegment]) -> str:
    return "\n".join(f"[{s.start:.1f}-{s.end:.1f}] {s.text}" for s in part)


def _clean(raw: dict, lo: float, hi: float, segments: list[TranscriptSegment], s: dict,
           tolerance: float = 2.5) -> Candidate | None:
    """Validate one model entry against the text it was shown. None = discard."""
    try:
        c = Candidate(**{k: raw.get(k) for k in Candidate.model_fields if k in raw})
    except (ValidationError, TypeError):
        return None
    if c.end <= c.start or c.start < lo - tolerance or c.end > hi + tolerance:
        return None            # timestamps outside the shown text: invented
    start, end = snap_to_segments(c.start, c.end, segments, tolerance=tolerance,
                                  min_len=s["min_len"], max_len=s["max_len"])
    return c.model_copy(update={"start": start, "end": end, "title": c.title.strip()[:120]})


def _cache_params(cfg: dict, s: dict) -> dict:
    return {"prompt": PROMPT_VERSION, "model": llm.model_for("analyze", cfg, "claude"),
            "window": s["window"], "overlap": s["overlap"], "max_per_window": s["max_per_window"],
            "min_len": s["min_len"], "max_len": s["max_len"]}


def analyze_windows(segments: list[TranscriptSegment], cfg: dict, cache: Path | None = None, *,
                    meter=None, log=print) -> list[Candidate]:
    """Step 1. Returns every valid passage of every window (unmerged)."""
    s = settings(cfg)
    params = _cache_params(cfg, s)
    done: dict[str, list[dict]] = {}
    if cache and cache.exists():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if data.get("params") == params:
                done = data.get("windows") or {}
        except (OSError, ValueError):
            pass

    wins = windows(segments, s["window"], s["overlap"])
    schema, system = _window_schema(s["max_per_window"]), _window_system(s)
    model = (cfg.get("analyze") or {}).get("model", "claude-sonnet-4-6")
    failed = discarded = 0
    for i, (lo, hi, part) in enumerate(wins):
        key = f"{lo:.2f}"
        if key in done:
            continue
        try:
            data = llm.structured(role="analyze", model=model, max_tokens=s["max_tokens"], system=system,
                                  content=[TextPart("Ausschnitt:\n\n" + _render(part))],
                                  schema=schema, tool_name="report_passages",
                                  tool_description="Report the clip-worthy passages of this transcript window.",
                                  cfg=cfg, meter=meter, log=log)
        except llm.LLMError as e:
            failed += 1
            log(f"[yellow]semantic: window {i + 1}/{len(wins)} skipped ({e})")
            if failed > max(3, len(wins) // 4):
                raise
            continue
        kept = []
        for raw in (data.get("passages") or [])[: s["max_per_window"]]:
            c = _clean(raw, lo, hi, part, s) if isinstance(raw, dict) else None
            if c is None:
                discarded += 1
            else:
                kept.append(c.model_dump())
        done[key] = kept
        if cache and (i % 10 == 9 or i == len(wins) - 1):
            cache.write_text(json.dumps({"params": params, "windows": done}, ensure_ascii=False), encoding="utf-8")
            log(f"  semantic: window {i + 1}/{len(wins)}, {sum(len(v) for v in done.values())} passages so far")
    if cache:
        cache.write_text(json.dumps({"params": params, "windows": done}, ensure_ascii=False), encoding="utf-8")
    if discarded:
        log(f"  semantic: {discarded} passages discarded (invalid or timestamps outside the window)")
    return [Candidate(**c) for key in sorted(done, key=float) for c in done[key]]


# --------------------------------------------------------------------- merge ----
def _overlap(a: Candidate, b: Candidate) -> float:
    inter = max(0.0, min(a.end, b.end) - max(a.start, b.start))
    return inter / (min(a.end - a.start, b.end - b.start) or 1.0)


def merge(cands: list[Candidate], max_len: float, limit: int | None = None) -> list[Candidate]:
    """Step 2. Passages that overlap by at least half (of the shorter one) become one candidate.

    The stronger one keeps its texts; the span grows to the union when that still
    fits `max_len`; every score is the maximum of the two. Strongest first, cut to
    `limit`."""
    kept: list[Candidate] = []
    for c in sorted(cands, key=lambda c: (-c.speech, -c.standalone_context, c.start)):
        hit = next((k for k in kept if _overlap(c, k) >= 0.5), None)
        if hit is None:
            kept.append(c)
            continue
        upd = {f: max(getattr(hit, f), getattr(c, f))
               for f in ("humor", "education", "excitement", "confidence", "standalone_context")}
        lo, hi = min(hit.start, c.start), max(hit.end, c.end)
        if hi - lo <= max_len:
            upd.update(start=lo, end=hi)
        kept[kept.index(hit)] = hit.model_copy(update=upd)
    return kept[:limit] if limit else kept


# ---------------------------------------------------------------------- rate ----
def _fit_context(cands: list[Candidate], segments: list[TranscriptSegment], pad: float, budget_chars: int
                 ) -> tuple[list[Candidate], list[str]]:
    """Candidate blocks for the rating prompt; the weakest are dropped until it fits."""
    cands = list(cands)
    while True:
        blocks = [f"### Kandidat {i}\nAbschnitt: {c.start:.1f}-{c.end:.1f} s. Erste Einschätzung: {c.reason or c.title}\n"
                  f"Transkript mit Kontext:\n{context_text(segments, c.start, c.end, pad)}\n"
                  for i, c in enumerate(cands)]
        if sum(len(b) for b in blocks) <= budget_chars or len(cands) <= 1:
            return cands, blocks
        cands.pop()            # sorted strongest first


def rate(cands: list[Candidate], segments: list[TranscriptSegment], cfg: dict, *,
         meter=None, log=print) -> list[Candidate]:
    """Step 3. Final scores on one scale, corrected boundaries. On a model failure the
    candidates come back unchanged (their window scores stay, which is said in the log)."""
    if not cands:
        return []
    s = settings(cfg)
    ctx = 32768
    if llm.provider(cfg) == llm.PROVIDER_LLAMACPP:
        o = llm.llamacpp_cfg(cfg)
        ctx = int(o["ctx"].get("refine") or o["ctx"]["text"])
    elif llm.provider(cfg) == llm.PROVIDER_OLLAMA:
        ctx = int(llm.ollama_cfg(cfg)["num_ctx"]["text"])
    else:
        ctx = 150000
    answer_tokens = min(8000, 220 * len(cands) + 300)
    budget_chars = int((ctx * 0.9 - answer_tokens - 1200) * 3.0)
    cands, blocks = _fit_context(cands, segments, s["context_pad"], budget_chars)
    model = (cfg.get("refine") or {}).get("model") or (cfg.get("analyze") or {}).get("model", "claude-sonnet-4-6")
    try:
        data = llm.structured(role="refine", model=model, max_tokens=answer_tokens, system=_rate_system(s),
                              content=[TextPart("\n".join(blocks))], schema=_rate_schema(len(cands)),
                              tool_name="rate_candidates",
                              tool_description="Final rating and boundaries of the highlight candidates.",
                              cfg=cfg, meter=meter, log=log)
    except llm.LLMError as e:
        log(f"[yellow]semantic: rating failed ({e}) — keeping the per-window scores")
        return cands
    out: dict[int, Candidate] = {}
    for raw in data.get("ratings") or []:
        try:
            base = cands[int(raw["index"])]
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        # boundaries may move, but not away from the evidence
        lo, hi = base.start - s["context_pad"], base.end + s["context_pad"]
        c = _clean({**raw, "description": raw.get("description", "")}, lo, hi, segments, s)
        if c is not None and int(raw["index"]) not in out:
            out[int(raw["index"])] = c
    log(f"  semantic: rating kept {len(out)} of {len(cands)} candidates")
    return [out[i] for i in sorted(out)]


# ---------------------------------------------------------------- boundaries ----
def _spans(segments: list[TranscriptSegment]) -> list[tuple[float, float]]:
    """Every spoken unit as (start, end): words where the transcript has them, else the segment."""
    out: list[tuple[float, float]] = []
    for seg in segments:
        words = [(float(w[0]), float(w[1])) for w in (seg.words or []) if w[1] > w[0]]
        out.extend(words or [(seg.start, seg.end)])
    return out


def word_edges(start: float, end: float, segments: list[TranscriptSegment], slack: float = 0.05
               ) -> tuple[float, float]:
    """Tighten a passage onto its first and last word. Segment times include the breath
    before and the silence after; word times do not. Unchanged without word timestamps."""
    inside = [(a, b) for a, b in _spans(segments) if a >= start - slack and b <= end + slack]
    if not inside:
        return start, end
    return min(a for a, _ in inside), max(b for _, b in inside)


def with_roll(start: float, end: float, segments: list[TranscriptSegment], pre: float, post: float,
              max_len: float | None = None) -> tuple[float, float]:
    """Add lead-in and lead-out, but never into neighbouring speech: the roll stops at the
    end of the word before and at the start of the word after. Shortened (lead-out first)
    when the clip would exceed `max_len`."""
    spans = _spans(segments)
    before = [b for _, b in spans if b <= start + 1e-6]
    after = [a for a, _ in spans if a >= end - 1e-6]
    s = max(0.0, start - pre, max(before) if before else 0.0)
    e = min(end + post, min(after)) if after else end + post
    s, e = min(s, start), max(e, end)
    if max_len and e - s > max_len:
        over = (e - s) - max_len
        cut = min(over, e - end)
        e, over = e - cut, over - cut
        s += min(over, start - s)
    return round(s, 3), round(e, 3)


# ------------------------------------------------------------------ assemble ----
def audio_score(signal: Signal, start: float, end: float, cap: float) -> float | None:
    """Audio component from the loudness-burst signal (relative, 0..1). Loudness is
    dynamics only, so it is capped: `cap * 100` is the most it can reach until the
    event detector (laughter, cheering) exists. None when there is no audio signal."""
    if not signal:
        return None
    return round(100.0 * cap * max(0.0, min(1.0, max_in(signal, start, end))), 1)


def assemble(cands: list[Candidate], segments: list[TranscriptSegment], cfg: dict, *,
             audio: Signal | None = None, chat: Signal | None = None) -> list[scoring.Highlight]:
    """Candidates → validated highlights with deterministic totals, selected and ranked.

    Scores and transcript refer to the passage itself; start/end of the highlight are the
    cut: the passage on its word edges plus lead-in and lead-out (clips.pre_roll/post_roll)."""
    sc = (cfg or {}).get("scoring") or {}
    cap = float((sc.get("audio") or {}).get("dynamics_cap", 0.6))
    weights = scoring.weights_from(cfg)
    s = settings(cfg)
    out = []
    for i, c in enumerate(cands, 1):
        text = " ".join(seg.text.strip() for seg in segments if seg.end > c.start and seg.start < c.end)
        w0, w1 = word_edges(c.start, c.end, segments)
        cut0, cut1 = with_roll(w0, w1, segments, s["pre_roll"], s["post_roll"], s["max_len"])
        out.append(scoring.build_highlight(
            index=i, start=cut0, end=cut1, humor=c.humor, education=c.education,
            excitement=c.excitement, confidence=c.confidence, standalone_context=c.standalone_context,
            audio=audio_score(audio or [], c.start, c.end, cap),
            chat=round(100.0 * max_in(chat, c.start, c.end), 1) if chat else None,
            title=c.title, description=c.description, reason=c.reason, transcript=text,
            weights=weights, visual_never_lowers=bool(sc.get("visual_never_lowers", False))))
    return scoring.select(out, minimum_score=s["minimum_score"], max_count=s["max_count"],
                          min_confidence=float(sc.get("min_confidence", 0)),
                          min_standalone=float(sc.get("min_standalone_context", 0)))


def to_moments(highlights: list[scoring.Highlight]) -> list[Moment]:
    """The same highlights in the older Moment shape (clips page, post panel, renderer).
    The `highlight=` hint marks them as already padded (see clip.pads)."""
    out = []
    for h in highlights:
        sc = h.scores
        out.append(Moment(
            start=h.start_ms / 1000, end=h.end_ms / 1000,
            category=_LEGACY_CATEGORY[h.primary_category], score=round(sc.total / 100, 4),
            title=h.title[:80], reason=h.reason or h.description,
            audio_score=round((sc.audio or 0) / 100, 4), text_score=round(sc.speech / 100, 4),
            video_score=round((sc.visual or 0) / 100, 4), chat_score=round((sc.chat or 0) / 100, 4),
            hints=f"highlight={h.id}"))
    return out


ARCHIVE = "highlights_archive.json"


def save(highlights: list[scoring.Highlight], path: Path) -> None:
    """Write highlights.json (this run, in the specification's format) and add the run to
    the archive next to it. The archive keeps the highlights of every run, keyed by start
    in milliseconds, so a clip of an earlier run keeps its scores and reason when the
    video is processed again (ids are only unique within one run)."""
    rows = [h.model_dump() for h in highlights]
    apath = path.with_name(ARCHIVE)
    try:
        archive = json.loads(apath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        archive = {}
    if not isinstance(archive, dict):
        archive = {}
    try:        # a highlights.json written before the archive existed: take its run along
        for row in json.loads(path.read_text(encoding="utf-8")):
            archive.setdefault(str(row["start_ms"]), row)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    for row in rows:
        archive[str(row["start_ms"])] = row
    apath.write_text(json.dumps(archive, ensure_ascii=False, indent=2), encoding="utf-8")


def run(segments: list[TranscriptSegment], cfg: dict, work: Path, *, audio: Signal | None = None,
        chat: Signal | None = None, meter=None, log=print, on_stage=None) -> list[scoring.Highlight]:
    """All three steps plus scoring. Writes semantic.json (cache), candidates and highlights."""
    s = settings(cfg)
    passages = analyze_windows(segments, cfg, work / "semantic.json", meter=meter, log=log)
    cands = merge(passages, s["max_len"], s["max_candidates"])
    log(f"  semantic: {len(passages)} passages → {len(cands)} candidates after merging")
    llm.unload(cfg, "analyze")        # free the GPU before the larger-context rating model loads
    if on_stage:
        on_stage("refine")
    rated = rate(cands, segments, cfg, meter=meter, log=log)
    (work / "semantic_candidates.json").write_text(
        json.dumps({"merged": [c.model_dump() for c in cands], "rated": [c.model_dump() for c in rated]},
                   ensure_ascii=False, indent=2), encoding="utf-8")
    llm.unload(cfg, "refine")         # leave the GPU empty for whatever runs next
    highlights = assemble(rated, segments, cfg, audio=audio, chat=chat)
    save(highlights, work / "highlights.json")
    return highlights
