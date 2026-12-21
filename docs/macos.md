# macOS guide

[← Back to the README](../README.md)

The same overlay, feature for feature — the window, the screenshots, Codex and AGY modes,
the collapsed Clawd, updates. It is the same code: only the layer that talks to the operating
system differs (`macutils.py` on a Mac, `win32utils.py` on Windows).

## Install

You need the same things as on Windows — the `claude` CLI, logged in, and Python 3.10+ —
and **`setup.command`** gets all of them for you:

```
git clone https://github.com/shengyanlin/claude-overlay.git
```

then double-click **`setup.command`** in the folder. It:

- builds the app's own Python environment in `.venv`. The Python that comes with macOS
  (`/usr/bin/python3`) is too old to run the overlay, so if no suitable one is installed
  it offers to install Python into your user folder — no admin password;
- installs the `claude` CLI if it's missing (`curl -fsSL https://claude.ai/install.sh | bash`)
  and offers to log you in;
- offers Codex mode (the `codex` CLI), exactly as on Windows;
- offers AGY mode (the `agy` CLI, Google's AGY agent, about 300 MB): `install-agy.sh`
  downloads it from Google, checks it against the published checksum **and** Google's code
  signature, puts it in `~/.local/bin` without editing your shell profile, and offers
  `agy login`;
- installs the Python packages and builds **`Claude Overlay.app`** in the folder.

Start it by double-clicking **`Claude Overlay.app`** (drag it to the Dock or to
Applications if you like — it points back at this folder, so leave the folder where it
is), or **`Start Claude Overlay.command`**. **`Create Desktop Shortcut.command`** puts a
copy of the app on your Desktop.

> Downloaded the ZIP instead of cloning? macOS marks downloaded scripts as untrusted: the
> first time, right-click `setup.command` → **Open** → **Open**, rather than
> double-clicking it.

## The two permissions macOS asks for

- **Screen Recording** — how Claude sees your screen. The first launch says so in the
  chat and macOS shows its prompt; allow **Claude Overlay** (or **Terminal**, if you
  started it from a `.command` file) in **System Settings › Privacy & Security › Screen &
  System Audio Recording**, then start the overlay again. Until then no screenshot is
  sent at all: without the permission macOS hands back a picture of your wallpaper, and a
  wrong picture is worse than none.
- **Automation** — only if you ask Claude to *change* something in an app you have open
  (fix a slide, fill a cell). macOS asks once per app the first time; say yes there, or
  later in **Privacy & Security › Automation**.

**On a managed Mac** (one whose `managed-settings.json` turns on Claude Code's sandbox),
Claude's commands run inside that sandbox, and two of them cannot work there: `open`
(show a folder, open a file) and `osascript` (change something in the app you have open).
Claude asks to run those outside the sandbox. When the policy also turns
`bypassPermissions` off, the overlay runs in **auto mode**: Claude Code's safety model
reviews each such request and the command runs when it approves, with nothing for you to
click. Where auto mode isn't available (or you chose `default` in
`config.json`), the request comes to you as a card in the chat with the exact command —
**Allow** runs it, **Deny** doesn't. Claude is told to keep everything else in the
sandbox, where it asks nothing.

macOS remembers these for the exact `Claude Overlay.app` it granted them to. Updates leave
that launcher untouched unless it has to change (it only points at this folder; the app's
code is not inside it), so the permissions carry over. Moving the folder, or deleting and
rebuilding the launcher, makes it a new app to macOS, and it asks once more.

## What's different on a Mac

| | Windows | macOS |
|---|---|---|
| Show / hide hotkey (`HOTKEY`) | `Ctrl+Alt+Space` | `⌥⇧Space` — macOS keeps `⌃⌥Space` for switching input sources |
| Bring it back when it's behind | the taskbar button | the overlay's icon in the **Dock**: Clawd, or the Codex / AGY logo in those modes (`TASKBAR_BUTTON` turns it off) |
| Dock / taskbar | a taskbar button | a Dock icon; the window follows you across Spaces and floats over **full-screen** apps on a second display (not yet on the main display) |
| Zoom, paste, copy | `Ctrl` `+`/`−`/`0`, `Ctrl+V`, `Ctrl+C` | `⌘` `+`/`−`/`0`, `⌘V`, `⌘C` (the `Ctrl` ones work too) |
| Quit | **✕** | **✕** or `⌘Q` |
| Scroll | mouse wheel | mouse wheel or two fingers on the trackpad |
| Hidden from screen shares (**Shareable** off) | Windows leaves the window out of what its capture APIs return (display affinity) | **best effort**: the window is marked non-shareable, which current macOS honours (checked on macOS 26) but Apple doesn't guarantee. The overlay tests it on first use and tells you if your Mac ignores it — check your share's preview before relying on it. Claude's own screenshots leave the overlay out either way |
| Editing the app you have open | PowerShell + COM | AppleScript (`osascript`) |
| `config.json`, `state.json`, `crash.log` | `%LOCALAPPDATA%\claude-overlay\` | `~/Library/Application Support/claude-overlay/` |
| Setup · update · diagnose | `setup.cmd` · `update.cmd` · `Diagnose.cmd` | `setup.command` · `update.command` · `Diagnose.command` |
| Set up Codex by hand | `install-codex.cmd` | `install-codex.sh` |
| Set up AGY by hand | `install-agy.cmd` | `install-agy.sh` |
| The stored login the allowance ring reads | `~/.claude/.credentials.json` | the same record in your login keychain, where the CLI keeps it on a Mac |

Everything else — the [controls](controls.md), the [`config.json` settings](configuration.md),
[updating](updating.md), the [security note](security-note.md) — applies to both. Tested on macOS 26 (Apple silicon);
it needs macOS 11 or later.
