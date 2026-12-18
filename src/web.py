"""FastAPI web interface: login, settings editor, VOD browser, job dashboard.

Auth: per-user username+password (from the USERS env var) backed by a signed
session cookie. Served under an optional URL prefix (ROOT_PATH, e.g. /vod) when
behind the suite reverse proxy — the proxy strips the prefix, so routes stay at
root and only outward links/redirects carry it via `base`.
"""
from __future__ import annotations

import json
import os
import re
import secrets as _secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from . import clip as clip_stage
from . import ingest
from . import oauth
from . import poster_client
from . import posting
from . import pricing
from . import scoring
from . import sysmon
from . import timing
from . import twitch as twitch_stage
from . import upload as upload_stage
from .config import data_dir, load_config, override_path, root_path
from .jobs import manager
from .models import TranscriptSegment

# What to keep when "freeing" a VOD (delete the heavy source, keep the output).
_FREE_KEEP = {"clips", "moments.json", "highlights.json", "highlights_archive.json", "cost.json", "info.json",
              # small files the posting panel still needs (signals, snapping, AI tags, post state)
              "posts.json", "transcript.json", "audio.json", "chat.json", "facecam.json"}
from .settings_store import (
    SETTING_KEYS,
    apply_settings,
    current_view,
    load_settings,
    save_settings,
)

_TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
_STATIC = Path(__file__).parent / "static"          # RDOC brand assets: stylesheet, fonts, favicons
# Product name next to the RDOC lockup ("RDOC <name>", brand guide chapter 14).
_TEMPLATES.env.globals["app_name"] = os.environ.get("APP_NAME", "").strip() or "TWITCH-Generator"
try:    # cache key for the stylesheet: changes whenever the file does
    _TEMPLATES.env.globals["asset_v"] = int((_STATIC / "rdoc.css").stat().st_mtime)
except OSError:
    _TEMPLATES.env.globals["asset_v"] = 0
BASE = root_path()  # external prefix, e.g. "/vod"
_UPLOAD_RESERVE = 2 * 2**30   # bytes kept free when an upload is accepted
_SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


def _vod_label(vod_id: str) -> str | None:
    """'Streamer — Stream title' from info.json, or None if not resolved yet."""
    p = data_dir() / vod_id / "info.json"
    if not p.exists():
        return None
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    title = (m.get("title") or "").strip()
    streamer = (m.get("streamer") or "").strip()
    if title and streamer:
        return f"{streamer} — {title}"
    return title or streamer or None


def _source_mb(vod_dir: Path) -> float:
    """Size of the raw VOD download (the disk hog), in MB. 0 if already freed."""
    src = vod_dir / f"{vod_dir.name}.mp4"
    if src.exists():
        return round(src.stat().st_size / 1e6, 1)
    return 0.0


def _vod_groups() -> list[dict]:
    """VODs with clips OR detected moments (for the editor), newest first."""
    out: list[dict] = []
    def touched(d: Path) -> float:
        try:
            return max((d / f).stat().st_mtime for f in ("moments.json", "info.json") if (d / f).exists())
        except (OSError, ValueError):
            return 0.0

    dirs = [d for d in data_dir().iterdir() if d.is_dir() and not d.name.startswith("_")]
    for vod_dir in sorted(dirs, key=touched, reverse=True):
        n = len(_clip_names(vod_dir))
        has_moments = (vod_dir / "moments.json").exists()
        if n or has_moments:
            cost = pricing.load_cost(vod_dir / "cost.json")
            out.append({
                "vod": vod_dir.name,
                "count": n,
                "label": _vod_label(vod_dir.name),
                "usd": cost["usd"] if cost else None,
                "src_mb": _source_mb(vod_dir),
                "kind": "file" if ingest.is_id(vod_dir.name) else "twitch",
            })
    return out


def _job_vod_id(vod: str) -> str | None:
    if ingest.is_local(vod):
        return ingest.source_id(vod)
    try:
        return twitch_stage.parse_vod_id(vod)
    except ValueError:
        return None


def _job_etas() -> dict[str, float]:
    """job_id -> seconds remaining, for running jobs that have a run.json."""
    out: dict[str, float] = {}
    for j in manager.list():
        if j.status != "running":
            continue
        vid = _job_vod_id(j.vod)
        if not vid:
            continue
        left = timing.remaining_seconds(vid)
        if left is not None:
            out[j.id] = round(left)
    return out


def _job_labels() -> dict[str, str]:
    """job_id -> 'Streamer — Title', once the VOD has been resolved."""
    out: dict[str, str] = {}
    for j in manager.list():
        vid = _job_vod_id(j.vod)
        if not vid:
            continue
        label = _vod_label(vid)
        if label:
            out[j.id] = label
    return out


def _job_costs() -> dict[str, float]:
    """job_id -> predicted Claude cost (USD), for jobs with a run.json estimate."""
    out: dict[str, float] = {}
    for j in manager.list():
        if j.status not in ("running", "queued"):
            continue
        vid = _job_vod_id(j.vod)
        if not vid:
            continue
        run = timing.read_run(vid)
        if run and run.get("est_cost"):
            out[j.id] = round(float(run["est_cost"]), 2)
    return out


def _busy_vod_ids() -> set[str]:
    """VOD ids that have a running/queued job — must not be deleted."""
    ids: set[str] = set()
    for j in manager.list():
        if j.status in ("running", "queued"):
            vid = _job_vod_id(j.vod)
            if vid:
                ids.add(vid)
    return ids


def _delete_vod(vod_id: str, *, keep_clips: bool) -> None:
    """Free the source (keep_clips) or wipe the whole VOD dir. Irreversible."""
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    root = data_dir().resolve()
    vdir = (root / vod_id).resolve()
    if not str(vdir).startswith(str(root) + os.sep) or not vdir.is_dir():
        raise HTTPException(404, "no such vod")
    if vod_id in _busy_vod_ids():
        raise HTTPException(409, "VOD is being processed — cancel the job first")
    if keep_clips:
        for child in vdir.iterdir():
            if child.name in _FREE_KEEP:
                continue
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink(missing_ok=True)
    else:
        shutil.rmtree(vdir, ignore_errors=True)


