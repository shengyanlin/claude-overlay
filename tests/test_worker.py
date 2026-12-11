# -*- coding: utf-8 -*-
"""
Unit tests for ClaudeWorker (worker.py).

SAFETY: We NEVER call .start(), .run(), .shutdown(), or any async/connect method.
We only construct ClaudeWorker(queue.Queue()) and exercise pure/sync/static methods.
No network, no CLI, no GUI.
"""

import asyncio
import json
import queue
import pytest

import worker as worker_module
from worker import ClaudeWorker
import config


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_worker():
    """Return a fresh ClaudeWorker backed by a plain Queue (no debug tap)."""
    return ClaudeWorker(queue.Queue())


def _drain(q):
    """Every (kind, payload) the worker queued onto its UI queue, in order."""
    out = []
    while not q.empty():
        out.append(q.get_nowait())
    return out


# ---------------------------------------------------------------------------
# 1. Enqueue helpers
# ---------------------------------------------------------------------------

class TestEnqueueHelpers:

    def test_ask_no_images(self):
        w = make_worker()
        w.ask("hi")
        assert w.req.get_nowait() == ("ask", ("hi", []))

    def test_ask_with_images(self):
        w = make_worker()
        w.ask("hi", ["/tmp/x.png"])
        assert w.req.get_nowait() == ("ask", ("hi", ["/tmp/x.png"]))

    def test_ask_image_paths_none_treated_as_empty(self):
        w = make_worker()
        w.ask("hello", None)
        assert w.req.get_nowait() == ("ask", ("hello", []))

    def test_reset(self):
        w = make_worker()
        w.reset()
        assert w.req.get_nowait() == ("reset", None)

    def test_compact(self):
        w = make_worker()
        w.compact()
        assert w.req.get_nowait() == ("compact", None)

    def test_set_model(self):
        w = make_worker()
        w.set_model("sonnet")
        assert w.req.get_nowait() == ("set_model", "sonnet")

    def test_ask_returns_none(self):
        w = make_worker()
        result = w.ask("hi")
        w.req.get_nowait()  # drain
        assert result is None


# ---------------------------------------------------------------------------
# 2. _compact_meta
# ---------------------------------------------------------------------------

class TestCompactMeta:

    # A minimal local class whose __name__ is "SystemMessage"
    class SystemMessage:
        def __init__(self, subtype, data):
            self.subtype = subtype
            self.data = data

    def _good_msg(self):
        return self.SystemMessage(
            subtype="compact_boundary",
            data={"compact_metadata": {
                "pre_tokens": 100,
                "post_tokens": 20,
                "duration_ms": 5,
                "trigger": "manual",
            }},
        )

    def test_happy_path(self):
        result = ClaudeWorker._compact_meta(self._good_msg())
        assert result == {
            "pre_tokens": 100,
            "post_tokens": 20,
            "duration_ms": 5,
            "trigger": "manual",
        }

    def test_wrong_subtype_returns_none(self):
        msg = self.SystemMessage(subtype="other", data={
            "compact_metadata": {"pre_tokens": 1, "post_tokens": 1}
        })
        assert ClaudeWorker._compact_meta(msg) is None

    def test_data_not_dict_returns_none(self):
        msg = self.SystemMessage(subtype="compact_boundary", data="not-a-dict")
        assert ClaudeWorker._compact_meta(msg) is None

    def test_data_none_returns_none(self):
        msg = self.SystemMessage(subtype="compact_boundary", data=None)
        assert ClaudeWorker._compact_meta(msg) is None

    def test_data_missing_compact_metadata_returns_none(self):
        msg = self.SystemMessage(subtype="compact_boundary", data={"other_key": 1})
        assert ClaudeWorker._compact_meta(msg) is None

    def test_compact_metadata_not_dict_returns_none(self):
        msg = self.SystemMessage(subtype="compact_boundary",
                                 data={"compact_metadata": "string"})
        assert ClaudeWorker._compact_meta(msg) is None

    def test_wrong_class_name_returns_none(self):
        """A class NOT named 'SystemMessage' must be rejected."""
        class NotASystemMessage:
            subtype = "compact_boundary"
            data = {"compact_metadata": {"pre_tokens": 10, "post_tokens": 5}}

        assert ClaudeWorker._compact_meta(NotASystemMessage()) is None

    def test_plain_object_returns_none(self):
        assert ClaudeWorker._compact_meta(object()) is None


# ---------------------------------------------------------------------------
# 3. _compact_result_signal
# ---------------------------------------------------------------------------

class TestCompactResultSignal:

    class SystemMessage:
        def __init__(self, data):
            self.data = data

    def test_success_signal(self):
        msg = self.SystemMessage(data={"compact_result": "success"})
        assert ClaudeWorker._compact_result_signal(msg) == "success"

    def test_error_string_signal(self):
        msg = self.SystemMessage(data={"compact_result": "error"})
        assert ClaudeWorker._compact_result_signal(msg) == "error"

    def test_no_compact_result_key_returns_none(self):
        msg = self.SystemMessage(data={"other": "value"})
        assert ClaudeWorker._compact_result_signal(msg) is None

    def test_data_not_dict_returns_none(self):
        msg = self.SystemMessage(data="string")
        assert ClaudeWorker._compact_result_signal(msg) is None

    def test_non_system_message_returns_none(self):
        class OtherMessage:
            data = {"compact_result": "success"}
        assert ClaudeWorker._compact_result_signal(OtherMessage()) is None

    def test_plain_object_returns_none(self):
        assert ClaudeWorker._compact_result_signal(object()) is None


# ---------------------------------------------------------------------------
# 4. _build_query
# ---------------------------------------------------------------------------

class TestAutoCompactBoundary:
    """The CLI's AUTOMATIC compaction arrives as a compact_boundary SystemMessage inside a
    NORMAL turn's stream (only explicit /compact goes through the compact flow with its
    compact_done). The dispatcher must surface it, or the UI's screenshot dedupe keeps
    pointing the model at an image the compaction summary just dropped."""

    class SystemMessage:
        def __init__(self, subtype, data=None):
            self.subtype = subtype
            self.data = data

    def test_compact_boundary_emits_auto_compacted(self):
        w = make_worker()
        w._dispatch(self.SystemMessage(subtype="compact_boundary", data={}), {})
        assert ("auto_compacted", None) in _drain(w.ui)

    def test_init_does_not_emit_auto_compacted(self):
        w = make_worker()
        w._dispatch(self.SystemMessage(subtype="init", data={"session_id": "s1"}), {})
        assert all(k != "auto_compacted" for k, _ in _drain(w.ui))


class TestBuildQuery:

    def test_no_images_returns_plain_text(self):
        w = make_worker()
        result = w._build_query("hello", [])
        assert result == "hello"

    def test_inline_disabled_returns_plain_text(self, monkeypatch):
        # worker uses `from config import *`, so IMAGE_INPUT lives directly in
        # the worker module namespace (not worker.config).
        monkeypatch.setattr(worker_module, "IMAGE_INPUT", "read")
        w = make_worker()
        result = w._build_query("hello", ["/tmp/fake.png"])
        assert result == "hello"

    def test_with_real_png_returns_async_gen(self, tmp_path):
        """With a real PNG, _build_query returns an async-generator."""
        try:
            from PIL import Image
        except ImportError:
            pytest.skip("Pillow not installed")
        p = tmp_path / "red.png"
        Image.new("RGB", (4, 4), "red").save(str(p))

        w = make_worker()
        result = w._build_query("look", [str(p)])
        assert hasattr(result, "__anext__"), "Expected an async generator"

    def test_with_real_png_yields_image_block(self, tmp_path):
        """Drive the async-gen and confirm ONE image block (type=image, source.type=base64)."""
        try:
            from PIL import Image
        except ImportError:
            pytest.skip("Pillow not installed")
        p = tmp_path / "red.png"
        Image.new("RGB", (4, 4), "red").save(str(p))

        w = make_worker()
        agen = w._build_query("look", [str(p)])

        async def collect():
            msgs = []
            async for m in agen:
                msgs.append(m)
            return msgs

        msgs = asyncio.run(collect())
        assert len(msgs) == 1
        content = msgs[0]["message"]["content"]
        image_blocks = [b for b in content if b.get("type") == "image"]
        assert len(image_blocks) == 1
        assert image_blocks[0]["source"]["type"] == "base64"

    def test_dedupe_same_path_yields_one_image_block(self, tmp_path):
        """Passing the same path twice should yield only ONE image block."""
        try:
            from PIL import Image
        except ImportError:
            pytest.skip("Pillow not installed")
        p = tmp_path / "red.png"
        Image.new("RGB", (4, 4), "red").save(str(p))

        w = make_worker()
        agen = w._build_query("look", [str(p), str(p)])

        async def collect():
            msgs = []
            async for m in agen:
                msgs.append(m)
            return msgs

        msgs = asyncio.run(collect())
        content = msgs[0]["message"]["content"]
        image_blocks = [b for b in content if b.get("type") == "image"]
        assert len(image_blocks) == 1

    def test_byte_cap_skips_image_and_queues_error(self, tmp_path, monkeypatch):
        """When MAX_INLINE_IMAGE_BYTES is set to 1, the PNG is skipped and
        an ('error', ...) item lands on the ui queue.

        Because 'x' is non-empty text, _build_query still returns an async-gen
        (content list has the text block); there are just no image blocks.
        """
        try:
            from PIL import Image
        except ImportError:
            pytest.skip("Pillow not installed")
        p = tmp_path / "red.png"
        Image.new("RGB", (4, 4), "red").save(str(p))

        # The PNG is certainly larger than 1 byte
        monkeypatch.setattr(worker_module, "MAX_INLINE_IMAGE_BYTES", 1)

        ui_q = queue.Queue()
        w = ClaudeWorker(ui_q)
        result = w._build_query("x", [str(p)])

        # Since text "x" is present, content has the text block → async-gen returned
        assert hasattr(result, "__anext__"), "Expected async gen (text block present)"

        # Drive it to confirm no image blocks in content
        async def collect():
            msgs = []
            async for m in result:
                msgs.append(m)
            return msgs

        msgs = asyncio.run(collect())
        assert len(msgs) == 1
        content = msgs[0]["message"]["content"]
        image_blocks = [b for b in content if b.get("type") == "image"]
        assert len(image_blocks) == 0, "Image should have been skipped due to byte cap"
        # Text block must still be present
        text_blocks = [b for b in content if b.get("type") == "text"]
        assert len(text_blocks) == 1

        # An error must have been queued describing the skipped image
        item = ui_q.get_nowait()
        assert item[0] == "error"
        msg_text = item[1].lower()
        assert ("image" in msg_text or "couldn't" in msg_text or "sent" in msg_text)


