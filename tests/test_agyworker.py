"""AgyWorker against a fake `agy` (tests/fake_agy_acp.py).

The worker runs for real — its own `agy acp` process, reader thread, inbox and its CLI runs
for the allowance and the login — and only the program on the other end is fake, so what is
tested is the protocol handling: which events the UI gets for a turn, what each request
carries, and how permission, failure, interrupt, compaction, resume and crash paths come
out. No test talks to the real agy: every real turn spends the user's weekly allowance."""
import json
import os
import queue
import sys
import time
import types

import pytest

import agyworker as aw

FAKE = os.path.join(os.path.dirname(__file__), "fake_agy_acp.py")


@pytest.fixture
def harness(tmp_path, monkeypatch):
    log = tmp_path / "agy.jsonl"
    auth = tmp_path / "auth"
    # -I -S: Python's own startup is most of each fake's cost (1.3-2.3 s measured on a
    # managed laptop), and the fake needs nothing from site-packages.
    monkeypatch.setenv("CLAUDE_OVERLAY_AGY_CMD", json.dumps([sys.executable, "-I", "-S", FAKE]))
    monkeypatch.setenv("FAKE_AGY_LOG", str(log))
    monkeypatch.setenv("FAKE_AGY_AUTH_FILE", str(auth))
    monkeypatch.delenv("FAKE_AGY_NEW_FAIL", raising=False)
    mode_fail = tmp_path / "mode_fail"
    monkeypatch.setenv("FAKE_AGY_MODE_FAIL", str(mode_fail))
    monkeypatch.setattr(aw, "MCP_SERVERS", {})
    workers = []

    class H:
        auth_file = auth
        mode_fail_file = mode_fail

        def start(self, permission_mode="bypassPermissions", effort="low", wait_ready=True):
            self.q = queue.Queue()
            self.w = aw.AgyWorker(self.q, permission_mode=permission_mode, effort=effort)
            workers.append(self.w)
            self.w.start()
            self.seen = []
            if wait_ready:
                self.wait("ready")
            return self.w

        def wait(self, kind, timeout=15, pred=None):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    k, p = self.q.get(timeout=0.1)
                except queue.Empty:
                    continue
                self.seen.append((k, p))
                if k == kind and (pred is None or pred(p)):
                    return p
            raise AssertionError(f"no {kind!r} within {timeout}s; saw {self.kinds()}")

        def event(self, kind, timeout=15, pred=None):
            for k, p in self.seen:
                if k == kind and (pred is None or pred(p)):
                    return p
            return self.wait(kind, timeout, pred)

        def kinds(self):
            return [k for k, _ in self.seen]

        def entries(self):
            if not log.exists():
                return []
            return [json.loads(l) for l in log.read_text("utf-8").splitlines() if l.strip()]

        def requests(self, method):
            return [e["params"] for e in self.entries() if e.get("method") == method]

        def responses(self):
            return [e["response"] for e in self.entries() if "response" in e]

        def cli_runs(self, sub):
            return [e["cli"] for e in self.entries() if e.get("cli", [None])[:1] == [sub]]

        def wait_for(self, cond, timeout=10):
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if cond():
                    return
                time.sleep(0.05)
            raise AssertionError("condition never held")

    h = H()
    yield h
    for w in workers:
        w.shutdown()
        w.join(5)


def test_command_override_then_path_then_installer_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_OVERLAY_AGY_CMD", json.dumps(["x", "y"]))
    assert aw.agy_command() == ["x", "y"]
    monkeypatch.delenv("CLAUDE_OVERLAY_AGY_CMD")
    monkeypatch.setattr(aw.shutil, "which", lambda n: None)
    exe = tmp_path / ("agy.exe" if sys.platform == "win32" else "agy")
    monkeypatch.setattr(aw, "_default_exe", lambda: str(exe))
    assert aw.agy_command() is None
    exe.write_text("x")
    assert aw.agy_command() == [str(exe)]
    monkeypatch.setattr(aw.shutil, "which", lambda n: "C:\\on\\path\\agy.exe")
    assert aw.agy_command() == ["C:\\on\\path\\agy.exe"]


