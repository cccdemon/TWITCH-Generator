# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

Twitch VOD → short-form clips. Python 3.11, runs as one Docker container. Two entry points, both via `python -m src.main`:

- `web` (default CMD) — FastAPI UI on `:9443` (`src/web.py`), per-user login, job queue.
- `run --vod <url|id|file path> [--no-upload] [--config path]` — one-shot CLI pipeline (`src/main.py:run_pipeline`).
- `stage <transcribe|analyze|rate|score|cut> --vod <id>` — one stage of the highlight engine on a video already under `data/` (`run_stage`); `score` recomputes totals and selection from `semantic_candidates.json` without a model call.

Tests cover the phone-posting code, scoring, config layering and transcript parsing: `pip install -r requirements-dev.txt`, then `python -m pytest tests -q` (single test: `python -m pytest tests/test_posting_web.py::test_send_records_post_and_locks_trim`). `tests/conftest.py` points `TG_DATA_DIR` at a temp dir and sets `USERS=t:t` before `src.web` is imported; ffmpeg calls are monkeypatched, so the suite runs without ffmpeg. No linter config. Pipeline verification = run the pipeline on a VOD and inspect `data/<vod_id>/` (`candidates.json` vs `moments.json` shows what refine kept). Pure logic (`signals`, `chat`, `audio`, `score`, `refine`) imports without ffmpeg or Whisper and can be exercised with plain Python plus `pyyaml`/`anthropic` installed.

## Highlight Engine (in progress)

The local deployment is being rebuilt towards the "AI Highlight Engine" specification: audio-first, speech/audio/visual scores on a 0..100 scale with a deterministic total, YAMNet + prosody, upload/local files next to Twitch, Vue views, evaluation. Read these before touching the pipeline:

- `ARCHITECTURE.md` — target pipeline, scoring rules, module mapping, the list of deliberate deviations from the specification (section 5).
- `IMPLEMENTATION_PLAN.md` — phases with done/open status and the open decisions. Update the status marks when a step lands.
- `MODEL_COMPATIBILITY.md` — what was verified at official sources and measured on the box (models, licenses, backends, speeds, VRAM).

Rules that follow from them:

- The language model never computes a total. It returns category scores; `src/scoring.py` derives `speech`, `total`, selection. A missing component is `None`, never 0 (weights are renormalised).
- `src/scoring.Highlight` is the single definition of the output format (`highlights.json`, API, UI schema).
- Engine defaults live in `config/scoring.yaml`, `config/pipeline.yaml`, `config/models.yaml`. `load_config()` layers them: `config/*.yaml` < deployment file (`config.yaml` / `deploy/local/config.yaml`) < `data/config_override.json` (written by the UI; config is mounted read-only). Only add keys there that the cloud `config.yaml` does not use.
- Models are files in `models/` (gitignored), listed with SHA-256 in `config/models.yaml`; `scripts/download-models.sh` fetches and verifies them and parses the manifest line by line, so keep its layout (`tests/test_engine_config.py` checks it). `scripts/check-hardware.sh` probes GPU, Vulkan, VA-API on the box.
- `pipeline.mode: engine` (default `legacy`) switches `main.py` to `src/semantic.py`: transcript in 180 s / 60 s windows → passages with category scores (cached per window in `semantic.json`, resumable) → merge → one rating call over all candidates → `scoring` → `highlights.json`, plus `moments.json` in the old shape so clips page and post panel keep working. Window scores are not comparable across windows; only the rating call's are.
- `llm.provider: llamacpp` = `llama-server` in router mode (compose service `llama`, presets in `deploy/local/llama/models.ini`, one model in VRAM, `llm.unload()` between stages). `ctx` in `llm.llamacpp` must match `ctx-size` in the presets. `deploy/local/config.yaml` is back on `legacy` + `ollama`: on a 12-hour gaming VOD the engine chose only explanation clips and none of the moments the legacy path found (IMPLEMENTATION_PLAN.md, second measurement run). Engine = `pipeline.mode: engine` together with `llm.provider: llamacpp`.
- Engine highlights are cut on word edges plus `clips.pre_roll_seconds` / `post_roll_seconds`, and the roll stops at the neighbouring word (`semantic.word_edges`, `with_roll`). Their moments carry the hint `highlight=<id>`; `clip.pads()` returns no extra padding for those, so always take pads from `clip.pads(cfg, moment)`, never from `clip.pad_start` directly.
- Local files: `src/ingest.py` gives a file the id `local-<name>-<hash>` and the usual layout `data/<id>/<id>.mp4` (+ `info.json`); non-MP4 containers are remuxed by stream copy. `PUT /api/upload?name=…` takes the raw body (streamed to `data/uploads/`), adopts it and queues a job on the id. No chat signal for files. Anything that maps a job to its directory must go through `web._job_vod_id` (Twitch id or local id).
- Whisper large-v3 needs VAD: `transcription.vad` (default true) makes `transcribe.py` cut speech blocks with `src/vad.py` and send each block on its own. Do not use whisper-server's `--vad` (it shifts word timestamps) and do not turn VAD off (large-v3 loops on silence).
- No mock implementations outside `tests/`. A stage that cannot run reports "not available".
- The cloud deployment (`config.yaml`, provider `anthropic`) must keep working unchanged; new behaviour goes behind configuration.