def _moments_map(vod_id: str) -> dict[int, dict]:
    """Map clip-start-second -> moment record (title/score/components)."""
    p = data_dir() / vod_id / "moments.json"
    out: dict[int, dict] = {}
    if p.exists():
        try:
            for m in json.loads(p.read_text(encoding="utf-8")):
                out[int(m["start"])] = m
        except (json.JSONDecodeError, OSError, KeyError, TypeError, ValueError):
            pass
    return out


# Category names of both analysis paths as the clips page shows them.
CAT_LABELS = {"clip": "Eigenes Video", "funny": "Humor", "interesting": "Wissen", "exciting": "Spannung", "statement": "Aussage",
              "emotional": "Emotion", "skillful": "Können"}


def _highlights_map(vod_id: str) -> dict[int, dict]:
    """start in ms -> highlight, over every engine run of this video (archive), the latest
    run winning. Not keyed by id: ids are renumbered per run."""
    vdir = data_dir() / vod_id
    out: dict[int, dict] = {}
    try:
        arch = json.loads((vdir / "highlights_archive.json").read_text(encoding="utf-8"))
        out.update({int(h["start_ms"]): h for h in arch.values()})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    try:
        rows = json.loads((vdir / "highlights.json").read_text(encoding="utf-8"))
        out.update({int(h["start_ms"]): h for h in rows})
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return out


def _highlight_view(m: dict, hmap: dict[int, dict]) -> dict | None:
    """What the clips page shows of a moment's highlight: scores 0..100 and the reason."""
    hint = str(m.get("hints") or "")
    if not hint.startswith("highlight="):
        return None
    h = hmap.get(int(round(float(m.get("start", -1)) * 1000)))
    if not h:
        return None
    s = h.get("scores") or {}
    return {"total": s.get("total"), "humor": s.get("humor"), "education": s.get("education"),
            "excitement": s.get("excitement"), "audio": s.get("audio"), "visual": s.get("visual"),
            "chat": s.get("chat"), "confidence": s.get("confidence"),
            "standalone": s.get("standalone_context"), "category": h.get("primary_category"),
            "duration": h.get("duration_seconds"), "reason": h.get("reason") or h.get("description") or ""}


def _clip_names(vod_dir: Path) -> list[str]:
    """Rendered clips plus raw pieces that are not rendered yet (render-at-post)."""
    clips_dir = vod_dir / "clips"
    names = {f.name for f in clips_dir.glob("*.mp4")} if clips_dir.is_dir() else set()
    raw_dir = clips_dir / "raw"
    if raw_dir.is_dir():
        names |= {f.name for f in raw_dir.glob("*.mp4") if f.with_suffix(".json").is_file()}
    return sorted(names)


def _clips_detail(vod_id: str) -> list[dict]:
    """Clips of one VOD joined with their moment metadata."""
    vdir = data_dir() / vod_id
    clips_dir = vdir / "clips"
    mm = _moments_map(vod_id)
    hmap = _highlights_map(vod_id)
    res: list[dict] = []
    for name in _clip_names(vdir):
        f = clips_dir / name
        rendered = f.is_file()
        raw = (clips_dir / "raw" / name).is_file()
        if not rendered:
            f = clips_dir / "raw" / name
        lead = name.split("_", 1)[0]
        m = mm.get(int(lead)) if lead.isdigit() else None
        m = m or {}
        res.append({
            "name": name,
            "rendered": rendered,
            "raw": raw,
            "size_mb": round(f.stat().st_size / 1e6, 1),
            "title": m.get("title") or f.name,
            "category": m.get("category", ""),
            "score": m.get("score"),
            "audio": m.get("audio_score"),
            "text": m.get("text_score"),
            "video": m.get("video_score"),
            "hl": _highlight_view(m, hmap),
        })
    return res


def _load_users() -> dict[str, str]:
    """USERS="alice:pw1,bob:pw2" -> {alice: pw1, bob: pw2}."""
    raw = os.environ.get("USERS", "")
    out: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        name, pw = pair.split(":", 1)
        if name.strip() and pw:
            out[name.strip()] = pw
    return out


app = FastAPI(title="TWITCH-Generator", docs_url=None, redoc_url=None)

from . import posting_web  # noqa: E402 — needs the helpers defined above
app.include_router(posting_web.router)
# Login-free on purpose: the login and legal pages need the stylesheet and fonts too.
app.mount("/static", StaticFiles(directory=str(_STATIC)), name="static")


@app.on_event("startup")
def _startup() -> None:
    apply_settings()


async def _require_login(request: Request, call_next):
    path = request.url.path  # proxy already stripped BASE; paths are unprefixed
    if (path in ("/login", "/health", "/privacy", "/terms") or path.startswith("/static/")
            or request.session.get("user")):
        return await call_next(request)
    if path.startswith("/api"):
        return JSONResponse({"detail": "auth required"}, status_code=401)
    return RedirectResponse(f"{BASE}/login", status_code=303)


def current_user(request: Request) -> str:
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "auth required")
    return user


@app.get("/health")
def health() -> JSONResponse:
    return JSONResponse({"ok": True})


# Public legal pages (no login): platform developer portals (TikTok, Meta,
# Google) require reachable Privacy Policy / Terms of Service URLs.
_LEGAL_UPDATED = "2026-10-29"


def _legal(request: Request, page: str, title: str) -> HTMLResponse:
    return _TEMPLATES.TemplateResponse(
        request, "legal.html",
        {"base": BASE, "page": page, "title": title, "updated": _LEGAL_UPDATED,
         "operator": os.environ.get("OPERATOR_NAME") or "the operator of this instance",
         "contact": os.environ.get("CONTACT_EMAIL") or ""},
    )


@app.get("/privacy", response_class=HTMLResponse)
def privacy(request: Request) -> HTMLResponse:
    return _legal(request, "privacy", "Privacy Policy")


@app.get("/terms", response_class=HTMLResponse)
def terms(request: Request) -> HTMLResponse:
    return _legal(request, "terms", "Terms of Service")


# --------------------------------------------------------------------- auth ---
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, error: str | None = None) -> HTMLResponse:
    if request.session.get("user"):
        return RedirectResponse(f"{BASE}/", status_code=303)
    return _TEMPLATES.TemplateResponse(
        request, "login.html", {"base": BASE, "error": error}
    )


