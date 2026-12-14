"""FFmpeg stage: cut each moment into a (optionally vertical, subtitled) clip."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .models import Clip, Moment, TranscriptSegment


def _fmt_ts(seconds: float) -> str:
    if seconds < 0:
        seconds = 0
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = int(seconds % 60)
    ms = int((seconds - int(seconds)) * 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def write_srt(moment: Moment, segments: list[TranscriptSegment], srt_path: Path) -> bool:
    """Write subtitles for the clip window, timestamps rebased to clip start."""
    lines: list[str] = []
    idx = 1
    for seg in segments:
        if seg.end <= moment.start or seg.start >= moment.end:
            continue
        start = max(seg.start, moment.start) - moment.start
        end = min(seg.end, moment.end) - moment.start
        if end <= start:
            continue
        lines.append(str(idx))
        lines.append(f"{_fmt_ts(start)} --> {_fmt_ts(end)}")
        lines.append(seg.text)
        lines.append("")
        idx += 1
    if not lines:
        return False
    srt_path.write_text("\n".join(lines), encoding="utf-8")
    return True


def _escape_for_filter(path: Path) -> str:
    # ffmpeg subtitles filter needs ':' and '\' escaped; forward slashes work cross-platform.
    p = str(path).replace("\\", "/")
    return p.replace(":", "\\:")


def _subtitles_filter(srt_path: Path) -> str:
    return (
        f"subtitles={_escape_for_filter(srt_path)}:"
        "force_style='FontSize=18,Outline=2,Alignment=2,MarginV=60'"
    )

_UMLAUTS = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "Ä": "Ae", "Ö": "Oe", "Ü": "Ue", "ß": "ss"})


def slug(title: str, limit: int = 40) -> str:
    """ASCII-only file stem from a caption.

    The web routes only serve names matching [A-Za-z0-9._-]; German captions
    from the local models ("Zerstörung", "erklärt") used to produce 400s, so
    umlauts are transliterated and anything else non-ASCII is dropped.
    """
    import unicodedata
    t = unicodedata.normalize("NFKD", title.translate(_UMLAUTS)).encode("ascii", "ignore").decode()
    t = "".join(c if c.isalnum() else "_" for c in t).strip("_")
    return t[:limit].rstrip("_") or "clip"



TOP_MIN, TOP_MAX = 0.15, 0.75   # share of the output height the facecam cell may take


def clamp_top(top) -> float:
    try:
        return max(TOP_MIN, min(TOP_MAX, float(top)))
    except (TypeError, ValueError):
        return 0.5


def _venc() -> list[str]:
    """x264 settings from config.yaml `clip.preset` / `clip.crf` (defaults: veryfast / 20).

    The uploaded file is re-encoded by every platform, so a slower preset and a lower
    CRF pay off where the CPU allows it (deploy/local uses slow / 17).
    """
    preset, crf = "veryfast", 20
    try:
        from .config import load_config
        c = load_config().get("clip") or {}
        preset, crf = str(c.get("preset", preset)), int(c.get("crf", crf))
    except Exception:  # noqa: BLE001 - no config file (tests, ad-hoc use): defaults
        pass
    return ["-c:v", "libx264", "-preset", preset, "-crf", str(crf)]


def _fill(width: int, height: int, sharpen: bool = False) -> str:
    """ffmpeg chain: scale (lanczos) to cover width x height, crop the overflow.

    `sharpen` adds a mild unsharp mask; used for the facecam, which is a small
    region of the source blown up several times.
    """
    chain = (
        f"scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,"
        f"crop={width}:{height}"
    )
    return chain + ",unsharp=5:5:0.6:5:5:0.0" if sharpen else chain


def _box_fill(box: dict | None, width: int, height: int, sharpen: bool = False) -> str:
    """ffmpeg chain: crop a fractional region, then fill width x height."""
    b = box or {}
    bx = max(0.0, min(1.0, float(b.get("x", 0.0))))
    by = max(0.0, min(1.0, float(b.get("y", 0.0))))
    bw = max(0.02, min(1.0 - bx, float(b.get("w", 1.0))))
    bh = max(0.02, min(1.0 - by, float(b.get("h", 1.0))))
    return f"crop=iw*{bw}:ih*{bh}:iw*{bx}:ih*{by}," + _fill(width, height, sharpen)


def _stack_graph(width: int, height: int, cam: dict | None, game: dict | None,
                 top: float = 0.5) -> str:
    """filter_complex ending in [stacked]: facecam cell on top, game cell below.

    `top` is the facecam cell's share of the output height (0.5 = two halves). Both
    boxes are fractions of the source frame; `game=None` = centre crop of the frame.
    """
    h_top = int(round(height * clamp_top(top) / 2)) * 2
    return (
        f"[0:v]{_box_fill(cam, width, h_top, sharpen=True)}[top];"
        f"[0:v]{_box_fill(game, width, height - h_top)}[bot];"
        f"[top][bot]vstack=inputs=2[stacked]"
    )


_CAM_DEFAULT = {"x": 0.78, "y": 0.0, "w": 0.22, "h": 0.22}


def clip_name(moment: Moment) -> str:
    """File stem of a moment's clip: leading start second maps it back to moments.json."""
    return f"{int(moment.start)}_{moment.category}_{slug(moment.title)}"


