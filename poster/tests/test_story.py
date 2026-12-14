"""Story posts (no phone needed): the flows take the story path and publish there.

Screens are the ones dumped from the phone on 2026-12-08 (TikTok 48.1, Instagram 455):
TikTok's editor carries "Your Story" next to "Next"; Instagram's create menu has
"Create new story", the picker is titled "Add to story" and starts with a camera cell,
the editor's target is the button `your_story_share_shortcut_button`."""
import pytest

from app import flows
from app.flows import InstagramFlow, TikTokFlow
from app.phone import Node, PhoneError


def node(**kw):
    base = dict(text="", desc="", rid="", cls="android.widget.TextView", clickable=True, checked=False,
                bounds=(0, 0, 10, 10))
    base.update(kw)
    return Node(**base)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def time(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Phone:
    """Plays back screens in order; the last one repeats. Records what was tapped."""

    def __init__(self, clock, screens, seconds=26.0):
        self.clock, self.screens, self.ms = clock, list(screens), int(seconds * 1000)
        self.taps, self.stopped = [], False

    def nodes(self, attempts=4):
        self.clock.sleep(1)
        return self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]

    def tap(self, x, y=None):
        self.taps.append(x.label() if isinstance(x, Node) else (x, y))

    def wake(self): pass
    def launch(self, pkg): pass
    def key(self, code): pass
    def home(self): pass
    def push_clip(self, path, name): return self.ms
    def top_activity(self): return "app/.Editor"
    def screenshot(self): return b""

    def stop(self, pkg):
        self.stopped = True


@pytest.fixture
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(flows, "time", c)
    return c


# ------------------------------------------------------------------- TikTok ----
TT_HOME = [node(desc="Create"), node(desc="Profile")]
TT_PROFILE = [node(text="@acct"), node(desc="Create")]
TT_CAMERA = [node(rid="upload_hot_area")]
TT_GALLERY = [node(text="Recents", rid="tv_title", bounds=(142, 128, 326, 188)),
              node(text="00:26", rid="h0h", clickable=False, bounds=(222, 633, 357, 691))]
TT_SELECTED = TT_GALLERY + [node(text="Next", cls="android.widget.Button")]
TT_EDITOR = [node(text="Your Story", rid="tv_quick_publish"), node(text="Next", rid="q5c")]
TT_FEED = [node(desc="Create"), node(desc="Profile")]
TT_STEPS = [TT_HOME, TT_PROFILE, TT_PROFILE, TT_CAMERA, TT_GALLERY, TT_SELECTED, TT_EDITOR]


def test_tiktok_story_taps_the_story_button_and_never_reaches_the_post_page(clock):
    ph = Phone(clock, TT_STEPS + [TT_EDITOR, TT_FEED])
    msg = TikTokFlow(ph, "acct", False, lambda s: None).run("c.mp4", "c.mp4", "", {"story": True})
    assert msg == "Story gepostet"
    assert "Your Story" in ph.taps and ph.taps.count("Next") == 1        # only the gallery's Next
    assert ph.taps.index("Your Story") > ph.taps.index("Next") and ph.stopped


def test_tiktok_story_dry_run_stops_before_the_story_button(clock):
    ph = Phone(clock, TT_STEPS)
    msg = TikTokFlow(ph, "acct", True, lambda s: None).run("c.mp4", "c.mp4", "", {"story": True})
    assert msg.startswith("Probelauf ok") and "Your Story" not in ph.taps and ph.stopped


def test_tiktok_post_still_goes_on_to_the_post_page(clock):
    post = [node(text="Add description...", rid="hi9", cls="android.widget.EditText"),
            node(text="Everyone can view this post"), node(text="Post", cls="android.widget.Button")]
    ph = Phone(clock, TT_STEPS + [post])
    ph.type_text = lambda s: None
    ph.close_keyboard = lambda: None
    flow = TikTokFlow(ph, "acct", True, lambda s: None)
    flow.check_caption = lambda *a, **k: None                              # the fake field does not take text
    assert flow.run("c.mp4", "c.mp4", "Text", {}).startswith("Probelauf ok – bis vor „Post“")
    assert ph.taps.count("Next") == 2 and "Your Story" not in ph.taps