@app.post("/login")
def login(request: Request, username: str = Form(...), password: str = Form(...)):
    users = _load_users()
    stored = users.get(username.strip())
    if stored and _secrets.compare_digest(password, stored):
        request.session["user"] = username.strip()
        return RedirectResponse(f"{BASE}/", status_code=303)
    return _TEMPLATES.TemplateResponse(
        request,
        "login.html",
        {"base": BASE, "error": "Invalid credentials"},
        status_code=401,
    )


@app.get("/logout")
def logout(request: Request) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse(f"{BASE}/login", status_code=303)


# ---------------------------------------------------------------- main views ---
def _llm_provider() -> str:
    """'anthropic' | 'ollama' | 'llamacpp' from config.yaml; drives the API-key hint in Settings."""
    try:
        from . import llm
        return llm.provider(load_config())
    except Exception:  # noqa: BLE001 — a broken config must not take the UI down
        return "anthropic"


def _free_gb() -> int | None:
    try:
        return int(shutil.disk_usage(data_dir()).free / 1e9)
    except OSError:
        return None


def _engine_view() -> dict:
    """Analysis settings as the start page shows them (effective values, all layers)."""
    try:
        cfg = load_config()
    except Exception:  # noqa: BLE001 — a broken config must not take the UI down
        cfg = {}
    c = cfg.get("clips") or {}
    w = scoring.weights_from(cfg)
    return {"mode": "engine" if (cfg.get("pipeline") or {}).get("mode") == "engine" else "legacy",
            "provider": _llm_provider(),
            "minimum_score": float(c.get("minimum_score", 70)), "max_count": int(c.get("max_count", 0) or 0),
            "chat_weight": round(100 * w["chat"] / (sum(w.values()) or 1)),
            "overridden": override_path().exists()}


def _write_override(update: dict) -> None:
    """Merge `update` into data/config_override.json (the config files are read-only)."""
    from .config import _merge
    p = override_path()
    try:
        cur = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cur = {}
    p.write_text(json.dumps(_merge(cur if isinstance(cur, dict) else {}, update), ensure_ascii=False, indent=2),
                 encoding="utf-8")


# Job states as the interface words them. A state is always shown as word plus colour.
STATUS_DE = {"queued": "wartet", "running": "läuft", "done": "fertig", "error": "Fehler",
             "interrupted": "unterbrochen", "cancelled": "abgebrochen"}
_TEMPLATES.env.globals["status_de"] = STATUS_DE


def _render(request: Request, vods=None, message: str | None = None, page: str = "index.html") -> HTMLResponse:
    """The three dashboard pages share one context: index.html (Start: add a video, what is
    running, what was done last), jobs.html (Aufträge), settings.html (Einstellungen)."""
    return _TEMPLATES.TemplateResponse(
        request,
        page,
        {
            "base": BASE,
            "user": request.session.get("user"),
            "settings": current_view(),
            "llm_provider": _llm_provider(),
            "engine": _engine_view(),
            "free_gb": _free_gb(),
            "platforms": oauth.all_status(),
            "jobs": manager.list(),
            "vods": vods,
            "message": message,
            "users_configured": bool(_load_users()),
            "clip_groups": _vod_groups(),
            "job_etas": _job_etas(),
            "job_labels": _job_labels(),
            "job_costs": _job_costs(),
        },
    )


@app.get("/", response_class=HTMLResponse)
def index(request: Request, msg: str | None = None, _: str = Depends(current_user)) -> HTMLResponse:
    return _render(request, message=msg)


@app.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request, msg: str | None = None, _: str = Depends(current_user)) -> HTMLResponse:
    return _render(request, message=msg, page="jobs.html")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, msg: str | None = None, _: str = Depends(current_user)) -> HTMLResponse:
    return _render(request, message=msg, page="settings.html")


@app.post("/settings")
async def update_settings(request: Request, _: str = Depends(current_user)) -> RedirectResponse:
    form = await request.form()
    stored = load_settings()
    for key, _label, secret in SETTING_KEYS:
        val = (form.get(key) or "").strip()
        # For secrets, blank means "keep existing"; plain fields blank clears.
        if secret and not val:
            continue
        stored[key] = val

    yt_file = form.get("youtube_secret_file")
    if isinstance(yt_file, UploadFile) and yt_file.filename:
        dest = data_dir() / "secrets" / "youtube_client_secret.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(await yt_file.read())
        stored["YOUTUBE_CLIENT_SECRETS"] = str(dest)

    save_settings(stored)
    return RedirectResponse(f"{BASE}/settings?msg=" + quote("Einstellungen gespeichert"), status_code=303)


@app.post("/engine")
def update_engine(mode: str = Form(...), minimum_score: float = Form(70), max_count: int = Form(12),
                  chat_weight: float = Form(0), _: str = Depends(current_user)) -> RedirectResponse:
    """Analysis path and selection thresholds for the next jobs (data/config_override.json)."""
    if mode not in ("legacy", "engine"):
        raise HTTPException(400, "mode must be legacy or engine")
    share = max(0.0, min(50.0, chat_weight)) / 100
    base = scoring.DEFAULT_WEIGHTS
    rest = sum(v for k, v in base.items() if k != "chat") or 1.0
    update: dict = {
        "pipeline": {"mode": mode},
        "clips": {"minimum_score": max(0.0, min(100.0, minimum_score)), "max_count": max(0, min(100, max_count))},
        # chat takes its share, the specification's weights keep their proportions in the rest
        "scoring": {"weights": {f"{k}_weight": (share if k == "chat" else v / rest * (1 - share))
                                for k, v in base.items()}},
    }
    # the two local servers belong to one path each: llama.cpp to the engine, Ollama (tuned
    # prompts, gpt-oss) to the fusion pipeline. The cloud provider serves both.
    if _llm_provider() != "anthropic":
        update["llm"] = {"provider": "llamacpp" if mode == "engine" else "ollama"}
    _write_override(update)
    label = "Highlight Engine" if mode == "engine" else "bisherige Analyse"
    return RedirectResponse(f"{BASE}/settings?msg=" + quote(f"Analyse für neue Aufträge: {label}"), status_code=303)


