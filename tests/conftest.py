"""Shared fixtures for the UI feature tests.

Builds ONE real `Overlay` for the whole test session on a hidden Tk root, with every
external side effect neutralized — no worker thread / no `claude` connection
(FakeWorker), no global hotkey, no GitHub update check — so a test can drive the ACTUAL
Overlay feature methods (markdown render, collapse, zoom, tool chips, copy, compact,
toggles…) and assert on the resulting Tk widget state.

Why a single session-wide root: creating `tk.Tk()` once per test fails intermittently
in one process ("couldn't read file …/auto.tcl" on the 2nd/3rd init — Tcl can't be
cleanly re-initialised). So we build the Overlay once and reset it to a known state
before each test (`overlay` fixture → `_clean_overlay`). The window is withdrawn (never
shown: no flash, no focus steal). Skips cleanly if Tk has no display.
"""
import os
import queue
import sys
import tempfile
from urllib.parse import urlsplit

import pytest

# Isolate the whole suite from THIS machine's personal config.json overrides: the unit
# tests assert the COMMITTED defaults, and the UI suite must not inherit a personal
# theme/permission mode. Point the override loader at a path that can't exist — set
# BEFORE the first `import config` anywhere (conftest imports before test modules).
os.environ["CLAUDE_OVERLAY_CONFIG"] = os.path.join(
    tempfile.gettempdir(), "claude_overlay_test_no_user_config", "config.json")
# Same for Claude Code's machine policy: config reads managed-settings.json at import, and
# on a managed Mac that turns full access into auto mode (config.full_access_mode). Every
# test sees an unmanaged machine; the policy tests pass their own folder. An env var, not
# a patch, so it also holds for the tests that reload config.
os.environ["CLAUDE_OVERLAY_MANAGED_SETTINGS_DIR"] = os.path.join(
    tempfile.gettempdir(), "claude-overlay-tests-no-managed-settings")

# Import the worker (and with it claude_agent_sdk) on the MAIN thread before any test
# module can import claude_overlay, because that import starts a background thread doing
# the same import. Two threads entering one package from different top-level modules take
# its import locks in different orders: the thread holding `claude_agent_sdk` (running
# its __init__) wants `claude_agent_sdk.types`, while a test that did
# `from claude_agent_sdk.types import …` holds `.types` and wants the package — Python's
# detector then raises _DeadlockError in the background thread, which stashes it as the
# worker import's failure, and test_the_real_import_actually_happened fails. Reproduced
# deterministically (2026-10-15) with `pytest tests/test_config.py
# tests/test_startup_lazy_worker.py`, on v1.23.2 as well. The full suite never saw it only
# because test_worker.py's own `import worker` at collection serialized the two threads
# on the SAME module lock. Importing here makes that protection unconditional: by the
# time the background thread runs, everything it needs is already in sys.modules.
import worker  # noqa: E402,F401

# Belt-and-suspenders for the one Tk init (and any stray second root): pin the Tcl/Tk
# library dirs so the interpreter always finds them.
_tcl_root = os.path.join(sys.base_prefix, "tcl")
if os.path.isdir(_tcl_root):
    for _sub, _var in (("tcl8.6", "TCL_LIBRARY"), ("tk8.6", "TK_LIBRARY")):
        _d = os.path.join(_tcl_root, _sub)
        if os.path.isdir(_d):
            os.environ.setdefault(_var, _d)

import tkinter as tk


class FakeWorker:
    """Stand-in for ClaudeWorker: stores the UI queue, records calls for assertions,
    starts no thread and connects to nothing."""

    def __init__(self, ui_queue, permission_mode=None, effort=None):
        self.ui = ui_queue
        self.req = queue.Queue()
        self.calls = []
        self.permission_mode = permission_mode   # launch mode the Overlay asked for
        self.effort = effort                     # launch effort the Overlay asked for

    def _rec(self, name, *a):
        self.calls.append((name, a))

    def start(self):            self._rec("start")
    def ask(self, *a, **k):     self._rec("ask", *a)
    def reset(self):            self._rec("reset")
    def compact(self):          self._rec("compact")
    def set_model(self, *a):    self._rec("set_model", *a)
    def resume(self, *a):       self._rec("resume", *a)
    def set_permission_mode(self, *a):  self._rec("set_permission_mode", *a)
    def set_effort(self, *a):   self._rec("set_effort", *a)
    def interrupt(self):        self._rec("interrupt")
    def shutdown(self):         self._rec("shutdown")
    def join(self, *a, **k):    self._rec("join")
    def respond_approval(self, *a): self._rec("respond_approval", *a)   # CodexWorker only
    def list_sessions(self):    self._rec("list_sessions")             # CodexWorker only
    def archive(self, *a):      self._rec("archive", *a)               # CodexWorker only