def pads(cfg: dict | None, moment) -> tuple[float, float]:
    """Seconds added before / after a moment when it is cut.

    Moments of the highlight engine (hint `highlight=…`) already carry their lead-in and
    lead-out, placed between words; everything else gets clip.pad_start / pad_end."""
    hints = moment.get("hints") if isinstance(moment, dict) else getattr(moment, "hints", "")
    if str(hints or "").startswith(("highlight=", "direct")):
        return 0.0, 0.0            # "direct": the whole file is the clip, nothing to pad into
    c = (cfg or {}).get("clip") or {}
    return float(c.get("pad_start", 1.0)), float(c.get("pad_end", 1.0))


def render_clip(
    source: Path,
    moment: Moment,
    segments: list[TranscriptSegment],
    out_dir: Path,
    *,
    vertical: bool,
    width: int,
    height: int,
    layout: str = "split",
    facecam: dict | None = None,
    game: dict | None = None,
    top: float = 0.5,
    pad_start: float,
    pad_end: float,
    burn_subtitles: bool,
) -> Clip:
    out_dir.mkdir(parents=True, exist_ok=True)
    name = clip_name(moment)
    out_path = out_dir / f"{name}.mp4"

    start = max(0.0, moment.start - pad_start)
    duration = (moment.end + pad_end) - start

    srt_path = out_dir / f"{name}.srt"
    has_subs = False
    if burn_subtitles:
        # SRT rebased to clip start, but we also pad start; offset subs by pad.
        offset_moment = Moment(
            start=start, end=moment.end + pad_end,
            category=moment.category, score=moment.score,
            title=moment.title, reason=moment.reason,
        )
        has_subs = write_srt(offset_moment, segments, srt_path)

    use_split = vertical and layout == "split"

    cmd = [
        "ffmpeg", "-y",
        "-ss", f"{start:.2f}",
        "-i", str(source),
        "-t", f"{duration:.2f}",
    ]

    if use_split:
        graph = _stack_graph(width, height, {**_CAM_DEFAULT, **(facecam or {})}, game, top)
        if has_subs:
            graph += f";[stacked]{_subtitles_filter(srt_path)}[vout]"
            vlabel = "[vout]"
        else:
            vlabel = "[stacked]"
        cmd += ["-filter_complex", graph, "-map", vlabel, "-map", "0:a?"]
    else:
        filters: list[str] = []
        if vertical:  # layout == "crop": the game region (or the frame centre) fills 9:16
            filters.append(_box_fill(game, width, height))
        if has_subs:
            filters.append(_subtitles_filter(srt_path))
        if filters:
            cmd += ["-vf", ",".join(filters)]

    # Encode to a .part file, then atomically rename. The clips page globs
    # "*.mp4", so a half-written clip is never picked up mid-render.
    tmp_path = out_dir / f"{name}.mp4.part"
    cmd += [
        *_venc(),
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        "-f", "mp4",
        str(tmp_path),
    ]
    subprocess.run(cmd, check=True)
    os.replace(tmp_path, out_path)

    return Clip(moment=moment, path=str(out_path),
                srt_path=str(srt_path) if has_subs else None)