# ---------------------------------------------------------------------------
# 5. _make_options
# ---------------------------------------------------------------------------

class TestMakeOptions:

    def test_returns_without_raising(self):
        w = make_worker()
        opts = w._make_options()
        assert opts is not None

    def test_has_model_attribute(self):
        # A fresh worker defaults _resolved_model to config.MODEL (the alias), so before any
        # startup resolution runs the options carry the alias — unchanged old behaviour.
        w = make_worker()
        assert w._resolved_model == config.MODEL
        opts = w._make_options()
        assert hasattr(opts, "model")
        assert opts.model == config.MODEL

    def test_make_options_uses_resolved_model(self):
        # Once run() has resolved the alias to a concrete id, _make_options must pass THAT
        # id to the SDK (the streaming-alias-lag fix) — not the raw alias.
        w = make_worker()
        w._resolved_model = "claude-opus-4-8"
        opts = w._make_options()
        assert opts.model == "claude-opus-4-8"

    def test_pins_the_cli_found_on_path(self, monkeypatch):
        # Without cli_path the SDK runs the claude.exe bundled in its wheel, which `claude
        # update` never touches — a newer model then 400s with "Claude Code 2.1.150 does not
        # support this model". The session must run the same CLI modelresolve probes.
        monkeypatch.setattr(worker_module.shutil, "which",
                            lambda name, *a, **k: r"C:\bin\claude.exe" if name == "claude" else None)
        opts = make_worker()._make_options()
        assert str(opts.cli_path) == r"C:\bin\claude.exe"

    def test_npm_cmd_shim_resolves_to_the_exe_behind_it(self, monkeypatch, tmp_path):
        # Newer SDKs refuse to run a .cmd ("Refusing to execute batch script"), and a global
        # npm install's PATH entry IS claude.cmd — pass the native exe it forwards to.
        exe = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(b"")
        monkeypatch.setattr(worker_module.shutil, "which",
                            lambda *a, **k: str(tmp_path / "claude.CMD"))
        opts = make_worker()._make_options()
        assert str(opts.cli_path) == str(exe)

    def test_cmd_shim_with_no_exe_behind_it_is_never_passed(self, monkeypatch, tmp_path):
        monkeypatch.setattr(worker_module.shutil, "which",
                            lambda *a, **k: str(tmp_path / "claude.cmd"))
        opts = make_worker()._make_options()
        assert opts.cli_path is None

    def test_no_cli_on_path_leaves_sdk_discovery_alone(self, monkeypatch):
        # Nothing on PATH: pass nothing, so the SDK's bundled CLI is still a fallback
        # rather than the overlay refusing to start.
        monkeypatch.setattr(worker_module.shutil, "which", lambda *a, **k: None)
        opts = make_worker()._make_options()
        assert opts.cli_path is None

    def test_cli_stderr_is_always_piped(self):
        # No callback → the SDK lets the CLI inherit OUR stderr, and under pythonw there is
        # none: the CLI's first startup warning ("Unknown --effort value 'auto'") then exits
        # it with code 1 and the overlay can't start. A callback makes the SDK pipe it.
        w = make_worker()
        opts = w._make_options()
        assert callable(getattr(opts, "stderr", None))
        opts.stderr("Warning: Unknown --effort value 'auto'\n")
        assert list(w._stderr_tail) == ["Warning: Unknown --effort value 'auto'"]

    def test_has_cwd_attribute(self):
        w = make_worker()
        opts = w._make_options()
        assert hasattr(opts, "cwd")
        assert opts.cwd == config.WORKING_DIR

    def test_disallows_ask_user_question(self):
        # AskUserQuestion must be removed from the tool schema so the model can't call an
        # interactive question tool the overlay can't answer (which would hang the turn).
        w = make_worker()
        opts = w._make_options()
        assert hasattr(opts, "disallowed_tools")
        assert "AskUserQuestion" in (opts.disallowed_tools or [])

    def test_no_mcp_servers_by_default(self, monkeypatch):
        # THE no-op guarantee for everyone who hasn't opted in. config.MCP_SERVERS ships
        # empty, and an empty value must leave the options exactly as they were before the
        # feature existed — no server declared, nothing dialled, no "needs authentication"
        # entry. conftest already points the config override at a path that can't exist, so
        # this is the real default; the monkeypatch just makes the test independent of
        # whatever the machine running it has in its own config.json.
        monkeypatch.setattr(worker_module, "MCP_SERVERS", {})
        opts = make_worker()._make_options()
        assert not getattr(opts, "mcp_servers", None), (
            "an empty MCP_SERVERS must not put anything in mcp_servers — a released build "
            "would otherwise make every user's overlay connect to a server they never set"
        )

    def test_declared_mcp_servers_are_passed_through(self, monkeypatch):
        # And when opted in, the dict reaches the SDK unchanged (same shape the CLI takes),
        # because under strict_mcp_config this is the ONLY route an MCP server has in.
        servers = {"notion": {"type": "http", "url": "https://mcp.notion.com/mcp"}}
        monkeypatch.setattr(worker_module, "MCP_SERVERS", servers)
        opts = make_worker()._make_options()
        assert opts.mcp_servers == servers

    def test_effort_unset_passes_no_extra_args(self, monkeypatch):
        # The no-op guarantee: with EFFORT="" (the shipped default) the options must carry
        # no --effort, so the CLI keeps resolving effort exactly as it did before the knob
        # existed (user settings.json effortLevel, or its own default).
        monkeypatch.setattr(worker_module, "EFFORT", "")
        opts = make_worker()._make_options()
        assert not getattr(opts, "extra_args", None)

    def test_effort_set_reaches_extra_args(self, monkeypatch):
        # extra_args is the SDK's raw-flag passthrough: {"effort": "medium"} becomes
        # `--effort medium` on the spawned CLI — the whole feature is this one flag.
        monkeypatch.setattr(worker_module, "EFFORT", "medium")
        opts = make_worker()._make_options()
        assert getattr(opts, "extra_args", None) == {"effort": "medium"}

    def test_old_sdk_rejecting_extra_args_drops_only_effort(self, monkeypatch):
        # An SDK predating extra_args must lose JUST the effort flag (graceful feature
        # loss), not fail to build options — and the TypeError-droppable loop must pick
        # extra_args as the victim, leaving model/permissions/mcp intact.
        monkeypatch.setattr(worker_module, "EFFORT", "high")
        real_options = worker_module.ClaudeAgentOptions

        def picky(**kwargs):
            if "extra_args" in kwargs:
                raise TypeError("__init__() got an unexpected keyword argument 'extra_args'")
            return real_options(**kwargs)

        monkeypatch.setattr(worker_module, "ClaudeAgentOptions", picky)
        w = make_worker()
        opts = w._make_options()
        assert not getattr(opts, "extra_args", None)
        assert "extra_args" in w._last_dropped
        assert opts.model == config.MODEL          # the rest of the options survived
        assert "AskUserQuestion" in (opts.disallowed_tools or [])

    def test_effort_launch_kwarg_beats_the_config_constant(self, monkeypatch):
        # The UI launches the worker with the REMEMBERED ⚡ choice; that must win over
        # config.EFFORT, or a user who picked High last time would silently get Low back.
        monkeypatch.setattr(worker_module, "EFFORT", "low")
        opts = ClaudeWorker(queue.Queue(), effort="high")._make_options()
        assert getattr(opts, "extra_args", None) == {"effort": "high"}
        # ...and "" from the UI means inherit, exactly like "" in config.
        opts = ClaudeWorker(queue.Queue(), effort="")._make_options()
        assert not getattr(opts, "extra_args", None)


# ---------------------------------------------------------------------------
# 5a. set_effort — a relaunch, because --effort is a launch flag
# ---------------------------------------------------------------------------