@pytest.fixture(scope="session", autouse=True)
def _no_real_keychain():
    """No test may read the developer's real Claude login out of the macOS keychain.

    The real Overlay asks authstate.dead_reason() on a timer, and on a Mac that spawns
    `security find-generic-password -w` — the actual OAuth record of whoever runs the
    suite. Nothing was ever done with it, but a test run has no business holding it. The
    tests about the keychain replace this reader with their own fake (function-scoped, so
    it wins and is undone); every other test sees a Mac with no stored login."""
    import authstate
    real = authstate._keychain_read
    authstate._real_keychain_read = real    # for the one test of the reader itself, which
    authstate._keychain_read = lambda: None  # fakes the subprocess underneath it
    yield
    authstate._keychain_read = real


@pytest.fixture(scope="session", autouse=True)
def _no_real_telemetry():
    """Hard floor: no test may reach the real collector, whatever else it stubs.

    Stubbing `Overlay._ping_telemetry` in the singleton fixture below covers the call
    site somebody remembered. This covers the ones nobody did — it wraps
    `telemetry.send` itself, so a test that reaches the shipped endpoint fails the test
    that made the request instead of silently appending a row to the live database.

    Not hypothetical. `test_ui_markdown.py::test_selection_outranks_code_block_background`
    builds a real Tk root and drains its after() queue, so the app's
    `root.after(1800, self._ping_telemetry)` fired against production, once per suite
    run, with a fresh install id each time because STATE_FILE points at a temp dir. Four
    rows of a developer's own test noise were indistinguishable from the first four real
    users — and nothing failed, because every failure on that path is swallowed by
    design. An accidental send has to be loud somewhere, so it is loud here.

    Anything aimed at example.invalid still goes through to the real `send`: the point is
    to block one host, not to stop `send` from being tested.
    """
    import config
    import telemetry

    real = telemetry.send
    host = urlsplit(config.TELEMETRY_URL).hostname

    def guarded(url, fields):
        if host and urlsplit(url).hostname == host:
            raise AssertionError(
                "This test sent telemetry to the REAL endpoint (%s). Stub "
                "telemetry.ping or telemetry.send, or point the URL at "
                "https://example.invalid/v." % url)
        return real(url, fields)

    mp = pytest.MonkeyPatch()
    mp.setattr(telemetry, "send", guarded)
    try:
        yield
    finally:
        mp.undo()


REAL_CHECK_CLI_UPDATE = None     # the unstubbed Overlay._check_cli_update, set by the fixture


