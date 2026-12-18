"""Autocut: pauses, fillers, repeated words (src/autocut.py), the cut render and its API."""
import json

import pytest
from fastapi.testclient import TestClient

from src import autocut, clip, posting
from src.models import TranscriptSegment


def seg(words):
    """words: (start, end, text) → one segment with word timestamps."""
    return TranscriptSegment(start=words[0][0], end=words[-1][1], text=" ".join(w[2] for w in words),
                             words=[list(w) for w in words])


def kinds(res, on=None):
    return [(c["kind"], c["text"]) for c in res["cuts"] if on is None or c["on"] is on]


# ------------------------------------------------------------------ pauses ----
def test_measured_silence_is_shortened_to_the_kept_pause():
    s = [seg([(0.2, 0.6, "Hallo"), (0.7, 1.0, "zusammen."), (3.0, 3.4, "Heute"), (3.5, 4.0, "bauen.")])]
    res = autocut.analyze(s, 0.0, 4.0, silences=[(1.05, 2.95)])
    assert len(res["cuts"]) == 1
    c = res["cuts"][0]
    assert c["kind"] == "pause" and (c["start"], c["end"]) == (1.175, 2.825)       # 0.125 s stays on each side
    assert res["summary"] == {"before": 4.0, "after": 2.35, "saved": 1.65, "count": 1, "offered": 0,
                              "by_kind": {"pause": 1, "filler": 0, "repeat": 0}}


def test_short_silences_stay_and_the_threshold_is_an_option():
    s = [seg([(0.0, 0.5, "Eins"), (1.0, 1.5, "zwei"), (2.3, 2.8, "drei")])]
    assert autocut.analyze(s, 0.0, 2.8, silences=[(0.5, 1.0), (1.5, 2.3)])["cuts"][0]["text"] == "0.8 s Stille"
    assert autocut.analyze(s, 0.0, 2.8, silences=[(0.5, 1.0), (1.5, 2.3)], opts={"max_pause": 1.0})["cuts"] == []
    assert len(autocut.analyze(s, 0.0, 2.8, silences=[(0.5, 1.0), (1.5, 2.3)], opts={"max_pause": 0.4})["cuts"]) == 2


def test_dead_air_at_the_start_and_end_goes_completely_on_the_outside():
    s = [seg([(2.0, 2.5, "Los"), (2.6, 3.0, "gehts.")])]
    res = autocut.analyze(s, 0.0, 6.0, silences=[(0.0, 1.9), (3.1, 6.0)])
    assert [(c["start"], c["end"]) for c in res["cuts"]] == [(0.0, 1.775), (3.225, 6.0)]


def test_without_a_measurement_word_gaps_are_cut_with_a_wider_margin():
    s = [seg([(0.0, 0.5, "Eins"), (2.5, 3.0, "zwei")])]
    res = autocut.analyze(s, 0.0, 3.0, silences=None)
    c = res["cuts"][0]
    assert (c["start"], c["end"], c["text"]) == (0.625, 2.375, "2.0 s ohne Sprache") and not res["silence_measured"]
    # sound under the gap (game, laughter, music): measured, not silent → offered, not applied
    loud = autocut.analyze(s, 0.0, 3.0, silences=[])
    assert [(c["on"], c["text"]) for c in loud["cuts"]] == [(False, "2.0 s ohne Sprache, aber mit Ton")]
    assert loud["summary"]["saved"] == 0 and loud["summary"]["offered"] == 1
    # a measured silence over the same gap is not counted twice
    assert len(autocut.analyze(s, 0.0, 3.0, silences=[(0.55, 2.45)])["cuts"]) == 1


# ------------------------------------------------------- fillers and repeats ----
def test_fillers_are_cut_with_the_gap_after_them():
    s = [seg([(0.0, 0.4, "Also"), (0.5, 0.9, "ähm,"), (1.2, 1.6, "das"), (1.7, 2.0, "geht.")])]
    res = autocut.analyze(s, 0.0, 2.0, silences=[])
    assert kinds(res) == [("filler", "ähm")]
    assert (res["cuts"][0]["start"], res["cuts"][0]["end"]) == (0.45, 1.2)


