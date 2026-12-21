# -*- coding: utf-8 -*-
"""Configuration constants, theme palette, and the system-prompt append for
Claude Overlay. Pure data + small env helpers; no project imports (leaf module),
so anything may import it without a circular-import risk."""

import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

__version__ = "1.32.1"

IS_MAC = sys.platform == "darwin"


def _data_home() -> Path:
    """Where this machine's per-user app data lives: %LOCALAPPDATA% on Windows,
    ~/Library/Application Support on macOS, else the home folder. The overlay keeps its
    state, config.json and crash log in a "claude-overlay" folder under it — deliberately
    outside the app folder, so machine state never dirties the git clone."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base)
    if IS_MAC:
        return Path.home() / "Library" / "Application Support"
    return Path.home()

def _mac_fix_path():
    """Give this process the PATH the user's terminal has.

    An app started from Finder or the Dock inherits launchd's PATH — /usr/bin:/bin and
    little else — not the one ~/.zshrc builds. `claude`, `codex`, `node` and `npm` all
    live in folders only the shell knows about (~/.local/bin, Homebrew, an nvm/volta
    shim), so without this the overlay would start and then report every CLI missing.

    The shell is only asked when we weren't started from one (a terminal launch already
    has the right PATH, and the test suite always runs from one). "Started from one" is
    TERM set, or SHLVL of 1 or more — not merely SHLVL present: Claude Overlay.app's
    launcher is a bash script that execs Python, and bash, started with no SHLVL, sets
    it to 1 and then lowers it again for the exec, so a Finder launch arrives here with
    SHLVL="0". The launcher also says so outright (CLAUDE_OVERLAY_FROM_APP=1), so the
    answer doesn't rest on that arithmetic.

    The shell's answer goes in front; the usual install folders are added behind as a
    floor, for the case where the shell couldn't be asked. Nothing relative is ever
    added. Nothing is dropped for not existing, though — the floor, or what the shell
    listed: a PATH entry that isn't there costs nothing, while one filtered out here
    stays out for the life of the process. ~/.local/node/bin only appears when the
    "Set up Codex" button installs Node.js, and a custom npm prefix has no bin folder
    until its first global install; the running app has to find `codex` there afterwards."""
    current = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p]
    # pop: the marker describes this process, not the CLIs and shells it goes on to start.
    from_app = bool(os.environ.pop("CLAUDE_OVERLAY_FROM_APP", None))
    try:
        shlvl = int(os.environ.get("SHLVL", ""))
    except ValueError:
        shlvl = 0
    from_shell = shlvl >= 1 or bool(os.environ.get("TERM"))
    found = []
    if from_app or not from_shell:
        try:
            shell = os.environ.get("SHELL") or "/bin/zsh"
            out = subprocess.run(
                [shell, "-ilc", 'printf "__OVPATH__%s__OVPATH__" "$PATH"'],
                capture_output=True, timeout=6, stdin=subprocess.DEVNULL,
                encoding="utf-8", errors="replace").stdout or ""
            m = re.search(r"__OVPATH__(.*?)__OVPATH__", out, re.S)
            if m:
                found = [p for p in m.group(1).split(os.pathsep) if p]
        except Exception:
            found = []
    home = str(Path.home())
    floor = [os.path.join(home, ".local", "bin"),
             os.path.join(home, ".local", "node", "bin"),   # install-codex.sh's Node.js
             "/opt/homebrew/bin", "/usr/local/bin",
             os.path.join(home, ".npm-global", "bin")]
    merged = []
    for p in found + current + floor:
        if p not in merged and os.path.isabs(p):
            merged.append(p)
    os.environ["PATH"] = os.pathsep.join(merged)


def _mac_system_trust():
    """Verify HTTPS against the certificates macOS trusts.

    Python on a Mac checks against a fixed bundle of public roots, not the keychain. On a
    network that inspects HTTPS — where every site is re-signed with the organisation's own
    root, which the keychain trusts and that bundle doesn't — the update check, the
    allowance ring and the launch ping would all fail to connect. Windows' Python reads the
    system store by itself; `truststore` makes this one do the same. Nothing is switched
    off: every certificate is still verified, by the system's own verifier."""
    import truststore
    truststore.inject_into_ssl()


if IS_MAC:
    for _fix in (_mac_fix_path, _mac_system_trust):
        try:
            _fix()
        except Exception:
            pass


# The names a message hands the user — a script to double-click, a key to press, a command
# to paste — are Windows' in the source, because that is where every message was written.
# On macOS the same things have other names; platform_text() swaps them in at the one
# place a message reaches the screen, instead of forking each string.
SETUP_SCRIPT = "setup.command" if IS_MAC else "setup.cmd"
UPDATE_SCRIPT = "update.command" if IS_MAC else "update.cmd"
CODEX_SETUP_SCRIPT = "install-codex.sh" if IS_MAC else "install-codex.cmd"
AGY_SETUP_SCRIPT = "install-agy.sh" if IS_MAC else "install-agy.cmd"
_MAC_TEXT = (
    ("irm https://claude.ai/install.ps1 | iex  in PowerShell",
     "curl -fsSL https://claude.ai/install.sh | bash  in Terminal"),
    ("`irm https://claude.ai/install.ps1 | iex`",
     "`curl -fsSL https://claude.ai/install.sh | bash`"),
    ("install-codex.cmd", "install-codex.sh"),
    ("install-agy.cmd", "install-agy.sh"),
    ("irm https://antigravity.google/cli/install.ps1 | iex  in PowerShell",
     "curl -fsSL https://antigravity.google/cli/install.sh | bash  in Terminal"),
    ("setup.cmd", "setup.command"),
    ("update.cmd", "update.command"),
    ("Diagnose.cmd", "Diagnose.command"),
    ("Start Claude Overlay.cmd", "Start Claude Overlay.command"),
    ("Ctrl +/−", "⌘ +/−"),
    ("Ctrl+V", "⌘V"),
    ("its Windows sandbox", "its sandbox"),
)


def platform_text(text):
    """A user-facing message with this platform's names in it. Identity on Windows."""
    if not IS_MAC or not text:
        return text
    try:
        out = str(text)
        for old, new in _MAC_TEXT:
            if old in out:
                out = out.replace(old, new)
        return out
    except Exception:
        return text


def _env_int(name: str, default: int, min_value: int, max_value: int) -> int:
    try:
        val = int(os.environ.get(name, ""))
    except Exception:
        return default
    return max(min_value, min(max_value, val))



def _env_bool(name: str, default: bool) -> bool:
    """Read a boolean from the environment so a machine can override a committed
    default WITHOUT editing source (used by STRICT_MCP_CONFIG below). Unset OR blank
    (empty / whitespace-only) -> default, so a stray space can't silently flip the
    flag; "0"/"false"/"no"/"off" (any case) -> False; anything else -> True."""
    v = os.environ.get(name)
    if v is None:
        return default
    v = v.strip().lower()
    if v == "":
        return default
    return v not in ("0", "false", "no", "off")

WORKING_DIR = str(Path.home())
# Model IDs are FAMILY ALIASES ("opus"/"sonnet"/"haiku"), not pinned versions, so the
# overlay always runs the LATEST model of each family — when Anthropic ships a new one
# (e.g. a future Sonnet 5), it's picked up automatically with NO code change. The CLI
# documents these as "an alias for the latest model" (`claude --help`, see --model), and
# the "[1m]" 1M-context suffix composes with the alias too ("opus[1m]" → the latest Opus
# at 1M context). Don't use model=None: the Agent SDK resolves None to an OLDER model
# (SDK 0.2.87 → opus-4-7), not the CLI default, so we always pass an explicit alias.
# CAVEAT (measured 2026-07, CLI 2.1.156 / SDK 0.2.87): over the SDK's *streaming*
# transport — which is exactly how the overlay talks to the CLI — the CLI resolves a bare
# alias to a VERSION-BEHIND model (streaming "opus" → 4-7) even though its one-shot `-p`
# mode resolves the same alias to the latest (4-8). So we keep the alias HERE (to preserve
# auto-update on new releases) but the worker resolves it to the concrete latest id at
# startup via modelresolve.resolve_model (which probes the CLI's honest `-p` path once and
# caches the result, re-probing only when the CLI itself changes). The statusline shows the
# concrete version each alias resolved to
# (e.g. "claude-opus-4-8"), so you can always see what you're on.
MODEL = "opus"   # startup default: the latest Opus family
MODELS = [("Opus", "opus"), ("Opus (1M)", "opus[1m]"),
          ("Fable", "fable"), ("Fable (1M)", "fable[1m]"),
          ("Sonnet", "sonnet"), ("Haiku", "haiku")]  # click the statusline to switch

