"""Auto-scroll follow + the "jump to latest" pill.

The bug these lock down: following the end used to be re-derived on EVERY insert from
`chat.yview()[1] > 0.999`. Any content-driven drift — a throttled giant line, an embedded
table/image, a resize — read as "the user scrolled away", so the rest of a reply streamed in
below the fold with nothing on screen to say it had arrived. Following is now a mode that only
a real user scroll gesture (`_sync_follow`) turns off.
"""
from conftest import chat_text


def _fake_view(ov, monkeypatch, first, last):
    """Pretend the transcript is scrolled to (first, last) — the hidden test root has no real
    geometry, so yview() would otherwise always say 'everything fits'."""
    monkeypatch.setattr(ov.chat, "yview", lambda *a: (first, last), raising=False)


def _record_see(ov, monkeypatch):
    seen = []
    real = ov.chat.see
    monkeypatch.setattr(ov.chat, "see", lambda idx: (seen.append(idx), real(idx))[0],
                        raising=False)
    return seen


def test_streaming_keeps_following_when_the_view_drifts(overlay, monkeypatch):
    # The view is NOT pinned to the bottom (as an embedded table or a throttled giant line
    # leaves it), but the user never scrolled — following must survive.
    _fake_view(overlay, monkeypatch, 0.0, 0.5)
    seen = _record_see(overlay, monkeypatch)
    overlay.add_delta("a reply that keeps streaming\n")
    overlay.add_delta("and streaming some more\n")
    assert overlay._follow is True
    assert "end" in seen                     # it followed instead of stranding the text
    assert "and streaming some more" in chat_text(overlay)


def test_scrolling_up_stops_the_follow(overlay, monkeypatch):
    _fake_view(overlay, monkeypatch, 0.0, 0.4)
    overlay._sync_follow()                   # what a wheel/scrollbar/keyboard gesture calls
    assert overlay._follow is False
    seen = _record_see(overlay, monkeypatch)
    overlay.add_delta("output that lands below the fold\n")
    assert "end" not in seen                 # the reading position is left alone
    assert overlay._unread is True           # …but it's remembered as unseen


def test_scrolling_back_to_the_end_resumes_the_follow(overlay, monkeypatch):
    _fake_view(overlay, monkeypatch, 0.0, 0.4)
    overlay._sync_follow()
    assert overlay._follow is False
    _fake_view(overlay, monkeypatch, 0.5, 1.0)
    overlay._sync_follow()
    assert overlay._follow is True
    assert overlay._unread is False


def test_jump_pill_appears_only_when_scrolled_away(overlay, monkeypatch):
    assert overlay._jump_shown is False       # following → nothing to jump to
    _fake_view(overlay, monkeypatch, 0.0, 0.4)
    overlay._sb_last = 0.4                    # what yscrollcommand would have cached
    overlay._sync_follow()
    overlay.add_delta("new output while scrolled away\n")
    assert overlay._jump_shown is True
    assert overlay._jump.winfo_manager() == "place"


def test_jump_pill_returns_you_to_the_end(overlay, monkeypatch):
    _fake_view(overlay, monkeypatch, 0.0, 0.4)
    overlay._sb_last = 0.4
    overlay._sync_follow()
    overlay.add_delta("something you missed\n")
    assert overlay._jump_shown is True
    overlay._sb_last = 1.0                    # the jump scrolls the view to the end
    overlay._jump_to_end()
    assert overlay._follow is True
    assert overlay._unread is False
    assert overlay._jump_shown is False


def test_a_new_user_turn_snaps_back_to_the_end(overlay, monkeypatch):
    _fake_view(overlay, monkeypatch, 0.0, 0.4)
    overlay._sb_last = 0.4
    overlay._sync_follow()
    assert overlay._follow is False
    overlay.add_user("next question")         # you just sent something → follow the reply
    assert overlay._follow is True
    assert overlay._unread is False


