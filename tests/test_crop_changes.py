"""Picture regions that change inside a clip: validation, the filter graph, the API."""
import json

import pytest
from fastapi.testclient import TestClient

from src import clip, posting

FULL = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
SPLIT = {"layout": "split", "cam": {"x": 0.0, "y": 0.0, "w": 0.3, "h": 0.3}, "game": {"x": 0.2, "y": 0.0, "w": 0.6, "h": 1.0}, "top": 0.4}
CROP = {"layout": "crop", "game": {"x": 0.3, "y": 0.0, "w": 0.3, "h": 1.0}}


def test_changes_are_validated_sorted_and_kept_apart():
    out = posting.validate_crops([{"at": 106.0, **CROP}, {"at": 103.0, **SPLIT}], 100.0, 110.0)
    assert [c["at"] for c in out] == [103.0, 106.0] and out[0]["layout"] == "split" and out[1]["layout"] == "crop"
    assert out[0]["top"] == 0.4 and "cam" not in out[1]
    assert posting.validate_crops(None, 0, 1) == [] and posting.validate_crops([], 0, 1) == []
    for bad, why in (([{"at": 100.1, **CROP}], "start"), ([{"at": 109.9, **CROP}], "end"),
                     ([{"at": 104.0, **CROP}, {"at": 104.1, **SPLIT}], "each other"),
                     ([{**CROP}], "no time"), ([{"at": 104.0, "layout": "wide", "game": FULL}], "layout"), ("x", "type")):
        with pytest.raises(ValueError):
            posting.validate_crops(bad, 100.0, 110.0)
    with pytest.raises(ValueError):
        posting.validate_crops([{"at": 100.0 + i, **CROP} for i in range(1, 30)], 100.0, 200.0)


def test_pieces_graph_cuts_the_picture_at_every_change_but_the_sound_only_at_real_cuts():
    pieces = [{"start": 0.0, "end": 4.0, **SPLIT}, {"start": 4.0, "end": 10.0, **CROP}]
    g, v, a = clip._pieces_graph(pieces, [(0.0, 10.0)], 1080, 1920, audio=True)
    assert (v, a) == ("[vcut]", "[acut]") and "[0:v]split=2[pv0][pv1]" in g
    assert "[pv0]trim=start=0.000:end=4.000,split=2[pa0][pb0]" in g and "vstack=inputs=2,setpts=PTS-STARTPTS[pk0]" in g
    assert "[pv1]trim=start=4.000:end=10.000,crop=iw*0.3:" in g and "[pk0][pk1]concat=n=2:v=1:a=0[vcut]" in g
    # one uncut stretch of sound: no split in the audio, no fade at the change of regions
    assert "[0:a]asplit=1[ca0]" in g and "afade" not in g and "concat=n=1:v=0:a=1[acut]" in g
    g, v, a = clip._pieces_graph(pieces, [(0.0, 10.0)], 1080, 1920, audio=False)
    assert a is None and "[0:a]" not in g
    # the facecam cell follows `top` of its own piece
    assert "scale=1080:768" in g or ":768" in g


def test_subtitles_are_burnt_before_the_timestamps_are_reset():
    g, _, _ = clip._pieces_graph([{"start": 2.0, "end": 5.0, **CROP}], [(2.0, 5.0)], 1080, 1920, audio=False,
                                 subs="subtitles=x.srt")
    assert g.index("subtitles=x.srt") < g.index("setpts=PTS-STARTPTS")


@pytest.fixture
def ffmpeg(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        open(cmd[-1], "wb").close()

    monkeypatch.setattr(clip.subprocess, "run", run)
    monkeypatch.setattr(clip, "has_audio", lambda p: True)
    return calls


def graph_of(cmd):
    return cmd[cmd.index("-filter_complex") + 1]


def test_render_splits_the_window_at_the_changes(ffmpeg, tmp_path):
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "a.mp4", start=100.0, duration=10.0, layout="split",
                       facecam=SPLIT["cam"], game=SPLIT["game"], top=0.4,
                       changes=[{"at": 104.0, **CROP}, {"at": 107.5, **SPLIT}])
    cmd = ffmpeg[-1]
    g = graph_of(cmd)
    assert cmd.count("-filter_complex") == 1 and "-vf" not in cmd
    assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"] == ["[vcut]", "[acut]"]
    assert "trim=start=0.000:end=4.000" in g and "trim=start=4.000:end=7.500" in g and "trim=start=7.500:end=10.000" in g
    assert "concat=n=3:v=1:a=0[vcut]" in g and "asplit=1" in g

    # changes outside the window are ignored: the plain render, byte for byte
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "b.mp4", start=100.0, duration=10.0, layout="crop", game=CROP["game"])
    plain = ffmpeg[-1]
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "c.mp4", start=100.0, duration=10.0, layout="crop", game=CROP["game"],
                       changes=[{"at": 99.0, **SPLIT}, {"at": 110.0, **SPLIT}])
    assert ffmpeg[-1][:-1] == plain[:-1]


