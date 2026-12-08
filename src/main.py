"""CLI orchestrator: runs the full VOD -> clips -> upload pipeline (or single stages)."""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from rich.console import Console

from . import analyze as analyze_stage
from . import audio as audio_stage
from . import chat as chat_stage
from . import clip as clip_stage
from . import extract as extract_stage
from . import ingest
from . import llm
from . import metrics
from . import pricing
from . import refine as refine_stage
from . import regions
from . import score as score_stage
from . import semantic as semantic_stage
from . import timing
from . import transcribe as transcribe_stage
from . import twitch as twitch_stage
from . import upload as upload_stage
from . import vad as vad_stage
from . import vision as vision_stage
from .config import data_dir, load_config
from .models import Moment


def _fmt_dur(seconds: float) -> str:
    seconds = int(max(0, seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"

console = Console()


def _vod_workdir(vod_id: str) -> Path:
    d = data_dir() / vod_id
    (d / "clips").mkdir(parents=True, exist_ok=True)
    return d


def _finish(work: Path, t0: float, vod_seconds: float, meter: pricing.CostMeter) -> float:
    elapsed = time.time() - t0
    timing.record(vod_seconds, elapsed)
    pricing.record_cost(vod_seconds, meter.usd)
    meter.save(work / "cost.json")
    m = metrics.current()
    if m is not None:
        m.stage("done")
    return elapsed


def _transcribe(media: Path, work: Path, cfg: dict, log, on_progress=None):
    w = cfg.get("whisper", {})
    return transcribe_stage.transcribe(
        media, work / "transcript.json",
        model=w.get("model", "small"),
        device=w.get("device", "cpu"),
        compute_type=w.get("compute_type", "int8"),
        language=w.get("language"),
        cpu_threads=w.get("cpu_threads", 2),
        chunk_seconds=w.get("chunk_seconds", 1800),
        beam_size=w.get("beam_size", 1),
        on_progress=on_progress,
        backend=w.get("backend", transcribe_stage.BACKEND_FASTER),
        server_url=w.get("server_url"),
        request_timeout=float(w.get("request_timeout_seconds", 3600)),
        log=log,
        # app-side VAD: only meaningful for the whisper.cpp server (faster-whisper filters itself)
        vad=bool((cfg.get("transcription") or {}).get("vad", False)),
        vad_options=vad_stage.options(cfg),
    )


def _log_highlights(highlights, cfg: dict, log) -> None:
    log(f"{len(highlights)} highlights (total >= {semantic_stage.settings(cfg)['minimum_score']:.0f})")
    for h in highlights:
        s = h.scores
        log(f"  [{h.start_ms / 1000:.0f}s {h.duration_seconds:.0f}s {h.primary_category} total={s.total:.1f}] {h.title}"
            f"  (humor={s.humor:.0f} edu={s.education:.0f} exc={s.excitement:.0f} audio={s.audio} "
            f"conf={s.confidence:.0f} alone={s.standalone_context:.0f})")


def _cut_raw(media: Path, work: Path, moments: list, cfg: dict, log, on_done=None) -> None:
    """Raw pieces (stream copy) for clip.render: on_post; the vertical render happens in the post panel."""
    margin = float((cfg.get("clip") or {}).get("raw_margin", 20.0))
    for i, m in enumerate(moments, 1):
        pad_start, pad_end = clip_stage.pads(cfg, m)
        info_raw = clip_stage.cut_raw(
            media, work / "clips" / "raw", clip_stage.clip_name(m),
            max(0.0, m.start - pad_start - margin), m.end + pad_end + margin,
        )
        if on_done:
            on_done(i)
        log(f"  raw piece {clip_stage.clip_name(m)} {info_raw['start']:.1f}-{info_raw['end']:.1f} s")


def _with_kept(work: Path, moments: list) -> list:
    """The new moments plus the earlier ones whose clip still exists.

    Processing a video again (other analysis path, other settings) must not orphan the
    clips of the run before: clips page and post panel find a clip's moment by its start
    second in moments.json. An earlier moment at the same start second is replaced."""
    try:
        old = json.loads((work / "moments.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return moments
    fields = set(Moment.__dataclass_fields__)
    taken = {int(m.start) for m in moments}
    kept = []
    for raw in old if isinstance(old, list) else []:
        try:
            m = Moment(**{k: v for k, v in raw.items() if k in fields})
        except TypeError:
            continue
        name = clip_stage.clip_name(m) + ".mp4"
        if int(m.start) not in taken and ((work / "clips" / name).is_file() or (work / "clips" / "raw" / name).is_file()):
            kept.append(m)
            taken.add(int(m.start))
    return list(moments) + kept


MODES = ("legacy", "engine", "direct")


def direct_moment(info, media: Path, work: Path, log) -> Moment | None:
    """pipeline.mode "direct": the video already is the clip (a finished short). No
    highlight search; one moment over the whole file, so cut, caption, tags and posting
    work as for any clip. A portrait video keeps its whole frame unless regions were picked."""
    dur = timing.probe_duration(media)
    if dur <= 0:
        log(f"[red]cannot read the length of {media.name}")
        return None
    size = clip_stage.probe_size(media)
    if size and size[1] > size[0] and regions.load_vod(work) is None:
        full = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
        try:
            regions.save(work, {"layout": "crop", "cam": full, "game": full, "top": 0.5})
            log(f"portrait video {size[0]}x{size[1]}: whole frame is kept (layout crop)")
        except ValueError as e:
            log(f"[yellow]could not preset the picture regions ({e})")
    return Moment(start=0.0, end=round(dur, 3), category="clip", score=1.0,
                  title=(info.title or info.vod_id)[:80],
                  reason="Eigenes Video, ohne Highlight-Analyse übernommen", hints="direct")


def apply_mode(cfg: dict, mode: str | None) -> dict:
    """Config with the analysis path forced for this run (`--mode`). The local model
    servers follow the path (engine = llama.cpp, legacy = Ollama); the cloud provider stays."""
    if mode not in MODES:
        return cfg
    out = dict(cfg)
    out["pipeline"] = {**(cfg.get("pipeline") or {}), "mode": mode}
    if mode != "direct" and llm.provider(cfg) != "anthropic":
        out["llm"] = {**(cfg.get("llm") or {}),
                      "provider": llm.PROVIDER_LLAMACPP if mode == "engine" else llm.PROVIDER_OLLAMA}
    return out


STAGES = ("transcribe", "analyze", "rate", "score", "cut")


def _stage_signal(work: Path, name: str) -> list:
    """A cached signal (audio.json / chat.json: [[t, score], ...] under "data"); [] when absent."""
    try:
        data = json.loads((work / name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get("data") if isinstance(data, dict) else data
    try:
        return [(float(t), float(v)) for t, v in rows or []]
    except (TypeError, ValueError):
        return []


def run_stage(name: str, vod: str, cfg: dict, console: Console = console) -> int:
    """One stage of the highlight engine on a video that is already on disk.

    transcribe  VAD + Whisper → transcript.json
    analyze     windowed analysis → semantic.json (resumes), prints the merged candidates
    rate        analyze (cached) + global rating + scoring → highlights.json, moments.json
    score       totals and selection again from the stored ratings, no model call
                (after changing weights or thresholds)
    cut         raw pieces for moments.json
    """
    log = console.print
    vid = ingest.source_id(vod) if ingest.is_local(vod) else twitch_stage.parse_vod_id(vod)
    work = data_dir() / str(vid)
    if not work.is_dir():
        log(f"[red]{work} does not exist — run the pipeline on this video once first")
        return 1
    media = ingest.media_path(work)

    def segments():
        segs = transcribe_stage.load_cached(work / "transcript.json")
        if segs is None:
            log(f"[red]no transcript.json in {work} — run stage transcribe first")
        return segs

    if name == "transcribe":
        if not media.exists():
            log(f"[red]{media} is missing (source freed?)")
            return 1
        segs = _transcribe(media, work, cfg, log)
        log(f"{len(segs)} segments, {sum(1 for s in segs if s.words)} with word timestamps")
        return 0
    if name in ("analyze", "rate", "score"):
        segs = segments()
        if segs is None:
            return 1
        audio, chat = _stage_signal(work, "audio.json"), _stage_signal(work, "chat.json")
        if name == "analyze":
            s = semantic_stage.settings(cfg)
            passages = semantic_stage.analyze_windows(segs, cfg, work / "semantic.json",
                                                      meter=pricing.CostMeter(), log=log)
            cands = semantic_stage.merge(passages, s["max_len"], s["max_candidates"])
            llm.unload(cfg, "analyze")
            log(f"{len(passages)} passages → {len(cands)} candidates")
            for c in cands:
                log(f"  [{c.start:.0f}-{c.end:.0f}s speech={c.speech:.0f}] {c.title}")
            return 0
        if name == "rate":
            highlights = semantic_stage.run(segs, cfg, work, audio=audio, chat=chat,
                                            meter=pricing.CostMeter(), log=log)
        else:
            cpath = work / "semantic_candidates.json"
            if not cpath.exists():
                log(f"[red]no semantic_candidates.json in {work} — run stage rate first")
                return 1
            rated = [semantic_stage.Candidate(**c)
                     for c in json.loads(cpath.read_text(encoding="utf-8")).get("rated", [])]
            highlights = semantic_stage.assemble(rated, segs, cfg, audio=audio, chat=chat)
            semantic_stage.save(highlights, work / "highlights.json")
        score_stage.save_moments(_with_kept(work, semantic_stage.to_moments(highlights)), work / "moments.json")
        _log_highlights(highlights, cfg, log)
        return 0
    if name == "cut":
        mpath = work / "moments.json"
        if not (media.exists() and mpath.exists()):
            log(f"[red]need {media.name} and moments.json in {work}")
            return 1
        moments = [Moment(**m) for m in json.loads(mpath.read_text(encoding="utf-8"))]
        _cut_raw(media, work, moments, cfg, log)
        return 0
    log(f"[red]unknown stage {name} — one of: {', '.join(STAGES)}")
    return 2


def run_pipeline(vod_url: str, cfg: dict, *, no_upload: bool, console: Console = console) -> int:
    t0 = time.time()
    meter = pricing.CostMeter()
    log = console.print
    log(f"[cyan]backends:[/] {llm.describe(cfg)}")

    local = ingest.is_local(vod_url)
    if local:
        console.rule("[bold]1/7 Local file — take over")
        info, media = ingest.resolve(vod_url, log=log)
        work = _vod_workdir(info.vod_id)
        mx = metrics.start(work)
        mx.stage("download")
        log(f"file {info.vod_id} — {info.title}")
    else:
        console.rule("[bold]1/7 Twitch — resolve + download")
        info = twitch_stage.fetch_vod_info(vod_url)
        work = _vod_workdir(info.vod_id)
        mx = metrics.start(work)
        mx.stage("download")
        # Persist VOD metadata early so the web UI can label jobs/clips by stream.
        try:
            (work / "info.json").write_text(
                json.dumps({"vod_id": info.vod_id, "title": info.title,
                            "streamer": info.streamer, "url": info.url}),
                encoding="utf-8",
            )
        except OSError:
            pass
        log(f"VOD {info.vod_id} — {info.title or '(no title)'} — {info.streamer}")

        dl = cfg.get("download", {})
        media = twitch_stage.download_vod(
            info, work, fmt=dl.get("format", "best"), reuse=dl.get("reuse_existing", True)
        )
    log(f"media: {media}")
    # Twitch delivers fragmented MP4; opening that costs a full read of the file on
    # every ffmpeg call (extract, each render, each preview). Fix it once.
    if clip_stage.is_fragmented(media):
        t_fix = time.time()
        if clip_stage.make_seekable(media, log):
            log(f"made the download seekable in {_fmt_dur(time.time() - t_fix)}")

    # Predict total processing time + Claude cost from VOD length (learned).
    vod_seconds = info.duration or timing.probe_duration(media)
    eta = timing.estimate_seconds(vod_seconds)
    est_cost = pricing.estimate_cost(vod_seconds)
    if eta:
        timing.write_run(work, started=t0, vod_seconds=vod_seconds,
                         eta_seconds=eta, est_cost=est_cost)
        log(
            f"[cyan]estimated ~{_fmt_dur(eta)} · ~${est_cost:.2f} Claude[/] "
            f"(VOD {_fmt_dur(vod_seconds)}, factor {timing.factor():.2f})"
        )

    console.rule("[bold]2/7 Extract — one decode pass (wav chunks, frames, loudness)")
    mx.stage("extract")
    extract_stage.prepare(media, work, cfg, log=log)

    console.rule("[bold]3/7 Signals — Whisper ∥ chat ∥ audio ∥ vision")
    mx.stage("signals")
    vcfg = cfg.get("vision", {})
    direct = (cfg.get("pipeline") or {}).get("mode") == "direct"

    def _chat():
        if local or not cfg.get("chat", {}).get("enabled", True):
            return []          # a file has no chat replay: the signal is not available
        try:
            sig = chat_stage.run(info.vod_id, work, cfg, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"[yellow]chat signal failed ({type(e).__name__}: {e}) — continuing without it")
            return []
        log(f"  chat: {len(sig)} buckets, {sum(1 for _, s in sig if s >= 0.5)} spikes")
        return sig

    def _audio():
        if not cfg.get("audio", {}).get("enabled", True):
            return []
        try:
            sig = audio_stage.run(media, work, cfg)
        except Exception as e:  # noqa: BLE001
            log(f"[yellow]audio signal failed ({type(e).__name__}: {e}) — continuing without it")
            return []
        log(f"  audio: {len(sig)} buckets, {sum(1 for _, s in sig if s >= 0.5)} bursts")
        return sig

    # vision.mode: "grid" scores a frame every interval_seconds (alongside Whisper);
    # "candidates" looks only at the candidates found by speech/chat/audio, later on.
    vmode = vcfg.get("mode", "grid")

    def _vision():
        if direct or not vcfg.get("enabled", True) or vmode != "grid":
            return []
        try:
            frames = vision_stage.run(media, work, cfg, meter=meter, log=log)
        except Exception as e:  # noqa: BLE001
            log(f"[yellow]vision signal failed ({type(e).__name__}: {e}) — continuing without it")
            return []
        thr = vcfg.get("highlight_threshold", 0.5)
        log(f"  vision: {len(frames)} frames, {sum(1 for f in frames if f.visual_score >= thr)} above threshold")
        return frames

    def _whisper_progress(done: int, total: int) -> None:
        if done == 0:
            log(f"  whisper: {total} chunk(s)")
        else:
            log(f"  whisper: chunk {done}/{total}")

    # API/network-bound signals run alongside the CPU-bound transcription.
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_chat = pool.submit(_chat)
        f_audio = pool.submit(_audio)
        f_vision = pool.submit(_vision)
        segments = _transcribe(media, work, cfg, log, _whisper_progress)
        log(f"  whisper: {len(segments)} segments")
        chat_sig = f_chat.result()
        audio_sig = f_audio.result()
        vision_frames = f_vision.result()

    # pipeline.mode "engine": the highlight engine's path (ARCHITECTURE.md): windowed
    # semantic analysis, one global rating, deterministic 0..100 totals → highlights.json.
    # Anything else keeps the fusion pipeline below.
    if direct:
        console.rule("[bold]4/7 No highlight analysis — the video is the clip")
        m = direct_moment(info, media, work, log)
        moments = [m] if m else []
        if moments:
            score_stage.save_moments(_with_kept(work, moments), work / "moments.json")
            log(f"1 clip over the whole video ({_fmt_dur(m.end)}), {len(segments)} transcript segments for captions and tags")
    elif (cfg.get("pipeline") or {}).get("mode") == "engine":
        console.rule("[bold]4/7 Semantic analysis — windows, merge, rating, scoring")
        mx.stage("analyze")
        highlights = semantic_stage.run(segments, cfg, work, audio=audio_sig, chat=chat_sig,
                                        meter=meter, log=log, on_stage=mx.stage) if segments else []
        moments = semantic_stage.to_moments(highlights)
        score_stage.save_moments(_with_kept(work, moments), work / "moments.json")
        meter.save(work / "cost.json")
        log(f"[cyan]LLM cost ~${meter.usd:.4f}[/] ({meter.calls} calls, "
            f"{meter.input_tokens} in / {meter.output_tokens} out tokens)")
        _log_highlights(highlights, cfg, log)
    else:
        console.rule("[bold]4/7 LLM — transcript candidates")
        mx.stage("analyze")
        a = cfg.get("analyze", {})
        max_clips = int(a.get("max_clips", 10))
        factor = int(cfg.get("score", {}).get("candidate_factor", 3))
        text_moments = analyze_stage.analyze(
            segments,
            model=a.get("model", "claude-sonnet-4-6"),
            categories=a.get("categories", ["funny", "emotional", "exciting", "skillful"]),
            max_clips=max_clips * factor,
            min_clip_seconds=a.get("min_clip_seconds", 15),
            max_clip_seconds=a.get("max_clip_seconds", 60),
            meter=meter,
            cfg=cfg,
            log=log,
        ) if segments else []
        log(f"{len(text_moments)} text candidates")

        console.rule("[bold]5/7 Fuse + refine")
        mx.stage("refine")
        targeted = vcfg.get("enabled", True) and vmode == "candidates"
        if targeted:
            pre = score_stage.fuse(text_moments, [], audio_sig, chat_sig, cfg)
            try:
                vision_frames = vision_stage.run_candidates(
                    media, work, [score_stage.peak_time(m, chat_sig, audio_sig) for m in pre],
                    cfg, meter=meter, log=log)
            except Exception as e:  # noqa: BLE001
                log(f"[yellow]vision signal failed ({type(e).__name__}: {e}) — continuing without it")
                vision_frames = []
        candidates = score_stage.fuse(text_moments, vision_frames, audio_sig, chat_sig, cfg,
                                      spawn_video=not targeted)
        score_stage.save_moments(candidates, work / "candidates.json")
        log(f"{len(candidates)} fused candidates")
        moments = refine_stage.refine(candidates, segments, cfg, meter=meter, log=log)
        score_stage.save_moments(_with_kept(work, moments), work / "moments.json")
        meter.save(work / "cost.json")
        log(
            f"[cyan]LLM cost ~${meter.usd:.4f}[/] "
            f"({meter.calls} calls, {meter.input_tokens + meter.cache_read_tokens + meter.cache_write_tokens} in / {meter.output_tokens} out tokens)"
        )
        log(f"{len(moments)} highlights")
        for m in moments:
            log(
                f"  [{m.start:.0f}s {m.category} {m.score:.2f}] {m.title}"
                f"  (c={m.chat_score:.2f} a={m.audio_score:.2f} t={m.text_score:.2f} v={m.video_score:.2f})"
            )
    if not moments:
        log("[red]no highlights found — aborting")
        _finish(work, t0, vod_seconds, meter)
        return 1

    console.rule("[bold]6/7 FFmpeg — cut clips")
    mx.stage("render")
    c = cfg.get("clip", {})
    if not c.get("auto_render", True):
        log(
            f"[yellow]auto_render off — {len(moments)} moments saved, "
            f"render clips manually in the editor (/edit/{info.vod_id})"
        )
        _finish(work, t0, vod_seconds, meter)
        return 0
    if c.get("render", "auto") == "on_post":
        # Deliver raw pieces only: the vertical render happens in the post panel, once
        # cut and picture regions are chosen for that scene (one encode, nothing wasted).
        mx.render(0, len(moments))
        _cut_raw(media, work, moments, cfg, log, on_done=lambda i: mx.render(i, len(moments)))
        elapsed = _finish(work, t0, vod_seconds, meter)
        log(f"[green]done - {len(moments)} raw pieces in {work / 'clips' / 'raw'}, "
            f"render them from the clips page (took {_fmt_dur(elapsed)})")
        return 0
    facecam = c.get("facecam") or {}
    layout, game, top = c.get("layout", "split"), None, 0.5
    # regions picked in the UI for this VOD, or the saved default, beat auto-detection
    picked = regions.resolve(work, layout) if c.get("vertical", True) else None
    if picked:
        layout, facecam, game, top = picked["layout"], picked["cam"], picked["game"], picked["top"]
        log(f"[cyan]picture regions from the UI[/] layout={layout} cam={facecam} game={game} top={top}")
    elif c.get("vertical", True) and layout == "split" and c.get("facecam_auto", True):
        det = vision_stage.detect_facecam(
            work, model=vcfg.get("model", "claude-sonnet-4-6"), meter=meter, cfg=cfg
        )
        if det:
            facecam = det
            log(f"[cyan]facecam auto-detected[/] {det}")
        else:
            log("facecam not auto-detected — using config box")
    clips = []
    mx.render(0, len(moments))
    for m in moments:
        cl = clip_stage.render_clip(
            media, m, segments, work / "clips",
            vertical=c.get("vertical", True),
            width=c.get("width", 1080),
            height=c.get("height", 1920),
            layout=layout,
            facecam=facecam,
            game=game,
            top=top,
            pad_start=clip_stage.pads(cfg, m)[0],
            pad_end=clip_stage.pads(cfg, m)[1],
            burn_subtitles=c.get("burn_subtitles", True),
        )
        clips.append(cl)
        mx.render(len(clips), len(moments))
        log(f"  rendered {cl.path}")

    if no_upload:
        console.rule("[bold]7/7 upload — SKIPPED")
        elapsed = _finish(work, t0, vod_seconds, meter)
        log(
            f"[green]done — {len(clips)} clips in {work / 'clips'} "
            f"(took {_fmt_dur(elapsed)})"
        )
        return 0

    console.rule("[bold]7/7 Upload")
    mx.stage("upload")
    u = cfg.get("upload", {})
    platforms = u.get("platforms", ["youtube"])
    privacy = u.get("privacy", "private")
    for cl in clips:
        for res in upload_stage.upload_clip(cl, platforms, privacy, tiktok=u.get("tiktok") or {}):
            tag = "[green]OK" if res.ok else "[red]FAIL"
            log(f"  {tag} {res.platform}: {res.url or res.error}")

    elapsed = _finish(work, t0, vod_seconds, meter)
    log(f"[green]done — {len(clips)} clips (took {_fmt_dur(elapsed)})")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="twitch-generator")
    sub = p.add_subparsers(dest="cmd", required=True)

    runp = sub.add_parser("run", help="full pipeline for a VOD")
    runp.add_argument("--vod", required=True, help="Twitch VOD url or id, or the path of a video file")
    runp.add_argument("--config", default=None)
    runp.add_argument("--no-upload", action="store_true", help="render clips, skip uploading")
    runp.add_argument("--mode", choices=MODES, default=None,
                      help="analysis path for this run (default: pipeline.mode of the config); "
                           "direct = no highlight search, the whole video is one clip")

    stagep = sub.add_parser("stage", help="one stage of the highlight engine on a video already on disk")
    stagep.add_argument("name", choices=STAGES)
    stagep.add_argument("--vod", required=True, help="VOD id, or id / path of a local file")
    stagep.add_argument("--config", default=None)

    webp = sub.add_parser("web", help="launch the web interface")
    webp.add_argument("--host", default="0.0.0.0")
    webp.add_argument("--port", type=int, default=int(__import__("os").environ.get("WEB_PORT", 9443)))

    args = p.parse_args(argv)
    if args.cmd == "web":
        import uvicorn
        uvicorn.run("src.web:app", host=args.host, port=args.port, log_level="info")
        return 0
    if args.cmd == "stage":
        from .settings_store import apply_settings
        apply_settings()
        return run_stage(args.name, args.vod, load_config(args.config))
    if args.cmd == "run":
        if not args.vod:
            console.print("[red]--vod required (or set TG_VOD_URL)")
            return 2
        from .settings_store import apply_settings
        apply_settings()
        cfg = apply_mode(load_config(args.config), args.mode)
        return run_pipeline(args.vod, cfg, no_upload=args.no_upload)
    return 2


if __name__ == "__main__":
    sys.exit(main())
