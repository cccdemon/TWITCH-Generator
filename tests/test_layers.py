"""Clip layers: media library, validation, the mix graph, render and API."""
import json

import pytest
from fastapi.testclient import TestClient

from src import assets, clip, posting


@pytest.fixture
def lib(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    d = assets.assets_dir()
    facts = {"musik.mp3": {"duration": 30.0, "has_audio": True, "width": None, "height": None},
             "logo.png": {"duration": None, "has_audio": False, "width": 800, "height": 200},
             "einspieler.mp4": {"duration": 4.0, "has_audio": True, "width": 1920, "height": 1080},
             "stumm.mp4": {"duration": 4.0, "has_audio": False, "width": 1920, "height": 1080}}
    for name in facts:
        (d / name).write_bytes(b"x" * 10)
    monkeypatch.setattr(assets, "probe", lambda p: dict(facts[p.name]))
    return d


def test_library_lists_by_kind_and_keeps_names_harmless(lib):
    rows = {r["name"]: r for r in assets.listing()}
    assert rows["musik.mp3"]["kind"] == "audio" and rows["logo.png"]["kind"] == "image" and rows["einspieler.mp4"]["kind"] == "video"
    assert rows["logo.png"]["width"] == 800 and rows["musik.mp3"]["duration"] == 30.0
    assert assets.safe_name("../../Mein Jingle (1).MP3") == "Mein_Jingle_1_.MP3"
    assert assets.kind_of("notes.txt") is None
    assert assets.path_of("../settings.json") is None and assets.path_of("fehlt.mp3") is None
    assert assets.remove("logo.png") and assets.info("logo.png") is None and not assets.remove("logo.png")


def test_validation_clamps_and_explains(lib):
    out = assets.validate_layers({"main_volume": 3, "audio": [{"asset": "musik.mp3", "at": 95, "volume": 0.3, "fade_in": 99, "loop": 1}],
                                  "overlays": [{"asset": "logo.png", "at": 104, "length": 3, "x": 0.9, "y": 0.1, "w": 0.5, "sound": True}]},
                                 100.0, 110.0)
    assert out["main_volume"] == 2.0
    a, o = out["audio"][0], out["overlays"][0]
    assert a["at"] == 100.0 and a["volume"] == 0.3 and a["fade_in"] == 10.0 and a["loop"] is True and a["length"] is None
    assert o["x"] == 0.9 and o["w"] == 0.5 and o["sound"] is False            # may stick out of the frame; a still has no sound
    free = assets.validate_layers({"overlays": [{"asset": "logo.png", "at": 101, "x": -0.3, "y": -0.2, "w": 1.6},
                                                {"asset": "logo.png", "at": 101, "x": -9, "y": 5, "w": 9}]}, 100.0, 110.0)["overlays"]
    assert (free[0]["x"], free[0]["y"], free[0]["w"]) == (-0.3, -0.2, 1.6)
    assert (free[1]["x"], free[1]["y"], free[1]["w"]) == (-1.98, 0.98, 2.0)   # a strip of it always stays in the picture
    assert assets.validate_layers(None, 0, 1) is None
    assert assets.validate_layers({"main_volume": 1.0, "audio": [], "overlays": []}, 0, 1) is None    # nothing to add
    assert assets.validate_layers({"main_volume": 0.5}, 0, 1)["main_volume"] == 0.5
    for bad, word in (({"audio": [{"asset": "fehlt.mp3"}]}, "fehlt"), ({"audio": [{"asset": "logo.png"}]}, "nicht geeignet"),
                      ({"audio": [{"asset": "stumm.mp4"}]}, "keinen Ton"), ({"overlays": [{"asset": "musik.mp3"}]}, "nicht geeignet"),
                      ({"audio": [{"asset": "musik.mp3", "at": 109.95}]}, "Ende"),
                      ({"audio": [{"asset": "musik.mp3"}] * 9}, "höchstens")):
        with pytest.raises(ValueError, match=word):
            assets.validate_layers(bad, 100.0, 110.0)


def test_times_move_with_the_cuts():
    keep = [(0.0, 3.0), (5.0, 10.0)]                       # 3-5 is cut out
    assert assets.to_output_time(2.0, keep) == 2.0
    assert assets.to_output_time(4.0, keep) == 3.0          # inside the cut: lands where the next piece starts
    assert assets.to_output_time(6.0, keep) == 4.0
    assert assets.to_output_time(99.0, keep) == 8.0


def test_mix_graph(lib):
    layers = assets.validate_layers({"main_volume": 0.8,
                                     "audio": [{"asset": "musik.mp3", "at": 2.0, "volume": 0.25, "fade_in": 1, "fade_out": 2, "loop": True}],
                                     "overlays": [{"asset": "logo.png", "at": 1.0, "length": 3, "x": 0.25, "y": 0.1, "w": 0.5, "opacity": 0.8},
                                                  {"asset": "einspieler.mp4", "at": 6.0, "x": 0, "y": 0.3, "w": 1, "sound": True, "volume": 0.5}]},
                                    0.0, 10.0)
    inputs, g, v, a = clip._layers_graph(layers, [(0.0, 10.0)], 10.0, "[vcut]", "[acut]", 1080, 1920)
    # one input per layer, in the order they are used: still (looped), video, music (looped)
    assert inputs[:5] == ["-loop", "1", "-framerate", "30", "-i"] and inputs.count("-i") == 3 and "-stream_loop" in inputs
    assert "[1:v]scale=540:-1,format=rgba,colorchannelmixer=aa=0.800[lo0]" in g
    assert "[vcut][lo0]overlay=x=270:y=192:eof_action=pass:enable='between(t,1.000,4.000)'[lv0]" in g
    assert "[2:v]trim=0:4.000,setpts=PTS-STARTPTS+6.000/TB,scale=1080:-1,format=rgba[lo1]" in g
    assert "[lv0][lo1]overlay=x=0:y=576" in g and "between(t,6.000,10.000)" in g and v == "[lv1]"
    assert "[acut]volume=0.800[lmain]" in g
    assert "[2:a]atrim=0:4.000,asetpts=PTS-STARTPTS,volume=0.500,adelay=6000:all=1[los1]" in g     # the clip's own sound
    assert "[3:a]atrim=0:8.000,asetpts=PTS-STARTPTS,volume=0.250,afade=t=in:st=0:d=1.00,afade=t=out:st=6.000:d=2.00,adelay=2000:all=1[la0]" in g
    assert "[lmain][los1][la0]amix=inputs=3:normalize=0:dropout_transition=0,alimiter=limit=0.97,apad,atrim=0:10.000[lmix]" in g and a == "[lmix]"


def test_mix_graph_without_source_sound_and_after_cuts(lib):
    layers = assets.validate_layers({"audio": [{"asset": "musik.mp3", "at": 6.0}]}, 0.0, 10.0)
    _, g, v, a = clip._layers_graph(layers, [(0.0, 3.0), (5.0, 10.0)], 8.0, "[vcut]", None, 1080, 1920)
    assert "lmain" not in g and "adelay=4000:all=1" in g and "amix=inputs=1" in g and (v, a) == ("[vcut]", "[lmix]")
    # a layer that would start after the end is left out; nothing to mix then
    late = {"main_volume": 1.0, "audio": [{"asset": "musik.mp3", "at": 9.99, "volume": 1, "fade_in": 0, "fade_out": 0, "loop": False, "length": None}], "overlays": []}
    inputs, g, v, a = clip._layers_graph(late, [(0.0, 3.0)], 3.0, "[vcut]", None, 1080, 1920)
    assert inputs == [] and a is None


@pytest.fixture
def ffmpeg(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        open(cmd[-1], "wb").close()

    monkeypatch.setattr(clip.subprocess, "run", run)
    monkeypatch.setattr(clip, "has_audio", lambda p: True)
    return calls


def test_render_puts_layer_inputs_before_the_output_options(ffmpeg, lib, tmp_path):
    layers = assets.validate_layers({"audio": [{"asset": "musik.mp3", "at": 102.0, "volume": 0.2}],
                                     "overlays": [{"asset": "logo.png", "at": 101.0, "length": 2, "w": 0.4}]}, 100.0, 110.0)
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "a.mp4", start=100.0, duration=10.0, layout="crop",
                       game={"x": 0, "y": 0, "w": 1, "h": 1}, keep=[(100.0, 104.0), (105.0, 110.0)], layers=layers)
    cmd = ffmpeg[-1]
    t_at = cmd.index("-t")
    assert [i for i, x in enumerate(cmd) if x == "-i"][-1] < t_at and cmd.count("-i") == 3     # source + still + music
    assert cmd[t_at + 1] == "9.000"                                                            # the finished length
    g = cmd[cmd.index("-filter_complex") + 1]
    assert cmd.count("-filter_complex") == 1 and "concat=n=2:v=1:a=0[vcut]" in g
    assert "between(t,1.000,3.000)" in g and "adelay=2000:all=1" in g                          # times relative to the window
    assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"] == ["[lv0]", "[lmix]"]

    # without layers nothing changes
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "b.mp4", start=100.0, duration=10.0, layout="crop", game=None)
    assert "-vf" in ffmpeg[-1] and ffmpeg[-1].count("-i") == 1


