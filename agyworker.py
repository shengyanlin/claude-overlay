# -*- coding: utf-8 -*-
"""The background AGY worker: the third agent behind the titlebar's Claude | Codex | AGY switch.

Drives Google's AGY CLI (`agy`) over `agy acp` — the Agent Client Protocol, newline-
delimited JSON-RPC 2.0 on stdio, the same protocol editors use to host an agent — on the
user's own agy sign-in ("Continue with Google"; no API key is read or passed). It speaks the
UI's existing event vocabulary ("delta", "think", "tool", "result", "turn_done", "ctx", …),
so the chat renders an AGY turn with exactly the code that renders a Claude or Codex one.
The public surface (ask / reset / compact / resume / interrupt / set_model /
set_permission_mode / set_effort / respond_approval / list_sessions / shutdown) is
CodexWorker's, minus archive: ACP has no way to delete a conversation.

Where ACP differs from Codex's app-server, and why the code looks the way it does:
  - session/prompt answers only when the TURN ends (its result carries the stopReason), so
    it is written from this thread and waited for on a thread of its own, which posts
    ("prompt_done", …) back into the inbox; the turn's notifications stream meanwhile.
  - Permission is asked per tool call (session/request_permission, with option ids to pick
    from), not per sandbox step. Read-only maps to agy's "default" mode, where agy asks
    before edits and commands, and every ask becomes an in-chat card. agy's own "allow"
    rules still win in every mode, and `agy acp` takes no per-session settings, so
    Read-only can only warn about them (_warn_allow_rules). Full access
    (bypassPermissions) maps to agy's "auto" mode and the worker answers what agy still
    asks with "allow" itself — the Claude side's no-prompt experience.
  - The allowance and the login are not on the protocol: `agy usage --json` and
    `agy login --status` are separate CLI runs (~4 s and ~2.6 s, measured 2026-12-18 on
    agy 1.6.0), so they run in the background and rarely (see _QUOTA_POLL_S).
  - Compaction is agy's own /compact command, sent as a prompt whose output is not chat.

Threads: run() owns all protocol state and is the only reader of the inbox. A reader thread
per `agy acp` process turns stdout lines into inbox items (responses go straight to the
caller waiting in _Rpc.request), so a long turn never blocks a UI request behind it.
Imports config + debuglog (one-way), like worker.py and codexworker.py."""

import base64
import collections
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from config import *
from config import __version__
from debuglog import dbg, DEBUG_LOG, _UIQueueTap
from codexworker import _clip, _doc_text, _pdf_text, _stat_reason

_CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_CANCEL_WAIT = 8          # seconds a stopped turn gets to end before its process is ended
CLIENT_NAME = "claude_overlay"

# Ending a stuck agy must end what it started too (a command it runs is its descendant), and
# "ended" must be checked, not assumed. Windows: agy goes into a job object at spawn; what it
# starts joins the job by default, orphans included, and the job counts what is still alive.
# Elsewhere: agy leads its own process group.
if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes as _wt
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = _wt.HANDLE
    _k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, _wt.LPCWSTR]
    _k32.OpenProcess.restype = _wt.HANDLE
    _k32.OpenProcess.argtypes = [_wt.DWORD, _wt.BOOL, _wt.DWORD]
    _k32.AssignProcessToJobObject.restype = _wt.BOOL
    _k32.AssignProcessToJobObject.argtypes = [_wt.HANDLE, _wt.HANDLE]
    _k32.TerminateJobObject.restype = _wt.BOOL
    _k32.TerminateJobObject.argtypes = [_wt.HANDLE, _wt.UINT]
    _k32.QueryInformationJobObject.restype = _wt.BOOL
    _k32.QueryInformationJobObject.argtypes = [_wt.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                               _wt.DWORD, ctypes.c_void_p]
    _k32.CloseHandle.argtypes = [_wt.HANDLE]

    class _JobAccounting(ctypes.Structure):      # JOBOBJECT_BASIC_ACCOUNTING_INFORMATION
        _fields_ = [("TotalUserTime", ctypes.c_int64), ("TotalKernelTime", ctypes.c_int64),
                    ("ThisPeriodTotalUserTime", ctypes.c_int64),
                    ("ThisPeriodTotalKernelTime", ctypes.c_int64),
                    ("TotalPageFaultCount", _wt.DWORD), ("TotalProcesses", _wt.DWORD),
                    ("ActiveProcesses", _wt.DWORD), ("TotalTerminatedProcesses", _wt.DWORD)]


def _new_job(pid):
    """A Windows job holding process `pid` (and so, by inheritance, everything it starts),
    or None where one can't be made -- kill_tree then falls back to taskkill."""
    if sys.platform != "win32":
        return None
    try:
        job = _k32.CreateJobObjectW(None, None)
        if not job:
            return None
        h = _k32.OpenProcess(0x0101, False, pid)      # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        ok = bool(h) and bool(_k32.AssignProcessToJobObject(job, h))
        if h:
            _k32.CloseHandle(h)
        if not ok:
            _k32.CloseHandle(job)
            return None
        return job
    except Exception:
        return None


def _job_kill(job, timeout=5):
    """End every process in the job. True only once the job counts none still running."""
    try:
        _k32.TerminateJobObject(job, 1)
        info = _JobAccounting()
        end = time.monotonic() + timeout
        while True:
            if not _k32.QueryInformationJobObject(job, 1, ctypes.byref(info),
                                                  ctypes.sizeof(info), None):
                return False
            if info.ActiveProcesses == 0:
                return True
            if time.monotonic() > end:
                return False
            time.sleep(0.05)
    except Exception:
        return False


def _taskkill_tree(pid):
    """No job: the tree as taskkill /T finds it. True only when taskkill says it ended every
    process it found (exit code 0) -- a timeout or a partial kill is not success."""
    try:
        r = subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                           timeout=10, creationflags=_CREATE_NO_WINDOW)
        return r.returncode == 0
    except Exception:
        return False


def _group_kill(proc, timeout=5):
    """Off Windows: SIGKILL agy's process group, reap agy, then True only once nothing in the
    group is left."""
    try:
        import signal
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except Exception:
        return False
    try:
        proc.wait(timeout=timeout)
    except Exception:
        return False
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        except Exception:
            return False
        time.sleep(0.05)
    return False
_INIT_TIMEOUT = 45          # initialize + session/new|resume (MCP servers start here)
_CALL_TIMEOUT = 30          # every other request; the slow part of a turn is notifications
_CLI_TIMEOUT = 30           # `agy usage --json` / `agy login --status`
_QUOTA_POLL_S = 300         # the allowance, re-read while idle: each read is a ~4 s CLI run
_QUOTA_AFTER_TURN_S = 60    # ...and after a turn, but never more often than this
_AUTH_POLL_S = 300          # the login, re-read while idle (a ~2.6 s CLI run)
_QUOTA_WARN_AT = 0.80       # agy sends no "warning" tier; the UI's notice speaks up here
_IMAGE_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp"}
# The overlay's permission mode → agy's session mode. See the module docstring.
_AGY_MODES = {"plan": "default", "bypassPermissions": "auto", "auto": "auto",
              "acceptEdits": "accept-edits", "default": "default"}
# agy's own permission rules (Google's docs: they "take precedence across all execution
# modes"): an "allow" for anything but reading runs even in Read-only.
_AGY_SETTINGS = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"
_READ_RULES = ("read_file", "read_url")
INSTALL_HINT = ("install it with  irm https://antigravity.google/cli/install.ps1 | iex  in "
                "PowerShell, then run  agy login  in a terminal")


