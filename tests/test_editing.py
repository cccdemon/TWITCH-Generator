"""Sound processing, 16:9 output and splitting a clip into parts."""
import json

import pytest
from fastapi.testclient import TestClient

from src import assets, clip, posting
from src.models import TranscriptSegment


# -------------------------------------------------------- sound processing ----
def test_fx_validation_keeps_only_what_is_on():
    assert assets.validate_fx({"highpass": True, "denoise": "2", "gate": False, "normalize": 1, "unknown": True}) == \
        {"highpass": True, "normalize": True, "denoise": 2}
    assert assets.validate_fx({"denoise": 9}) == {} and assets.validate_fx(None) == {} and assets.validate_fx("x") == {}


def test_fx_chain_order_clean_then_shape_then_level():
    chain = assets.fx_chain({"compressor": True, "clarity": True, "deesser": True, "gate": True, "denoise": 3, "highpass": True})
    names = [c.split("=")[0] for c in chain]
    assert names == ["highpass", "afftdn", "agate", "deesser", "equalizer", "equalizer", "acompressor"]
    assert "nr=22" in chain[1]
    assert assets.fx_chain({}) == [] and assets.fx_chain(None) == []
    assert assets.fx_master({"normalize": True})[0].startswith("loudnorm=I=-14") and assets.fx_master({}) == ["alimiter=limit=0.97"]


def test_processing_alone_is_a_layer_setting_and_lands_on_the_original_track(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path))
    layers = assets.validate_layers({"fx": {"denoise": 1, "normalize": True}}, 0.0, 10.0)
    assert layers and layers["fx"] == {"normalize": True, "denoise": 1} and layers["audio"] == []
    assert assets.validate_layers({"fx": {"denoise": 0}}, 0.0, 10.0) is None
    _, g, v, a = clip._layers_graph(layers, [(0.0, 10.0)], 10.0, "[vcut]", "[acut]", 1080, 1920)
    assert "[acut]afftdn=nr=8:nf=-30:tn=1,volume=1.000[lmain]" in g
    assert "amix=inputs=1:normalize=0:dropout_transition=0,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,apad,atrim=0:10.000[lmix]" in g
    assert "alimiter" not in g and (v, a) == ("[vcut]", "[lmix]")


@pytest.fixture
def ffmpeg(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        open(cmd[-1], "wb").close()

    monkeypatch.setattr(clip.subprocess, "run", run)
    monkeypatch.setattr(clip, "has_audio", lambda p: True)
    return calls


def test_audio_sample_with_and_without_processing(ffmpeg, tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path))
    clip.audio_sample(tmp_path / "s.mp4", 12.5, 10.0, tmp_path / "p" / "a.m4a", {"highpass": True, "normalize": True})
    cmd = ffmpeg[-1]
    assert cmd[cmd.index("-af") + 1] == "highpass=f=80,loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000" and "-vn" in cmd
    assert cmd[cmd.index("-ss") + 1] == "12.500"
    clip.audio_sample(tmp_path / "s.mp4", 12.5, 10.0, tmp_path / "p" / "b.m4a", None)
    assert ffmpeg[-1][ffmpeg[-1].index("-af") + 1] == "anull"


# ------------------------------------------------------------------ format ----
def test_frame_size_turns_the_configured_size_for_landscape():
    assert posting.frame_size({}, "portrait") == (1080, 1920) and posting.frame_size({}, "landscape") == (1920, 1080)
    assert posting.frame_size({"clip": {"width": 720, "height": 1280}}, "landscape") == (1280, 720)


# ------------------------------------------------------------------- split ----
def test_split_points_prefer_sentence_ends_and_never_leave_a_stub():
    assert posting.split_points(50.0, 60.0, []) == []
    assert posting.split_points(150.0, 60.0, []) == [60.0, 120.0]
    # sentence ends at 55 and 112: taken instead of the hard limit
    assert posting.split_points(150.0, 60.0, [20.0, 55.0, 70.0, 112.0, 140.0]) == [55.0, 112.0]
    # an edge early in the part is ignored (the part would be much shorter than allowed)
    assert posting.split_points(100.0, 60.0, [10.0, 20.0]) == [60.0]
    # 63 s at 60 s per part: the cut moves forward so the last part is not a 3-second stub
    assert posting.split_points(63.0, 60.0, []) == [58.0]
    pts = posting.split_points(200.0, 60.0, [x * 7.0 for x in range(1, 28)])
    bounds = [0.0] + pts + [200.0]
    assert all(b - a <= 60.0 + 1e-6 for a, b in zip(bounds, bounds[1:])) and bounds[-1] - bounds[-2] >= posting.PART_MIN_S