def test_startup_opens_a_session_with_the_overlays_settings(harness):
    harness.start(permission_mode="bypassPermissions", effort="low")
    assert harness.event("session") == "s-1"
    models = harness.event("agy_models")
    assert [m["id"] for m in models] == ["gem-a", "gem-b"]
    assert models[0]["efforts"] == ["low", "medium", "high", "xhigh"]
    assert models[0]["is_default"] and models[0]["default_effort"] == "high"
    assert harness.event("agy_mode") == "auto"
    (acp,) = [e["acp"] for e in harness.entries() if "acp" in e]
    assert acp == ["acp", "--disable-telemetry"]
    new = harness.requests("session/new")[0]
    assert new["mcpServers"] == []
    assert new["_meta"]["antigravity"]["systemPrompt"]["append"] == aw.AGY_SYSTEM_APPEND
    assert harness.requests("session/set_mode")[0] == {"sessionId": "s-1", "modeId": "auto"}
    assert {"sessionId": "s-1", "configId": "thought_level", "value": "low"} in \
        harness.requests("session/set_config_option")
    init = harness.requests("initialize")[0]
    assert init["protocolVersion"] == 1 and init["clientCapabilities"]["terminal"] is False


def test_a_turn_streams_think_tool_text_result_then_usage(harness):
    harness.start()
    harness.w.ask("hello")
    harness.wait("turn_done")
    ctx = harness.wait("ctx")
    seen = harness.seen
    assert "".join(p for k, p in seen if k == "delta") == "Hello"
    assert ("think", "Planning.\n\n") in seen
    assert ("tool", ("Bash", {"command": "echo hi"})) in seen
    assert sum(1 for k, _ in seen if k == "tool") == 1        # updates don't repeat the line
    result = next(p for k, p in seen if k == "result")
    assert result["is_error"] is False and result["subtype"] == "success"
    kinds = harness.kinds()
    assert kinds.index("tool") < kinds.index("delta") < kinds.index("result") \
        < kinds.index("turn_done") < kinds.index("ctx")
    assert ctx == pytest.approx(10.0)
    assert ("ctx_tokens", 1000) in seen                       # the turn's opening 0 is ignored
    assert harness.requests("session/prompt")[0]["prompt"] == [{"type": "text", "text": "hello"}]


def test_two_messages_in_one_turn_get_a_paragraph_break(harness):
    harness.start()
    harness.w.ask("TWO")
    harness.wait("turn_done")
    assert "".join(p for k, p in harness.seen if k == "delta") == "First.\n\nSecond."


