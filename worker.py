# -*- coding: utf-8 -*-
"""The background Claude worker: a daemon thread running its own asyncio loop that
drives the `claude` CLI via claude-agent-sdk. Talks to the UI only through two
queues (requests in, events out). Imports config + debuglog (one-way)."""

import asyncio
import base64
import collections
import json
import os
import re
import shutil
import sys
import threading
import time
import queue
from pathlib import Path

# Make sure both common `claude` install locations are on PATH, in case it was just
# installed this session (PATH not yet refreshed): the native installer drops it in
# %USERPROFILE%\.local\bin, and a global npm install in %APPDATA%\npm.
def _env_dir(var, *sub):
    base = os.environ.get(var)
    return os.path.join(base, *sub) if base else ""   # never a relative PATH entry


# (Off Windows neither variable exists and nothing is added: config.py has already given
# the process the login shell's PATH there.)
os.environ["PATH"] = os.pathsep.join(filter(None, [
    _env_dir("USERPROFILE", ".local", "bin"),
    _env_dir("APPDATA", "npm"),
    os.environ.get("PATH", ""),
]))


def _native_cli():
    """The `claude` on PATH as something the SDK will actually execute, or None.

    A global npm install puts `claude.cmd` on PATH, and newer SDKs refuse to run .cmd/.bat
    (cmd.exe argument injection) — "Refusing to execute batch script". That shim only
    forwards to the native exe inside the package, so resolve to it. None (no CLI, or a
    shim with no exe behind it) leaves the SDK's own discovery in charge."""
    cli = shutil.which("claude")
    if not cli or os.path.splitext(cli)[1].lower() not in (".cmd", ".bat"):
        return cli
    exe = os.path.join(os.path.dirname(cli), "node_modules", "@anthropic-ai",
                       "claude-code", "bin", "claude.exe")
    return exe if os.path.isfile(exe) else None

# Spawn the `claude` CLI subprocess with no console window. Without this, running
# under pythonw (no console) makes Windows pop a CMD window for the console-mode CLI.
# Best-effort: if a future anyio drops/renames open_process, degrade gracefully
# (worst case a CMD window flashes) rather than crash on import.
try:
    import anyio as _anyio  # noqa: E402
    if sys.platform == "win32":
        _CREATE_NO_WINDOW = 0x08000000
        _orig_open_process = _anyio.open_process

        async def _open_process_no_window(*args, **kwargs):
            kwargs["creationflags"] = kwargs.get("creationflags", 0) | _CREATE_NO_WINDOW
            return await _orig_open_process(*args, **kwargs)

        _anyio.open_process = _open_process_no_window
except Exception:
    pass

from claude_agent_sdk import (  # noqa: E402
    ClaudeSDKClient, ClaudeAgentOptions, AssistantMessage, TextBlock,
    ToolUseBlock, ResultMessage, StreamEvent, PermissionResultAllow,
)
# Deny result for the AskUserQuestion run-time guard (see _allow_tool). Imported
# defensively: an older SDK may lack it, in which case the guard degrades to allowing the
# tool (disallowed_tools still removes it from the schema, so it can't be called anyway).
try:
    from claude_agent_sdk import PermissionResultDeny  # noqa: E402
except Exception:  # pragma: no cover
    PermissionResultDeny = None
# Error types used to decide when the transport is broken and we should reconnect.
# Imported defensively: older/newer SDKs may not export all of them.
try:
    from claude_agent_sdk import (  # noqa: E402
        ClaudeSDKError, CLIConnectionError, CLIJSONDecodeError, ProcessError,
    )
except Exception:  # pragma: no cover
    class ClaudeSDKError(Exception): ...
    class CLIConnectionError(ClaudeSDKError): ...
    class CLIJSONDecodeError(ClaudeSDKError): ...
    class ProcessError(ClaudeSDKError): ...

from config import *
from debuglog import dbg, DEBUG_LOG, _UIQueueTap, _dbg_stream_last, _dbg_think_last
from modelresolve import resolve_model
import authstate


def _stat_reason(exc):
    """Why a file we were handed could not be measured or read, in words the person who
    picked it can act on.

    The distinction is the whole point. A path stops working between the picker and the
    send for two very different reasons — it was moved or deleted, or it is locked and
    unreadable — and "couldn't be read" covers both while helping with neither. The
    exception class already knows which; this just stops throwing that away."""
    if isinstance(exc, FileNotFoundError):
        return "is no longer there (moved or deleted since you picked it)"
    if isinstance(exc, PermissionError):
        return "couldn't be opened (permission denied, or another program has it locked)"
    if isinstance(exc, IsADirectoryError):
        return "is a folder, not a file"
    return f"couldn't be read ({exc.__class__.__name__})"


# The CLI's shell tools: each can carry dangerouslyDisableSandbox and ask to run outside
# the sandbox (see _allow_tool). Another tool with an argument of that name is not a shell.
_SHELL_TOOLS = ("Bash", "PowerShell")


def _auto_refused(err):
    """True when a failed switch to auto mode is a definite no from the CLI ("Cannot set
    permission mode to auto: auto mode is turned off…", "…isn't available in this
    session…", "…off while fast mode is on…", "Cannot transition to auto mode…"), not
    "availability is not known yet" (ask again) or a timeout, which decide nothing."""
    text = str(err)
    return (("Cannot set permission mode to auto" in text
             or "Cannot transition to auto mode" in text)
            and "not known yet" not in text)