# ------------------------------------------------------------------- api ----
@pytest.fixture
def vod(lib):
    d = lib.parent / "999"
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


def test_library_api(client, lib, monkeypatch):
    assert {a["name"] for a in client.get("/api/assets").json()["assets"]} >= {"musik.mp3", "logo.png"}
    assert client.put("/api/assets", params={"name": "notiz.txt"}, content=b"x").status_code == 415
    assert client.put("/api/assets", params={"name": "leer.mp3"}, content=b"").status_code == 400
    monkeypatch.setattr(assets, "probe", lambda p: {"duration": 2.5, "has_audio": True, "width": None, "height": None})
    r = client.put("/api/assets", params={"name": "Mein Effekt!.wav"}, content=b"RIFF" + b"\0" * 100)
    assert r.status_code == 200 and r.json()["asset"] == {**r.json()["asset"], "name": "Mein_Effekt_.wav", "kind": "audio", "duration": 2.5}
    assert client.get("/api/assets/Mein_Effekt_.wav").status_code == 200
    # a file ffprobe cannot read is not kept
    monkeypatch.setattr(assets, "probe", lambda p: {"duration": None, "has_audio": False, "width": None, "height": None})
    assert client.put("/api/assets", params={"name": "kaputt.mp3"}, content=b"zzz").status_code == 415
    assert assets.path_of("kaputt.mp3") is None
    assert client.delete("/api/assets/Mein_Effekt_.wav").status_code == 200
    assert client.get("/api/assets/Mein_Effekt_.wav").status_code == 404
    from src import web
    assert TestClient(web.app).get("/api/assets").status_code == 401