def has_audio(path: Path) -> bool:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                              "stream=index", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, check=True).stdout
    except (subprocess.CalledProcessError, OSError):
        return False
    return bool(out.strip())


def measure_silence(source: Path, start: float, end: float, *, seek: float | None = None,
                    noise_db: float = -35.0, min_len: float = 0.3) -> list[tuple[float, float]]:
    """Silent stretches of [start, end] as (from, to) in the same time base as `start`
    (ffmpeg silencedetect, audio only). `seek` = where `start` sits inside `source`.
    Music or game sound under the speech is not silence: then this finds little."""
    pos = float(start) if seek is None else max(0.0, float(seek))
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-ss", f"{pos:.3f}", "-t", f"{max(0.1, float(end) - float(start)):.3f}",
         "-i", str(source), "-vn", "-af", f"silencedetect=noise={noise_db}dB:d={min_len}", "-f", "null", "-"],
        capture_output=True, text=True, timeout=300)
    out, begin = [], None
    for m in re.finditer(r"silence_(start|end): (-?[\d.]+)", r.stderr or ""):
        t = float(start) + max(0.0, float(m.group(2)))
        if m.group(1) == "start":
            begin = t
        elif begin is not None:
            out.append((round(begin, 3), round(min(t, float(end)), 3)))
            begin = None
    if begin is not None:                       # silence runs to the end of the range
        out.append((round(begin, 3), round(float(end), 3)))
    return [(a, b) for a, b in out if b > a]