class TestSetEffort:
    """The SDK has set_model and set_permission_mode but no set_effort (checked against
    0.2.163). The CLI does have `/effort <level>` marked supportsNonInteractive, so the
    switch is that command over the live session (~0.1s, measured 2026-10-14), with a
    session-carrying reconnect as the fallback for "" (no slash form for "unset") and for
    a CLI whose reply isn't the confirmation. Either way the UI learns the result from the
    ('effort', …) event — the label may never claim a level the running CLI doesn't have."""

    def test_enqueue(self):
        w = make_worker()
        w.set_effort("high")
        assert w.req.get_nowait() == ("set_effort", "high")

    def test_before_first_connect_just_stores_and_confirms(self):
        # Nothing to change yet: the value waits for _open, which reads self._effort.
        w = make_worker()
        assert w._client is None
        asyncio.run(w._do_set_effort("medium"))
        assert w._effort == "medium"
        assert w._make_options().extra_args == {"effort": "medium"}
        assert ("effort", "medium") in _drain(w.ui)

    @staticmethod
    def _slash(w, result):
        """Stub the fast path with a fixed outcome and record the levels it was asked for."""
        asked = []

        async def fake(level):
            asked.append(level)
            return result
        w._slash_effort = fake
        return asked

    def test_launch_flag_rejected_applies_level_via_slash(self):
        # CLI 2.1.289: `--effort auto` warns and runs at the default, `/effort auto` works.
        w = make_worker()
        w._effort = "auto"
        w._stderr_tail.append("Warning: Unknown --effort value 'auto' — ignoring it")
        asked = self._slash(w, True)
        asyncio.run(w._fix_rejected_effort_flag())
        assert asked == ["auto"]
        assert w._effort == "auto"
        assert not any(k == "effort" for k, _ in _drain(w.ui))

    def test_launch_flag_and_slash_both_rejected_reports_default(self):
        w = make_worker()
        w._effort = "auto"
        w._stderr_tail.append("Warning: Unknown --effort value 'auto' — ignoring it")
        self._slash(w, False)
        asyncio.run(w._fix_rejected_effort_flag())
        assert w._effort == ""
        assert ("effort", "") in _drain(w.ui)

    def test_launch_flag_accepted_sends_no_slash(self):
        w = make_worker()
        w._effort = "high"
        w._stderr_tail.append("⚠ Sandbox disabled: …")
        asked = self._slash(w, True)
        asyncio.run(w._fix_rejected_effort_flag())
        assert asked == []

    def test_connected_uses_the_slash_command_and_does_not_relaunch(self):
        w = make_worker()
        w._client = object()                          # "connected"
        asked = self._slash(w, True)

        async def must_not(note=None):
            raise AssertionError("relaunched although /effort worked")
        w._reconnect = must_not
        asyncio.run(w._do_set_effort("xhigh"))
        assert asked == ["xhigh"]
        assert w._effort == "xhigh"
        assert w._make_options().extra_args == {"effort": "xhigh"}   # a later hiccup-reconnect keeps it
        events = _drain(w.ui)
        assert ("effort", "xhigh") in events
        assert ("status", "") in events                # clears "switching effort…"
        assert not any(k == "system" for k, _ in events)   # no "relaunching…" line

    def test_unconfirmed_slash_falls_back_to_a_relaunch(self):
        # An older CLI without /effort hands the text to the model, whose answer is not the
        # confirmation → False → the universal slow path, carrying the session.
        w = make_worker()
        w._client = object()
        self._slash(w, False)
        seen = {}

        async def fake_reconnect(note=None):
            seen["note"] = note
            # what the real _reconnect does that matters here: it rebuilds the client from
            # _make_options — which must already carry the NEW level at this point.
            seen["opts_at_relaunch"] = w._make_options()
            w._client = object()

        w._reconnect = fake_reconnect
        asyncio.run(w._do_set_effort("xhigh"))
        assert seen["opts_at_relaunch"].extra_args == {"effort": "xhigh"}
        assert "Extra high" in seen["note"] and "resum" in seen["note"].lower()
        assert ("effort", "xhigh") in _drain(w.ui)

    def test_inherit_never_tries_the_slash_and_relaunches(self):
        # "" has no /effort form (there is no "unset"); it must go straight to the relaunch.
        w = ClaudeWorker(queue.Queue(), effort="high")
        w._client = object()
        asked = self._slash(w, True)

        async def fake_reconnect(note=None):
            w._client = object()
        w._reconnect = fake_reconnect
        asyncio.run(w._do_set_effort(""))
        assert asked == []
        assert w._effort == ""
        assert not getattr(w._make_options(), "extra_args", None)
        assert ("effort", "") in _drain(w.ui)

    def test_failed_relaunch_reverts_and_resyncs_the_label(self):
        # A relaunch that leaves no client must not be remembered as the new level —
        # the UI would persist a choice that never took and show a label that lies.
        w = ClaudeWorker(queue.Queue(), effort="low")
        w._client = object()
        self._slash(w, False)

        async def dead_reconnect(note=None):
            w._client = None

        w._reconnect = dead_reconnect
        asyncio.run(w._do_set_effort("max"))
        assert w._effort == "low"
        events = _drain(w.ui)
        assert ("effort", "low") in events
        assert any(k == "error" and "effort" in str(p) for k, p in events)

    def test_none_means_inherit(self):
        # The UI's "Default (your CLI setting)" row sends ""; a None from anywhere must
        # collapse to the same thing rather than put "None" on the command line.
        w = make_worker()
        asyncio.run(w._do_set_effort(None))
        assert w._effort == ""
        assert not getattr(w._make_options(), "extra_args", None)

    def test_relaunch_confirms_the_level_that_runs_not_the_one_asked_for(self):
        # Picking Auto on a CLI that refuses it: the relaunch falls back to "" (see
        # TestEffortFlagRefused). Confirming "auto" afterwards would put the label back on
        # a level the session isn't running — and the UI would persist it.
        w = make_worker()
        w._client = object()
        self._slash(w, False)

        async def falling_back_reconnect(note=None):
            w._effort = ""                 # what _open_once does when the flag is refused
            w._client = object()

        w._reconnect = falling_back_reconnect
        asyncio.run(w._do_set_effort("auto"))
        efforts = [p for k, p in _drain(w.ui) if k == "effort"]
        assert efforts == [""]


class _StrictEffortClient:
    """ClaudeSDKClient over a CLI that validates --effort strictly, as 2.1.150 does: a
    launch with an effort it doesn't know writes commander's error and exits 1 before
    connect() completes. Records the effort each launch carried."""

    def __init__(self, options, launches, fail_always=False):
        self.options = options
        self._launches = launches
        self._fail_always = fail_always

    async def connect(self):
        effort = (getattr(self.options, "extra_args", None) or {}).get("effort")
        self._launches.append(effort)
        if effort == "auto":
            self.options.stderr("error: option '--effort <level>' argument 'auto' is "
                                "invalid. It must be one of: low, medium, high, xhigh, max\n")
            raise RuntimeError("Command failed with exit code 1")
        if self._fail_always:
            self.options.stderr("Error: something else entirely\n")
            raise RuntimeError("Command failed with exit code 1")


class TestEffortFlagRefused:
    """A CLI older than `--effort auto` used to leave the overlay dead: every launch died on
    the flag, the red "Could not start Claude" line came back on every message, and only
    picking a level by hand (which drops the flag) got it working."""

    @staticmethod
    def _install(monkeypatch, fail_always=False):
        launches = []
        monkeypatch.setattr(worker_module, "ClaudeSDKClient",
                            lambda options: _StrictEffortClient(options, launches, fail_always))
        monkeypatch.setattr(worker_module.authstate, "signature", lambda block=False: None)
        return launches

    def test_refused_flag_relaunches_at_the_cli_default(self, monkeypatch):
        launches = self._install(monkeypatch)
        w = ClaudeWorker(queue.Queue(), effort="auto")
        assert asyncio.run(w._open_once()) is True
        assert launches == ["auto", None]
        assert w._effort == ""
        events = _drain(w.ui)
        assert ("effort", "") in events
        assert ("ready", None) in events
        assert any(k == "system" and "too old" in str(p) and "auto" in str(p)
                   for k, p in events)
        assert not any(k == "error" for k, _ in events)

    def test_resume_survives_the_fallback(self, monkeypatch):
        # The retry must keep --resume: dropping to a fresh session would cost the user
        # the conversation over a flag.
        self._install(monkeypatch)
        w = ClaudeWorker(queue.Queue(), effort="auto")
        w._resume_session_id = "sid-1"
        asyncio.run(w._open())
        assert w._resume_ok is True
        assert w._session_id == "sid-1"
        assert not any(k == "system" and "resume" in str(p).lower() for k, p in _drain(w.ui))

    def test_other_start_failures_are_reported_and_not_retried(self, monkeypatch):
        launches = self._install(monkeypatch, fail_always=True)
        w = ClaudeWorker(queue.Queue(), effort="high")
        assert asyncio.run(w._open_once()) is False
        assert launches == ["high"]
        assert w._effort == "high"
        events = _drain(w.ui)
        assert any(k == "error" and "something else entirely" in str(p) for k, p in events)
        assert not any(k == "effort" for k, _ in events)

    def test_not_refused_without_an_effort(self):
        # With no effort there is no flag on the command line, so nothing to fall back
        # from — this is also what stops the retry from recursing.
        w = ClaudeWorker(queue.Queue(), effort="")
        w._stderr_tail.append("error: option '--effort <level>' argument 'auto' is invalid.")
        assert w._effort_flag_refused() is False


class TestSlashEffort:
    """_slash_effort keys on the CLI's own confirmation text, because that is the only
    signal the stream carries: a local command answers with an AssistantMessage + a
    success ResultMessage whose text starts "Set effort level to <level>"."""

    class _Client:
        def __init__(self, *msgs, hang=False):
            self.sent, self.msgs, self.hang = [], msgs, hang

        async def query(self, text):
            self.sent.append(text)

        async def receive_response(self):
            if self.hang:
                await asyncio.sleep(3600)
            for m in self.msgs:
                yield m

    @staticmethod
    def _reply(text, is_error=False):
        from claude_agent_sdk import AssistantMessage, TextBlock, ResultMessage
        return (AssistantMessage(content=[TextBlock(text=text)], model="m"),
                ResultMessage(subtype="success", duration_ms=1, duration_api_ms=0,
                              is_error=is_error, num_turns=1, session_id="s", result=text))

    def _run(self, client, level):
        w = make_worker()
        w._client = client
        return asyncio.run(w._slash_effort(level))

    def test_confirmation_is_true_and_sends_the_command(self):
        c = self._Client(*self._reply("Set effort level to high (this session only): Deeper reasoning"))
        assert self._run(c, "high") is True
        assert c.sent == ["/effort high"]

    def test_autos_own_phrasing_is_a_confirmation(self):
        # The CLI words auto differently ("Effort level set to auto …", not "Set effort
        # level to …"). Missing that would send every Auto click down the 12s relaunch.
        c = self._Client(*self._reply("Effort level set to auto (this session only)"))
        assert self._run(c, "auto") is True
        assert c.sent == ["/effort auto"]

    def test_confirmation_for_another_level_is_false(self):
        # Belt and braces: the CLI confirming a level we didn't ask for is not a success.
        c = self._Client(*self._reply("Set effort level to low (this session only): Quick"))
        assert self._run(c, "high") is False

    def test_a_model_answer_is_false(self):
        # Older CLI: no such command, so the model got "/effort high" as a prompt.
        c = self._Client(*self._reply("I can't change my effort level, but I can help with…"))
        assert self._run(c, "high") is False

    def test_an_error_result_is_false(self):
        c = self._Client(*self._reply("Set effort level to high", is_error=True))
        assert self._run(c, "high") is False

    def test_no_reply_is_false_not_a_hang(self, monkeypatch):
        monkeypatch.setattr(worker_module, "EFFORT_SLASH_TIMEOUT", 0.05)
        assert self._run(self._Client(hang=True), "high") is False

    def test_a_raising_client_is_false(self):
        class Boom:
            async def query(self, text):
                raise RuntimeError("transport gone")
        assert self._run(Boom(), "high") is False


# ---------------------------------------------------------------------------
# 5b. _allow_tool (permission callback / interactive-tool guard)
# ---------------------------------------------------------------------------