# ...but a login is not entitled to every family, and MODELS above is the same list for
# everyone. A colleague whose account has no Fable was still offered Fable, picked it, and
# got a different model with no error at all (the CLI silently falls back on an unentitled
# --model) — which reads as "the overlay is broken". So the menu is filtered at open time
# to what the CLI itself would offer, read from its own entitlement record
# (~/.claude.json's modelAccessCache; see modelresolve.entitled_families). Filtering only
# ever REMOVES entries the record positively contradicts: if the record is missing or
# unreadable, or the filter would empty the menu, the full list is shown. Set
# CLAUDE_OVERLAY_MODEL_FILTER=0 (or "MODEL_MENU_FILTER": false in config.json) if you ever
# need the unfiltered list back — e.g. an entitlement the cache hasn't caught up with yet.
MODEL_MENU_FILTER = _env_bool("CLAUDE_OVERLAY_MODEL_FILTER", True)

# Reasoning-effort for overlay sessions: "low" | "medium" | "high" | "xhigh" | "max", or
# "" to inherit whatever the CLI would use — your ~/.claude/settings.json `effortLevel`,
# or the CLI's own default. This is the same dial as the CLI's `--effort` flag, scoped to
# the overlay only. Why it exists: a floating screen-chat lives on quick turnaround, and a
# global effortLevel tuned for deep terminal work (e.g. "xhigh") makes the model think for
# many extra seconds before EVERY overlay reply — measured 2026-08: at xhigh even a trivial
# one-liner spent 6-11s thinking first. Measured again 2026-10-14 on a one-line "rewrite
# this as a slide title": inherited xhigh took 14-24s per reply (thinking, plus a detour
# through a tool call it decided the answer deserved); "low" took 3-4s with the same model
# and an answer of the same quality, and "auto" (2026-10-15) was leaner still — 2.2s, no
# thinking, 29 output tokens. So the overlay ships at "auto": the CLI's own word for NO
# fixed level, the model decides per request how much to think — cheap on the quick turns
# a floating chat is made of, and free to think harder when a question warrants it, which
# a pinned "low" never is. It is NOT the same as "": that inherits settings.json's
# effortLevel; auto ignores it. The statusline's ⚡ menu pins a level for the turns that
# need one (the choice is remembered across launches; this constant seeds the first one).
# A CLI too old to know `--effort auto` either warns and runs at its own default (2.1.246+
# measured) or refuses the flag and exits (2.1.150 measured); the worker handles both by
# degrading to "" (see worker._fix_rejected_effort_flag / _effort_flag_refused).
EFFORT = "auto"
EFFORT_LEVELS = [("Low", "low"), ("Medium", "medium"), ("High", "high"),
                 ("Extra high", "xhigh"), ("Max", "max"),
                 ("Auto (model decides)", "auto"),
                 ("Default (your CLI setting)", "")]   # the ⚡ statusline menu, in this order
PERMISSION_MODE = "bypassPermissions"
                                 # the STARTUP permission mode; flip it at run time with the
                                 # status-bar "Read-only" toggle (◉ = "plan", a read-only agent
                                 # that can look and answer but not edit/run anything; ○ = back
                                 # to this configured mode). "plan" here starts the overlay
                                 # locked read-only. See the security note in README.md.
# Tools the overlay must NEVER let the model call, because they need an interactive UI
# this app can't provide. AskUserQuestion (Claude Code's structured multiple-choice
# question tool) is the one that bites: when the model calls it, the CLI blocks waiting
# for an answer that a GUI-with-no-TTY has no way to supply — so the turn hangs until the
# 30-min TOOL_IDLE_TIMEOUT fires (the "overlay froze on a question" bug). Disallowing it
# removes it from the tool schema entirely, so the model can't call it and instead asks
# its question inline as plain text — which the chat renders and you just type a reply to
# (the behaviour the overlay had before a CLI update started actively invoking the tool).
# Belt-and-suspenders: worker._allow_tool also DENIES it at run time, so even if it ever
# leaks back in (a skill, a future CLI that ignores this list) the turn can't hang.
DISALLOWED_TOOLS = ["AskUserQuestion"]
# Lean by default: do NOT inherit the user's ~/.claude MCP servers. The overlay is a
# lightweight screen-chat that only needs the core Claude Code tools; inheriting every
# MCP server the user has configured (Atlassian, Figma, M365, ...) injects their tool
# schemas into the context - easily 50-70K+ tokens, a third of a 200K window, gone
# before you type. Override per-machine WITHOUT editing source (so a release never has
# to toggle this constant): set CLAUDE_OVERLAY_STRICT_MCP=0 to inherit your MCP
# servers/connectors (incl. claude.ai Microsoft 365) for calendar/Outlook etc.
STRICT_MCP_CONFIG = _env_bool("CLAUDE_OVERLAY_STRICT_MCP", True)

# ...but "inherit nothing" is all-or-nothing, and sometimes you want exactly ONE server
# (say Notion) without dragging in the other sixty. These are declared FOR the overlay, so
# they load even under STRICT_MCP_CONFIG. Same shape as ~/.claude.json's "mcpServers":
#   {"notion": {"type": "http", "url": "https://mcp.notion.com/mcp"}}
#   {"my-tool": {"command": "npx", "args": ["-y", "some-mcp"], "env": {"K": "v"}}}
# Empty by DEFAULT on purpose: a released build must not make everyone's overlay dial a
# third party or show a "needs authentication" server nobody asked for. Set it per machine
# in config.json (see USER_CONFIG_FILE below). Remote servers must already be authenticated
# in the CLI (`claude mcp login <name>`); the overlay does no OAuth of its own. Costs context
# — each server's tool schemas land in the window, which is the very thing STRICT_MCP_CONFIG
# exists to avoid, so add servers you actually use.
MCP_SERVERS: dict = {}

SKILLS = "all"                    # which Agent SDK skills to enable in the overlay. Default None
                                  # means the overlay discovers NO skills (the SDK only wires up
                                  # skill discovery when this is set). A list enables ONLY those
                                  # skills by name — lean, just their description lands in context.
                                  # "all" enables every discovered skill (heavier: every skill's
                                  # description is injected). Setting this also makes the CLI load
                                  # ~/.claude settings (setting_sources defaults to user+project),
                                  # but NOT MCP servers (STRICT_MCP_CONFIG still blocks those).
                                  # None → skills off entirely.
AUTO_SCREENSHOT_DEFAULT = True
SHOW_IN_SCREEN_SHARE_DEFAULT = False  # False (default) = the overlay is excluded from screen
                                  # captures at the OS/DWM level (WDA_EXCLUDEFROMCAPTURE): it
                                  # stays visible to YOU but is omitted from Teams/Zoom/Meet/OBS
                                  # screen shares, PrintScreen, and our own screenshots — private.
                                  # True = the overlay shows up in screen shares. Flip it live via
                                  # the status-bar "shareable" toggle; no restart needed.
HIDE_SCREENSHOT_TOOL = True       # hide the noisy "⚙ Read …shot_*.png" lines every turn
HOTKEY = "ctrl+alt+space"
if IS_MAC:
    # Ctrl+Option+Space is macOS's own "select next input source" shortcut (on by default
    # on any Mac with two keyboard layouts), and the system keeps it for itself — so the
    # same chord would silently never reach the overlay there.
    HOTKEY = "alt+shift+space"   # ⌥⇧Space
AUTO_HIDE_SECONDS = 0            # hide the overlay after this many seconds unused: not focused,
                                 # pointer not over it, Claude not replying. 0 = never. The
                                 # hotkey brings it back. Usually set per machine in config.json.
START_HIDDEN = _env_bool("CLAUDE_OVERLAY_START_HIDDEN", False)   # launch without showing the
                                 # window; the hotkey brings it up. Meant for a sign-in launch
                                 # (set CLAUDE_OVERLAY_START_HIDDEN=1 there), so opening the app by
                                 # hand still shows it.