def _cut_graph(vlabel: str, keep: list[tuple[float, float]], audio: bool) -> tuple[str, str, str | None]:
    """Filter graph that joins the kept pieces (seconds from the start of the input) into
    one stream: (graph, video label, audio label or None). trim/concat instead of select,
    so variable frame rates (phone videos) stay in sync; a few ms of fade on each audio
    edge so a cut does not click."""
    n = len(keep)
    g = [f"{vlabel}split={n}" + "".join(f"[cv{i}]" for i in range(n))]
    for i, (a, b) in enumerate(keep):
        g.append(f"[cv{i}]trim=start={a:.3f}:end={b:.3f},setpts=PTS-STARTPTS[ck{i}]")
    g.append("".join(f"[ck{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vcut]")
    if not audio:
        return ";".join(g), "[vcut]", None
    g.append(f"[0:a]asplit={n}" + "".join(f"[ca{i}]" for i in range(n)))
    for i, (a, b) in enumerate(keep):
        fade = 0.008 if b - a > 0.05 else 0.0
        fades = (f",afade=t=in:st=0:d={fade},afade=t=out:st={b - a - fade:.3f}:d={fade}" if fade else "")
        g.append(f"[ca{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS{fades}[cb{i}]")
    g.append("".join(f"[cb{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[acut]")
    return ";".join(g), "[vcut]", "[acut]"


def _pieces_graph(pieces: list[dict], audio_keep: list[tuple[float, float]], width: int, height: int,
                  audio: bool, subs: str | None = None) -> tuple[str, str, str | None]:
    """Filter graph for a clip whose picture regions change over time.

    pieces: [{"start", "end" (seconds from the start of the input), "layout", "cam",
    "game", "top"}], in order, without gaps other than cuts. Each piece is trimmed out of
    the input first (trim keeps the original timestamps, so burnt subtitles still match),
    gets its own regions, and the results are joined: a hard cut at every change.
    audio_keep: the kept time ranges; the sound is cut only where the picture is cut,
    never at a mere change of regions (a fade there would be heard as a dip)."""
    n = len(pieces)
    g = [f"[0:v]split={n}" + "".join(f"[pv{i}]" for i in range(n))]
    for i, pc in enumerate(pieces):
        trim = f"trim=start={pc['start']:.3f}:end={pc['end']:.3f}"
        tail = (f",{subs}" if subs else "") + ",setpts=PTS-STARTPTS"
        if pc.get("layout") == "split":
            h_top = int(round(height * clamp_top(pc.get("top", 0.5)) / 2)) * 2
            g.append(f"[pv{i}]{trim},split=2[pa{i}][pb{i}]")
            g.append(f"[pa{i}]{_box_fill(pc.get('cam'), width, h_top, sharpen=True)}[pt{i}]")
            g.append(f"[pb{i}]{_box_fill(pc.get('game'), width, height - h_top)}[pg{i}]")
            g.append(f"[pt{i}][pg{i}]vstack=inputs=2{tail}[pk{i}]")
        else:
            g.append(f"[pv{i}]{trim},{_box_fill(pc.get('game'), width, height)}{tail}[pk{i}]")
    g.append("".join(f"[pk{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vcut]")
    if not audio:
        return ";".join(g), "[vcut]", None
    m = len(audio_keep)
    g.append(f"[0:a]asplit={m}" + "".join(f"[ca{i}]" for i in range(m)))
    for i, (a, b) in enumerate(audio_keep):
        fade = 0.008 if (m > 1 and b - a > 0.05) else 0.0
        fades = (f",afade=t=in:st=0:d={fade},afade=t=out:st={b - a - fade:.3f}:d={fade}" if fade else "")
        g.append(f"[ca{i}]atrim=start={a:.3f}:end={b:.3f},asetpts=PTS-STARTPTS{fades}[cb{i}]")
    g.append("".join(f"[cb{i}]" for i in range(m)) + f"concat=n={m}:v=0:a=1[acut]")
    return ";".join(g), "[vcut]", "[acut]"


def _layers_graph(layers: dict, keep: list[tuple[float, float]], total: float, vlabel: str, alabel: str | None,
                  width: int, height: int, first_input: int = 1) -> tuple[list[str], str, str, str | None]:
    """Extra inputs and filters for a clip's layers, appended to a graph that ends in
    `vlabel` / `alabel`: (input arguments, graph, video label, audio label).

    layers: validated by assets.validate_layers, with `at` already relative to the start
    of the cut window. keep: the kept ranges of the window, to place a layer where its
    moment lands once the cuts are out. total: length of the finished clip. Sound and
    overlays then run on the finished clip's timeline; they are not cut by autocut."""
    from . import assets

    inputs: list[str] = []
    g: list[str] = []
    idx = first_input
    v = vlabel
    tracks: list[str] = []
    main_vol = float(layers.get("main_volume", 1.0))
    fx = layers.get("fx") or {}
    if alabel:
        # sound processing belongs to the original track only: music and effects stay as they are
        g.append(f"{alabel}" + ",".join(assets.fx_chain(fx) + [f"volume={main_vol:.3f}"]) + "[lmain]")
        tracks.append("[lmain]")

    def sound(i: int, t0: float, length: float, vol: float, fade_in: float, fade_out: float, tag: str) -> None:
        chain = [f"atrim=0:{length:.3f}", "asetpts=PTS-STARTPTS", f"volume={vol:.3f}"]
        if fade_in > 0:
            chain.append(f"afade=t=in:st=0:d={min(fade_in, length):.2f}")
        if fade_out > 0:
            chain.append(f"afade=t=out:st={max(0.0, length - fade_out):.3f}:d={min(fade_out, length):.2f}")
        chain.append(f"adelay={int(round(t0 * 1000))}:all=1")
        g.append(f"[{i}:a]" + ",".join(chain) + f"[{tag}]")
        tracks.append(f"[{tag}]")

    for k, ov in enumerate(layers.get("overlays") or []):
        entry = assets.info(ov["asset"]) or {}
        path = assets.path_of(ov["asset"])
        t0 = assets.to_output_time(float(ov["at"]), keep)
        room = total - t0
        if path is None or room < 0.05:
            continue
        image = entry.get("kind") == "image"
        own = float(entry.get("duration") or 0.0)
        length = min(room, float(ov.get("length") or 0.0) or (room if image else (own or room)))
        px = max(2, int(round(width * float(ov["w"]))))
        x, y = int(round(width * float(ov["x"]))), int(round(height * float(ov["y"])))
        alpha = f",colorchannelmixer=aa={float(ov.get('opacity', 1.0)):.3f}" if float(ov.get("opacity", 1.0)) < 0.995 else ""
        if image:
            inputs += ["-loop", "1", "-framerate", "30", "-i", str(path)]
            g.append(f"[{idx}:v]scale={px}:-1,format=rgba{alpha}[lo{k}]")
        else:
            inputs += ["-i", str(path)]
            # shifted onto the clip's timeline, so it starts playing where it appears
            g.append(f"[{idx}:v]trim=0:{length:.3f},setpts=PTS-STARTPTS+{t0:.3f}/TB,scale={px}:-1,format=rgba{alpha}[lo{k}]")
            if ov.get("sound") and entry.get("has_audio"):
                sound(idx, t0, length, float(ov.get("volume", 1.0)), 0.0, 0.0, f"los{k}")
        g.append(f"{v}[lo{k}]overlay=x={x}:y={y}:eof_action=pass:enable='between(t,{t0:.3f},{t0 + length:.3f})'[lv{k}]")
        v = f"[lv{k}]"
        idx += 1

    for k, tr in enumerate(layers.get("audio") or []):
        entry = assets.info(tr["asset"]) or {}
        path = assets.path_of(tr["asset"])
        t0 = assets.to_output_time(float(tr["at"]), keep)
        room = total - t0
        if path is None or room < 0.05:
            continue
        own = float(entry.get("duration") or 0.0)
        loop = bool(tr.get("loop"))
        length = min(room, float(tr.get("length") or 0.0) or (room if loop else (own or room)))
        inputs += (["-stream_loop", "-1"] if loop else []) + ["-i", str(path)]
        sound(idx, t0, length, float(tr.get("volume", 1.0)), float(tr.get("fade_in", 0.0)), float(tr.get("fade_out", 0.0)), f"la{k}")
        idx += 1

    if not tracks:
        return inputs, ";".join(g), v, None
    # normalize=0: every track keeps the level that was set; the limiter only catches peaks.
    # apad + atrim pin the sound to the picture's length whatever the tracks' lengths are.
    g.append("".join(tracks) + f"amix=inputs={len(tracks)}:normalize=0:dropout_transition=0,"
             + ",".join(assets.fx_master(fx)) + f",apad,atrim=0:{total:.3f}[lmix]")
    return inputs, ";".join(g), v, "[lmix]"


def render_custom(
    source: Path,
    out_path: Path,
    *,
    start: float,
    duration: float,
    width: int = 1080,
    height: int = 1920,
    layout: str = "split",
    facecam: dict | None = None,
    game: dict | None = None,
    top: float = 0.5,
    segments: list[TranscriptSegment] | None = None,
    burn_subtitles: bool = False,
    title: str = "",
    seek: float | None = None,
    keep: list[tuple[float, float]] | None = None,
    changes: list[dict] | None = None,
    layers: dict | None = None,
    keyframes: list[float] | None = None,
) -> Path:
    """Render one clip from an explicit trim window + crop regions (GUI editor).

    layout "split": `facecam` region on top (`top` = its share of the height,
                    0.5 = halves), `game` region below.
    layout "crop":  the whole 9:16 frame is the `game` region (or center crop).
    Boxes are fractions {x,y,w,h} of the source frame; None = full frame.
    `start` is the VOD second (subtitles are taken from there); `seek` is where that
    second sits inside `source` when it is a raw piece rather than the whole VOD.
    `keep`: pieces of [start, start + duration] that stay, in VOD seconds (autocut);
    everything between them is cut out. None = the whole window.
    `changes`: picture regions that take over inside the clip, [{"at": VOD second,
    "layout", "cam", "game", "top"}]; from `at` on that spec replaces layout/facecam/
    game/top until the next change. Hard cut, no transition.
    `layers`: extra sound tracks and overlays (assets.validate_layers; times in VOD
    seconds). They are placed on the finished clip's timeline and mixed in the same pass.
    `keyframes`: seconds of the finished clip that must start on a keyframe, so the
    file can be split there by stream copy (split_parts).
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(start))
    duration = max(0.5, float(duration))

    has_subs = False
    srt_path = out_path.with_suffix(".srt")
    if burn_subtitles and segments:
        m = Moment(start=start, end=start + duration, category="", score=0.0,
                   title=title or "clip", reason="")
        has_subs = write_srt(m, segments, srt_path)

    pos = start if seek is None else max(0.0, float(seek))
    cmd = ["ffmpeg", "-y", "-ss", f"{pos:.2f}", "-i", str(source), "-t", f"{duration:.2f}"]

    if layout == "split":
        graph = _stack_graph(width, height, facecam, game, top)
        vlabel = "[stacked]"
        if has_subs:
            graph += f";[stacked]{_subtitles_filter(srt_path)}[vout]"
            vlabel = "[vout]"
        cmd += ["-filter_complex", graph, "-map", vlabel, "-map", "0:a?"]
    else:  # single-region crop into full 9:16
        chain = _box_fill(game, width, height)
        if has_subs:
            chain += f",{_subtitles_filter(srt_path)}"
        cmd += ["-vf", chain]

    rel = [(max(0.0, a - start), min(duration, b - start)) for a, b in keep or []]
    rel = [(a, b) for a, b in rel if b - a > 0.02]
    marks = sorted((c for c in changes or [] if 0.04 < float(c["at"]) - start < duration - 0.04),
                   key=lambda c: float(c["at"]))
    if marks or layers:
        # every kept range is split at the change points; each piece carries the spec valid there.
        # Layers use the same graph (one piece when nothing changes): it ends in labels to build on.
        specs = [{"layout": layout, "cam": facecam, "game": game, "top": top}] + marks
        edges = [0.0] + [float(c["at"]) - start for c in marks] + [duration]
        pieces = []
        for a, b in rel or [(0.0, duration)]:
            for i, spec in enumerate(specs):
                lo, hi = max(a, edges[i]), min(b, edges[i + 1])
                if hi - lo > 0.04:
                    pieces.append({"start": lo, "end": hi, "layout": spec.get("layout", layout),
                                   "cam": spec.get("cam"), "game": spec.get("game"), "top": spec.get("top", 0.5)})
        if layout == "split":
            del cmd[-6:]                                  # -filter_complex graph -map v -map 0:a?
        else:
            del cmd[-2:]                                  # -vf chain
        kept = rel or [(0.0, duration)]
        graph, vcut, acut = _pieces_graph(pieces, kept, width, height, has_audio(source),
                                          _subtitles_filter(srt_path) if has_subs else None)
        if layers:
            total = sum(pc["end"] - pc["start"] for pc in pieces)
            local = {**layers,
                     "audio": [{**a, "at": float(a["at"]) - start} for a in layers.get("audio") or []],
                     "overlays": [{**o, "at": float(o["at"]) - start} for o in layers.get("overlays") or []]}
            extra, lgraph, vcut, lmix = _layers_graph(local, kept, total, vcut, acut, width, height)
            acut = lmix or acut
            if lgraph:
                graph += ";" + lgraph
            at = cmd.index("-t")                          # inputs must stand before the output options
            cmd[at:at] = extra
            cmd[cmd.index("-t") + 1] = f"{total:.3f}"     # looped stills never end on their own
        cmd += ["-filter_complex", graph, "-map", vcut]
        if acut:
            cmd += ["-map", acut]
    elif rel and not (len(rel) == 1 and rel[0][0] <= 0.02 and rel[0][1] >= duration - 0.02):
        # the cut comes last: regions and subtitles are applied on the original timeline
        if layout == "split":
            del cmd[-6:]                                  # -filter_complex graph -map v -map 0:a?
        else:
            del cmd[-2:]                                  # -vf chain
            graph, vlabel = f"[0:v]{chain}[vfull]", "[vfull]"
        cut, vcut, acut = _cut_graph(vlabel, rel, has_audio(source))
        cmd += ["-filter_complex", f"{graph};{cut}", "-map", vcut]
        if acut:
            cmd += ["-map", acut]

    tmp = out_path.with_suffix(".mp4.part")
    force = ["-force_key_frames", ",".join(f"{k:.3f}" for k in sorted(keyframes))] if keyframes else []
    cmd += [
        *_venc(), *force,
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", "-f", "mp4", str(tmp),
    ]
    subprocess.run(cmd, check=True)
    os.replace(tmp, out_path)
    return out_path


def split_parts(master: Path, points: list[float], out_stem: Path) -> list[Path]:
    """Cut a rendered clip at `points` (seconds; each must be a keyframe, see
    render_custom(keyframes=…)) into `<out_stem>_teil01.mp4`, … by stream copy: the parts
    are the master's own pictures, nothing is encoded again."""
    total = probe_duration(master)
    edges = [0.0] + sorted(points) + [total]
    out = []
    for i, (a, b) in enumerate(zip(edges, edges[1:]), 1):
        part = out_stem.with_name(f"{out_stem.name}_teil{i:02d}.mp4")
        tmp = part.with_suffix(".mp4.part")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", f"{a:.3f}", "-i", str(master),
                        "-t", f"{b - a:.3f}", "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
                        "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", "-f", "mp4", str(tmp)], check=True)
        os.replace(tmp, part)
        out.append(part)
    return out


def audio_sample(source: Path, pos: float, length: float, out: Path, fx: dict | None) -> Path:
    """A short piece of the sound with (or, fx=None, without) the processing applied, for
    listening before a render."""
    from . import assets
    out.parent.mkdir(parents=True, exist_ok=True)
    chain = (assets.fx_chain(fx) + assets.fx_master(fx)) if fx else ["anull"]
    tmp = out.with_suffix(".part.m4a")
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", f"{max(0.0, pos):.3f}", "-t", f"{length:.3f}",
                    "-i", str(source), "-vn", "-af", ",".join(chain), "-c:a", "aac", "-b:a", "128k", "-f", "mp4", str(tmp)],
                   check=True, capture_output=True, timeout=120)
    os.replace(tmp, out)
    return out


