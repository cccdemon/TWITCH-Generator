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


def test_direct_mode_makes_the_whole_video_one_clip(data, monkeypatch):
    from src import clip, regions
    from src.models import VodInfo
    work = data / "local-short-12345678"
    work.mkdir()
    media = work / "local-short-12345678.mp4"
    monkeypatch.setattr(main.timing, "probe_duration", lambda p: 42.5)
    monkeypatch.setattr(clip, "probe_size", lambda p: (1080, 1920))
    m = main.direct_moment(VodInfo(vod_id=work.name, url="", title="Mein Short"), media, work, lambda s: None)
    assert (m.start, m.end, m.category, m.title, m.hints) == (0.0, 42.5, "clip", "Mein Short", "direct")
    assert clip.pads({"clip": {"pad_start": 1.5, "pad_end": 1.5}}, m) == (0.0, 0.0)
    assert clip.clip_name(m) == "0_clip_Mein_Short"
    spec = regions.load_vod(work)                       # portrait: whole frame, no facecam split
    assert spec["layout"] == "crop" and spec["game"] == {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}

    # landscape: regions stay untouched; picked regions are never overwritten
    other = data / "local-wide-12345678"
    other.mkdir()
    monkeypatch.setattr(clip, "probe_size", lambda p: (1920, 1080))
    main.direct_moment(VodInfo(vod_id=other.name, url=""), other / "x.mp4", other, lambda s: None)
    assert regions.load_vod(other) is None
    monkeypatch.setattr(main.timing, "probe_duration", lambda p: 0.0)
    assert main.direct_moment(VodInfo(vod_id="x", url=""), media, work, lambda s: None) is None


def test_direct_mode_leaves_the_model_server_alone():
    local = {"llm": {"provider": "ollama"}}
    out = main.apply_mode(local, "direct")
    assert out["pipeline"]["mode"] == "direct" and out["llm"]["provider"] == "ollama"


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
    # housekeeping lives on the video page only; lists just open a video
    assert "/vods/4711/reprocess" not in client.get("/").text and "/clips/4711" in client.get("/").text


def test_highlights_of_an_earlier_run_keep_their_details(data):
    """Two engine runs on one video: both number from highlight_0001, both stay readable."""
    from src import semantic, web
    from src.models import TranscriptSegment
    work = data / "4711"
    work.mkdir()
    segs = [TranscriptSegment(start=i * 10.0, end=i * 10.0 + 8, text=f"Satz {i}.") for i in range(60)]

    def run(start, humor, title):
        c = semantic.Candidate(start=start, end=start + 38, humor=humor, education=10, excitement=20,
                               confidence=80, standalone_context=80, title=title, reason=f"Grund {title}")
        hs = semantic.assemble([c], segs, {}, audio=[])
        semantic.save(hs, work / "highlights.json")
        return semantic.to_moments(hs)[0].to_dict()

    first = run(100, 90, "erster Lauf")
    (work / semantic.ARCHIVE).unlink()             # as written by a version without the archive
    second = run(300, 75, "zweiter Lauf")
    assert first["hints"] == second["hints"] == "highlight=highlight_0001"         # same id, different passages
    assert len(json.loads((work / "highlights.json").read_text(encoding="utf-8"))) == 1   # the file is the last run
    hmap = web._highlights_map("4711")
    assert web._highlight_view(first, hmap)["reason"] == "Grund erster Lauf"
    assert web._highlight_view(first, hmap)["total"] == 90
    assert web._highlight_view(second, hmap)["total"] == 75
    # the same passage rated again: the newer rating wins
    again = run(100, 82, "erster Lauf, neu bewertet")
    assert web._highlight_view(again, web._highlights_map("4711"))["total"] == 82
    assert web._highlight_view({"start": 100.0, "hints": "origin=text"}, hmap) is None   # legacy moment