def test_render_stores_layers_and_reset_clears_them(client, vod, monkeypatch):
    d, name = vod
    seen = {}

    def render(source, out_path, **kw):
        seen.update(kw)
        out_path.write_bytes(b"rendered")

    monkeypatch.setattr(clip, "render_custom", render)
    layers = {"main_volume": 0.7, "audio": [{"asset": "musik.mp3", "at": 101.0, "volume": 0.3}], "overlays": []}
    r = client.post(f"/api/post/999/{name}/trim", json={"start": 100.0, "end": 110.0, "layers": layers})
    assert r.status_code == 200, r.text
    assert seen["layers"]["audio"][0]["asset"] == "musik.mp3" and seen["layers"]["main_volume"] == 0.7
    assert r.json()["window"]["layers"]["audio"][0]["at"] == 101.0
    assert posting.PostStore(d).get(name)["layers"]["main_volume"] == 0.7
    bad = client.post(f"/api/post/999/{name}/trim", json={"start": 100.0, "end": 110.0, "layers": {"audio": [{"asset": "weg.mp3"}]}})
    assert bad.status_code == 400 and "Mediathek" in bad.json()["detail"]
    assert client.post(f"/api/post/999/{name}/reset").json()["window"]["layers"] is None


def test_panel_page_carries_the_controls(client, vod):
    page = client.get(f"/clips/999/{vod[1]}/edit").text
    assert 'data-a="laddaudio"' in page and 'data-z="in"' in page and "function laySync" in page and "function zoomTo" in page