class TestAllowTool:

    def test_denies_ask_user_question(self):
        # The run-time guard must refuse AskUserQuestion so a leaked call can't hang the
        # turn. On an SDK new enough to expose PermissionResultDeny it returns a Deny; on an
        # older SDK (no Deny type) it degrades to Allow — disallowed_tools is then the sole,
        # still-sufficient, line of defence.
        w = make_worker()
        result = asyncio.run(w._allow_tool("AskUserQuestion", {}, None))
        from worker import PermissionResultAllow
        if worker_module.PermissionResultDeny is not None:
            assert isinstance(result, worker_module.PermissionResultDeny)
        else:
            assert isinstance(result, PermissionResultAllow)

    def test_allows_ordinary_tool(self):
        # Every non-blacklisted tool is still auto-approved (bypass-disabled hosts rely on
        # this). Mode pinned explicitly: the callback's answer now depends on the ACTIVE
        # permission mode, and the test must not float with the machine's config.
        w = make_worker()
        w._permission_mode = "bypassPermissions"
        result = asyncio.run(w._allow_tool("Bash", {"command": "ls"}, None))
        from worker import PermissionResultAllow
        assert isinstance(result, PermissionResultAllow)

    def test_plan_mode_denies_exit_plan_mode(self):
        # THE read-only guarantee: in plan mode, ExitPlanMode (the tool that ASKS for
        # write access) must be denied — the blanket auto-approve would otherwise grant
        # it and silently lift read-only. Deny degrades to Allow only on an SDK too old
        # to have PermissionResultDeny (where set_permission_mode doesn't exist either).
        w = make_worker()
        w._permission_mode = "plan"
        if worker_module.PermissionResultDeny is None:
            pytest.skip("SDK has no PermissionResultDeny; runtime mode switching is off too")
        result = asyncio.run(w._allow_tool("ExitPlanMode", {}, None))
        assert isinstance(result, worker_module.PermissionResultDeny)

    def test_plan_mode_denies_any_escalation(self):
        # Plan mode runs read-only tools without consulting the callback, so ANYTHING
        # that reaches it is a request for more power — all of it must be denied.
        w = make_worker()
        w._permission_mode = "plan"
        if worker_module.PermissionResultDeny is None:
            pytest.skip("SDK has no PermissionResultDeny")
        for tool in ("Bash", "Write", "Edit", "NotebookEdit"):
            result = asyncio.run(w._allow_tool(tool, {}, None))
            assert isinstance(result, worker_module.PermissionResultDeny), tool

    def test_plan_mode_ask_user_question_keeps_specific_message(self):
        # The AskUserQuestion deny (checked first) has its own message steering the model
        # to ask inline; the read-only deny must not swallow it.
        w = make_worker()
        w._permission_mode = "plan"
        if worker_module.PermissionResultDeny is None:
            pytest.skip("SDK has no PermissionResultDeny")
        result = asyncio.run(w._allow_tool("AskUserQuestion", {}, None))
        assert "question" in (result.message or "").lower()


# ---------------------------------------------------------------------------
# 5b-2. A command that asks to leave the sandbox goes to the user, on a card
# ---------------------------------------------------------------------------

_UNSANDBOXED = {"command": "open ~/Desktop", "description": "Open the Desktop folder",
                "dangerouslyDisableSandbox": True}


def _ask_and_answer(w, answer, input_data=_UNSANDBOXED):
    """Run _allow_tool for a call that wants out of the sandbox and answer its card the way
    the UI would (respond_approval, which hops onto the worker's loop). Returns the
    permission result and the card the UI was sent."""
    async def go():
        w._loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(w._allow_tool("Bash", dict(input_data), None))
        await asyncio.sleep(0)                       # let it post the card and start waiting
        kind, card = w.ui.get_nowait()
        assert kind == "approval"
        if answer is not None:
            w.respond_approval(card["rid"], answer)
        return await task, card
    return asyncio.run(go())


@pytest.mark.skipif(worker_module.PermissionResultDeny is None,
                    reason="SDK has no PermissionResultDeny; the card needs a way to say no")
class TestUnsandboxedApproval:

    def test_the_card_shows_the_command_and_allow_runs_it(self):
        w = make_worker()
        w._permission_mode = "default"
        result, card = _ask_and_answer(w, "accept")
        assert isinstance(result, worker_module.PermissionResultAllow)
        assert card["kind"] == "unsandboxed"
        assert card["command"] == "open ~/Desktop"
        assert card["reason"] == "Open the Desktop folder"
        assert w._approvals == {}

    def test_deny_stops_the_command_and_tells_the_model_not_to_retry(self):
        w = make_worker()
        w._permission_mode = "default"
        result, _ = _ask_and_answer(w, "decline")
        assert isinstance(result, worker_module.PermissionResultDeny)
        assert "retry" in result.message

    def test_only_allow_runs_it(self):
        # The card offers Allow and Deny. Anything else — including Codex's "session",
        # should a card ever send it — is not an allow, and grants nothing for later calls.
        w = make_worker()
        w._permission_mode = "default"
        result, _ = _ask_and_answer(w, "session")
        assert isinstance(result, worker_module.PermissionResultDeny)
        again, card = _ask_and_answer(w, "accept")       # the next command asks again
        assert card["kind"] == "unsandboxed"
        assert isinstance(again, worker_module.PermissionResultAllow)

    def test_every_command_gets_its_own_card(self):
        w = make_worker()
        w._permission_mode = "default"
        _, first = _ask_and_answer(w, "accept")
        _, second = _ask_and_answer(w, "accept")
        assert first["rid"] != second["rid"]

    def test_a_sandboxed_command_is_not_asked_about(self):
        w = make_worker()
        w._permission_mode = "default"
        for data in ({"command": "ls"}, {"command": "ls", "dangerouslyDisableSandbox": False}):
            result = asyncio.run(w._allow_tool("Bash", data, None))
            assert isinstance(result, worker_module.PermissionResultAllow)
        assert w.ui.empty()

    def test_read_only_refuses_without_a_card(self):
        # Plan mode denies every escalation; stepping out of the sandbox is one, and the
        # user must not be handed a card that could lift read-only.
        w = make_worker()
        w._permission_mode = "plan"
        result = asyncio.run(w._allow_tool("Bash", dict(_UNSANDBOXED), None))
        assert isinstance(result, worker_module.PermissionResultDeny)
        assert w.ui.empty()

    def test_an_unanswered_card_declines_itself(self, monkeypatch):
        monkeypatch.setattr(worker_module, "APPROVAL_TIMEOUT", 0.01)
        w = make_worker()
        w._permission_mode = "default"
        result, card = _ask_and_answer(w, None)
        assert isinstance(result, worker_module.PermissionResultDeny)
        kind, payload = w.ui.get_nowait()
        assert kind == "approval_resolved" and payload["rid"] == card["rid"]
        assert w._approvals == {}

    def test_the_card_gives_up_before_the_idle_budget_does(self):
        # Nothing streams while a card is up. If the card outlived TOOL_IDLE_TIMEOUT the
        # turn loop would call the transport dead and reconnect under the user's cursor.
        assert 0 < config.APPROVAL_TIMEOUT < config.TOOL_IDLE_TIMEOUT

    def test_a_turn_that_ends_declines_its_pending_cards(self):
        w = make_worker()
        w._permission_mode = "default"

        async def go():
            w._loop = asyncio.get_running_loop()
            task = asyncio.ensure_future(w._allow_tool("Bash", dict(_UNSANDBOXED), None))
            await asyncio.sleep(0)
            w._drop_approvals()                      # what _run_turn's finally does
            return await task
        assert isinstance(asyncio.run(go()), worker_module.PermissionResultDeny)
        assert w._approvals == {}

    def test_a_late_answer_is_ignored(self):
        w = make_worker()
        w.respond_approval("claude-9", "accept")     # no loop yet: nothing to answer

        async def go():
            w._loop = asyncio.get_running_loop()
            w.respond_approval("claude-9", "accept")  # a card that is already gone
            await asyncio.sleep(0)
        asyncio.run(go())
        assert w._approvals == {}


# ---------------------------------------------------------------------------
# 5c. Runtime permission-mode switching
# ---------------------------------------------------------------------------

class TestPermissionModeSwitch:

    def test_enqueue_set_permission_mode(self):
        w = make_worker()
        w.set_permission_mode("plan")
        kind, payload = w.req.get_nowait()
        assert (kind, payload) == ("set_permission_mode", "plan")

    def test_initial_mode_follows_config(self):
        w = make_worker()
        assert w._permission_mode == config.PERMISSION_MODE

    def test_make_options_uses_runtime_mode_not_config(self):
        # A reconnect after a runtime switch must come back in the SWITCHED mode: the
        # options builder has to read the live attribute, not the startup constant.
        w = make_worker()
        w._permission_mode = "plan"
        opts = w._make_options()
        assert opts.permission_mode == "plan"


# ---------------------------------------------------------------------------
# 6. _msg_has_tool
# ---------------------------------------------------------------------------

class TestMsgHasTool:

    def test_plain_object_returns_false(self):
        assert ClaudeWorker._msg_has_tool(object()) is False

    def test_none_returns_false(self):
        assert ClaudeWorker._msg_has_tool(None) is False

    def test_string_returns_false(self):
        assert ClaudeWorker._msg_has_tool("hello") is False

    def test_stream_event_tool_use_returns_true(self):
        """A StreamEvent with content_block_start / tool_use should return True."""
        from claude_agent_sdk import StreamEvent
        ev = StreamEvent(
            uuid="test-uuid",
            session_id="test-session",
            event={
                "type": "content_block_start",
                "content_block": {"type": "tool_use"},
            },
        )
        assert ClaudeWorker._msg_has_tool(ev) is True

    def test_stream_event_text_block_returns_false(self):
        """A StreamEvent with content_block_start / text should return False."""
        from claude_agent_sdk import StreamEvent
        ev = StreamEvent(
            uuid="test-uuid",
            session_id="test-session",
            event={
                "type": "content_block_start",
                "content_block": {"type": "text"},
            },
        )
        assert ClaudeWorker._msg_has_tool(ev) is False

    def test_assistant_message_with_tool_use_block_returns_true(self):
        """An AssistantMessage whose content list contains a ToolUseBlock → True."""
        from claude_agent_sdk import AssistantMessage, ToolUseBlock
        tub = ToolUseBlock(id="tid", name="bash", input={"command": "ls"})
        msg = AssistantMessage(content=[tub], model="claude-opus-4-8")
        assert ClaudeWorker._msg_has_tool(msg) is True

    def test_assistant_message_with_text_block_returns_false(self):
        """An AssistantMessage whose content has only a TextBlock → False (no ToolUseBlock)."""
        from claude_agent_sdk import AssistantMessage, TextBlock
        tb = TextBlock(text="hello")
        msg = AssistantMessage(content=[tb], model="claude-opus-4-8")
        assert ClaudeWorker._msg_has_tool(msg) is False


# ---------------------------------------------------------------------------
# 7. _model_family / _display_model  (statusline model label)
# ---------------------------------------------------------------------------

