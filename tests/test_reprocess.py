"""Processing a video again: route, per-job analysis path, earlier clips keep their moments."""
import json

import pytest
from fastapi.testclient import TestClient

from src import main
from src.models import Moment


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    return tmp_path / "data"


@pytest.fixture
def client(data):
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def moment(start, title="t", **kw):
    return Moment(start=start, end=start + 20, category="funny", score=0.8, title=title, reason="r", **kw)


def test_earlier_moments_survive_when_their_clip_exists(data):
    work = data / "1"
    (work / "clips" / "raw").mkdir(parents=True)
    old = [moment(100, "alt mit Clip"), moment(200, "alt ohne Clip"), moment(300, "alt gleiche Sekunde"),
           moment(400, "alt gerendert")]
    (work / "moments.json").write_text(json.dumps([{**m.to_dict(), "extra": 1} for m in old]), encoding="utf-8")
    (work / "clips" / "raw" / "100_funny_alt_mit_Clip.mp4").write_bytes(b"x")
    (work / "clips" / "raw" / "300_funny_alt_gleiche_Sekunde.mp4").write_bytes(b"x")
    (work / "clips" / "400_funny_alt_gerendert.mp4").write_bytes(b"x")
    new = [moment(300.4, "neu"), moment(500, "neu 2")]
    out = main._with_kept(work, new)
    assert [m.title for m in out] == ["neu", "neu 2", "alt mit Clip", "alt gerendert"]
    assert main._with_kept(data / "nothing", new) == new


def test_mode_flag_pairs_the_local_server_and_spares_the_cloud():
    local = {"llm": {"provider": "ollama", "ollama": {"text_model": "x"}}, "pipeline": {"mode": "legacy"}}
    eng = main.apply_mode(local, "engine")
    assert eng["pipeline"]["mode"] == "engine" and eng["llm"]["provider"] == "llamacpp"
    assert eng["llm"]["ollama"] == {"text_model": "x"} and local["llm"]["provider"] == "ollama"   # input untouched
    assert main.apply_mode(eng, "legacy")["llm"]["provider"] == "ollama"
    cloud = main.apply_mode({"llm": {"provider": "anthropic"}}, "engine")
    assert cloud["pipeline"]["mode"] == "engine" and cloud["llm"]["provider"] == "anthropic"
    assert main.apply_mode(local, None) is local


def test_job_carries_the_mode_into_the_command(monkeypatch):
    from src import jobs
    seen = {}

    class Proc:
        stdout = iter(())
        pid = 1

        def wait(self):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(jobs.subprocess, "Popen", lambda cmd, **kw: seen.setdefault("cmd", cmd) and Proc())
    job = jobs.Job(id="a", vod="123", no_upload=True, mode="engine")
    jobs.manager._jobs[job.id] = job
    jobs.manager._order.append(job.id)
    try:
        jobs.manager._run(job)
        assert seen["cmd"][-4:] == ["123", "--no-upload", "--mode", "engine"] and job.status == "done"
        assert jobs.Job.from_dict(job.to_dict()).mode == "engine"
    finally:
        jobs.manager.delete(job.id)


def test_reprocess_route_queues_once_and_checks_its_input(client, data, monkeypatch):
    from src import web
    (data / "4711" / "clips").mkdir(parents=True)
    (data / "4711" / "info.json").write_text(json.dumps({"title": "Abend", "streamer": "Wer"}), encoding="utf-8")
    seen = []
    monkeypatch.setattr(web.manager, "submit", lambda vod, no_upload, title="", mode="": seen.append((vod, no_upload, title, mode)))
    r = client.post("/vods/4711/reprocess", data={"mode": "engine"}, follow_redirects=False)
    assert r.status_code == 303 and seen == [("4711", True, "Wer — Abend", "engine")]
    assert client.post("/vods/4711/reprocess", data={"mode": "turbo"}, follow_redirects=False).status_code == 400
    assert client.post("/vods/9999/reprocess", data={"mode": "legacy"}, follow_redirects=False).status_code == 404
    monkeypatch.setattr(web, "_busy_vod_ids", lambda: {"4711"})
    assert client.post("/vods/4711/reprocess", data={"mode": "legacy"}, follow_redirects=False).status_code == 409
    # an uploaded file whose source was freed cannot be fetched again
    (data / "local-x-12345678").mkdir()
    monkeypatch.setattr(web, "_busy_vod_ids", lambda: set())
    assert client.post("/vods/local-x-12345678/reprocess", data={"mode": "legacy"}, follow_redirects=False).status_code == 409


def test_pages_offer_the_button(client, data):
    (data / "4711" / "clips").mkdir(parents=True)
    (data / "4711" / "moments.json").write_text("[]", encoding="utf-8")
    assert "/vods/4711/reprocess" in client.get("/clips/4711").text
    assert "/vods/4711/reprocess" in client.get("/").text


def test_highlight_view_ignores_a_reused_id(data):
    from src import web
    hmap = {"highlight_0001": {"id": "highlight_0001", "start_ms": 500000, "scores": {"total": 80}}}
    assert web._highlight_view({"start": 100.0, "hints": "highlight=highlight_0001"}, hmap) is None
    assert web._highlight_view({"start": 500.0, "hints": "highlight=highlight_0001"}, hmap)["total"] == 80
