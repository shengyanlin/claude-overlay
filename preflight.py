# -*- coding: utf-8 -*-
"""Answer "why won't it start?" in one screen, before the user has to ask anyone.

WHY THIS EXISTS
Every way the overlay fails to launch on someone else's machine looks identical from the
outside — you double-click, nothing appears. The causes are not identical, and they are
all boring:

  * the packages went missing or were half-upgraded (an interrupted / proxy-blocked
    `pip install --upgrade` can leave Pillow uninstalled and nothing else);
  * there are TWO Pythons, and the one `pythonw` resolves to is not the one the packages
    were installed into;
  * claude-agent-sdk is older than the code (the overlay imports StreamEvent, which the
    SDK only started exporting in 0.1.49 — an older SDK is an ImportError at line 1);
  * only `claude_overlay.py` was replaced during a manual ZIP "update", so the sibling
    modules it now imports aren't there;
  * Python was installed without Tk, or the Microsoft Store alias stub is what `pythonw`
    actually finds.

Each of those has a different one-line fix and none of them is guessable from "nothing
happened". This module names which one it is.

It is used from three places: the startup import guard (so the dialog says what to do,
not just what broke), `Diagnose.cmd` (so a colleague can send back one readable report),
and the end of `update.cmd` (so a broken update is caught before the next double-click).

Leaf module: stdlib only, and it must run to completion on a machine where the app's own
dependencies are missing — so it imports nothing from the project at module level.
"""

import os
import subprocess
import sys

MIN_PYTHON = (3, 10)

# Fallback if worker.py can't be parsed. The live list is derived from worker.py itself
# (see required_sdk_symbols) so this check can never drift away from the actual import.
_FALLBACK_SDK_SYMBOLS = (
    "ClaudeSDKClient", "ClaudeAgentOptions", "AssistantMessage", "TextBlock",
    "ToolUseBlock", "ResultMessage", "StreamEvent", "PermissionResultAllow",
)

FAIL, WARN = "FAIL", "WARN"


class Problem:
    """One finding: what's wrong, and the single command that fixes it."""

    def __init__(self, level, key, what, fix=""):
        self.level, self.key, self.what, self.fix = level, key, what, fix

    def __repr__(self):                                        # pragma: no cover - debug aid
        return f"<Problem {self.level} {self.key}>"

    def text(self):
        return f"[{self.level}] {self.what}" + (f"\n       fix: {self.fix}" if self.fix else "")


def repo_dir():
    return os.path.dirname(os.path.abspath(__file__))


def _console_twin(interpreter):
    """The python.exe sitting NEXT TO a pythonw.exe — same install, same site-packages,
    but WITH a console. The app runs under pythonw, so sys.executable here usually IS
    pythonw — and advice that says "run pythonw -m pip ..." is advice nobody can follow:
    pythonw shows no window and prints nothing, so to the person pasting the command the
    fix itself looks broken. When the interpreter isn't pythonw, or the sibling isn't
    there, the interpreter itself is still the right target — a silent install into the
    right Python beats a visible one into the wrong Python."""
    try:
        if os.path.basename(interpreter).lower() == "pythonw.exe":
            cand = os.path.join(os.path.dirname(interpreter), "python.exe")
            if os.path.isfile(cand):
                return cand
    except Exception:                                          # pragma: no cover - defensive
        pass
    return interpreter


def pip_command(interpreter=None, req="requirements.txt"):
    """The install command for THIS interpreter. Spelled with a full path rather than
    a bare `pip`, because "I already installed it" almost always means "into the other
    Python" — this is the only form that can't land in the wrong one. The path is the
    console twin of the interpreter (see _console_twin): same environment, visible output.

    Installs from a requirements file rather than naming the packages, so following this
    advice cannot land a version the app was never tested against. Naming them here is how
    the pinned file ended up constraining nobody.

    `req` chooses WHICH file, because there is now more than one and the remedy has to
    match the problem: the optional Word/PowerPoint packages live in requirements-docs.txt,
    so handing out the default command for a missing python-docx would be advice that
    provably cannot fix it. A remedy that doesn't work is worse than none — it spends the
    reader's trust before they find out."""
    return '"%s" -m pip install --upgrade -r "%s"' % (
        _console_twin(interpreter or sys.executable),
        os.path.join(repo_dir(), req))