def _default_exe():
    """Where agy's own installer puts the binary: install.ps1's %LOCALAPPDATA%\\agy\\bin,
    install.sh's ~/.local/bin. A session started before the install can't see the PATH
    entry the installer adds, so the folder is looked in directly."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return os.path.join(base, "agy", "bin", "agy.exe") if base else ""
    return os.path.join(os.path.expanduser("~"), ".local", "bin", "agy")


def agy_command():
    """The argv that starts `agy`, or None when it isn't installed.

    CLAUDE_OVERLAY_AGY_CMD (a JSON list) replaces it outright — the test suite's fake goes
    in through here. Otherwise the `agy` on PATH, then the installer's default location."""
    override = os.environ.get("CLAUDE_OVERLAY_AGY_CMD")
    if override:
        try:
            argv = json.loads(override)
            if isinstance(argv, list) and argv and all(isinstance(a, str) for a in argv):
                return argv
        except Exception:
            pass
    exe = shutil.which("agy")
    if exe:
        return [exe]
    exe = _default_exe()
    if exe and os.path.isfile(exe):
        return [exe]
    return None


def agy_exe():
    argv = agy_command()
    return argv[0] if argv else None


class RpcError(Exception):
    def __init__(self, error):
        self.error = error if isinstance(error, dict) else {"message": str(error)}
        super().__init__(self.error.get("message") or str(error))