THEME = "light"                 # "light" (Claude paper) or "dark" (warm dark)
WINDOW_ALPHA = 1.0
CORNER_RADIUS = 18
TASKBAR_BUTTON = True            # show a real, clickable Windows taskbar button (with the
                                 # Clawd icon), like a normal app — alt-tab target, click to
                                 # focus/raise, see at a glance that it's running. The frameless
                                 # (overrideredirect) window gets NO taskbar button by default;
                                 # this forces one via WS_EX_APPWINDOW. False → the pure
                                 # no-taskbar floating overlay (original behaviour).
APP_ICON = "claude_overlay_2.ico"  # window + taskbar icon (Clawd). Path is relative to this
                                 # script (or absolute). "" → no custom icon (Tk default).
                                 # Under Codex or AGY the stock setup shows that agent's logo
                                 # on the window (Alt-Tab), the Dock tile and the collapsed orb
                                 # (orb_codex / orb_agy); the taskbar button stays this. Change
                                 # ORB_IMAGE or ORB_FLOAT and every agent shows what you set.
APP_ID = "shengyanlin.claude-overlay"  # explicit Windows AppUserModelID. Without it a pythonw
                                 # app shows pythonw's icon in the taskbar and groups with other
                                 # Python apps; setting it makes the taskbar use APP_ICON instead.
ORB_SIZE = 56                    # diameter (logical px) of the collapsed Claude orb
ORB_IMAGE = "claude_overlay_2.png"  # collapsed-orb artwork. "" → procedural glossy
                                 # terracotta sphere (original look). A path (relative
                                 # to this script, or absolute) to a PNG/ICO renders that
                                 # image instead: it's auto-scaled + centred so the whole
                                 # opaque shape fits inside the circular orb. RGBA with a
                                 # transparent background works best.
ORB_IMAGE_MARGIN = 0.04          # fraction of the radius kept clear around the artwork
                                 # (0 = touches the circle edge; 0.04 = tiny breathing room)
ORB_FLOAT = True                 # True + an ORB_IMAGE → the collapsed orb is clipped to the
                                 # artwork's own silhouette (a free-floating pixel sprite, no
                                 # circular frame; clicks outside the shape pass through).
                                 # False → the classic circular orb. Ignored without artwork.
ORB_ALPHA_THRESHOLD = 110        # pixels at/above this alpha (0-255) count as "solid" when
                                 # building the silhouette — higher = tighter, crisper edge
ORB_PET_DEFAULT = True           # the collapsed orb behaves like a small desktop pet: Clawd
                                 # blinks, glances around, waves at the pointer, shuffles while
                                 # a reply is running and cheers when it lands. Flip it live in
                                 # the ⚙ menu ("Animated icon"); the choice is remembered. Only
                                 # for the stock floating icons (ORB_IMAGE as shipped + ORB_FLOAT:
                                 # Clawd, or the Codex / AGY logo in those modes); custom
                                 # artwork stays still. Costs nothing while expanded: no
                                 # timer runs then (see orbpet.py).
ORB_PET_IMAGE = "claude_overlay_2.png"  # the artwork orbpet.py knows how to redraw
# Fonts. Noto Sans/Serif TC cover Chinese + English in one family (closest free
# stand-in for Claude's proprietary Styrene/Copernicus). First available wins.
FONT_SANS = ["Noto Sans TC", "Inter", "Segoe UI Variable Text", "Segoe UI"]
FONT_SERIF = ["Noto Serif TC", "Georgia", "Cambria"]   # the "Claude" wordmark
FONT_MONO = ["Consolas", "Cascadia Mono", "Courier New"]
if IS_MAC:
    # Same preference order, with the faces macOS actually ships as the fallbacks:
    # PingFang TC covers Chinese + English in one family, as Noto Sans TC does.
    FONT_SANS = ["Noto Sans TC", "Inter", "PingFang TC", "Helvetica Neue"]
    FONT_SERIF = ["Noto Serif TC", "Georgia", "Songti TC"]
    FONT_MONO = ["Menlo", "SF Mono", "Monaco", "Courier New"]
# %TEMP% on Windows. macOS has no TEMP variable — the per-user temp folder there comes
# from tempfile (it resolves $TMPDIR), not the home folder the old fallback pointed at.
SHOT_DIR = Path(os.environ.get("TEMP")
                or (tempfile.gettempdir() if IS_MAC else str(Path.home()))) / "claude_overlay_shots"
KEEP_SHOTS = 24                  # retain a few captures worth (one file per monitor)
SHOT_MAX_EDGE = 1568             # downscale captures to this long edge before sending.
SHOT_FORMAT = os.environ.get("CLAUDE_OVERLAY_SHOT_FORMAT", "auto").strip().lower()
                                 # "auto" saves PNG + JPEG and keeps the smaller payload;
                                 # "png" preserves old behavior; "jpeg" favors upload speed.
SHOT_JPEG_QUALITY = _env_int("CLAUDE_OVERLAY_SHOT_JPEG_QUALITY", 82, 50, 95)
                                 # Claude downsamples larger images internally anyway, so
                                 # bigger files only cost upload time + vision tokens.
SHOT_DEDUPE_BITS = _env_int("CLAUDE_OVERLAY_SHOT_DEDUPE_BITS", 2, 0, 128)
                                 # how different two auto-captures may look and still count as
                                 # the same screen: differing bits, out of the 1024 in a
                                 # perceptual hash (see _shot_phash). Measured 2026-08 on a
                                 # 1568×900 IDE capture — noise: a ticking clock 0, a blinking
                                 # caret 2, a JPEG re-encode of identical pixels 1; real
                                 # changes: one new line of terminal output 4, a small modal
                                 # 14, a three-line scroll 150. 2 is deliberately tight: the
                                 # gap between the loudest noise and the quietest real change
                                 # is only 2 bits, and re-sending an image costs seconds while
                                 # missing one costs a wrong answer. Raising it past 3 starts
                                 # dropping single-line changes. 0 disables the perceptual
                                 # test entirely, leaving only byte-equality.
SHOT_SCOPE = os.environ.get("CLAUDE_OVERLAY_SHOT_SCOPE", "screens").strip().lower()
                                 # what a screenshot covers — the STARTUP default; flip it live
                                 # via the status-bar "Window-only" toggle. "screens" (default):
                                 # one image per monitor, Claude sees everything you see.
                                 # "window": ONLY the active (foreground) window — more private
                                 # and far cheaper in vision tokens, but Claude can't see other
                                 # windows/monitors. When you're typing IN the overlay, "active"
                                 # means the last window you worked in before it (tracked live);
                                 # when no usable window exists (fresh launch, desktop focused,
                                 # window minimized) it falls back to full-screen capture rather
                                 # than sending nothing. Any other value → "screens".
SHOT_SCOPE_FORCED = "CLAUDE_OVERLAY_SHOT_SCOPE" in os.environ
                                 # an EXPLICIT env var is a per-launch decision, so it beats the
                                 # remembered toggle state below; unset → last toggle choice wins
STATE_FILE = _data_home() / "claude-overlay" / "state.json"
                                 # tiny per-machine store for UI-toggle state the user expects to
                                 # survive a relaunch (Window-only and Read-only). Deliberately
                                 # OUTSIDE the app folder: machine state must not dirty the git
                                 # clone or ride along in updates. SHOT_SCOPE / PERMISSION_MODE
                                 # seed the very first launch; after that the remembered toggle
                                 # wins — and because a restored Read-only choice is a SAFETY
                                 # state, the overlay announces it in-chat whenever it differs
                                 # from the configured default.
IMAGE_INPUT = "inline"           # "inline" → attach screenshots as base64 image blocks
                                 # (no per-turn Read round-trip); "read" → legacy path:
                                 # save PNG + ask Claude to Read it. Flip to "read" if a
                                 # future CLI rejects inline images.
PRECAPTURE_ON_TYPING = True      # grab the screen ~as you type (off the send path) so
                                 # send latency excludes the capture.
PRECAPTURE_MAX_AGE = 6.0         # seconds a pre-captured frame stays reusable; older than
                                 # this at send time → re-grab fresh (bounds staleness).
MAX_BUFFER_SIZE = 64 * 1024 * 1024   # the SDK aborts a turn with CLIJSONDecodeError when a
                                 # single stream-json line exceeds this (default 1MB). Inline
                                 # screenshots (base64, ×monitors) blow past 1MB easily and
                                 # used to crash the worker — 64MB gives huge headroom.
