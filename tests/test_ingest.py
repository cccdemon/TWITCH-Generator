"""Local files and uploads as input (src/ingest.py), single stages (src/main.run_stage)."""
import json

import pytest
from fastapi.testclient import TestClient
from rich.console import Console

from src import config, ingest, main, semantic
from src.models import TranscriptSegment


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    assert config.data_dir() == tmp_path / "data"
    return tmp_path / "data"


def video(path, size=2048):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\x00" * size)
    return path


def test_twitch_sources_are_not_local(data, tmp_path):
    assert not ingest.is_local("123456789")
    assert not ingest.is_local("https://www.twitch.tv/videos/123456789")
    assert not ingest.is_local(str(tmp_path / "missing.mp4"))
    assert not ingest.is_local("")
    assert ingest.is_local(str(video(tmp_path / "a.mp4")))
    assert ingest.is_local("local-a-0123abcd") and not ingest.is_local("local-../etc")


def test_id_is_stable_and_safe_for_urls(data, tmp_path):
    f = video(tmp_path / "Mein Stream — Folge 3!.mp4")
    vid = ingest.source_id(str(f))
    assert vid == ingest.source_id(str(f)) and vid.startswith("local-mein-stream-folge-3-")
    assert ingest.is_id(vid) and ingest.source_id(vid) == vid
    assert ingest.source_id(str(tmp_path / "gone.mp4")) is None


def test_adopt_keeps_the_original_and_writes_info(data, tmp_path):
    f = video(tmp_path / "talk.mp4")
    vid = ingest.adopt(f, log=lambda s: None)
    work = data / vid
    assert f.exists() and (work / f"{vid}.mp4").stat().st_size == 2048 and (work / "clips").is_dir()
    info = json.loads((work / "info.json").read_text(encoding="utf-8"))
    assert info["title"] == "talk" and info["source"] == "file" and info["vod_id"] == vid
    assert ingest.adopt(f, log=lambda s: None) == vid            # again: nothing to do
    vod, media = ingest.resolve(str(f), log=lambda s: None)
    assert vod.vod_id == vid and vod.title == "talk" and media == work / f"{vid}.mp4"
    assert ingest.resolve(vid)[1] == media


def test_adopt_move_takes_the_upload(data):
    f = video(ingest.uploads_dir() / "clip.mov")
    vid = ingest.adopt(f, move=True, title="Mein Titel", log=lambda s: None)
    assert not f.exists() and (data / vid / f"{vid}.mp4").exists()
    assert json.loads((data / vid / "info.json").read_text(encoding="utf-8"))["title"] == "Mein Titel"


def test_other_containers_are_remuxed_and_a_failure_is_reported(data, tmp_path, monkeypatch):
    calls = []

    def remux(src, dst):
        calls.append(src.name)
        dst.write_bytes(b"mp4")

    monkeypatch.setattr(ingest, "_remux", remux)
    vid = ingest.adopt(video(tmp_path / "rec.mkv"), log=lambda s: None)
    assert calls == ["rec.mkv"] and (data / vid / f"{vid}.mp4").read_bytes() == b"mp4"

    def broken(src, dst):
        raise RuntimeError("cannot bring x.webm into an MP4 container")

    monkeypatch.setattr(ingest, "_remux", broken)
    with pytest.raises(RuntimeError):
        ingest.adopt(video(tmp_path / "x.webm"), log=lambda s: None)


def test_resolve_says_when_the_source_was_freed(data, tmp_path):
    vid = ingest.adopt(video(tmp_path / "talk.mp4"), log=lambda s: None)
    (data / vid / f"{vid}.mp4").unlink()
    with pytest.raises(FileNotFoundError):
        ingest.resolve(vid)


# ------------------------------------------------------------------ upload ----
@pytest.fixture
def client(data):
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def test_upload_queues_a_job_on_the_new_id(client, data, monkeypatch):
    from src import web
    seen = []
    monkeypatch.setattr(web.manager, "submit",
                        lambda vod, no_upload, title="", mode="": seen.append((vod, no_upload, title, mode))
                        or type("J", (), {"id": "j1"})())
    r = client.put("/api/upload", params={"name": "Mein Talk (1).mp4", "mode": "engine"}, content=b"\x01" * 4096)
    assert r.status_code == 200, r.text
    vid = r.json()["vod_id"]
    assert seen == [(vid, True, "Mein Talk (1)", "engine")] and (data / vid / f"{vid}.mp4").stat().st_size == 4096
    assert client.put("/api/upload", params={"name": "a.mp4", "mode": "turbo"}, content=b"x").status_code == 400
    assert client.put("/api/upload", params={"name": "short.mp4", "mode": "direct"}, content=b"y" * 10).status_code == 200
    assert seen[-1][3] == "direct"
    assert not list(ingest.uploads_dir().iterdir())              # moved, no leftovers
    assert web._job_vod_id(vid) == vid