class TestModelFamily:

    def test_extracts_family_from_concrete_ids(self):
        assert ClaudeWorker._model_family("claude-opus-4-8[1m]") == "opus"
        assert ClaudeWorker._model_family("claude-opus-4-7") == "opus"
        assert ClaudeWorker._model_family("claude-sonnet-4-6") == "sonnet"
        assert ClaudeWorker._model_family("claude-haiku-4-5-20251001") == "haiku"

    def test_extracts_family_from_aliases(self):
        assert ClaudeWorker._model_family("opus[1m]") == "opus"
        assert ClaudeWorker._model_family("sonnet") == "sonnet"

    def test_fable_is_a_known_family(self):
        # Without this, _display_model treats "claude-fable-5" (served, suffix-less) and
        # "claude-fable-5[1m]" (resolved) as DIFFERENT families and defers to the served
        # id — silently dropping the [1m] badge from the statusline on a 1M session.
        assert ClaudeWorker._model_family("claude-fable-5[1m]") == "fable"
        assert ClaudeWorker._model_family("fable") == "fable"

    def test_none_and_unknown(self):
        assert ClaudeWorker._model_family(None) == ""
        assert ClaudeWorker._model_family("gpt-9") == "gpt-9"


class TestDisplayModel:

    def test_prefers_resolved_when_served_lags_same_family(self):
        # The core fix: get_context_usage reports a version-lagging 4-7[1m] on a session we
        # asked to run as 4-8[1m]; both are the Opus family, so keep our resolved id.
        w = make_worker()
        w._resolved_model = "claude-opus-4-8[1m]"
        assert w._display_model(served="claude-opus-4-7[1m]") == "claude-opus-4-8[1m]"

    def test_reattaches_1m_badge_over_assistant_model(self):
        # AssistantMessage.model is authoritative for the version but drops the [1m] suffix;
        # reconciling keeps the badge.
        w = make_worker()
        w._resolved_model = "claude-opus-4-8[1m]"
        assert w._display_model(served="claude-opus-4-8") == "claude-opus-4-8[1m]"

    def test_defers_to_served_on_cross_family_override(self):
        # A genuine override (e.g. managed settings forcing Sonnet) must still surface.
        w = make_worker()
        w._resolved_model = "claude-opus-4-8[1m]"
        assert w._display_model(served="claude-sonnet-4-6") == "claude-sonnet-4-6"

    def test_no_served_returns_resolved(self):
        w = make_worker()
        w._resolved_model = "claude-opus-4-8"
        assert w._display_model() == "claude-opus-4-8"

    def test_fable_1m_keeps_its_badge(self):
        # Same reconciliation as Opus: AssistantMessage.model reports the suffix-less id
        # for a Fable 1M session; the statusline must keep saying [1m].
        w = make_worker()
        w._resolved_model = "claude-fable-5[1m]"
        assert w._display_model(served="claude-fable-5") == "claude-fable-5[1m]"


# ---------------------------------------------------------------------------
# 8. _do_set_model stores the switched-to model; _emit_usage shows it
# ---------------------------------------------------------------------------

class TestDoSetModelUpdatesResolved:

    def test_stores_resolved_model(self, monkeypatch):
        # Switching model must update _resolved_model so the statusline (and _make_options on
        # any later reconnect) reflect the model we switched TO — not the startup default.
        w = make_worker()
        monkeypatch.setattr(worker_module, "resolve_model", lambda m: "claude-opus-4-8[1m]")

        class FakeClient:
            async def set_model(self, m):
                self.m = m
        fc = FakeClient()

        async def drive():
            w._loop = asyncio.get_running_loop()
            async def _noop():
                return None
            w._emit_usage = _noop           # avoid needing a real client
            await w._do_set_model(fc, "opus[1m]")

        asyncio.run(drive())
        assert w._resolved_model == "claude-opus-4-8[1m]"
        assert fc.m == "claude-opus-4-8[1m]"


class TestEmitUsageModel:

    def test_emits_display_model_not_lagging_field(self):
        # _emit_usage must publish the model we run (4-8[1m]), NOT get_context_usage's
        # lagging 4-7[1m]; context % still comes from get_context_usage.
        ui_q = queue.Queue()
        w = ClaudeWorker(ui_q)
        w._resolved_model = "claude-opus-4-8[1m]"

        class FakeClient:
            async def get_context_usage(self):
                return {"model": "claude-opus-4-7[1m]", "percentage": 12}
        fc = FakeClient()

        async def drive():
            w._client = fc
            await w._emit_usage()

        asyncio.run(drive())
        items = []
        while not ui_q.empty():
            items.append(ui_q.get_nowait())
        models = [v for (k, v) in items if k == "model"]
        ctxs = [v for (k, v) in items if k == "ctx"]
        assert models == ["claude-opus-4-8[1m]"]
        assert ctxs == [12]


# ---------------------------------------------------------------------------
# 5d. bypassPermissions runtime-elevation fallback
# ---------------------------------------------------------------------------

class _FakeModeClient:
    def __init__(self, fail=False):
        self.calls, self.fail = [], fail

    async def set_permission_mode(self, mode):
        if self.fail:
            raise RuntimeError("nope")
        self.calls.append(mode)


def _drain(q):
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


class _BypassRejectingClient:
    """set_permission_mode raises ONLY for bypassPermissions — mirrors a managed CLI with
    disableBypassPermissionsMode, which silently launches in a non-bypass mode and then
    REFUSES a runtime switch to bypass. Any other mode succeeds."""
    def __init__(self):
        self.calls = []

    async def set_permission_mode(self, mode):
        self.calls.append(mode)
        if mode == "bypassPermissions":
            raise RuntimeError("Cannot set permission mode to bypassPermissions because "
                               "it is disabled by settings or configuration")


class TestBypassElevationFallback:

    def test_substitutes_accept_edits_when_not_launch_capable(self):
        # A session NOT launched with --dangerously-skip-permissions can never be
        # elevated to bypassPermissions (the CLI refuses) — the worker must switch to
        # acceptEdits instead and confirm THAT mode to the UI, not the requested one.
        w = make_worker()
        w._bypass_capable = False
        c = _FakeModeClient()
        asyncio.run(w._do_set_permission_mode(c, "bypassPermissions"))
        assert c.calls == ["acceptEdits"]
        assert w._permission_mode == "acceptEdits"
        assert ("permission_mode", "acceptEdits") in _drain(w.ui)

    def test_passes_bypass_through_when_launch_capable(self):
        w = make_worker()
        w._bypass_capable = True
        c = _FakeModeClient()
        asyncio.run(w._do_set_permission_mode(c, "bypassPermissions"))
        assert c.calls == ["bypassPermissions"]
        assert w._permission_mode == "bypassPermissions"

    def test_plan_never_substituted(self):
        # The fallback must only affect ELEVATION to bypass — locking to plan is
        # always allowed and must go through untouched.
        w = make_worker()
        w._bypass_capable = False
        c = _FakeModeClient()
        asyncio.run(w._do_set_permission_mode(c, "plan"))
        assert c.calls == ["plan"]

    def test_failure_keeps_mode_and_resyncs_ui(self):
        # On a CLI refusal the active mode must NOT change, and the UI must get the
        # UNCHANGED mode back so the toggle repaints truthfully (plus an error line).
        w = make_worker()
        w._bypass_capable = True
        before = w._permission_mode
        asyncio.run(w._do_set_permission_mode(_FakeModeClient(fail=True), "plan"))
        assert w._permission_mode == before
        events = _drain(w.ui)
        assert ("permission_mode", before) in events
        assert any(k == "error" for k, _ in events)

    def test_falls_back_to_accept_edits_when_bypass_rejected_at_runtime(self):
        # _bypass_capable can be a FALSE POSITIVE: launched in bypassPermissions but the CLI
        # silently degraded (managed settings disable it), so a runtime switch to bypass is
        # REJECTED. The worker must catch that, retry acceptEdits, confirm THAT to the UI,
        # and NOT surface an error. Repro of the "Cannot set permission mode to
        # bypassPermissions because it is disabled by settings or configuration" bug seen
        # after toggling Read-only on then off.
        w = make_worker()
        w._bypass_capable = True          # false positive from the launch mode
        c = _BypassRejectingClient()
        asyncio.run(w._do_set_permission_mode(c, "bypassPermissions"))
        assert c.calls == ["bypassPermissions", "acceptEdits"]
        assert w._permission_mode == "acceptEdits"
        assert w._bypass_capable is False           # remembered → skip bypass next time
        events = _drain(w.ui)
        assert ("permission_mode", "acceptEdits") in events
        assert not any(k == "error" for k, _ in events)   # fell back silently, no error line


# ---------------------------------------------------------------------------
# 5e. Launch permission mode parameter
# ---------------------------------------------------------------------------

class TestLaunchPermissionMode:

    def test_launch_mode_param_overrides_config(self):
        w = ClaudeWorker(queue.Queue(), permission_mode="plan")
        assert w._permission_mode == "plan"
        assert w._bypass_capable is False     # plan launch → can never elevate to bypass

    def test_launch_mode_bypass_is_capable(self):
        w = ClaudeWorker(queue.Queue(), permission_mode="bypassPermissions")
        assert w._permission_mode == "bypassPermissions"
        assert w._bypass_capable is True

    def test_launch_mode_default_follows_config(self):
        w = make_worker()
        assert w._permission_mode == config.PERMISSION_MODE


# ---------------------------------------------------------------------------
# Session tracking + resume (the "conversations survive restarts" feature)
# ---------------------------------------------------------------------------