@pytest.fixture(scope="session")
def _overlay_singleton():
    """The one Overlay/Tk root for the session. Built with side effects patched out."""
    import claude_overlay as co

    mp = pytest.MonkeyPatch()
    mp.setattr(co, "ClaudeWorker", FakeWorker)
    mp.setattr(co, "CodexWorker", FakeWorker)     # the titlebar switch builds this one
    mp.setattr(co, "AgyWorker", FakeWorker)       # …and this one
    # Both CLIs "installed", whatever this machine has: a CI runner has no codex, and the
    # switch tests must not depend on it. Tests of the missing-CLI path patch it per test.
    mp.setattr(co.Overlay, "_cli_available", lambda self, provider: True)
    mp.setattr(co.Overlay, "_register_hotkey", lambda self: None)
    mp.setattr(co.Overlay, "_check_for_update", lambda self: None)
    # No usage-endpoint polling: the suite must not reach the network, and must not read
    # this machine's real OAuth token. The Overlay still BUILDS its Poller, so the wiring
    # stays under test; only the thread never starts. Patched on the Overlay rather than on
    # usage.Poller because this fixture is session-scoped — stubbing the class here would
    # leave it stubbed for every later unit test of the class itself.
    mp.setattr(co.Overlay, "_start_usage_poll", lambda self: None)
    # Same reason, third network call: the anonymous usage ping. It cannot be stubbed for
    # the session, because several tests call _ping_telemetry directly and it is the thing
    # they are testing. But __init__ schedules it with root.after(1800, ...), and any test
    # that builds a live root and lets the after() queue drain then fires it FOR REAL —
    # which is what test_ui_markdown's selection test was doing, putting one row per suite
    # run into the live collector. `root.after(1800, self._ping_telemetry)` resolves the
    # attribute when it SCHEDULES, so stubbing it across construction alone is enough: the
    # queued timer holds the no-op forever, and the method is restored immediately after
    # for the tests that want the real one.
    _real_ping = co.Overlay._ping_telemetry
    mp.setattr(co.Overlay, "_ping_telemetry", lambda self: None)
    # And the launch's CLI check, for the whole session: it asks npm fresh at every launch
    # and, with CLI_AUTO_UPDATE, runs `npm install -g` on a CLI that's behind -- the launch
    # timer and every provider switch schedule it. Its tests call REAL_CHECK_CLI_UPDATE.
    global REAL_CHECK_CLI_UPDATE
    REAL_CHECK_CLI_UPDATE = co.Overlay._check_cli_update
    mp.setattr(co.Overlay, "_check_cli_update", lambda self: None)
    # Point the persisted-UI-state store at a throwaway path: the suite must neither
    # read this machine's real toggle state nor overwrite it from toggle tests.
    import tempfile
    from pathlib import Path as _Path
    mp.setattr(co, "STATE_FILE", _Path(tempfile.mkdtemp(prefix="ov_state_")) / "state.json")
    try:
        ov = co.Overlay()
    except Exception as e:
        # Headless / odd CI: skip the whole UI suite cleanly instead of erroring it.
        # (Catch broadly: tk.Tk() raises TclError without a display, but _build also
        # makes Win32/ctypes calls that could raise something else on a bare runner.)
        mp.undo()
        pytest.skip(f"Overlay/Tk unavailable (no display?): {type(e).__name__}: {e}")
    mp.setattr(co.Overlay, "_ping_telemetry", _real_ping)   # see the note above
    ov.root.withdraw()
    ov.root.update_idletasks()
    try:
        yield ov
    finally:
        try:
            ov.root.destroy()
        except Exception:
            pass
        mp.undo()


