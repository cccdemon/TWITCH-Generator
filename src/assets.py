"""Media library and clip layers: extra sound tracks and picture overlays.

Library: files under `data/assets/`, shared by all videos (a jingle or a logo is used
again and again). Kind by extension: audio, image, video.

Layers belong to one clip and are stored with it (`posts.json`, key `layers`):

    {"main_volume": 1.0,
     "audio":    [{"asset", "at", "volume", "fade_in", "fade_out", "loop", "length"}],
     "overlays": [{"asset", "at", "length", "x", "y", "w", "opacity", "sound", "volume"}]}

`at` is a VOD second, like every time in the post panel; `length` 0 / None = as long
as the asset (overlay images: until the end of the clip). Overlay boxes are fractions
of the OUTPUT frame (x, y = top left corner, w = width; the height follows the asset's
shape). Placement is free: x and y may be negative and w above 1, so an overlay can
stick out of the frame; the renderer clips it. Pure logic plus small file helpers; the ffmpeg part lives in clip.py.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .config import data_dir

AUDIO = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac"}
IMAGE = {".png", ".jpg", ".jpeg", ".webp"}
VIDEO = {".mp4", ".mov", ".webm", ".mkv"}
MAX_AUDIO, MAX_OVERLAYS = 8, 8
_SAFE = re.compile(r"^[A-Za-z0-9._-]+$")


def assets_dir() -> Path:
    d = data_dir() / "assets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def safe_name(name: str) -> str:
    """File name as it is stored: no path, only harmless characters."""
    n = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._")
    return n or "datei"


def kind_of(name: str) -> str | None:
    ext = Path(name).suffix.lower()
    return "audio" if ext in AUDIO else "image" if ext in IMAGE else "video" if ext in VIDEO else None


def path_of(name: str) -> Path | None:
    """Path of a library file, or None when the name is not a plain file name of the library."""
    if not name or not _SAFE.match(name):
        return None
    p = assets_dir() / name
    return p if p.is_file() else None


def probe(path: Path) -> dict:
    """{"duration", "width", "height", "has_audio"} of a media file; missing values are None/False."""
    out = {"duration": None, "width": None, "height": None, "has_audio": False}
    try:
        raw = subprocess.run(["ffprobe", "-v", "error", "-show_entries",
                              "format=duration:stream=codec_type,width,height", "-of", "json", str(path)],
                             capture_output=True, text=True, check=True, timeout=30).stdout
        d = json.loads(raw)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, ValueError):
        return out
    try:
        out["duration"] = round(float(d.get("format", {}).get("duration")), 3)
    except (TypeError, ValueError):
        pass
    for st in d.get("streams", []):
        if st.get("codec_type") == "audio":
            out["has_audio"] = True
        elif st.get("codec_type") == "video" and out["width"] is None:
            out["width"], out["height"] = st.get("width"), st.get("height")
    return out


def _meta_path(p: Path) -> Path:
    return p.with_name(p.name + ".json")


def info(name: str) -> dict | None:
    """Library entry: name, kind, size, and what ffprobe says (cached next to the file)."""
    p = path_of(name)
    kind = kind_of(name)
    if p is None or kind is None:
        return None
    meta = None
    try:
        meta = json.loads(_meta_path(p).read_text(encoding="utf-8"))
        if meta.get("size") != p.stat().st_size:
            meta = None
    except (OSError, ValueError):
        meta = None
    if meta is None:
        meta = {**probe(p), "size": p.stat().st_size}
        if kind == "image":
            meta["duration"] = None
        try:
            _meta_path(p).write_text(json.dumps(meta), encoding="utf-8")
        except OSError:
            pass
    return {"name": name, "kind": kind, "size_mb": round(p.stat().st_size / 1e6, 2), **meta}


def listing() -> list[dict]:
    rows = [info(p.name) for p in sorted(assets_dir().iterdir()) if p.is_file() and kind_of(p.name)]
    return [r for r in rows if r]


def remove(name: str) -> bool:
    p = path_of(name)
    if p is None:
        return False
    p.unlink(missing_ok=True)
    _meta_path(p).unlink(missing_ok=True)
    return True


# ------------------------------------------------------------------- layers ----
def _num(v, lo: float, hi: float, default: float) -> float:
    try:
        return max(lo, min(hi, float(v)))
    except (TypeError, ValueError):
        return default


# Sound processing of the original sound track. Each entry is an ffmpeg filter chain; the
# order here is the order they are applied in (clean first, then shape, then level).
FX = {
    "highpass": "Rumpeln entfernen",
    "denoise": "Rauschen mindern",
    "gate": "Pausen stumm (Gate)",
    "deesser": "Zischlaute dämpfen",
    "clarity": "Stimme klarer",
    "compressor": "Kompressor",
    "normalize": "Lautheit normalisieren",
}
_DENOISE = {1: 8, 2: 14, 3: 22}            # dB of reduction: leicht / mittel / stark


def validate_fx(fx) -> dict:
    """Sound-processing switches as sent by the client → only what is switched on."""
    if not isinstance(fx, dict):
        return {}
    out = {k: True for k in FX if k != "denoise" and fx.get(k)}
    try:
        level = int(fx.get("denoise") or 0)
    except (TypeError, ValueError):
        level = 0
    if level in _DENOISE:
        out["denoise"] = level
    return out


def fx_chain(fx: dict | None) -> list[str]:
    """ffmpeg filters for the original sound, without the loudness step (that one is
    applied to the finished mix, see fx_master)."""
    fx = fx or {}
    chain = []
    if fx.get("highpass"):
        chain.append("highpass=f=80")
    if fx.get("denoise") in _DENOISE:
        chain.append(f"afftdn=nr={_DENOISE[fx['denoise']]}:nf=-30:tn=1")
    if fx.get("gate"):
        chain.append("agate=threshold=0.02:ratio=3:attack=10:release=250")
    if fx.get("deesser"):
        chain.append("deesser=i=0.4")
    if fx.get("clarity"):
        chain += ["equalizer=f=250:t=q:w=1:g=-2", "equalizer=f=3200:t=q:w=1.2:g=3"]
    if fx.get("compressor"):
        chain.append("acompressor=threshold=-20dB:ratio=3:attack=5:release=150:makeup=3")
    return chain


def fx_master(fx: dict | None) -> list[str]:
    """Last step on the whole mix: loudness to -14 LUFS (what the platforms play at) or,
    without it, only a limiter against clipping."""
    if (fx or {}).get("normalize"):
        return ["loudnorm=I=-14:TP=-1.5:LRA=11", "aresample=48000"]     # loudnorm works at 192 kHz
    return ["alimiter=limit=0.97"]


def empty_layers() -> dict:
    return {"main_volume": 1.0, "audio": [], "overlays": []}


OVERLAY_MAX_W = 2.0


def validate_layers(layers, start: float, end: float) -> dict | None:
    """Layers as sent by the client → checked and clamped, or None when there is nothing
    to add. Raises ValueError with a message for the user."""
    if not layers:
        return None
    if not isinstance(layers, dict):
        raise ValueError("Ebenen: ungültige Angabe")
    out = {"main_volume": round(_num(layers.get("main_volume", 1.0), 0.0, 2.0, 1.0), 3), "audio": [], "overlays": [],
           "fx": validate_fx(layers.get("fx"))}
    audio, overlays = layers.get("audio") or [], layers.get("overlays") or []
    if not isinstance(audio, list) or not isinstance(overlays, list):
        raise ValueError("Ebenen: ungültige Angabe")
    if len(audio) > MAX_AUDIO or len(overlays) > MAX_OVERLAYS:
        raise ValueError(f"Ebenen: höchstens {MAX_AUDIO} Tonspuren und {MAX_OVERLAYS} Overlays je Clip")

    def base(row, kinds, what):
        if not isinstance(row, dict):
            raise ValueError(f"{what}: ungültige Angabe")
        name = str(row.get("asset") or "")
        entry = info(name)
        if entry is None:
            raise ValueError(f"{what}: Datei „{name}“ fehlt in der Mediathek")
        if entry["kind"] not in kinds:
            raise ValueError(f"{what}: „{name}“ ist dafür nicht geeignet")
        at = _num(row.get("at", start), start, end, start)
        if end - at < 0.1:
            raise ValueError(f"{what}: „{name}“ beginnt erst am Ende des Clips")
        length = _num(row.get("length") or 0, 0.0, 36000.0, 0.0)
        return entry, {"asset": name, "at": round(at, 3), "length": round(length, 3) or None}

    for row in audio:
        entry, o = base(row, ("audio", "video"), "Tonspur")
        if not entry.get("has_audio"):
            raise ValueError(f"Tonspur: „{o['asset']}“ enthält keinen Ton")
        o.update(volume=round(_num(row.get("volume", 1.0), 0.0, 2.0, 1.0), 3),
                 fade_in=round(_num(row.get("fade_in", 0), 0.0, 10.0, 0.0), 2),
                 fade_out=round(_num(row.get("fade_out", 0), 0.0, 10.0, 0.0), 2),
                 loop=bool(row.get("loop")))
        out["audio"].append(o)
    for row in overlays:
        entry, o = base(row, ("image", "video"), "Overlay")
        # free placement: an overlay may be wider than the frame and stick out on any side
        w = _num(row.get("w", 1.0), 0.05, OVERLAY_MAX_W, 1.0)
        o.update(x=round(_num(row.get("x", 0.0), 0.02 - w, 0.98, 0.0), 4), y=round(_num(row.get("y", 0.0), -4.0, 0.98, 0.0), 4),
                 w=round(w, 4), opacity=round(_num(row.get("opacity", 1.0), 0.05, 1.0, 1.0), 3),
                 sound=bool(row.get("sound")) and entry["kind"] == "video" and bool(entry.get("has_audio")),
                 volume=round(_num(row.get("volume", 1.0), 0.0, 2.0, 1.0), 3))
        out["overlays"].append(o)
    if not out["audio"] and not out["overlays"] and not out["fx"] and abs(out["main_volume"] - 1.0) < 0.005:
        return None
    return out


def to_output_time(t: float, keep: list[tuple[float, float]]) -> float:
    """Where a moment of the cut window lands in the finished clip once the cuts are out.
    t and keep in seconds from the start of the window; a moment inside a cut lands on
    the start of what follows."""
    out = 0.0
    for a, b in keep:
        if t <= a:
            return out
        if t < b:
            return out + (t - a)
        out += b - a
    return out