## Commands

```bash
docker compose build
docker compose up                                   # web UI → http://localhost:9443
docker compose run --rm twitch-generator run --vod 123456789 --no-upload   # CLI, render only
docker compose run --rm twitch-generator run --vod <id>                   # render + upload to config.yaml upload.platforms
```

Local without Docker: `pip install -r requirements.txt`, needs `ffmpeg`/`ffprobe` on PATH, then `python -m src.main web` or `... run --vod ...`. `TG_DATA_DIR` (default `./data`) and `TG_CONFIG` (default `config.yaml`) override paths.

Prod (co-hosted, `suite.raumdock.org/vod`): `docker compose -f docker-compose.prod.yml up -d --build`, then reload `caddy-rdoc` in the RDOC-Suite project (its route block lives there, not in this repo). Dedicated host (`vod.raumdock.org`): `docker-compose.dedicated.yml` + `Caddyfile.dedicated` + `deploy/caddy/Dockerfile`. `WEB_PORT` (default 9443) sets the listen port. See README for details.

## Architecture

### Pipeline (src/main.py)

Stages are modules with one public function each. Every stage caches its output as JSON under `data/<vod_id>/` and skips work if the cache (with matching params) exists, so a retry resumes from the first uncached stage:

| Step | Module | Cache file |
|---|---|---|
| resolve + download | `twitch.py` | `info.json`, `<vod_id>.mp4` |
| single-pass decode | `extract.py` | writes `audio_chunks/*.wav`, `frames/f_*.jpg` + `meta.json`, `loudness.json` in one ffmpeg run; purely an accelerator, every consumer still extracts on its own if missing |
| Whisper | `transcribe.py` | `transcript.json` (backend `faster-whisper` in-process, or `whispercpp-server` over HTTP) |
| chat velocity | `chat.py` | `chat_messages.json` (raw replay via Twitch public GQL, hard-coded web client id + persisted-query hash, no API key), `chat.json` |
| audio bursts | `audio.py` | `loudness.json` (raw ebur128), `audio.json` |
| vision, two-tier | `vision.py` | `vision_triage.json` (cheap model, every grid frame), `frames/bursts/`, `vision.json` (strong-model confirmed), `facecam.json` |
| text candidates (LLM) | `analyze.py` | none |
| fusion | `score.py` | `candidates.json` |
| refine (LLM, one global call) | `refine.py` | `moments.json` |
| render | `clip.py` | `clips/*.mp4` (+ `.srt`) |
| upload | `upload.py` | — |