def _clean_overlay(ov):
    """Return the shared Overlay to a known baseline before each test."""
    import claude_overlay as co
    # Cancel any after() timers a prior test may have scheduled (zoom re-render, region
    # re-apply, compaction animation, precapture) so none fires mid-next-test.
    for _attr in ("_rezoom_after", "_round_after", "_compact_anim_after",
                  "_precapture_after", "_queue_after", "_cli_auto_after", "_ov_auto_after",
                  "_pet_after"):
        _tid = getattr(ov, _attr, None)
        if _tid is not None:
            try:
                ov.root.after_cancel(_tid)
            except Exception:
                pass
            setattr(ov, _attr, None)
    # A CLI update a test claimed (a button click, an auto-update) and never finished: the
    # claim would refuse the next test's clicks and switches, a pause would leave it busy.
    ov._cli_op = None
    ov._cli_auto_queue = []
    ov._release_update_lock()           # an automatic overlay update a test started keeps the
    ov._ov_update_shown = False         # lock and the once-per-session offer flag otherwise
    ov._codex_paused = False
    ov._paused_worker = None
    ov._chosen_model = None
    ov._resume_started = None
    try:
        if not ov.expanded:
            ov.toggle_collapse()        # back to expanded
    except Exception:
        pass
    try:
        if ov.provider != "claude":
            ov.switch_provider("claude", force=True)   # a test that switched to Codex must not leave the
    except Exception:                      # next one a Codex palette and worker
        pass
    ov._queue = []                      # BEFORE reset(): a leaked line-up would otherwise be
    ov._queue_hold = None               # dropped-with-a-note into the freshly wiped chat and
    ov._queue_held = False              # leave the next test a non-empty transcript
    try:
        ov.reset()                      # clears chat + md state + badge + compact banner
    except Exception:
        pass
    try:
        ov._set_zoom(1.0)               # back to 100%
    except Exception:
        pass
    # View / per-turn state reset() doesn't cover:
    ov.auto_shot = co.AUTO_SCREENSHOT_DEFAULT
    ov.window_shot = (co.SHOT_SCOPE == "window")
    ov.share_visible = co.SHOW_IN_SCREEN_SHARE_DEFAULT
    ov.read_only = (co.PERMISSION_MODE == "plan")
    ov.orb_pet = co.ORB_PET_DEFAULT     # the animated-icon setting, and a brain with no leftovers
    ov._pet_brain.reset(0.0)
    ov.overlay_name = ""
    ov._model = None
    ov._ctx_pct = None
    ov._quota = None                    # allowance readings are per-test: a leaked one would
    ov._quota_polled = None             # take the gauge slot away from the next test's context
    ov._quota_said = None
    ov._cli_ok = {"claude": True, "codex": True, "agy": True}
    ov.__dict__.pop("_ring_told", None)   # …per agent, across Claude <-> Codex switches
    ov._codex_setup_btn_ref = None        # a "Set up Codex" click left working can't leak
    ov._agy_setup_btn_ref = None          # …nor a "Set up AGY" one
    ov._ring_explained = False          # the ring introduces itself once; a leaked flag would
                                        # silence the introduction in whichever test runs next
    try:
        ov._mark_leave()                # a test that hovered the mark must not leave the
    except Exception:                   # usage panel placed over the next test's chat
        pass
    ov.pending_images = []
    ov.pending_docs = []
    ov.pending_bad = []                 # refused-file rows are per-test: they ACCUMULATE
    ov._attach_names = {}               # (the handler extends the list), so a leaked one puts
                                        # another test's rejection on this test's strip — and
                                        # a leaked name re-labels a path this test reuses
    ov.pending_shot = None
    ov._precaptured = None
    try:
        ov._refresh_queue()             # the line-up strip must not stay packed above the input
    except Exception:
        pass
    try:
        ov._refresh_attach()            # …and the attachment strip must not stay drawn above it
    except Exception:
        pass
    ov._sent_shot_hashes = {}           # screenshot dedupe memory must not leak across tests
    ov._pending_shot_hashes = {}        # nor the in-flight (uncommitted) staging dict
    ov._discard_pending = False         # reset() sets it True; a real run clears it on the
                                        # worker's reset_done, which the fixture never delivers
    ov._capture_busy = False
    ov._paste_busy = False
    ov._acting = 0                      # a send / Snap in progress (auto-update's in-use guard)
    ov._auth_dead = False               # credential-watchdog state: a gate test must not leak
    ov._auth_told = False               # a "login is dead" verdict into the next test
    ov._auth_checked = 0.0
    ov._send_hover = False
    ov._thinking_active = False
    ov._follow = True                   # scroll-follow is a mode; a test that scrolls away
    ov._unread = False                  # must not leave the next test unable to auto-scroll
    ov._sb_last = 1.0
    try:
        ov._update_jump()               # …and must not leave the jump pill placed on screen
    except Exception:
        pass
    ov._jump_hid = False                # nor a pending macOS repaint for that hidden pill
    try:
        ov._set_busy(False)             # busy flag + Send button image + busy_lbl text, together
    except Exception:
        pass
    try:                                # empty input showing the placeholder (clears _ph_active drift)
        ov.entry.delete("1.0", "end")
        ov._ph_in()
    except Exception:
        pass
    try:
        ov.worker.calls.clear()         # clear AFTER reset() so its interrupt/reset don't show
    except Exception:
        pass
    try:
        ov.root.update_idletasks()
    except Exception:
        pass


@pytest.fixture
def overlay(_overlay_singleton):
    """Per-test handle to the shared Overlay, reset to a clean baseline first."""
    _clean_overlay(_overlay_singleton)
    return _overlay_singleton


def chat_text(ov):
    """Convenience: the full transcript text in the chat Text widget."""
    return ov.chat.get("1.0", "end")