@app.post("/vods", response_class=HTMLResponse)
def search_vods(request: Request, login: str = Form(...), _: str = Depends(current_user)) -> HTMLResponse:
    apply_settings()
    try:
        vods = twitch_stage.get_user_vods(login)
        msg = f"{len(vods)} VODs von {login}" if vods else f"Keine VODs von {login} gefunden"
    except Exception as e:  # noqa: BLE001
        return _render(request, message=f"VOD-Suche fehlgeschlagen: {e}")
    return _render(request, vods=vods, message=msg)


@app.post("/jobs")
async def create_jobs(request: Request, _: str = Depends(current_user)) -> RedirectResponse:
    form = await request.form()
    no_upload = form.get("no_upload") == "on"
    selected = list(form.getlist("vod"))
    direct = (form.get("direct_vod") or "").strip()
    if direct:
        selected.append(direct)
    for vod in selected:
        manager.submit(vod, no_upload=no_upload, title=vod)
    if not selected:
        return RedirectResponse(f"{BASE}/?msg=" + quote("Kein Video gewählt: Adresse eintragen oder VOD anhaken"), status_code=303)
    return RedirectResponse(f"{BASE}/jobs", status_code=303)


@app.put("/api/upload")
async def upload_video(request: Request, name: str, no_upload: bool = True, mode: str = "",
                       _: str = Depends(current_user)) -> JSONResponse:
    """Take a video file as the raw request body (streamed to disk, never held in memory)
    and queue it like a VOD. `name` is the original file name, `mode` the analysis path
    for this video (legacy | engine, empty = the configured one) or `direct`: a finished
    short, no highlight search, the whole video becomes one clip."""
    if mode not in ("", "legacy", "engine", "direct"):
        raise HTTPException(400, "mode must be legacy, engine or direct")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(name).name).strip("._") or "video"
    if Path(safe).suffix.lower() not in ingest.VIDEO_SUFFIXES:
        raise HTTPException(415, f"Dateityp nicht unterstützt — erlaubt: {', '.join(sorted(ingest.VIDEO_SUFFIXES))}")
    updir = ingest.uploads_dir()
    updir.mkdir(parents=True, exist_ok=True)
    dest = updir / safe
    tmp = updir / f"{safe}.{_secrets.token_hex(4)}.part"      # two uploads of one name do not collide
    declared = int(request.headers.get("content-length") or 0)
    if declared and declared > shutil.disk_usage(updir).free - _UPLOAD_RESERVE:
        raise HTTPException(507, "Nicht genug freier Plattenplatz für diese Datei.")
    try:
        with tmp.open("wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        size = tmp.stat().st_size
        if size == 0:
            raise HTTPException(400, "leere Datei")
        if declared and size != declared:
            raise HTTPException(400, "Upload unvollständig — bitte erneut hochladen.")
        os.replace(tmp, dest)
    except OSError as e:
        raise HTTPException(507, f"Datei konnte nicht gespeichert werden: {e}") from e
    finally:
        tmp.unlink(missing_ok=True)
    try:
        # a remux (MKV, WebM ...) takes a while: off the event loop
        vid = await run_in_threadpool(ingest.adopt, dest, move=True, title=Path(name).stem, log=lambda s: None)
    except RuntimeError as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(415, str(e)) from e
    job = manager.submit(vid, no_upload=no_upload, title=Path(name).stem, mode=mode)
    return JSONResponse({"ok": True, "vod_id": vid, "job": job.id})


@app.post("/vods/{vod_id}/reprocess")
def reprocess_vod(vod_id: str, mode: str = Form(""), _: str = Depends(current_user)) -> RedirectResponse:
    """Run the pipeline on a video again, optionally on the other analysis path. Cached
    stages (download, transcript, signals) are reused; existing clips stay, new ones are added."""
    if not (_SAFE_NAME.match(vod_id) and (data_dir() / vod_id).is_dir()):
        raise HTTPException(404, "no such vod")
    if mode not in ("", "legacy", "engine"):
        raise HTTPException(400, "mode must be legacy or engine")
    if vod_id in _busy_vod_ids():
        raise HTTPException(409, "Für dieses Video läuft oder wartet schon ein Job.")
    if ingest.is_id(vod_id) and not ingest.media_path(data_dir() / vod_id).exists():
        raise HTTPException(409, "Die Videodatei wurde freigegeben. Bitte neu hochladen.")
    manager.submit(vod_id, no_upload=True, title=_vod_label(vod_id) or vod_id, mode=mode)
    label = {"engine": "Highlight Engine", "legacy": "bisherige Analyse"}.get(mode, "eingestellte Analyse")
    return RedirectResponse(f"{BASE}/jobs?msg=" + quote(f"Neu verarbeiten gestartet ({label})"), status_code=303)


@app.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, _: str = Depends(current_user)) -> RedirectResponse:
    manager.cancel(job_id)
    return RedirectResponse(f"{BASE}/jobs", status_code=303)


@app.post("/jobs/{job_id}/retry")
def retry_job(job_id: str, _: str = Depends(current_user)) -> RedirectResponse:
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "no such job")
    manager.retry(job_id)
    return RedirectResponse(f"{BASE}/jobs", status_code=303)


@app.post("/jobs/{job_id}/delete")
def delete_job(job_id: str, _: str = Depends(current_user)) -> RedirectResponse:
    manager.delete(job_id)
    return RedirectResponse(f"{BASE}/jobs", status_code=303)


@app.post("/jobs/clear")
def clear_jobs(_: str = Depends(current_user)) -> RedirectResponse:
    n = manager.clear_finished()
    return RedirectResponse(f"{BASE}/jobs?msg=" + quote(f"{n} erledigte Aufträge entfernt"), status_code=303)


@app.get("/api/jobs")
def api_jobs(_: str = Depends(current_user)) -> JSONResponse:
    etas = _job_etas()
    labels = _job_labels()
    costs = _job_costs()
    return JSONResponse([
        {"id": j.id, "vod": j.vod, "title": j.title, "status": j.status,
         "created": j.created, "finished": j.finished, "error": j.error,
         "eta": etas.get(j.id), "label": labels.get(j.id), "est_cost": costs.get(j.id), "mode": j.mode}
        for j in manager.list()
    ])