def test_read_only_asks_with_a_card_and_accept_picks_allow(harness):
    harness.start(permission_mode="plan")
    assert harness.event("agy_mode") == "default"
    assert not harness.requests("session/set_mode")        # agy already opens in "default"
    harness.w.ask("ASK")
    card = harness.wait("approval")
    assert card["rid"] == "1" and card["kind"] == "command"
    assert card["command"] == "Remove-Item build" and card["reason"] == "Delete the build folder"
    assert card["can_session"] is False     # agy's "always" is a permanent rule: never offered
    harness.w.respond_approval("1", "accept")
    harness.wait("turn_done")
    resp = next(r for r in harness.responses() if r.get("id") == "1")
    assert resp["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}
    assert "".join(p for k, p in harness.seen if k == "delta") == "done"


# "session" (not offered) can only ever give a one-time allow: agy's "always" would save a
# permanent rule to its settings, one that outranks Read-only from then on.
@pytest.mark.parametrize("decision,option", [("session", "allow"), ("decline", "deny")])
def test_approval_vocabulary(harness, decision, option):
    harness.start(permission_mode="default")
    harness.w.ask("ASK")
    harness.wait("approval")
    harness.w.respond_approval("1", decision)
    harness.wait("turn_done")
    resp = next(r for r in harness.responses() if r.get("id") == "1")
    assert resp["result"]["outcome"]["optionId"] == option


def test_an_edit_card_names_the_file(harness):
    harness.start(permission_mode="acceptEdits")
    assert harness.requests("session/set_mode")[0]["modeId"] == "accept-edits"
    harness.w.ask("EDIT")
    card = harness.wait("approval")
    assert card["kind"] == "files" and card["files"] == ["C:\\work\\a.py"]
    harness.w.respond_approval("1", "decline")
    harness.wait("turn_done")


def test_full_access_answers_agy_itself_with_no_card(harness):
    harness.start(permission_mode="bypassPermissions")
    harness.w.ask("ASK")
    harness.wait("turn_done")
    assert "approval" not in harness.kinds()
    resp = next(r for r in harness.responses() if r.get("id") == "1")
    assert resp["result"] == {"outcome": {"outcome": "selected", "optionId": "allow"}}


def test_auto_mode_still_shows_cards(harness):
    harness.start(permission_mode="auto")
    assert harness.event("agy_mode") == "auto"
    harness.w.ask("ASK")
    harness.wait("approval")
    harness.w.respond_approval("1", "accept")
    harness.wait("turn_done")


def test_interrupt_cancels_the_prompt(harness):
    harness.start()
    harness.w.ask("SLOW")
    harness.wait("think")
    harness.w.interrupt()
    harness.wait("turn_done")
    assert ("system", "⏹ stopped.") in harness.seen
    assert harness.requests("session/cancel") == [{"sessionId": "s-1"}]
    assert "result" not in harness.kinds()


def test_interrupt_answers_the_open_card_cancelled(harness):
    harness.start(permission_mode="plan")
    harness.w.ask("ASK")
    harness.wait("approval")
    harness.w.interrupt()
    assert harness.wait("approval_resolved") == "1"
    harness.wait("turn_done")
    resp = next(r for r in harness.responses() if r.get("id") == "1")
    assert resp["result"] == {"outcome": {"outcome": "cancelled"}}
    assert ("system", "⏹ stopped.") in harness.seen


def test_stop_before_the_prompt_goes_out_never_sends_it(harness, monkeypatch):
    harness.start()
    real = harness.w._build_prompt

    def stop_while_reading_attachments(text, paths):
        harness.w.interrupt()              # Stop clicked while the ask is still being prepared
        return real(text, paths)
    monkeypatch.setattr(harness.w, "_build_prompt", stop_while_reading_attachments)
    harness.w.ask("hello")
    harness.wait("turn_done")
    assert ("system", "⏹ stopped.") in harness.seen
    assert not harness.requests("session/prompt")


def test_effort_model_and_mode_changes_reach_agy(harness):
    harness.start(permission_mode="bypassPermissions", effort="low")
    harness.w.set_effort("xhigh")
    assert harness.wait("effort") == "xhigh"
    harness.w.set_model("gem-b")
    assert harness.wait("model") == "gem-b"
    harness.w.set_permission_mode("plan")
    assert harness.wait("permission_mode") == "plan"
    assert harness.wait("agy_mode") == "default"
    opts = harness.requests("session/set_config_option")
    assert {"sessionId": "s-1", "configId": "thought_level", "value": "xhigh"} in opts
    assert {"sessionId": "s-1", "configId": "model", "value": "gem-b"} in opts
    assert harness.requests("session/set_mode")[-1] == {"sessionId": "s-1", "modeId": "default"}
    # "" = agy's own level: back to what the session opened with before the overlay's "low"
    harness.w.set_effort("")
    assert harness.wait("effort") == ""
    harness.wait_for(lambda: harness.requests("session/set_config_option")[-1]["value"] == "high")


def test_a_level_agy_rejects_is_said_not_swallowed(harness):
    harness.start()
    harness.w.set_effort("max")
    harness.wait("effort")
    note = harness.event("system", pred=lambda p: "thinking level" in p)
    assert "'max'" in note


def test_read_only_mid_turn_stops_the_turn_first(harness):
    harness.start(permission_mode="bypassPermissions")
    harness.w.ask("SLOW")
    harness.wait("think")
    harness.w.set_permission_mode("plan")
    assert harness.wait("permission_mode") == "plan"
    kinds = harness.kinds()
    assert kinds.index("turn_done") < kinds.index("permission_mode")
    assert any("Read-only applies" in p for k, p in harness.seen if k == "system")


def test_read_only_agy_refuses_is_not_confirmed(harness):
    """agy still in "auto" after a failed switch: confirming Read-only would be false."""
    harness.start(permission_mode="bypassPermissions")
    harness.mode_fail_file.write_text("fail")
    harness.w.set_permission_mode("plan")
    assert harness.wait("permission_mode") == "bypassPermissions"
    assert any("didn't switch" in p for k, p in harness.seen if k == "system")
    assert "agy_mode" not in harness.kinds()[harness.kinds().index("permission_mode"):]


def test_read_only_sends_nothing_while_agy_is_in_another_mode(harness):
    """A session that came back in another mode, and the switch fails: nothing goes out."""
    harness.start(permission_mode="bypassPermissions")
    harness.mode_fail_file.write_text("fail")
    harness.w._perm = "plan"                     # as after a resume into "auto"
    harness.w.ask("hello")
    err = harness.wait("error")
    assert "Not sent" in err and "Read-only" in err
    harness.wait("turn_done")
    assert harness.requests("session/prompt") == []


def test_a_stop_agy_ignores_ends_the_process_before_going_on(harness, monkeypatch):
    """Clear while agy ignores session/cancel: its process (and what it started) is ended
    before the new conversation opens, in a new process."""
    monkeypatch.setattr(aw, "_CANCEL_WAIT", 1)
    harness.start()
    harness.w.ask("STUCK")
    harness.wait("think")
    old = harness.w._rpc
    harness.w.reset()
    harness.wait("reset_done", timeout=20)
    assert old.proc.poll() is not None           # the stuck process is gone
    harness.wait("ready")                        # the new conversation, in a new process
    assert harness.w._rpc is not old and harness.w._rpc.alive
    assert len(harness.requests("initialize")) == 2


def test_a_process_that_wont_end_holds_the_clear_until_it_has(harness, monkeypatch):
    """The kill fails: Clear must not go ahead (no reset_done, no new process) while the old
    process lives -- and goes ahead once it is gone."""
    monkeypatch.setattr(aw, "_CANCEL_WAIT", 1)
    real_kill = aw._Rpc.kill_tree
    monkeypatch.setattr(aw._Rpc, "kill_tree", lambda self: False)
    harness.start()
    harness.w.ask("STUCK")
    harness.wait("think")
    old = harness.w._rpc
    harness.w.reset()
    err = harness.wait("error", timeout=10)
    assert "didn't stop" in err
    time.sleep(1.5)
    while not harness.q.empty():
        harness.seen.append(harness.q.get_nowait())
    assert "reset_done" not in harness.kinds() and "turn_done" not in harness.kinds()
    assert len(harness.requests("initialize")) == 1 and old.proc.poll() is None
    assert real_kill(old)                         # it ends after all (by hand, say)
    harness.wait("reset_done", timeout=20)
    harness.wait("ready")
    assert len(harness.requests("initialize")) == 2


def _pid_alive(pid):
    if sys.platform == "win32":
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x1000, False, pid)        # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code))
        k32.CloseHandle(ctypes.c_void_p(h))
        return code.value == 259                       # STILL_ACTIVE
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def test_a_stuck_turn_ends_what_agy_started_too(harness, monkeypatch):
    """The command agy is running dies with it -- not just agy.exe."""
    monkeypatch.setattr(aw, "_CANCEL_WAIT", 1)
    harness.start()
    harness.w.ask("SPAWN")
    harness.wait("think")
    harness.wait_for(lambda: any("child" in e for e in harness.entries()))
    child = next(e["child"] for e in harness.entries() if "child" in e)
    assert _pid_alive(child)
    harness.w.reset()
    harness.wait("reset_done", timeout=20)
    assert not _pid_alive(child)