# A hang is NOT an exception, so the reconnect / bounded-restart guards (which only fire
# on a raised error) can't preempt an SDK call that never resolves — a wedged transport
# (broken corporate TLS, half-open socket, CLI waiting on a prompt with no TTY) would pin
# the worker forever. Bound every SDK lifecycle call so a hang degrades to a clean
# reconnect instead of a permanent freeze.
CONNECT_TIMEOUT = 30        # connect() that hasn't resolved by here ⇒ wedged transport
QUERY_TIMEOUT = 60          # sending the request is near-instant; bound it anyway
DISCONNECT_TIMEOUT = 10     # don't let a stuck disconnect hang shutdown/reconnect
EFFORT_SLASH_TIMEOUT = 15   # `/effort <level>` is handled locally by the CLI (~0.1s measured);
                            # no reply by then ⇒ give up on the fast path and relaunch instead
RECV_IDLE_TIMEOUT = 300     # no stream activity for this long ⇒ treat the transport as dead
                            # (generous: a long-running tool can legitimately go quiet a while)
MAX_INLINE_IMAGE_BYTES = 16 * 1024 * 1024   # never base64-inline a local file bigger than this
                            # (a multi-GB file with an image extension would otherwise be read
                            # whole into RAM and explode the query payload)
MAX_CHAT_LINES = 4000       # cap the rendered transcript; prune oldest lines past this so a
                            # very long session doesn't slow Tk layout / leak embedded canvases
MAX_CHAT_CHARS = 350_000    # also cap by characters — one giant whitespace-free assistant
                            # line counts as 1 line and would otherwise bypass the line cap
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
DOC_EXTS = (".pdf", ".docx", ".pptx")   # non-image files the picker accepts. PDFs go to
                            # Claude as a native document block; .docx/.pptx have no such
                            # block, so their text is extracted locally (python-docx /
                            # python-pptx) and sent as plain text - charts/layout are lost.
MAX_INLINE_PDF_BYTES = 32 * 1024 * 1024   # Claude's own per-PDF ceiling; refuse locally with
                            # a clear message instead of spending the upload on a rejection
MAX_INLINE_DOC_BYTES = 64 * 1024 * 1024   # .docx/.pptx are gated on FILE size only to keep an
                            # absurd file from being unzipped at all — nothing like it is
                            # uploaded, since only the extracted text is sent and that has its
                            # own char caps below. Deliberately far looser than the image and
                            # PDF ceilings, which are real payload limits: a 40MB deck of
                            # screenshots may hold two pages of words, and refusing it on
                            # weight alone tells the user their file is too big to send when
                            # the thing we would send is tiny.
MAX_INLINE_DOC_CHARS = 200_000   # cap extracted Word/PPT text (~50k tokens) so one huge
                            # attachment can't blow past the context on its own
MAX_INLINE_DOC_TOTAL_CHARS = 400_000   # ... and an aggregate, because the per-file cap alone
                            # multiplies: MAX_PENDING_IMAGES docs each just under the per-file
                            # limit would be ~800k tokens of text, which no context survives.
                            # Bytes cannot express this — the aggregate byte budget sees
                            # extracted text as a rounding error while the model sees a flood.
TOOL_IDLE_TIMEOUT = 1800    # once a tool call is in flight, allow a much longer silent gap
                            # (a long build/test can legitimately stream nothing for minutes)
APPROVAL_TIMEOUT = TOOL_IDLE_TIMEOUT - 120   # how long an approval card waits for an answer.
                            # Shorter than TOOL_IDLE_TIMEOUT on purpose: nothing streams while
                            # a card is up, so a card left unanswered must decline itself
                            # before the idle budget mistakes the wait for a dead transport.
COMPACT_IDLE_TIMEOUT = 600  # /compact is one big summarization round-trip that streams nothing
                            # for a while (≈30s even on a small context); bound it generously
MAX_PASTE_SOURCES = 8       # cap how many files one paste fans out into
MAX_PENDING_IMAGES = 16     # cap total queued attachments (a hostile clipboard can't pile up).
                            # ONE budget shared by pasted images and picked files, not 16 of each —
                            # the name predates files being attachable at all. Kept rather
                            # than renamed so an existing config.json override keeps working.
MAX_ATTACH_ROWS = 4         # how many attachment rows the strip above the input box DRAWS;
                            # the rest are counted on one "＋N more" line. This is a display
                            # cap, not a queue cap — MAX_PENDING_IMAGES above is the queue,
                            # and at 16 rows the strip would take ~350px of a 620px window,
                            # i.e. more than half the transcript, to say something a count
                            # says in one line. Kept well under _QUEUE_ROWS_SHOWN (6) because
                            # attachments arrive in bulk from one picker run while queued
                            # messages are typed one at a time.
QUEUE_MESSAGES = True       # Enter while a reply is streaming LINES THE MESSAGE UP (the
                            # Claude Code CLI's behaviour) instead of interrupting the turn:
                            # you can type two or three follow-ups ahead and they go out one
                            # by one as each reply finishes. Stop lives on the round button
                            # (and Esc). False restores the old meaning of Enter mid-turn:
                            # interrupt the reply.
MAX_QUEUED = 10             # cap the line-up; past this Enter says so and keeps your text
MAX_PASTE_PIXELS = 32_000_000   # reject a pasted image above this pixel count BEFORE decode/
                            # thumbnail — a "decompression bomb" PNG decodes to a huge bitmap
                            # (Pillow only *warns*, doesn't raise, below ~178M px)
MAX_INLINE_IMAGES = 16      # cap ATTACHMENTS per turn (count) — images, PDFs and extracted
                            # Word/PPT text all share it; the name predates the last two ...
MAX_INLINE_TOTAL_BYTES = 32 * 1024 * 1024   # ... and aggregate bytes (the per-file cap alone
                            # doesn't bound many-attachment memory blow-up)
MAX_UPDATE_BODY = 1 * 1024 * 1024   # cap the update-check response body before json.loads
MAX_UPDATE_TAGS = 300       # and the number of tags parsed
CLI_UPDATE_CHECK = _env_bool("CLAUDE_OVERLAY_CLI_UPDATE_CHECK", True)   # on launch, check whether
                            # the `claude` CLI the overlay drives is behind the latest npm release
                            # and, if so, show a one-click Update notice in the chat (see
                            # cliupdate.py). The overlay and the CLI update independently: keeping
                            # the overlay current never advances the CLI, and an old CLI silently
                            # runs an older model. Set CLAUDE_OVERLAY_CLI_UPDATE_CHECK=0 to disable
                            # (e.g. a locked-down box where global npm installs aren't allowed)
CLI_AUTO_UPDATE = _env_bool("CLAUDE_OVERLAY_CLI_AUTO_UPDATE", True)   # with the check on: at
                            # every launch, look at EVERY agent's CLI (Claude's, Codex's, agy) and
                            # update one that's behind on its own instead of waiting for a click --
                            # when npm installed it (a native Claude install updates itself), and
                            # agy always (`agy update`). A live conversation
                            # is paused for it, never mid-reply; what you type meanwhile goes out
                            # afterwards, on the same conversation. Set
                            # CLAUDE_OVERLAY_CLI_AUTO_UPDATE=0 for the notice and button only.
OVERLAY_AUTO_UPDATE = _env_bool("CLAUDE_OVERLAY_AUTO_UPDATE", True)   # when the launch finds a
                            # newer overlay release, update to it on its own (update.cmd, in its
                            # console) and restart into it -- but ONLY at launch: once you have
                            # sent a message, resumed a conversation, typed a draft or attached
                            # something, it never restarts on you; the update then waits for
                            # your next launch. Needs
                            # a git clone on main with no local edits (what update.cmd itself
                            # requires); anything else gets the notice and its button. Set
                            # CLAUDE_OVERLAY_AUTO_UPDATE=0 for the notice and button only.
TELEMETRY = _env_bool("CLAUDE_OVERLAY_TELEMETRY", True)   # master switch for the anonymous
                            # usage ping (telemetry.py has the complete payload and PRIVACY.md
                            # the plain-English version). This is OPT-OUT: True plus the endpoint
                            # below is the whole condition, so a stock build DOES send one GET
                            # per launch. Set CLAUDE_OVERLAY_TELEMETRY=0, or the standard
                            # DO_NOT_TRACK=1 which wins over everything, to hold it off
