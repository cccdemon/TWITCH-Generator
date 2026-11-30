"""Config layering and the model manifest (config/*.yaml)."""
import json
import re
from pathlib import Path

import yaml

from src import config, scoring

ROOT = Path(__file__).resolve().parent.parent


def test_layers_defaults_then_deployment_then_ui_override(tmp_path, monkeypatch):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "scoring.yaml").write_text(
        "scoring:\n  weights:\n    speech_weight: 0.8\n    audio_weight: 0.2\nclips:\n  minimum_score: 70\n")
    base = tmp_path / "config.yaml"
    base.write_text("clips:\n  minimum_score: 60\nwhisper:\n  model: x\n")
    monkeypatch.setenv("TG_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    cfg = config.load_config(str(base))
    assert cfg["scoring"]["weights"]["speech_weight"] == 0.8      # engine default
    assert cfg["clips"]["minimum_score"] == 60                    # deployment file wins
    assert cfg["whisper"]["model"] == "x"
    config.override_path().write_text(json.dumps({"scoring": {"weights": {"audio_weight": 0.5}}}))
    cfg = config.load_config(str(base))
    assert cfg["scoring"]["weights"] == {"speech_weight": 0.8, "audio_weight": 0.5}   # UI wins, rest kept


def test_broken_override_is_ignored(tmp_path, monkeypatch):
    base = tmp_path / "config.yaml"
    base.write_text("a: 1\n")
    monkeypatch.setenv("TG_CONFIG_DIR", str(tmp_path / "none"))
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    config.override_path().write_text("{not json")
    assert config.load_config(str(base)) == {"a": 1}


def test_repo_defaults_keep_the_specification_values(monkeypatch, tmp_path):
    monkeypatch.setenv("TG_CONFIG_DIR", str(ROOT / "config"))
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path))
    cfg = config.load_config(str(ROOT / "config.yaml"))
    assert scoring.weights_from(cfg) == scoring.DEFAULT_WEIGHTS
    assert cfg["semantic_analysis"]["window_seconds"] == 180 and cfg["semantic_analysis"]["overlap_seconds"] == 60
    assert cfg["clips"]["minimum_score"] == 70
    # the cloud deployment's own settings are untouched by the engine defaults
    assert cfg["llm"]["provider"] == "anthropic" and cfg["whisper"]["backend"] == "faster-whisper"


def test_model_manifest_is_complete_and_readable_by_the_shell_script():
    text = (ROOT / "config" / "models.yaml").read_text(encoding="utf-8")
    models = yaml.safe_load(text)["models"]
    names = [m["name"] for m in models]
    assert len(names) == len(set(names))
    for m in models:
        assert re.fullmatch(r"[0-9a-f]{64}", m["sha256"]), m["name"]
        assert m["file"] and m["license"] and isinstance(m["default"], bool)
        # a model is either downloaded (url) or built locally (build), never neither
        assert ("url" in m) != ("build" in m), m["name"]
        assert m.get("url", "https://").startswith("https://")
        # download-models.sh matches these exact line prefixes
        for key in ("file", "url", "sha256", "default"):
            if key not in m:
                continue
            value = str(m[key]).lower() if key == "default" else m[key]
            assert f"    {key}: {value}\n" in text, (m["name"], key)
        assert f"  - name: {m['name']}\n" in text