def test_er_is_a_pronoun_unless_the_transcript_sets_it_apart():
    s = [seg([(0.0, 0.3, "Er"), (0.4, 0.8, "kommt"), (0.9, 1.2, "er,"), (1.3, 1.8, "morgen.")])]
    assert kinds(autocut.analyze(s, 0.0, 1.8, silences=[])) == [("filler", "er")]


def test_repeated_word_and_phrase_lose_their_first_take():
    s = [seg([(0.0, 0.3, "Ich"), (0.4, 0.7, "ich"), (0.8, 1.2, "wollte"), (1.3, 1.6, "das"), (1.7, 2.0, "ist"),
              (2.1, 2.4, "das"), (2.5, 2.8, "ist"), (2.9, 3.4, "gut.")])]
    res = autocut.analyze(s, 0.0, 3.4, silences=[])
    assert kinds(res) == [("repeat", "Ich"), ("repeat", "das ist")]
    assert [(c["start"], c["end"]) for c in res["cuts"]] == [(0.0, 0.4), (1.3, 2.1)]   # up to the second take


def test_triple_take_keeps_only_the_last():
    s = [seg([(0.0, 0.3, "und"), (0.4, 0.7, "und"), (0.8, 1.1, "und"), (1.2, 1.6, "dann")])]
    res = autocut.analyze(s, 0.0, 1.6, silences=[])
    assert [(c["start"], c["end"]) for c in res["cuts"]] == [(0.0, 0.8)] and res["summary"]["count"] == 1


def test_emphasis_and_numbers_are_offered_but_not_applied():
    s = [seg([(0.0, 0.3, "Das"), (0.4, 0.7, "ist"), (0.8, 1.1, "sehr,"), (1.2, 1.5, "sehr"), (1.6, 2.0, "gut."),
              (2.1, 2.4, "Ja"), (2.5, 2.8, "ja.")])]
    res = autocut.analyze(s, 0.0, 2.8, silences=[])
    assert kinds(res, on=False) == [("repeat", "sehr,"), ("repeat", "Ja")] and kinds(res, on=True) == []
    assert res["summary"]["count"] == 0 and res["summary"]["offered"] == 2 and res["summary"]["saved"] == 0


def test_kinds_can_be_switched_off_and_untimed_transcripts_only_give_pauses():
    s = [seg([(0.0, 0.3, "Ich"), (0.4, 0.7, "ich"), (0.8, 1.0, "ähm,"), (3.0, 3.4, "ja.")])]
    assert kinds(autocut.analyze(s, 0.0, 3.4, silences=None, opts={"repeats": False, "fillers": False})) == \
        [("pause", "2.0 s ohne Sprache")]
    plain = [TranscriptSegment(start=0.0, end=1.0, text="Ich ich ähm"), TranscriptSegment(start=3.0, end=3.4, text="ja")]
    res = autocut.analyze(plain, 0.0, 3.4, silences=None)
    assert [c["kind"] for c in res["cuts"]] == ["pause"] and res["words"] is False


def test_overlapping_finds_become_one_cut():
    # the filler sits inside a long silence
    s = [seg([(0.0, 0.4, "Gut"), (1.5, 1.8, "ähm,"), (3.5, 4.0, "weiter.")])]
    res = autocut.analyze(s, 0.0, 4.0, silences=[(0.45, 1.45), (1.85, 3.45)])
    spans = [(c["start"], c["end"]) for c in res["cuts"]]
    assert all(a < b for a, b in spans) and all(spans[i][1] <= spans[i + 1][0] for i in range(len(spans) - 1))
    assert res["summary"]["after"] < 1.6


