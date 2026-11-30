# frontend

Reserved for the Vue 3 + TypeScript views of the highlight engine (highlight overview with
filters, timeline, weights, rating, evaluation). Nothing is built here yet: the work is
Phase 4 of `IMPLEMENTATION_PLAN.md` and waits for the decision how much of the existing
Jinja UI (`src/templates/`) moves to Vue (`ARCHITECTURE.md`, section 4.4).

Until then the web UI is served entirely from `src/web.py` and `src/templates/`.
