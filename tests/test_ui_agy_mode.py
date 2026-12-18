"""AGY mode: the titlebar's third agent (Google's Antigravity CLI over ACP, see agyworker.py).

What has to hold: AGY's palette maps onto Claude's and Codex's role for role, so a live
switch between any two leaves no foreign colour on screen; the switch builds the AGY worker
with the same Read-only lock and remembers it; AGY's own events (models, Thinking Levels,
allowance, login, its permission mode, past sessions) reach the right parts of the UI and
only while AGY is the live agent; approval cards speak for AGY and only offer "for this
session" when agy offered it; state that is per-agent (effort, last session, compaction
timings) gets AGY's own key; and the setup / CLI-update paths name agy, not Codex."""
import itertools

import pytest

import claude_overlay as co
from conftest import FakeWorker, chat_text
from test_ui_provider_switch import _colours_in_use, _only_in


AGY_MODELS = [{"id": "gemini-4-hydrogen", "label": "Gemini 4 Hydrogen",
               "efforts": ["low", "medium", "high", "xhigh"], "default_effort": "high",
               "is_default": True}]


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_agy_palette_shares_the_collision_pattern(theme):
    """_recolor maps by VALUE across whichever two agents the switch goes between."""
    pals = {"claude": co.THEMES[theme], "codex": co.CODEX_THEMES[theme],
            "agy": co.AGY_THEMES[theme]}
    assert set(pals["claude"]) <= set(pals["agy"]), "every Claude role needs an AGY counterpart"
    roles = sorted(pals["claude"])
    for a, b in itertools.combinations(roles, 2):
        eq = {k: p[a].lower() == p[b].lower() for k, p in pals.items()}
        assert len(set(eq.values())) == 1, f"{theme}: {a}/{b} collide in {eq}"


@pytest.mark.parametrize("path", [("claude", "agy", "claude"), ("claude", "codex", "agy", "codex"),
                                  ("claude", "agy", "codex", "claude")])
def test_switching_between_any_two_agents_recolours_everything(overlay, path):
    overlay.add_user("on screen before the switch")
    overlay.add_tool("Bash", {"command": "dir"})
    for prev, nxt in zip(path, path[1:]):
        overlay.switch_provider(nxt, force=True)
        assert overlay.provider == nxt
        assert dict(co.T) == overlay._palette_for(nxt)
        leftover = _colours_in_use(overlay) & _only_in(overlay._palette_for(prev),
                                                       overlay._palette_for(nxt))
        assert not leftover, f"{prev} colours still on screen after → {nxt}: {leftover}"
        overlay.add_user(f"after → {nxt}")


def test_the_switch_has_three_segments_and_agy_is_clickable(overlay):
    overlay._paint_provider_switch()
    keys = [k for k, _x0, _x1 in overlay._switch_spans]
    assert keys == ["claude", "codex", "agy"]
    x0, x1 = next((a, b) for k, a, b in overlay._switch_spans if k == "agy")

    class E:
        x = (x0 + x1) / 2
    overlay._provider_switch_click(E)
    assert overlay.provider == "agy"


def test_switch_to_agy_builds_its_worker_names_and_remembers(overlay):
    old = overlay.worker
    overlay.read_only = True
    assert overlay.switch_provider("agy")
    assert ("shutdown", ()) in old.calls
    assert isinstance(overlay.worker, FakeWorker) and ("start", ()) in overlay.worker.calls
    assert overlay.worker.permission_mode == "plan"
    assert overlay.worker.effort == co._startup_effort("agy")
    assert overlay.title_lbl.cget("text") == "AGY"
    assert overlay.entry.get("1.0", "end-1c") == co.AGY_PLACEHOLDER
    assert co._load_state().get("provider") == "agy"
    assert "▲ AGY" in chat_text(overlay)
    assert "AGY here" in chat_text(overlay)


def test_make_worker_picks_the_agy_class(overlay, monkeypatch):
    built = []

    class Probe(FakeWorker):
        def __init__(self, *a, **k):
            built.append(True)
            super().__init__(*a, **k)
    monkeypatch.setattr(co, "AgyWorker", Probe)
    overlay.switch_provider("agy")
    assert built and isinstance(overlay.worker, Probe)