def test_kill_tree_is_never_agy_alone_passed_off_as_the_tree(monkeypatch):
    """However the tree kill fails (job, taskkill timeout or partial kill, process group),
    kill_tree says False and leaves the process as it was -- no agy-only fallback."""
    rpc = aw._Rpc([sys.executable, "-I", "-S", FAKE], queue.Queue(), 1)
    try:
        monkeypatch.setattr(aw, "_job_kill", lambda job, timeout=5: False)
        monkeypatch.setattr(aw, "_taskkill_tree", lambda pid: False)
        monkeypatch.setattr(aw, "_group_kill", lambda proc, timeout=5: False)
        assert rpc.kill_tree() is False
        rpc.job = None                                 # the no-job path, too
        assert rpc.kill_tree() is False
        assert rpc.proc.poll() is None and rpc.alive
    finally:
        monkeypatch.undo()
        rpc.proc.kill()
        rpc.proc.wait(5)


@pytest.mark.parametrize("outcome,ok", [(0, True), (1, False), (128, False), ("timeout", False)])
def test_taskkill_counts_only_a_clean_exit(monkeypatch, outcome, ok):
    def run(*a, **k):
        if outcome == "timeout":
            raise aw.subprocess.TimeoutExpired("taskkill", 10)
        return types.SimpleNamespace(returncode=outcome)
    monkeypatch.setattr(aw.subprocess, "run", run)
    assert aw._taskkill_tree(1234) is ok