# ------------------------------------------------------------- raw pieces
def keyframe_at_or_before(source: Path, t: float) -> float:
    """Timestamp of the last video keyframe at or before `t` (a stream copy can only
    start on one). Falls back to `t` when ffprobe finds none in the 12 s before it."""
    lo = max(0.0, float(t) - 12.0)
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-skip_frame", "nokey",
         "-show_entries", "frame=pts_time", "-of", "csv=p=0",
         "-read_intervals", f"{lo:.3f}%{float(t):.3f}", str(source)],
        check=True, capture_output=True, text=True,
    ).stdout
    best = None
    for line in out.split():
        try:
            v = float(line.strip(","))
        except ValueError:
            continue
        if v <= float(t) + 1e-3:
            best = v
    return best if best is not None else max(0.0, float(t))


def cut_raw(source: Path, out_dir: Path, name: str, start: float, end: float) -> dict:
    """Cut [start, end] of the VOD as a raw piece: stream copy, no re-encode.

    The piece starts on the keyframe at or before `start`, so it is frame-identical
    to the VOD and a later render is still the first and only encode. Writes
    `<name>.mp4` and `<name>.json` = {"start", "end"} in VOD seconds.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    k = keyframe_at_or_before(source, max(0.0, float(start)))
    out = out_dir / f"{name}.mp4"
    tmp = out_dir / f"{name}.mp4.part"
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-nostdin", "-ss", f"{k:.3f}", "-i", str(source),
         "-t", f"{max(1.0, float(end) - k):.3f}", "-map", "0:v:0", "-map", "0:a:0?",
         "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(tmp)],
        check=True,
    )
    os.replace(tmp, out)
    info = {"start": round(k, 3), "end": round(k + probe_duration(out), 3)}
    (out_dir / f"{name}.json").write_text(json.dumps(info), encoding="utf-8")
    return info


def probe_size(path: Path) -> tuple[int, int] | None:
    """Displayed width and height of the first video stream (rotation applied), or None."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:stream_side_data=rotation", "-of", "json", str(path)],
            capture_output=True, text=True, check=True).stdout
        st = json.loads(out)["streams"][0]
        w, h = int(st["width"]), int(st["height"])
        rot = next((abs(int(float(d["rotation"]))) for d in st.get("side_data_list") or [] if "rotation" in d), 0)
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError, IndexError, TypeError):
        return None
    return (h, w) if rot in (90, 270) else (w, h)