class ClaudeWorker(threading.Thread):
    def __init__(self, ui_queue: "queue.Queue", permission_mode=None, effort=None):
        super().__init__(daemon=True)
        # Tap the UI channel so the debug log captures every worker→UI event (no-op when
        # DEBUG_LOG is ""). The UI side keeps reading the raw queue.
        self.ui = _UIQueueTap(ui_queue) if DEBUG_LOG else ui_queue
        self.req: "queue.Queue" = queue.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: ClaudeSDKClient | None = None
        self._running = True
        self._saw_stream = False
        # Last context size seen by _emit_usage, in tokens. /compact reports no progress,
        # so the UI predicts its duration from the size of what's being summarized; this
        # is that input, captured for free on a measurement the worker already takes.
        self._ctx_tokens = None
        self._lifecycle_task = None   # the in-flight connect()/disconnect() task, if any
        # Concrete id the family alias (config.MODEL) resolves to. Resolved once in run()
        # before the event loop starts; defaults to the raw alias so nothing breaks if
        # resolution is skipped or fails. See modelresolve for WHY (streaming alias lag).
        self._resolved_model = MODEL
        # The ACTIVE permission mode. Starts at the caller's launch mode (the UI passes
        # the remembered Read-only state; None → the config constant); the status-bar
        # "Read-only" toggle switches it at run time ("plan" ⇄ the full-access mode).
        # Kept here (not just CLI-side) because (a) _make_options must rebuild any
        # reconnect with the CURRENT mode, not the startup one, and (b) _allow_tool
        # must know when it's read-only (see the plan guard there).
        self._permission_mode = permission_mode or PERMISSION_MODE
        # The ACTIVE reasoning effort ("" = inherit the CLI's). Starts at the caller's
        # launch value (the UI passes the remembered ⚡ choice; None → the config constant);
        # set_effort switches it at run time. Instance state, not the module constant, for
        # the same reason as _permission_mode: _make_options must rebuild any reconnect
        # with the CURRENT value — and a switch IS a reconnect, since --effort is a launch
        # flag the SDK has no live control request for (unlike model and permission mode).
        self._effort = EFFORT if effort is None else effort
        # Whether THIS session may ever be switched to bypassPermissions at run time:
        # the CLI refuses to ELEVATE a running session to bypass unless it was launched
        # with --dangerously-skip-permissions, and the SDK only adds that flag when the
        # session STARTS in bypass mode. Re-derived on every _open() (a reconnect that
        # happens while read-only relaunches without the flag).
        self._bypass_capable = (self._permission_mode == "bypassPermissions")
        # Pending "run this outside the sandbox?" cards: card id → the Future its answer
        # resolves (see _ask_unsandboxed). Touched only on the worker's event loop;
        # respond_approval hops onto it from the UI thread.
        self._approvals = {}
        self._approval_seq = 0
        self._auto_refusal_told = False    # one note per worker (see _note_mode)
        # The CLI's id for the CURRENT conversation, captured from init/result stream
        # messages (_set_session). The UI persists it on every completed turn so the
        # NEXT launch can offer to resume the conversation; _reconnect uses it so a
        # dead transport no longer costs the user their context.
        self._session_id = None
        # When set, the next _open() launches the CLI with --resume <id> (consumed
        # there; a failed resume falls back to ONE fresh attempt).
        self._resume_session_id = None
        # Set True by _open ONLY when a --resume connect genuinely carried the session
        # (kwarg supported + connect succeeded). _do_resume reports "resumed" off this,
        # not off _session_id, which _open force-sets optimistically before any stream
        # confirms it. Cleared/False on any fresh-session fallback.
        self._resume_ok = False
        # The id we asked the CLI to --resume, held until the first streamed init/result
        # reveals the id the CLI ACTUALLY loaded. If they differ, the CLI accepted
        # --resume but silently started fresh (a pruned session, or an older CLI that
        # warns-and-continues instead of raising) → _set_session flags it as resume_lost,
        # so an optimistic "resumed" can't stand while the context is really gone.
        self._resume_expected = None
        # Kwargs _make_options had to strip because the installed SDK is too old for them
        # (see the droppable list). Recorded so _open can tell "connected WITH --resume"
        # from "connected fresh because this SDK has no --resume".
        self._last_dropped = []
        # Fingerprint of the CLI's credential file as it was when this client connected.
        # The CLI caches the tokens it read at startup, so a refresh (or a re-login) by ANY
        # process leaves our long-lived subprocess holding a superseded copy — and a copy it
        # already failed to refresh is marked dead FOR THAT PROCESS ONLY. Both are fixed by
        # starting a fresh subprocess, so a changed fingerprint recycles the client before
        # the next turn (with --resume, so the conversation survives). See authstate.py.
        self._creds_sig = None
        # An auth failure was reported by the CLI on the last turn. Gives _auth_recycle one
        # attempt to clear a login that is dead only inside our subprocess; cleared again by
        # the first turn that ends without an auth error.
        self._auth_error_seen = False
        # Whether that one recycle attempt has already been spent for the current failure,
        # so a genuinely dead login can't put us in a reconnect loop.
        self._auth_recycled = False
        # Last lines the CLI wrote to stderr (see _on_cli_stderr). Bounded: the CLI is
        # long-lived and a chatty build must not grow this for the whole session.
        self._stderr_tail = collections.deque(maxlen=20)

    def _on_cli_stderr(self, line):
        """SDK stderr callback. Registering ANY callback is what matters: without one the
        SDK lets the CLI inherit our stderr, and under pythonw there is none — so the first
        warning the CLI prints at startup (e.g. "Unknown --effort value 'auto'" on a CLI
        that predates auto) kills it with exit 1 before connect() completes. With a
        callback the SDK pipes stderr and the warning is harmless. The tail is kept so a
        failed start can say WHY instead of the SDK's "Check stderr output for details"."""
        try:
            s = str(line).rstrip()
            if s:
                self._stderr_tail.append(s)
                dbg("cli_stderr", s[:300])
        except Exception:
            pass

    def ask(self, text: str, image_paths=None):
        self.req.put(("ask", (text, list(image_paths or []))))
    def reset(self):                  self.req.put(("reset", None))
    def compact(self):                self.req.put(("compact", None))
    def resume(self, session_id):
        # Queued like reset (serialized behind in-flight work): swap the live client
        # for one that resumes <session_id>. Driven by the launch-time Resume button.
        self.req.put(("resume", str(session_id)))
    def shutdown(self):
        self._running = False
        # If the worker is currently AWAITING a lifecycle call (connect/disconnect), the
        # queued "stop" can't be read until that await returns (up to CONNECT_TIMEOUT).
        # Cancel the in-flight lifecycle task so the worker can wind down promptly instead
        # of leaving a daemon thread + orphaned `claude` CLI child after the UI is gone.
        loop, task = self._loop, self._lifecycle_task
        if loop and task and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(task.cancel)
            except Exception:
                pass
        self.req.put(("stop", None))

    def interrupt(self):
        loop, client = self._loop, self._client
        # The loop may be closed (worker finished / between restarts) — calling
        # run_coroutine_threadsafe on a closed loop raises RuntimeError straight into the
        # Tk callback (reset()/Stop don't guard it) and leaks the coroutine object.
        if not (loop and client) or loop.is_closed():
            return
        coro = self._safe_interrupt(client)
        try:
            asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            try:
                coro.close()
            except Exception:
                pass

    async def _safe_interrupt(self, client):
        try:
            await client.interrupt()
        except Exception:
            pass

    def _note_mode(self, data):
        """The CLI's init message names the permission mode it actually runs in. Auto mode
        asked for but not granted (an account or a policy without it) means the CLI fell
        back to "default" on its own, so every command that needs to leave the sandbox
        comes back to the overlay as a card. Say so once, so the cards aren't a mystery."""
        got = data.get("permissionMode")
        if (self._permission_mode == "auto" and isinstance(got, str) and got
                and got != "auto" and not self._auto_refusal_told):
            self._auto_refusal_told = True
            self.ui.put(("system",
                         f"⚠ Auto mode isn't available here, so Claude Code is running in "
                         f"{got!r}: a command that needs to run outside the sandbox will "
                         "ask you on a card first."))

    def respond_approval(self, rid, decision):
        """The user's answer to an approval card ("accept" / "decline"), from the UI thread.
        A card whose turn already ended has no Future left, so a late click is a no-op."""
        loop = self._loop
        if not loop or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._settle_approval, rid, decision)
        except RuntimeError:
            pass

    def _settle_approval(self, rid, decision):
        fut = self._approvals.pop(rid, None)
        if fut is not None and not fut.done():
            fut.set_result(decision)

    def _drop_approvals(self):
        """Answer every pending card "decline". A turn that ended (Stop, an error, a dead
        transport) must not leave a permission callback waiting on a card the UI has
        already retired."""
        for rid in list(self._approvals):
            self._settle_approval(rid, "decline")

    def set_model(self, model):
        # Go through the request queue (not run_coroutine_threadsafe) so a model switch is
        # serialized behind any queued reset/ask and can't interleave with _close() tearing
        # down the same client — which could leave a half-disconnected client or a status
        # line stuck on "switching model…".
        self.req.put(("set_model", model))

    def set_permission_mode(self, mode):
        # Queued like set_model, and for the same serialization reasons. The UI does NOT
        # flip its toggle when it calls this — it waits for the ("permission_mode", mode)
        # confirmation event, so the toggle never claims a safety state the CLI isn't in.
        self.req.put(("set_permission_mode", mode))

    def set_effort(self, level):
        # Queued like the other two; the UI waits for the ("effort", level) confirmation.
        self.req.put(("set_effort", level))

    async def _do_set_effort(self, level):
        """Apply a new effort level to the live session.

        Fast path: the CLI's own `/effort <level>` command, sent as a query. It is marked
        supportsNonInteractive in the CLI, so it works over the SDK's stream, applies in
        ~0.1s with no relaunch, and answers "Set effort level to <level> (this session
        only)…" — that reply is the confirmation we key on (measured 2026-10-14: the next
        turn's thinking/verbosity changed accordingly). The SDK itself has no control
        request for effort (set_model and set_permission_mode exist; set_effort does not),
        which is why this goes through a query rather than a client method.

        Slow path, kept for two cases the command can't serve: "" (back to the CLI's own
        settings.json effortLevel — there is no slash form for "unset"), and an older CLI
        with no /effort, whose reply won't match. Those relaunch via _reconnect WITH the
        session id, so the conversation carries over at the cost of one connect (~10-14s).
        Before the first connect there is nothing to change yet: the value just waits for
        _open, which reads self._effort. Either way the UI learns the outcome from the
        ("effort", …) event, never from its own click, so the ⚡ label can't claim a level
        the CLI isn't running."""
        level = level or ""
        old = self._effort
        if self._client is None:
            self._effort = level
            self.ui.put(("effort", level))
            self.ui.put(("status", ""))
            return
        try:
            if level and await self._slash_effort(level):
                self._effort = level    # also what any later reconnect relaunches with
                self.ui.put(("effort", level))
                return
            self._effort = level        # BEFORE the reconnect: _make_options reads it
            label = next((lbl for lbl, v in EFFORT_LEVELS if v == level), level or "default")
            await self._reconnect(note=f"⚡ Effort → {label} — relaunching Claude and "
                                       "resuming the conversation…")
            if self._client is None:
                raise RuntimeError("relaunch failed")
            # What the relaunch actually runs, not what was asked for: a CLI that refuses
            # or ignores the level makes _open_once / _fix_rejected_effort_flag fall back
            # to "", and confirming `level` here would put it back on the ⚡ label.
            self.ui.put(("effort", self._effort))
        except Exception as e:
            self._effort = old
            self.ui.put(("error", f"effort switch failed: {type(e).__name__}: {e}"))
            self.ui.put(("effort", old))   # re-sync the label with what is actually running
        finally:
            self.ui.put(("status", ""))

    async def _fix_rejected_effort_flag(self):
        """A CLI can accept a level through `/effort` that its `--effort` launch flag
        rejects — measured on 2.1.289: `/effort auto` works, `--effort auto` prints
        "Unknown --effort value 'auto' — ignoring it and using the default effort" and runs
        at the default. Left alone the ⚡ label would say auto while the session runs
        something else, so when the launch warned, apply the level through the slash
        command instead (~0.4s), and if even that fails, tell the UI the truth."""
        if not self._effort or not any("Unknown --effort value" in s for s in self._stderr_tail):
            return
        if await self._slash_effort(self._effort):
            dbg("effort_flag_fallback", f"{self._effort} applied via /effort")
            return
        dbg("effort_flag_fallback", f"{self._effort} rejected by flag and slash")
        self._effort = ""
        self.ui.put(("effort", ""))

    def _effort_flag_refused(self):
        """True when THIS launch died because the CLI refused its --effort value outright.
        Older CLIs validate the flag strictly and exit before connect() completes —
        measured on 2.1.150: "error: option '--effort <level>' argument 'auto' is invalid.
        It must be one of: low, medium, high, xhigh, max". Newer ones (2.1.246+ measured)
        only warn and run at the default instead; _fix_rejected_effort_flag handles those."""
        if not self._effort:
            return False
        return any("--effort" in s and "is invalid" in s for s in self._stderr_tail)

    def _auto_flag_refused(self):
        """True when THIS launch died because the CLI refused --permission-mode auto — the
        strict commander check _effort_flag_refused describes, on the mode flag."""
        if self._permission_mode != "auto":
            return False
        return any("--permission-mode" in s and "is invalid" in s for s in self._stderr_tail)

    async def _slash_effort(self, level):
        """`/effort <level>` on the live client → True only when the CLI confirmed THAT
        level. Anything else is False and the caller relaunches instead: an error result,
        a reply that isn't the confirmation (an older CLI has no /effort and would hand the
        text to the model as a prompt — its answer won't start with the magic words), or no
        reply at all within EFFORT_SLASH_TIMEOUT (the relaunch's _close then clears the
        stuck client). Never raises: a failed fast path is just a slow path."""
        try:
            async def _exchange():
                await self._client.query(f"/effort {level}")
                text = ""
                async for msg in self._client.receive_response():
                    if isinstance(msg, AssistantMessage):
                        text += "".join(b.text for b in (msg.content or [])
                                        if isinstance(b, TextBlock))
                    elif isinstance(msg, ResultMessage):
                        if getattr(msg, "is_error", False):
                            return ""
                        return text or str(getattr(msg, "result", "") or "")
                return text
            reply = await asyncio.wait_for(_exchange(), EFFORT_SLASH_TIMEOUT)
            # Two phrasings, measured 2026-10-15: fixed levels answer "Set effort level to
            # high (this session only): …", auto answers "Effort level set to auto (this
            # session only)". Accept both, keyed on the level we asked for either way.
            head = reply.strip().lower()
            lv = level.lower()
            ok = head.startswith(f"set effort level to {lv}") or \
                head.startswith(f"effort level set to {lv}")
            dbg("effort_slash", f"{level} ok={ok} | {reply[:120]}")
            return ok
        except Exception as e:
            dbg("effort_slash", f"{level} failed: {type(e).__name__}: {e}")
            return False

    async def _do_set_permission_mode(self, client, mode):
        if mode == "bypassPermissions" and not self._bypass_capable:
            # This session can't be elevated to bypass (see _bypass_capable). acceptEdits
            # is the runtime-reachable full-access equivalent HERE: anything else that
            # would prompt is auto-approved by _allow_tool once we're out of plan mode,
            # so the only practical difference is the label. The substituted mode is what
            # gets confirmed to the UI, so the in-chat notice reflects reality.
            mode = "acceptEdits"
        try:
            fn = getattr(client, "set_permission_mode", None)
            if fn is None:   # pre-0.1 SDKs: no runtime switching — keep the mode truthful
                raise RuntimeError("this claude-agent-sdk can't switch permission modes "
                                   "at run time — run update.cmd to install the pinned "
                                   "version")
            try:
                await fn(mode)
            except Exception as first_err:
                # bypassPermissions can be REFUSED at run time even when we launched in it:
                # if managed settings disable it (disableBypassPermissionsMode), the CLI
                # silently launched in a non-bypass mode, so _bypass_capable (derived from
                # the REQUESTED launch mode) was a false positive. Fall back to acceptEdits —
                # the runtime-reachable full-access equivalent here (everything that would
                # prompt is auto-approved by _allow_tool outside plan) — instead of surfacing
                # an error, and remember bypass is unreachable so we skip it next time.
                if mode == "bypassPermissions":
                    self._bypass_capable = False
                    mode = "acceptEdits"
                    await fn(mode)
                elif mode == "auto":
                    # Auto mode can be refused too (an account or model without it), and
                    # unlocking Read-only must not leave the session stuck in plan: on a
                    # definite refusal fall back to "default", the same place
                    # full_access_mode lands when the policy forbids auto (commands that
                    # want out of the sandbox come back as cards), and say so once.
                    # Anything else — a control-request timeout, "availability is not
                    # known yet", an internal error — leaves it unknown whether the CLI
                    # switched, and says nothing about auto: put the CLI back in the mode
                    # the overlay reports (relaunch in it if even that fails), show the
                    # error, and let the toggle be tried again. Dropping the safety review
                    # over a hiccup would be wrong, and so would a CLI quietly in auto
                    # while the toggle says Read-only.
                    if not _auto_refused(first_err):
                        await self._restore_reported_mode(fn)
                        raise first_err
                    try:
                        await fn("default")
                    except Exception:
                        # The fallback can be lost the same way (applied, answer timed
                        # out): same recovery, so the CLI never runs in a mode the
                        # toggle doesn't show.
                        await self._restore_reported_mode(fn)
                        raise
                    mode = "default"
                    if not self._auto_refusal_told:
                        self._auto_refusal_told = True
                        self.ui.put(("system",
                                     "⚠ Auto mode isn't available here, so Claude Code "
                                     "is running in 'default': a command that needs to "
                                     "run outside the sandbox will ask you on a card "
                                     "first."))
                else:
                    raise
            self._permission_mode = mode   # AFTER success only; also survives reconnects
            self.ui.put(("permission_mode", mode))
        except Exception as e:
            self.ui.put(("error", f"permission switch failed: {type(e).__name__}: {e}"))
            self.ui.put(("permission_mode", self._permission_mode))   # re-sync the toggle
        finally:
            self.ui.put(("status", ""))

    async def _restore_reported_mode(self, fn):
        """After a switch whose outcome is unknown, put the CLI back in the mode the overlay
        reports (self._permission_mode), or relaunch in it — with --resume — if even that
        fails. Never raises: the caller re-raises the error the user should see."""
        try:
            await fn(self._permission_mode)
        except Exception:
            try:
                await self._reconnect(
                    note=f"↻ Couldn't confirm the permission switch — reconnecting in "
                         f"{self._permission_mode!r} and resuming the conversation…")
            except Exception:
                pass

    async def _do_set_model(self, client, model):
        try:
            # Switching also goes through the streaming transport, which lags the alias the
            # same way startup does — so resolve the alias to a concrete id here too. Run it
            # in a thread (resolve_model shells out to the CLI) so a cache-miss probe can't
            # block the event loop; fall back to the raw alias on any failure.
            resolved = model
            try:
                resolved = await self._loop.run_in_executor(None, resolve_model, model)
                if not (isinstance(resolved, str) and resolved):
                    resolved = model
            except Exception:
                resolved = model
            # Remember what we switched TO so the statusline reflects the current model
            # (get_context_usage lags the version for [1m] sessions — see _display_model).
            self._resolved_model = resolved
            await client.set_model(resolved)
            await self._emit_usage()
            self.ui.put(("status", ""))   # clear the "switching model…" notice
        except Exception as e:
            self.ui.put(("error", f"set_model failed: {type(e).__name__}: {e}"))

    async def _allow_tool(self, tool_name, input_data, context):
        # Run-time guard for interactive tools this GUI can't service. AskUserQuestion
        # blocks the turn waiting for an answer a no-TTY overlay can't supply — it should
        # already be gone via disallowed_tools (_make_options), but if it ever leaks back
        # in (a skill, a future CLI that ignores that list) DENY it here so the turn can't
        # hang for TOOL_IDLE_TIMEOUT (30 min). The deny message nudges the model to ask its
        # question inline as plain text instead, which the chat renders and the user answers
        # by typing. Falls through to allow if the SDK lacks PermissionResultDeny (then
        # disallowed_tools is the sole line of defence — still enough to stop the call).
        if tool_name in DISALLOWED_TOOLS and PermissionResultDeny is not None:
            return PermissionResultDeny(
                message="This overlay has no interactive question UI. Ask the user your "
                        "question inline as plain text and wait for their typed reply.")
        # Read-only guard: while the active mode is "plan", DENY everything this callback
        # is consulted about. Plan mode lets read-only tools run without asking, so any
        # call that reaches here is a request for MORE power — including ExitPlanMode,
        # the tool plan mode uses to ask for write access. The blanket auto-approve
        # below would grant that and silently lift read-only out from under the user;
        # denying keeps the "Read-only" toggle honest until the user flips it off.
        if self._permission_mode == "plan" and PermissionResultDeny is not None:
            return PermissionResultDeny(
                message="The user has locked this overlay READ-ONLY (plan mode). Don't "
                        "retry the call or try to exit plan mode — present your findings "
                        "as text, and mention that the user can flip the Read-only "
                        "status-bar toggle off if they want you to make the change.")
        # A command that asks to leave the sandbox is the user's call, not the overlay's.
        # Where the machine's policy turns the Bash sandbox on (managed-settings.json:
        # sandbox.enabled), the CLI sends a call carrying dangerouslyDisableSandbox here
        # instead of running it. The blanket auto-approve below would wave it through
        # unseen, so the sandbox the policy asked for would hold only until the model chose
        # to step out of it. Show the exact command on a card and wait for the answer.
        # (Where bypassPermissions is allowed there is no sandbox prompt and this callback
        # is never consulted, so nothing changes there. Where the policy forbids bypass,
        # the overlay launches in auto mode — config.full_access_mode — and Claude Code's
        # safety model answers this prompt itself, so a card appears only when auto mode
        # is unavailable, the user chose a prompting mode, or the CLI hands it back.)
        if tool_name in _SHELL_TOOLS and isinstance(input_data, dict) \
                and input_data.get("dangerouslyDisableSandbox"):
            if PermissionResultDeny is None:
                # An SDK too old to say no can't carry the card's Deny, and approving the
                # call as sent would let it out of the sandbox with nobody's say-so. Allow
                # it only with the flag cleared, so it runs inside the sandbox (or fails
                # there) — never outside it unreviewed.
                return PermissionResultAllow(
                    updated_input={**input_data, "dangerouslyDisableSandbox": False})
            return await self._ask_unsandboxed(input_data)
        # Auto-approve every other tool. permission_mode="bypassPermissions" already does
        # this on most machines, but managed/enterprise installs can DISABLE bypass
        # mode (managed-settings.json: disableBypassPermissionsMode), which makes the
        # CLI fall back to "default" and emit a permission prompt. The overlay is a
        # GUI with no TTY, so an unanswered prompt would just hang the turn forever
        # ("nowhere to approve"). This callback answers those prompts so the overlay
        # works regardless of the host's permission policy. The tool call still shows
        # up as a chip in the chat via the normal streaming path, so it isn't silent.
        return PermissionResultAllow()

    async def _ask_unsandboxed(self, input_data):
        """Put one command that wants to run outside the sandbox in front of the user and
        return their answer. Allow / Deny only — there is no "for this session", because
        that would be the blanket approval the card exists to replace. An unanswered card
        declines itself before the turn's idle budget (TOOL_IDLE_TIMEOUT) would call the
        transport dead."""
        self._approval_seq += 1
        rid = f"claude-{self._approval_seq}"
        fut = asyncio.get_running_loop().create_future()
        self._approvals[rid] = fut
        self.ui.put(("approval", {
            "rid": rid, "kind": "unsandboxed",
            "command": str(input_data.get("command") or ""),
            "reason": str(input_data.get("description") or "")}))
        # (No cwd: the shell tool keeps a `cd` from an earlier call, so the launch folder
        # could name the wrong place for a relative path.)
        try:
            decision = await asyncio.wait_for(fut, APPROVAL_TIMEOUT)
        except asyncio.CancelledError:
            # The CLI withdrew the request (the SDK cancels this callback): retire the card
            # now, or a click before the turn ends would mark a dead request "Allowed".
            self.ui.put(("approval_resolved", {"rid": rid, "note": "— withdrawn"}))
            raise
        except (asyncio.TimeoutError, TimeoutError):
            self.ui.put(("approval_resolved",
                         {"rid": rid, "note": "— no answer, so it didn't run"}))
            return PermissionResultDeny(
                message="The user did not answer the approval card, so this command did "
                        "not run. Don't retry it; tell them what is still waiting on it.")
        finally:
            self._approvals.pop(rid, None)
        if decision == "accept":
            return PermissionResultAllow()
        return PermissionResultDeny(
            message="The user declined to run this command outside the sandbox. Don't "
                    "retry it or reach the same effect another way; say what you couldn't "
                    "do and carry on with whatever doesn't need it.")

    def _make_options(self) -> ClaudeAgentOptions:
        opts = dict(
            permission_mode=self._permission_mode, cwd=WORKING_DIR, model=self._resolved_model,
            can_use_tool=self._allow_tool,
            include_partial_messages=True,
            # exclude_dynamic_sections strips the per-turn-changing bits (cwd, git
            # status, auto-memory) out of the preset system prompt so the big static
            # prefix stays byte-stable → prompt-cache hits survive across turns.
            system_prompt={"type": "preset", "preset": "claude_code",
                           "append": SYSTEM_APPEND, "exclude_dynamic_sections": True},
        )
        opts["max_buffer_size"] = MAX_BUFFER_SIZE
        # Always pipe the CLI's stderr — under pythonw an inherited stderr doesn't exist and
        # a startup warning is then fatal. See _on_cli_stderr.
        opts["stderr"] = self._on_cli_stderr
        cli = _native_cli()
        if cli:
            # Pin the CLI on PATH. Left unset, the SDK prefers a `claude.exe` bundled INSIDE
            # its own wheel, which only moves when the SDK is reinstalled — so `claude
            # update` (and the overlay's own CLI-update notice) upgrade a copy the overlay
            # never runs, and a model newer than the bundled CLI fails with "API Error: 400
            # Claude Code 2.1.150 does not support this model". modelresolve also probes
            # shutil.which("claude"), so this keeps the probe and the session on ONE CLI.
            opts["cli_path"] = cli
        if self._effort:
            # Same dial as the CLI's --effort flag, scoped to this overlay session. ""
            # passes nothing, so the CLI keeps honouring the user's own settings.json
            # effortLevel. The instance value, not config.EFFORT: the ⚡ menu changes it at
            # run time and every reconnect must carry the CURRENT choice (see set_effort).
            # extra_args is the SDK's raw-flag passthrough.
            opts["extra_args"] = {"effort": self._effort}
        if DISALLOWED_TOOLS:
            # Remove interactive tools the overlay can't service (AskUserQuestion) from the
            # tool schema entirely, so the model can't call them and hang the turn — it asks
            # inline as text instead. See config.DISALLOWED_TOOLS + _allow_tool's guard.
            opts["disallowed_tools"] = list(DISALLOWED_TOOLS)
        if SKILLS is not None:
            # Enable Agent SDK skills (e.g. the slide-check skill). The SDK only injects the
            # Skill tool + sets setting_sources=["user","project"] when this is provided; left
            # unset the overlay discovers no skills at all. A list enables only those skills.
            opts["skills"] = SKILLS
        if self._resume_session_id:
            # Relaunch INTO a previous conversation: the launch-time Resume button, or
            # a reconnect carrying the live session across a dead transport (_reconnect).
            opts["resume"] = self._resume_session_id
        if MCP_SERVERS:
            # The servers the overlay declares for ITSELF (config.MCP_SERVERS, empty by
            # default). Under strict_mcp_config below this is the ONLY way an MCP server
            # reaches the overlay — which is the point: one wanted server (Notion) instead
            # of inheriting all sixty. Remote ones must already be authenticated in the CLI
            # (`claude mcp login <name>`); we pass config, never credentials.
            opts["mcp_servers"] = dict(MCP_SERVERS)
        # Read-only must stay what it was before auto mode came in: plan mode with nothing
        # granted behind the overlay's back. Claude Code's default lets its auto-mode
        # classifier answer some requests while in plan (useAutoModeDuringPlan), which
        # would settle a leave-the-sandbox request before _allow_tool's Read-only refusal
        # ever saw it. Turned off for the overlay's own session only (a flag-level
        # setting: it can't loosen anything a managed policy sets).
        opts["settings"] = json.dumps({"useAutoModeDuringPlan": False})
        if STRICT_MCP_CONFIG:
            # Use ONLY the MCP servers defined here (usually none), ignoring the user's
            # filesystem config. Without this the spawned CLI loads every MCP server from
            # ~/.claude.json and injects all their tool schemas — measured at 72K tokens
            # (36% of Haiku's 200K window) on one machine with many MCP servers, gone
            # before the first message. setting_sources
            # alone does NOT stop this; the CLI loads MCP servers via a separate path.
            opts["strict_mcp_config"] = True
        # Some kwargs (max_buffer_size, can_use_tool, strict_mcp_config) only exist on newer
        # SDKs. Strip any the installed SDK rejects, one at a time, so an older install still
        # loads (with reduced features) instead of failing to construct options at all.
        # The victim is whichever kwarg the TypeError NAMES (the list order below is only the
        # last-resort tiebreak when the message names none of them), so an old SDK that
        # rejects strict_mcp_config loses just that: the declared mcp_servers survive unless
        # mcp_servers is itself what the SDK rejects.
        droppable = ["strict_mcp_config", "max_buffer_size", "can_use_tool",
                     "include_partial_messages", "skills", "disallowed_tools", "resume",
                     "mcp_servers", "extra_args", "stderr", "settings"]
        self._last_dropped = []
        while True:
            try:
                return ClaudeAgentOptions(**opts)
            except TypeError as e:
                victim = next((k for k in droppable if k in opts and k in str(e)), None)
                if victim is None:
                    victim = next((k for k in droppable if k in opts), None)
                if victim is None:
                    raise
                self._last_dropped.append(victim)
                opts.pop(victim, None)

    def run(self):
        # Bounded auto-restart: even if _amain falls over entirely (e.g. the event loop
        # dies), bring it back so the overlay self-heals instead of becoming a zombie
        # window that never answers again.
        dbg("worker_start")
        # Resolve the family alias (e.g. "opus") to a concrete id ONCE, here in the worker
        # thread before the event loop spins up — the streaming transport otherwise runs a
        # version-behind model (see modelresolve). A cache hit / any failure is ~instant; only
        # a cache miss (first launch, or after a CLI upgrade) blocks this thread — not the UI —
        # for one short probe turn (~15s). The status note is set+cleared around it, so it's
        # invisible on the fast path but explains the rare wait. Guarded so resolution can
        # never stop the worker from starting; on failure we keep the raw alias.
        self.ui.put(("status", "finding latest model…"))
        try:
            resolved = resolve_model(MODEL)
            if isinstance(resolved, str) and resolved:
                self._resolved_model = resolved
            if self._resolved_model != MODEL:
                dbg("model_resolved", {"alias": MODEL, "id": self._resolved_model})
        except Exception as e:
            dbg("model_resolve_err", f"{type(e).__name__}: {e}")
        finally:
            self.ui.put(("status", ""))
        attempts = 0
        last_start = 0.0
        while self._running and attempts < 5:
            now = time.monotonic()
            if last_start and now - last_start > 180:
                attempts = 0           # survived a stable stretch → forget old failures, so
                                       # rare crashes spread over a long session don't add up
                                       # to a permanent "stopped" state (storm-based, not lifetime)
            last_start = now
            attempts += 1
            try:
                asyncio.run(self._amain())
                return                      # _amain returned cleanly (stop requested)
            except BaseException as e:  # pragma: no cover  (BaseException: e.g. CancelledError)
                self.ui.put(("error", f"worker restarting after: {type(e).__name__}: {e}"))
                self._client = None
                time.sleep(0.5)
            finally:
                # asyncio.run() closed this loop; null it so interrupt()/set_model() don't
                # schedule onto a dead loop before the next iteration sets a fresh one.
                self._loop = None
        if self._running:
            self.ui.put(("error", "Claude worker stopped after repeated failures — "
                                  "please restart the overlay."))

    async def _amain(self):
        self._loop = asyncio.get_running_loop()
        await self._open()
        while self._running:
            try:
                kind, payload = await self._loop.run_in_executor(None, self.req.get)
            except Exception:
                continue
            if kind == "stop":
                break
            # Each request is fully guarded: a failure here must never break the loop
            # (that would leave the UI waiting on a worker that's gone). Worst case we
            # reconnect and keep serving.
            try:
                if kind == "reset":
                    await self._close()
                    self._saw_stream = False
                    self._session_id = None          # Clear = deliberate discard: neither a
                    self._resume_session_id = None   # reconnect nor the next launch may
                    self._resume_expected = None     # resurrect the wiped conversation (and
                                                     # no stale expectation fires resume_lost)
                    await self._open()
                    self.ui.put(("reset_done", None))
                elif kind == "ask":
                    await self._run_turn(payload)
                elif kind == "compact":
                    await self._run_compact()
                elif kind == "resume":
                    await self._do_resume(payload)
                elif kind == "set_model":
                    if self._client is None:
                        self.ui.put(("error", "Not connected to Claude yet — can't switch model."))
                        self.ui.put(("status", ""))
                    else:
                        await self._do_set_model(self._client, payload)
                elif kind == "set_permission_mode":
                    if self._client is None:
                        self.ui.put(("error", "Not connected to Claude yet — can't switch permissions."))
                        self.ui.put(("status", ""))
                    else:
                        await self._do_set_permission_mode(self._client, payload)
                elif kind == "set_effort":
                    await self._do_set_effort(payload)   # handles the not-yet-connected case itself
            except asyncio.CancelledError:
                # a cancel (Stop / transport teardown) must not break the loop or be
                # mistaken for a fatal error — CancelledError is BaseException, not
                # Exception, so it would otherwise escape and kill the worker.
                self.ui.put(("turn_done", None))
            except BaseException as e:
                self.ui.put(("error", f"{type(e).__name__}: {e}"))
                self.ui.put(("turn_done", None))
                await self._reconnect()
        await self._close()

    async def _reconnect(self, note=None):
        """Tear down a broken client and stand up a working one so the next turn works.
        When the session id is known, reconnect WITH it (--resume) so the conversation
        survives the transport dying — historically this path silently cost the user
        their whole context. Only a failed resume falls back to a fresh session (and
        _open announces that fallback).

        `note` replaces the default "connection hiccup" line: a credential-driven recycle
        is not a transport failure, and saying so would misattribute the cause."""
        sid = self._session_id
        self.ui.put(("system",
                     note if note else
                     "↻ Connection hiccup — reconnecting and resuming the conversation…"
                     if sid else
                     "↻ Connection hiccup — reconnected with a fresh session."))
        try:
            await self._close()
        except Exception:
            pass
        self._saw_stream = False
        self._resume_session_id = sid
        self._resume_expected = sid   # same silent-fresh backstop as the Resume button
        await self._open()

    async def _do_resume(self, session_id):
        """Swap the live client for one launched with --resume <id>: the previous
        conversation's context comes back (the transcript is not re-streamed, but the
        model remembers all of it). Driven by the UI's launch-time Resume button; the
        button waits for the ('resumed'/'resume_failed') outcome to restyle itself."""
        sid = str(session_id)
        await self._close()
        self._saw_stream = False
        self._resume_session_id = sid
        self._resume_expected = sid   # verified against the CLI's first streamed id below
        await self._open()            # a failed resume falls back to a fresh session there
        # Report off _resume_ok, not `_session_id == sid`: _open force-sets _session_id to
        # the pending id on any successful connect, so that comparison always held and
        # validated nothing. _resume_ok is True only when --resume was actually honoured;
        # the streamed-init check in _set_session then catches a CLI that accepted --resume
        # but silently started fresh (→ resume_lost).
        if self._client is not None and self._resume_ok:
            self.ui.put(("session", sid))
            self.ui.put(("resumed", None))
        else:
            self._resume_expected = None
            self.ui.put(("resume_failed", None))
        self.ui.put(("status", ""))

    def _set_session(self, sid):
        """Track the CLI's id for the current conversation (init/result messages carry
        it) and tell the UI, which persists it per completed turn — that record is what
        the next launch's Resume offer and _reconnect's context preservation run on."""
        if not sid:
            return
        sid = str(sid)
        expected, self._resume_expected = self._resume_expected, None
        if expected is not None and sid != expected:
            # We launched with --resume <expected>, but the CLI's FIRST streamed message
            # reports a different id: it accepted --resume yet silently started a fresh
            # conversation (a pruned session, or an older CLI that warns-and-continues
            # rather than raising). The earlier optimistic "resumed" is therefore wrong —
            # the old context is gone. Tell the UI so it can correct the claim; the id
            # update just below then makes this fresh session the resumable one.
            self.ui.put(("resume_lost", None))
        if sid != self._session_id:
            self._session_id = sid
            self.ui.put(("session", sid))

    async def _open(self):
        """Stand up a client. When a resume id is pending (Resume button, reconnect), a
        failed resume-connect falls back to ONE fresh attempt — a vanished session file
        must degrade to a fresh conversation, never to 'can't connect at all'."""
        resuming = bool(self._resume_session_id)
        if resuming:
            self._resume_ok = False          # set True only on a genuine --resume connect
        ok = await self._open_once(quiet=resuming)
        if ok:
            if resuming:
                if "resume" in self._last_dropped:
                    # The installed SDK is too old for the `resume` kwarg: _make_options
                    # stripped it, so this "successful" connect is a FRESH session, not
                    # the resumed one. Report it as a resume failure — otherwise the
                    # caller announces "resumed" for a conversation that never loaded.
                    self._resume_session_id = None
                    self._resume_expected = None
                    self._session_id = None      # this connect is FRESH, not the resumed id
                    # Anything the UI remembers ABOUT the old conversation (the screenshot
                    # dedupe cache) is now about a context that no longer exists.
                    self.ui.put(("session_replaced", None))
                    self.ui.put(("system",
                        "⚠ Your claude-agent-sdk is too old to resume a conversation "
                        "(no --resume support) — started a fresh session. Run update.cmd "
                        "to keep conversations across restarts."))
                    return
                # The conversation continues under this id until the CLI's init/result
                # messages report the continuation id (see _set_session), which also
                # backstops the case where the CLI silently started fresh.
                self._session_id = self._resume_session_id
                self._resume_ok = True
            self._resume_session_id = None
            return
        if resuming:
            self._resume_session_id = None
            self._resume_expected = None
            self._session_id = None      # the fresh fallback is a NEW conversation: drop the
                                         # pending id so a later _reconnect can't --resume a
                                         # session this client never had (invariant: _session_id
                                         # is the CURRENT conversation; set when it next streams)
            self.ui.put(("system", "⚠ Couldn't resume the previous conversation (its "
                                   "session may have been cleaned up) — starting fresh."))
            await self._open_once()

    async def _open_once(self, quiet=False):
        self._stderr_tail.clear()   # a failure below should quote THIS launch, not the last one
        try:
            self._client = ClaudeSDKClient(options=self._make_options())
            self._bypass_capable = (self._permission_mode == "bypassPermissions")
            # Bound the connect: a wedged transport (TLS MITM, half-open socket, CLI stuck on
            # a prompt) would otherwise hang the worker here forever, where no reconnect/restart
            # guard can reach it. A timeout degrades to the normal "couldn't start" path.
            # Run it as a tracked task so shutdown() can cancel it (see shutdown/_lifecycle_task).
            self._lifecycle_task = asyncio.ensure_future(self._client.connect())
            try:
                await asyncio.wait_for(self._lifecycle_task, CONNECT_TIMEOUT)
            finally:
                self._lifecycle_task = None
            # Pin the credential fingerprint to THIS subprocess's view of the tokens. Taken
            # after the connect so a refresh the CLI performs during startup is already
            # included — otherwise every first turn would look like "credentials changed".
            # block=True: on macOS the fingerprint comes from the keychain, which is read in
            # the background and cached — an unread or pre-connect copy is no baseline. We
            # are on the worker thread, so waiting for the read costs the UI nothing.
            self._creds_sig = authstate.signature(block=True)
            await self._fix_rejected_effort_flag()
            self.ui.put(("ready", None))
            # Context usage is informative only; do not block the first queued prompt on
            # an extra CLI round-trip during startup/reconnect.
            try:
                self._loop.create_task(self._emit_usage())
            except Exception:
                pass
            return True
        except BaseException as e:   # incl. CancelledError — _open_once must never propagate
            self._client = None
            if not isinstance(e, asyncio.CancelledError) and self._effort_flag_refused():
                # Relaunching with the same flag fails the same way on every message, so
                # the overlay sat on a red error until the user picked a level by hand.
                # Fall back to the CLI's own default and launch again — once: with no
                # effort set there is no flag left to refuse.
                level, self._effort = self._effort, ""
                dbg("effort_flag_refused", level)
                self.ui.put(("effort", ""))
                self.ui.put(("system",
                    f"⚡ This Claude Code CLI is too old for effort '{level}' — running at "
                    "its default instead. Update Claude Code (`claude update`) to use it."))
                return await self._open_once(quiet=quiet)
            if not isinstance(e, asyncio.CancelledError) and self._auto_flag_refused():
                # The same, for a CLI too old to know auto mode (chosen for full access
                # where the policy forbids bypass): it would refuse every relaunch alike.
                # "default" is where full_access_mode lands without auto. Once: a
                # "default" launch can't trip this again.
                self._permission_mode = "default"
                dbg("auto_flag_refused", "")
                self.ui.put(("system",
                    "⚠ This Claude Code CLI is too old for auto mode — running in "
                    "'default', so a command that needs to run outside the sandbox will "
                    "ask you on a card first. Update Claude Code (`claude update`)."))
                self._auto_refusal_told = True
                return await self._open_once(quiet=quiet)
            if quiet:
                # A resume attempt: _open announces the fallback itself; the raw error
                # would only alarm (the retry right after it usually succeeds).
                dbg("open_quiet_fail", f"{type(e).__name__}: {e}")
                return False
            if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
                self.ui.put(("error",
                    f"Connecting to Claude timed out after {CONNECT_TIMEOUT}s. The next "
                    "message will try again. (Check your network / `claude --version`.)"))
            elif isinstance(e, TypeError):   # ClaudeAgentOptions rejected a kwarg → SDK too old
                self.ui.put(("error",
                    f"Your claude-agent-sdk looks too old ({type(e).__name__}: {e}). "
                    "Run update.cmd to install the version this release was tested with."))
            elif authstate.is_auth_error_text(e):
                # The CLI itself refused on authentication — the generic "is it installed?"
                # advice below would send the user looking in the wrong place entirely.
                self._auth_error_seen = True
                self.ui.put(("error",
                    f"Claude CLI can't authenticate: {e}\nSign in again in a terminal:  "
                    "claude auth login   (then send your message again — the overlay picks "
                    "the new login up on its own)."))
            else:
                tail = "\n".join(list(self._stderr_tail)[-6:])
                self.ui.put(("error",
                    f"Could not start Claude: {type(e).__name__}: {e}\n"
                    + (f"CLI said:\n{tail}\n" if tail else "") +
                    "Is the `claude` CLI installed and logged in? Run `claude --version` "
                    "in a terminal; if it's missing, run setup.cmd (or `irm "
                    "https://claude.ai/install.ps1 | iex`), then `claude` to /login."))
            return False

    @staticmethod
    def _model_family(m):
        """The bare family ('opus'/'sonnet'/'haiku') of a model id or alias, else the
        lowercased string. Lets us tell 'same family, the version just lags' apart from a
        genuine cross-family override."""
        m = (m or "").lower()
        for fam in ("opus", "sonnet", "haiku", "fable"):
            if fam in m:
                return fam
        return m

    def _display_model(self, served=None):
        """The model id to show in the statusline.

        Prefer self._resolved_model — the concrete id the overlay requested and, per
        verification, actually runs (e.g. 'claude-opus-4-8[1m]'): it carries the right
        VERSION *and* the [1m] context badge. Deliberately do NOT trust
        get_context_usage()['model']: on a 1M session it lags the version — it reports
        'claude-opus-4-7[1m]' while 'claude-opus-4-8' is really serving the turn (confirmed
        via AssistantMessage.model). Only defer to a `served` id from a DIFFERENT family
        (a managed-settings override, or a resolution that fell back to the raw alias and
        genuinely ran the older model) so we never hide a real override."""
        want = self._resolved_model
        if served and want and self._model_family(served) != self._model_family(want):
            return served
        return want or served

    async def _emit_usage(self):
        """Push current model + context-window usage % to the UI statusline."""
        # Capture the client we're measuring. A turn's finally schedules this against the
        # *current* client; if a Clear/reconnect swaps the client out while the (slow,
        # round-trips to the CLI) get_context_usage() is in flight, the result describes a
        # session that no longer exists. Emitting it would overwrite the fresh post-reset
        # baseline with the OLD conversation's high % — the "Clear didn't drop context" bug.
        client = self._client
        if client is None:
            return
        try:
            u = await asyncio.wait_for(client.get_context_usage(), timeout=6)
            if client is not self._client:   # reset/reconnect happened mid-flight → stale
                return
            served = u.get("model") if isinstance(u, dict) else None
            # Show the model we actually run, not get_context_usage's version-lagging field
            # (it reports 4-7[1m] on a 4-8 [1m] session — see _display_model). `served` is
            # passed only so a real cross-family override still surfaces.
            dm = self._display_model(served=served)
            if dm:
                self.ui.put(("model", dm))
            if isinstance(u, dict):
                tot = u.get("totalTokens")
                if isinstance(tot, (int, float)) and tot > 0:
                    self._ctx_tokens = int(tot)
                    # Sent alongside the percentage, not folded into it: the UI prices a
                    # would-be /compact off the absolute size, and "ctx" has to stay a bare
                    # number for everything already reading it.
                    self.ui.put(("ctx_tokens", self._ctx_tokens))
                if u.get("percentage") is not None:
                    self.ui.put(("ctx", u["percentage"]))
        except Exception:
            pass

    async def _close(self):
        # Null the handle FIRST so a disconnect that hangs (bounded below) can't leave the
        # rest of the worker pointing at a half-dead client.
        client, self._client = self._client, None
        if client is not None:
            self._lifecycle_task = asyncio.ensure_future(client.disconnect())
            try:
                await asyncio.wait_for(self._lifecycle_task, DISCONNECT_TIMEOUT)
            except Exception:
                pass
            finally:
                self._lifecycle_task = None

    async def _auth_recycle(self):
        """Recycle the CLI subprocess when its cached login can no longer be trusted, so the
        next turn runs against the CURRENT tokens instead of a superseded copy.

        Two triggers, both cheap (one stat()):
          * the credential file changed since we connected — ANY process's token refresh, or
            the user re-logging in from a terminal, rewrites it, and a CLI we have held open
            since before that may still be using what it read at startup;
          * the previous turn failed with an auth error — that login is dead inside THIS
            subprocess (the CLI marks a failed refresh token dead in an in-memory set) but a
            fresh subprocess starts without that set. Tried at most ONCE per failure, so a
            login that is dead everywhere (blanked on disk) can't become a reconnect loop —
            that case is what the UI's auth gate reports instead.
        Both reconnects carry --resume, so the conversation survives either way."""
        sig = authstate.signature()
        if self._creds_sig is None and sig is not None and sig[0] == "keychain":
            # No baseline: the keychain couldn't be read when we connected (locked, or slow
            # to answer). Take the first fingerprint that does arrive as the baseline —
            # there is nothing to compare it with, so it is not a rotation and must not
            # reconnect — or no later change could ever be noticed. Keychain only: where
            # the credentials are a file, "no file at connect" keeps meaning what it always
            # has (a login that isn't this kind — API key, Bedrock — and is never recycled).
            self._creds_sig = sig
        rotated = (sig is not None and self._creds_sig is not None and sig != self._creds_sig)
        if rotated:
            self._creds_sig = sig
        if self._client is None:
            return          # nothing to recycle — _run_turn opens a fresh client right below
        if rotated:
            dbg("auth_recycle", "credential file changed since connect")
            await self._reconnect(note="↻ The Claude CLI login was refreshed elsewhere — "
                                       "reconnecting so this session uses the current one "
                                       "(your conversation is kept).")
        elif self._auth_error_seen and not self._auth_recycled:
            self._auth_recycled = True
            dbg("auth_recycle", "retrying once after an auth error")
            await self._reconnect(note="↻ Restarting the Claude CLI session to clear a stale "
                                       "login (your conversation is kept).")

    async def _run_turn(self, payload):
        text, image_paths = payload if isinstance(payload, tuple) else (payload, [])
        dbg("turn_start", f"imgs={len(image_paths or [])} | {str(text)[:120]}")
        _dbg_stream_last[0] = 0.0   # force this turn's FIRST delta to log → measures time-to-first-token
        _dbg_think_last[0] = 0.0    # and its first thinking token → time-to-first-thinking
        # ── Debug-only test hook, gated by CLAUDE_OVERLAY_DEBUG_LOG so it's inert in normal use
        #    (without the env var, `/simerror` is just sent to Claude as ordinary text). It emits a
        #    synthetic errored ResultMessage so the "last turn ended with an error (<reason>)" UI
        #    can be exercised without a real API failure. Presets: (none)=overloaded, max, exec,
        #    rate; any other word is used verbatim as the subtype.
        ts = text.strip() if isinstance(text, str) else ""
        if DEBUG_LOG and (ts == "/simerror" or ts.startswith("/simerror ")):
            arg = ts[len("/simerror"):].strip()
            presets = {
                "":     ("overloaded_error", "The model was overloaded (HTTP 529). Transient — the next turn retries."),
                "max":  ("error_max_turns", None),
                "exec": ("error_during_execution", "A tool call failed during execution."),
                "rate": ("rate_limit_error", "Rate limited (HTTP 429)."),
            }
            sub, detail = presets.get(arg, (arg, None))
            self.ui.put(("system", f"(test: simulating an errored result — subtype={sub})"))
            self.ui.put(("result", {"is_error": True, "subtype": sub, "result": detail,
                                    "stop_reason": None, "cost": None}))
            self.ui.put(("turn_done", None))
            return
        # Before spending the turn, make sure the subprocess isn't running on a login that
        # has been superseded or already rejected (see _auth_recycle). Guarded: a failure in
        # here must never cost the user their message.
        try:
            await self._auth_recycle()
        except Exception as e:
            dbg("auth_recycle", f"skipped: {type(e).__name__}: {e}")
        if self._client is None:        # initial connect failed earlier — try once more
            await self._open()
        if self._client is None:
            self.ui.put(("error", "Not connected to Claude. Check `claude --version`."))
            self.ui.put(("turn_done", None))
            return
        agen = None
        try:
            await asyncio.wait_for(
                self._client.query(self._build_query(text, image_paths)), QUERY_TIMEOUT)
            blocks: dict = {}
            tool_active = False
            # Iterate the stream item-by-item under an idle timeout instead of a bare
            # `async for`: if the transport goes silent forever (dead CLI, wedged socket)
            # the turn would otherwise hold "thinking…" indefinitely. A gap longer than the
            # idle budget is treated as a broken transport → reconnect. Once a tool call is in
            # flight we switch to a much longer budget so a legitimately silent long-running
            # tool (a big build/test that streams nothing for minutes) isn't mistaken for dead.
            agen = self._client.receive_response()
            while True:
                budget = TOOL_IDLE_TIMEOUT if tool_active else RECV_IDLE_TIMEOUT
                try:
                    msg = await asyncio.wait_for(agen.__anext__(), budget)
                except StopAsyncIteration:
                    break
                if not tool_active and self._msg_has_tool(msg):
                    tool_active = True
                self._dispatch(msg, blocks)
        except asyncio.CancelledError:
            # Stop button / interrupt() / transport cancel — end this turn cleanly.
            # (BaseException, so it'd otherwise escape every `except Exception` and the
            # worker thread would die permanently.) Don't reconnect; shutdown is queue-driven.
            self.ui.put(("system", "⏹ stopped."))
        except (asyncio.TimeoutError, TimeoutError):
            # query() wedged or the stream went silent past the idle budget → the transport
            # is effectively dead; rebuild it so the next turn works instead of hanging here.
            self.ui.put(("error", "Claude stopped responding — reconnecting with a fresh session."))
            await self._reconnect()
        except BaseException as e:
            self.ui.put(("error", f"{type(e).__name__}: {e}"))
            # a decode/connection/process error means the transport is dead — the client
            # is unusable now, so rebuild it before the next turn instead of erroring
            # forever (the classic "it crashed and won't respond anymore" symptom).
            if isinstance(e, (CLIJSONDecodeError, CLIConnectionError, ProcessError, ClaudeSDKError)):
                await self._reconnect()
        finally:
            # Finalize the response stream. wait_for cancelling __anext__() does NOT close the
            # async generator, so without this the SDK's reader task / stdout pipe can be left
            # half-open (a leak, or a later disconnect() that hangs). Bounded so a broken close
            # can't reintroduce a hang.
            if agen is not None:
                aclose = getattr(agen, "aclose", None)
                if aclose is not None:
                    try:
                        await asyncio.wait_for(aclose(), DISCONNECT_TIMEOUT)
                    except BaseException:
                        pass
            self._drop_approvals()
            self.ui.put(("turn_done", None))
            # Refresh context% off the critical path: schedule it rather than
            # awaiting, so the UI leaves "thinking…" the instant the reply ends
            # instead of after an extra round-trip.
            try:
                self._loop.create_task(self._emit_usage())
            except Exception:
                pass

    async def _run_compact(self):
        """Compact the conversation by sending the CLI's `/compact` command. Compaction
        streams only system/user messages (status → compact_boundary → the re-injected
        summary → an empty result) — no assistant answer — so we DON'T render the stream as
        chat. We just signal start/finish to the UI (which animates a CLI-style spinner) and
        capture the compact_boundary's pre/post token counts for the result line."""
        if self._client is None:        # not connected yet — try once
            await self._open()
        if self._client is None:
            self.ui.put(("compact_done",
                         {"status": "error", "meta": None,
                          "detail": "not connected (check `claude --version`)"}))
            return
        # Size of what we're about to compact → the UI predicts how long this run will
        # take from how long past runs of a similar size took (the CLI sends no progress).
        self.ui.put(("compacting", {"pre_tokens": self._ctx_tokens}))
        agen = None
        meta = None
        status = "ok"
        detail = None
        result_signal = None                # the CLI's own compact_result flag, if it sends one
        try:
            await asyncio.wait_for(self._client.query("/compact"), QUERY_TIMEOUT)
            agen = self._client.receive_response()
            while True:
                try:
                    msg = await asyncio.wait_for(agen.__anext__(), COMPACT_IDLE_TIMEOUT)
                except StopAsyncIteration:
                    break
                info = self._compact_meta(msg)
                if info is not None:
                    meta = info
                sig = self._compact_result_signal(msg)
                if sig is not None:
                    result_signal = sig
            # The stream finished cleanly — but "no exception" is NOT "it compacted". Confirm it:
            # trust the CLI's compact_result=="success" flag, OR a compact_boundary that shows the
            # context actually shrank (post < pre). Otherwise report "unconfirmed" rather than
            # claiming success (e.g. the CLI declined / nothing to compact / a silent internal fail).
            shrank = bool(meta and meta.get("pre_tokens") and meta.get("post_tokens")
                          and meta["post_tokens"] < meta["pre_tokens"])
            if result_signal == "success" or shrank:
                status = "ok"
            else:
                status = "unconfirmed"
                detail = (f"CLI reported compact_result={result_signal!r}"
                          if result_signal is not None
                          else "no success signal or token reduction seen")
        except asyncio.CancelledError:
            status = "cancelled"        # Stop / Clear interrupted it — conversation unchanged
        except (asyncio.TimeoutError, TimeoutError):
            status = "timeout"
            await self._reconnect()
        except BaseException as e:
            status = "error"
            detail = f"{type(e).__name__}: {e}"
            if isinstance(e, (CLIJSONDecodeError, CLIConnectionError, ProcessError, ClaudeSDKError)):
                await self._reconnect()
        finally:
            if agen is not None:
                aclose = getattr(agen, "aclose", None)
                if aclose is not None:
                    try:
                        await asyncio.wait_for(aclose(), DISCONNECT_TIMEOUT)
                    except BaseException:
                        pass
            self.ui.put(("compact_done", {"status": status, "meta": meta, "detail": detail}))
            try:
                self._loop.create_task(self._emit_usage())
            except Exception:
                pass

    def _emit_quota(self, info):
        """Push the CLI's own rate-limit reading to the UI.

        This is the only number that tracks what actually ENDS a session. The context gauge
        measures how big the conversation is; the allowance is spent by every message and
        isn't given back when Clear or /compact shrink the conversation again — so a window
        sitting at 2% can sit beside an allowance that's nearly gone. The CLI emits this
        whenever the status transitions, and the SDK models it as RateLimitEvent.

        Read by attribute, never by import: an SDK without these types simply never reaches
        this method, and one that adds fields to RateLimitInfo doesn't break it."""
        # A status string is the one field the CLI always sends, so its absence means this
        # isn't a reading at all. Without the guard getattr-with-default would happily build
        # an all-None payload, and the UI would take that for a genuine transition to an
        # unknown status — re-arming a warning it had already given.
        if not isinstance(getattr(info, "status", None), str):
            return
        try:
            util = getattr(info, "utilization", None)
            payload = {"status": getattr(info, "status", None),
                       "utilization": float(util) if isinstance(util, (int, float)) else None,
                       "resets_at": getattr(info, "resets_at", None),
                       "window": getattr(info, "rate_limit_type", None)}
        except Exception:
            return
        dbg("quota", "status=%s util=%s window=%s"
            % (payload["status"], payload["utilization"], payload["window"]))
        self.ui.put(("quota", payload))

    @staticmethod
    def _compact_meta(msg):
        """Pull {pre_tokens, post_tokens, duration_ms, trigger} from a compact_boundary
        system message (the authoritative before/after sizes), else None. Identified by
        class name so this doesn't depend on importing the SDK's message types."""
        if type(msg).__name__ != "SystemMessage":
            return None
        if getattr(msg, "subtype", None) != "compact_boundary":
            return None
        data = getattr(msg, "data", None)
        md = data.get("compact_metadata") if isinstance(data, dict) else None
        if not isinstance(md, dict):
            return None
        return {"pre_tokens": md.get("pre_tokens"), "post_tokens": md.get("post_tokens"),
                "duration_ms": md.get("duration_ms"), "trigger": md.get("trigger")}

    @staticmethod
    def _compact_result_signal(msg):
        """The CLI's own success flag: a status system message carries
        `compact_result: "success"` (or an error string) once compaction settles.
        Returns that value, or None for messages that don't carry it."""
        if type(msg).__name__ != "SystemMessage":
            return None
        data = getattr(msg, "data", None)
        if not isinstance(data, dict):
            return None
        cr = data.get("compact_result")
        return cr if cr else None

    def _build_query(self, text: str, image_paths: list):
        """Return the prompt for client.query(). With inline attachments we yield a
        structured user message (text + per-file content blocks) so the model sees
        them directly — no per-turn Read round-trip. Otherwise a plain string (the
        legacy "Read the PNG path" flow builds its own text upstream).

        Each path becomes one of: an image block (IMAGE_EXTS, base64 — the screen/
        paste path this used to be the whole method), a PDF document block (native —
        Claude extracts text and renders pages server-side, no local parsing needed),
        or a text block (.docx/.pptx — the API has no native block for either, so the
        text is pulled out locally with python-docx/python-pptx; charts, layout and
        embedded images don't survive)."""
        if IMAGE_INPUT != "inline" or not image_paths:
            return text
        content: list = []
        if text:
            content.append({"type": "text", "text": text})
        why = []         # "name - reason" per rejected path; a count alone can't be acted on
        total = 0        # RAW bytes on disk, not the base64 that goes on the wire: encoding
                         # inflates by 4/3, so a 24MB budget spend is ~32MB of `source.data`.
                         # The caps are expressed in raw bytes too (MAX_INLINE_IMAGE_BYTES et
                         # al), so the comparison is consistent — but do not read `total` as
                         # "size of the request".
        doc_chars = 0    # characters of EXTRACTED text (.docx/.pptx) — a separate budget
                         # because the two are not commensurable. A 40MB deck can extract to
                         # two paragraphs, and 400k characters of extracted text weigh almost
                         # nothing against MAX_INLINE_TOTAL_BYTES while costing ~100k tokens.
                         # Charging text to the byte budget would let the flood through.
        attached = 0     # blocks actually built. NOT len(seen): counting paths meant a file
                         # that failed still SPENT a slot, so one corrupt document could
                         # evict a valid image later in the same turn and the turn went out
                         # under its own cap.
        seen = set()
        for p in image_paths:
            if p in seen:           # dedupe repeated paths (same screenshot/paste twice)
                continue
            seen.add(p)
            if attached >= MAX_INLINE_IMAGES:   # cap count per turn — all kinds, see config
                why.append(f"{Path(p).name} — over the {MAX_INLINE_IMAGES}-attachment "
                           f"limit for one message")
                continue
            # Each helper reports its OWN reason, because only it knows which of four
            # unrelated things went wrong. A single hedged sentence per branch ("too large,
            # or unreadable") sent people to check the wrong thing: a file that was deleted
            # since it was picked and a file that is genuinely too big need opposite
            # responses, and the message named neither.
            ext = Path(p).suffix.lower()
            if ext in IMAGE_EXTS:
                block, used, reason = self._image_block(p, total)
            elif ext == ".pdf":
                block, used, reason = self._pdf_block(p, total)
            elif ext in (".docx", ".pptx"):
                block, chars, reason = self._doc_text_block(p, ext, doc_chars)
                doc_chars += chars      # charged in characters, not bytes — see the docstring
                used = 0
            else:
                block, used = None, 0
                reason = f"{ext or 'no extension'} isn't a supported type"
            if block is None:
                why.append(f"{Path(p).name} — {reason}")
                continue
            attached += 1
            total += used
            content.append(block)
        if why:      # name each one: "3 couldn't be read" can't be acted on, "deck.pptx -
                     # couldn't be parsed" can. Same contract as the picker's own rejections.
            self.ui.put(("error", "Not sent:\n  " + "\n  ".join(why[:6])
                                  + (f"\n  …and {len(why) - 6} more" if len(why) > 6 else "")))
        if not content:
            return text
        msg = {"type": "user",
               "message": {"role": "user", "content": content},
               "parent_tool_use_id": None}

        async def _one():
            yield msg

        return _one()

    @staticmethod
    def _image_block(p, total):
        """One IMAGE_EXTS path → (block, bytes_charged, None), or (None, 0, reason).

        Capped before reading — per-file AND aggregate — so a huge file (per file) or
        many accumulated attachments (aggregate) can't be read whole into RAM and
        base64-expanded into one query.

        The third slot is why it was refused, in the caller's words, because only this
        function knows which of four unrelated things went wrong. Reporting them as one
        hedged sentence (\"too large, or unreadable\") sent people to check the wrong
        thing: a deleted file and an oversized file need opposite responses."""
        try:
            size = Path(p).stat().st_size
        except Exception as e:
            return None, 0, _stat_reason(e)
        if size > MAX_INLINE_IMAGE_BYTES:
            return None, 0, (f"{size / 1048576:.0f}MB, over the "
                             f"{MAX_INLINE_IMAGE_BYTES // 1048576}MB limit for one image")
        if (total + size) > MAX_INLINE_TOTAL_BYTES:
            return None, 0, (f"no room left in this message "
                             f"({MAX_INLINE_TOTAL_BYTES // 1048576}MB of attachments total)")
        try:
            data = Path(p).read_bytes()
        except Exception as e:
            return None, 0, _stat_reason(e)
        if not data:            # 0-byte / unreadable-as-empty → don't send a blank block
            return None, 0, "is empty"
        ext = Path(p).suffix.lower()
        mt = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
              ".gif": "image/gif"}.get(ext, "image/png")
        return {"type": "image", "source": {
            "type": "base64", "media_type": mt,
            "data": base64.b64encode(data).decode()}}, size, None

    @staticmethod
    def _pdf_block(p, total):
        """One .pdf path → Claude's native `document` content block. Unlike .docx/.pptx
        below, no local parsing is needed: the API extracts text and renders pages
        server-side. Same per-file/aggregate byte caps as images — both are base64
        inline payloads and count against the same query-size budget.

        Returns (block, bytes_charged, None) or (None, 0, reason), like _image_block."""
        try:
            size = Path(p).stat().st_size
        except Exception as e:
            return None, 0, _stat_reason(e)
        if size > MAX_INLINE_PDF_BYTES:
            return None, 0, (f"{size / 1048576:.0f}MB, over the "
                             f"{MAX_INLINE_PDF_BYTES // 1048576}MB limit for one PDF")
        if (total + size) > MAX_INLINE_TOTAL_BYTES:
            return None, 0, (f"no room left in this message "
                             f"({MAX_INLINE_TOTAL_BYTES // 1048576}MB of attachments total)")
        try:
            data = Path(p).read_bytes()
        except Exception as e:
            return None, 0, _stat_reason(e)
        if not data:
            return None, 0, "is empty"
        return {"type": "document", "source": {
            "type": "base64", "media_type": "application/pdf",
            "data": base64.b64encode(data).decode()}}, size, None

    def _doc_text_block(self, p, ext, already=0):
        """One .docx/.pptx path → a plain text block. The Claude API has no native
        document block for either format (only PDF), so the text is pulled out locally
        with python-docx/python-pptx — charts, layout and embedded images don't survive,
        only the words. Headed with the filename so the model knows which attachment
        it's reading when more than one is sent.

        `already` is how many characters earlier documents in this same turn have spent, so
        the per-file cap can't be multiplied by the attachment count. Truncation says so in
        the text: a model handed a deck that stops mid-sentence should know the deck did not,
        or it will answer confidently about a document it only half received.

        Returns (block, chars_charged, None) or (None, 0, reason), like its two siblings.
        The charged UNIT differs — they count bytes of base64 payload, this counts
        characters of prose — which is the whole point: the two budgets are not
        interconvertible, so each helper reports in its own and _build_query keeps them in
        separate accumulators. `chars_charged` covers the prose only; the filename header is
        fixed overhead per attachment, bounded by the attachment count cap, and charging it
        would make "200k characters of text" mean something slightly different for every
        filename length.

        The missing-package case returns its advice AS the reason instead of posting an
        error of its own. Posting here and returning None meant the caller then added a
        second, vaguer line about the same file — one failure, two messages, and the useful
        one contradicted by the useless one."""
        room = min(MAX_INLINE_DOC_CHARS, max(0, MAX_INLINE_DOC_TOTAL_CHARS - already))
        if room <= 0:
            return None, 0, (f"no room left in this message ({MAX_INLINE_DOC_TOTAL_CHARS} "
                             f"characters of document text total, already spent by the "
                             f"files ahead of it)")
        try:
            # Re-check the size HERE, not only in the picker. The picker checked whatever
            # was on disk when the file was chosen; this runs later — after a queued
            # message waits its turn, or after the file was edited or replaced in between —
            # and it is this call that unzips the container and parses every XML part.
            # A .docx is a zip: a few MB of file can expand to gigabytes of XML, so the
            # guard has to sit in front of the parser, not only in front of the choosing.
            size = Path(p).stat().st_size
        except Exception as e:
            return None, 0, _stat_reason(e)
        if size > MAX_INLINE_DOC_BYTES:
            return None, 0, (f"{size / 1048576:.0f}MB, over the "
                             f"{MAX_INLINE_DOC_BYTES // 1048576}MB limit for one document")
        try:
            text = self._extract_docx(p) if ext == ".docx" else self._extract_pptx(p)
        except ImportError:
            return None, 0, ("Word/PowerPoint support isn't installed — run "
                             "`pip install -r requirements-docs.txt` (or update.cmd, which "
                             "now does it). Images and PDFs don't need it")
        except Exception as e:
            return None, 0, f"couldn't be parsed ({e.__class__.__name__})"
        if not text or not text.strip():
            return None, 0, "held no extractable text"
        charged = min(len(text), room)
        if len(text) > room:
            text = text[:room] + f"\n[... truncated at {room} characters — this file is longer]"
        return {"type": "text",
                "text": f"[Attached file: {Path(p).name}]\n{text}"}, charged, None

    @staticmethod
    def _extract_docx(p):
        """Text of a .docx in DOCUMENT ORDER.

        Walking `doc.paragraphs` and then `doc.tables` is the obvious way and it silently
        reorders the file: every table migrates to the end, away from the prose that
        introduces it. "Prices", table, "Prices exclude tax" arrives as "Prices", "Prices
        exclude tax", table — so the qualifier reads as describing the wrong thing, and a
        model asked what a table shows answers from the wrong caption. Iterating the body's
        own child elements keeps them where the author put them."""
        from docx import Document   # deferred: only needed when a .docx is actually sent
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        doc = Document(p)
        parts = []
        for child in doc.element.body.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "p":
                t = Paragraph(child, doc).text
                if t:                       # empty paragraphs are spacing, not content
                    parts.append(t)
            elif tag == "tbl":
                for row in Table(child, doc).rows:
                    parts.append(" | ".join(cell.text for cell in row.cells))
        return "\n".join(parts)

    @classmethod
    def _extract_pptx(cls, p):
        from pptx import Presentation   # deferred: only needed when a .pptx is actually sent
        prs = Presentation(p)
        parts = []
        for i, slide in enumerate(prs.slides, 1):
            lines = [f"--- Slide {i} ---"]
            cls._pptx_shape_text(slide.shapes, lines)
            # has_notes_slide FIRST: reading .notes_slide on a slide without one CREATES it.
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame.text:
                lines.append(f"[Notes] {slide.notes_slide.notes_text_frame.text}")
            parts.append("\n".join(lines))
        return "\n\n".join(parts)

    @classmethod
    def _pptx_shape_text(cls, shapes, lines):
        """Walk a shape collection, descending into groups.

        Groups are why this recurses. A flat `for shape in slide.shapes` sees a GroupShape as
        one opaque item with no text frame of its own, so every label inside it vanishes
        silently — and consultants group things constantly, so the slides most worth reading
        are the ones that come back emptiest. Depth is whatever the file has; PowerPoint
        itself won't nest groups deeply enough to threaten the recursion limit."""
        for shape in shapes:
            if hasattr(shape, "shapes"):    # GroupShape is the only kind that nests
                cls._pptx_shape_text(shape.shapes, lines)
                continue
            if shape.has_text_frame and shape.text_frame.text:
                lines.append(shape.text_frame.text)
            if shape.has_table:
                for row in shape.table.rows:
                    lines.append(" | ".join(c.text for c in row.cells))

    @staticmethod
    def _msg_has_tool(msg):
        """True if this stream message starts/contains a tool_use — used to extend the
        receive idle budget so a long, silent tool isn't mistaken for a dead transport."""
        try:
            if isinstance(msg, StreamEvent):
                ev = msg.event or {}
                if ev.get("type") == "content_block_start":
                    return ((ev.get("content_block") or {}).get("type") == "tool_use")
            elif isinstance(msg, AssistantMessage):
                return any(isinstance(b, ToolUseBlock)
                           for b in (getattr(msg, "content", None) or []))
        except Exception:
            pass
        return False

    def _dispatch(self, msg, blocks: dict):
        # The contents are untrusted CLI stream-json — a single malformed frame
        # (non-dict block value, unhashable index, content=None, …) must never abort
        # the turn (which would also skip the reconnect logic). Skip the bad frame and
        # keep streaming.
        try:
            self._dispatch_inner(msg, blocks)
        except Exception:
            pass

    def _dispatch_inner(self, msg, blocks: dict):
        if isinstance(msg, StreamEvent):
            self._saw_stream = True
            ev = msg.event or {}
            t = ev.get("type")
            if t == "content_block_start":
                idx = ev.get("index")
                cb = ev.get("content_block", {}) or {}
                blocks[idx] = {"type": cb.get("type"), "name": cb.get("name"), "buf": ""}
            elif t == "content_block_delta":
                idx = ev.get("index")
                d = ev.get("delta", {}) or {}
                dt = d.get("type")
                if dt == "text_delta":
                    self.ui.put(("delta", d.get("text", "")))
                elif dt == "thinking_delta":   # extended-thinking tokens (stream them so the
                    self.ui.put(("think", d.get("thinking", "")))   # pre-answer wait looks alive
                elif dt == "input_json_delta":
                    b = blocks.get(idx)
                    if not isinstance(b, dict):   # corrupted/missing → reset to a fresh buf
                        b = {"type": "tool_use", "name": None, "buf": ""}
                        blocks[idx] = b
                    b["buf"] = (b.get("buf") or "") + (d.get("partial_json") or "")
            elif t == "content_block_stop":
                idx = ev.get("index")
                b = blocks.get(idx)
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    try:
                        inp = json.loads(b.get("buf") or "{}")
                    except Exception:
                        inp = {}
                    self.ui.put(("tool", (b.get("name") or "tool", inp)))
        elif isinstance(msg, AssistantMessage):
            if getattr(msg, "model", None):
                # msg.model is the authoritative served model but drops the [1m] suffix, so
                # reconcile it with the id we requested (keeps the [1m] badge, and still shows
                # a real cross-family override). See _display_model.
                self.ui.put(("model", self._display_model(served=msg.model)))
            if not self._saw_stream:
                for blk in (getattr(msg, "content", None) or []):
                    if isinstance(blk, TextBlock):
                        self.ui.put(("delta", blk.text))
                    elif isinstance(blk, ToolUseBlock):
                        self.ui.put(("tool", (blk.name, blk.input)))
        elif isinstance(msg, ResultMessage):
            self._set_session(getattr(msg, "session_id", None))
            is_err = getattr(msg, "is_error", False)
            subtype = getattr(msg, "subtype", None)
            detail = getattr(msg, "result", None)
            stop_reason = getattr(msg, "stop_reason", None)
            if is_err:   # log the REAL reason (error detail, not reply text) so a past
                         # occurrence is diagnosable from the activity log
                dbg("result_error", "subtype=%s stop=%s detail=%s"
                    % (subtype, stop_reason, str(detail)[:300]))
            # Remember whether the CLI reported an AUTH failure: the next turn's
            # _auth_recycle gets one attempt to clear a login that is dead only inside this
            # subprocess. Only error payloads are inspected — matching reply text would
            # misfire on any answer that happens to discuss OAuth.
            if is_err and authstate.is_auth_error_text(detail):
                self._auth_error_seen = True
            elif not is_err:
                self._auth_error_seen = False    # a clean turn re-arms the one-shot recycle
                self._auth_recycled = False
            self.ui.put(("result", {"cost": getattr(msg, "total_cost_usd", None),
                                    "is_error": is_err, "subtype": subtype,
                                    "result": detail, "stop_reason": stop_reason}))
        elif type(msg).__name__ == "RateLimitEvent":
            self._emit_quota(getattr(msg, "rate_limit_info", None))
        elif type(msg).__name__ == "SystemMessage":
            # The init system message carries the session id the moment the first turn
            # streams — earlier than the result, so a turn interrupted mid-stream still
            # leaves the conversation resumable. Matched by class name like the compact
            # helpers, so this never depends on which types the installed SDK exports.
            if getattr(msg, "subtype", None) == "init":
                data = getattr(msg, "data", None)
                if isinstance(data, dict):
                    self._set_session(data.get("session_id"))
                    self._note_mode(data)
            elif getattr(msg, "subtype", None) == "compact_boundary":
                # The CLI compacted the conversation ON ITS OWN (context filled up
                # mid-stream) — unlike the explicit /compact flow there's no compact_done,
                # so without this the UI never learns the summary may have dropped earlier
                # screenshots and its dedupe would keep saying "screen unchanged, use the
                # previous image" about an image that no longer exists in context.
                self.ui.put(("auto_compacted", None))
