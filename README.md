# Claude Overlay

<p align="center">
  <img src="https://img.shields.io/badge/agents-Claude%20Code%20%C2%B7%20Codex%20%C2%B7%20AGY-D97757" alt="Agents: Claude Code · Codex · AGY">
  <img src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011%20%C2%B7%20macOS-0078D6" alt="Platform: Windows 10 | 11 · macOS">
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB" alt="Python 3.10+">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-3DA639" alt="License: MIT"></a>
  <a href="https://github.com/shengyanlin/claude-overlay/stargazers"><img src="https://img.shields.io/github/stars/shengyanlin/claude-overlay?style=social" alt="GitHub stars"></a>
  <a href="https://github.com/hesreallyhim/awesome-claude-code"><img src="https://awesome.re/mentioned-badge-flat.svg" alt="Mentioned in Awesome Claude Code"></a>
</p>

> ### One floating window for Claude Code, Codex or AGY that sees your screen and works in the app you're in.

<p align="center"><sub><b>Windows 10 / 11</b> and <b>macOS</b> · runs on your own Claude, ChatGPT or Google sign-in · no API key</sub></p>

https://github.com/user-attachments/assets/f47fb39d-68f5-42ba-b2be-5442812838d8

**Claude Overlay** is a small always-on-top chat window that floats over whatever you're
doing. Ask a question and the agent looks at your **real screen** to answer: no
copy-pasting error messages, no describing what you're staring at, no alt-tabbing. It
runs a full coding agent, so it can also *act*: edit the slide, document or spreadsheet
you have open, change files, run commands.

Behind the window is the agent you already use, picked with one switch in the title bar:

| Agent | Made by | Runs on |
|---|---|---|
| **Claude Code** | Anthropic | your `claude` CLI and your Claude plan |
| **Codex** | OpenAI | your `codex` CLI and your `codex login` |
| **AGY** | Google | your `agy` CLI and your Google sign-in |

The overlay starts the CLI you have installed and uses its login, so there is **no API
key and nothing extra to pay**. You need one of the three; add the others whenever you
like. (It began as a Claude Code window, which is where the name comes from.)

> ⭐ **If a screen-aware agent that floats over your work sounds useful, star the repo.** It helps other people find it.

## What it does

- 👁️ **Sees what you see.** Every message carries a fresh screenshot of each monitor (or
  only the active window, if you prefer). Just ask *"what's wrong here?"*
- ✍️ **Acts on what's open.** Ask it to fix the typo on the current slide or build a model
  in the open spreadsheet. No file path needed.
- 🔀 **Switches agents in place.** Claude, Codex and AGY each bring their own models,
  effort levels, allowance gauge and past conversations. The window takes on each one's
  colors and logo, and the switch is remembered for the next launch.
- 🪟 **Stays out of your way.** Frameless and always on top; collapses to a small icon of
  the active agent, which shows a ✓ when a reply finishes.
- 🖼️ **Images and files.** Paste an image, or attach a PDF, Word or PowerPoint file.
- 🔁 **Conversations survive restarts.** Reopen it and resume where you left off.
- 🏷️ **Run several at once.** Name each overlay for the task it's on.

<p align="center">
  <img src="docs/demo-edit.gif" alt="With a PowerPoint deck open, the overlay is asked to fix a typo in the title and shorten the subtitle, and the slide text changes in place" width="660">
  <br><em>Ask it to fix the open slide: it edits the deck you already have open.</em>
</p>

More examples: **[what a floating overlay is good for](docs/use-cases.md)**.

## Install

You need an account for at least one of the three agents. The setup script installs
everything else it finds missing: Python, the `claude` CLI, and, if you want them, the
`codex` and `agy` CLIs. Each one offers to sign you in.

**1. Get the folder**

```
git clone https://github.com/shengyanlin/claude-overlay.git
```

(or download the ZIP from the green **Code** button and unzip it)

**2. Set it up and start it**

| | Windows | macOS |
|---|---|---|
| Set up (once) | double-click **`setup.cmd`** | double-click **`setup.command`** |
| Start | double-click **`Start Claude Overlay.cmd`** | double-click **`Claude Overlay.app`** |
| First launch | — | allow **Screen Recording** when macOS asks, then start it again |

That's it: pick your agent in the title bar, type a question and press **Enter**.

Full walkthroughs, installing by hand, and locked-down work laptops:
**[Windows guide](docs/windows.md)** · **[macOS guide](docs/macos.md)**

## Use