@app.get("/jobs/{job_id}", response_class=HTMLResponse)
def job_detail(request: Request, job_id: str, _: str = Depends(current_user)) -> HTMLResponse:
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "no such job")
    return _TEMPLATES.TemplateResponse(
        request, "job.html", {"base": BASE, "job": job}
    )


@app.get("/api/clips/{vod_id}")
def api_clips(vod_id: str, _: str = Depends(current_user)) -> JSONResponse:
    """Live clip list for one VOD — used to append clips as they finish rendering."""
    busy = any(j.status in ("running", "queued") for j in manager.list())
    return JSONResponse({"busy": busy, "clips": _clips_detail(vod_id)})


@app.get("/api/clip-groups")
def api_clip_groups(_: str = Depends(current_user)) -> JSONResponse:
    """Live VOD list for the clips index."""
    busy = any(j.status in ("running", "queued") for j in manager.list())
    return JSONResponse({"busy": busy, "groups": _vod_groups()})


@app.get("/api/jobs/{job_id}/log")
def api_job_log(job_id: str, _: str = Depends(current_user)) -> JSONResponse:
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "no such job")
    return JSONResponse({"status": job.status, "log": job.log, "error": job.error})


def _ollama_ps(cfg: dict) -> dict | None:
    """Loaded models on the local model server (name, VRAM, context) — None if unreachable/cloud.
    Named after Ollama for the templates' sake; llama.cpp answers in the same shape."""
    from . import llm
    try:
        if llm.provider(cfg) == llm.PROVIDER_LLAMACPP:
            loaded = llm.loaded_models(cfg)
            if loaded is None:
                return None
            # llama-server does not report per-model memory; the card's own counter does.
            gpu = sysmon.read().get("gpu") or {}
            return {"models": [{"name": m["name"], "size_gb": gpu.get("vram_used_gb"),
                                "vram_gb": gpu.get("vram_used_gb"), "gpu_pct": 100,
                                "context": m.get("context"), "expires_at": None} for m in loaded],
                    "base_url": str(llm.llamacpp_cfg(cfg)["base_url"]).rstrip("/")}
        if llm.provider(cfg) != llm.PROVIDER_OLLAMA:
            return None
        base = str(llm.ollama_cfg(cfg)["base_url"]).rstrip("/")
        import httpx
        r = httpx.get(f"{base}/api/ps", timeout=1.5)
        r.raise_for_status()
        models = []
        for m in r.json().get("models", []):
            size = int(m.get("size") or 0)
            vram = int(m.get("size_vram") or 0)
            models.append({
                "name": m.get("name"),
                "size_gb": round(size / 1e9, 1),
                "vram_gb": round(vram / 1e9, 1),
                "gpu_pct": round(100 * vram / size) if size else None,
                "context": m.get("context_length"),
                "expires_at": m.get("expires_at"),
            })
        return {"models": models, "base_url": base}
    except Exception:  # noqa: BLE001 — metrics are best-effort
        return None


@app.get("/api/jobs/{job_id}/metrics")
def api_job_metrics(job_id: str, _: str = Depends(current_user)) -> JSONResponse:
    """Live run metrics for the job page: metrics.json + run.json + Ollama /api/ps."""
    from . import metrics
    job = manager.get(job_id)
    if not job:
        raise HTTPException(404, "no such job")
    vid = _job_vod_id(job.vod)
    out: dict = {"status": job.status, "vod_id": vid, "metrics": None, "run": None, "ollama": None, "now": time.time()}
    if vid and _SAFE_NAME.match(vid):
        out["metrics"] = metrics.load(data_dir() / vid)
        out["run"] = timing.read_run(vid)
        try:
            cfg = load_config()
        except Exception:  # noqa: BLE001
            cfg = {}
        if job.status == "running":
            out["ollama"] = _ollama_ps(cfg)
        out["provider"] = (cfg.get("llm") or {}).get("provider", "anthropic")
        out["local"] = out["provider"] != "anthropic"
    out["system"] = sysmon.read()
    return JSONResponse(out)


@app.get("/api/system")
def api_system(_: str = Depends(current_user)) -> JSONResponse:
    """Host sensors (GPU busy/temps/power/VRAM, CPU temp/load, RAM) + loaded Ollama models."""
    try:
        cfg = load_config()
    except Exception:  # noqa: BLE001
        cfg = {}
    return JSONResponse({"now": time.time(), "system": sysmon.read(), "ollama": _ollama_ps(cfg),
                         "busy": any(j.status in ("running", "queued") for j in manager.list())})


# --------------------------------------------------------------- clips ---
@app.get("/clips", response_class=HTMLResponse)
def clips_index(request: Request, msg: str | None = None, _: str = Depends(current_user)) -> HTMLResponse:
    return _TEMPLATES.TemplateResponse(
        request, "clips_index.html", {"base": BASE, "groups": _vod_groups(), "message": msg}
    )


@app.get("/clips/{vod_id}", response_class=HTMLResponse)
def clips_vod(request: Request, vod_id: str, msg: str | None = None, _: str = Depends(current_user)) -> HTMLResponse:
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    vdir = data_dir() / vod_id
    if not vdir.is_dir():
        raise HTTPException(404, "no such vod")
    clips = _clips_detail(vod_id)  # may be empty (auto_render off → build in editor)
    cost = pricing.load_cost(data_dir() / vod_id / "cost.json")
    posts = posting.PostStore(vdir).all()
    post_state = {}
    for c in clips:
        recs = (posts.get(c["name"]) or {}).get("posts") or []
        post_state[c["name"]] = recs[-1].get("status", "") if recs else ""
    unposted = any(s != "done" for s in post_state.values())
    return _TEMPLATES.TemplateResponse(
        request, "clips_vod.html",
        {
            "base": BASE, "vod": vod_id, "clips": clips, "message": msg, "cat_labels": CAT_LABELS,
            "kind": "file" if ingest.is_id(vod_id) else "twitch",
            "label": _vod_label(vod_id),
            "usd": cost["usd"] if cost else None,
            "src_mb": _source_mb(data_dir() / vod_id),
            "tiktok": oauth.status("tiktok"),
            "posting": poster_client.configured(),
            "post_state": post_state, "unposted": unposted,
        },
    )