Whisper runs in the main thread while chat, audio and vision run in a thread pool (they are network/API bound). Chat/audio/vision failures are logged and degrade to an empty signal; they never abort the run.

**Signals** (`signals.py`): a signal is `[(bucket_start_s, score 0..1)]`. Scores are always relative to a rolling median over `signals.baseline_window_seconds`, never absolute, because streams are loudness-normalised and chats are busy all night. `relative()`, `clusters()`, `max_in()` are the shared primitives. Keep any new signal on this contract so `score.fuse` picks it up unchanged.

**Vision modes** (`vision.mode`): `grid` (default, prod) is the two-tier flow in the table, running alongside Whisper. `candidates` (`deploy/local`) has no grid: after the text candidates exist, `main.py` fuses once without video, takes each candidate's peak (`score.peak_time`: chat peak, else audio burst, else middle) and `vision.run_candidates` judges a 3-frame burst there (`vision_candidates.json`); the second `fuse(..., spawn_video=False)` scores the same windows with it. With `candidates` + `clip.render: on_post` the extract pass skips the frame grid and decodes audio only. Reason: the local 8B vision model scored all 685 grid frames of a 3-h stream 0.0/0.1 (label = the number) in 30+ minutes; `vision._label` drops such numeric labels.

**Fusion** (`score.py`): candidate windows come from text moments, vision clusters and chat clusters (audio never spawns one). Each candidate gets `wC·chat + wA·audio + wT·text + wV·video`; the top `max_clips × candidate_factor` go to `refine`. `Moment.hints` carries vision labels and peak times into the refine prompt. `score.calibrate_text: rank` (off in prod) percentile-ranks text scores across the VOD to `0.3..1.0`, because LLM text scores cluster high and otherwise swamp the fusion.

**Refine** (`refine.py`): one Claude call sees all candidates with transcript context, re-scores on a shared rubric, may drop everything, and moves boundaries. `snap_to_segments` then snaps start earlier / end later onto transcript segment edges. On API failure it falls back to the fused ranking plus snapping.

**Model calls** (`llm.py`): every structured model call goes through `llm.structured(role, system, content=[TextPart|ImagePart], schema, tool_name, cfg, meter, model=<stage's Claude model>)` and returns the parsed dict. `llm.provider` in `config.yaml` selects the backend: `anthropic` (default) = tool-use with forced `tool_choice`, model from the stage section, exactly the pre-`llm.py` requests; `ollama` = `POST /api/chat` with `format=<schema>`, `think: false`, temperature 0, per-role `num_ctx`, models from `llm.ollama.text_model|vision_model` (the Claude names are ignored), usage metered as `ollama/<model>` which `pricing` rates at $0. Never call the Anthropic SDK from a stage directly; the whole local deployment runs without `ANTHROPIC_API_KEY`. `llm.model_for()` gives the effective model name for cache params; `llm.vision_concurrency()` caps vision at 1 under ollama. Per-role overrides: `llm.ollama.analyze_model|refine_model` replace `text_model`, `analyze_think|refine_think` replace `think` (`false` or `low|medium|high`); when reasoning is on, `think_budget_tokens` is added to `num_predict`. Ollama calls retry 3× on bad JSON, HTTP errors and empty answers after a thinking block, and drop `think` on a 400 from models without thinking support.

Usage from each call feeds a `pricing.CostMeter`; totals go to `cost.json`. `timing.py` keeps a learned processing-time factor in `data/timing.json` (EMA) and writes per-run `run.json` for the UI's ETA. When adding a model call, pass `meter=` and `cfg=` through and add new Claude models to `pricing._PRICES`. Concurrent calls must lock around `meter.add` (see `vision._call_batches`).

Shared dataclasses live in `src/models.py` (`TranscriptSegment`, `VodInfo`, `VisionFrame`, `Moment`, `Clip`, `UploadResult`).