def required_sdk_symbols():
    """The names worker.py imports from claude_agent_sdk WITHOUT a try/except.

    Read out of worker.py's AST rather than duplicated here on purpose: a copied list is
    a second source of truth that silently goes stale the day someone adds an import, and
    a stale preflight reports "environment fine" for a crash it was written to catch.
    Only unguarded imports count — the ones inside try/except already degrade by design."""
    try:
        import ast
        src = open(os.path.join(repo_dir(), "worker.py"), "r", encoding="utf-8").read()
        tree = ast.parse(src)
        names = []
        for node in tree.body:                       # module level only: a try/except at
            if isinstance(node, ast.ImportFrom):     # this level is a GUARDED import, and
                if node.module == "claude_agent_sdk":  # ast.Try is not an ImportFrom, so it
                    names += [a.name for a in node.names]   # is skipped for free
        return tuple(names) or _FALLBACK_SDK_SYMBOLS
    except Exception:
        return _FALLBACK_SDK_SYMBOLS


def _dist_version(dist):
    try:
        from importlib.metadata import version, PackageNotFoundError
        try:
            return version(dist)
        except PackageNotFoundError:
            return None
    except Exception:                                          # pragma: no cover - defensive
        return None


def _scan_programs_python(filename, _depth=6):
    """The launcher's SECOND candidate source, emulated: the first `filename` found under
    %LOCALAPPDATA%\\Programs\\Python — the folder setup.cmd installs into — walking the
    way `dir /b /s /a-d /o-n` walks it (descending name order, files of a directory
    before its subdirectories). The launcher probes each candidate by running it; this
    feeds a WARN, so existing is enough. Depth-capped because uv creates junctions in
    that tree and a cyclic one would otherwise walk forever."""
    root = os.path.join(os.environ.get("LOCALAPPDATA") or "", "Programs", "Python")

    def first(d, depth):
        if depth <= 0:
            return None
        try:
            entries = sorted(os.listdir(d), key=str.lower, reverse=True)
        except OSError:
            return None
        cand = os.path.join(d, filename)
        if any(e.lower() == filename for e in entries) and os.path.isfile(cand):
            return cand
        for e in entries:
            sub = os.path.join(d, e)
            if os.path.isdir(sub):
                hit = first(sub, depth - 1)
                if hit:
                    return hit
        return None

    return first(root, _depth) if os.path.isdir(root) else None


def launcher_python():
    """The interpreter "Start Claude Overlay.cmd" will actually run the app with, found
    the way the LAUNCHER finds it: `where pythonw` first, then the scan of the folder
    setup.cmd installs into — or None when neither knows of one. PATH alone used to be
    the whole search here, which kept this check silent on exactly the machines
    setup.cmd provisions: their Python is never on PATH, so the one mismatch this line
    exists to catch ("packages installed, app still won't start") went unreported.

    Returns the console twin (the python.exe beside that pythonw) when it exists,
    because every caller builds runnable advice out of the answer."""
    if sys.platform == "darwin":
        # The macOS launchers (the app bundle, Start Claude Overlay.command) all run the
        # virtual environment setup.command builds in the app folder — nothing to search.
        venv = os.path.join(repo_dir(), ".venv", "bin", "python")
        return venv if os.path.isfile(venv) else None
    import shutil
    pyw = shutil.which("pythonw") or _scan_programs_python("pythonw.exe")
    if not pyw:
        return None
    return _console_twin(pyw)


def _same_interpreter(a, b):
    try:
        return os.path.normcase(os.path.realpath(a)) == os.path.normcase(os.path.realpath(b))
    except Exception:                                          # pragma: no cover - defensive
        return a == b


def _claude_cli_path():
    """Where the `claude` CLI is, searching the same two extra locations worker.py adds to
    PATH (native installer → ~/.local/bin, global npm → %APPDATA%\\npm) so this agrees with
    what the app will actually find at run time."""
    import shutil
    extra = [os.path.join(os.environ[v], *sub) for v, sub in
             (("USERPROFILE", (".local", "bin")), ("APPDATA", ("npm",)))
             if os.environ.get(v)]                    # never a relative PATH entry
    path = os.pathsep.join(extra + [os.environ.get("PATH", "")])
    return shutil.which("claude", path=path)


