"""Phone posting: caption suggestion, platform limits, per-clip state (posts.json).

Pure logic, no web or ffmpeg imports at module level, so it is testable on its own.
The phone itself is driven by the separate clip-poster service (poster/), reached
through src/poster_client.py; the routes live in src/posting_web.py.

A pipeline clip is either rendered right away (clips/<name>.mp4) or, with
`clip.render: on_post`, delivered as a raw piece of the VOD (clips/raw/<name>.mp4 +
.json with its VOD seconds) that is rendered from the post panel once cut and
picture regions are chosen.

posts.json = {clip_name: {"trim": {"mode", "start", "end"} | None,
                          "caption": str | None, "ai_tags": [str] | None,
                          "posts": [{"id", "platforms", "dry_run", "run_at", "created", "status", ...}]}}
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
from pathlib import Path

MARGIN_S = 20.0
LIMITS = {"instagram": {"chars": 2200, "hashtags": 30}, "tiktok": {"chars": 4000, "hashtags": None}}
DEFAULT_TEMPLATE = "{title}\n\nLive: {twitch}\n\n{hashtags}"
ACTIVE = {"queued", "running"}

_LINK = re.compile(r"(?:https?://|www\.)\S+|\b[\w-]+\.(?:tv|com|de|gg|net|org|io)(?:/\S*)?")
_LABEL = {"instagram": "Instagram", "tiktok": "TikTok"}


# ------------------------------------------------------------------ caption
def normalize_tags(tags: list[str]) -> list[str]:
    out = []
    for t in tags:
        body = re.sub(r"[^\w]", "", str(t).lstrip("#"))
        if body:
            out.append("#" + body)
    return out


def merge_hashtags(fixed: list[str], ai: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for t in normalize_tags(fixed) + normalize_tags(ai):
        if t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out


def parse_fixed_tags(raw: str) -> list[str]:
    return normalize_tags([p for p in re.split(r"[\s,]+", raw or "") if p])


def build_caption(template: str, title: str, twitch: str, hashtags: list[str]) -> str:
    # Settings textareas submit CRLF; "\n" typed literally also means a line break.
    tpl = (template or DEFAULT_TEMPLATE).replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")
    if not (twitch or "").strip():
        tpl = "\n".join(line for line in tpl.split("\n") if "{twitch}" not in line)
    text = (tpl.replace("{title}", title or "")
               .replace("{twitch}", (twitch or "").strip())
               .replace("{hashtags}", " ".join(hashtags)))
    text = re.sub(r"[ \t]+\n", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def check_caption(caption: str) -> dict:
    chars = len(caption)
    tags = caption.count("#")
    res = {"chars": chars, "hashtags": tags, "links": len(_LINK.findall(caption)),
           "ok": {}, "errors": {}}
    for platform, lim in LIMITS.items():
        err = ""
        if chars > lim["chars"]:
            err = f"{_LABEL[platform]}: Text länger als {lim['chars']} Zeichen"
        elif lim["hashtags"] is not None and tags > lim["hashtags"]:
            err = f"{_LABEL[platform]}: mehr als {lim['hashtags']} Hashtags"
        res["ok"][platform] = not err
        if err:
            res["errors"][platform] = err
    return res


_HASHTAG_SCHEMA = {
    "type": "object",
    "properties": {"hashtags": {"type": "array", "items": {"type": "string"}, "maxItems": 5}},
    "required": ["hashtags"],
}
_HASHTAG_SYSTEM = (
    "Du schlägst Hashtags für einen kurzen Gaming-Clip (TikTok/Instagram Reels) vor. "
    "Gib 3 bis 5 passende, gängige Hashtags zurück, die zum Inhalt dieses Clips passen. "
    "Keine Hashtags wiederholen, die schon in der festen Liste stehen. Nur das Wort, ohne Erklärung."
)


def suggest_hashtags(title: str, category: str, transcript_excerpt: str, fixed: list[str],
                     cfg: dict, log=print) -> list[str]:
    """AI hashtags for one clip. Never raises: any failure → [] (fixed tags still apply)."""
    from . import llm, pricing

    try:
        meter = pricing.CostMeter()
        text = (f"Titel: {title}\nKategorie: {category}\nFeste Hashtags: {' '.join(fixed)}\n"
                f"Gesprochenes im Clip:\n{transcript_excerpt[:1500]}")
        # "analyze" role: on the local box that is the fast non-reasoning model
        # (qwen3:14b); "text"/"refine" would be gpt-oss with a 12k reasoning budget,
        # i.e. a minute of waiting every time the post panel opens.
        out = llm.structured(
            role="analyze", system=_HASHTAG_SYSTEM, content=[llm.TextPart(text)],
            schema=_HASHTAG_SCHEMA, tool_name="hashtags", cfg=cfg, meter=meter,
            max_tokens=300, model=(cfg.get("analyze") or {}).get("model"), log=log,
        )
        log(f"posting: hashtags for {title!r} (${meter.usd:.4f})")
        return normalize_tags(out.get("hashtags") or [])[:5]
    except Exception as e:  # noqa: BLE001 — a hashtag hint must never block posting
        log(f"posting: hashtag suggestion failed: {e}")
        return []


# -------------------------------------------------------------------- clips
def clip_kind(name: str, moments: dict[int, dict]) -> str:
    """"pipeline" if the clip maps to a moment (leading start second), else "edit"."""
    lead = name.split("_", 1)[0]
    # parts of a split clip are finished files of their own: shorten only, like editor clips
    if "_edit_" in name or not lead.isdigit() or re.search(r"_teil\d+\.mp4$", name):
        return "edit"
    return "pipeline" if int(lead) in moments else "edit"


# -------------------------------------------------------------------- store
_store_lock = threading.Lock()


def _empty() -> dict:
    return {"trim": None, "caption": None, "ai_tags": None, "posts": [], "cuts": None, "crops": None, "layers": None, "format": None}


def is_locked(entry: dict) -> bool:
    return any(p.get("status") in ACTIVE for p in entry.get("posts") or [])


class PostStore:
    def __init__(self, vod_dir: Path):
        self.path = Path(vod_dir) / "posts.json"

    def _load(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, data: dict) -> None:
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def all(self) -> dict:
        with _store_lock:
            return self._load()

    def get(self, clip: str) -> dict:
        with _store_lock:
            return {**_empty(), **(self._load().get(clip) or {})}

    def update(self, clip: str, **fields) -> dict:
        with _store_lock:
            data = self._load()
            entry = {**_empty(), **(data.get(clip) or {}), **fields}
            data[clip] = entry
            self._save(data)
            return entry

    def merge_posts(self, clip: str, updates: dict[int, dict]) -> dict:
        """Merge remote fields into post records by id, re-reading under the lock
        (a concurrent send/cancel must not be overwritten by a stale list)."""
        with _store_lock:
            data = self._load()
            entry = {**_empty(), **(data.get(clip) or {})}
            entry["posts"] = [{**p, **updates.get(p.get("id"), {})} for p in entry["posts"]]
            data[clip] = entry
            self._save(data)
            return entry

    def add_post(self, clip: str, rec: dict) -> None:
        with _store_lock:
            data = self._load()
            entry = {**_empty(), **(data.get(clip) or {})}
            entry["posts"] = list(entry["posts"]) + [rec]
            data[clip] = entry
            self._save(data)


# --------------------------------------------------------------------- trim
class LockedError(Exception):
    """A post of this clip is queued/running; the phone already has its copy."""


MIN_LEN_S = 1.0


def _vod_duration(vod_dir: Path) -> float | None:
    try:
        d = float(json.loads((vod_dir / "info.json").read_text(encoding="utf-8")).get("duration") or 0)
        return d or None
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


_duration_cache: dict[tuple[str, int, int], float | None] = {}


def _probed_duration(path: Path) -> float | None:
    """ffprobe of a multi-GB VOD takes ~2.5 s; remember it per (path, size, mtime)."""
    from . import clip as clip_stage

    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key not in _duration_cache:
        try:
            _duration_cache[key] = clip_stage.probe_duration(path)
        except Exception:  # noqa: BLE001 — unclamped is still usable
            _duration_cache[key] = None
    return _duration_cache[key]


def _source(vod_dir: Path) -> Path:
    return vod_dir / f"{vod_dir.name}.mp4"


def raw_path(vod_dir: Path, clip: str) -> Path:
    return Path(vod_dir) / "clips" / "raw" / clip


def raw_info(vod_dir: Path, clip: str) -> dict | None:
    """{"start", "end"} in VOD seconds of the clip's raw piece (render-at-post mode), or None."""
    p = raw_path(vod_dir, clip)
    if not p.is_file():
        return None
    try:
        d = json.loads(p.with_suffix(".json").read_text(encoding="utf-8"))
        start, end = float(d["start"]), float(d["end"])
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None
    return {"start": start, "end": end} if end > start else None