class TestSessionTracking:
    """Session-id capture from stream messages, and how resume flows through the
    worker. Still no .start()/.run()/connect — the async bits are exercised with
    stubbed _open/_close on a throwaway event loop."""

    def test_resume_enqueues(self):
        w = make_worker()
        w.resume("sess-1")
        assert w.req.get_nowait() == ("resume", "sess-1")

    def test_resume_coerces_id_to_str(self):
        w = make_worker()
        w.resume(12345)
        assert w.req.get_nowait() == ("resume", "12345")

    def test_set_session_records_and_emits(self):
        w = make_worker()
        w._set_session("s-abc")
        assert w._session_id == "s-abc"
        assert w.ui.get_nowait() == ("session", "s-abc")

    def test_set_session_same_id_emits_once(self):
        w = make_worker()
        w._set_session("s-abc")
        w.ui.get_nowait()
        w._set_session("s-abc")          # unchanged → no duplicate UI event
        assert w.ui.empty()

    def test_set_session_ignores_empty(self):
        w = make_worker()
        w._set_session(None)
        w._set_session("")
        assert w._session_id is None
        assert w.ui.empty()

    def test_result_message_captures_session_id(self):
        from claude_agent_sdk import ResultMessage
        w = make_worker()
        msg = ResultMessage(subtype="success", duration_ms=1, duration_api_ms=1,
                            is_error=False, num_turns=1, session_id="s-result")
        w._dispatch(msg, {})
        assert w._session_id == "s-result"

    def test_system_init_captures_session_id(self):
        from claude_agent_sdk import SystemMessage
        w = make_worker()
        w._dispatch(SystemMessage(subtype="init", data={"session_id": "s-init"}), {})
        assert w._session_id == "s-init"

    def test_system_non_init_is_ignored(self):
        from claude_agent_sdk import SystemMessage
        w = make_worker()
        w._dispatch(SystemMessage(subtype="status", data={"session_id": "s-x"}), {})
        assert w._session_id is None

    def test_make_options_passes_resume(self):
        w = make_worker()
        w._resume_session_id = "s-9"
        opts = w._make_options()
        assert getattr(opts, "resume", None) == "s-9"

    def test_make_options_no_resume_by_default(self):
        w = make_worker()
        opts = w._make_options()
        assert getattr(opts, "resume", None) is None


class TestReconnectResume:
    """_reconnect must carry the known session id into the next _open (context
    preserved across a dead transport), and say which of the two things it's doing."""

    def _run_reconnect(self, w):
        async def _noop():
            return None
        w._close = lambda: _noop()
        w._open = lambda: _noop()        # capture happens BEFORE _open would consume it
        asyncio.run(w._reconnect())

    def test_reconnect_with_session_resumes(self):
        w = make_worker()
        w._session_id = "s-live"
        self._run_reconnect(w)
        assert w._resume_session_id == "s-live"
        kind, text = w.ui.get_nowait()
        assert kind == "system" and "resum" in text.lower()

    def test_reconnect_without_session_is_fresh(self):
        w = make_worker()
        self._run_reconnect(w)
        assert w._resume_session_id is None
        kind, text = w.ui.get_nowait()
        assert kind == "system" and "fresh" in text.lower()


class TestDoResume:
    """_do_resume outcome signalling: 'resumed' only when the client is up AND the
    resume was genuinely honoured (_resume_ok); anything else tells the UI it failed.
    Reporting off _resume_ok, not `_session_id == sid`, is the fix for #5's blocking
    finding — _open force-sets _session_id to the pending id, so that equality was
    always true and validated nothing."""

    @staticmethod
    def _stub(w, client, resume_ok):
        async def _close():
            return None

        async def _open():
            # mimic the real _open contract: a genuine resume adopts the pending id and
            # sets _resume_ok; a fresh fallback leaves _resume_ok False. Either way the
            # pending id is consumed.
            w._client = client
            if resume_ok:
                w._session_id = w._resume_session_id
                w._resume_ok = True
            w._resume_session_id = None
        w._close = _close
        w._open = _open

    def test_success_emits_resumed(self):
        w = make_worker()
        self._stub(w, client=object(), resume_ok=True)
        asyncio.run(w._do_resume("s-1"))
        kinds = []
        while not w.ui.empty():
            kinds.append(w.ui.get_nowait()[0])
        assert "resumed" in kinds and "resume_failed" not in kinds

    def test_fallback_emits_resume_failed(self):
        w = make_worker()
        self._stub(w, client=object(), resume_ok=False)   # connected, but fresh session
        asyncio.run(w._do_resume("s-1"))
        kinds = []
        while not w.ui.empty():
            kinds.append(w.ui.get_nowait()[0])
        assert "resume_failed" in kinds and "resumed" not in kinds

    def test_no_client_emits_resume_failed(self):
        w = make_worker()
        self._stub(w, client=None, resume_ok=False)
        asyncio.run(w._do_resume("s-1"))
        kinds = []
        while not w.ui.empty():
            kinds.append(w.ui.get_nowait()[0])
        assert "resume_failed" in kinds

    def test_sets_resume_expected_for_streamed_verification(self):
        # _do_resume must arm the streamed-init backstop (_resume_expected) so a CLI that
        # accepts --resume but silently starts fresh is caught on the first message.
        w = make_worker()
        seen = {}

        async def _close():
            return None

        async def _open():
            seen["expected_at_open"] = w._resume_expected
            w._client = object()
            w._resume_ok = True
            w._resume_session_id = None
        w._close, w._open = _close, _open
        asyncio.run(w._do_resume("s-1"))
        assert seen["expected_at_open"] == "s-1"


class TestOpenResumeContract:
    """The real _open resume path (not stubbed): force-set is backed by _resume_ok, and
    an SDK too old for --resume is reported as a resume failure, never silent success."""

    def _stub_open_once(self, w, results):
        # results: list of booleans returned by successive _open_once calls.
        calls = {"n": 0}

        async def _open_once(quiet=False):
            i = calls["n"]
            calls["n"] += 1
            w._client = object() if results[i] else None
            return results[i]
        w._open_once = _open_once
        return calls

    def test_genuine_resume_sets_resume_ok(self):
        w = make_worker()
        self._stub_open_once(w, [True])          # resume connect succeeds
        w._resume_session_id = "s-1"
        w._last_dropped = []                     # SDK supports --resume
        asyncio.run(w._open())
        assert w._resume_ok is True
        assert w._session_id == "s-1"

    def test_old_sdk_dropping_resume_is_not_reported_resumed(self):
        w = make_worker()
        self._stub_open_once(w, [True])          # connect "succeeds" — but fresh
        w._resume_session_id = "s-1"
        w._last_dropped = ["resume"]             # _make_options had to strip --resume
        asyncio.run(w._open())
        assert w._resume_ok is False             # so _do_resume reports resume_failed
        assert w._resume_expected is None
        msgs = [t for k, t in _drain(w.ui) if k == "system"]
        assert any("too old" in m for m in msgs)

    def test_vanished_session_falls_back_to_fresh(self):
        w = make_worker()
        self._stub_open_once(w, [False, True])   # resume connect fails, fresh retry works
        w._resume_session_id = "s-gone"
        w._last_dropped = []
        asyncio.run(w._open())
        assert w._resume_ok is False
        assert w._resume_expected is None
        msgs = [t for k, t in _drain(w.ui) if k == "system"]
        assert any("starting fresh" in m for m in msgs)

    def test_old_sdk_fresh_connect_clears_stale_session_id(self):
        # A reconnect arms resume with the live id; if the SDK is too old for --resume the
        # connect is FRESH, so the stale id must be dropped — else a later _reconnect would
        # --resume a session this client never had.
        w = make_worker()
        self._stub_open_once(w, [True])
        w._session_id = "s-live"
        w._resume_session_id = "s-live"
        w._last_dropped = ["resume"]
        asyncio.run(w._open())
        assert w._session_id is None

    def test_vanished_session_fallback_clears_stale_session_id(self):
        # Same invariant on the vanished-session fresh fallback: the brand-new client carries
        # no known id until it next streams one (was left as the stale pending id before).
        w = make_worker()
        self._stub_open_once(w, [False, True])
        w._session_id = "s-live"
        w._resume_session_id = "s-live"
        w._last_dropped = []
        asyncio.run(w._open())
        assert w._session_id is None


class TestResumeStreamedVerification:
    """_set_session backstops the 'accepted --resume but silently started fresh' case:
    when the streamed id differs from the one we asked to resume, flag resume_lost."""

    def test_mismatched_streamed_id_flags_resume_lost(self):
        w = make_worker()
        w._session_id = "s-old"          # _open force-set this to the pending id
        w._resume_expected = "s-old"
        w._set_session("s-fresh")        # CLI answered with a DIFFERENT id
        kinds = dict(_drain(w.ui))
        assert "resume_lost" in kinds
        assert w._session_id == "s-fresh"   # the fresh session becomes the live one
        assert w._resume_expected is None   # expectation consumed

    def test_matching_streamed_id_is_quiet(self):
        w = make_worker()
        w._session_id = "s-keep"
        w._resume_expected = "s-keep"
        w._set_session("s-keep")         # genuine resume: same id comes back
        assert w.ui.empty()              # no resume_lost, no duplicate session event
        assert w._resume_expected is None

    def test_no_expectation_behaves_normally(self):
        w = make_worker()
        w._set_session("s-1")            # ordinary turn, no resume in flight
        events = _drain(w.ui)
        assert ("resume_lost", None) not in events
        assert ("session", "s-1") in events


# ---------------------------------------------------------------------------
# 14. Auth recycle (a login the subprocess can no longer use)
# ---------------------------------------------------------------------------

class TestAuthErrorTracking:
    """An errored result that is an AUTH failure arms one recycle attempt; a clean turn
    disarms it again. Non-auth errors must not arm it (they'd trigger pointless
    reconnects on every overload)."""

    def _result(self, is_error, detail, subtype="success"):
        from claude_agent_sdk import ResultMessage
        return ResultMessage(subtype=subtype, duration_ms=1, duration_api_ms=1,
                             is_error=is_error, num_turns=1, session_id="s-1",
                             result=detail)

    def test_auth_error_arms_the_recycle(self):
        w = make_worker()
        w._dispatch(self._result(
            True, "Failed to authenticate: OAuth session expired and could not be refreshed"), {})
        assert w._auth_error_seen is True

    def test_other_error_does_not_arm_it(self):
        w = make_worker()
        w._dispatch(self._result(True, "The model was overloaded (HTTP 529).",
                                 subtype="overloaded_error"), {})
        assert w._auth_error_seen is False

    def test_clean_turn_disarms_it(self):
        w = make_worker()
        w._auth_error_seen = True
        w._auth_recycled = True
        w._dispatch(self._result(False, "all good"), {})
        assert w._auth_error_seen is False
        assert w._auth_recycled is False

    def test_reply_text_mentioning_oauth_is_not_an_auth_error(self):
        """A successful answer that happens to discuss OAuth must not arm anything."""
        w = make_worker()
        w._dispatch(self._result(
            False, "Your OAuth session expired handling is in auth.py"), {})
        assert w._auth_error_seen is False