def test_reset_confirms_before_the_new_session_id(harness):
    harness.start()
    harness.w.reset()
    harness.wait("session", pred=lambda p: p == "s-2")
    kinds = harness.kinds()
    assert kinds.index("reset_done") < len(kinds) - 1 - kinds[::-1].index("session")
    assert len(harness.requests("session/new")) == 2


def test_resume_success_and_failure(harness):
    harness.start()
    harness.w.resume("old-1")
    harness.wait("resumed")
    assert ("session", "old-1") in harness.seen
    params = harness.requests("session/resume")[0]
    assert params["sessionId"] == "old-1" and "systemPrompt" in params["_meta"]["antigravity"]
    harness.w.resume("gone")
    harness.wait("resume_failed")
    assert harness.w._session_id == "old-1"           # the previous one is kept
    harness.w.ask("hi")
    harness.wait("turn_done")
    assert harness.requests("session/prompt")[-1]["sessionId"] == "old-1"


def test_compact_reports_and_its_summary_is_not_chat(harness):
    harness.start()
    harness.w.ask("hi")
    harness.wait("turn_done")
    harness.wait("ctx")
    n = len(harness.seen)
    harness.w.compact()
    assert harness.wait("compacting") == {"pre_tokens": 1000}
    done = harness.wait("compact_done")
    assert done["status"] == "ok" and done["detail"] is None
    assert done["meta"]["pre_tokens"] == 1000 and done["meta"]["post_tokens"] is None
    after = [k for k, _ in harness.seen[n:]]
    assert "delta" not in after and "turn_done" not in after and "ctx" not in after
    assert harness.requests("session/prompt")[-1]["prompt"] == [{"type": "text", "text": "/compact"}]


def test_list_sessions_rows(harness):
    harness.start()
    harness.w.list_sessions()
    rows = harness.wait("agy_sessions")
    assert [r["id"] for r in rows] == ["old-2", "old-1"]          # newest first, id-less dropped
    assert rows[1]["title"] == "Summarise the deck" and rows[0]["mtime"] > rows[1]["mtime"]
    assert harness.requests("session/list")[0]["cwd"] == aw.WORKING_DIR