@app.get("/clips/{vod_id}/{filename}/edit", response_class=HTMLResponse)
def clip_work(request: Request, vod_id: str, filename: str, _: str = Depends(current_user)) -> HTMLResponse:
    """Work page for one clip: monitors and timeline stay put, the controls sit in tabs.
    All clip data comes from /api/post/...; this only says which clip and its neighbours."""
    if not (_SAFE_NAME.match(vod_id) and _SAFE_NAME.match(filename)) or not (data_dir() / vod_id).is_dir():
        raise HTTPException(404, "no such clip")
    clips = _clips_detail(vod_id)
    i = next((k for k, c in enumerate(clips) if c["name"] == filename), None)
    if i is None:
        raise HTTPException(404, "no such clip")
    return _TEMPLATES.TemplateResponse(
        request, "clip_work.html",
        {
            "base": BASE, "vod": vod_id, "name": filename, "title": clips[i]["title"],
            "label": _vod_label(vod_id),
            "prev": clips[i - 1]["name"] if i else None,
            "next": clips[i + 1]["name"] if i + 1 < len(clips) else None,
            "index": i + 1, "count": len(clips),
            "posting": poster_client.configured(),
        },
    )


@app.post("/clips/{vod_id}/{filename}/tiktok")
def clip_to_tiktok(vod_id: str, filename: str, _: str = Depends(current_user)) -> RedirectResponse:
    """Send one rendered clip to TikTok (inbox draft by default, see upload.tiktok in config)."""
    if not (_SAFE_NAME.match(vod_id) and _SAFE_NAME.match(filename) and filename.endswith(".mp4")):
        raise HTTPException(400, "bad name")
    clips_root = (data_dir() / vod_id / "clips").resolve()
    path = (clips_root / filename).resolve()
    if not str(path).startswith(str(clips_root) + os.sep) or not path.is_file():
        raise HTTPException(404, "no such clip")
    tt = (load_config().get("upload") or {}).get("tiktok") or {}
    title = next((c["title"] for c in _clips_detail(vod_id) if c["name"] == filename), filename)
    res = upload_stage.tiktok_send(path, title=title, mode=str(tt.get("mode", "draft")),
                                   privacy=str(tt.get("privacy_level", "SELF_ONLY")))
    msg = f"TikTok: {res.url}" if res.ok else f"TikTok failed: {res.error}"
    return RedirectResponse(f"{BASE}/clips/{vod_id}?msg=" + quote(msg), status_code=303)


def _moments_list(vod_id: str) -> list[dict]:
    """Highlight windows [{start,end,title,category}] for the editor's quick-jump."""
    p = data_dir() / vod_id / "moments.json"
    out: list[dict] = []
    if p.exists():
        try:
            for m in json.loads(p.read_text(encoding="utf-8")):
                out.append({
                    "start": round(float(m["start"]), 2),
                    "end": round(float(m["end"]), 2),
                    "title": m.get("title", ""),
                    "category": m.get("category", ""),
                })
        except (json.JSONDecodeError, OSError, KeyError, TypeError, ValueError):
            pass
    return sorted(out, key=lambda x: x["start"])


def _load_facecam(vod_id: str) -> dict | None:
    p = data_dir() / vod_id / "facecam.json"
    if p.exists():
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d or None
        except (json.JSONDecodeError, OSError):
            pass
    return None


def _file_iter(path: Path, start: int, end: int, chunk: int = 1 << 20):
    """Yield bytes [start, end] of a file in chunks (for HTTP Range responses)."""
    with open(path, "rb") as f:
        f.seek(start)
        remaining = end - start + 1
        while remaining > 0:
            data = f.read(min(chunk, remaining))
            if not data:
                break
            remaining -= len(data)
            yield data


# --- editor preview proxy -----------------------------------------------------
# The raw VOD is multi-GB and usually not faststart, so browsers can't scrub it.
# We build a small 480p faststart proxy once and serve THAT to the editor. The
# proxy shares the original's timeline, so trim times/box fractions map 1:1 back
# to the full-res source at render time.
_proxy_state: dict[str, str] = {}   # vod_id -> "building" | "error"
_proxy_lock = threading.Lock()


def _proxy_path(vod_id: str) -> Path:
    return data_dir() / vod_id / "edit_proxy.mp4"


def _build_proxy(vod_id: str) -> None:
    src = data_dir() / vod_id / f"{vod_id}.mp4"
    out = _proxy_path(vod_id)
    tmp = out.parent / "edit_proxy.part.mp4"
    state = "error: unknown"
    try:
        p = subprocess.run(
            ["ffmpeg", "-y", "-nostdin", "-i", str(src),
             "-vf", "scale=-2:480", "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "28", "-c:a", "aac", "-b:a", "96k",
             "-movflags", "+faststart", str(tmp)],
            capture_output=True, text=True,
        )
        if p.returncode == 0 and tmp.exists():
            os.replace(tmp, out)
            state = "ready"
        else:
            try:
                (out.parent / "proxy_build.log").write_text(p.stderr or "", encoding="utf-8")
            except OSError:
                pass
            tail = [ln for ln in (p.stderr or "").splitlines() if ln.strip()]
            state = "error: " + (tail[-1][:200] if tail else f"ffmpeg exit {p.returncode}")
            tmp.unlink(missing_ok=True)
    except FileNotFoundError:
        state = "error: ffmpeg not found"
    except Exception as e:  # noqa: BLE001
        state = f"error: {e}"
        tmp.unlink(missing_ok=True)
    with _proxy_lock:
        _proxy_state[vod_id] = state


@app.get("/proxy/{vod_id}/status")
def proxy_status(vod_id: str, _: str = Depends(current_user)) -> JSONResponse:
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    if _proxy_path(vod_id).exists():
        return JSONResponse({"state": "ready"})
    with _proxy_lock:
        s = _proxy_state.get(vod_id, "none")
    if s.startswith("error"):
        return JSONResponse({"state": "error", "detail": s[7:] if len(s) > 7 else s})
    return JSONResponse({"state": s})