def is_fragmented(path: Path) -> bool:
    """True for a fragmented MP4 (moof boxes). Twitch VODs arrive like that: hundreds of
    thousands of tiny fragments, so ffmpeg/ffprobe read the whole multi-GB file just to
    open it (32 s for 12 GB), on every single call."""
    try:
        with open(path, "rb") as f:
            off, size = 0, os.path.getsize(path)
            for _ in range(8):
                f.seek(off)
                head = f.read(16)
                if len(head) < 8:
                    return False
                n, typ = int.from_bytes(head[:4], "big"), head[4:8]
                if n == 1:
                    n = int.from_bytes(head[8:16], "big")
                if typ == b"moof":
                    return True
                if typ == b"mdat" or n < 8:
                    return False
                off += n
                if off >= size:
                    return False
    except OSError:
        return False
    return False


def make_seekable(path: Path, log=print) -> bool:
    """Rewrite a fragmented MP4 as a plain one (stream copy, one index), in place.

    One pass over the file; afterwards every ffmpeg call on it opens instantly.
    Needs the file's size as free disk space for the moment; skipped otherwise.
    """
    path = Path(path)
    if not is_fragmented(path):
        return False
    size = path.stat().st_size
    if shutil.disk_usage(path.parent).free < size * 1.05:
        log(f"not enough free disk to make {path.name} seekable ({size / 1e9:.1f} GB needed) - "
            "renders and previews of this VOD stay slow")
        return False
    tmp = path.with_name(path.stem + ".remux.mp4")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-nostdin", "-i", str(path),
             "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-f", "mp4", str(tmp)],
            check=True,
        )
        os.replace(tmp, path)
    except (subprocess.CalledProcessError, OSError) as e:
        tmp.unlink(missing_ok=True)
        log(f"could not make {path.name} seekable: {e}")
        return False
    return True