def test_changes_and_autocut_together(ffmpeg, tmp_path):
    # kept: 100-103 and 105-110; change at 106 → three pictures, two stretches of sound
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "a.mp4", start=100.0, duration=10.0, layout="crop", game=FULL,
                       keep=[(100.0, 103.0), (105.0, 110.0)], changes=[{"at": 106.0, **SPLIT}])
    g = graph_of(ffmpeg[-1])
    assert "trim=start=0.000:end=3.000" in g and "trim=start=5.000:end=6.000" in g and "trim=start=6.000:end=10.000" in g
    assert "concat=n=3:v=1:a=0[vcut]" in g and "concat=n=2:v=0:a=1[acut]" in g and "afade" in g
    assert "[pv2]trim=start=6.000:end=10.000,split=2" in g           # only the last piece is the split layout
    # a change that falls into a cut still switches the picture for what follows
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "b.mp4", start=100.0, duration=10.0, layout="crop", game=FULL,
                       keep=[(100.0, 103.0), (105.0, 110.0)], changes=[{"at": 104.0, **SPLIT}])
    g = graph_of(ffmpeg[-1])
    assert "concat=n=2:v=1:a=0[vcut]" in g and "[pv1]trim=start=5.000:end=10.000,split=2" in g


# ------------------------------------------------------------------- api ----
@pytest.fixture
def vod(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    d = tmp_path / "data" / "888"
    (d / "clips" / "raw").mkdir(parents=True)
    name = "100_funny_Test.mp4"
    (d / "moments.json").write_text(json.dumps([{"start": 100.0, "end": 110.0, "category": "funny", "score": 0.9,
                                                 "title": "Test", "reason": "r", "hints": "direct"}]), encoding="utf-8")
    (d / "clips" / "raw" / name).write_bytes(b"x")
    (d / "clips" / "raw" / name).with_suffix(".json").write_text('{"start": 95.0, "end": 115.0}', encoding="utf-8")
    return d, name


@pytest.fixture
def client(vod):
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def test_render_stores_the_changes_and_reset_clears_them(client, vod, monkeypatch):
    d, name = vod
    seen = {}

    def render(source, out_path, **kw):
        seen.update(kw)
        out_path.write_bytes(b"rendered")

    monkeypatch.setattr(clip, "render_custom", render)
    body = {"start": 100.0, "end": 110.0, "crop": SPLIT, "crops": [{"at": 106.0, **CROP}]}
    r = client.post(f"/api/post/888/{name}/trim", json=body)
    assert r.status_code == 200, r.text
    assert seen["layout"] == "split" and seen["changes"] == [{"at": 106.0, **CROP}]
    assert r.json()["window"]["crops"] == [{"at": 106.0, **CROP}]
    assert client.get(f"/api/post/888/{name}").json()["window"]["crops"][0]["at"] == 106.0
    assert posting.PostStore(d).get(name)["crops"] == [{"at": 106.0, **CROP}]

    # rendering again without changes drops them
    client.post(f"/api/post/888/{name}/trim", json={"start": 100.0, "end": 110.0, "crop": SPLIT})
    assert posting.PostStore(d).get(name)["crops"] is None and seen["changes"] is None

    bad = client.post(f"/api/post/888/{name}/trim", json={**body, "crops": [{"at": 100.05, **CROP}]})
    assert bad.status_code == 400 and "Bildwechsel" in bad.json()["detail"]

    client.post(f"/api/post/888/{name}/trim", json=body)
    assert client.post(f"/api/post/888/{name}/reset").json()["window"]["crops"] == []
    assert posting.PostStore(d).get(name)["crops"] is None


def test_panel_page_carries_the_controls(client, vod):
    page = client.get(f"/clips/888/{vod[1]}/edit").text
    assert 'data-a="segadd"' in page and "function segFollow" in page and "Ab hier anderer Ausschnitt" in page