def test_quota_becomes_agy_quota_and_a_reading(harness, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_REMAINING", "0.15")
    harness.start()
    q = harness.event("agy_quota")
    w = q["windows"]["seven_day"]
    assert w["utilization"] == pytest.approx(0.85)
    assert w["resets_at"] == pytest.approx(1798175568.0)          # 2026-12-25T05:12:48Z, epoch s
    assert q["status"] is None
    r = harness.event("quota")
    assert r["status"] == "allowed_warning" and r["window"] == "seven_day"
    assert harness.cli_runs("usage")[0] == ["usage", "--json"]


def test_auth_changes_are_announced_once_each(harness):
    harness.start()
    assert harness.event("agy_auth") == {"ok": True}
    harness.auth_file.write_text("out")
    harness.w.recheck_auth()
    assert harness.wait("agy_auth", timeout=10) == {"ok": False}
    harness.auth_file.write_text("in")
    harness.w.recheck_auth()
    assert harness.wait("agy_auth", timeout=10) == {"ok": True}
    assert sum(1 for k, _ in harness.seen if k == "agy_auth") == 3


def test_a_signed_out_session_open_says_how_to_sign_in(harness, monkeypatch):
    monkeypatch.setenv("FAKE_AGY_NEW_FAIL", "auth")
    harness.start(wait_ready=False)
    err = harness.wait("error")
    assert "agy login" in err
    assert harness.event("agy_auth") == {"ok": False}


def test_quota_failure_reads_as_a_rate_limit(harness):
    harness.start()
    harness.w.ask("FAIL")
    harness.wait("turn_done")
    result = next(p for k, p in harness.seen if k == "result")
    assert result["is_error"] is True and result["subtype"] == "rate_limit_error"
    assert "Quota exceeded" in result["result"]
    assert "error" not in harness.kinds()           # said once, by the result


def test_auth_failure_rechecks_the_login(harness):
    harness.start()
    harness.event("agy_auth")
    before = len(harness.cli_runs("login"))
    harness.w.ask("AUTHFAIL")
    harness.wait("turn_done")
    result = next(p for k, p in harness.seen if k == "result")
    assert result["subtype"] == "authentication_error" and "agy login" in result["result"]
    harness.wait_for(lambda: len(harness.cli_runs("login")) > before)


def test_refusal_is_an_error_result(harness):
    harness.start()
    harness.w.ask("REFUSE")
    harness.wait("turn_done")
    result = next(p for k, p in harness.seen if k == "result")
    assert result["is_error"] is True and result["subtype"] == "refusal"


def test_process_death_mid_turn_then_the_next_ask_resumes_the_session(harness):
    harness.start()
    harness.w.ask("DIE now")
    err = harness.wait("error")
    assert "stopped unexpectedly" in err
    harness.wait("turn_done")
    harness.w.ask("hello again")
    harness.wait("result")
    assert harness.requests("session/resume")[-1]["sessionId"] == "s-1"
    assert harness.requests("session/prompt")[-1]["sessionId"] == "s-1"


def test_attachments_inline_images_and_name_bad_files(harness, tmp_path):
    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 16)
    harness.start()
    harness.w.ask("look", [str(img), str(tmp_path / "gone.png")])
    err = harness.wait("error")
    assert "gone.png" in err and "no longer there" in err
    harness.wait("turn_done")
    blocks = harness.requests("session/prompt")[0]["prompt"]
    assert blocks[0] == {"type": "text", "text": "look"}
    assert blocks[1]["type"] == "image" and blocks[1]["mimeType"] == "image/png"
    import base64
    assert base64.b64decode(blocks[1]["data"]) == img.read_bytes()


def test_mcp_servers_in_acp_spelling(monkeypatch):
    monkeypatch.setattr(aw, "MCP_SERVERS", {
        "files": {"command": "npx", "args": ["-y", "srv"], "env": {"K": "v"}},
        "web": {"type": "http", "url": "https://x.example/mcp", "headers": {"A": "b"}},
        "old": {"type": "sse", "url": "https://y.example/sse"}})
    assert aw._acp_mcp_servers() == [
        {"name": "files", "command": "npx", "args": ["-y", "srv"],
         "env": [{"name": "K", "value": "v"}]},
        {"type": "http", "name": "web", "url": "https://x.example/mcp",
         "headers": [{"name": "A", "value": "b"}]}]


def test_no_agy_cli_says_how_to_install_and_ends_the_turn(monkeypatch):
    monkeypatch.setattr(aw, "agy_command", lambda: None)
    q = queue.Queue()
    w = aw.AgyWorker(q)
    w.start()
    try:
        k, p = q.get(timeout=5)
        assert k == "error"
        assert "install.ps1" in p and "agy login" in p
        w.ask("hi")
        kinds = []
        end = time.monotonic() + 5
        while "turn_done" not in kinds and time.monotonic() < end:
            kinds.append(q.get(timeout=5)[0])
        assert kinds[-1] == "turn_done" and "error" in kinds
    finally:
        w.shutdown()
        w.join(5)


@pytest.mark.parametrize("msg,sub", [
    ("Quota exceeded: RESOURCE_EXHAUSTED", "rate_limit_error"),
    ("429 Too Many Requests", "rate_limit_error"),
    ("Unauthenticated: please run agy login", "authentication_error"),
    ("something else broke", "error"),
])
def test_error_subtypes(msg, sub):
    assert aw._agy_subtype(msg) == sub