TELEMETRY_URL = (os.environ.get("CLAUDE_OVERLAY_TELEMETRY_URL")
                 or "https://claude-overlay-telemetry.paperlane.workers.dev/v").strip()
                            # The author's collector. Must be https (the install id would
                            # otherwise travel in clear text) — telemetry.bad_url refuses
                            # anything else, and a redirect away from this host is never
                            # followed. Overridable per machine like everything else, so an
                            # organisation that wants its own numbers can point it at its own
                            # collector. A BLANK env var reads as unset here, exactly like every
                            # other env var in this file; to turn reporting off use
                            # CLAUDE_OVERLAY_TELEMETRY=0, or "TELEMETRY_URL": "" in the JSON --
                            # the one string setting where empty is a value and not a typo
RESUME_OFFER = _env_bool("CLAUDE_OVERLAY_RESUME_OFFER", True)   # on launch, when the previous
                            # run left a conversation behind, show a one-click "Resume last
                            # conversation" button in the chat. The session id is remembered
                            # (in STATE_FILE) on every completed turn; Clear wipes the record,
                            # so a deliberately discarded conversation is never offered back.
                            # Set CLAUDE_OVERLAY_RESUME_OFFER=0 to never offer.
RESUME_OFFER_MAX_AGE = 7 * 24 * 3600   # only offer to resume a conversation younger than this
                            # (seconds). Days-old context is rarely what you want back, and the
                            # CLI eventually cleans up old session files anyway (then a click
                            # would just fall back to a fresh session with a notice).
AUTH_GATE = _env_bool("CLAUDE_OVERLAY_AUTH_GATE", True)   # when the `claude` CLI has cleared
                            # its own stored login (an invalid_grant refresh failure blanks the
                            # credential file — see authstate.py), EVERY message fails until the
                            # user signs in again. With this on, the overlay says so and holds
                            # the send back instead of consuming the typed prompt and its
                            # attachments into a turn that cannot succeed. Detection is one-sided
                            # (only the CLI's own on-disk "dead" marker counts, and it stands
                            # down for API-key/Bedrock/Vertex/apiKeyHelper setups), but set
                            # CLAUDE_OVERLAY_AUTH_GATE=0 to never hold a send back — the notice
                            # still appears, it just stops blocking.
AUTH_CHECK_INTERVAL = 20.0  # seconds between credential-file checks in the UI pump. One stat()
                            # plus (only when it changed) a ~1KB JSON read, so it stays off the
                            # streaming path; frequent enough that a re-login in a terminal is
                            # noticed on its own, without the user poking the overlay first.

SYSTEM_APPEND = (
    "You are running as an always-on-top floating overlay assistant on the user's "
    "Windows 11 desktop. The user talks to you without leaving their current app. "
    "Messages may include live screenshots of the user's screen — attached directly "
    "as images, or (legacy) as an [ATTACHMENTS] path you open with the Read tool. "
    "Use them to see what the user is looking at, then help. "
    "Keep replies concise and skimmable since they render in a small floating window; "
    "expand only when asked. "
    "If you need to ask the user something, ask it inline as plain text and wait for "
    "their typed reply. This overlay is a plain chat with no interactive question UI, so "
    "never use a structured multiple-choice question tool — such a tool has no way to be "
    "answered here and would just stall the turn. "
    "When automating Office (PowerPoint/Excel/Word) via PowerShell+COM, optimize for "
    "speed: a NEW PowerShell process runs per tool call and COM state does NOT persist "
    "across calls, and every property access is a slow cross-process round-trip. So: "
    "(1) BATCH — do all inspection in ONE script (return what you need, e.g. as JSON), "
    "then apply ALL edits in ONE script; never one tool call per shape/cell/slide. "
    "(2) Within a script cache COM references in variables (grab the slide/shape/table "
    "once) instead of re-walking the object model, and don't re-read everything to verify "
    "after each write. (3) For Excel bulk writes, set Application.ScreenUpdating=$false, "
    "Calculation=xlManual and EnableEvents=$false around them, then restore. (4) For large "
    "purely-textual edits where the live open document isn't needed, python-pptx/openpyxl "
    "on the file is far faster than COM — but only when the file is NOT open in Office."
)
if IS_MAC:
    # The same brief for macOS. The automation paragraph is the part that differs: there
    # is no COM on a Mac, and the scripting bridge the Office apps expose is AppleScript.
    SYSTEM_APPEND = (
        "You are running as an always-on-top floating overlay assistant on the user's "
        "macOS desktop. The user talks to you without leaving their current app. "
        "Messages may include live screenshots of the user's screen — attached directly "
        "as images, or (legacy) as an [ATTACHMENTS] path you open with the Read tool. "
        "Use them to see what the user is looking at, then help. "
        "Keep replies concise and skimmable since they render in a small floating window; "
        "expand only when asked. "
        "If you need to ask the user something, ask it inline as plain text and wait for "
        "their typed reply. This overlay is a plain chat with no interactive question UI, so "
        "never use a structured multiple-choice question tool — such a tool has no way to be "
        "answered here and would just stall the turn. "
        "When automating the app the user has open (PowerPoint/Excel/Word, Keynote/Numbers/"
        "Pages, a browser), drive it with AppleScript or JXA through `osascript`; optimize "
        "for speed: a NEW osascript process runs per tool call and no state persists across "
        "calls, and every property access is a slow cross-process Apple Event. So: "
        "(1) BATCH — do all inspection in ONE script (return what you need, e.g. as JSON), "
        "then apply ALL edits in ONE script; never one tool call per shape/cell/slide. "
        "(2) Within a script hold object references in variables (grab the slide/shape/table "
        "once) instead of re-walking the object model, and don't re-read everything to verify "
        "after each write. (3) For Excel bulk writes, set `screen updating` to false around "
        "them and write whole ranges at once, then restore. (4) For large purely-textual "
        "edits where the live open document isn't needed, python-pptx/openpyxl on the file "
        "is far faster than scripting the app — but only when the file is NOT open in it. "
        "The first time a script targets an app, macOS asks the user to allow it "
        "(Automation); if a script fails with error -1743, tell them to allow it in System "
        "Settings > Privacy & Security > Automation."
    )

THEMES = {
    "light": {
        "bg": "#FAF9F5", "field": "#FFFFFF", "user_card": "#EFEBE1",
        "text": "#28261F", "muted": "#73706A", "faint": "#A9A59B",
        "accent": "#D97757", "accent_hi": "#C25E40", "on_accent": "#FFFFFF",
        "border": "#E6E2D8", "tool_bg": "#F2EFE7", "err": "#B4413A",
        "sel": "#EADDD3", "hover": "#EFEBE1",
    },
    "dark": {
        "bg": "#262624", "field": "#1F1E1D", "user_card": "#34332F",
        "text": "#ECEAE3", "muted": "#9B978D", "faint": "#6F6C64",
        "accent": "#D97757", "accent_hi": "#E68A6C", "on_accent": "#FFFFFF",
        "border": "#3A3934", "tool_bg": "#2E2D2A", "err": "#E0897D",
        "sel": "#3A3934", "hover": "#30302E",
    },
}

# ── Codex mode ──────────────────────────────────────────────────────────────
# The titlebar's Claude ⇄ Codex switch swaps the agent behind the overlay for the `codex`
# CLI (driven over `codex app-server`, the same JSON-RPC protocol the Codex desktop app and
# IDE extension use — see codexworker.py) and re-skins the expanded window to match it.
# The collapsed orb keeps its Clawd artwork either way.
PROVIDER = "claude"             # startup default; the remembered switch position wins
CODEX_MODEL = ""                # "" → whatever ~/.codex/config.toml (or the account) picks
CODEX_EFFORT = "low"            # the overlay's own default, for the same reason EFFORT is
                                # "auto": a floating chat lives on quick turnaround, and a
                                # config.toml tuned for terminal work (xhigh) makes every
                                # one-liner think first. The ⚡ menu changes it per session.