class _Rpc:
    """One `agy acp` process and the JSON-RPC 2.0 plumbing around it."""

    def __init__(self, argv, inbox, gen):
        self.proc = subprocess.Popen(
            argv + ["acp", "--disable-telemetry"], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=WORKING_DIR,
            creationflags=_CREATE_NO_WINDOW, start_new_session=(sys.platform != "win32"))
        self.job = _new_job(self.proc.pid)
        self.inbox, self.gen = inbox, gen
        self._wlock = threading.Lock()
        self._plock = threading.Lock()
        self._pending = {}           # id → [Event, response-or-None, id]
        self._next_id = 0
        self.alive = True
        self.stderr_tail = collections.deque(maxlen=20)
        threading.Thread(target=self._read, name="agy-rpc-out", daemon=True).start()
        threading.Thread(target=self._drain_err, name="agy-rpc-err", daemon=True).start()

    def _read(self):
        try:
            for raw in self.proc.stdout:
                try:
                    msg = json.loads(raw.decode("utf-8", "replace"))
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" not in msg and "id" in msg:      # a response to one of ours
                    with self._plock:
                        slot = self._pending.pop(msg.get("id"), None)
                    if slot is not None:
                        slot[1] = msg
                        slot[0].set()
                    continue
                self.inbox.put(("srv", (self.gen, msg)))
        except Exception:
            pass
        finally:
            self.alive = False
            with self._plock:
                pending, self._pending = self._pending, {}
            for slot in pending.values():
                slot[0].set()                                # waiters see None → ConnectionError
            self.inbox.put(("exit", self.gen))

    def _drain_err(self):
        try:
            for raw in self.proc.stderr:
                s = raw.decode("utf-8", "replace").rstrip()
                if s:
                    self.stderr_tail.append(s)
                    dbg("agy_stderr", s[:300])
        except Exception:
            pass

    def _write(self, msg):
        msg = dict(msg, jsonrpc="2.0")
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        with self._wlock:
            try:
                self.proc.stdin.write(data)
                self.proc.stdin.flush()
            except Exception as e:
                self.alive = False
                raise ConnectionError(f"agy acp is gone ({type(e).__name__})")

    def send(self, method, params=None):
        """Write a request now; returns (event, slot) to wait on. Writing and waiting are
        apart so session/prompt goes out from the worker thread — in order with a
        session/cancel — while its (turn-long) wait happens elsewhere."""
        with self._plock:
            self._next_id += 1
            rid = self._next_id
            ev = threading.Event()
            slot = [ev, None, rid]
            self._pending[rid] = slot
        msg = {"id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._write(msg)
        except Exception:
            with self._plock:
                self._pending.pop(rid, None)
            raise
        return ev, slot

    def wait(self, ev, slot, method, timeout=_CALL_TIMEOUT):
        """The result of a request sent with send(), or RpcError / TimeoutError /
        ConnectionError. timeout=None waits for as long as the process lives."""
        if not ev.wait(timeout):
            with self._plock:
                self._pending.pop(slot[2], None)
            raise TimeoutError(f"{method} got no answer in {timeout}s")
        resp = slot[1]
        if resp is None:
            raise ConnectionError("agy acp exited")
        if "error" in resp:
            raise RpcError(resp["error"])
        return resp.get("result")

    def request(self, method, params=None, timeout=_CALL_TIMEOUT):
        """Send a request and wait for its response; the result, or RpcError."""
        ev, slot = self.send(method, params)
        return self.wait(ev, slot, method, timeout)

    def notify(self, method, params=None):
        msg = {"method": method}
        if params is not None:
            msg["params"] = params
        self._write(msg)

    def notify_nowait(self, method, params=None):
        """For session/cancel, which the UI thread sends: the write happens on a thread of its
        own, so a pipe that has stopped draining can't freeze the window on the Stop click
        meant to rescue it."""
        def go():
            try:
                self.notify(method, params)
            except Exception:
                pass
        threading.Thread(target=go, name="agy-rpc-nowait", daemon=True).start()

    def respond(self, rid, result=None, error=None):
        msg = {"id": rid}
        if error is not None:
            msg["error"] = error
        else:
            msg["result"] = result if result is not None else {}
        self._write(msg)

    def kill_tree(self):
        """End the process now, with everything it started (a command agy runs is its
        descendant, and ending agy.exe alone would leave that running). True only once the
        whole tree is confirmed gone; otherwise False, with nothing marked dead -- never
        "agy itself ended" passed off as the tree."""
        if self.job is not None:
            ok = _job_kill(self.job)
        elif sys.platform == "win32":
            ok = _taskkill_tree(self.proc.pid)
        else:
            ok = _group_kill(self.proc)
        if not ok:
            return False
        try:
            self.proc.wait(timeout=5)
        except Exception:
            return False
        self.alive = False
        self._close_job()
        return True

    def _close_job(self):
        job, self.job = self.job, None
        if job:
            try:
                _k32.CloseHandle(job)
            except Exception:
                pass

    def close(self):
        self.alive = False
        try:
            self.proc.stdin.close()
        except Exception:
            pass
        try:
            self.proc.wait(timeout=DISCONNECT_TIMEOUT)
        except Exception:
            try:
                self.proc.kill()
            except Exception:
                pass
        self._close_job()


class AgyWorker(threading.Thread):
    def __init__(self, ui_queue: "queue.Queue", permission_mode=None, effort=None):
        super().__init__(daemon=True)
        self.ui = _UIQueueTap(ui_queue) if DEBUG_LOG else ui_queue
        self.req = self._inbox = queue.Queue()  # `req` for parity with ClaudeWorker
        self._deferred = collections.deque()  # UI requests set aside while draining a turn
        self._running = True
        self._rpc = None
        self._gen = 0                          # bumped per process: a dead one's leftovers are ignored
        self._seq = 0                          # bumped per prompt: a stale prompt_done is ignored
        self._session_id = None
        self._used = False                     # anything sent in this session (see _let_go)
        self._resume_id = None                 # set → the next _ensure_session resumes it
        self._turn = None                      # the in-flight turn (or compaction), or None
        self._turn_lock = threading.Lock()     # guards _turn / _asking / _cancel for interrupt()
        self._approvals = {}                   # pending permission request id → its options
        self._usage = None                     # {"used", "size"} — the latest usage_update
        self._ctx_tokens = None
        self._asking = False                   # an ask is being turned into a prompt
        self._cancel = False                   # Stop arrived before that prompt went out
        self._bg_busy = set()                  # tags of background reads in flight
        self._next_quota_poll = 0.0
        self._next_auth_poll = 0.0
        self._last_quota_read = 0.0
        self._last_quota = None
        self._last_status = None               # the last ("quota", …) reading sent, for dedupe
        self._signed_in = None                 # last known agy login state
        self._cli_version = None
        self.models = []                       # [{id, label, efforts, default_effort, is_default}]
        self._default_model = None             # what agy picked on its own, as first seen
        self._default_effort = None
        self._served_model = None              # the session's model, as agy reports it
        self._agy_effort = None                # the session's thought level, as agy reports it
        self._agy_mode_now = None              # the session's mode, as agy reports it
        self._announced_mode = None
        self._ro_warned = False                # the allow-rules warning, said this Read-only spell
        self._model = AGY_MODEL or None        # explicit model override; None = agy's default
        self._perm = permission_mode or full_access_mode(
            PERMISSION_MODE, POLICY_FORBIDS_BYPASS, POLICY_FORBIDS_AUTO)
        self._effort = AGY_EFFORT if effort is None else (effort or "")

    # ── the UI-facing surface (any thread) ──
    def ask(self, text: str, image_paths=None):
        self._inbox.put(("ask", (text, list(image_paths or []))))
    def reset(self):                  self._inbox.put(("reset", None))
    def compact(self):                self._inbox.put(("compact", None))
    def resume(self, session_id):     self._inbox.put(("resume", str(session_id)))
    def set_model(self, model):       self._inbox.put(("set_model", model))
    def set_permission_mode(self, mode): self._inbox.put(("set_permission_mode", mode))
    def set_effort(self, level):      self._inbox.put(("set_effort", level))
    def respond_approval(self, rid, decision):
        self._inbox.put(("approve", (rid, decision)))
    def list_sessions(self):          self._inbox.put(("list_sessions", None))

    def shutdown(self):
        self._running = False
        self._inbox.put(("stop", None))

    def kill_server(self):
        """Last resort for a CLI update: end `agy acp` now, even mid-request (it holds
        agy.exe open, and Windows won't let the updater replace a running binary)."""
        rpc = self._rpc
        if rpc is not None:
            try:
                rpc.proc.kill()
            except Exception:
                pass

    def recheck_auth(self):
        """Read the login now instead of at the next poll — the UI calls this after its
        "Set up AGY" console signed in, so held sends free up right away."""
        self._inbox.put(("auth_now", None))

    def interrupt(self):
        """Stop the in-flight turn. Called on the UI thread, so it only writes session/cancel
        (from a thread of its own): the prompt's own result, stopReason "cancelled", ends the
        turn through the normal path. ACP also wants every permission request still open
        answered "cancelled" — that is the worker thread's job (it owns them)."""
        with self._turn_lock:
            t = self._turn
            if t is None or not t.get("sent"):
                if self._asking or t is not None:
                    # Stop clicked before the prompt went out (still starting agy, reading
                    # attachments): remember it — the prompt is then never sent, or is
                    # cancelled the moment it is.
                    self._cancel = True
                return
            sid = self._session_id
        rpc = self._rpc
        if sid and rpc is not None and rpc.alive:
            rpc.notify_nowait("session/cancel", {"sessionId": sid})
        self._inbox.put(("cancel_approvals", None))

    # ── main loop ──
    def run(self):
        dbg("agy_worker_start")
        try:
            self._ensure_session()
        except Exception as e:
            self.ui.put(("error", f"AGY couldn't start: {type(e).__name__}: {e}"))
        while self._running:
            if self._deferred:
                item = self._deferred.popleft()
            else:
                try:
                    item = self._inbox.get(timeout=1.0)
                except queue.Empty:
                    self._watchdog()
                    continue
            try:
                if not self._step(item):
                    break
            except Exception as e:
                dbg("agy_step_err", f"{type(e).__name__}: {e}")
                self.ui.put(("error", f"{type(e).__name__}: {e}"))
                if self._turn is not None:
                    self._finish_turn(err=str(e))
        self._teardown()

    def _step(self, item):
        kind, payload = item
        if kind == "stop":
            return False
        if kind == "srv":
            gen, msg = payload
            if gen == self._gen:
                self._on_server(msg)
        elif kind == "exit":
            if payload == self._gen:
                self._on_exit()
        elif kind == "prompt_done":
            self._prompt_done(*payload)
        elif kind == "ask":
            if self._turn is not None:
                self._deferred.append(item)        # one turn at a time, in order
                self._park_until_idle()
            else:
                self._start_turn(*payload)
        elif kind == "reset":
            self._do_reset()
        elif kind == "compact":
            self._do_compact()
        elif kind == "resume":
            self._do_resume(payload)
        elif kind == "set_model":
            self._model = str(payload) if payload else None
            # None = agy's own choice: back to the model it picked before the overlay asked.
            want = self._model or self._default_model
            if want and self._session_id and want != self._served_model:
                self._set_option("model", want)
            self.ui.put(("model", self._model or self._served_model or "agy"))
            self.ui.put(("status", ""))
        elif kind == "set_permission_mode":
            mode = str(payload or "")
            if mode == "plan" and self._turn is not None and not self._turn.get("compact"):
                # agy's mode applies to what it asks NEXT; the running turn may already be
                # past an "allow". Claiming Read-only while it can still write would be a lie
                # about a safety state, so it is stopped first and the lock confirmed after.
                self.ui.put(("system", "⏹ Stopping the running reply so Read-only applies "
                                       "right away."))
                if not self._stop_turn_and_wait():
                    self._deferred.append(item)    # confirmed only once the old one is gone
                    self._park_until_idle()
                    return True
            prev, self._perm = self._perm, mode or self._perm
            if not self._apply_mode():
                # agy refused or didn't answer, so it is still in its old mode: confirm the
                # mode actually in force, never one (Read-only above all) it didn't take.
                self._perm = prev
            self.ui.put(("permission_mode", self._perm))
            self.ui.put(("status", ""))
            self._announce_mode()
        elif kind == "set_effort":
            self._effort = payload or ""
            # "" = agy's own setting: the level the session opened with, before ours.
            want = self._effort or self._default_effort
            if want and self._session_id and want != self._agy_effort:
                self._set_option("thought_level", want)
            self.ui.put(("effort", self._effort))
            self.ui.put(("status", ""))
        elif kind == "approve":
            self._answer_approval(*payload)
        elif kind == "cancel_approvals":
            self._cancel_approvals()
        elif kind == "auth_now":
            self._next_auth_poll = time.monotonic() + _AUTH_POLL_S
            self._bg_cli("auth", ["login", "--status"])
        elif kind == "bg":
            self._bg_done(*payload)
        elif kind == "list_sessions":
            if self._ensure_server():
                self._bg_call("sessions", "session/list", {"cwd": WORKING_DIR})
            else:
                self.ui.put(("sessions_failed", "AGY isn't running"))
        return True

    def _park_until_idle(self):
        """An ask arrived mid-turn (the UI's own line-up normally prevents this). It waits in
        _deferred; keep serving server traffic until the turn ends so it can go out."""
        self._drain_until(lambda: self._turn is None, None)

    def _drain_until(self, done, timeout):
        """Process server traffic (and only server traffic) until done() or the timeout.
        UI requests that arrive meanwhile are set aside, in order, for the main loop."""
        end = None if timeout is None else time.monotonic() + timeout
        while self._running and not done():
            left = 1.0 if end is None else min(1.0, end - time.monotonic())
            if left <= 0:
                return False
            try:
                item = self._inbox.get(timeout=left)
            except queue.Empty:
                self._watchdog()
                continue
            if item[0] in ("srv", "exit", "bg", "prompt_done", "cancel_approvals", "approve",
                           "auth_now"):
                self._step(item)               # an answer can be what the turn is waiting on
            elif item[0] == "stop":
                self._running = False
            else:
                self._deferred.append(item)
        return done()

    def _teardown(self):
        rpc, self._rpc = self._rpc, None
        if rpc is not None:
            rpc.close()
        self._let_go(self._session_id, self._used, wait=False)   # agy has let go of it now

    def _let_go(self, sid, used, wait=True):
        """A session being replaced: close it, and delete it if nothing was ever sent in it.
        agy writes every session/new to disk (~0.4 MB, measured) and the overlay opens one
        per launch and per Clear; session/list leaves the empty ones out, so they'd pile up
        unseen. Closed first because `agy conversations clean` skips a conversation a
        running agy still has open (Google's docs). `wait=False` at teardown: the process
        is gone already, and the delete may outlive this one."""
        if not sid:
            return
        rpc = self._rpc
        if wait and rpc is not None and rpc.alive:
            try:
                rpc.request("session/close", {"sessionId": sid})
            except Exception as e:
                dbg("agy_close", f"{type(e).__name__}: {e}")
        argv = agy_command()
        if used or not argv or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", sid):
            return
        args = ["conversations", "clean", "--yes", sid]
        if wait:
            self._bg_cli("drop:" + sid, args)
            return
        try:
            subprocess.Popen(argv + args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, cwd=WORKING_DIR,
                             creationflags=_CREATE_NO_WINDOW)
        except Exception:
            pass

    # ── server lifecycle ──
    def _ensure_server(self):
        if self._rpc is not None and self._rpc.alive:
            return True
        if self._rpc is not None and self._session_id and not self._resume_id:
            # The old process died and its "exit" hasn't been handled yet — the session must
            # still be RESUMED in the new process, or every prompt would name a session the
            # new server never loaded.
            self._resume_id = self._session_id
        argv = agy_command()
        if not argv:
            self.ui.put(("error", "The AGY CLI (agy) isn't installed. To use AGY, "
                                  + INSTALL_HINT + ", and send your message again."))
            return False
        self._gen += 1
        self.ui.put(("status", "starting AGY…"))
        try:
            rpc = _Rpc(argv, self._inbox, self._gen)
        except Exception as e:
            self.ui.put(("error", f"Couldn't start the AGY CLI ({' '.join(argv)}): "
                                  f"{type(e).__name__}: {e}"))
            self.ui.put(("status", ""))
            return False
        try:
            init = rpc.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False},
                                       "terminal": False},
                "clientInfo": {"name": CLIENT_NAME, "title": "Claude Overlay",
                               "version": __version__}}, timeout=_INIT_TIMEOUT) or {}
            self._cli_version = str((init.get("agentInfo") or {}).get("version") or "") or None
        except Exception as e:
            tail = "\n".join(list(rpc.stderr_tail)[-6:])
            rpc.close()
            if _looks_like_auth(str(e)):
                self._set_auth(False)
            self.ui.put(("error", f"AGY didn't start: {type(e).__name__}: {e}"
                                  + (f"\nagy said:\n{tail}" if tail else "")
                                  + "\nCheck  agy --version  and  agy login  in a terminal."))
            self.ui.put(("status", ""))
            return False
        self._rpc = rpc
        # The allowance and the login aren't prerequisites of a first turn: background.
        now = time.monotonic()
        self._next_quota_poll = now + _QUOTA_POLL_S
        self._next_auth_poll = now + _AUTH_POLL_S
        self._bg_cli("quota", ["usage", "--json"])
        self._bg_cli("auth", ["login", "--status"])
        return True

    def _session_params(self):
        return {"cwd": WORKING_DIR, "mcpServers": _acp_mcp_servers(),
                "_meta": {"antigravity": {"systemPrompt": {"append": AGY_SYSTEM_APPEND}}}}

    def _ensure_session(self):
        if not self._ensure_server():
            return False
        if self._session_id and not self._resume_id:
            return True
        resuming = self._resume_id
        try:
            if resuming:
                res = self._rpc.request("session/resume",
                                        dict(self._session_params(), sessionId=resuming),
                                        timeout=_INIT_TIMEOUT)
            else:
                res = self._rpc.request("session/new", self._session_params(),
                                        timeout=_INIT_TIMEOUT)
        except Exception as e:
            if resuming:
                self._resume_id = None
                raise
            self._new_session_failed(e)
            return False
        self._resume_id = None
        self._adopt_session(res or {}, resuming)
        return True

    def _new_session_failed(self, e):
        if _looks_like_auth(str(e)):
            self._set_auth(False)
            self.ui.put(("error", f"AGY isn't signed in ({e}). Sign in once in a terminal:  "
                                  "agy login  — then send your message again."))
        else:
            self.ui.put(("error", f"AGY couldn't open a conversation: {type(e).__name__}: {e}"))
        self.ui.put(("status", ""))

    def _adopt_session(self, res, sid=None):
        new_sid = res.get("sessionId") or sid
        if new_sid != self._session_id:
            self._usage = None                 # another conversation's context reading
            self._ctx_tokens = None
            self._used = False
        if sid:
            # Resumed — even the same id after agy restarted: it may have been used elsewhere
            # meanwhile, so it is never deleted as unused.
            self._used = True
        self._session_id = new_sid
        modes = res.get("modes") if isinstance(res.get("modes"), dict) else {}
        self._agy_mode_now = modes.get("currentModeId") or self._agy_mode_now
        self._adopt_config(res.get("configOptions"))
        self._apply_settings()
        if self._session_id:
            self.ui.put(("session", self._session_id))
        self.ui.put(("model", self._model or self._served_model or "agy"))
        self.ui.put(("ready", None))
        self.ui.put(("status", ""))
        self._announce_mode()

    def _adopt_config(self, opts):
        """configOptions (session/new, set_config_option, config_option_update) → the model
        menu and ⚡ levels. agy names its model and its thinking level as two options; a model
        id with a level suffix (gemini-…-high) is only session/set_model's spelling."""
        if not isinstance(opts, list):
            return
        by_id = {o.get("id"): o for o in opts if isinstance(o, dict)}
        lvl = by_id.get("thought_level") or {}
        efforts = [str(o["value"]) for o in (lvl.get("options") or [])
                   if isinstance(o, dict) and o.get("value")]
        if lvl.get("currentValue"):
            self._agy_effort = str(lvl["currentValue"])
            if self._default_effort is None:
                self._default_effort = self._agy_effort
        mdl = by_id.get("model") or {}
        if mdl.get("currentValue"):
            self._served_model = str(mdl["currentValue"])
            if self._default_model is None:
                self._default_model = self._served_model
        mode = by_id.get("mode") or {}
        if mode.get("currentValue"):
            self._agy_mode_now = str(mode["currentValue"])
        models = []
        for o in mdl.get("options") or []:
            if not isinstance(o, dict) or not o.get("value"):
                continue
            v = str(o["value"])
            models.append({"id": v, "label": str(o.get("name") or v), "efforts": list(efforts),
                           "default_effort": self._default_effort,
                           "is_default": v == self._default_model})
        if models and models != self.models:
            self.models = models
            self.ui.put(("agy_models", [dict(m) for m in models]))

    def _agy_mode(self):
        return _AGY_MODES.get(self._perm, "default")

    def _auto_allow(self):
        return self._perm == "bypassPermissions"

    def _apply_settings(self):
        """The overlay's choices onto a fresh (or resumed) session: mode, model, level."""
        self._apply_mode()
        if self._model and self._model != self._served_model:
            self._set_option("model", self._model)
        if self._effort and self._effort != self._agy_effort:
            self._set_option("thought_level", self._effort)

    def _apply_mode(self):
        """Put the session in the mode the overlay wants. False only when agy refused or
        didn't answer; with no session yet there is nothing to switch (a new one gets the
        mode as it opens), so that is True."""
        rpc, sid = self._rpc, self._session_id
        want = self._agy_mode()
        if not sid or rpc is None or not rpc.alive or want == self._agy_mode_now:
            return True
        try:
            rpc.request("session/set_mode", {"sessionId": sid, "modeId": want})
            self._agy_mode_now = want
            return True
        except Exception as e:
            dbg("agy_set_mode", f"{type(e).__name__}: {e}")
            self.ui.put(("system", f"⚠ AGY didn't switch to its {want} mode: {e}"))
            return False

    def _set_option(self, config_id, value):
        rpc, sid = self._rpc, self._session_id
        if not sid or rpc is None or not rpc.alive:
            return
        try:
            res = rpc.request("session/set_config_option",
                              {"sessionId": sid, "configId": config_id, "value": value}) or {}
            self._adopt_config(res.get("configOptions"))
        except Exception as e:
            dbg("agy_set_option", f"{config_id}={value}: {type(e).__name__}: {e}")
            what = "thinking level" if config_id == "thought_level" else config_id
            self.ui.put(("system", f"⚠ AGY didn't accept {what} {value!r}: {e}"))

    def _announce_mode(self):
        mode = self._agy_mode()
        if mode != self._announced_mode:
            self._announced_mode = mode
            self.ui.put(("agy_mode", mode))
        # Once per entry into Read-only — "plan" and a Full-access "default" are the same agy
        # mode, so the mode change above can't be the trigger.
        if self._perm != "plan":
            self._ro_warned = False
        elif not self._ro_warned:
            self._ro_warned = True
            self._warn_allow_rules()

    def _warn_allow_rules(self):
        """Read-only can't stop what agy's own settings allow without asking: say so."""
        try:
            rules = json.loads(_AGY_SETTINGS.read_text("utf-8")).get("permissions", {}).get("allow")
        except Exception:
            return                             # no settings file: nothing is pre-allowed
        risky = [r for r in rules or [] if isinstance(r, str) and not r.startswith(_READ_RULES)]
        if risky:
            self.ui.put(("system", "⚠ Your agy settings have allow rules ("
                                   + ", ".join(risky[:4]) + (" …" if len(risky) > 4 else "")
                                   + "): what they allow runs without asking in every mode, "
                                   "unless an ask or deny rule catches it — Read-only can't "
                                   "stop those. Change them with  /permissions  in agy, or in "
                                   f"{_AGY_SETTINGS}."))

    def _on_exit(self):
        rpc, self._rpc = self._rpc, None
        tail = "\n".join(list(rpc.stderr_tail)[-4:]) if rpc else ""
        if not self._running:
            return
        # Keep the conversation: the next ask restarts agy and resumes this session.
        if self._session_id:
            self._resume_id = self._session_id
        if self._turn is not None:
            self.ui.put(("error", "AGY stopped unexpectedly — the next message restarts it "
                                  "and picks the conversation back up."
                                  + (f"\nagy said:\n{tail}" if tail else "")))
            self._finish_turn(err="agy exited", quiet=True)
        self._drop_approvals()

    def _watchdog(self):
        self._periodic()
        t = self._turn
        if t is None or self._approvals:
            return                              # waiting on the user is not a dead transport
        budget = (COMPACT_IDLE_TIMEOUT if t.get("compact")
                  else TOOL_IDLE_TIMEOUT if t["tools"] else RECV_IDLE_TIMEOUT)
        if time.monotonic() - t["last"] <= budget:
            return
        self.ui.put(("error", "AGY stopped responding — restarting it (the conversation "
                              "is kept)."))
        if not self._end_stuck_turn(err="no response", quiet=True):
            t["last"] = time.monotonic()        # tried again after another quiet spell
            self.ui.put(("error", "AGY's process wouldn't end, so the overlay waits for it — "
                                  "end agy.exe in Task Manager if it doesn't stop."))

    # ── background reads: allowance, login, past conversations ──
    def _periodic(self):
        """Called on every idle second: re-reads the allowance (so the ring is right while
        the overlay sits unused) and the login (so a sign-out is announced before a message
        is lost to it) — each a CLI run off this thread, one at a time."""
        now = time.monotonic()
        if now >= self._next_auth_poll:
            self._next_auth_poll = now + _AUTH_POLL_S
            if self._rpc is not None or agy_command():
                self._bg_cli("auth", ["login", "--status"])
        rpc = self._rpc
        if rpc is not None and rpc.alive and now >= self._next_quota_poll \
                and self._turn is None:
            self._next_quota_poll = now + _QUOTA_POLL_S
            self._bg_cli("quota", ["usage", "--json"])

    def _bg_call(self, tag, method, params=None):
        if tag in self._bg_busy:
            return
        rpc, gen = self._rpc, self._gen
        if rpc is None:
            return
        self._bg_busy.add(tag)

        def work():
            try:
                res = rpc.request(method, params)
            except Exception as e:
                res = e
            self._inbox.put(("bg", (gen, tag, res)))
        threading.Thread(target=work, name=f"agy-{tag}", daemon=True).start()

    def _bg_cli(self, tag, args):
        """`agy <args>` off this thread; posts ("bg", (None, tag, (rc, stdout) | exc)). Not
        tied to a process generation: the allowance and the login outlive any one server."""
        if tag in self._bg_busy:
            return
        argv = agy_command()
        if not argv:
            return
        self._bg_busy.add(tag)
        if tag == "quota":
            self._last_quota_read = time.monotonic()

        def work():
            try:
                r = subprocess.run(argv + args, capture_output=True, timeout=_CLI_TIMEOUT,
                                   cwd=WORKING_DIR, creationflags=_CREATE_NO_WINDOW)
                res = (r.returncode, r.stdout.decode("utf-8", "replace"),
                       r.stderr.decode("utf-8", "replace"))
            except Exception as e:
                res = e
            self._inbox.put(("bg", (None, tag, res)))
        threading.Thread(target=work, name=f"agy-{tag}", daemon=True).start()

    def _bg_done(self, gen, tag, res):
        self._bg_busy.discard(tag)
        failed = isinstance(res, Exception)
        if tag == "quota":
            if failed or res[0] != 0:
                dbg("agy_quota", str(res)[:200])
                return
            self._merge_quota(_parse_usage(res[1]))
        elif tag == "auth":
            if failed:
                dbg("agy_auth", f"{type(res).__name__}: {res}")
                return
            # measured: offline, `login --status` exits 1 with "could not verify saved
            # credentials" — that is not a sign-out
            if res[0] == 0 or "could not verify" not in (res[1] + res[2]).lower():
                self._set_auth(res[0] == 0)
        elif tag == "sessions":
            if gen != self._gen:
                return
            if failed:
                self.ui.put(("sessions_failed", f"{type(res).__name__}: {res}"))
            else:
                self.ui.put(("agy_sessions", _session_rows((res or {}).get("sessions") or [])))

    def _set_auth(self, ok):
        """Tell the UI when the agy login comes or goes (it holds sends while it's gone)."""
        ok = bool(ok)
        if ok != self._signed_in:
            self._signed_in = ok
            self.ui.put(("agy_auth", {"ok": ok}))

    def _merge_quota(self, wins):
        """`agy usage --json` → one reading per window, in the shape usage.py's poll and
        codexworker's codex_quota already use: {"windows": {name: {...}}}, resets_at in epoch
        seconds (what the statusline clock and the retry scheduler assume)."""
        if wins is None:
            return
        status = ("rejected" if any(w["utilization"] >= 1.0 for w in wins.values()) else None)
        payload = {"windows": wins, "status": status}
        if payload != self._last_quota:
            self._last_quota = payload
            self.ui.put(("agy_quota", payload))
        name, w = max(wins.items(), key=lambda kv: kv[1]["utilization"], default=(None, None))
        if w is None:
            return
        u = w["utilization"]
        st = ("rejected" if u >= 1.0 else "allowed_warning" if u >= _QUOTA_WARN_AT
              else "allowed")
        reading = {"status": st, "utilization": u, "resets_at": w.get("resets_at"),
                   "window": name}
        if (st, name, round(u, 2)) != self._last_status:
            self._last_status = (st, name, round(u, 2))
            self.ui.put(("quota", reading))

    # ── requests ──
    def _start_turn(self, text, image_paths):
        with self._turn_lock:
            self._asking, self._cancel = True, False
        try:
            self._start_turn_inner(text, image_paths)
        finally:
            with self._turn_lock:
                self._asking = False

    def _cancelled_early(self):
        with self._turn_lock:
            hit, self._cancel = self._cancel, False
        if hit:
            self.ui.put(("system", "⏹ stopped."))
            self.ui.put(("turn_done", None))
        return hit

    def _start_turn_inner(self, text, image_paths):
        try:
            ok = self._ensure_session()
        except Exception as e:
            ok = False
            self.ui.put(("system", "⚠ Couldn't pick the previous AGY conversation back up "
                                   f"({type(e).__name__}) — starting fresh."))
            self._session_id = None
            self.ui.put(("session_replaced", None))
            try:
                ok = self._ensure_session()
            except Exception:
                ok = False
        if ok and self._perm == "plan" and not self._apply_mode():
            # A resumed session can come back in another mode, and switching it failed: in
            # Read-only nothing goes out until agy is in the mode that asks first.
            self.ui.put(("error", "Not sent: AGY couldn't switch to the mode that asks before "
                                  "changes, so Read-only can't hold. Send it again, or turn "
                                  "Read-only off."))
            ok = False
        if not ok:
            self.ui.put(("turn_done", None))
            return
        blocks = self._build_prompt(text, image_paths)
        if self._cancelled_early():
            return
        self._send_prompt(blocks)

    def _send_prompt(self, blocks, compact=False):
        """Write session/prompt now (from this thread, so it can't cross a session/cancel)
        and wait for its turn-long answer on a thread that posts prompt_done."""
        self._used = True
        self._seq += 1
        seq, gen, rpc = self._seq, self._gen, self._rpc
        with self._turn_lock:
            self._turn = {"seq": seq, "last": time.monotonic(), "tools": set(), "seen": set(),
                          "texted": False, "msg": None, "chip": False, "compact": compact,
                          "sent": False, "t0": time.monotonic(), "pre": self._ctx_tokens}
        try:
            ev, slot = rpc.send("session/prompt",
                                {"sessionId": self._session_id, "prompt": blocks})
        except Exception as e:
            self._prompt_done(gen, seq, e)
            return
        with self._turn_lock:
            if self._turn is not None and self._turn["seq"] == seq:
                self._turn["sent"] = True
            late, self._cancel = self._cancel, False
        if late:
            rpc.notify_nowait("session/cancel", {"sessionId": self._session_id})

        def wait():
            try:
                res = rpc.wait(ev, slot, "session/prompt", timeout=None)
            except Exception as e:
                res = e
            self._inbox.put(("prompt_done", (gen, seq, res)))
        threading.Thread(target=wait, name="agy-prompt", daemon=True).start()

    def _prompt_done(self, gen, seq, res):
        t = self._turn
        if gen != self._gen or t is None or t["seq"] != seq:
            return
        if isinstance(res, ConnectionError):
            # The process went away under the turn; its "exit" may come before or after
            # this, and either way the next ask resumes the session in a new process.
            if self._session_id:
                self._resume_id = self._session_id
            if not t.get("compact"):
                self.ui.put(("error", "AGY stopped unexpectedly — the next message restarts "
                                      "it and picks the conversation back up."))
            self._finish_turn(err=str(res), quiet=True)
            return
        if isinstance(res, Exception):
            # One line, not two: the UI already prints a failed turn's result as an error
            # (and, for a rate limit, gives the message back), so the friendly text rides on
            # the result instead of a separate ("error", …).
            msg = res.error.get("message") if isinstance(res, RpcError) else str(res)
            sub = _agy_subtype(msg)
            if sub == "authentication_error":
                self._next_auth_poll = 0.0
                self._bg_cli("auth", ["login", "--status"])
            self._finish_turn(err=self._error_text(res), subtype=sub)
            return
        self._finish_turn(stop=(res or {}).get("stopReason"))

    @staticmethod
    def _error_text(e):
        if isinstance(e, RpcError):
            msg = e.error.get("message") or str(e)
            if _agy_subtype(msg) == "authentication_error":
                return f"AGY can't authenticate: {msg}\nSign in again in a terminal:  agy login"
            return f"AGY refused the request: {msg}"
        return f"{type(e).__name__}: {e}"

    def _build_prompt(self, text, image_paths):
        """The prompt's content blocks: the text, then one block per attachment. Images go
        inline (base64 — ACP has no by-path image block); Word/PowerPoint/PDF go as extracted
        text exactly the way the Codex worker does it, with the path for what text can't
        carry, since agy reads files itself."""
        blocks = [{"type": "text", "text": text}] if text else []
        why, seen, n, total, doc_chars = [], set(), 0, 0, 0
        for p in image_paths:
            if p in seen:
                continue
            seen.add(p)
            name = Path(p).name
            if n >= MAX_INLINE_IMAGES:
                why.append(f"{name} — over the {MAX_INLINE_IMAGES}-attachment limit for one message")
                continue
            ext = Path(p).suffix.lower()
            try:
                size = Path(p).stat().st_size
            except Exception as e:
                why.append(f"{name} — {_stat_reason(e)}")
                continue
            if ext in IMAGE_EXTS:
                if size > MAX_INLINE_IMAGE_BYTES:
                    why.append(f"{name} — {size / 1048576:.0f}MB, over the "
                               f"{MAX_INLINE_IMAGE_BYTES // 1048576}MB limit for one image")
                    continue
                if total + size > MAX_INLINE_TOTAL_BYTES:
                    why.append(f"{name} — no room left in this message "
                               f"({MAX_INLINE_TOTAL_BYTES // 1048576}MB of attachments total)")
                    continue
                try:
                    data = base64.b64encode(Path(p).read_bytes()).decode("ascii")
                except Exception as e:
                    why.append(f"{name} — {_stat_reason(e)}")
                    continue
                total += size
                blocks.append({"type": "image", "mimeType": _IMAGE_MIME.get(ext, "image/png"),
                               "data": data})
            elif ext == ".pdf":
                body, chars = _pdf_text(p, doc_chars)
                doc_chars += chars
                blocks.append({"type": "text", "text": f"[Attached PDF: {p}]" + (
                    f"\n{body}" if body else " — its text couldn't be extracted here; open it "
                                             "from disk if you need what it says.")})
            elif ext in (".docx", ".pptx"):
                block, chars, reason = _doc_text(p, ext, doc_chars)
                if block is None:
                    why.append(f"{name} — {reason}")
                    continue
                doc_chars += chars
                blocks.append({"type": "text", "text": block})
            else:
                why.append(f"{name} — {ext or 'no extension'} isn't a supported type")
                continue
            n += 1
        if why:
            self.ui.put(("error", "Not sent:\n  " + "\n  ".join(why[:6])
                                  + (f"\n  …and {len(why) - 6} more" if len(why) > 6 else "")))
        if not blocks:
            blocks = [{"type": "text", "text": text or ""}]
        return blocks

    def _do_reset(self):
        if not self._stop_turn_and_wait():
            self._deferred.append(("reset", None))   # once the old process is gone
            self._park_until_idle()
            return
        self._let_go(self._session_id, self._used)
        self._session_id = None
        self._resume_id = None
        self._usage = None
        self._ctx_tokens = None
        ok, res = False, None
        try:
            ok = self._ensure_server()
            if ok:
                res = self._rpc.request("session/new", self._session_params(),
                                        timeout=_INIT_TIMEOUT)
        except Exception as e:
            ok = False
            self.ui.put(("error", f"AGY couldn't open a new conversation: {type(e).__name__}: {e}"))
        # reset_done BEFORE the new session's ("session", id): the UI ignores session ids
        # until it has seen reset_done (they could belong to the discarded conversation).
        self.ui.put(("reset_done", None))
        if ok:
            self._adopt_session(res or {})

    def _stop_turn_and_wait(self):
        """Stop the running turn, if any. True once none is running. False when agy ignored
        the cancel and its process wouldn't end either: the caller must wait (re-queue
        itself and park), not go on, since a command agy started may still be running."""
        if self._turn is None:
            return True
        self.interrupt()
        if self._drain_until(lambda: self._turn is None, _CANCEL_WAIT):
            return True
        if self._end_stuck_turn(stop="cancelled", quiet=True):
            return True
        self.ui.put(("error", "AGY's process didn't stop when asked, so nothing else happens "
                              "until it has — end agy.exe in Task Manager if it doesn't."))
        return False

    def _end_stuck_turn(self, **finish):
        """A turn that won't end on its own: end the process and what it started, then the
        turn, and pick the conversation back up in a new process on the next message. False
        -- with nothing changed, the turn still open -- when the process outlived the kill."""
        rpc = self._rpc
        if rpc is not None and not rpc.kill_tree():
            return False
        self._rpc = None
        self._gen += 1                          # its leftovers, if any, are now stale
        if self._session_id:
            self._resume_id = self._session_id
        self._agy_mode_now = None
        self._drop_approvals()
        self._finish_turn(**finish)
        return True

    def _do_compact(self):
        if self._turn is not None:
            self._deferred.append(("compact", None))
            self._park_until_idle()
            return
        try:
            ok = self._ensure_session()
        except Exception:
            ok = False
        if not ok or not self._session_id:
            self.ui.put(("compact_done", {"status": "error", "meta": None,
                                          "detail": "not connected (check `agy --version`)"}))
            return
        self.ui.put(("compacting", {"pre_tokens": self._ctx_tokens}))
        self._send_prompt([{"type": "text", "text": "/compact"}], compact=True)

    def _do_resume(self, sid):
        if not self._stop_turn_and_wait():
            self._deferred.append(("resume", sid))   # once the old process is gone
            self._park_until_idle()
            return
        prev, prev_used = self._session_id, self._used
        self._resume_id = sid
        try:
            ok = self._ensure_session()
        except Exception as e:
            dbg("agy_resume", f"{type(e).__name__}: {e}")
            ok = False
        if ok and self._session_id == sid:
            if prev != sid:
                self._let_go(prev, prev_used)  # the one the resume replaced
            self.ui.put(("resumed", None))
        else:
            self._session_id = prev
            self._resume_id = None
            self.ui.put(("resume_failed", None))
        self.ui.put(("status", ""))

    # ── server traffic ──
    def _on_server(self, msg):
        method = msg.get("method")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        if "id" in msg:
            self._on_server_request(msg["id"], method, params)
            return
        t = self._turn
        if t is not None:
            t["last"] = time.monotonic()
        if method != "session/update":
            return
        sid = params.get("sessionId")
        if sid and self._session_id and sid != self._session_id:
            return                              # another session's traffic
        u = params.get("update") if isinstance(params.get("update"), dict) else {}
        kind = u.get("sessionUpdate")
        if kind == "agent_message_chunk":
            self._text(t, u.get("messageId"), _content_text(u.get("content")))
        elif kind == "agent_thought_chunk":
            d = _content_text(u.get("content"))
            if d and not (t or {}).get("compact"):
                self.ui.put(("think", d))
        elif kind in ("tool_call", "tool_call_update"):
            self._tool(t, u)
        elif kind == "usage_update":
            self._on_usage(u)
        elif kind == "config_option_update":
            self._adopt_config(u.get("configOptions"))
        elif kind == "current_mode_update":
            self._agy_mode_now = u.get("currentModeId") or self._agy_mode_now

    def _text(self, t, msg_id, delta):
        if not delta:
            return
        if t is not None:
            if t.get("compact"):
                return                          # the summary is agy's business, not chat
            if msg_id and msg_id != t["msg"]:
                if t["texted"] and not t["chip"]:
                    self.ui.put(("delta", "\n\n"))   # a new message in the same turn — unless
                                                     # a tool line already sits between them
                t["msg"] = msg_id
            t["texted"] = True
            t["chip"] = False
        self.ui.put(("delta", delta))

    def _tool(self, t, u):
        cid = u.get("toolCallId")
        status = u.get("status")
        if t is None:
            return
        if status in ("completed", "failed"):
            t["tools"].discard(cid)
        elif cid:
            t["tools"].add(cid)
        if not cid or cid in t["seen"]:
            return
        t["seen"].add(cid)
        if t.get("compact"):
            return
        t["chip"] = True
        self.ui.put(("tool", _tool_line(u)))

    def _on_usage(self, u):
        used, size = u.get("used"), u.get("size")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            return
        t = self._turn
        if t is not None and t.get("compact"):
            return      # the compaction call's own token count, not the context after it
        if used <= 0 and (self._usage or {}).get("used", 0) > 0:
            return      # a turn's opening "nothing yet" reading, not an empty context
        self._usage = {"used": int(used),
                       "size": int(size) if isinstance(size, (int, float)) and size > 0 else None}
        if t is None:
            self._emit_usage()

    def _emit_usage(self):
        u = self._usage or {}
        n = u.get("used")
        if n is None:
            return
        self._ctx_tokens = n
        self.ui.put(("ctx_tokens", n))
        if u.get("size"):
            self.ui.put(("ctx", min(100.0, 100.0 * n / u["size"])))

    def _finish_turn(self, stop=None, err=None, subtype=None, quiet=False):
        """End the in-flight turn (or compaction) with the events the UI keys on: a result
        (or a stop line), then turn_done, then the context reading that includes it."""
        t = self._turn
        if t is None:
            return
        with self._turn_lock:
            self._turn = None
        self._cancel_approvals()
        if t.get("compact"):
            ok = stop == "end_turn" and not err
            self.ui.put(("compact_done", {
                "status": ("ok" if ok else "cancelled" if stop == "cancelled" else "error"),
                "meta": {"pre_tokens": t.get("pre"), "post_tokens": None,
                         "duration_ms": int((time.monotonic() - t["t0"]) * 1000),
                         "trigger": "manual"},
                "detail": None if ok else (err or f"agy ended the compaction: {stop}")}))
            return
        if not quiet:
            if stop == "cancelled":
                self.ui.put(("system", "⏹ stopped."))
            else:
                failed = bool(err) or stop == "refusal"
                if stop == "max_tokens":
                    self.ui.put(("system", "✂ AGY hit its output limit for one reply — the "
                                           "answer may be cut short."))
                elif stop == "max_turn_requests":
                    self.ui.put(("system", "↻ AGY reached its step limit for one turn — ask "
                                           "it to continue."))
                self.ui.put(("result", {
                    "cost": None, "is_error": failed,
                    "subtype": ("refusal" if stop == "refusal" else (subtype or "error"))
                               if failed else "success",
                    "result": (err if err else "AGY declined to answer that."
                               if stop == "refusal" else None) if failed else None,
                    "stop_reason": None}))
        self.ui.put(("turn_done", None))
        self._emit_usage()
        if time.monotonic() - self._last_quota_read >= _QUOTA_AFTER_TURN_S:
            self._bg_cli("quota", ["usage", "--json"])

    # ── server → client requests ──
    def _on_server_request(self, rid, method, params):
        rpc = self._rpc
        if rpc is None:
            return
        try:
            if method == "session/request_permission":
                self._on_permission(rid, params)
            else:
                rpc.respond(rid, error={"code": -32601,
                                        "message": f"{CLIENT_NAME} does not handle {method}"})
        except Exception as e:
            dbg("agy_server_request", f"{method}: {type(e).__name__}: {e}")

    def _on_permission(self, rid, params):
        opts = [o for o in (params.get("options") or []) if isinstance(o, dict)]
        tc = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        if self._turn is not None:
            self._turn["last"] = time.monotonic()
        if self._auto_allow():
            opt = _pick(opts, ("allow_once",))
            if opt is not None:
                self._rpc.respond(rid, {"outcome": {"outcome": "selected",
                                                    "optionId": opt.get("optionId")}})
                return
        self._approvals[rid] = opts
        info = _approval_info(rid, tc)
        # Never "Allow for this session": agy's allow_always isn't session-scoped, it saves a
        # permanent rule to its settings — one that would then outrank Read-only for good.
        info["can_session"] = False
        self.ui.put(("approval", info))

    def _answer_approval(self, rid, decision):
        """decision ∈ {"accept", "session", "decline"} → one of the request's own options."""
        if rid not in self._approvals:
            return
        opts = self._approvals.pop(rid)
        rpc = self._rpc
        if rpc is None:
            return
        kinds = (("allow_once",) if decision in ("accept", "session")
                 else ("reject_once", "reject_always"))
        opt = _pick(opts, kinds)
        outcome = ({"outcome": "selected", "optionId": opt.get("optionId")} if opt is not None
                   else {"outcome": "cancelled"})
        try:
            rpc.respond(rid, {"outcome": outcome})
        except Exception as e:
            self.ui.put(("error", f"Couldn't answer AGY: {type(e).__name__}: {e}"))

    def _cancel_approvals(self):
        """Answer every open permission request "cancelled" (ACP's rule on cancel) and retire
        its card."""
        if not self._approvals:
            return
        pending, self._approvals = self._approvals, {}
        rpc = self._rpc
        for rid in pending:
            if rpc is not None and rpc.alive:
                try:
                    rpc.respond(rid, {"outcome": {"outcome": "cancelled"}})
                except Exception:
                    pass
            self.ui.put(("approval_resolved", rid))

    def _drop_approvals(self):
        """The process that asked is gone: nothing to answer, but the cards must go."""
        pending, self._approvals = self._approvals, {}
        for rid in pending:
            self.ui.put(("approval_resolved", rid))