def test_tool_lines_use_the_claude_side_names():
    assert aw._tool_line({"kind": "read", "title": "File x",
                          "locations": [{"path": "C:\\a\\x.py"}]}) == ("Read", {"file_path": "C:\\a\\x.py"})
    assert aw._tool_line({"kind": "edit", "rawInput": {"TargetFile": "b.py"}}) == \
        ("Edit", {"file_path": "b.py"})
    assert aw._tool_line({"kind": "search", "title": "TODO"}) == ("Grep", {"pattern": "TODO"})
    assert aw._tool_line({"kind": "fetch", "rawInput": {"Url": "https://e.x"}}) == \
        ("WebFetch", {"url": "https://e.x"})
    assert aw._tool_line({"kind": "think", "title": "Planning"}) == ("Planning", {})


def test_read_only_warns_about_agys_own_allow_rules(harness, tmp_path, monkeypatch):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"permissions": {"allow": ["command(git)",
                                                              "read_file(/var/log)"]}}))
    monkeypatch.setattr(aw, "_AGY_SETTINGS", settings)
    harness.start(permission_mode="plan")
    line = harness.event("system", pred=lambda t: "allow rules" in t)
    assert "command(git)" in line and "read_file" not in line and "Read-only can't" in line


def test_a_session_nothing_was_sent_in_is_closed_and_deleted_when_replaced(harness):
    """agy writes every session/new to disk; the one opened at launch or by Clear and never
    used must not be left behind — and a used one must never be deleted."""
    harness.start()
    empty = harness.event("session")
    harness.w.reset()                                     # nothing sent: closed + dropped
    harness.wait("reset_done")
    used = harness.wait("session")
    harness.wait_for(lambda: ["conversations", "clean", "--yes", empty]
                     in harness.cli_runs("conversations"), 30)
    assert {"sessionId": empty} in harness.requests("session/close")   # let go of it first
    harness.w.ask("hi")
    harness.wait("turn_done")
    harness.w.reset()                                     # something sent: closed, kept
    harness.wait("reset_done")
    last = harness.wait("session")
    harness.wait_for(lambda: {"sessionId": used} in harness.requests("session/close"), 30)
    harness.w.shutdown()                                  # unused at close: dropped
    harness.w.join(10)
    harness.wait_for(lambda: ["conversations", "clean", "--yes", last]
                     in harness.cli_runs("conversations"), 30)
    assert ["conversations", "clean", "--yes", used] not in harness.cli_runs("conversations")


def test_offline_is_not_signed_out(harness):
    harness.start()
    assert harness.event("agy_auth") == {"ok": True}
    harness.auth_file.write_text("offline")       # `login --status` now exits 1, "could not verify"
    runs = len(harness.cli_runs("login"))
    harness.w.recheck_auth()
    harness.wait_for(lambda: len(harness.cli_runs("login")) > runs, 30)
    end = time.monotonic() + 2                     # let its answer be handled
    while time.monotonic() < end:
        try:
            harness.seen.append(harness.q.get(timeout=0.1))
        except queue.Empty:
            pass
    assert ("agy_auth", {"ok": False}) not in harness.seen


def test_the_allow_rule_warning_comes_on_every_entry_into_read_only(harness, tmp_path, monkeypatch):
    """Full access "default" and Read-only are the same agy mode: entering Read-only from it
    must still warn."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"permissions": {"allow": ["command(git)"]}}))
    monkeypatch.setattr(aw, "_AGY_SETTINGS", settings)
    harness.start(permission_mode="default")
    harness.w.set_permission_mode("plan")
    assert harness.wait("permission_mode") == "plan"
    assert "command(git)" in harness.wait("system", pred=lambda t: "allow rules" in t)


def test_a_resumed_conversation_is_never_deleted_as_unused(harness):
    harness.start()
    first = harness.event("session")
    harness.w.resume("s-old")                             # nothing sent in it here
    harness.wait("resumed")
    harness.w.reset()
    harness.wait("reset_done")
    harness.wait("session")
    harness.wait_for(lambda: {"sessionId": "s-old"} in harness.requests("session/close"), 30)
    harness.wait_for(lambda: ["conversations", "clean", "--yes", first]   # the empty one
                     in harness.cli_runs("conversations"), 30)            # the resume replaced
    assert ["conversations", "clean", "--yes", "s-old"] not in harness.cli_runs("conversations")
