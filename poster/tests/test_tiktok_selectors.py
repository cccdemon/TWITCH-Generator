"""TikTok screens are recognised without the app's obfuscated resource ids (no phone needed).

Measured 2026-12-08: the phone updated TikTok 47.7 -> 48.1 on its own; the gallery's duration
labels went from rid "gtc" to "h0h", the caption field from "hb2" to "hi9", and the gallery
button read "Next" instead of "Next (1)". Every TikTok post failed at "Galerie" from then on.
The node values below are the ones dumped from the phone on both versions."""
from app.flows import TikTokFlow, tt_caption_field, tt_gallery_labels, tt_next_button
from app.phone import Node


def node(**kw):
    base = dict(text="", desc="", rid="", cls="android.widget.TextView", clickable=False, checked=False,
                bounds=(0, 0, 10, 10))
    base.update(kw)
    return Node(**base)


def gallery(rid):
    return [
        node(text="9:02", rid="clock", bounds=(52, 36, 124, 80)),                 # status bar
        node(text="Recents", rid="tv_title", bounds=(142, 128, 326, 188)),
        node(text="Select", rid="plg", bounds=(891, 131, 1017, 184)),
        node(text="00:24", rid=rid, bounds=(577, 633, 718, 691)),
        node(text="00:10", rid=rid, bounds=(222, 633, 357, 691)),
        node(text="00:17", rid=rid, bounds=(226, 994, 357, 1052)),
    ]


def test_gallery_is_found_on_both_app_versions_newest_tile_first():
    for rid in ("gtc", "h0h", "whatever_comes_next"):
        labels = tt_gallery_labels(gallery(rid))
        assert [n.text for n in labels] == ["00:10", "00:24", "00:17"]        # row by row, left to right


def test_status_bar_clock_is_not_a_tile_and_other_screens_are_not_the_gallery():
    assert all(n.text != "9:02" for n in tt_gallery_labels(gallery("h0h")))
    feed = [node(text="9:02", bounds=(52, 36, 124, 80)), node(text="00:15", bounds=(900, 2000, 1000, 2050))]
    assert tt_gallery_labels(feed) == []                                      # no "Recents": not the gallery


def test_next_button_with_and_without_counter_only_when_clickable():
    old = [node(text="Recents"), node(text="Next (1)", cls="android.widget.Button", clickable=True)]
    new = [node(text="Recents"), node(text="Next", rid="yd8", cls="android.widget.Button", clickable=True)]
    assert tt_next_button(old) and tt_next_button(new)
    assert tt_next_button(gallery("h0h")) == []                               # nothing selected yet
    assert tt_next_button([node(text="Next steps"), node(text="Next", clickable=False)]) == []


def test_caption_field_is_the_text_input_whatever_its_id():
    for rid in ("hb2", "hi9"):
        page = [node(text="Add description...", rid=rid, cls="android.widget.EditText", clickable=True),
                node(text="Post", rid="tq6", cls="android.widget.Button", clickable=True)]
        assert [n.rid for n in tt_caption_field(page)] == [rid]
    assert tt_caption_field(gallery("h0h")) == []


def test_tiktoks_own_permission_requests_are_declined():
    taps, logs = [], []

    class P:
        def tap(self, n):
            taps.append(n.text)

    flow = TikTokFlow(P(), "acct", True, logs.append)
    import app.flows as flows
    flows.time.sleep, keep = (lambda s: None), flows.time.sleep
    try:
        # typographic apostrophe, as the app shows it
        assert flow.app_popups([node(text="Don’t allow", clickable=True), node(text="Open settings", clickable=True)])
        assert flow.app_popups([node(text="Don't allow", clickable=True), node(text="OK", clickable=True)])
        assert not flow.app_popups([node(text="OK", clickable=True)])
    finally:
        flows.time.sleep = keep
    assert taps == ["Don’t allow", "Don't allow"]


def test_check_caption_accepts_the_field_itself():
    flow = TikTokFlow(None, "acct", True, lambda s: None)
    page = [node(text="Mein Titel #tag ", rid="hi9", cls="android.widget.EditText")]
    flow.check_caption(page, None, "Mein Titel\n\n#tag", field=tt_caption_field(page))
