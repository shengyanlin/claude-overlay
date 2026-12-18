"""A stand-in for the `agy` CLI, for tests/test_agyworker.py.

Three entry points, picked by argv like the real binary's subcommands:
  acp ...           the ACP server: newline-delimited JSON-RPC 2.0 on stdio, with the message
                    shapes recorded from the real server (agy 1.6.0, 2026-12-18)
  usage --json      the allowance, shaped like `agy usage --json`
  login --status    exit 0 signed in, 1 signed out
Started through CLAUDE_OVERLAY_AGY_CMD, so AgyWorker runs its real process / reader / inbox
code (and its real CLI runs) against it. Every request, response and CLI run is appended to
$FAKE_AGY_LOG as one JSON line, which is what the tests assert on.

Knobs (environment):
  FAKE_AGY_REMAINING   the weekly bucket's remaining_fraction (default 0.6)
  FAKE_AGY_AUTH_FILE   a file; if it holds "out", `login --status` says signed out
                       (a file, not a variable, so a test can flip it mid-run)
  FAKE_AGY_NEW_FAIL    "auth" → session/new fails with an authentication error
  FAKE_AGY_MODE_FAIL   a file; while it holds "fail", session/set_mode is refused
Prompt behaviour is keyed off the prompt text:
  (default) thought, a command tool call, text "Hel"+"lo", usage, end_turn
  TWO       two messages (different messageIds), nothing between them
  ASK       asks permission for a command first (request id "1", a string — as recorded)
  EDIT      asks permission for a file edit
  SLOW      thinks, then waits for session/cancel
  STUCK     thinks, then never answers -- not even session/cancel
  SPAWN     starts a long-running child process (its pid logged as "child"), then STUCK
  FAIL      the prompt errors with a quota message; AUTHFAIL with an auth message
  REFUSE    stopReason "refusal"
  DIE       the process exits mid-turn
  /compact  agy's compaction: a summary message and a usage reading, then end_turn
"""
import json
import os
import sys

LOG = os.environ.get("FAKE_AGY_LOG")


def log(entry):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")


def send(msg):
    msg = dict(msg, jsonrpc="2.0")
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


_state = {"n": 0, "mode": "default", "level": "high", "model": "gem-a", "waiting": None,
          "asked": None}


def config_options():
    return [
        {"id": "model", "name": "Model", "category": "model", "type": "select",
         "currentValue": _state["model"],
         "options": [{"value": "gem-a", "name": "Gem A"}, {"value": "gem-b", "name": "Gem B"}]},
        {"id": "thought_level", "name": "Thinking Level", "category": "thought_level",
         "type": "select", "currentValue": _state["level"],
         "options": [{"value": v, "name": v.title()} for v in ("low", "medium", "high", "xhigh")]},
        {"id": "mode", "name": "Mode", "category": "mode", "type": "select",
         "currentValue": _state["mode"],
         "options": [{"value": v, "name": v} for v in ("default", "accept-edits", "auto", "plan")]},
    ]


def session_result(sid):
    return {"sessionId": sid,
            "models": {"availableModels": [{"modelId": "gem-a-high", "name": "Gem A (High)"}],
                       "currentModelId": "gem-a-high"},
            "modes": {"currentModeId": _state["mode"], "availableModes": [
                {"id": m, "name": m} for m in ("default", "accept-edits", "auto", "plan")]},
            "configOptions": config_options()}


def update(sid, **u):
    send({"method": "session/update", "params": {"sessionId": sid, "update": u}})


def tool_call(sid, cid, kind, title, raw, status="in_progress", locations=None):
    u = {"sessionUpdate": "tool_call", "toolCallId": cid, "name": "run_command", "args": raw,
         "status": status, "kind": kind, "title": title, "rawInput": raw}
    if locations:
        u["locations"] = [{"path": p} for p in locations]
    update(sid, **u)


def tool_done(sid, cid, kind, title, status="completed"):
    update(sid, sessionUpdate="tool_call_update", toolCallId=cid, kind=kind, title=title,
           status=status, rawOutput={"output": "ok", "exit_code": 0})


def text(sid, t, mid="step-1"):
    update(sid, sessionUpdate="agent_message_chunk", content={"type": "text", "text": t},
           messageId=mid)


def think(sid, t):
    update(sid, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": t},
           messageId="step-1")