def _codex_cli_path():
    """Where the `codex` CLI is, with the global-npm folder codexworker.py adds to PATH."""
    import shutil
    extra = [os.path.join(os.environ["APPDATA"], "npm")] if os.environ.get("APPDATA") else []
    return shutil.which("codex", path=os.pathsep.join(extra + [os.environ.get("PATH", "")]))


def _agy_cli_path():
    """Where the `agy` CLI (AGY mode's AGY CLI) is: PATH, plus the folder Google's
    installer puts it in (%LOCALAPPDATA%\\agy\\bin; ~/.local/bin elsewhere), which a session
    started before the install doesn't have on PATH yet."""
    import shutil
    if sys.platform == "win32":
        extra = ([os.path.join(os.environ["LOCALAPPDATA"], "agy", "bin")]
                 if os.environ.get("LOCALAPPDATA") else [])
    else:
        extra = [os.path.join(os.path.expanduser("~"), ".local", "bin")]
    return shutil.which("agy", path=os.pathsep.join(extra + [os.environ.get("PATH", "")]))


def _agy_signed_in(exe):
    """True / False from `agy login --status` (exit 0 = signed in), None when it can't
    tell (it didn't start, or took too long). agy reads its own stored login; no window."""
    try:
        r = subprocess.run([exe, "login", "--status"], capture_output=True, timeout=20,
                           stdin=subprocess.DEVNULL,
                           creationflags=0x08000000 if sys.platform == "win32" else 0)
    except Exception:
        return None
    out = (r.stdout or b"") + (r.stderr or b"")
    if r.returncode != 0 and b"could not verify" in out.lower():
        return None                      # offline: agy couldn't reach Google to check
    return r.returncode == 0