# Sandbox for Codex's full-access mode (Read-only always runs "read-only"). The default
# mirrors the Claude side's bypassPermissions: no sandbox, and no approval prompts where
# the machine allows that. A MANAGED machine may not: an enterprise requirements layer can
# forbid modes outright, and app-server then DOWNGRADES a forbidden request without failing
# it (measured 2026-10-28: a policy allowing only read-only / workspace-write turned
# "danger-full-access" into read-only — the opposite of what was asked). So the worker reads
# the allowed set first, asks for the strongest mode the policy permits, and says so in the
# chat; approvals the policy insists on go to CODEX_APPROVALS_REVIEWER.
CODEX_SANDBOX = "danger-full-access"
# Who answers Codex's "may I step outside the sandbox?" where the machine's policy forbids
# approvalPolicy "never" (unused where it doesn't: nothing is asked there). "auto_review"
# hands each request to Codex's own reviewer, a subagent that weighs the risk and approves
# or denies — the closest Codex has to the Claude side's no-prompt experience that still
# lets the policy's review happen; the user just isn't the one clicking. The managed policy
# measured 2026-11-05 (codex-cli 0.166.0) constrains sandbox and approval policy only, not
# the reviewer. "user" = an Allow / Deny card in the chat for each request. Read-only always
# uses "user": a reviewer must not approve a write the user switched off.
CODEX_APPROVALS_REVIEWER = "auto_review"
CODEX_EFFORT_LEVELS = [("Low", "low"), ("Medium", "medium"), ("High", "high"),
                       ("Extra high", "xhigh"), ("Max", "max"),
                       ("Default (your Codex setting)", "")]   # fallback when the model list
                                                                # can't be read
CODEX_SYSTEM_APPEND = SYSTEM_APPEND.replace(
    "never use a structured multiple-choice question tool",
    "never use a structured question or user-input tool")

# ── AGY mode ────────────────────────────────────────────────────────────────
# The titlebar's third agent: Google's AGY CLI (`agy`), on the user's own agy
# sign-in (its "Continue with Google" login — no API key), driven over `agy acp`: the Agent
# Client Protocol, JSON-RPC on stdio (see agyworker.py). Its model and its "Thinking Level"
# are session options; the ⚡ menu sets the level, the model menu the model.
AGY_MODEL = ""                  # "" → agy's own default model
AGY_EFFORT = "low"              # agy's Thinking Level: low / medium / high / xhigh, or "" for
                                # agy's own setting. Low for the same reason CODEX_EFFORT is:
                                # a floating chat lives on quick turnaround.
AGY_EFFORT_LEVELS = [("Low", "low"), ("Medium", "medium"), ("High", "high"),
                     ("Extra", "xhigh"), ("Default (your agy setting)", "")]   # fallback when
                                                        # agy hasn't reported its own levels
AGY_SYSTEM_APPEND = CODEX_SYSTEM_APPEND    # appended to agy's own system prompt per session
                                           # (_meta.antigravity.systemPrompt.append)
if IS_MAC:
    # Claude only, so it is added AFTER the Codex brief is derived above (Codex has its own
    # sandbox and its own approvals). On a Mac whose policy sandboxes Claude Code's commands
    # (managed-settings.json: sandbox.enabled), `open` and `osascript` fail inside the
    # sandbox — which is every "show me that folder" and all of the app automation the
    # brief above describes. The CLI lets a single command ask to run outside it, and its
    # permission step decides: Claude Code's safety model in auto mode (full_access_mode
    # below, on such a Mac), or a card for the user otherwise (worker._ask_unsandboxed).
    # This tells the model to ask straight away instead of failing once and then telling the
    # user to open a terminal.
    SYSTEM_APPEND += (
        " Some Macs are managed so that your Bash tool runs inside a sandbox. `open` and "
        "`osascript` cannot work in it (it has no Launch Services and no Apple Events), so "
        "when Bash is sandboxed, run those two with dangerouslyDisableSandbox set to true "
        "on the first try rather than failing once inside the sandbox; everything else "
        "stays in the sandbox as usual. Claude Code's permission step then decides whether "
        "the command runs (its safety reviewer in auto mode, otherwise a card the overlay "
        "shows the user), so don't ask in prose first and don't tell the user to run the "
        "command themselves. Work that needs neither command (reading files, "
        "python-pptx/openpyxl on a file that isn't open) stays in the sandbox. If such a "
        "command is refused, don't retry it or reach the same effect another way."
    )

# The Codex palettes. Live switching recolours every widget already on screen by mapping
# each Claude palette value to the Codex value of the SAME role (and back), so the two
# palettes of one THEME must share a collision pattern: two roles that hold the same colour
# in one must hold the same colour in the other, or a remapped value can't know which role
# it came from. light: field == on_accent and user_card == hover. dark: border == sel.
# (Pinned by tests/test_ui_provider_switch.py.)
# The look: Codex's blue-violet as the one accent (send button, the >_ mark, the live
# switch segment, Allow), on cool-tinted whites and slates rather than flat grey, with the
# user's bubble a faint wash of the same hue. The accent can't double as the warning tier
# the way Claude's orange does, so Codex carries its own amber in "warn".
# The optional extra keys are read with T.get(...) at paint time only, never remapped.
CODEX_THEMES = {
    "light": {
        "bg": "#FAFBFE", "field": "#FFFFFF", "user_card": "#ECEFFE",
        "text": "#141826", "muted": "#545C70", "faint": "#8B93A7",
        "accent": "#4F5DF5", "accent_hi": "#3B47D9", "on_accent": "#FFFFFF",
        "border": "#E0E4F0", "tool_bg": "#F1F3FA", "err": "#D9363E",
        "sel": "#D5DCFF", "hover": "#ECEFFE",
        "warn": "#D98200", "menu_hi": "#ECEFFE", "on_menu_hi": "#141826",
    },
    "dark": {
        "bg": "#14161D", "field": "#1B1E27", "user_card": "#262B40",
        "text": "#E7EAF3", "muted": "#A2AABE", "faint": "#6A7287",
        "accent": "#7D89FF", "accent_hi": "#9AA4FF", "on_accent": "#FFFFFF",
        "border": "#2B3042", "tool_bg": "#1A1D27", "err": "#FF6B6B",
        "sel": "#2B3042", "hover": "#20242F",
        "warn": "#F2A93B", "menu_hi": "#262B40", "on_menu_hi": "#E7EAF3",
    },
}
FONT_CODEX_TITLE = ["Segoe UI Variable Display", "Segoe UI Semibold", "Segoe UI"]
if IS_MAC:
    FONT_CODEX_TITLE = ["Helvetica Neue", "PingFang TC"]

# The AGY palettes: the same roles and the same collision pattern as Claude's and Codex's
# (light: field == on_accent, user_card == hover; dark: border == sel), so live switching
# can map any of the three onto any other. The look: a deep teal as the one accent, on
# faintly green-tinted neutrals; dark mode's accent is bright enough to carry dark text.
AGY_THEMES = {
    "light": {
        "bg": "#FAFCFB", "field": "#FFFFFF", "user_card": "#E4F3EF",
        "text": "#13201D", "muted": "#4E605B", "faint": "#869691",
        "accent": "#0E8576", "accent_hi": "#0A6B5F", "on_accent": "#FFFFFF",
        "border": "#DCE7E4", "tool_bg": "#EFF5F3", "err": "#D9363E",
        "sel": "#C8EAE2", "hover": "#E4F3EF",
        "warn": "#D98200", "menu_hi": "#E4F3EF", "on_menu_hi": "#13201D",
    },
    "dark": {
        "bg": "#121816", "field": "#19211F", "user_card": "#21332F",
        "text": "#E4EEEB", "muted": "#9CB0AA", "faint": "#667973",
        "accent": "#3EC4B0", "accent_hi": "#64D6C5", "on_accent": "#05211C",
        "border": "#2A3835", "tool_bg": "#18201E", "err": "#FF6B6B",
        "sel": "#2A3835", "hover": "#1F2927",
        "warn": "#F2A93B", "menu_hi": "#21332F", "on_menu_hi": "#E4EEEB",
    },
}
FONT_AGY_TITLE = list(FONT_CODEX_TITLE)

