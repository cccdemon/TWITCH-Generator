"""Clip work page: one page per clip, monitors and timeline fixed, controls in tabs.
The video page only shows clips and links there."""
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from src.config import data_dir

A, B = "100_funny_a.mp4", "200_exciting_b.mp4"
TABS = ["Schnitt", "Bild", "Autocut", "Ton", "Overlays", "Text", "Senden"]


@pytest.fixture
def vod():
    d = data_dir() / "777"
    shutil.rmtree(d, ignore_errors=True)
    (d / "clips").mkdir(parents=True)
    for name in (A, B):
        (d / "clips" / name).write_bytes(b"MP4")
    (d / "moments.json").write_text(json.dumps([
        {"start": 100.0, "end": 130.0, "title": "Erster", "category": "funny", "score": 0.9},
        {"start": 200.0, "end": 230.0, "title": "Zweiter", "category": "exciting", "score": 0.8}]))
    (d / "info.json").write_text(json.dumps({"vod_id": "777", "duration": 400.0}))
    yield d
    shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
def client():
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def test_work_page_ok(vod, client):
    r = client.get(f"/clips/777/{A}/edit")
    assert r.status_code == 200
    for tab in TABS:
        assert f">{tab}<" in r.text
    assert f"/clips/777/{B}/edit" in r.text          # next clip
    assert 'href="/clips/777"' in r.text             # back to the video
    assert "1/2" in r.text


def test_work_page_404(vod, client):
    assert client.get("/clips/777/nope.mp4/edit").status_code == 404
    assert client.get(f"/clips/999999/{A}/edit").status_code == 404


def test_file_route_still_serves_the_clip(vod, client):
    r = client.get(f"/clips/777/{A}")
    assert r.status_code == 200 and r.content == b"MP4"


def test_vod_page_links_to_work_page(vod, client):
    r = client.get("/clips/777")
    assert r.status_code == 200
    for name in (A, B):
        assert f"/clips/777/{name}/edit" in r.text
    assert "loadPanel" not in r.text and "togglePanel" not in r.text