def check():
    """Every environment problem we can name, worst first. Pure inspection — nothing here
    starts the app, opens a window or contacts the network (the one CLI it asks anything,
    `agy login --status`, answers from agy's stored login)."""
    problems = []

    if sys.version_info < MIN_PYTHON:
        problems.append(Problem(
            FAIL, "python",
            f"Python {sys.version.split()[0]} is too old (need "
            f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}+): {sys.executable}",
            "Install Python 3.10 or newer from https://www.python.org/downloads/"))

    # --- the app's own modules -------------------------------------------------
    # A manual ZIP "update" that replaced only claude_overlay.py leaves the sibling
    # modules at their old version or absent; the app then dies on `import authstate`
    # with no window. Checked as files, so it reports even when nothing is importable.
    platform_layer = "macutils.py" if sys.platform == "darwin" else "win32utils.py"
    missing = [m for m in ("config.py", "worker.py", "debuglog.py", platform_layer,
                           "screengeom.py", "modelresolve.py", "cliupdate.py",
                           "authstate.py", "crashreport.py", "usage.py")
               if not os.path.isfile(os.path.join(repo_dir(), m))]
    if missing:
        problems.append(Problem(
            FAIL, "files", f"Part of the app is missing from {repo_dir()}: "
                           f"{', '.join(missing)}",
            "The app is several files, not one. Re-download the whole folder "
            "(git pull, or unzip ALL files over it) - replacing only "
            "claude_overlay.py leaves it unable to start."))

    # --- interpreter capabilities ----------------------------------------------
    try:
        import tkinter  # noqa: F401
    except Exception as e:
        problems.append(Problem(
            FAIL, "tkinter", f"This Python has no working tkinter ({e.__class__.__name__}: {e})",
            "Re-install Python from python.org with the 'tcl/tk and IDLE' option ticked "
            "(the Microsoft Store build and some slim installs omit it)."))
    else:
        # macOS only: the Python Apple ships (/usr/bin/python3) is linked against Tk 8.5,
        # which Apple deprecated years ago and which misdraws on current macOS.
        try:
            if sys.platform == "darwin" and tkinter.TkVersion < 8.6:
                problems.append(Problem(
                    FAIL, "tk-old",
                    f"This Python's Tk is {tkinter.TkVersion} - too old to draw the overlay "
                    f"correctly ({sys.executable})",
                    "Run setup.command: it builds the app's own Python environment with a "
                    "current Tk."))
        except Exception:                                      # pragma: no cover - defensive
            pass

    # --- third-party dependencies ----------------------------------------------
    try:
        from PIL import Image, ImageTk  # noqa: F401
    except Exception as e:
        problems.append(Problem(
            FAIL, "pillow",
            f"Pillow is missing or broken ({e.__class__.__name__}: {e}); "
            f"metadata says {_dist_version('pillow') or 'not installed'}",
            pip_command()))

    sdk_ver = _dist_version("claude-agent-sdk")
    try:
        import claude_agent_sdk
        wanted = required_sdk_symbols()
        absent = [s for s in wanted if not hasattr(claude_agent_sdk, s)]
        if absent:
            problems.append(Problem(
                FAIL, "sdk-old",
                f"claude-agent-sdk {sdk_ver or '?'} is too old for this version of the "
                f"overlay - it doesn't provide: {', '.join(absent)}",
                pip_command()))
    except Exception as e:
        problems.append(Problem(
            FAIL, "sdk",
            f"claude-agent-sdk is missing or broken ({e.__class__.__name__}: {e}); "
            f"metadata says {sdk_ver or 'not installed'}",
            pip_command()))

    if sys.platform == "darwin":
        # The whole platform layer (window shape, capture exclusion, hotkey, monitors) is
        # built on these three; without them the app cannot start at all.
        try:
            import objc, AppKit, Quartz  # noqa: F401,E401
        except Exception as e:
            problems.append(Problem(
                FAIL, "pyobjc",
                f"pyobjc is missing or broken ({e.__class__.__name__}: {e}); metadata says "
                f"{_dist_version('pyobjc-framework-Cocoa') or 'not installed'}",
                pip_command()))
    else:
        try:
            import keyboard  # noqa: F401
        except Exception as e:
            problems.append(Problem(
                WARN, "keyboard",
                f"the `keyboard` package isn't usable ({e.__class__.__name__}) - the overlay "
                f"still runs, but the Ctrl+Alt+Space global hotkey won't work",
                pip_command()))

    # Optional by design, so WARN not FAIL - and the remedy points at the file these two
    # actually live in (requirements-docs.txt), which is NOT the one the default command
    # installs. They pull in lxml, a compiled extension, so "missing" here is an ordinary
    # outcome on a Python with no lxml wheel rather than a broken install.
    try:
        import docx  # noqa: F401
    except Exception as e:
        problems.append(Problem(
            WARN, "python-docx",
            f"the `python-docx` package isn't usable ({e.__class__.__name__}) - the "
            f"overlay still runs and images/PDFs still attach, but attaching a .docx "
            f"file will report that support is missing",
            pip_command(req="requirements-docs.txt")))

    try:
        import pptx  # noqa: F401
    except Exception as e:
        problems.append(Problem(
            WARN, "python-pptx",
            f"the `python-pptx` package isn't usable ({e.__class__.__name__}) - the "
            f"overlay still runs and images/PDFs still attach, but attaching a .pptx "
            f"file will report that support is missing",
            pip_command(req="requirements-docs.txt")))

    # --- am I even inspecting the right Python? ---------------------------------
    # Reported as a WARN, not a FAIL: this report may legitimately be run by a different
    # interpreter than the launcher uses. But when everything above looks fine and the
    # app still won't start, this line is usually the whole answer.
    # Both sides are normalised to their console twin first: the launcher answer already
    # is one, and a report RUN under pythonw (Diagnose.cmd does exactly that) would
    # otherwise compare pythonw.exe against the python.exe beside it — two file names,
    # one environment — and cry "two Pythons" on every perfectly healthy machine.
    launcher = launcher_python()
    if launcher and not _same_interpreter(launcher, _console_twin(sys.executable)):
        problems.append(Problem(
            WARN, "two-pythons",
            "this report is about a DIFFERENT Python from the one that launches the "
            f"overlay:\n         this report : {sys.executable}\n"
            f"         the launcher: {launcher}\n"
            "       Packages installed here do nothing for the app.",
            pip_command(launcher)))

    # --- the thing the overlay actually drives ----------------------------------
    if not _claude_cli_path():
        problems.append(Problem(
            WARN, "cli",
            "the `claude` CLI isn't on PATH - the window will open but every message "
            "will fail",
            "Install it (npm install -g @anthropic-ai/claude-code) and sign in with "
            "`claude` once in a terminal."))
    # WARN, never FAIL: Codex is the other half of the titlebar switch, but Claude mode
    # doesn't touch it — a machine without it still has a working overlay.
    if not _codex_cli_path():
        problems.append(Problem(
            WARN, "codex-cli",
            "the `codex` CLI isn't on PATH - Claude mode works, but the titlebar's Codex "
            "switch has nothing to drive",
            "Install it (npm install -g @openai/codex, needs Node.js 18+) and sign in with "
            "`codex login` once in a terminal - or double-click install-codex.cmd in the "
            "app folder, which does both."))
    # Same for AGY, the third agent: WARN, never FAIL. Installed but signed out is worth a
    # line too -- every AGY message would fail, and the fix is one command.
    agy = _agy_cli_path()
    mac = sys.platform == "darwin"
    agy_script = "install-agy.sh" if mac else "install-agy.cmd"
    if not agy:
        problems.append(Problem(
            WARN, "agy-cli",
            "the `agy` CLI (AGY) isn't installed - Claude mode works, but "
            "the titlebar's AGY switch has nothing to drive",
            (f"In Terminal, run `/bin/bash {agy_script}` in the app folder" if mac else
             f"Double-click {agy_script} in the app folder")
            + " (it installs agy and signs you in) - or " + ("in Terminal run `curl -fsSL https://antigravity.google/cli/install.sh "
                       "| bash`" if mac else "in PowerShell run "
                       "`irm https://antigravity.google/cli/install.ps1 | iex`")
            + ", then `agy login`."))
    elif _agy_signed_in(agy) is False:
        problems.append(Problem(
            WARN, "agy-login",
            "the `agy` CLI is installed but not signed in - AGY mode's messages would fail",
            "Run `agy login` once in a terminal (a browser opens) - or "
            + (f"run `/bin/bash {agy_script}`" if mac else f"double-click {agy_script}")
            + " in the app folder."))

    problems.sort(key=lambda p: 0 if p.level == FAIL else 1)
    return problems