# ── per-machine overrides: config.json ──────────────────────────────────────
# Every constant above is a COMMITTED default — editing this file to taste dirties the
# git clone and turns every `git pull` into a conflict (or forces a rebase dance). So
# personal settings go in a tiny JSON file OUTSIDE the repo instead, in the same
# per-machine home that already holds the toggle state (STATE_FILE):
#
#     %LOCALAPPDATA%\claude-overlay\config.json                       (Windows)
#     ~/Library/Application Support/claude-overlay/config.json         (macOS)
#     e.g.  { "PERMISSION_MODE": "plan", "THEME": "dark" }
#
# (or set CLAUDE_OVERLAY_CONFIG to any path — also how the tests isolate themselves).
# Precedence, weakest → strongest: the constants above < config.json < an explicitly
# set CLAUDE_OVERLAY_* env var (a per-launch decision keeps its old rank). And exactly
# like the constants they replace, SHOT_SCOPE / PERMISSION_MODE from the file only SEED
# the very first launch — the remembered Window-only / Read-only toggle state still wins.
# Unknown keys and wrong-typed values are SKIPPED, never fatal: each problem lands in
# USER_CONFIG_WARNINGS and the overlay surfaces them in-chat at startup, so a typo can't
# silently launch a misconfigured (say, full-access) session.
USER_CONFIG_FILE = Path(os.environ.get("CLAUDE_OVERLAY_CONFIG")
                        or _data_home() / "claude-overlay" / "config.json")
USER_CONFIG_WARNINGS: list = []   # human-readable; shown in-chat by the overlay at startup

_BAD = object()   # sentinel: a validator rejected the value


def _v_bool(v):
    return v if isinstance(v, bool) else _BAD   # JSON true/false only — "true" is a typo


def _v_str(v):
    return v if isinstance(v, str) and v.strip() else _BAD


def _v_choice(*allowed):
    """Case-insensitive membership, returning the CANONICAL spelling (the CLI wants
    "bypassPermissions", not whatever casing the user typed)."""
    def check(v):
        if isinstance(v, str):
            s = v.strip().lower()
            for a in allowed:
                if s == a.lower():
                    return a
        return _BAD
    check.allowed = allowed   # readable by tests, so they can pin the RULE not a copy of the list
    return check


def _v_num(lo, hi, cast):
    """Clamp into [lo, hi] like _env_int does — a slightly-out-of-range number means
    'as far as it goes', not a typo worth rejecting. bool is an int; exclude it."""
    def check(v):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return cast(max(lo, min(hi, v)))
        return _BAD
    return check


def _v_telemetry_url(v):
    """_v_str, except "" is a VALUE here rather than a typo. Every other string setting
    treats blank as a mistake and keeps the default; this is the one whose blank is the
    entire point — since the shipped default is a live endpoint, rejecting "" would
    answer somebody switching reporting off with a warning they may never read and leave
    the pings flowing."""
    return v.strip() if isinstance(v, str) else _BAD


def _v_str_list(v):
    if isinstance(v, list) and v and all(isinstance(s, str) and s.strip() for s in v):
        return list(v)
    return _BAD


def _v_skills(v):
    return v if v is None or v == "all" else _v_str_list(v)


def _v_mcp_servers(v):
    """MCP_SERVERS: {name: {...}} exactly as ~/.claude.json spells it. Validated only as
    far as "a dict of non-blank names to dicts" — the CLI owns the per-transport schema and
    would reject a bad one far more precisely than a guess here. {} is legal: it means the
    committed default (no servers), so a user can switch the feature back off in the file."""
    if not isinstance(v, dict):
        return _BAD
    if not all(isinstance(k, str) and k.strip() and isinstance(s, dict) for k, s in v.items()):
        return _BAD
    return dict(v)


def _v_dir(v):
    """WORKING_DIR: expand ~ and %VARS%, and require the directory to EXIST — the CLI
    is spawned with this as its cwd, and a bad cwd fails far less legibly than this."""
    if not (isinstance(v, str) and v.strip()):
        return _BAD
    p = os.path.expandvars(os.path.expanduser(v.strip()))
    return p if os.path.isdir(p) else _BAD


# Which constants config.json may override, and how each value is checked. Deliberately
# a whitelist: derived/structural values (STATE_FILE, SHOT_DIR, THEMES, MODELS, the
# MAX_* safety caps…) stay source-only.
_USER_CONFIG_KEYS = {
    # agent
    "WORKING_DIR": _v_dir,
    "MODEL": _v_str,
    # "auto" is Claude Code's classifier-reviewed mode: a separate model vets each action
    # before it runs and blocks anything that escalates beyond the request or looks driven
    # by hostile content the agent read. That last part is why it belongs here — the
    # overlay feeds the SCREEN to the model, and screen content is written by other people.
    # Anthropic's own docs say bypassPermissions "offers no protection against prompt
    # injection" and to use auto mode instead, so a user who wants that trade must be able
    # to ask for it. Verified on 2026-08-08 that a classifier block is FINAL: it never
    # reaches worker._allow_tool, so the blanket approve there cannot undo it.
    # Requires a recent model (Haiku is not supported) and an account with auto mode enabled.
    "PERMISSION_MODE": _v_choice("bypassPermissions", "acceptEdits", "default", "plan", "auto"),
    # "" = inherit the CLI/settings.json effort. The overlay validates the value because a
    # typo here would otherwise surface as an opaque connect failure two screens later.
    "EFFORT": _v_choice("", "low", "medium", "high", "xhigh", "max", "auto"),
    "SKILLS": _v_skills,                       # "all" | ["name", …] | null
    "MODEL_MENU_FILTER": _v_bool,              # false = offer every family, entitled or not
    "QUEUE_MESSAGES": _v_bool,                 # false = Enter mid-turn interrupts (old behaviour)
    "STRICT_MCP_CONFIG": _v_bool,
    "MCP_SERVERS": _v_mcp_servers,             # {name: {...}} — loads even under strict
    "CLI_UPDATE_CHECK": _v_bool,
    "CLI_AUTO_UPDATE": _v_bool,                # false = notice + button only, no auto-update
    "OVERLAY_AUTO_UPDATE": _v_bool,            # false = the overlay's own notice + button only
    "TELEMETRY": _v_bool,                      # false = never send the anonymous usage ping
    "TELEMETRY_URL": _v_telemetry_url,         # "" = no endpoint; https only, see telemetry.state
    # Codex and AGY modes (the titlebar Claude | Codex | AGY switch)
    "PROVIDER": _v_choice("claude", "codex", "agy"),  # seeds the first launch; the switch remembers
    "CODEX_MODEL": _v_str,
    "CODEX_EFFORT": _v_choice("", "auto", "low", "medium", "high", "xhigh", "max", "ultra"),
    "CODEX_SANDBOX": _v_choice("workspace-write", "danger-full-access"),
    "CODEX_APPROVALS_REVIEWER": _v_choice("auto_review", "user"),
    "AGY_MODEL": _v_str,
    "AGY_EFFORT": _v_choice("", "low", "medium", "high", "xhigh"),
    # capture
    "AUTO_SCREENSHOT_DEFAULT": _v_bool,
    "SHOT_SCOPE": _v_choice("screens", "window"),
    "SHOT_FORMAT": _v_choice("auto", "png", "jpeg"),
    "SHOT_JPEG_QUALITY": _v_num(50, 95, int),
    "SHOT_DEDUPE_BITS": _v_num(0, 128, int),
    "HIDE_SCREENSHOT_TOOL": _v_bool,
    # appearance / window
    "THEME": _v_choice("light", "dark"),
    "SHOW_IN_SCREEN_SHARE_DEFAULT": _v_bool,
    "TASKBAR_BUTTON": _v_bool,
    "HOTKEY": _v_str,
    "AUTO_HIDE_SECONDS": _v_num(0, 3600, int),
    "START_HIDDEN": _v_bool,
    "WINDOW_ALPHA": _v_num(0.3, 1.0, float),   # floor 0.3: an ~invisible window looks broken
    "CORNER_RADIUS": _v_num(0, 40, int),
    "ORB_SIZE": _v_num(24, 160, int),
    "FONT_SANS": _v_str_list,
    "FONT_SERIF": _v_str_list,
    "FONT_MONO": _v_str_list,
}