### Upload and OAuth (src/upload.py, src/oauth.py)

- Default is **download-first**: `config.yaml` `upload.platforms: []`, so the pipeline renders and the user downloads from the clips page. `upload_clip(clip, platforms, ...)` dispatches per platform name (`youtube | tiktok | instagram`) and returns `UploadResult`s; a non-connected platform no-ops with a message instead of raising.
- All three platforms authenticate via the web UI: `/oauth/{platform}/start|callback`, tokens in `data/oauth.json`, refreshed on use by `oauth.token_for`. App credentials come from env (`YOUTUBE_CLIENT_ID/SECRET`, `TIKTOK_CLIENT_KEY/SECRET`, `FACEBOOK_APP_ID/SECRET`); `oauth.configured()` also requires `PUBLIC_URL`, since the redirect URI is `<PUBLIC_URL>/oauth/<platform>/callback`. There is no CLI consent flow anymore.
- TikTok has two modes in `upload.tiktok.mode`: `draft` (inbox upload, works without app audit) and `direct` (Direct Post, `SELF_ONLY` unless audited). `upload.tiktok_send` is also called per clip from `POST /clips/{vod_id}/{filename}/tiktok`.
- Instagram needs a public video URL (Graph API), so it only works when the clip is hosted somewhere reachable.

### Posting through the phone (src/posting.py, src/poster_client.py, src/posting_web.py, poster/)

The working path to TikTok/Instagram is a real phone driven over adb by the separate **clip-poster** service (`poster/`, FastAPI on the phone host, port 3300, bearer `POSTER_TOKEN`, own queue, `dry_run` = everything but the final tap). The generator only talks to it over HTTP:

- `poster_client.py`: one function per poster endpoint; `POSTER_URL`/`POSTER_TOKEN` read from env per call (Settings page), every failure → `PosterError`. The browser never sees the token: all calls go through `posting_web.py` routes under `/api/post/...` and `/api/poster/status`.
- Clips page (`clips_vod.html`, inline JS) → per clip „📱 Posten“ panel: timeline with drag handles (±20 s `MARGIN_S` beyond the cut, audio/chat bars, snap to transcript segment edges), preview, caption suggestion (`POST_TEMPLATE` with `{title}` `{twitch}` `{hashtags}`, fixed `POST_HASHTAGS` + AI tags from `posting.suggest_hashtags` on the **analyze** role, cached), TikTok/Instagram/Threads, now or scheduled, post list with phone screenshots.
- Per-clip state in `data/<vod>/posts.json` (`PostStore`): trim, caption draft, AI tags, poster post ids + last known status (refreshed from the poster while queued/running).
- Render at post time (`clip.render: on_post`, on in `deploy/local`, `auto` in prod): the pipeline does not render; `clip.cut_raw` stream-copies one raw landscape piece per moment (moment ± pad ± `clip.raw_margin`, starting on the keyframe before, so frame-identical to the VOD) to `clips/raw/<name>.mp4` + `<name>.json` (`start`/`end` in VOD seconds). The clip keeps its usual name; `clips/<name>.mp4` appears only once the post panel rendered it (`window()["rendered"]`). Until then `/clips/{vod}/{name}` answers with the raw piece (`?raw=1` forces it), the card shows „Rohstück", sending is refused. With a raw piece the timeline range is the piece, the preview is the piece itself, the render reads it (`render_custom(seek=…)`), and „Zurücksetzen" deletes the render. Raw pieces live under `clips/`, so „Free MB" keeps them and cut + picture regions stay editable without the VOD.
- Cut modes (`posting.window`): `source` = pipeline clip with a raw piece or the source VOD on disk, absolute VOD seconds, rendered via `clip.render_custom` into the same file name; `clip` = editor clip (`_edit_` in name) or source already freed, seconds within the file, shorten only via `clip.trim_clip`, first original kept in `clips/.orig/` for „Zurücksetzen“.
- Autocut (`src/autocut.py`, pure logic; `POST /api/post/{vod}/{clip}/autocut`): finds pauses (silence measured by `clip.measure_silence` = ffmpeg silencedetect, else gaps between word times), hesitation sounds and a word/phrase said twice in a row inside the cut window. Each find has `on`; probable intent (emphasis like "sehr, sehr", numbers) and wordless stretches that still have sound (game, laughter) are offered with `on: false`. The panel's "Vorher"/"Nachher" buttons play the original material and skip the active cuts in the browser, so nothing is rendered to compare. The render gets the active cuts as `cuts: [[a, b], ...]` in VOD seconds with `/trim`; `render_custom(keep=...)` joins the kept pieces with trim/concat after regions and subtitles. Cuts are stored per clip in `posts.json` (`cuts`), returned in `window()["cuts"]`, cleared by reset. Source mode only (raw piece or source video). Whisper leaves most stutters and "äh" out of the transcript, so fillers/repeats find only what it wrote down; pauses are the reliable part.
- Region changes inside a clip (panel step 2, "Ab hier anderer Ausschnitt"): `/trim` takes `crop` (regions from the start) plus `crops: [{"at": VOD second, layout, cam, game, top}]`; `posting.validate_crops` (sorted, ≥ 0.2 s apart and from the edges, max 24), stored per clip as `crops`, returned in `window()["crops"]`, cleared by reset. `render_custom(changes=…)` splits the window at the change points and at autocut cuts and builds one graph via `clip._pieces_graph`: each piece is trimmed first (timestamps kept, so burnt subtitles match), gets its own regions, then concat; sound is cut only at real cuts. In the browser `S.segs` holds the specs and `S.crop` is always the one under the playhead (`segFollow`), with the playhead taken from the timeline state `S.cur`, not from the video element.
- Panel steps are now 1 Schnitt, 2 Bild, 3 Autocut, 4 Ton und Overlays, 5 Rendern, 6 Text, 7 Senden. The timeline has a view window `S.v0..S.v1` (zoom: wheel, buttons; `pct()` and every time→pixel mapping go through it, never through `S.w.min/max` directly); zoomed in, handles move in hundredths.
- Media library and layers (`src/assets.py`, `/api/assets`, files in `data/assets/`, shared by all videos). Per clip `layers` in `posts.json`: `{main_volume, fx, audio: [...], overlays: [...]}`, times in VOD seconds, sent with `/trim`, validated by `assets.validate_layers`, returned in `window()["layers"]`. `render_custom(layers=…)` always takes the pieces-graph path and appends `clip._layers_graph`: overlays via `overlay` with `enable=between(...)`, extra sound via `adelay`, one `amix` (`normalize=0`), then `assets.fx_master` (loudnorm −14 LUFS or a limiter), padded/trimmed to the picture's length. Layer times are mapped onto the finished clip with `assets.to_output_time`, so autocut does not chop music. Extra ffmpeg inputs must be inserted before `-t` (an option after the last `-i` belongs to the output). `fx` (high-pass, denoise 1–3, gate, de-esser, clarity, compressor) is applied to the original track only; `/fxsample` renders 10 s of sound for listening.
- Output format per clip: `format` = `portrait` (default) or `landscape` (16:9, `posting.frame_size`), sent with `/trim`, kept in `posts.json`. In the browser every aspect calculation goes through `outAR(S)`.
- Split (`POST …/split`, `posting.split_clip`): the rendered clip is rendered once more with `-force_key_frames` at the split points (`posting.split_points`: last sentence end in the final 40 % of a part, no stub under `PART_MIN_S`) and divided by stream copy (`clip.split_parts`) into `<stem>_teilNN.mp4`. Parts are clips of their own (`clip_kind` → `edit`, shorten only) with the same caption and AI tags plus "(Teil i/n)" on the first line.
- `pipeline.mode: direct` (`run --mode direct`, the upload card's "Fertiger Short"): no highlight search; `main.direct_moment` writes one moment over the whole file (hint `direct`, category `clip`), a portrait video gets the whole frame as its region (layout `crop`).
- A clip with a queued/running post is locked (trim/reset/send → 409): the poster copied the video at submit time and cannot swap it, so re-cutting would make the page show something other than what gets posted.
- „Free MB“ keeps `posts.json`, `transcript.json`, `audio.json`, `chat.json`, `facecam.json` (`web._FREE_KEEP`) so the panel still works without the source.

### Config and secrets

- `config.yaml` = tunables, read via `load_config()` as a plain dict; older stages receive explicit kwargs from `main.py`, newer ones (`chat`, `audio`, `vision`, `score`, `refine`) take `cfg` and read their own section. Cache files store the params they were built with and rebuild on mismatch. Mounted read-only in Docker. Note `clip.auto_render: false` stops the pipeline after `moments.json` so clips are rendered by hand in the web editor.
- Secrets = env vars read through `config.env()`. `settings_store.py` persists UI-entered keys (`SETTING_KEYS`: Anthropic, Twitch, TikTok) to `data/settings.json` and `apply_settings()` pushes them into `os.environ` at startup (web) and at CLI run start. UI values override `.env`. The Settings page marks the Anthropic key "nicht benötigt" when `llm.provider` is `ollama` (`web._llm_provider`).
- `llm:` and `whisper.backend/server_url` in the main `config.yaml` carry the prod defaults (`anthropic`, `faster-whisper`) and must stay that way; `deploy/local/config.yaml` is the local copy with `ollama` / `whispercpp-server`.

### Local appliance (deploy/local/, "ClipBox")

Home-PC deployment with zero cloud tokens: `docker-compose.local.yml` runs `app` (CPU), `ollama` (`ollama/ollama:rocm`, `/dev/kfd` + `/dev/dri`, one model at a time), `ollama-init` (one-shot `ollama pull`), `whisper` (`ghcr.io/ggml-org/whisper.cpp:main-vulkan`, `whisper-server`, model fetched by `whisper-entrypoint.sh`). `bootstrap.sh` (systemd oneshot `clipbox-bootstrap.service` on first boot, idempotent) writes `.env`, sets Docker log rotation, brings compose up, waits for the model pull and proves GPU use. `deploy/local/cockpit/` is the "ClipBox Monitor" Cockpit plugin (GPU & sensors, PCP history; `install.sh` as root on the box). `deploy/local/usb/` holds the Ventoy + Ubuntu autoinstall installer (`user-data`, `ventoy.json`, `build-usb.ps1`, German README). Optional portal (`deploy/local/proxy/`, compose profile `proxy`, set up by `proxy/enable.sh <domain>`): Caddy with Cloudflare DNS-01 serves a LAN-only hostname, `/` = portal page, `/vod/` = app (`ROOT_PATH=/vod`), `/system/` = Cockpit (`UrlRoot=/system`). Operations doc: `deploy/local/README.md`; requirement: `docs/requirements/2026-11-02-anforderung-clipbox.md`; GPU measurements: `docs/spike-results.md`.

### Web layer (src/web.py, src/jobs.py)

- `JobManager` (singleton `manager`) runs jobs serially (`ThreadPoolExecutor(max_workers=1)`). Each job is a **separate subprocess**: `nice -n 19 python -u -m src.main run --vod ...` with `cwd="/app"` and its own process group. Cancel = `killpg`. Log lines are captured into the job and persisted to `data/jobs.json` (throttled). On restart, running/queued jobs become `interrupted`. This subprocess design is why the web process never imports Whisper. The `cwd="/app"` and `nice` assume the container.
- Auth: `USERS` env (`user:pass,...`), signed cookie via `SessionMiddleware` (key = `SESSION_SECRET`, random per start if unset, so every restart logs everyone out) + `_require_login` middleware. Only `/login`, `/health`, `/privacy`, `/terms` are public; `/api/*` returns 401 instead of redirecting. Middleware add order at the bottom of `web.py` matters (last added runs first).
- `/privacy` and `/terms` (template `legal.html`, `OPERATOR_NAME` / `CONTACT_EMAIL` env) exist because platform developer portals require reachable legal URLs. Keep them login-free.
- `ROOT_PATH` (e.g. `/vod`): the reverse proxy strips the prefix, so routes stay unprefixed. Use `BASE` (from `root_path()`) only when building outward links/redirects in handlers and templates.
- Editor (`/edit/{vod_id}`): browser-side trim/crop over the source video, served with HTTP range support from `/source/{vod_id}`; an optional low-res proxy is built via `/proxy/{vod_id}`. `/render/{vod_id}` calls `clip.render_custom` with user-chosen facecam/game boxes. `/facecam/{vod_id}` ("Bildbereiche") lets the user pick facecam box, content box and layout for the VOD, optionally as the default for new VODs (see Vertical layout).
- Disk: `POST /vods/{vod_id}/free` deletes source + intermediates but keeps clips/moments/cost/info; `/delete` wipes the whole VOD dir.
- Live metrics: the pipeline process writes `data/<vod_id>/metrics.json` (`metrics.py`: stage timings, LLM tok/s, Whisper progress, vision counts); the job page polls `/api/jobs/{id}/metrics`, which adds Ollama `/api/ps`. Host sensors (amdgpu sysfs, CPU temp, RAM) come from `sysmon.py` via `/sys`+`/proc` (`TG_HOST_SYS`/`TG_HOST_PROC`). Both are best-effort and must never break a run.
- Operating concept: four areas in the header nav, one page each. **Start** (`/`, `index.html`): add a video (upload or Twitch VOD) plus what is running and what was done last, nothing else. **Clips** (`/clips` list → `/clips/{vod}` video page): per clip one panel with the task in numbered steps (1 Schnitt, 2 Bild, 3 Autocut, 4 Rendern, 5 Text, 6 Senden); housekeeping for a video (reprocess, regions, editor, free, delete) sits folded under "Video verwalten" on its page only. **Aufträge** (`/jobs`, `jobs.html`; `/jobs/{id}` = log). **Einstellungen** (`/settings`, `settings.html`: Analyse, Posten, Zugänge, Konten). `web._render(page=…)` feeds the three dashboard pages; every POST redirects back to the area it belongs to (job actions → `/jobs`, settings/engine/oauth → `/settings`). Job states are worded via `web.STATUS_DE`. Lists use `.list > .item` (name+meta left, one action right) from `rdoc.css`.
- Templates: Jinja2 in `src/templates/`; page-specific JS/CSS stays inline in each template. Shared styling is the RDOC brand sheet `src/static/rdoc.css` (+ fonts, favicons), served login-free under `/static/`.
- Styling follows the RDOC Brandkit v2.3 (`d:/Projekte/RDOC/RDOC-Brandkit`, read `brandkit/rdoc/BrandGuide.md` before changing any look). `rdoc.css` holds the kit's tokens; `_brand.html` has the macros every page uses: `brand.head(base)`, `brand.logo(base)` (the kit's `logo-inline.html`, never redrawn) and `brand.bar(base, here)` (lockup, product name from `APP_NAME`, nav). Rules that `tests/test_brand.py` enforces: only palette colours, no radius/shadow/gradient/emoji, headings Michroma 400 (never bold), exactly one lockup and at most one `.primary` (copper) button per page. Patina = structure (section labels, table heads, selection, data series); states = functional colour plus a word. Dark only. Deliberate bend: clip categories borrow the hues of the signal colours for stripes and filter dots, because the kit has no categorical scale; the category name is always written next to it.