def test_startup_provider_accepts_agy_and_falls_back_in_switch_order(monkeypatch):
    monkeypatch.setattr(co, "_load_state", lambda: {"provider": "agy"})
    assert co._startup_provider() == "agy"
    assert co._resolve_startup_provider("agy", {"claude": True, "codex": True, "agy": True}) \
        == ("agy", None)
    prov, note = co._resolve_startup_provider("agy", {"claude": False, "codex": True, "agy": False})
    assert prov == "codex" and "Antigravity CLI (`agy`)" in note
    assert co._resolve_startup_provider("agy", {"claude": False, "codex": False, "agy": False}) \
        == ("agy", None)


def test_agy_effort_is_remembered_under_its_own_key(monkeypatch):
    monkeypatch.setattr(co, "_load_state", lambda: {"agy_effort": "xhigh", "effort": "max",
                                                    "codex_effort": "ultra"})
    assert co._startup_effort("agy") == "xhigh"
    monkeypatch.setattr(co, "_load_state", lambda: {"agy_effort": "ultra"})   # not an agy level
    assert co._startup_effort("agy") == co.AGY_EFFORT


def test_agy_models_drive_the_model_label_and_the_effort_menu(overlay):
    overlay.switch_provider("agy")
    overlay.worker.ui.put(("agy_models", AGY_MODELS))
    overlay.worker.ui.put(("model", "gemini-4-hydrogen"))
    overlay._poll()
    assert overlay._model_label() == "Gemini 4 Hydrogen"
    assert overlay._menu_models() == [("Gemini 4 Hydrogen", "gemini-4-hydrogen")]
    levels = overlay._effort_levels()
    assert [v for _l, v in levels] == ["low", "medium", "high", "xhigh", ""]
    assert dict((v, l) for l, v in levels)["xhigh"] == "Extra"


def test_agy_effort_menu_falls_back_before_models_arrive(overlay):
    overlay.switch_provider("agy")
    assert overlay._effort_levels() == co.AGY_EFFORT_LEVELS


def test_agy_effort_change_is_saved_under_agy_effort(overlay):
    overlay.switch_provider("agy")
    overlay.effort = "low"
    overlay.worker.ui.put(("effort", "high"))
    overlay._poll()
    assert overlay.effort == "high"
    assert co._load_state().get("agy_effort") == "high"


def test_agy_events_are_ignored_while_another_agent_is_live(overlay):
    assert overlay.provider == "claude"
    overlay.ui_q.put(("agy_quota", {"windows": {"seven_day": {"utilization": 0.5,
                                                              "resets_at": None}}}))
    overlay.ui_q.put(("agy_auth", {"ok": False}))
    overlay._poll()
    assert overlay._quota_polled is None
    assert "isn't signed in" not in chat_text(overlay)


def test_agy_allowance_reaches_the_ring_and_names_itself(overlay):
    overlay.switch_provider("agy")
    overlay.worker.ui.put(("agy_quota", {"windows": {"seven_day": {"utilization": 0.25,
                                                                   "resets_at": None}},
                                         "status": None}))
    overlay._poll()
    assert overlay._quota_polled["windows"]["seven_day"]["utilization"] == 0.25
    assert "Antigravity allowance" in chat_text(overlay)


def test_agy_sign_out_and_back_in_is_announced_and_holds_sends(overlay, monkeypatch):
    monkeypatch.setattr(co.Overlay, "_can_setup_agy", lambda self: False)
    overlay.switch_provider("agy")
    overlay.worker.ui.put(("agy_auth", {"ok": False}))
    overlay._poll()
    assert "AGY isn't signed in" in chat_text(overlay) and "agy login" in chat_text(overlay)
    overlay.entry.delete("1.0", "end")
    overlay.entry.insert("1.0", "hello")
    overlay._ph_active = False
    assert overlay._auth_blocks_send() is True
    assert "AGY is signed out — nothing was sent" in chat_text(overlay)
    overlay.worker.ui.put(("agy_auth", {"ok": True}))
    overlay._poll()
    assert "AGY login restored" in chat_text(overlay)
    assert overlay._auth_blocks_send() is False