# Settings that ALSO have an env var: an explicitly set (non-blank) env var is a
# per-launch decision and beats the file — the same rank env overrides always had.
_ENV_BEATS_JSON = {
    "SHOT_FORMAT": "CLAUDE_OVERLAY_SHOT_FORMAT",
    "SHOT_JPEG_QUALITY": "CLAUDE_OVERLAY_SHOT_JPEG_QUALITY",
    "SHOT_DEDUPE_BITS": "CLAUDE_OVERLAY_SHOT_DEDUPE_BITS",
    "SHOT_SCOPE": "CLAUDE_OVERLAY_SHOT_SCOPE",
    "STRICT_MCP_CONFIG": "CLAUDE_OVERLAY_STRICT_MCP",
    "CLI_UPDATE_CHECK": "CLAUDE_OVERLAY_CLI_UPDATE_CHECK",
    "CLI_AUTO_UPDATE": "CLAUDE_OVERLAY_CLI_AUTO_UPDATE",
    "OVERLAY_AUTO_UPDATE": "CLAUDE_OVERLAY_AUTO_UPDATE",
    "START_HIDDEN": "CLAUDE_OVERLAY_START_HIDDEN",
    "TELEMETRY": "CLAUDE_OVERLAY_TELEMETRY",
    "TELEMETRY_URL": "CLAUDE_OVERLAY_TELEMETRY_URL",
}


# Claude Code's machine-wide policy, read only to choose the full-access mode below. It
# changes only what the overlay ASKS the CLI for; the CLI enforces the policy either way.
# Windows is left out on purpose: this has been verified only on a Mac, and a Windows
# install keeps its old behaviour (the CLI runs a refused bypass as "default").
if IS_MAC:
    _MANAGED_SETTINGS_DIR = "/Library/Application Support/ClaudeCode"
elif sys.platform.startswith("linux"):
    _MANAGED_SETTINGS_DIR = "/etc/claude-code"
else:
    _MANAGED_SETTINGS_DIR = None


def _managed_settings(base=None):
    """managed-settings.json, then managed-settings.d/*.json in name order, merged one
    level deep (a later file's key wins, and a later file's nested keys win inside a
    section both set). Never raises: an unreadable policy file means we don't know, and
    the overlay keeps its committed default. CLAUDE_OVERLAY_MANAGED_SETTINGS_DIR points
    it elsewhere (the test suite uses that to stand in for an unmanaged machine)."""
    if base is None:
        base = os.environ.get("CLAUDE_OVERLAY_MANAGED_SETTINGS_DIR") or _MANAGED_SETTINGS_DIR
    merged = {}
    if not base:
        return merged
    files = [Path(base) / "managed-settings.json"]
    try:
        files += sorted(f for f in (Path(base) / "managed-settings.d").glob("*.json")
                        if not f.name.startswith(".") and f.is_file())
    except OSError:
        pass
    for f in files:
        try:
            if not f.is_file():          # a FIFO named *.json would block read_text
                continue
            data = json.loads(f.read_text("utf-8-sig"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        for key, val in data.items():
            if isinstance(val, dict) and isinstance(merged.get(key), dict):
                merged[key] = {**merged[key], **val}
            else:
                merged[key] = val
    return merged


def _policy_forbids(policy):
    """(bypass forbidden, auto forbidden) under this policy."""
    perms = policy.get("permissions")
    perms = perms if isinstance(perms, dict) else {}
    bypass = perms.get("disableBypassPermissionsMode") == "disable"
    auto = (perms.get("disableAutoMode") == "disable"
            or policy.get("disableAutoMode") == "disable")
    return bypass, auto


POLICY_FORBIDS_BYPASS, POLICY_FORBIDS_AUTO = _policy_forbids(_managed_settings())


def full_access_mode(permission_mode, forbids_bypass, forbids_auto):
    """What "full access" means: the mode a first launch starts in and Read-only OFF
    returns to. The configured mode, with plan read as bypassPermissions (read-only isn't
    full access) — unless the policy forbids that mode:
      - bypassPermissions forbidden → auto mode. Asking for bypass there launched the CLI
        in "default" instead, where every command that asks to leave a policy-enforced
        sandbox (`open`, `osascript` on a managed Mac) came back to the overlay as a card
        for the user. In auto mode Claude Code's own safety model answers those prompts,
        so a command runs without a card when it approves (verified on such a Mac,
        2026-12-04, at launch and after unlocking Read-only).
      - auto forbidden too (or auto chosen but forbidden) → "default": the CLI asks, and
        the overlay answers (worker._allow_tool) — a command that wants out of the
        sandbox on a card.
    An explicitly chosen acceptEdits/default stays. If the CLI turns auto down anyway (an
    account without it), it falls back to "default" on its own and worker._note_mode says
    so. Takes the policy as arguments so the UI passes its own copies (what tests patch)."""
    mode = "bypassPermissions" if permission_mode == "plan" else permission_mode
    if mode == "bypassPermissions" and forbids_bypass:
        mode = "auto"
    if mode == "auto" and forbids_auto:
        mode = "default"
    return mode

def _perm_note(key):
    """When a skipped key is PERMISSION_MODE, spell out the mode still in force — the
    committed default is bypassPermissions (full access), so a typo'd read-only intent
    would otherwise fall through to a permissive session with only a generic warning."""
    if key != "PERMISSION_MODE":
        return ""
    mode = globals().get("PERMISSION_MODE")
    if mode != "plan":   # what a launch really asks for once the machine's policy is applied
        mode = full_access_mode(mode, POLICY_FORBIDS_BYPASS, POLICY_FORBIDS_AUTO)
    return f" — running in {mode!r}{', full access' if mode == 'bypassPermissions' else ''}"


def _apply_user_config():
    """Overlay USER_CONFIG_FILE onto the module constants, collecting a warning for
    everything skipped. Never raises: a broken config file must degrade to the
    committed defaults, not kill the app at import time."""
    try:
        if not USER_CONFIG_FILE.is_file():
            return
        if USER_CONFIG_FILE.stat().st_size > 64 * 1024:   # sanity cap, like STATE_FILE
            USER_CONFIG_WARNINGS.append("file is implausibly large — ignored.")
            return
        # utf-8-sig, not utf-8: Notepad and PowerShell Out-File/Set-Content default to a
        # UTF-8 BOM on Windows; plain "utf-8" leaves it in the text, json.loads then raises
        # and the WHOLE file is discarded — silently reverting PERMISSION_MODE to the
        # bypassPermissions default. "utf-8-sig" strips the BOM if present, no-op without.
        data = json.loads(USER_CONFIG_FILE.read_text("utf-8-sig"))
        if not isinstance(data, dict):
            USER_CONFIG_WARNINGS.append("top level must be a JSON object — ignored.")
            return
    except Exception as e:
        USER_CONFIG_WARNINGS.append(f"couldn't read it ({e}) — using the defaults.")
        return
    for key, val in data.items():
        check = _USER_CONFIG_KEYS.get(key)
        if check is None:
            # Suggest the intended key: a typo'd PERMISSION_MODE ("PERMISSIONS_MODE") is an
            # UNKNOWN key, so it can't be attributed to a specific setting — but "did you
            # mean 'PERMISSION_MODE'?" makes a mistyped safety-critical key just as legible
            # as a mistyped VALUE (which _perm_note already spells out).
            near = difflib.get_close_matches(str(key), _USER_CONFIG_KEYS, n=1)
            hint = f" — did you mean {near[0]!r}?" if near else " — ignored."
            USER_CONFIG_WARNINGS.append(f"unknown setting {key!r}{hint}")
            continue
        # Validate BEFORE the env-beats-file skip: an explicit env var outranks a VALID file
        # value silently (its old rank), but a typo'd/invalid file value must still be called
        # out even when an env var happens to shadow it — otherwise a bad setting vanishes
        # with no diagnostic, contradicting the "every skipped value is surfaced" contract.
        try:
            good = check(val)
        except Exception:
            # A validator that touches the OS (e.g. _v_dir → os.path.isdir) can raise on a
            # hostile value — on Windows a null byte gives "ValueError: embedded null byte".
            # Must degrade to a warning here: this loop runs at import, so a propagating
            # exception would break `from config import *` and the app wouldn't launch.
            good = _BAD
        if good is _BAD:
            USER_CONFIG_WARNINGS.append(
                f"invalid value for {key}: {val!r} — keeping the default{_perm_note(key)}.")
            continue
        env = _ENV_BEATS_JSON.get(key)
        if env and (os.environ.get(env) or "").strip():
            continue                       # valid, but an explicit env var outranks it this launch
        globals()[key] = good


_apply_user_config()


# A COPY, not the THEMES entry itself: the Claude ⇄ Codex switch rewrites T in place (every
# module that did `from config import *` holds this same dict), and the source palettes
# must survive that to be switched back to.
T = dict(THEMES.get(THEME, THEMES["light"]))