def probe_duration(path: Path) -> float:
    """Container duration in seconds (ffprobe)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    return float(out)


def trim_clip(src: Path, out: Path, start: float, end: float) -> Path:
    """Re-encode [start, end) of an already rendered clip (no source VOD needed).

    `src` may equal `out`: the result goes to a .part file first and replaces
    `out` only when ffmpeg succeeded.
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(start))
    duration = max(0.5, float(end) - start)
    tmp = out.with_suffix(".mp4.part")
    cmd = [
        "ffmpeg", "-y", "-ss", f"{start:.2f}", "-i", str(src), "-t", f"{duration:.2f}",
        "-map", "0:v", "-map", "0:a?",
        *_venc(),
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart", "-f", "mp4", str(tmp),
    ]
    subprocess.run(cmd, check=True)
    os.replace(tmp, out)
    return out


def preview_segment(source: Path, out: Path, start: float, end: float) -> Path:
    """Small 480p landscape cut of [start, end) from the source VOD for the post panel's
    preview (seconds of work instead of a full-VOD proxy). Written via .part."""
    out.parent.mkdir(parents=True, exist_ok=True)
    start = max(0.0, float(start))
    tmp = out.with_suffix(".mp4.part")
    cmd = [
        "ffmpeg", "-y", "-nostdin", "-ss", f"{start:.2f}", "-i", str(source),
        "-t", f"{max(0.5, float(end) - start):.2f}",
        "-vf", "scale=-2:480", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "28",
        "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", "-f", "mp4", str(tmp),
    ]
    subprocess.run(cmd, check=True, capture_output=True, timeout=300)
    os.replace(tmp, out)
    return out