def is_rendered(vod_dir: Path, clip: str) -> bool:
    return (Path(vod_dir) / "clips" / clip).is_file()


def clip_exists(vod_dir: Path, clip: str) -> bool:
    return is_rendered(vod_dir, clip) or raw_info(vod_dir, clip) is not None


def _orig_window(moment: dict, cfg: dict) -> tuple[float, float]:
    from . import clip as clip_stage
    pad_start, pad_end = clip_stage.pads(cfg, moment)
    return max(0.0, float(moment["start"]) - pad_start), float(moment["end"]) + pad_end


def _moment(clip: str, moments: dict[int, dict]) -> dict:
    return moments[int(clip.split("_", 1)[0])]


def window(vod_dir: Path, clip: str, moments: dict[int, dict], cfg: dict) -> dict:
    """Current cut + draggable range for the timeline.

    mode "source": absolute VOD seconds, rendered from the clip's raw piece (the
    range is the piece) or, without one, from the source video (pipeline clip and
    source still on disk). mode "clip": seconds within the clip file, shorten only.
    `rendered` says whether the vertical clip file exists yet.
    """
    from . import clip as clip_stage

    vod_dir = Path(vod_dir)
    kind = clip_kind(clip, moments)
    raw = raw_info(vod_dir, clip) if kind == "pipeline" else None
    has_source = _source(vod_dir).exists()
    if kind == "pipeline" and (raw or has_source):
        o_start, o_end = _orig_window(_moment(clip, moments), cfg)
        entry = PostStore(vod_dir).get(clip)
        trim = entry["trim"]
        if trim and trim.get("mode") == "source":
            start, end = float(trim["start"]), float(trim["end"])
        else:
            start, end = o_start, o_end
        if raw:
            lo, hi = raw["start"], raw["end"]
            o_start, o_end = max(lo, o_start), min(hi, o_end)
            start, end = max(lo, start), min(hi, end)
        else:
            lo = max(0.0, start - MARGIN_S)
            hi = end + MARGIN_S
            dur = _vod_duration(vod_dir)
            if not dur:  # info.json from twitch.py carries no duration
                dur = _probed_duration(_source(vod_dir))
            if dur:
                hi = min(hi, dur)
        return {"kind": kind, "mode": "source", "source": has_source, "raw": bool(raw),
                "rendered": is_rendered(vod_dir, clip), "start": start, "end": end,
                "min": lo, "max": hi, "orig_start": o_start, "orig_end": o_end,
                "crop": entry.get("crop"),
                # autocut ranges the rendered clip was made with ([a, b] in VOD seconds)
                "cuts": (entry.get("cuts") or []) if is_rendered(vod_dir, clip) else [],
                # picture regions that take over inside the clip: [{"at": VOD second, ...crop}]
                "crops": entry.get("crops") or [],
                # extra sound tracks and overlays (assets.validate_layers), times in VOD seconds
                "layers": entry.get("layers"),
                # output shape: portrait 9:16 (shorts) or landscape 16:9 (long form)
                "format": entry.get("format") or "portrait"}
    length = clip_stage.probe_duration(vod_dir / "clips" / clip)
    return {"kind": kind, "mode": "clip", "source": has_source, "raw": False, "rendered": True,
            "start": 0.0, "end": length, "min": 0.0, "max": length, "orig_start": 0.0,
            "orig_end": length, "crop": None, "cuts": [], "crops": [], "layers": None, "format": "portrait"}