### Vertical layout

`clip.vertical` + `clip.layout: split` stacks a facecam cell on a content cell via one ffmpeg `filter_complex` (`clip._stack_graph`); `crop` fills the whole 9:16 with the content region. Every region is cover-fitted into its cell with lanczos (`clip._fill`), the facecam additionally gets a mild `unsharp`. Encoder settings come from `clip.preset` / `clip.crf` (`clip._venc`; code and prod default `veryfast`/20, `deploy/local` `slow`/17).

One spec everywhere (`src/regions.py`): `{"layout", "cam": box, "game": box|None, "top"}`, boxes as fractions of the source frame, `top` = the facecam cell's share of the output height (0.15..0.75, 0.5 = halves). The editors let the facecam box take any shape and derive `top` from it, then lock the content box to the aspect of the remaining cell. Priority at render time: per-clip crop (`posts.json`, post panel) → regions picked for the VOD on `/facecam/{vod}` ("Bildbereiche", stored in `facecam.json` with `manual: true`, cam keys at the top level so vision's cache format still holds) → `data/layout_default.json` ("als Standard für neue VODs") → `vision.detect_facecam` → `config.yaml` `clip.facecam`. `regions.resolve()` covers the VOD and default steps for the pipeline (`main.py`), re-cuts (`posting._render_source`) and the post panel's starting boxes.