# ── helpers ──
def _content_text(c):
    if isinstance(c, dict) and c.get("type") == "text":
        return str(c.get("text") or "")
    return ""


def _first_location(u):
    for loc in u.get("locations") or []:
        if isinstance(loc, dict) and loc.get("path"):
            return str(loc["path"])
    return ""


def _raw(u):
    raw = u.get("rawInput")
    return raw if isinstance(raw, dict) else {}


def _raw_get(raw, *keys):
    for k in keys:
        v = raw.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _tool_line(u):
    """An ACP tool call as the tool line the chat draws, in the Claude side's own tool names
    so the icons match: ❯ for a command, ▤ for a read, ✎ for an edit, ⌕ for a search."""
    kind = u.get("kind")
    raw = _raw(u)
    title = str(u.get("title") or "")
    if kind == "execute":
        return ("Bash", {"command": _raw_get(raw, "CommandLine", "command", "Command") or title})
    if kind == "read":
        return ("Read", {"file_path": _first_location(u)
                         or _raw_get(raw, "Path", "path", "AbsolutePath") or title})
    if kind in ("edit", "delete", "move"):
        return ("Edit", {"file_path": _first_location(u)
                         or _raw_get(raw, "TargetFile", "Path", "path") or title})
    if kind == "search":
        return ("Grep", {"pattern": _raw_get(raw, "Query", "query", "Pattern", "pattern")
                         or title})
    if kind == "fetch":
        return ("WebFetch", {"url": _raw_get(raw, "Url", "url", "URL") or title})
    return (title or str(u.get("name") or "") or "tool", {})