def test_agy_permission_notes_match_the_mode(overlay):
    overlay.switch_provider("agy")
    overlay.read_only = False
    overlay.worker.ui.put(("permission_mode", "plan"))
    overlay._poll()
    assert "Read-only: AGY asks you before every file change and every command" \
        in chat_text(overlay)
    overlay.worker.ui.put(("permission_mode", "bypassPermissions"))
    overlay._poll()
    assert "AGY edits files and runs commands without asking" in chat_text(overlay)
    assert overlay._agy_mode_note("auto").startswith("⚡ Full access (auto): AGY")
    assert "before commands" in overlay._agy_mode_note("acceptEdits")


def test_agy_approval_card_speaks_for_agy_and_hides_session_unless_offered(overlay):
    overlay.switch_provider("agy")
    overlay.worker.ui.put(("approval", {"rid": "1", "kind": "command",
                                        "command": "echo hi", "cwd": "C:\\x", "reason": "",
                                        "files": [], "grant_root": None, "permissions": ""}))
    overlay._poll()
    card = overlay._approval_cards["1"]["card"]
    texts = [w.cget("text") for w in card.winfo_children() if w.winfo_class() == "Label"]
    assert "AGY wants to run a command" in texts
    row = overlay._approval_cards["1"]["row"]
    buttons = [w.cget("text") for w in row.winfo_children()]
    assert buttons == ["Allow", "Deny"]
    overlay._answer_approval("1", "decline")
    assert ("respond_approval", ("1", "decline")) in overlay.worker.calls
    overlay.worker.ui.put(("approval", {"rid": "2", "kind": "files", "command": "",
                                        "files": ["a.txt"], "can_session": True}))
    overlay._poll()
    buttons = [w.cget("text") for w in overlay._approval_cards["2"]["row"].winfo_children()]
    assert buttons == ["Allow", "Allow for this session", "Deny"]
    overlay.worker.ui.put(("approval_resolved", "2"))
    overlay._poll()
    assert "2" not in overlay._approval_cards


def test_agy_sessions_list_through_the_worker_without_a_delete(overlay):
    overlay.switch_provider("agy")
    overlay.show_sessions()
    assert ("list_sessions", ()) in overlay.worker.calls
    assert "past AGY conversations" in chat_text(overlay)
    overlay.worker.ui.put(("agy_sessions", [{"id": "s1", "title": "Saying Hi", "subtitle": "",
                                             "mtime": 1.0}]))
    overlay._poll()
    cards = [w for w in overlay.chat.winfo_children()
             if w.winfo_class() == "Canvas" and hasattr(w, "_arm")]
    assert cards, "a session card"
    assert not cards[-1].find_withtag("del"), "AGY sessions can't be deleted: no ✕"
    cards[-1]._on_click()
    assert ("resume", ("s1",)) in overlay.worker.calls


def test_codex_sessions_still_offer_a_delete(overlay):
    overlay.switch_provider("codex")
    overlay.show_sessions()
    overlay.worker.ui.put(("codex_sessions", [{"id": "t1", "title": "x", "mtime": 1.0}]))
    overlay._poll()
    cards = [w for w in overlay.chat.winfo_children()
             if w.winfo_class() == "Canvas" and hasattr(w, "_arm")]
    assert cards[-1].find_withtag("del")


def test_per_agent_keys_for_session_and_compaction(overlay):
    overlay.switch_provider("agy")
    assert overlay._session_key() == "agy_last_session"
    co._compact_history_add(1000, 5.0, "agy_compact_runs")
    assert (1000, 5.0) in overlay._own_compact_history()
    overlay.switch_provider("claude")
    assert overlay._session_key() == "last_session"


def test_missing_agy_offers_the_setup_button(overlay, monkeypatch):
    monkeypatch.setattr(co.Overlay, "_cli_available",
                        lambda self, p: p != "agy")
    monkeypatch.setattr(co.Overlay, "_can_setup_agy", lambda self: True)
    overlay._lock_told = 0.0
    assert overlay.switch_provider("agy") is False
    assert overlay.provider == "claude"
    text = chat_text(overlay)
    assert "Can't switch to AGY yet" in text and "agy login" in text