class TestAuthRecycle:
    """_auth_recycle rebuilds the CLI subprocess when its cached login can't be trusted:
    the credential file changed under us, or the last turn was rejected on auth. It must
    also NOT reconnect on every turn, and must never loop."""

    def _prep(self, w, sig, connected=True):
        """Stub the reconnect + the credential fingerprint; record whether it reconnected."""
        calls = []

        async def _fake_reconnect(note=None):
            calls.append(note)
        w._reconnect = _fake_reconnect
        w._client = object() if connected else None
        worker_module.authstate.signature = lambda block=False: sig
        return calls

    def setup_method(self):
        self._real_sig = worker_module.authstate.signature

    def teardown_method(self):
        worker_module.authstate.signature = self._real_sig

    def test_unchanged_credentials_do_not_reconnect(self):
        w = make_worker()
        w._creds_sig = (111, 22)
        calls = self._prep(w, (111, 22))
        asyncio.run(w._auth_recycle())
        assert calls == []

    def test_changed_credentials_reconnect(self):
        w = make_worker()
        w._creds_sig = (111, 22)
        calls = self._prep(w, (999, 33))
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1
        assert "refreshed elsewhere" in calls[0]
        assert w._creds_sig == (999, 33)      # re-pinned, so it fires once, not every turn

    def test_unreadable_credentials_do_not_reconnect(self):
        """signature() returns None when the file can't be stat'ed — absence of evidence
        must not be read as "the tokens changed"."""
        w = make_worker()
        w._creds_sig = (111, 22)
        calls = self._prep(w, None)
        asyncio.run(w._auth_recycle())
        assert calls == []
        assert w._creds_sig == (111, 22)

    def test_first_turn_after_connect_does_not_reconnect(self):
        """_creds_sig is None only if the fingerprint was never taken; nothing to compare."""
        w = make_worker()
        w._creds_sig = None
        calls = self._prep(w, (111, 22))
        asyncio.run(w._auth_recycle())
        assert calls == []

    def test_auth_error_triggers_one_retry(self):
        w = make_worker()
        w._creds_sig = (111, 22)
        w._auth_error_seen = True
        calls = self._prep(w, (111, 22))
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1
        assert "stale login" in calls[0]
        assert w._auth_recycled is True

    def test_auth_error_does_not_loop(self):
        w = make_worker()
        w._creds_sig = (111, 22)
        w._auth_error_seen = True
        calls = self._prep(w, (111, 22))
        asyncio.run(w._auth_recycle())
        asyncio.run(w._auth_recycle())
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1                # one attempt per failure, then it stops

    def test_no_client_is_a_noop(self):
        w = make_worker()
        w._creds_sig = (111, 22)
        w._auth_error_seen = True
        calls = self._prep(w, (999, 33), connected=False)
        asyncio.run(w._auth_recycle())
        assert calls == []                    # _run_turn opens a fresh client itself
        assert w._creds_sig == (999, 33)      # still re-pinned so the next turn is quiet

    def test_missing_baseline_is_adopted_without_reconnecting(self):
        """The credentials couldn't be read at connect (macOS: keychain not answering yet).
        The first fingerprint that does arrive has nothing to be compared with, so it only
        becomes the baseline — and the change after it is then caught like any other.
        Leaving the baseline at None would switch rotation detection off for good."""
        w = make_worker()
        w._creds_sig = None
        sig_a, sig_b = ("keychain", "a" * 64), ("keychain", "b" * 64)
        calls = self._prep(w, sig_a)
        asyncio.run(w._auth_recycle())
        assert calls == []                    # A is the first sighting, not a rotation
        assert w._creds_sig == sig_a
        asyncio.run(w._auth_recycle())
        assert calls == []                    # ...and stays quiet while nothing changes
        worker_module.authstate.signature = lambda block=False: sig_b
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1 and "refreshed elsewhere" in calls[0]
        assert w._creds_sig == sig_b
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1                # re-pinned: once per rotation

    def test_missing_baseline_stays_missing_while_nothing_is_readable(self):
        w = make_worker()
        w._creds_sig = None
        calls = self._prep(w, None)
        asyncio.run(w._auth_recycle())
        assert calls == [] and w._creds_sig is None

    def test_missing_baseline_is_adopted_even_with_no_client(self):
        w = make_worker()
        w._creds_sig = None
        sig = ("keychain", "a" * 64)
        calls = self._prep(w, sig, connected=False)
        asyncio.run(w._auth_recycle())
        assert calls == [] and w._creds_sig == sig

    def test_a_credential_file_appearing_later_is_not_adopted(self):
        """Where the credentials are a file (Windows, and a Mac that has one), no file at
        connect means a login of another kind, and it stays unwatched exactly as before
        the keychain existed: only an unread KEYCHAIN is a baseline waiting to arrive."""
        w = make_worker()
        w._creds_sig = None
        calls = self._prep(w, (111, 22))
        asyncio.run(w._auth_recycle())
        assert calls == [] and w._creds_sig is None
        worker_module.authstate.signature = lambda block=False: (333, 44)
        asyncio.run(w._auth_recycle())
        assert calls == [] and w._creds_sig is None

    def test_adopting_a_baseline_does_not_spend_the_auth_error_retry(self):
        """Adoption and the one-shot auth-error recycle are separate: a first fingerprint
        arriving on the turn after an auth failure still gets that single retry."""
        w = make_worker()
        w._creds_sig = None
        w._auth_error_seen = True
        sig = ("keychain", "a" * 64)
        calls = self._prep(w, sig)
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1 and "stale login" in calls[0]
        assert w._creds_sig == sig

    class _ConnectsFine:
        def __init__(self, options):
            pass

        async def connect(self):
            pass

    def test_connect_takes_the_baseline_with_a_blocking_read(self, monkeypatch):
        """_open_once runs on the worker thread, so it waits for the real fingerprint
        instead of pinning whatever (possibly nothing) happens to be cached."""
        asked = []

        def signature(block=False):
            asked.append(block)
            return ("keychain", "a" * 64) if block else None
        monkeypatch.setattr(worker_module, "ClaudeSDKClient", self._ConnectsFine)
        worker_module.authstate.signature = signature     # teardown_method restores it
        w = make_worker()
        assert asyncio.run(w._open_once()) is True
        assert asked == [True]
        assert w._creds_sig == ("keychain", "a" * 64)

    def test_keychain_unread_at_connect_still_catches_the_next_rotation(self, monkeypatch,
                                                                        tmp_path):
        """The reported failure, through the real authstate on a (faked) Mac keychain that
        nobody has read yet when the worker connects: the baseline came back None, and the
        login then changing — A, later B — never reconnected anything."""
        authstate = worker_module.authstate
        record = {"blob": '{"claudeAiOauth": {"accessToken": "at-a", "refreshToken": "rt-a"}}'}
        monkeypatch.setattr(authstate.sys, "platform", "darwin")
        monkeypatch.setattr(authstate, "_keychain_read", lambda: record["blob"])
        monkeypatch.setattr(authstate, "_kc", {"at": None, "blob": None, "busy": False})
        monkeypatch.setattr(authstate.Path, "home", classmethod(lambda cls: tmp_path))
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        monkeypatch.setattr(worker_module, "ClaudeSDKClient", self._ConnectsFine)
        w = make_worker()
        assert asyncio.run(w._open_once()) is True
        sig_a = w._creds_sig
        assert sig_a is not None and sig_a[0] == "keychain"   # pinned, not left at None
        calls = []

        async def _fake_reconnect(note=None):
            calls.append(note)
        w._reconnect = _fake_reconnect
        asyncio.run(w._auth_recycle())
        assert calls == []                    # same record: nothing to do
        record["blob"] = '{"claudeAiOauth": {"accessToken": "at-b", "refreshToken": "rt-b"}}'
        authstate._keychain_refresh()         # the cache's background re-read lands
        asyncio.run(w._auth_recycle())
        assert len(calls) == 1 and "refreshed elsewhere" in calls[0]
        assert w._creds_sig not in (None, sig_a)


# ---------------------------------------------------------------------------
# 12. _emit_quota  (rate-limit reading → the UI's allowance gauge)
# ---------------------------------------------------------------------------

class _FakeRateLimitInfo:
    """Shaped like the SDK's RateLimitInfo. Built by hand rather than imported so these
    tests still describe the contract on an SDK that predates the type."""

    def __init__(self, **kw):
        self.status = kw.get("status", "allowed")
        self.utilization = kw.get("utilization", 0.5)
        self.resets_at = kw.get("resets_at", 1_800_000_000)
        self.rate_limit_type = kw.get("rate_limit_type", "five_hour")


class RateLimitEvent:
    """Deliberately named exactly as the SDK names it: the dispatch matches on class NAME,
    so a stand-in called anything else would test nothing."""

    def __init__(self, info):
        self.rate_limit_info = info


class TestEmitQuota:

    def test_flattens_the_reading_for_the_ui(self):
        w = make_worker()
        w._emit_quota(_FakeRateLimitInfo(status="allowed_warning", utilization=0.82,
                                         resets_at=1_800_000_000, rate_limit_type="seven_day"))
        assert _drain(w.ui) == [("quota", {"status": "allowed_warning", "utilization": 0.82,
                                           "resets_at": 1_800_000_000, "window": "seven_day"})]

    def test_a_missing_utilization_survives_as_none(self):
        # The UI falls back to the context gauge rather than print a percentage it doesn't
        # have, so the absence has to arrive intact instead of becoming 0.
        w = make_worker()
        w._emit_quota(_FakeRateLimitInfo(utilization=None))
        (_, payload), = _drain(w.ui)
        assert payload["utilization"] is None

    def test_integer_utilization_is_normalized_to_float(self):
        w = make_worker()
        w._emit_quota(_FakeRateLimitInfo(utilization=1))
        (_, payload), = _drain(w.ui)
        assert payload["utilization"] == 1.0

    def test_nothing_to_report_queues_nothing(self):
        w = make_worker()
        w._emit_quota(None)
        assert _drain(w.ui) == []

    def test_an_unexpected_shape_is_swallowed(self):
        # Informational only: a surprise here must never break the turn carrying it.
        w = make_worker()
        w._emit_quota(object())
        assert _drain(w.ui) == []

    def test_the_dispatch_routes_the_event_by_class_name(self):
        # Matched by name, not isinstance, so an SDK without RateLimitEvent just never
        # produces one instead of failing to import.
        w = make_worker()
        w._dispatch_inner(RateLimitEvent(_FakeRateLimitInfo(utilization=0.9)), {})
        (kind, payload), = _drain(w.ui)
        assert kind == "quota" and payload["utilization"] == 0.9


