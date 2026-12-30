"""The message box takes the keyboard after every kind of start (Windows).

The window is input-disabled during its first paint. Activated in that state, it kept the
keyboard focus on Tk's outer wrapper window, where Tk never sees it: after a hidden start the
box took no click, showed no caret and ignored typing for as long as the app ran.

The suite's shared Overlay can't show this (it is one visible start, long over), so each case
starts its own Overlay in its own process, with no worker, network, hotkey or tray icon.

A session with no visible desktop (a service, a remote shell) never maps a window, so there Tk
can hold the focus only on the overlay itself; that much is checked everywhere."""
import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

pytestmark = pytest.mark.skipif(sys.platform != "win32",
                                reason="Tk's wrapper window and -disabled are Windows-only")

SCRIPT = r'''
import json, os, queue, sys, time
import claude_overlay as co

class NoWorker:
    def __init__(self, ui_q, *a, **k): self.ui, self.req = ui_q, queue.Queue()
    def __getattr__(self, name): return lambda *a, **k: None

for name in ("ClaudeWorker", "CodexWorker", "AgyWorker"):
    if hasattr(co, name):
        setattr(co, name, NoWorker)
for name in ("_register_hotkey", "_install_tray_icon", "_check_for_update",
             "_check_cli_update", "_ping_telemetry", "_start_usage_poll"):
    if hasattr(co.Overlay, name):
        setattr(co.Overlay, name, lambda self: None)
co.Overlay._cli_available = lambda self, provider: True

ov = co.Overlay()

def spin(seconds=0.4):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        ov.root.update()
        time.sleep(0.01)

def probe(step):
    """Where Tk has the focus, and what a key pressed in this window does."""
    ov.root.event_generate("<Key>", keysym="h")     # Tk sends a key to the focused widget
    spin(0.05)
    return {"step": step, "focus": str(ov.root.focus_displayof()), "entry": str(ov.entry),
            "on_screen": bool(ov.entry.winfo_viewable()), "typed": ov._entry_text()}

spin()
seen = []
if ov.visible:
    seen.append(probe("start"))
else:
    ov._show_window(); spin()
    seen.append(probe("first show"))
ov._hide_window(); spin()
ov._show_window(); spin()
seen.append(probe("shown again"))
print("RESULT " + json.dumps(seen), flush=True)
os._exit(0)
'''


@pytest.mark.parametrize("provider", ["claude", "codex", "agy"])
@pytest.mark.parametrize("hidden", ["1", "0"], ids=["hidden-start", "visible-start"])
def test_message_box_has_the_keyboard(tmp_path, hidden, provider):
    data = tmp_path / "claude-overlay"
    data.mkdir()
    (data / "state.json").write_text(json.dumps({"provider": provider}), "utf-8")
    env = dict(os.environ, LOCALAPPDATA=str(tmp_path), PYTHONPATH=ROOT,
               CLAUDE_OVERLAY_CONFIG=str(tmp_path / "none.json"),
               CLAUDE_OVERLAY_START_HIDDEN=hidden, CLAUDE_OVERLAY_SINGLE_INSTANCE="0",
               DO_NOT_TRACK="1", PYTHONIOENCODING="utf-8")
    run = subprocess.run([sys.executable, "-c", SCRIPT], cwd=ROOT, env=env, timeout=120,
                         capture_output=True, text=True, encoding="utf-8")
    line = next((l for l in run.stdout.splitlines() if l.startswith("RESULT ")), None)
    assert line, run.stdout + run.stderr
    typed = ""
    for seen in json.loads(line[len("RESULT "):]):
        assert seen["focus"] != "None", f"Tk never got the keyboard focus: {seen}"
        if not seen["on_screen"]:
            continue
        typed += "h"
        assert seen["focus"] == seen["entry"], seen
        assert seen["typed"] == typed, seen