def usage(sid, used, size=10000):
    update(sid, sessionUpdate="usage_update", used=used, size=size)


def end(rid, stop="end_turn"):
    send({"id": rid, "result": {"stopReason": stop, "usage": {"totalTokens": 1}}})


def prompt(rid, params):
    sid = params.get("sessionId")
    blocks = params.get("prompt") or []
    words = " ".join(b.get("text", "") for b in blocks if b.get("type") == "text")
    usage(sid, 0)                                   # the real server opens every turn so
    update(sid, sessionUpdate="session_info_update", title="A title")
    if words.strip() == "/compact":
        text(sid, "Summary of the conversation so far.", "step-9")
        usage(sid, 5000)                            # the compaction call's own tokens
        end(rid)
        return
    if "DIE" in words:
        think(sid, "about to go")
        sys.stdout.flush()
        os._exit(3)
    if "FAIL" in words and "AUTH" not in words:
        send({"id": rid, "error": {"code": -32000,
                                   "message": "Quota exceeded: RESOURCE_EXHAUSTED (weekly limit)"}})
        return
    if "AUTHFAIL" in words:
        send({"id": rid, "error": {"code": -32000,
                                   "message": "Unauthenticated: please run agy login"}})
        return
    if "REFUSE" in words:
        end(rid, "refusal")
        return
    if "SPAWN" in words:
        import subprocess
        child = subprocess.Popen([sys.executable, "-I", "-S", "-c",
                                  "import time; time.sleep(120)"])
        log({"child": child.pid})
        think(sid, "Running something long.\n\n")
        return
    if "STUCK" in words:
        think(sid, "Thinking forever.\n\n")
        return
    if "SLOW" in words:
        think(sid, "Thinking slowly.\n\n")
        _state["waiting"] = (rid, sid, "slow")
        return
    if "ASK" in words or "EDIT" in words:
        edit = "EDIT" in words
        kind = "edit" if edit else "execute"
        raw = ({"TargetFile": "C:\\work\\a.py"} if edit
               else {"CommandLine": "Remove-Item build", "toolSummary": "Delete the build folder"})
        title = "Edit a.py" if edit else "Remove-Item build"
        tool_call(sid, "c9", kind, title, raw, status="pending",
                  locations=["C:\\work\\a.py"] if edit else None)
        _state["waiting"] = (rid, sid, "ask")
        _state["asked"] = (kind, title)
        tc = {"sessionUpdate": "tool_call", "toolCallId": "c9", "status": "pending", "kind": kind,
              "title": title, "rawInput": raw}
        if edit:
            tc["locations"] = [{"path": "C:\\work\\a.py"}]
        send({"id": "1", "method": "session/request_permission", "params": {
            "sessionId": sid, "toolCall": tc,
            "options": [{"optionId": "allow", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "always", "name": "Always", "kind": "allow_always"},
                        {"optionId": "deny", "name": "Deny", "kind": "reject_once"}]}})
        return
    think(sid, "Planning.\n\n")
    if "TWO" in words:
        text(sid, "First.", "step-1")
        text(sid, "Second.", "step-2")
    else:
        tool_call(sid, "c1", "execute", "echo hi", {"CommandLine": "echo hi"})
        tool_done(sid, "c1", "execute", "echo hi")
        text(sid, "Hel", "step-2")
        text(sid, "lo", "step-2")
    usage(sid, 1000)
    end(rid)