## Gotchas

- Twitch VODs download as **fragmented MP4** (hundreds of thousands of `moof` boxes). ffmpeg/ffprobe then read the whole file just to open it: 32 s for 12 GB, on every call (each render, preview, probe). `clip.make_seekable` rewrites the download once after `download_vod` (stream copy, needs the file size as free disk); VODs downloaded before that stay slow until a job runs on them again.
- Whisper on CPU is the bottleneck in prod; `whisper.cpu_threads`, `chunk_seconds` and `beam_size: 1` are tuned for a 4-core box with 2 CPU / 4 GB caps. Keep the chunking when touching `transcribe.py` — the `whispercpp-server` backend posts one chunk per request and adds the offset the same way.
- `ollama/ollama:rocm` ships no `rocminfo`; the GPU proof is Ollama's own log line `inference compute … compute=gfx1201`. whisper.cpp proves itself with `ggml_vulkan: Found 1 Vulkan devices` (anything with `llvmpipe` = CPU).
- Ollama model tags: `qwen3-vl:8b` (no suffix) is the thinking variant and ignores `think: false`; its reasoning eats `num_predict` and truncates the JSON, so vision uses `qwen3-vl:8b-instruct`. `gpt-oss` (refine) cannot stop reasoning and needs `think: low|medium|high` plus a budget (`low` returned empty selections). `llm._warn_thinking` logs once per model when this happens.
- Ollama truncates prompts above `num_ctx` silently. `llm.py` warns at >0.9·`num_ctx` from a `len/3` estimate and again when `prompt_eval_count` comes back far below it. The refine prompt is the big one (~25k tokens at 30 candidates).
- `vision_triage.json`/`vision.json` store the effective model name (`llm.model_for`), so switching provider rebuilds them; `candidates.json`/`moments.json` do not, so compare providers with separate `TG_DATA_DIR`s.
- The compose project interpolates `.env` from `deploy/local/` (`RENDER_GID`, `VIDEO_GID`, `OLLAMA_*_MODEL` are required); run `bootstrap.sh` rather than `docker compose up` by hand on a fresh box.
- ffmpeg's `ebur128` line format includes a `TARGET:-23 LUFS` field between `t:` and `M:`; the regex in `audio.py` must keep tolerating it (the old one silently matched nothing).
- The app was tuned for Star Citizen content; vision categories and the system prompt in `vision.py` are game-specific.
- README's YouTube section (`YOUTUBE_CLIENT_SECRETS`, `-it` consent run) is stale; the code uses `YOUTUBE_CLIENT_ID/SECRET` + UI OAuth as described above.
- Secrets in `data/settings.json` and `data/oauth.json` are plaintext; `data/` is gitignored.