def _approval_info(rid, tc):
    """A permission request as the approval card's fields (the Codex card's vocabulary)."""
    kind = tc.get("kind")
    raw = _raw(tc)
    title = str(tc.get("title") or tc.get("name") or "")
    summary = _raw_get(raw, "toolSummary")
    files = [str(l["path"]) for l in (tc.get("locations") or [])
             if isinstance(l, dict) and l.get("path")]
    info = {"rid": rid, "kind": "permissions", "command": "", "cwd": _raw_get(raw, "Cwd", "cwd"),
            "reason": "", "files": [], "grant_root": None, "permissions": ""}
    if kind == "execute":
        cmd = _raw_get(raw, "CommandLine", "command", "Command") or title
        info.update(kind="command", command=cmd,
                    reason=summary if summary and summary != cmd else "")
    elif kind in ("edit", "delete", "move"):
        if not files:
            p = _raw_get(raw, "TargetFile", "Path", "path")
            files = [p] if p else []
        info.update(kind="files", files=files, reason=summary or title)
    else:
        info.update(reason=summary or title or "a tool call")
    return info


def _pick(opts, kinds):
    for k in kinds:
        for o in opts:
            if o.get("kind") == k and o.get("optionId") is not None:
                return o
    return None


def _looks_like_auth(msg):
    low = str(msg or "").lower()
    return any(k in low for k in ("unauthenticated", "unauthorized", "not signed in",
                                  "sign in", "login", "log in", "credential", "oauth",
                                  "authentication", "auth required", "auth_required"))