| To | Do this |
|---|---|
| Send a message | `Enter` (`Shift+Enter` for a new line) |
| Switch between Claude, Codex and AGY | the **Claude \| Codex \| AGY** switch in the title bar (it switches an empty conversation, so **Clear** first) |
| Show or hide the overlay from anywhere | `Ctrl+Alt+Space` on Windows, `⌥⇧Space` on a Mac |
| Stop a reply | `Esc`, or the **■** button |
| Collapse to the icon / expand again | **–** / click the icon |
| Turn the automatic screenshot on or off | **◉ Auto-shot** |
| Paste an image | `Ctrl+V` (`⌘V` on a Mac) |
| Attach a file, capture only the active window, go read-only | the **⚙** menu |
| Switch model, or how hard it thinks | click the status line at the bottom |
| Start a new conversation | **Clear** |
| Move / resize | drag the title bar / drag any edge |

Everything else: **[all controls](docs/controls.md)**.

## Update

Installed with `git clone`? The overlay updates itself when you open it, and checks the
agent CLIs too: one that has fallen behind is updated for you. To update the overlay by
hand, double-click **`update.cmd`** (Windows) or **`update.command`** (macOS).
Details: **[updating](docs/updating.md)**.

## Settings

Put the settings you want to change in a small `config.json`, which survives updates:

| Windows | macOS |
|---|---|
| `%LOCALAPPDATA%\claude-overlay\config.json` | `~/Library/Application Support/claude-overlay/config.json` |

```json
{
  "PROVIDER": "codex",
  "PERMISSION_MODE": "plan",
  "THEME": "dark"
}
```

`PROVIDER` (`claude`, `codex` or `agy`) is the agent the very first launch opens in; after
that the title-bar switch is remembered.
Every setting and what it does: **[configuration](docs/configuration.md)**.

## Something not working?

Double-click **`Diagnose.cmd`** (Windows) or **`Diagnose.command`** (macOS). It checks the
install and copies a report to your clipboard, ready to paste into an issue.
Common problems and fixes: **[troubleshooting](docs/troubleshooting.md)**.

## ⚠️ Security note

By default the overlay gives the agent **full access**: it can edit files and run commands
**without asking**, and it can see your screen. That is what lets it change the document
you have open, and it also means it can change things you didn't intend. To make it look
and answer but change nothing, turn on **⚙ → Read-only**; to start that way every time,
set `"PERMISSION_MODE": "plan"` in `config.json`.

What the two settings mean for each agent:

| Agent | Full access (default) | Read-only |
|---|---|---|
| **Claude** | `bypassPermissions`: nothing is asked. Where the machine's policy forbids that, auto mode, where Claude Code's own classifier judges each step. | Plan mode: it reads and answers, and every request to do more is refused. |
| **Codex** | No sandbox and no prompts. Where a managed policy forbids that, the strongest mode it allows, with Codex's own auto-review deciding what it would have asked. | Codex's read-only sandbox; anything outside it asks you with a card. |
| **AGY** | agy's `auto` mode, and the overlay allows what it asks. | An **Allow / Deny** card before every file change and every command, except what agy allows on its own: writing in your Temp folder, and your own agy settings' allow rules. |

Read the full note, including what the overlay reads from your stored login, before
relying on it: **[permissions and security](docs/security-note.md)**.

## Privacy

Claude Overlay reports anonymous usage counts: one request per launch carrying the
version, a random per-install id, the OS build and the Python version, and nothing else.
Nothing you type, nothing the model says and no part of your screen is in it. **It is on
in this release, and it is opt-out**: set `DO_NOT_TRACK=1` or `CLAUDE_OVERLAY_TELEMETRY=0`
to turn it off. Full details: [PRIVACY.md](PRIVACY.md).

Your conversations themselves, with their screenshots, go to the agent you picked, on
your own account: Anthropic for Claude, OpenAI for Codex, Google for AGY.

## How it works

```
                       ┌→  Claude Agent SDK      →  your `claude` CLI  →  Anthropic
Overlay (Tkinter UI) ──┼→  codex app-server      →  your `codex` CLI   →  OpenAI
                       └→  agy acp (ACP)         →  your `agy` CLI     →  Google
        ▲ screenshots (Pillow ImageGrab, one image per monitor)
```

The overlay is not an API client. It starts the agent CLI you already have installed and
talks to it over that CLI's own protocol, which is why your plan and your login are the
ones used. One worker per agent does the talking (`worker.py`, `codexworker.py`,
`agyworker.py`); the window, the screenshots and the controls are shared. The same code
runs on both systems; only the layer that talks to the operating system differs
(`win32utils.py` on Windows, `macutils.py` on macOS).

## Contributing

Issues and PRs are welcome: bug reports, feature ideas, and especially a **Linux** port.
See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[MIT](LICENSE) © shengyanlin

The Codex and AGY icons are those products' logos, used only to show which agent is active.
They belong to OpenAI and Google; the files are adapted from
[Lobe Icons](https://github.com/lobehub/lobe-icons) (MIT, see
[docs/third-party-notices.md](docs/third-party-notices.md)). Claude Overlay is not affiliated
with or endorsed by Anthropic, OpenAI or Google.

---

<p align="center">
  <sub>Built with Claude Code. If it earned a spot on your screen, leave a ⭐. It genuinely helps.</sub>
</p>