# ---------------------------------------------------------------------------
# Auto mode asked for but not granted → say why the cards are back
# ---------------------------------------------------------------------------

class TestNoteMode:

    def test_auto_refused_is_said_once(self):
        w = make_worker()
        w._permission_mode = "auto"
        w._note_mode({"permissionMode": "default"})
        w._note_mode({"permissionMode": "default"})    # the next turn's init: no repeat
        notes = [p for k, p in _drain(w.ui) if k == "system"]
        assert len(notes) == 1
        assert "Auto mode isn't available" in notes[0]
        assert "'default'" in notes[0]
        assert "card" in notes[0]

    @pytest.mark.parametrize("asked, got", [
        ("auto", "auto"),                  # granted
        ("plan", "plan"),                  # read-only, not an auto request
        ("default", "default"),
        ("bypassPermissions", "default"),  # the old fallback is not this note's business
        ("auto", None),                    # an init without the field says nothing
        ("auto", ""),
    ])
    def test_quiet_otherwise(self, asked, got):
        w = make_worker()
        w._permission_mode = asked
        w._note_mode({"permissionMode": got} if got is not None else {})
        assert _drain(w.ui) == []


def test_an_sdk_that_cannot_deny_keeps_the_command_in_the_sandbox(monkeypatch):
    # Without PermissionResultDeny there is no card (it couldn't say no). The call must not
    # be approved as sent: it is allowed only with the flag cleared, so it stays sandboxed.
    monkeypatch.setattr(worker_module, "PermissionResultDeny", None)
    w = make_worker()
    w._permission_mode = "default"
    result = asyncio.run(w._allow_tool("Bash", dict(_UNSANDBOXED), None))
    assert isinstance(result, worker_module.PermissionResultAllow)
    assert result.updated_input["dangerouslyDisableSandbox"] is False
    assert result.updated_input["command"] == _UNSANDBOXED["command"]
    assert w.ui.empty()


class _AutoRejectingClient:
    """set_permission_mode raises ONLY for auto — an account or model without auto mode."""
    def __init__(self):
        self.calls = []

    async def set_permission_mode(self, mode):
        self.calls.append(mode)
        if mode == "auto":
            raise Exception("Cannot set permission mode to auto: auto mode isn't "
                            "available in this session. Restart Claude Code to check again.")


def test_unlocking_into_a_refused_auto_lands_on_default_not_plan():
    w = make_worker()
    w._permission_mode = "plan"
    c = _AutoRejectingClient()
    asyncio.run(w._do_set_permission_mode(c, "auto"))
    assert c.calls == ["auto", "default"]
    assert w._permission_mode == "default"
    events = _drain(w.ui)
    assert ("permission_mode", "default") in events
    assert not any(k == "error" for k, _ in events)
    notes = [p for k, p in events if k == "system"]
    assert len(notes) == 1 and "card" in notes[0]
    w._permission_mode = "plan"                      # lock again, unlock again: refused again
    asyncio.run(w._do_set_permission_mode(c, "auto"))
    w._note_mode({"permissionMode": "default"})
    assert not any(k == "system" for k, _ in _drain(w.ui))   # no second note for old news


def test_a_flagged_call_from_another_tool_is_not_a_shell_card():
    w = make_worker()
    w._permission_mode = "default"
    result = asyncio.run(w._allow_tool("mcp__x__run", {"dangerouslyDisableSandbox": True,
                                                        "query": "q"}, None))
    assert isinstance(result, worker_module.PermissionResultAllow)
    assert w.ui.empty()


@pytest.mark.skipif(worker_module.PermissionResultDeny is None, reason="needs the card")
def test_a_withdrawn_request_retires_its_card():
    w = make_worker()
    w._permission_mode = "default"

    async def go():
        w._loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(w._allow_tool("Bash", dict(_UNSANDBOXED), None))
        await asyncio.sleep(0)
        kind, card = w.ui.get_nowait()
        assert kind == "approval"
        task.cancel()                      # what the SDK does when the CLI withdraws it
        with pytest.raises(asyncio.CancelledError):
            await task
        return card
    card = asyncio.run(go())
    kind, payload = w.ui.get_nowait()
    assert kind == "approval_resolved" and payload["rid"] == card["rid"]
    assert "withdrawn" in payload["note"]
    assert w._approvals == {}


class _FlakyAutoClient:
    """The first set_permission_mode call fails the way the SDK reports it, then all work."""
    def __init__(self, error="Control request timeout: set_permission_mode"):
        self.calls, self.error = [], error

    async def set_permission_mode(self, mode):
        self.calls.append(mode)
        if len(self.calls) == 1:
            raise Exception(self.error)


@pytest.mark.parametrize("error", [
    "Control request timeout: set_permission_mode",                       # the SDK's own
    "Cannot set permission mode to auto: auto mode availability is not known yet",
    "internal error",
])
def test_an_undecided_failure_picking_auto_is_not_taken_for_a_refusal(error):
    # None of these says auto is unavailable: no fallback to "default" (that would drop
    # the safety review). The CLI is put back in plan (it may have switched before the
    # answer was lost), the error shows, Read-only stays, and trying again works.
    w = make_worker()
    w._permission_mode = "plan"
    c = _FlakyAutoClient(error)
    asyncio.run(w._do_set_permission_mode(c, "auto"))
    assert c.calls == ["auto", "plan"]
    assert w._permission_mode == "plan"
    events = _drain(w.ui)
    assert any(k == "error" for k, _ in events)
    assert ("permission_mode", "plan") in events
    assert not any(k == "system" for k, _ in events)
    asyncio.run(w._do_set_permission_mode(c, "auto"))      # the second try goes through
    assert w._permission_mode == "auto"


def test_read_only_stays_plain_plan_mode_after_auto():
    # Claude Code's classifier must not answer requests inside plan mode for the overlay,
    # or Read-only's refusal in _allow_tool could be settled before it runs.
    opts = make_worker()._make_options()
    assert json.loads(opts.settings) == {"useAutoModeDuringPlan": False}


@pytest.mark.skipif(worker_module.PermissionResultDeny is None, reason="needs the card")
def test_powershell_asking_to_leave_the_sandbox_gets_the_card_too():
    w = make_worker()
    w._permission_mode = "default"

    async def go():
        w._loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(w._allow_tool(
            "PowerShell", {"command": "Start-Process x", "dangerouslyDisableSandbox": True},
            None))
        await asyncio.sleep(0)
        kind, card = w.ui.get_nowait()
        assert kind == "approval" and card["command"] == "Start-Process x"
        w.respond_approval(card["rid"], "decline")
        return await task
    assert isinstance(asyncio.run(go()), worker_module.PermissionResultDeny)


def test_a_cli_too_old_for_auto_relaunches_once_in_default(monkeypatch):
    w = make_worker()
    w._permission_mode = "auto"
    launched = []

    class _Refusing:
        def __init__(self, options):
            launched.append(options.permission_mode)
            self.mode = options.permission_mode

        async def connect(self):
            if self.mode == "auto":
                w._stderr_tail.append("error: option '--permission-mode <mode>' argument "
                                      "'auto' is invalid. Allowed choices are default, plan.")
                raise RuntimeError("Command failed with exit code 1")

    monkeypatch.setattr(worker_module, "ClaudeSDKClient", _Refusing)
    monkeypatch.setattr(worker_module.authstate, "signature", lambda block=False: None)

    async def no_fix():
        return None
    monkeypatch.setattr(w, "_fix_rejected_effort_flag", no_fix)
    monkeypatch.setattr(w, "_emit_usage", no_fix)

    async def go():
        w._loop = asyncio.get_running_loop()
        return await w._open_once()
    assert asyncio.run(go()) is True
    assert launched == ["auto", "default"]
    assert w._permission_mode == "default"
    notes = [p for k, p in _drain(w.ui) if k == "system"]
    assert len(notes) == 1 and "too old for auto mode" in notes[0]


def test_a_late_answer_to_a_settled_card_is_a_quiet_no_op():
    w = make_worker()
    w._settle_approval("claude-404", "accept")       # must not raise
    assert w._approvals == {} and w.ui.empty()


def test_when_even_the_resync_fails_the_worker_relaunches_in_the_reported_mode():
    w = make_worker()
    w._permission_mode = "plan"
    reconnects = []

    async def fake_reconnect(note=None):
        reconnects.append((note, w._permission_mode))
    w._reconnect = fake_reconnect

    class _AllFail:
        async def set_permission_mode(self, mode):
            raise Exception(f"Control request timeout: set_permission_mode ({mode})")
    asyncio.run(w._do_set_permission_mode(_AllFail(), "auto"))
    assert len(reconnects) == 1 and reconnects[0][1] == "plan"
    assert w._permission_mode == "plan"
    errors = [p for k, p in _drain(w.ui) if k == "error"]
    assert len(errors) == 1 and "(auto)" in errors[0]   # the switch's error, not the resync's


def test_a_lost_fallback_after_a_refusal_is_recovered_too():
    # Auto refused, the fallback to "default" then times out (it may have applied): the
    # CLI is put back in plan, the toggle stays Read-only, and nothing claims "default".
    w = make_worker()
    w._permission_mode = "plan"

    class _RefuseThenTimeout:
        def __init__(self):
            self.calls = []

        async def set_permission_mode(self, mode):
            self.calls.append(mode)
            if mode == "auto":
                raise Exception("Cannot set permission mode to auto: auto mode is turned "
                                "off in this computer's managed settings.")
            if mode == "default":
                raise Exception("Control request timeout: set_permission_mode")
    c = _RefuseThenTimeout()
    asyncio.run(w._do_set_permission_mode(c, "auto"))
    assert c.calls == ["auto", "default", "plan"]
    assert w._permission_mode == "plan"
    events = _drain(w.ui)
    assert ("permission_mode", "plan") in events
    assert ("permission_mode", "default") not in events
    assert any(k == "error" for k, _ in events)


@pytest.mark.parametrize("text, refused", [
    ("Cannot set permission mode to auto: auto mode is turned off in this computer's "
     "managed settings.", True),
    ("Cannot set permission mode to auto: auto mode is off while fast mode is on.", True),
    ("Cannot transition to auto mode: gate is not enabled", True),
    ("Cannot set permission mode to auto: auto mode availability is not known yet", False),
    ("Control request timeout: set_permission_mode", False),
    ("", False),
])
def test_what_counts_as_a_refusal(text, refused):
    assert worker_module._auto_refused(Exception(text)) is refused