def summary(problems):
    """One line for a dialog: the FAIL findings, or a short all-clear."""
    fails = [p for p in problems if p.level == FAIL]
    if not fails:
        return "No blocking environment problems found."
    return "\n\n".join(p.text() for p in fails)


def environment_block():
    """Reused by the crash reporter and printed by Diagnose.cmd."""
    try:
        import crashreport
        return crashreport.environment_lines(_app_version())
    except Exception:
        return [f"python       : {sys.version.split()[0]}  ({sys.executable})"]


def _app_version():
    """The version WITHOUT importing config (which pulls in the whole config module and
    may itself be the broken thing) - read it straight out of the file."""
    try:
        import re
        src = open(os.path.join(repo_dir(), "config.py"), "r", encoding="utf-8").read()
        m = re.search(r'^__version__\s*=\s*"([^"]+)"', src, re.M)
        return m.group(1) if m else ""
    except Exception:
        return ""


def _import_smoke():
    """Import the app in a SUBPROCESS and hand back (ok, output).

    A subprocess, not a plain import, for two reasons: the startup guard exits the
    process on an import failure (so an in-process attempt would take this report down
    with it), and a subprocess reproduces the real launch — same interpreter, same cwd,
    same module search path — which is the whole point of the check."""
    try:
        r = subprocess.run(
            [sys.executable, "-c", "import claude_overlay, worker; print('import OK', claude_overlay.__version__)"],
            cwd=repo_dir(), capture_output=True, text=True, timeout=120,
            env=dict(os.environ, CLAUDE_OVERLAY_DIALOG="0"))   # never pop a modal in a report
        out = (r.stdout or "") + (r.stderr or "")
        return r.returncode == 0, out.strip()
    except Exception as e:
        return False, f"couldn't run the import test: {e.__class__.__name__}: {e}"


def model_menu_line():
    """One line saying which models the switcher will offer AND why.

    "Fable is missing from my menu" has three different causes — this login isn't
    entitled to it, the CLI's entitlement record is stale, or the filter is switched off
    and you're looking at something else entirely — and they are indistinguishable from
    the menu itself. So the report names the offer, the source it was read from, and
    whether the filter was even applied. Fully guarded: a diagnostic that can throw is
    worse than one that says nothing."""
    try:
        import config
        import modelresolve
        labels = [lbl for lbl, _ in config.MODELS]
        if not config.MODEL_MENU_FILTER:
            return f"{', '.join(labels)}  (filter OFF - offering every family)"
        fams = modelresolve.entitled_families()
        offered = [lbl for lbl, _ in modelresolve.available_models(config.MODELS)]
        src = modelresolve._CLAUDE_JSON
        if not fams:
            return (f"{', '.join(offered)}  (entitlement unknown - no readable "
                    f"modelAccessCache in {src} - showing all)")
        return (f"{', '.join(offered)}  (entitled families: "
                f"{', '.join(sorted(fams))}, per {src})")
    except Exception as e:                                     # pragma: no cover - defensive
        return f"(could not be determined: {type(e).__name__}: {e})"


