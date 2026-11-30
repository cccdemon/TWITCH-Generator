"""Config loading: YAML tunables + env-var secrets."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml


def data_dir() -> Path:
    d = Path(os.environ.get("TG_DATA_DIR", "./data"))
    d.mkdir(parents=True, exist_ok=True)
    return d


def root_path() -> str:
    """External URL prefix the app is served under (e.g. '/vod'). '' = root.

    The reverse proxy strips this prefix before requests reach the app, so routes
    stay unprefixed; this value is only used to build outward links/redirects.
    """
    rp = os.environ.get("ROOT_PATH", "").strip().rstrip("/")
    if rp and not rp.startswith("/"):
        rp = "/" + rp
    return rp


def _merge(base: dict, over: dict) -> dict:
    """Deep merge: values of `over` win, nested dicts are merged key by key."""
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _yaml(p: Path) -> dict:
    with p.open("r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return data if isinstance(data, dict) else {}


def override_path() -> Path:
    """Settings changed in the web UI (the config files are mounted read-only)."""
    return data_dir() / "config_override.json"


def load_config(path: str | None = None) -> dict[str, Any]:
    """Three layers, later ones win:

    1. engine defaults: every *.yaml in the config directory (`TG_CONFIG_DIR`,
       default ./config): scoring.yaml, pipeline.yaml, models.yaml
    2. the deployment's config file (`TG_CONFIG`, default config.yaml)
    3. data/config_override.json, written by the web UI
    """
    cfg_path = Path(path or os.environ.get("TG_CONFIG", "config.yaml"))
    if not cfg_path.exists():
        raise FileNotFoundError(f"config not found: {cfg_path}")
    cfg: dict[str, Any] = {}
    cfg_dir = Path(os.environ.get("TG_CONFIG_DIR", "config"))
    if cfg_dir.is_dir():
        for p in sorted(cfg_dir.glob("*.yaml")):
            cfg = _merge(cfg, _yaml(p))
    cfg = _merge(cfg, _yaml(cfg_path))
    ov = override_path()
    if ov.exists():
        try:
            import json
            data = json.loads(ov.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg = _merge(cfg, data)
        except (OSError, ValueError):
            pass  # a broken override file must not stop the pipeline
    return cfg


def env(name: str, required: bool = False, default: str | None = None) -> str | None:
    val = os.environ.get(name, default)
    if required and not val:
        raise RuntimeError(f"missing required env var: {name}")
    return val