# ----------------------------------------------------------- ranges, render ----
def test_keep_ranges_and_validation():
    assert autocut.keep_ranges(10.0, 20.0, [[12.0, 13.0], {"start": 15.0, "end": 16.5}]) == \
        [(10.0, 12.0), (13.0, 15.0), (16.5, 20.0)]
    assert autocut.keep_ranges(10.0, 20.0, [[10.0, 11.0], [19.0, 25.0]]) == [(11.0, 19.0)]
    assert autocut.keep_ranges(0.0, 5.0, []) == [(0.0, 5.0)]
    assert autocut.validate([[3, 4], [1, 2.5], [2, 3.2], [9, 30]], 0.0, 10.0) == [[1.0, 4.0], [9.0, 10.0]]
    assert autocut.validate(None, 0, 1) == []
    for bad in ("x", [[1]], [{"start": 1}], [["a", "b"]]):
        with pytest.raises(ValueError):
            autocut.validate(bad, 0.0, 10.0)


def test_cut_graph_joins_the_kept_pieces_with_and_without_audio():
    g, v, a = clip._cut_graph("[stacked]", [(0.0, 2.0), (3.0, 5.5)], audio=True)
    assert v == "[vcut]" and a == "[acut]"
    assert "[stacked]split=2[cv0][cv1]" in g and "[cv1]trim=start=3.000:end=5.500,setpts=PTS-STARTPTS[ck1]" in g
    assert "[ck0][ck1]concat=n=2:v=1:a=0[vcut]" in g and "[cb0][cb1]concat=n=2:v=0:a=1[acut]" in g
    assert "atrim=start=3.000:end=5.500,asetpts=PTS-STARTPTS,afade=t=in" in g
    g, v, a = clip._cut_graph("[vfull]", [(0.0, 2.0)], audio=False)
    assert a is None and "[0:a]" not in g


@pytest.fixture
def ffmpeg(monkeypatch):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        open(cmd[-1], "wb").close()

    monkeypatch.setattr(clip.subprocess, "run", run)
    monkeypatch.setattr(clip, "has_audio", lambda p: True)
    return calls


def test_render_without_cuts_is_unchanged_and_with_cuts_maps_the_joined_streams(ffmpeg, tmp_path):
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "a.mp4", start=100.0, duration=10.0, layout="crop")
    plain = ffmpeg[-1]
    assert "-vf" in plain and "-filter_complex" not in plain
    clip.render_custom(tmp_path / "s.mp4", tmp_path / "b.mp4", start=100.0, duration=10.0, layout="crop",
                       keep=[(100.0, 110.0)])                     # one piece over everything = no cut
    assert ffmpeg[-1][:-1] == plain[:-1]

    clip.render_custom(tmp_path / "s.mp4", tmp_path / "c.mp4", start=100.0, duration=10.0, layout="crop",
                       keep=[(100.0, 103.0), (104.5, 110.0)])
    cmd = ffmpeg[-1]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "-vf" not in cmd and graph.startswith("[0:v]crop=") and "[vfull]split=2" in graph
    assert "trim=start=0.000:end=3.000" in graph and "trim=start=4.500:end=10.000" in graph   # relative to the window
    assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"] == ["[vcut]", "[acut]"]

    clip.render_custom(tmp_path / "s.mp4", tmp_path / "d.mp4", start=100.0, duration=10.0, layout="split",
                       facecam={"x": 0, "y": 0, "w": .3, "h": .3}, keep=[(100.0, 103.0), (104.5, 110.0)])
    cmd = ffmpeg[-1]
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert cmd.count("-filter_complex") == 1 and "vstack=inputs=2[stacked];[stacked]split=2" in graph
    assert [cmd[i + 1] for i, x in enumerate(cmd) if x == "-map"] == ["[vcut]", "[acut]"]


def test_silence_measurement_parses_ffmpeg_and_closes_an_open_silence(monkeypatch):
    err = ("[silencedetect @ 0x1] silence_start: 1.5\n[silencedetect @ 0x1] silence_end: 2.75 | silence_duration: 1.25\n"
           "[silencedetect @ 0x1] silence_start: 8.2\n")
    monkeypatch.setattr(clip.subprocess, "run", lambda cmd, **kw: type("R", (), {"stderr": err})())
    assert clip.measure_silence("x.mp4", 100.0, 110.0, seek=20.0) == [(101.5, 102.75), (108.2, 110.0)]