def telemetry_line():
    """One line saying whether this machine reports usage, and why.

    "Is this thing phoning home?" should be answerable from a Diagnose report without
    reading source. This is opt-out, not opt-in, so "on" is the answer as soon as an
    endpoint exists — each gate that can turn it off produces its own reason, so the
    line names the one that actually decided it rather than a flat on/off — and it
    prints the endpoint, because a machine pointed at a self-hosted collector reads
    identically otherwise. Fully guarded, like every other line here."""
    try:
        import config
        import telemetry
        state = _state()
        sending, why = telemetry.state(config.TELEMETRY, config.TELEMETRY_URL,
                                       state.get("telemetry_consent"))
        if not sending:
            return why
        # The policy gates are not the whole story: a report also needs an install id
        # that PERSISTED, and on a machine where the state file can't be written there
        # will never be one. Saying a flat "on" there would report a machine as
        # reporting when every launch silently declines to.
        if not telemetry.valid_id(state.get("install_id")):
            return (f"enabled for {config.TELEMETRY_URL}, but no install id is stored yet"
                    " - one is minted on the next launch, and nothing is sent if it"
                    " cannot be saved")
        return f"on - reporting version and a random install id to {config.TELEMETRY_URL}"
    except Exception as e:                                     # pragma: no cover - defensive
        return f"(could not be determined: {type(e).__name__}: {e})"


def _state():
    """The persisted UI state, read WITHOUT importing claude_overlay — preflight runs when
    the app may be what's broken, so it re-reads the file rather than borrowing the app's
    reader. Any problem yields {}, exactly as _load_state does."""
    try:
        import json
        import config
        if config.STATE_FILE.stat().st_size > 64 * 1024:
            return {}
        data = json.loads(config.STATE_FILE.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def run(deep=True):
    """Produce the report and the verdict together: (text, ok).

    One pass, one answer. Reporting and deciding used to be two separate calls to
    check(), which is a quiet way to end up printing one conclusion and exiting with
    another — and a green exit code over a red report is worse than no check at all.
    `ok` is False if any FAIL was found OR (when deep) the app didn't actually load:
    the import test is the only one that can catch a break nothing here thought to
    look for, so it must be able to fail the run."""
    lines = ["", "=" * 72, " Claude Overlay - environment report", "=" * 72]
    lines += environment_block()
    lines += [f"install dir  : {repo_dir()}"]
    lines += [f"model menu   : {model_menu_line()}"]
    lines += [f"telemetry    : {telemetry_line()}"]

    problems = check()
    ok = not any(p.level == FAIL for p in problems)
    lines += ["", "-" * 72]
    if not problems:
        lines.append("[OK] Everything the overlay needs is present.")
    else:
        for p in problems:
            lines.append(p.text())

    if deep:
        lines += ["", "-" * 72, "Trying to load the app the same way the launcher does..."]
        loaded, out = _import_smoke()
        lines.append(out or ("import OK" if loaded else "(no output)"))
        lines.append("[OK] The app loads." if loaded else
                     "[FAIL] The app cannot load - the traceback above is the reason it "
                     "vanishes when you double-click it.")
        ok = ok and loaded

    try:
        import crashreport
        p = crashreport.log_path()
        if os.path.isfile(p):
            lines += ["", "-" * 72, f"Last entries from {p}:"]
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                tail = f.read()[-4000:]
            lines.append(tail.strip())
    except Exception:
        pass

    lines += ["", "=" * 72, ""]
    return "\n".join(lines), ok


def report_text(deep=True):
    """Just the text (the report is also useful without the verdict)."""
    return run(deep=deep)[0]


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    text, ok = run(deep="--quick" not in argv)
    try:
        sys.stdout.write(text + "\n")
    except Exception:                                          # pragma: no cover - defensive
        pass
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