def test_part_caption_marks_the_first_line_and_keeps_the_tags():
    base = "Mein Titel\n\nLive: twitch.tv/x\n\n#a #b"
    assert posting.part_caption(base, 2, 3) == "Mein Titel (Teil 2/3)\n\nLive: twitch.tv/x\n\n#a #b"
    assert posting.part_caption("", 1, 2) == "(Teil 1/2)"
    assert posting.part_names("100_funny_Test.mp4", 2) == ["100_funny_Test_teil01.mp4", "100_funny_Test_teil02.mp4"]
    assert posting.clip_kind("100_funny_Test_teil01.mp4", {100: {}}) == "edit" and posting.clip_kind("100_funny_Test.mp4", {100: {}}) == "pipeline"


def test_keyframes_are_forced_and_parts_are_stream_copies(ffmpeg, tmp_path, monkeypatch):
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "m.mp4", start=0.0, duration=150.0, layout="crop", game=None,
                       keyframes=[112.0, 55.0])
    cmd = ffmpeg[-1]
    assert cmd[cmd.index("-force_key_frames") + 1] == "55.000,112.000"
    monkeypatch.setattr(clip, "probe_duration", lambda p: 150.0)
    parts = clip.split_parts(tmp_path / "m.mp4", [55.0, 112.0], tmp_path / "m")
    assert [p.name for p in parts] == ["m_teil01.mp4", "m_teil02.mp4", "m_teil03.mp4"]
    cuts = [(c[c.index("-ss") + 1], c[c.index("-t") + 1]) for c in ffmpeg[-3:]]
    assert cuts == [("0.000", "55.000"), ("55.000", "57.000"), ("112.000", "38.000")]
    assert all(c[c.index("-c") + 1] == "copy" for c in ffmpeg[-3:])


# --------------------------------------------------------------------- api ----
@pytest.fixture
def vod(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("POST_HASHTAGS", "#eins #zwei")
    monkeypatch.delenv("POST_TEMPLATE", raising=False)
    monkeypatch.delenv("POST_TWITCH_URL", raising=False)
    d = tmp_path / "data" / "321"
    (d / "clips" / "raw").mkdir(parents=True)
    name = "100_funny_Lang.mp4"
    (d / "moments.json").write_text(json.dumps([{"start": 100.0, "end": 250.0, "category": "funny", "score": 0.9,
                                                 "title": "Langes Stück", "reason": "r", "hints": "direct"}]), encoding="utf-8")
    (d / "clips" / "raw" / name).write_bytes(b"x")
    (d / "clips" / "raw" / name).with_suffix(".json").write_text('{"start": 90.0, "end": 260.0}', encoding="utf-8")
    segs = [TranscriptSegment(start=100.0 + i * 10, end=100.0 + i * 10 + 9.5, text=f"Satz {i}.") for i in range(15)]
    (d / "transcript.json").write_text(json.dumps([s.__dict__ for s in segs]), encoding="utf-8")
    return d, name


@pytest.fixture
def client(vod):
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def test_landscape_render_and_sample_route(client, vod, monkeypatch):
    d, name = vod
    seen = {}

    def render(source, out_path, **kw):
        seen.update(kw)
        out_path.write_bytes(b"rendered")

    monkeypatch.setattr(clip, "render_custom", render)
    full = {"layout": "crop", "game": {"x": 0, "y": 0, "w": 1, "h": 1}}
    r = client.post(f"/api/post/321/{name}/trim", json={"start": 100.0, "end": 250.0, "crop": full, "format": "landscape",
                                                        "layers": {"fx": {"normalize": True}}})
    assert r.status_code == 200, r.text
    assert (seen["width"], seen["height"]) == (1920, 1080) and seen["layers"]["fx"] == {"normalize": True}
    assert r.json()["window"]["format"] == "landscape" and posting.PostStore(d).get(name)["format"] == "landscape"
    # the next render without a format keeps the clip's format
    client.post(f"/api/post/321/{name}/trim", json={"start": 100.0, "end": 250.0, "crop": full})
    assert (seen["width"], seen["height"]) == (1920, 1080)
    assert client.post(f"/api/post/321/{name}/trim", json={"start": 100.0, "end": 250.0, "format": "square"}).status_code == 400

    def sample(source, pos, length, out, fx):
        seen.update(sample=(round(pos, 1), length, fx))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"m4a")

    monkeypatch.setattr(clip, "audio_sample", sample)
    r = client.post(f"/api/post/321/{name}/fxsample", json={"at": 120.0, "fx": {"denoise": 2, "bogus": 1}})
    assert r.status_code == 200 and r.content == b"m4a"
    assert seen["sample"] == (30.0, 10.0, {"denoise": 2})                 # 120 s in the video = 30 s into the raw piece
    client.post(f"/api/post/321/{name}/fxsample", json={"at": 120.0, "fx": None})
    assert seen["sample"][2] is None
    assert client.post(f"/api/post/321/{name}/reset").json()["window"]["format"] == "portrait"


