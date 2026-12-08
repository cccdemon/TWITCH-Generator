"""Autocut: find what can be cut out of a clip without losing content.

Three kinds of cut, each a time range in the clip's own time base (VOD seconds):

    pause   silence longer than `max_pause`; `keep_pause` of it stays so the cut breathes.
            A stretch without words but with sound (game, laughter, music) is only offered.
    filler  a hesitation sound standing on its own ("äh", "ähm", "hm")
    repeat  a word or a short phrase said twice in a row ("ich ich", "das ist das ist"):
            the first take goes, the second stays

Sources: the transcript's word timestamps (what was said, and where) and, for pauses,
the silences ffmpeg measures in the audio (`silences`). Word times from Whisper are
good to roughly a tenth of a second, measured silence is exact, so a measured silence
is cut closer to the speech than a gap that only the word times show.

Limits worth knowing: Whisper tends to leave hesitations and stutters out of the
transcript, so `filler` and `repeat` find only what it wrote down. Every cut carries
`on`: False marks a find that is probably meant (an emphasis like "sehr, sehr gut")
and is offered, not applied.

Pure logic: no ffmpeg, no model. `measure_silence` (ffmpeg) lives in clip.py.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass

from .models import TranscriptSegment

DEFAULTS = {
    "max_pause": 0.6,       # s: a silence longer than this is shortened
    "keep_pause": 0.25,     # s: what is left of a shortened silence
    "word_margin": 0.12,    # s kept on each side when a pause is only known from word times
    "min_cut": 0.15,        # s: shorter cuts are not worth a jump
    "max_phrase": 4,        # words: longest repeated phrase that is looked for
    "pauses": True,
    "fillers": True,
    "repeats": True,
}

FILLERS = {"äh", "ähm", "äähm", "ääh", "öh", "öhm", "eh", "ehm", "hm", "hmm", "mh", "mhm", "uh", "uhm", "um", "er", "erm"}
# "er" is a German pronoun as well: only a filler when the transcript sets it apart ("er, ..." / "Er...")
_AMBIGUOUS_FILLERS = {"er", "eh", "um"}
# said twice on purpose more often than by accident
EMPHASIS = {"sehr", "ganz", "so", "viel", "viele", "immer", "nie", "ja", "nein", "doch", "bitte", "danke", "na",
            "oh", "ah", "ha", "haha", "hey", "wow", "boah", "komm", "los", "go", "no", "yes", "very", "really",
            "lange", "weit", "schnell", "gut", "nee", "ne", "jo", "okay", "ok", "hallo", "tschüss", "ciao", "bye"}


@dataclass
class Cut:
    start: float
    end: float
    kind: str            # pause | filler | repeat
    text: str            # what the list shows: the words removed, or the length of the pause
    on: bool = True      # applied by default

    @property
    def length(self) -> float:
        return self.end - self.start

    def to_dict(self) -> dict:
        d = asdict(self)
        d["start"], d["end"] = round(self.start, 3), round(self.end, 3)
        return d


@dataclass
class Word:
    start: float
    end: float
    raw: str

    @property
    def norm(self) -> str:
        return re.sub(r"[^\wäöüß]+", "", self.raw.lower(), flags=re.UNICODE)


def options(overrides: dict | None = None) -> dict:
    o = dict(DEFAULTS)
    for k, v in (overrides or {}).items():
        if k in o and v is not None:
            o[k] = type(DEFAULTS[k])(v)
    o["max_pause"] = max(0.2, min(5.0, o["max_pause"]))
    o["keep_pause"] = max(0.0, min(o["max_pause"], o["keep_pause"]))
    return o


def words_in(segments: list[TranscriptSegment], start: float, end: float) -> tuple[list[Word], bool]:
    """Words whose middle lies in the range, in order. The flag says whether real word
    timestamps were available; without them each segment counts as one unit (pauses
    between segments can still be found, repeats and fillers cannot)."""
    out, timed = [], False
    for seg in segments:
        if seg.end <= start or seg.start >= end:
            continue
        if seg.words:
            timed = True
            for w in seg.words:
                try:
                    a, b, t = float(w[0]), float(w[1]), str(w[2]).strip()
                except (TypeError, ValueError, IndexError):
                    continue
                if t and b > a and start <= (a + b) / 2 <= end:
                    out.append(Word(a, b, t))
        elif start <= (seg.start + seg.end) / 2 <= end:
            out.append(Word(seg.start, seg.end, seg.text.strip()))
    out.sort(key=lambda w: w.start)
    return out, timed


def _pauses(words: list[Word], start: float, end: float, silences: list[tuple[float, float]] | None, o: dict
            ) -> list[Cut]:
    keep, cuts = o["keep_pause"], []
    # measured silence: exact, keep half of `keep_pause` on each side
    measured = []
    for a, b in silences or []:
        a, b = max(a, start), min(b, end)
        if b - a > o["max_pause"]:
            # at the very start / end of the clip nothing has to stay on the outer side
            ca = a if a <= start + 0.02 else a + keep / 2
            cb = b if b >= end - 0.02 else b - keep / 2
            if cb - ca >= o["min_cut"]:
                measured.append((ca, cb))
                cuts.append(Cut(ca, cb, "pause", f"{b - a:.1f} s Stille"))
    # gaps between words that no measurement covers (music or noise under the speech)
    edges = [(start, start)] + [(w.start, w.end) for w in words] + [(end, end)]
    for (_, prev_end), (next_start, _) in zip(edges, edges[1:]):
        gap = next_start - prev_end
        if gap <= o["max_pause"]:
            continue
        ca, cb = prev_end + max(o["word_margin"], keep / 2), next_start - max(o["word_margin"], keep / 2)
        if prev_end <= start + 1e-6:
            ca = start
        if next_start >= end - 1e-6:
            cb = end
        if cb - ca < o["min_cut"] or any(a < cb and ca < b for a, b in measured):
            continue
        # measured and not silent: something is audible there (game, laughter, music).
        # That may be the point of the clip, so it is offered, not applied.
        audible = silences is not None
        cuts.append(Cut(ca, cb, "pause", f"{gap:.1f} s ohne Sprache" + (", aber mit Ton" if audible else ""),
                        on=not audible))
    return cuts


def _fillers(words: list[Word], o: dict) -> list[Cut]:
    cuts = []
    for i, w in enumerate(words):
        n = w.norm
        if n not in FILLERS:
            continue
        if n in _AMBIGUOUS_FILLERS and not re.search(r"[,.…]|\.\.\.$", w.raw):
            continue
        # take the silence around it along, up to the neighbouring words
        a = (words[i - 1].end + w.start) / 2 if i else w.start
        b = words[i + 1].start if i + 1 < len(words) else w.end
        if b - a >= o["min_cut"]:
            cuts.append(Cut(a, b, "filler", w.raw.strip(" ,.…")))
    return cuts


def _repeats(words: list[Word], o: dict) -> list[Cut]:
    cuts, i, norms = [], 0, [w.norm for w in words]
    while i < len(words):
        hit = None
        for n in range(min(o["max_phrase"], (len(words) - i) // 2), 0, -1):
            a, b = norms[i:i + n], norms[i + n:i + 2 * n]
            if a == b and all(a) and not all(x in FILLERS for x in a):
                hit = n
                break
        if not hit:
            i += 1
            continue
        first, second = words[i:i + hit], words[i + hit]
        text = " ".join(w.raw for w in first)
        # numbers and one-word emphasis are usually meant; a phrase said twice rarely is
        meant = hit == 1 and (norms[i] in EMPHASIS or norms[i].isdigit() or len(norms[i]) == 1)
        if second.start - first[0].start >= o["min_cut"]:
            cuts.append(Cut(first[0].start, second.start, "repeat", text, on=not meant))
        i += hit          # the second take may itself be repeated ("ich ich ich")
    return cuts


def merge(cuts: list[Cut], start: float, end: float) -> list[Cut]:
    """Clip to the range, sort, and join overlapping cuts (the first one's kind and text stay)."""
    out: list[Cut] = []
    for c in sorted((c for c in cuts if c.end > start and c.start < end), key=lambda c: (c.start, c.end)):
        c = Cut(max(c.start, start), min(c.end, end), c.kind, c.text, c.on)
        if out and c.start <= out[-1].end + 0.02 and c.on == out[-1].on:
            out[-1] = Cut(out[-1].start, max(out[-1].end, c.end), out[-1].kind,
                          out[-1].text if c.end <= out[-1].end else f"{out[-1].text} + {c.text}", c.on)
        elif out and c.start < out[-1].end:
            c = Cut(out[-1].end, c.end, c.kind, c.text, c.on)       # differing default: no overlap
            if c.length > 0.02:
                out.append(c)
        else:
            out.append(c)
    return out


def analyze(segments: list[TranscriptSegment], start: float, end: float, *,
            silences: list[tuple[float, float]] | None = None, opts: dict | None = None) -> dict:
    """All finds for the range [start, end] and what applying the default ones saves."""
    o = options(opts)
    words, timed = words_in(segments, start, end)
    cuts: list[Cut] = []
    if o["pauses"]:
        cuts += _pauses(words, start, end, silences, o)
    if timed and o["fillers"]:
        cuts += _fillers(words, o)
    if timed and o["repeats"]:
        cuts += _repeats(words, o)
    cuts = merge(cuts, start, end)
    return {"cuts": [c.to_dict() for c in cuts], "summary": summary(cuts, start, end),
            "words": timed, "word_count": len(words) if timed else 0, "silence_measured": silences is not None,
            "options": o}


def summary(cuts: list[Cut] | list[dict], start: float, end: float) -> dict:
    rows = [c if isinstance(c, dict) else c.to_dict() for c in cuts]
    on = [c for c in rows if c.get("on", True)]
    saved = sum(c["end"] - c["start"] for c in on)
    before = end - start
    return {"before": round(before, 2), "after": round(before - saved, 2), "saved": round(saved, 2),
            "count": len(on), "offered": len(rows) - len(on),
            "by_kind": {k: sum(1 for c in on if c["kind"] == k) for k in ("pause", "filler", "repeat")}}


def keep_ranges(start: float, end: float, cuts: list) -> list[tuple[float, float]]:
    """What stays of [start, end] once the cuts ([a, b] pairs or dicts) are removed."""
    spans = sorted((float(c["start"]), float(c["end"])) if isinstance(c, dict) else (float(c[0]), float(c[1]))
                   for c in cuts)
    out, pos = [], start
    for a, b in spans:
        a, b = max(a, start), min(b, end)
        if b <= a:
            continue
        if a - pos > 0.04:              # a kept piece shorter than a frame is not worth an edit
            out.append((round(pos, 3), round(a, 3)))
        pos = max(pos, b)
    if end - pos > 0.04:
        out.append((round(pos, 3), round(end, 3)))
    return out


def validate(cuts, start: float, end: float) -> list[list[float]]:
    """Cuts as sent by the client → sorted, clipped, non-overlapping [a, b] pairs. Raises ValueError."""
    if cuts in (None, []):
        return []
    if not isinstance(cuts, list) or len(cuts) > 500:
        raise ValueError("Autocut: Schnittliste ungültig")
    spans = []
    for c in cuts:
        try:
            a, b = (float(c["start"]), float(c["end"])) if isinstance(c, dict) else (float(c[0]), float(c[1]))
        except (KeyError, TypeError, ValueError, IndexError):
            raise ValueError("Autocut: Schnitt ohne Anfang/Ende")
        a, b = max(a, start), min(b, end)
        if b - a >= 0.02:
            spans.append([a, b])
    spans.sort()
    out: list[list[float]] = []
    for a, b in spans:
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([round(a, 3), round(b, 3)])
    return out