def test_missing_agy_without_the_script_explains_by_hand(overlay, monkeypatch):
    monkeypatch.setattr(co.Overlay, "_cli_available", lambda self, p: p != "agy")
    monkeypatch.setattr(co.Overlay, "_can_setup_agy", lambda self: False)
    overlay._lock_told = 0.0
    assert overlay.switch_provider("agy") is False
    text = chat_text(overlay)
    how = "curl -fsSL https://antigravity.google" if co.IS_MAC else "irm https://antigravity.google"
    assert "Antigravity CLI (`agy`)" in text and how in text      # each system's own installer


def test_agy_setup_button_runs_the_script_and_reports(overlay, monkeypatch):
    calls = []
    monkeypatch.setattr(co, "run_agy_setup", lambda: calls.append(1) or 0, raising=False)
    btn = overlay._agy_setup_btn()
    btn._click(None)
    for t in list(__import__("threading").enumerate()):
        if t.name == "agy-setup":
            t.join(5)
    overlay._poll()
    assert calls == [1]
    assert "AGY is set up" in chat_text(overlay)


@pytest.mark.parametrize("rc,needle", [("2", "not signed in yet"), ("3", "didn't install"),
                                       ("", "Couldn't start")])
def test_agy_setup_failures_say_what_to_do(overlay, rc, needle):
    overlay._show_agy_setup_result((False, rc))
    assert needle in chat_text(overlay)


def test_a_failed_agy_setup_from_the_update_is_reported_once(overlay, monkeypatch):
    f = co.STATE_FILE.parent / "agy-setup-result"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("--from-update 3 install-failed", "ascii")
    overlay._cli_ok = {"claude": True, "codex": True, "agy": False}
    monkeypatch.setattr(co.Overlay, "_can_setup_agy", lambda self: False)
    assert overlay._maybe_report_agy_setup() is True
    assert "The update tried to set up AGY mode" in chat_text(overlay)
    assert not f.exists()
    assert overlay._maybe_report_agy_setup() is False


def test_agy_introduction_once(overlay, monkeypatch):
    st = {}
    monkeypatch.setattr(co, "_load_state", lambda: dict(st))
    monkeypatch.setattr(co, "_save_state", lambda **kw: st.update(kw))
    overlay._cli_ok = {"claude": True, "codex": True, "agy": False}
    monkeypatch.setattr(co.Overlay, "_can_setup_agy", lambda self: False)
    overlay._maybe_announce_agy()
    assert "New: AGY mode" in chat_text(overlay)
    assert st.get("agy_intro_shown") is True
    before = chat_text(overlay)
    overlay._maybe_announce_agy()
    assert chat_text(overlay) == before


def test_agy_cli_update_result_names_agy(overlay):
    overlay._cli_update_target = "agy"
    overlay._show_cli_update_result((False, "network down"))
    assert "Antigravity CLI update didn't complete" in chat_text(overlay)
    assert "agy update" in chat_text(overlay)
    overlay._cli_update_target = "agy"
    overlay._show_cli_update_result((True, "1.7.0"))
    assert "Antigravity CLI updated to v1.7.0" in chat_text(overlay)


def test_the_launch_check_looks_at_all_three_clis(overlay, monkeypatch):
    import threading
    import cliupdate
    from conftest import REAL_CHECK_CLI_UPDATE
    seen = []

    def fake_check(force=False, cli="claude"):
        seen.append(cli)
        return {"installed": "1.0.0", "latest": "1.1.0", "behind": cli == "agy"}
    monkeypatch.setattr(cliupdate, "check_update", fake_check)
    monkeypatch.setattr(cliupdate, "can_auto_update", lambda cli: cli == "agy", raising=False)
    monkeypatch.setattr(co, "CLI_UPDATE_CHECK", True)
    monkeypatch.setattr(co, "CLI_AUTO_UPDATE", True)
    overlay.__dict__.pop("_cli_update_checked", None)
    REAL_CHECK_CLI_UPDATE(overlay)
    for t in list(threading.enumerate()):
        if t.name == "cli-update-check":
            t.join(5)
    assert sorted(seen) == ["agy", "claude", "codex"]
    items = []
    while not overlay.ui_q.empty():
        items.append(overlay.ui_q.get_nowait())
    assert ("cli_auto_update", {"installed": "1.0.0", "latest": "1.1.0", "behind": True,
                                "cli": "agy"}) in items