def _agy_subtype(msg):
    """agy's error message as the "subtype" the UI already explains ("rate_limit…" puts the
    message back in the box and offers a retry, exactly like a refused Claude turn)."""
    low = str(msg or "").lower()
    if any(k in low for k in ("quota", "rate limit", "rate_limit", "ratelimit", "exhausted",
                              "usage limit", "weekly limit", "limit reached",
                              "too many requests", "429")):
        return "rate_limit_error"
    if _looks_like_auth(low):
        return "authentication_error"
    return "error"


def _iso_epoch(ts):
    """An ISO-8601 stamp ("2026-12-25T05:12:48Z") as epoch seconds, or None — the one shape
    of resets_at the UI reads (see usage._epoch, which this mirrors)."""
    if isinstance(ts, bool):
        return None
    if isinstance(ts, (int, float)):
        return float(ts)
    if not isinstance(ts, str) or not ts.strip():
        return None
    try:
        s = ts.strip()
        if s[-1] in ("Z", "z"):
            s = s[:-1] + "+00:00"
        d = datetime.fromisoformat(s)
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.timestamp()
    except Exception:
        return None


def _parse_usage(stdout):
    """`agy usage --json` → {window name: {"utilization", "resets_at"}}, or None.
    Buckets name their window ("weekly"); a weekly one is the seven-day window and anything
    shorter the five-hour one. Two groups on the same window → the one furthest along."""
    try:
        data = json.loads(stdout)
        groups = ((data.get("command") or {}).get("data") or {}).get("groups") or []
    except Exception:
        return None
    wins = {}
    for g in groups:
        if not isinstance(g, dict):
            continue
        for b in g.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            rf = b.get("remaining_fraction")
            if isinstance(rf, bool) or not isinstance(rf, (int, float)):
                continue
            window = str(b.get("window") or "").lower()
            name = "seven_day" if "week" in window else "five_hour"
            u = max(0.0, min(1.0, 1.0 - float(rf)))
            if name not in wins or u > wins[name]["utilization"]:
                wins[name] = {"utilization": u, "resets_at": _iso_epoch(b.get("reset_time"))}
    return wins or None