LAYOUTS = ("split", "crop")  # split: facecam top / game bottom; crop: game fills 9:16


def _box(b) -> dict:
    try:
        x, y, w, h = (float(b[k]) for k in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        raise ValueError("Bildausschnitt: Rahmen unvollständig")
    if not (0 <= x and 0 <= y and 0.02 <= w and 0.02 <= h and x + w <= 1.001 and y + h <= 1.001):
        raise ValueError("Bildausschnitt: Rahmen liegt außerhalb des Bildes")
    return {"x": x, "y": y, "w": w, "h": h}


def validate_crop(crop: dict) -> dict:
    """{"layout": "split"|"crop", "cam": box + "top": cell share (split only), "game": box}.

    Boxes are frame fractions; see regions.py for the shared spec."""
    if not isinstance(crop, dict) or crop.get("layout") not in LAYOUTS:
        raise ValueError("Bildausschnitt: Layout muss split oder crop sein")
    out = {"layout": crop["layout"], "game": _box(crop.get("game"))}
    if out["layout"] == "split":
        out["cam"] = _box(crop.get("cam"))
        # share of the output height for the facecam cell; older crops have none = halves
        try:
            out["top"] = round(max(0.15, min(0.75, float(crop.get("top", 0.5)))), 4)
        except (TypeError, ValueError):
            raise ValueError("Bildausschnitt: Aufteilung ungültig")
    return out


FORMATS = ("portrait", "landscape")


def frame_size(cfg: dict, fmt: str) -> tuple[int, int]:
    """Output size for a format: the configured portrait size (1080x1920), or the same
    numbers turned on their side for 16:9."""
    c = (cfg or {}).get("clip") or {}
    w, h = int(c.get("width", 1080)), int(c.get("height", 1920))
    short, long = min(w, h), max(w, h)
    return (long, short) if fmt == "landscape" else (short, long)


MAX_CROP_CHANGES = 24


def validate_crops(changes, start: float, end: float) -> list[dict]:
    """Region changes as sent by the client → sorted [{"at", ...validated crop}] inside the
    cut window. A change closer than 0.2 s to the start, the end or another change is
    refused: a region that is on screen for a few frames is a flicker, not a cut."""
    if changes in (None, []):
        return []
    if not isinstance(changes, list) or len(changes) > MAX_CROP_CHANGES:
        raise ValueError(f"Bildwechsel: höchstens {MAX_CROP_CHANGES} je Clip")
    out = []
    for c in changes:
        try:
            at = float(c["at"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Bildwechsel: Zeitmarke fehlt")
        out.append({"at": round(at, 3), **validate_crop(c)})
    out.sort(key=lambda c: c["at"])
    edges = [start] + [c["at"] for c in out] + [end]
    if any(b - a < 0.2 for a, b in zip(edges, edges[1:])):
        raise ValueError("Bildwechsel: Zeitmarken liegen zu dicht beieinander oder am Rand des Clips (mindestens 0,2 s)")
    return out


def _render_source(vod_dir: Path, clip: str, start: float, end: float, moments, cfg,
                   facecam, segments, crop: dict | None = None, cuts: list | None = None,
                   changes: list | None = None, layers: dict | None = None, fmt: str = "portrait",
                   keyframes: list | None = None) -> None:
    from . import autocut
    from . import clip as clip_stage

    from . import regions

    c = cfg.get("clip") or {}
    # no per-clip crop: the regions picked for the VOD (or the saved default), so a
    # re-cut or reset looks like the pipeline's own render
    crop = crop or regions.resolve(vod_dir, c.get("layout", "split"))
    layout = crop["layout"] if crop else c.get("layout", "split")
    # the raw piece is a stream copy of the VOD, so rendering from it loses nothing
    # and still works after the VOD itself was freed
    raw = raw_info(vod_dir, clip)
    use_raw = bool(raw) and raw["start"] - 0.01 <= start and end <= raw["end"] + 0.01
    clip_stage.render_custom(
        raw_path(vod_dir, clip) if use_raw else _source(vod_dir), vod_dir / "clips" / clip,
        start=start, duration=end - start,
        seek=(start - raw["start"]) if use_raw else None,
        width=frame_size(cfg, fmt)[0], height=frame_size(cfg, fmt)[1],
        layout=layout, facecam=(crop.get("cam") if crop else facecam),
        game=(crop["game"] if crop else None),
        top=(crop.get("top", 0.5) if crop else 0.5),
        segments=segments, burn_subtitles=bool(c.get("burn_subtitles", False)),
        title=_moment(clip, moments).get("title", ""),
        keep=autocut.keep_ranges(start, end, cuts) if cuts else None,
        changes=changes or None,
        layers=layers or None,
        keyframes=keyframes or None,
    )


def apply_trim(vod_dir: Path, clip: str, start: float, end: float, moments: dict[int, dict],
               cfg: dict, facecam: dict | None, segments, crop: dict | None = None,
               cuts: list | None = None, crops: list | None = None, layers: dict | None = None,
               fmt: str | None = None) -> dict:
    from . import assets, autocut
    from . import clip as clip_stage

    vod_dir = Path(vod_dir)
    if crop is not None:
        crop = validate_crop(crop)
    store = PostStore(vod_dir)
    if is_locked(store.get(clip)):
        raise LockedError("erst Post abbrechen")
    w = window(vod_dir, clip, moments, cfg)
    start, end = float(start), float(end)
    if end - start < MIN_LEN_S:
        raise ValueError(f"Clip muss mindestens {MIN_LEN_S:g} s lang sein")
    if start < w["min"] - 0.01 or end > w["max"] + 0.01:
        raise ValueError("Schnitt außerhalb des verfügbaren Bereichs")
    if crop is not None and w["mode"] != "source":
        raise ValueError("Bildausschnitt geht nur, solange das Original-VOD da ist")
    cuts = autocut.validate(cuts, start, end)
    if cuts and w["mode"] != "source":
        raise ValueError("Autocut geht nur, solange Rohstück oder Original-Video da sind")
    if cuts and sum(b - a for a, b in autocut.keep_ranges(start, end, cuts)) < MIN_LEN_S:
        raise ValueError(f"Nach dem Autocut bleibt weniger als {MIN_LEN_S:g} s übrig")
    crops = validate_crops(crops, start, end)
    if crops and w["mode"] != "source":
        raise ValueError("Bildwechsel gehen nur, solange Rohstück oder Original-Video da sind")
    if fmt not in (None, *FORMATS):
        raise ValueError("Format muss portrait oder landscape sein")
    fmt = fmt or store.get(clip).get("format") or "portrait"
    if fmt != "portrait" and w["mode"] != "source":
        raise ValueError("Das Format lässt sich nur ändern, solange Rohstück oder Original-Video da sind")
    layers = assets.validate_layers(layers, start, end)
    if layers and w["mode"] != "source":
        raise ValueError("Tonspuren und Overlays gehen nur, solange Rohstück oder Original-Video da sind")
    if w["mode"] == "source":
        crop = crop or store.get(clip).get("crop")
        if crops and not crop:
            raise ValueError("Bildwechsel brauchen einen Bildausschnitt für den Anfang des Clips")
        _render_source(vod_dir, clip, start, end, moments, cfg, facecam, segments, crop, cuts, crops, layers, fmt)
        store.update(clip, trim={"mode": "source", "start": start, "end": end}, crop=crop, cuts=cuts or None,
                     crops=crops or None, layers=layers, format=fmt)
    else:
        path = vod_dir / "clips" / clip
        backup = vod_dir / "clips" / ".orig" / clip
        if not backup.exists():
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, backup)
        clip_stage.trim_clip(path, path, start, end)
        store.update(clip, trim=None)
    return window(vod_dir, clip, moments, cfg)


# ------------------------------------------------------------- split in parts
PART_MIN_S = 5.0          # a last part shorter than this is not worth a post of its own


def split_points(total: float, max_len: float, edges: list[float]) -> list[float]:
    """Where a clip of `total` seconds is cut so that no part is longer than `max_len`.
    Prefers the last sentence end (`edges`, seconds in the finished clip) in the final
    40 % of each part; without one the part is simply full length."""
    points, pos = [], 0.0
    while total - pos > max_len + 1e-6:
        limit = pos + max_len
        near = [e for e in edges if pos + max_len * 0.6 <= e <= limit and total - e >= PART_MIN_S]
        cut = max(near) if near else min(limit, total - PART_MIN_S)
        if cut - pos < 1.0:
            break
        points.append(round(cut, 3))
        pos = cut
    return points


def part_caption(caption: str, i: int, n: int) -> str:
    """The clip's text with "(Teil i/n)" on its first line; everything else, tags
    included, stays the same for every part."""
    lines = (caption or "").split("\n")
    mark = f"(Teil {i}/{n})"
    lines[0] = f"{lines[0].rstrip()} {mark}".strip() if lines and lines[0].strip() else mark
    return "\n".join(lines)


def part_names(clip: str, n: int) -> list[str]:
    return [f"{clip[:-4]}_teil{i:02d}.mp4" for i in range(1, n + 1)]


def split_clip(vod_dir: Path, clip: str, max_len: float, caption: str, moments: dict[int, dict],
               cfg: dict, facecam: dict | None, segments) -> list[dict]:
    """Render the clip once more with keyframes at the split points and cut it there into
    parts. Each part becomes a clip of its own with the same text and tags plus its
    number. Returns [{"name", "start", "end", "caption"}] (seconds in the finished clip)."""
    from . import assets, autocut
    from . import clip as clip_stage

    vod_dir = Path(vod_dir)
    store = PostStore(vod_dir)
    entry = store.get(clip)
    if is_locked(entry):
        raise LockedError("erst Post abbrechen")
    w = window(vod_dir, clip, moments, cfg)
    if w["mode"] != "source" or not w["rendered"]:
        raise ValueError("Erst den Clip rendern, dann teilen (braucht Rohstück oder Original-Video)")
    max_len = float(max_len)
    if not 10.0 <= max_len <= 600.0:
        raise ValueError("Teil-Länge muss zwischen 10 und 600 s liegen")
    start, end = float(w["start"]), float(w["end"])
    cuts = entry.get("cuts") or []
    keep = [(a - start, b - start) for a, b in autocut.keep_ranges(start, end, cuts)] if cuts else [(0.0, end - start)]
    total = sum(b - a for a, b in keep)
    edges = sorted({round(assets.to_output_time(s.end - start, keep), 3) for s in segments or []
                    if start < s.end < end})
    points = split_points(total, max_len, edges)
    if not points:
        raise ValueError(f"Der Clip ist {total:.0f} s lang und passt in einen Teil von {max_len:.0f} s")
    old = sorted((vod_dir / "clips").glob(f"{clip[:-4]}_teil*.mp4"))
    if any(is_locked(store.get(p.name)) for p in old):
        raise LockedError("ein Teil ist noch geplant – erst dessen Post abbrechen")
    _render_source(vod_dir, clip, start, end, moments, cfg, facecam, segments, entry.get("crop"), cuts,
                   entry.get("crops"), entry.get("layers"), entry.get("format") or "portrait", keyframes=points)
    for p in old:
        p.unlink(missing_ok=True)
    parts = clip_stage.split_parts(vod_dir / "clips" / clip, points, vod_dir / "clips" / clip[:-4])
    bounds = [0.0] + points + [total]
    out = []
    for i, p in enumerate(parts, 1):
        text = part_caption(caption, i, len(parts))
        # same tags for every part: taken over, so the panel does not ask the model again
        store.update(p.name, caption=text, ai_tags=entry.get("ai_tags") or [], posts=[], trim=None)
        out.append({"name": p.name, "start": bounds[i - 1], "end": bounds[i], "caption": text})
    return out


def reset_trim(vod_dir: Path, clip: str, moments: dict[int, dict], cfg: dict,
               facecam: dict | None, segments) -> dict:
    vod_dir = Path(vod_dir)
    store = PostStore(vod_dir)
    if is_locked(store.get(clip)):
        raise LockedError("erst Post abbrechen")
    backup = vod_dir / "clips" / ".orig" / clip
    if clip_kind(clip, moments) == "pipeline" and raw_info(vod_dir, clip):
        # render-at-post: back to the untouched raw piece, nothing rendered
        (vod_dir / "clips" / clip).unlink(missing_ok=True)
        (vod_dir / "clips" / clip).with_suffix(".srt").unlink(missing_ok=True)
    elif clip_kind(clip, moments) == "pipeline" and _source(vod_dir).exists():
        o_start, o_end = _orig_window(_moment(clip, moments), cfg)
        _render_source(vod_dir, clip, o_start, o_end, moments, cfg, facecam, segments)
        backup.unlink(missing_ok=True)
    elif backup.exists():
        os.replace(backup, vod_dir / "clips" / clip)
    else:
        raise ValueError("nichts zurückzusetzen")
    store.update(clip, trim=None, crop=None, cuts=None, crops=None, layers=None, format=None)
    return window(vod_dir, clip, moments, cfg)
