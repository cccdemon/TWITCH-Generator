"""Video files as pipeline input, next to Twitch VODs.

A local file gets an id of its own (`local-<name>-<hash>`) and is treated like a
VOD from then on: `data/<id>/<id>.mp4`, `info.json`, the same stages. There is no
chat replay for a file, so the chat signal is simply not available.

Two ways in:

- a path the pipeline can read (CLI, or typed into the web form): `adopt()` links or
  copies the file into the work directory, the original stays where it is;
- an upload through the web UI: the handler stores the file under `data/uploads/`
  and calls `adopt(move=True)`, the job then runs on the id.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .config import data_dir
from .models import VodInfo

PREFIX = "local-"
# Containers the pipeline and the browser preview read as they are; anything else is remuxed.
_MP4_LIKE = {".mp4", ".m4v", ".mov"}
VIDEO_SUFFIXES = _MP4_LIKE | {".mkv", ".webm", ".ts", ".flv", ".avi"}


def uploads_dir() -> Path:
    return data_dir() / "uploads"


def is_id(source: str) -> bool:
    return source.startswith(PREFIX) and re.fullmatch(r"[A-Za-z0-9._-]+", source) is not None


def is_local(source: str) -> bool:
    """True for an id of an adopted file or a path to an existing file (not a Twitch url/id)."""
    source = (source or "").strip()
    if not source or source.isdigit() or "://" in source:
        return False
    return is_id(source) or Path(source).is_file()


def _slug(name: str) -> str:
    s = re.sub(r"[^A-Za-z0-9]+", "-", name).strip("-").lower()
    return s[:40].strip("-") or "video"


def source_id(source: str) -> str | None:
    """Id for a local source: the id itself, or one derived from path and size (stat only,
    so it is cheap enough for the job list). None when the file is gone."""
    source = (source or "").strip()
    if is_id(source):
        return source
    p = Path(source)
    try:
        key = f"{p.resolve()}|{p.stat().st_size}"
    except OSError:
        return None
    return f"{PREFIX}{_slug(p.stem)}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:8]}"


def media_path(work: Path) -> Path:
    return work / f"{work.name}.mp4"


def _remux(src: Path, dst: Path) -> None:
    """Stream copy into MP4 (first video stream, every audio track). Raises RuntimeError."""
    tmp = dst.with_name(dst.stem + ".part.mp4")
    r = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a?",
         "-c", "copy", "-movflags", "+faststart", str(tmp)],
        capture_output=True, text=True)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"cannot bring {src.name} into an MP4 container without re-encoding: "
                           f"{(r.stderr or '').strip()[-300:] or 'ffmpeg failed'}")
    os.replace(tmp, dst)


def adopt(source: str | Path, *, move: bool = False, title: str | None = None, log=print) -> str:
    """Put a video file into its work directory and write info.json. Returns the id.

    move=True takes the file (uploads); otherwise it is hard-linked when it lies on the
    same file system, else copied. A file that is already in place is left alone."""
    src = Path(source)
    if not src.is_file():
        raise FileNotFoundError(f"no such file: {src}")
    vid = source_id(str(src))
    assert vid is not None
    work = data_dir() / vid
    (work / "clips").mkdir(parents=True, exist_ok=True)
    dst = media_path(work)
    if not (dst.exists() and dst.stat().st_size > 0):
        if src.suffix.lower() in _MP4_LIKE:
            if move:
                shutil.move(str(src), str(dst))
            else:
                try:
                    os.link(src, dst)
                except OSError:
                    log(f"copying {src.name} into {work} ...")
                    shutil.copy2(src, dst)
        else:
            log(f"remuxing {src.name} to MP4 (stream copy) ...")
            _remux(src, dst)
            if move:
                src.unlink(missing_ok=True)
    elif move:
        src.unlink(missing_ok=True)       # the same upload again
    info = work / "info.json"
    if not info.exists():
        info.write_text(json.dumps({"vod_id": vid, "title": title or src.stem, "streamer": "",
                                    "url": "", "source": "file", "file": src.name},
                                   ensure_ascii=False), encoding="utf-8")
    return vid


def resolve(source: str, *, log=print) -> tuple[VodInfo, Path]:
    """VodInfo and media path for a local source (adopting a path on the way)."""
    source = source.strip()
    vid = source if is_id(source) else adopt(source, log=log)
    work = data_dir() / vid
    media = media_path(work)
    if not media.exists():
        raise FileNotFoundError(f"{vid}: the video file is gone (freed or deleted) — add it again")
    meta: dict = {}
    try:
        meta = json.loads((work / "info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    return VodInfo(vod_id=vid, url="", title=meta.get("title") or vid, streamer=meta.get("streamer", "")), media