def handle(msg):
    method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    if method is None:                              # a response to OUR request
        log({"response": msg})
        w = _state["waiting"]
        if w and w[2] in ("ask", "cancelled") and msg.get("id") == "1":
            prid, sid, how = w
            _state["waiting"] = None
            outcome = (msg.get("result") or {}).get("outcome") or {}
            kind, title = _state["asked"]
            if how == "cancelled" or outcome.get("outcome") == "cancelled":
                end(prid, "cancelled")
            elif outcome.get("optionId") in ("allow", "always"):
                update(sid, sessionUpdate="tool_call_update", toolCallId="c9", kind=kind,
                       title=title, status="in_progress")
                tool_done(sid, "c9", kind, title)
                text(sid, "done")
                usage(sid, 1200)
                end(prid)
            else:
                tool_done(sid, "c9", kind, title, status="failed")
                text(sid, "skipped")
                end(prid)
        return
    log({"method": method, "params": params})
    if rid is None:                                 # a notification
        if method == "session/cancel":
            w = _state["waiting"]
            if w and w[2] == "slow":
                _state["waiting"] = None
                usage(w[1], 900)
                end(w[0], "cancelled")
            elif w and w[2] == "ask":
                _state["waiting"] = (w[0], w[1], "cancelled")
        return
    if method == "initialize":
        send({"id": rid, "result": {"protocolVersion": 1, "agentCapabilities": {
            "loadSession": True, "promptCapabilities": {"image": True}},
            "agentInfo": {"name": "Fake ACP", "version": "9.9.9"}, "authMethods": []}})
    elif method == "session/new":
        if os.environ.get("FAKE_AGY_NEW_FAIL") == "auth":
            send({"id": rid, "error": {"code": -32000, "message": "Authentication required"}})
            return
        _state["n"] += 1
        send({"id": rid, "result": session_result(f"s-{_state['n']}")})
    elif method == "session/resume":
        sid = params.get("sessionId")
        if sid == "gone":
            send({"id": rid, "error": {"code": -32602, "message": "session not found: gone"}})
            return
        update(sid, sessionUpdate="session_info_update", title="Resumed")
        send({"id": rid, "result": session_result(sid)})
    elif method == "session/close":
        send({"id": rid, "result": {}})
    elif method == "session/list":
        send({"id": rid, "result": {"sessions": [
            {"sessionId": "old-1", "cwd": params.get("cwd"), "title": "Summarise the deck",
             "updatedAt": "2026-12-18T05:14:03Z"},
            {"sessionId": "old-2", "cwd": params.get("cwd"), "title": "Excel macro",
             "updatedAt": "2026-12-18T05:17:53Z"},
            {"cwd": "no id"}]}})
    elif method == "session/set_mode":
        f = os.environ.get("FAKE_AGY_MODE_FAIL")
        if f and os.path.exists(f) and open(f).read().strip() == "fail":
            send({"id": rid, "error": {"code": -32603, "message": "mode switch failed"}})
            return
        _state["mode"] = params.get("modeId")
        send({"id": rid, "result": {}})
        update(params.get("sessionId"), sessionUpdate="current_mode_update",
               currentModeId=_state["mode"])
    elif method == "session/set_config_option":
        cid, value = params.get("configId"), params.get("value")
        if cid == "thought_level":
            if value not in ("low", "medium", "high", "xhigh"):
                send({"id": rid, "error": {"code": -32602, "message": f"bad level {value}"}})
                return
            _state["level"] = value
        elif cid == "model":
            _state["model"] = value
        send({"id": rid, "result": {"configOptions": config_options()}})
        update(params.get("sessionId"), sessionUpdate="config_option_update",
               configOptions=config_options())
    elif method == "session/set_model":
        send({"id": rid, "result": {}})
    elif method == "session/prompt":
        prompt(rid, params)
    else:
        send({"id": rid, "error": {"code": -32601, "message": f"fake does not do {method}"}})


def cli(args):
    log({"cli": args})
    if args[:1] == ["usage"]:
        rf = float(os.environ.get("FAKE_AGY_REMAINING", "0.6"))
        print(json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
            {"name": "Gemini Models", "buckets": [
                {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
                 "remaining_fraction": rf, "reset_time": "2026-12-25T05:12:48Z"}]}]}}}))
        return 0
    if args[:1] == ["login"]:
        f = os.environ.get("FAKE_AGY_AUTH_FILE")
        state = open(f).read().strip() if f and os.path.exists(f) else ""
        if state == "offline":                     # measured: exit 1, on stderr
            print("Error: could not verify saved credentials: Post …: dial tcp", file=sys.stderr)
            return 1
        out = state == "out"
        print("Not signed in." if out else "Signed in as someone@example.com (Google OAuth).")
        return 1 if out else 0
    if args[:3] == ["conversations", "clean", "--yes"]:
        print("Deleted 1 conversation(s)")
        return 0
    print("unknown")
    return 2


def main():
    args = sys.argv[1:]
    if args[:1] != ["acp"]:
        sys.exit(cli(args))
    log({"acp": args})
    for raw in sys.stdin.buffer:            # UTF-8 on the wire, whatever the console's code page
        line = raw.decode("utf-8").strip()
        if line:
            handle(json.loads(line))


if __name__ == "__main__":
    main()
