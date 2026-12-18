# Clip-Arbeitsplatz Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One page per clip where monitors and timeline stay fixed and the controls sit in seven tabs below, replacing the panel that unfolds inside the clip card.

**Architecture:** New route `GET /clips/{vod_id}/{filename}/edit` renders a new template `clip_work.html`. The panel's JavaScript moves there verbatim (state object `S`, same function names, same `data-a` hooks); only the markup skeleton, the monitor sizing, the state line and the tab logic are new. `clips_vod.html` loses the panel and links to the new page.

**Tech Stack:** FastAPI, Jinja2, vanilla JS inline in the template, `rdoc.css`.

**Spec:** `docs/superpowers/specs/2026-12-18-clip-arbeitsplatz-design.md`

## Global Constraints

- No change to `/api/post/...` endpoints, render code or pipeline.
- Brand rules of `tests/test_brand.py`: palette colours only, no radius/shadow/gradient/emoji, one lockup, at most one `class="…primary…"` per page (it is "Rendern").
- All `data-a` / `data-p` / `data-fx` / `data-z` / `data-l` / `data-fmt` / `data-h` hooks keep their names, except the ones listed in Task 2.
- Page never scrolls at ≥ 900 px width; only the tab pane scrolls.
- No commit unless the user asks.

## Review Focus

1. Clip in mode `clip` (no source): monitors show one video, five tabs locked with a reason, trim still renders.
2. Queued post: Schnitt, Bild, Autocut, Ton, Overlays locked; Text and Senden usable; cancel unlocks.
3. Untouched raw piece: leaving the page asks nothing; after moving a handle it asks.
4. Landscape format: result monitor switches to 16:9 and both monitors still fit the fixed row.
5. Unknown clip or VOD in the URL: 404, not a broken page.

Items 1–4 are browser behaviour without a harness in this repo: they are covered by the manual acceptance list in the spec (section 6). Item 5 is tested in Task 1.

---

### Task 1: Route and page skeleton

**Files:**
- Modify: `src/web.py` (after `clips_vod`)
- Create: `src/templates/clip_work.html`
- Test: `tests/test_clip_work.py`

**Interfaces:**
- Produces: `GET /clips/{vod_id}/{filename}/edit` → HTML. Context: `base, vod, name, title, label, prev, next, index, count, posting`. 404 when the VOD directory is missing or `filename` is not in `_clips_detail(vod_id)`; 400-style names are answered with 404 as well.

- [ ] Test `test_work_page_ok`: a VOD dir with two clips → 200, body contains the seven tab names `Schnitt`, `Bild`, `Autocut`, `Ton`, `Overlays`, `Text`, `Senden`, a link to the other clip's `/edit`, and a link back to `/clips/<vod>`.
- [ ] Test `test_work_page_404`: unknown clip → 404; unknown VOD → 404.
- [ ] Run, see them fail.
- [ ] Add the route and the template.
- [ ] Run `python -m pytest tests/test_clip_work.py tests/test_brand.py -q`, all pass.

### Task 2: Move the panel logic

**Files:**
- Modify: `src/templates/clip_work.html`

Moved unchanged from `clips_vod.html`: helpers (`esc`, `lsGet`, `lsSet`, `clock`, `tfmt`, `api`, `phoneStatus`), `loadPanel` body after the markup, and everything from `aiTags` to `renderPosts`.

Changes:
- `S.card` is gone. `runTrim` no longer touches a card; `setCardState` is replaced by the tab mark of Senden.
- Media library select `lasset` becomes `lasset-a` (Ton: assets with `has_audio`) and `lasset-o` (Overlays: `image`, `video`); upload/delete buttons and the note exist in both panes (`lupload-a|o`, `ldelasset-a|o`, `lnote-a|o`). List `llist` becomes `llist-a` and `llist-o`.
- Radio groups are named `kind-x` and `when-x`.
- New `fitMon(S)`: sizes both monitors in pixels from the height of the fixed row (source aspect, `outAR(S)`); called from a `ResizeObserver` on the row, `fmtApply`, `showCrop` and on `loadedmetadata`.
- New `tabShow(S, name)` (remembers `tg.tab`), `tabState(S)` (marks, locks with reason, state line in the head bar, `S.edited`).
- `update(S)` calls `tabState(S)`; send button text without step numbers.
- `beforeunload` asks when `S.edited`; Space toggles the preview unless a form control has focus.

- [ ] Assemble, then `python -m pytest tests -q` passes.

### Task 3: Video page

**Files:**
- Modify: `src/templates/clips_vod.html`
- Modify: `tests/test_clip_work.py`

- [ ] Test `test_vod_page_links_to_work_page`: page contains `/clips/<vod>/<clip>/edit` for each clip and neither `loadPanel` nor `togglePanel`.
- [ ] Remove panel JS and CSS; card button is a link "Bearbeiten" / "Bearbeiten und posten"; scores behind `<details>` "Bewertung"; `markRaw` and the post badge stay.
- [ ] Full suite passes.

### Task 4: Docs

- [ ] `CLAUDE.md`: posting section and operating concept describe the work page and its tabs.