# ------------------------------------------------------------------- api ----
@pytest.fixture
def vod(tmp_path, monkeypatch):
    monkeypatch.setenv("TG_DATA_DIR", str(tmp_path / "data"))
    d = tmp_path / "data" / "777"
    (d / "clips" / "raw").mkdir(parents=True)
    name = "100_funny_Test.mp4"
    (d / "moments.json").write_text(json.dumps([{"start": 100.0, "end": 110.0, "category": "funny", "score": 0.9,
                                                 "title": "Test", "reason": "r", "hints": "direct"}]), encoding="utf-8")
    (d / "clips" / "raw" / name).write_bytes(b"x")
    (d / "clips" / "raw" / name).with_suffix(".json").write_text('{"start": 95.0, "end": 115.0}', encoding="utf-8")
    words = [(100.2, 100.6, "Ich"), (100.7, 101.0, "ich"), (101.1, 101.6, "sage"), (104.0, 104.5, "hallo.")]
    (d / "transcript.json").write_text(json.dumps([seg(words).__dict__]), encoding="utf-8")
    monkeypatch.setattr(clip, "measure_silence", lambda *a, **k: [(101.7, 103.9)])
    return d, name


@pytest.fixture
def client(vod):
    from src import web
    c = TestClient(web.app)
    assert c.post("/login", data={"username": "t", "password": "t"}, follow_redirects=False).status_code == 303
    return c


def test_api_reports_the_finds_and_the_before_after_lengths(client, vod):
    d, name = vod
    r = client.post(f"/api/post/777/{name}/autocut", json={})
    assert r.status_code == 200, r.text
    j = r.json()
    # the repeat, the measured silence, and the wordless but audible tail (offered only)
    assert [(c["kind"], c["on"]) for c in j["cuts"]] == [("repeat", True), ("pause", True), ("pause", False)]
    assert j["summary"]["before"] == 10.0 and j["summary"]["after"] == pytest.approx(10 - 0.5 - 1.95, abs=0.01)
    assert j["words"] and j["silence_measured"]
    assert client.post(f"/api/post/777/{name}/autocut", json={"pauses": False}).json()["summary"]["by_kind"]["pause"] == 0


def test_render_with_cuts_stores_them_and_reset_clears_them(client, vod, monkeypatch):
    d, name = vod
    seen = {}

    def render(source, out_path, **kw):
        seen.update(kw)
        out_path.write_bytes(b"rendered")

    monkeypatch.setattr(clip, "render_custom", render)
    r = client.post(f"/api/post/777/{name}/trim", json={"start": 100.0, "end": 110.0, "cuts": [[101.7, 103.9], [100.2, 100.7]]})
    assert r.status_code == 200, r.text
    assert seen["keep"] == [(100.0, 100.2), (100.7, 101.7), (103.9, 110.0)]
    assert r.json()["window"]["cuts"] == [[100.2, 100.7], [101.7, 103.9]]
    assert posting.PostStore(d).get(name)["cuts"] == [[100.2, 100.7], [101.7, 103.9]]
    assert client.get(f"/api/post/777/{name}").json()["window"]["cuts"] == [[100.2, 100.7], [101.7, 103.9]]

    assert client.post(f"/api/post/777/{name}/trim", json={"start": 100.0, "end": 110.0, "cuts": "nope"}).status_code == 400
    r = client.post(f"/api/post/777/{name}/trim", json={"start": 100.0, "end": 110.0, "cuts": [[100.0, 109.5]]})
    assert r.status_code == 400 and "weniger als" in r.json()["detail"]

    assert client.post(f"/api/post/777/{name}/reset").json()["window"]["cuts"] == []
    assert posting.PostStore(d).get(name)["cuts"] is None


def test_panel_page_carries_the_autocut_controls(client, vod):
    page = client.get(f"/clips/777/{vod[1]}/edit").text
    assert 'data-a="acrun"' in page and "acbefore" in page and "function acActive" in page