# ---------------------------------------------------------------- Instagram ----
IG_HOME = [node(rid="profile_tab", desc="Profile")]
IG_PROFILE = [node(rid="action_bar_title", text="acct"), node(desc="Create New")]
IG_MENU = [node(desc="Create new reel"), node(desc="Create new post"), node(desc="Create new story")]
IG_PICKER = [
    node(text="Add to story", rid="gallery_title_text", clickable=False, bounds=(401, 149, 678, 209)),
    node(desc="Open camera", bounds=(5, 664, 358, 1291)),
    node(desc="Unselected Video thumbnail created on December 8, 2026", rid="gallery_grid_item_thumbnail", bounds=(722, 664, 1075, 1291)),
    node(text="0:14", rid="gallery_grid_item_label", clickable=False, bounds=(978, 1223, 1054, 1273)),
    node(desc="Unselected Video thumbnail created on December 8, 2026", rid="gallery_grid_item_thumbnail", bounds=(364, 664, 716, 1289)),
    node(text="0:26", rid="gallery_grid_item_label", clickable=False, bounds=(619, 1223, 695, 1273)),
]
IG_EDITOR = [node(desc="Your stories", rid="your_story_share_shortcut_button"),
             node(desc="Close Friends", rid="close_friends_story_share_shortcut_button"),
             node(text="Add a caption…", rid="add_caption_textview")]
IG_STEPS = [IG_HOME, IG_PROFILE, IG_PROFILE, IG_MENU, IG_PICKER, IG_EDITOR]


def test_story_picker_takes_the_first_video_not_the_camera_cell():
    tile, label = InstagramFlow.story_tile(IG_PICKER)
    assert tile.bounds[0] == 364 and label.text == "0:26"
    assert InstagramFlow.story_tile(IG_MENU) is None                       # not the picker
    assert InstagramFlow.story_tile(IG_PICKER[:2]) is None                 # picker without a video


def test_instagram_story_goes_through_the_story_entry_to_your_stories(clock):
    ph = Phone(clock, IG_STEPS + [IG_EDITOR, IG_HOME])
    msg = InstagramFlow(ph, "acct", False, lambda s: None).run("c.mp4", "c.mp4", "", {"story": True})
    assert msg == "Story gepostet"
    assert ph.taps[-1] == "Your stories" and "Create new story" in ph.taps
    assert "Create new reel" not in ph.taps and "Close Friends" not in ph.taps and ph.stopped


def test_instagram_story_dry_run_and_wrong_clip(clock):
    ph = Phone(clock, IG_STEPS)
    msg = InstagramFlow(ph, "acct", True, lambda s: None).run("c.mp4", "c.mp4", "", {"story": True})
    assert msg.startswith("Probelauf ok") and "Your stories" not in ph.taps
    # the newest gallery video is not the clip that was pushed: stop instead of posting something else
    ph = Phone(clock, IG_STEPS, seconds=40.0)
    with pytest.raises(PhoneError, match="erstes Galerie-Video"):
        InstagramFlow(ph, "acct", False, lambda s: None).run("c.mp4", "c.mp4", "", {"story": True})
    assert "Your stories" not in ph.taps and ph.stopped


def test_instagram_taps_the_profile_tab_again_when_the_first_tap_was_swallowed(clock):
    # the home feed stays up for a while although the tab was tapped
    ph = Phone(clock, [IG_HOME] * 5 + IG_STEPS[1:])
    msg = InstagramFlow(ph, "acct", True, lambda s: None).run("c.mp4", "c.mp4", "", {"story": True})
    assert msg.startswith("Probelauf ok") and ph.taps.count("Profile") >= 2