def test_turn_end_catches_up_a_throttled_giant_line(overlay, monkeypatch):
    # A newline-free giant line throttles the per-delta scroll to ~25/s, so the last deltas can
    # be skipped; _md_finalize must still land on the end (as long as you're following).
    _fake_view(overlay, monkeypatch, 0.0, 0.95)
    overlay.add_delta("x" * (overlay.MD_LIVE_REPARSE_MAX + 10))
    seen = _record_see(overlay, monkeypatch)
    overlay._md_finalize()
    assert "end" in seen



# -- macOS: the pill must not leave a trail of copies when the chat scrolls under it --

def _expose_spy(ov, monkeypatch, mac=True):
    """Fake the platform and record the repaints Tk accepted for the chat (with their size)."""
    import claude_overlay as co
    monkeypatch.setattr(co, "IS_MAC", mac)
    exposes = []
    real = ov.chat.event_generate

    def spy(seq, **kw):
        out = real(seq, **kw)                  # raises on bad arguments -> not recorded
        if seq == "<Expose>":
            exposes.append((kw["width"], kw["height"]))
        return out
    monkeypatch.setattr(ov.chat, "event_generate", spy, raising=False)
    return exposes


def _pill_up(ov, monkeypatch):
    _fake_view(ov, monkeypatch, 0.0, 0.4)
    ov._sb_last = 0.4
    ov._sync_follow()
    ov.add_delta("output below the fold\n")
    assert ov._jump_shown is True


def _whole_chat(ov):
    return (ov.chat.winfo_width(), ov.chat.winfo_height())


def test_mac_every_view_change_under_the_pill_repaints_the_chat(overlay, monkeypatch):
    exposes = _expose_spy(overlay, monkeypatch)
    _pill_up(overlay, monkeypatch)
    exposes.clear()
    overlay._sb_set(0.1, 0.5)
    overlay._sb_set(0.12, 0.52)
    assert exposes == [_whole_chat(overlay)] * 2


def test_mac_scrolling_to_the_end_repaints_once_after_the_pill_goes(overlay, monkeypatch):
    # The wheel's _sync_follow hides the pill before Tk draws that last step, so the repaint
    # has to come from the hide, not from "the pill is up".
    exposes = _expose_spy(overlay, monkeypatch)
    _pill_up(overlay, monkeypatch)
    _fake_view(overlay, monkeypatch, 0.6, 1.0)
    overlay._sync_follow()
    assert overlay._jump_shown is False
    exposes.clear()
    overlay._sb_set(0.6, 1.0)
    assert exposes == [_whole_chat(overlay)]
    overlay._sb_set(0.6, 1.0)                  # pill gone and repainted: nothing more to do
    assert len(exposes) == 1


def test_mac_clicking_the_pill_repaints_after_it_goes(overlay, monkeypatch):
    exposes = _expose_spy(overlay, monkeypatch)
    _pill_up(overlay, monkeypatch)
    overlay._jump_to_end()
    exposes.clear()
    overlay._sb_set(0.6, 1.0)
    assert exposes == [_whole_chat(overlay)]


def test_no_repaint_without_the_pill_or_off_the_mac(overlay, monkeypatch):
    exposes = _expose_spy(overlay, monkeypatch)
    overlay._sb_set(0.1, 0.5)                  # following: no pill, nothing copied
    assert exposes == []
    exposes = _expose_spy(overlay, monkeypatch, mac=False)
    _pill_up(overlay, monkeypatch)
    overlay._sb_set(0.2, 0.6)
    assert exposes == []                       # Windows/X11 never copy a sibling widget


def test_mac_refitting_embeds_under_the_pill_repaints(overlay, monkeypatch):
    # A narrower window re-fits the bubbles; rows under the pill can move with the top fixed.
    exposes = _expose_spy(overlay, monkeypatch)
    _pill_up(overlay, monkeypatch)
    exposes.clear()
    seen_at_render = []
    monkeypatch.setattr(overlay, "_zoomables",
                        [(overlay.chat, lambda: seen_at_render.append(len(exposes)))])
    overlay._do_rezoom_embeds()
    assert seen_at_render == [0]               # the bubble re-fit first, the repaint after it
    assert exposes == [_whole_chat(overlay)]