@app.post("/proxy/{vod_id}")
def proxy_build(vod_id: str, _: str = Depends(current_user)) -> JSONResponse:
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    if _proxy_path(vod_id).exists():
        return JSONResponse({"state": "ready"})
    if not (data_dir() / vod_id / f"{vod_id}.mp4").exists():
        raise HTTPException(404, "source video not available")
    with _proxy_lock:
        if _proxy_state.get(vod_id) == "building":
            return JSONResponse({"state": "building"})
        _proxy_state[vod_id] = "building"
    threading.Thread(target=_build_proxy, args=(vod_id,), daemon=True).start()
    return JSONResponse({"state": "building"})


@app.get("/source/{vod_id}")
def source_video(vod_id: str, request: Request, _: str = Depends(current_user)):
    """Serve the 480p faststart editor proxy with HTTP Range (206).

    Starlette's FileResponse doesn't reliably honour Range; we handle it here so
    the browser can seek. Build the proxy first via POST /proxy/{vod_id}.
    """
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    src = _proxy_path(vod_id).resolve()
    root = (data_dir() / vod_id).resolve()
    if not str(src).startswith(str(root) + os.sep) or not src.is_file():
        raise HTTPException(404, "preview not ready — build it first")

    size = src.stat().st_size
    range_header = request.headers.get("range")
    if not range_header:
        return FileResponse(src, media_type="video/mp4",
                            headers={"Accept-Ranges": "bytes"})

    # "bytes=START-END", "bytes=START-", or suffix "bytes=-N" (last N bytes —
    # browsers use this to fetch the moov atom of a non-faststart mp4).
    try:
        unit, _, rng = range_header.partition("=")
        if unit.strip() != "bytes":
            raise ValueError
        start_s, _, end_s = rng.partition("-")
        if start_s == "":
            if end_s == "":
                raise ValueError
            length = int(end_s)              # suffix range: final `length` bytes
            if length <= 0:
                raise ValueError
            start = max(0, size - length)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        raise HTTPException(416, "invalid range")
    end = min(end, size - 1)
    if start < 0 or start > end or start >= size:
        return JSONResponse({"detail": "range not satisfiable"}, status_code=416,
                            headers={"Content-Range": f"bytes */{size}"})

    headers = {
        "Content-Range": f"bytes {start}-{end}/{size}",
        "Accept-Ranges": "bytes",
        "Content-Length": str(end - start + 1),
        "Cache-Control": "no-store",
    }
    return StreamingResponse(_file_iter(src, start, end), status_code=206,
                             headers=headers, media_type="video/mp4")


@app.get("/edit/{vod_id}", response_class=HTMLResponse)
def editor(request: Request, vod_id: str, _: str = Depends(current_user)) -> HTMLResponse:
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    src = data_dir() / vod_id / f"{vod_id}.mp4"
    c = (load_config().get("clip") or {})
    return _TEMPLATES.TemplateResponse(
        request, "edit.html",
        {
            "base": BASE, "vod": vod_id, "label": _vod_label(vod_id),
            "moments": _moments_list(vod_id),
            "facecam": _load_facecam(vod_id),
            "has_source": src.exists(),
            "proxy_ready": _proxy_path(vod_id).exists(),
            "width": c.get("width", 1080), "height": c.get("height", 1920),
        },
    )


@app.post("/render/{vod_id}")
def render_clip_custom(
    vod_id: str,
    start: float = Form(...), end: float = Form(...),
    layout: str = Form("split"), subtitles: str | None = Form(None),
    title: str = Form(""),
    cam_x: float = Form(0.0), cam_y: float = Form(0.0),
    cam_w: float = Form(0.22), cam_h: float = Form(0.22),
    game_x: float = Form(0.0), game_y: float = Form(0.0),
    game_w: float = Form(1.0), game_h: float = Form(1.0),
    _: str = Depends(current_user),
) -> JSONResponse:
    """Render one clip on demand from the editor's trim + crop selection."""
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    src = data_dir() / vod_id / f"{vod_id}.mp4"
    if not src.exists():
        raise HTTPException(404, "source video not available")
    duration = end - start
    if duration < 0.5:
        raise HTTPException(400, "clip too short")

    cfg = load_config().get("clip") or {}
    segments = None
    if subtitles == "on":
        tp = data_dir() / vod_id / "transcript.json"
        if tp.exists():
            try:
                segments = [TranscriptSegment(**s)
                            for s in json.loads(tp.read_text(encoding="utf-8"))]
            except (json.JSONDecodeError, OSError, TypeError):
                segments = None

    safe = clip_stage.slug(title or "clip")
    name = f"{int(start)}_edit_{safe}.mp4"
    out_path = data_dir() / vod_id / "clips" / name
    try:
        clip_stage.render_custom(
            src, out_path,
            start=start, duration=duration,
            width=cfg.get("width", 1080), height=cfg.get("height", 1920),
            layout="split" if layout == "split" else "crop",
            facecam={"x": cam_x, "y": cam_y, "w": cam_w, "h": cam_h},
            game={"x": game_x, "y": game_y, "w": game_w, "h": game_h},
            segments=segments, burn_subtitles=(subtitles == "on"), title=title,
        )
    except Exception as e:  # noqa: BLE001
        raise HTTPException(500, f"render failed: {e}")
    return JSONResponse({"ok": True, "name": name})


@app.get("/frame/{vod_id}")
def frame_image(vod_id: str, _: str = Depends(current_user)) -> FileResponse:
    """A representative source frame for the facecam picker."""
    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    vdir = data_dir() / vod_id
    frames = sorted((vdir / "frames").glob("f_*.jpg"))
    if frames:
        return FileResponse(frames[len(frames) // 2], media_type="image/jpeg")
    preview = vdir / "facecam_preview.jpg"
    if preview.exists():
        return FileResponse(preview, media_type="image/jpeg")
    src = vdir / f"{vod_id}.mp4"
    if src.exists():
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", "60", "-i", str(src),
                 "-frames:v", "1", "-q:v", "3", str(preview)],
                check=True, capture_output=True,
            )
        except (subprocess.CalledProcessError, OSError):
            pass
        if preview.exists():
            return FileResponse(preview, media_type="image/jpeg")
    raise HTTPException(404, "no frame available — process this VOD first")