def _session_rows(sessions):
    """session/list entries as plain rows for the UI's past-conversation cards."""
    rows = []
    for s in sessions:
        if not isinstance(s, dict) or not s.get("sessionId"):
            continue
        title = str(s.get("title") or "").strip().replace("\n", " ")
        rows.append({"id": str(s["sessionId"]), "title": title[:120] or "(untitled)",
                     "subtitle": "", "mtime": _iso_epoch(s.get("updatedAt")) or 0.0})
    rows.sort(key=lambda r: r["mtime"], reverse=True)
    return rows


def _acp_mcp_servers():
    """The overlay's MCP_SERVERS in ACP's spelling, for session/new and session/resume.

    Unlike the Codex side (STRICT_MCP_CONFIG switches the user's own Codex servers off by
    name), the servers in agy's own MCP config stay on: ACP has no way to turn them off.
    ACP takes stdio and http servers; anything else (sse) is left out."""
    out = []
    mine = MCP_SERVERS if isinstance(MCP_SERVERS, dict) else {}
    for name, spec in mine.items():
        if not isinstance(spec, dict):
            continue
        if spec.get("url"):
            if str(spec.get("type") or "http").lower() not in ("http", "streamable-http"):
                dbg("agy_mcp", f"{name}: {spec.get('type')} servers aren't offered over ACP")
                continue
            headers = spec.get("headers") if isinstance(spec.get("headers"), dict) else {}
            out.append({"type": "http", "name": str(name), "url": str(spec["url"]),
                        "headers": [{"name": str(k), "value": str(v)}
                                    for k, v in headers.items()]})
        elif spec.get("command"):
            args = spec.get("args") if isinstance(spec.get("args"), list) else []
            env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
            out.append({"name": str(name), "command": str(spec["command"]),
                        "args": [str(a) for a in args],
                        "env": [{"name": str(k), "value": str(v)} for k, v in env.items()]})
    return out
