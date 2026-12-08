"""Web UI of the highlight engine: analysis switch on the start page, scores on the clips page."""
import json

import pytest
from fastapi.testclient import TestClient

from src import config, semantic
from src.models import TranscriptSegment


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text("llm:\n  provider: ollama\n", encoding="utf-8")
    monkeypatch.setenv("TG_CONFIG", str(cfg))
    return tmp_path / "data"


@pytest.fixture
def client(data):
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def test_switch_writes_the_override_and_pairs_the_local_server(client, data):
    r = client.post("/engine", data={"mode": "engine", "minimum_score": "65", "max_count": "20", "chat_weight": "10"},
                    follow_redirects=False)
    assert r.status_code == 303
    cfg = config.load_config()
    assert cfg["pipeline"]["mode"] == "engine" and cfg["llm"]["provider"] == "llamacpp"
    assert cfg["clips"]["minimum_score"] == 65 and cfg["clips"]["max_count"] == 20
    from src import scoring
    w = scoring.weights_from(cfg)
    assert w["chat"] == pytest.approx(0.10) and sum(w.values()) == pytest.approx(1.0)
    assert w["speech"] / w["audio"] == pytest.approx(89 / 11)          # the specification's proportions stay

    client.post("/engine", data={"mode": "legacy", "minimum_score": "70", "max_count": "12", "chat_weight": "0"})
    cfg = config.load_config()
    assert cfg["pipeline"]["mode"] == "legacy" and cfg["llm"]["provider"] == "ollama"
    assert scoring.weights_from(cfg)["chat"] == 0


def test_cloud_provider_is_left_alone(client, data, monkeypatch, tmp_path):
    cfg = tmp_path / "cloud.yaml"
    cfg.write_text("llm:\n  provider: anthropic\n", encoding="utf-8")
    monkeypatch.setenv("TG_CONFIG", str(cfg))
    client.post("/engine", data={"mode": "engine"})
    assert "llm" not in json.loads(config.override_path().read_text(encoding="utf-8"))
    assert config.load_config()["llm"]["provider"] == "anthropic"


def test_switch_rejects_unknown_modes_and_settings_page_shows_the_state(client, data):
    assert client.post("/engine", data={"mode": "turbo"}).status_code == 400
    client.post("/engine", data={"mode": "engine", "minimum_score": "65"})
    page = client.get("/settings").text
    assert 'value="engine" checked' in page and 'name="minimum_score"' in page and 'value="65"' in page


def test_clips_page_shows_highlight_scores(client, data):
    from src import score
    work = data / "4711"
    (work / "clips" / "raw").mkdir(parents=True)
    segs = [TranscriptSegment(start=i * 10.0, end=i * 10.0 + 8, text=f"Satz {i}.") for i in range(30)]
    c = semantic.Candidate(start=100, end=138, humor=20, education=91, excitement=40, confidence=88,
                           standalone_context=77, title="Warum das so ist", reason="Erklärt <den> Kern.")
    hs = semantic.assemble([c], segs, {}, audio=[(100.0, 0.5)])
    semantic.save(hs, work / "highlights.json")
    moments = semantic.to_moments(hs)
    score.save_moments(moments, work / "moments.json")
    name = f"{int(moments[0].start)}_interesting_Warum.mp4"
    (work / "clips" / "raw" / name).write_bytes(b"x")
    (work / "clips" / "raw" / name).with_suffix(".json").write_text('{"start": 70, "end": 170}', encoding="utf-8")

    hl = client.get("/api/clips/4711").json()["clips"][0]["hl"]
    assert hl["education"] == 91 and hl["audio"] == 30.0 and hl["total"] == hs[0].scores.total
    page = client.get("/clips/4711").text
    assert "Wissen 91" in page and f"{hs[0].scores.total:.1f} / 100" in page
    assert 'data-cat="interesting" data-src="engine"' in page and 'class="badge cat">Wissen<' in page
    assert "Erklärt &lt;den&gt; Kern." in page                       # escaped


def test_legacy_clips_have_no_highlight_block(client, data):
    work = data / "4712"
    (work / "clips").mkdir(parents=True)
    (work / "moments.json").write_text(json.dumps([{"start": 5, "end": 25, "category": "funny", "score": 0.8,
                                                    "title": "t", "reason": "r", "hints": "origin=text"}]),
                                       encoding="utf-8")
    (work / "clips" / "5_funny_t.mp4").write_bytes(b"x")
    assert client.get("/api/clips/4712").json()["clips"][0]["hl"] is None
    page = client.get("/clips/4712").text
    assert "Score 0.80" in page and 'data-cat="funny" data-src="legacy"' in page and "Humor<" in page