@app.get("/facecam/{vod_id}", response_class=HTMLResponse)
def facecam_picker(request: Request, vod_id: str, _: str = Depends(current_user)) -> HTMLResponse:
    """Picture regions for the vertical clip: facecam box, content box, layout."""
    from . import regions

    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    vdir = data_dir() / vod_id
    layout = (load_config().get("clip") or {}).get("layout", "split")
    layout = layout if layout in ("split", "crop") else "split"
    own = regions.load_vod(vdir, layout)
    default = regions.load_default(data_dir(), layout)
    spec = own or default
    if not spec:  # nothing picked yet: start from the auto-detected facecam, if any
        auto = _load_facecam(vod_id) or {}
        cam = ({k: float(auto[k]) for k in ("x", "y", "w", "h")}
               if all(k in auto for k in ("x", "y", "w", "h")) else None)
        spec = {"layout": layout, "cam": cam, "game": None, "top": 0.5}
    return _TEMPLATES.TemplateResponse(
        request, "facecam.html",
        {"base": BASE, "vod": vod_id, "label": _vod_label(vod_id), "spec": spec,
         "source": "vod" if own else "default" if default else "auto"},
    )


@app.post("/facecam/{vod_id}")
def facecam_save(vod_id: str, body: dict = Body(...), _: str = Depends(current_user)) -> JSONResponse:
    """Save the picked regions for this VOD (optionally as the default for new VODs).

    They override auto-detection on the next pipeline render and are the starting
    boxes in the post panel."""
    from . import regions

    if not _SAFE_NAME.match(vod_id):
        raise HTTPException(404, "no such vod")
    vdir = data_dir() / vod_id
    if not vdir.is_dir():
        raise HTTPException(404, "no such vod")
    try:
        spec = regions.save(vdir, body.get("spec") or {}, as_default=bool(body.get("as_default")))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except OSError:
        raise HTTPException(500, "could not save")
    return JSONResponse({"ok": True, "spec": spec})


@app.post("/vods/{vod_id}/free")
def free_vod(vod_id: str, _: str = Depends(current_user)) -> RedirectResponse:
    """Delete the raw source download + intermediates, keep the rendered clips."""
    _delete_vod(vod_id, keep_clips=True)
    return RedirectResponse(f"{BASE}/clips?msg=" + quote(f"VOD {vod_id}: source freed"), status_code=303)


@app.post("/vods/{vod_id}/delete")
def delete_vod(vod_id: str, _: str = Depends(current_user)) -> RedirectResponse:
    """Wipe the whole VOD directory, including rendered clips. Irreversible."""
    _delete_vod(vod_id, keep_clips=False)
    return RedirectResponse(f"{BASE}/clips?msg=" + quote(f"VOD {vod_id}: deleted"), status_code=303)


@app.get("/clips/{vod_id}/{filename}")
def clip_file(vod_id: str, filename: str, raw: int = 0,
              _: str = Depends(current_user)) -> FileResponse:
    """Serve a clip inline (Range-capable) so it previews and downloads.

    A clip that is not rendered yet answers with its raw piece; `?raw=1` asks for
    the raw piece even when a rendered version exists."""
    if not (_SAFE_NAME.match(vod_id) and _SAFE_NAME.match(filename) and filename.endswith(".mp4")):
        raise HTTPException(400, "bad name")
    clips_root = (data_dir() / vod_id / "clips").resolve()
    path = (clips_root / filename).resolve()
    if not str(path).startswith(str(clips_root) + os.sep):
        raise HTTPException(404, "no such clip")
    raw_piece = clips_root / "raw" / filename
    if (raw or not path.is_file()) and raw_piece.is_file():
        path = raw_piece
    if not path.is_file():
        raise HTTPException(404, "no such clip")
    return FileResponse(path, media_type="video/mp4")


# ------------------------------------------------------ OAuth connect ---
@app.get("/oauth/{platform}/start")
def oauth_start(platform: str, request: Request, _: str = Depends(current_user)) -> RedirectResponse:
    if platform not in oauth.PLATFORMS:
        raise HTTPException(404, "unknown platform")
    if not oauth.configured(platform):
        return RedirectResponse(f"{BASE}/settings?msg=" + quote(f"{platform}: set PUBLIC_URL + client id/secret in Settings first"),
            status_code=303,
        )
    state = _secrets.token_urlsafe(24)
    request.session[f"oauth_state_{platform}"] = state
    return RedirectResponse(oauth.build_auth_url(platform, state), status_code=303)


@app.get("/oauth/{platform}/callback")
def oauth_callback(
    request: Request,
    platform: str,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    _: str = Depends(current_user),
) -> RedirectResponse:
    expected = request.session.pop(f"oauth_state_{platform}", None)
    if error:
        msg = f"{platform} connect denied: {error}"
    elif not code or not state or state != expected:
        msg = f"{platform} connect failed: state mismatch"
    else:
        try:
            oauth.exchange_code(platform, code)
            msg = f"{platform} connected"
        except Exception as e:  # noqa: BLE001
            msg = f"{platform} connect failed: {e}"
    return RedirectResponse(f"{BASE}/settings?msg=" + quote(msg), status_code=303)


@app.post("/oauth/{platform}/disconnect")
def oauth_disconnect(platform: str, _: str = Depends(current_user)) -> RedirectResponse:
    oauth.disconnect(platform)
    return RedirectResponse(f"{BASE}/settings?msg=" + quote(f"{platform} disconnected"), status_code=303)


# Middleware order matters: Starlette runs the LAST-added middleware first
# (outermost). SessionMiddleware must run before _require_login so request.session
# is populated when the auth gate checks it — hence it is added last.
app.add_middleware(BaseHTTPMiddleware, dispatch=_require_login)
app.add_middleware(
    SessionMiddleware,
    secret_key=os.environ.get("SESSION_SECRET") or _secrets.token_hex(32),
    same_site="lax",
    https_only=False,  # TLS terminates at the proxy; cookie rides HTTPS proxy<->browser.
)