def test_upload_rejects_other_files_and_needs_login(client, data):
    from src import web
    assert client.put("/api/upload", params={"name": "notes.txt"}, content=b"x").status_code == 415
    assert client.put("/api/upload", params={"name": "a.mp4"}, content=b"").status_code == 400
    assert not list(ingest.uploads_dir().glob("*"))                # nothing left behind by refused uploads


def test_upload_is_refused_when_the_disk_cannot_hold_it(client, data, monkeypatch):
    from src import web
    monkeypatch.setattr(web.shutil, "disk_usage", lambda p: type("U", (), {"free": web._UPLOAD_RESERVE + 10})())
    r = client.put("/api/upload", params={"name": "a.mp4"}, content=b"x" * 100)
    assert r.status_code == 507 and "Plattenplatz" in r.json()["detail"]


def test_start_page_offers_the_upload_and_the_api_needs_login(client, data):
    from src import web
    page = client.get("/").text
    assert 'id="drop"' in page and "/api/upload?name=" in page and 'id="upmode"' in page
    assert TestClient(web.app).put("/api/upload", params={"name": "a.mp4"}, content=b"x").status_code == 401


# ------------------------------------------------------------------ stages ----
CFG = {"llm": {"provider": "llamacpp"},
       "clips": {"minimum_score": 70, "pre_roll_seconds": 0, "post_roll_seconds": 0}}


def _work(data):
    work = data / "4711"
    work.mkdir()
    segs = [TranscriptSegment(start=i * 10.0, end=i * 10.0 + 8, text=f"Satz {i}.") for i in range(30)]
    (work / "transcript.json").write_text(json.dumps([s.__dict__ for s in segs]), encoding="utf-8")
    c = semantic.Candidate(start=100, end=138, humor=80, education=10, excitement=20, confidence=80,
                           standalone_context=80, title="t")
    (work / "semantic_candidates.json").write_text(json.dumps({"merged": [], "rated": [c.model_dump()]}),
                                                   encoding="utf-8")
    (work / "audio.json").write_text(json.dumps({"params": {}, "data": [[100.0, 1.0]]}), encoding="utf-8")
    return work


def test_stage_score_recomputes_totals_without_a_model(data, monkeypatch):
    from src import llm
    monkeypatch.setattr(llm, "structured", lambda **kw: pytest.fail("score must not call the model"))
    work = _work(data)
    quiet = Console(file=open(work / "log.txt", "w", encoding="utf-8"))
    assert main.run_stage("score", "4711", CFG, quiet) == 0
    h = json.loads((work / "highlights.json").read_text(encoding="utf-8"))[0]
    assert h["scores"]["audio"] == 60.0 and h["scores"]["total"] == pytest.approx(80 * 0.89 + 60 * 0.11, abs=0.01)
    assert json.loads((work / "moments.json").read_text(encoding="utf-8"))[0]["hints"] == "highlight=highlight_0001"
    # other weights, same ratings: only the arithmetic changes
    speech_only = {**CFG, "scoring": {"weights": {"speech_weight": 1, "audio_weight": 0, "visual_weight": 0}}}
    assert main.run_stage("score", "4711", speech_only, quiet) == 0
    assert json.loads((work / "highlights.json").read_text(encoding="utf-8"))[0]["scores"]["total"] == 80


def test_stage_reports_what_is_missing(data):
    quiet = Console(file=open(data / "log.txt", "w", encoding="utf-8"))
    assert main.run_stage("score", "999", CFG, quiet) == 1               # no such video
    (data / "5").mkdir()
    assert main.run_stage("rate", "5", CFG, quiet) == 1                  # no transcript
    assert main.run_stage("cut", "5", CFG, quiet) == 1                   # no media, no moments
    assert main.run_stage("transcribe", "5", CFG, quiet) == 1            # no media