def test_split_makes_numbered_clips_with_the_same_text_and_tags(client, vod, monkeypatch):
    d, name = vod
    seen = {}

    def render(source, out_path, **kw):
        seen.update(kw)
        out_path.write_bytes(b"rendered")

    def split(master, points, stem):
        out = []
        for i in range(len(points) + 1):
            p = stem.with_name(f"{stem.name}_teil{i + 1:02d}.mp4")
            p.write_bytes(b"part")
            out.append(p)
        return out

    monkeypatch.setattr(clip, "render_custom", render)
    monkeypatch.setattr(clip, "split_parts", split)
    # not rendered yet: nothing to split
    assert client.post(f"/api/post/321/{name}/split", json={"max_len": 60}).status_code == 400
    client.post(f"/api/post/321/{name}/trim", json={"start": 100.0, "end": 250.0})
    posting.PostStore(d).update(name, ai_tags=["#drei"])
    r = client.post(f"/api/post/321/{name}/split", json={"max_len": 60})
    assert r.status_code == 200, r.text
    parts = r.json()["parts"]
    assert [p["name"] for p in parts] == ["100_funny_Lang_teil01.mp4", "100_funny_Lang_teil02.mp4", "100_funny_Lang_teil03.mp4"]
    assert seen["keyframes"] == [59.5, 119.5]                             # sentence ends, not the hard 60 / 120
    assert [(p["start"], p["end"]) for p in parts] == [(0.0, 59.5), (59.5, 119.5), (119.5, 150.0)]
    caps = [posting.PostStore(d).get(p["name"])["caption"] for p in parts]
    assert caps[0].startswith("Langes Stück (Teil 1/3)") and caps[2].startswith("Langes Stück (Teil 3/3)")
    assert all("#eins #zwei #drei" in c for c in caps)                    # same tags on every part
    assert posting.PostStore(d).get(parts[1]["name"])["ai_tags"] == ["#drei"]
    # the parts are clips of their own on the page, shorten-only
    names = [c["name"] for c in client.get("/api/clips/321").json()["clips"]]
    assert set(p["name"] for p in parts) <= set(names)
    monkeypatch.setattr(clip, "probe_duration", lambda p: 59.5)
    assert client.get(f"/api/post/321/{parts[0]['name']}").json()["window"]["mode"] == "clip"
    # splitting again replaces the parts
    r = client.post(f"/api/post/321/{name}/split", json={"max_len": 90})
    assert len(r.json()["parts"]) == 2 and not (d / "clips" / "100_funny_Lang_teil03.mp4").exists()
    assert client.post(f"/api/post/321/{name}/split", json={"max_len": 200}).status_code == 400    # fits in one part
    assert client.post(f"/api/post/321/{name}/split", json={"max_len": 3}).status_code == 400


def test_panel_page_carries_the_controls(client, vod):
    page = client.get(f"/clips/321/{vod[1]}/edit").text
    for marker in ('data-fmt="landscape"', 'data-fx="denoise"', 'data-a="fxplay"', 'data-a="split"', "function outAR"):
        assert marker in page, marker
