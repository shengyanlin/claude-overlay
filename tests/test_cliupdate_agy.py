"""cliupdate for AGY mode's CLI (`agy`, the Antigravity CLI): a native binary from Google's
installer, not an npm package. Its latest version is the one in Google's release manifest,
`agy update` updates it, and none of it needs npm. Everything is patched: no real agy, no
network."""
import io
import json
import os
import sys
import time

import pytest

import cliupdate as cu

_REAL_NPM_PREFIX = cu.npm_prefix


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(cu, "_AGY_CACHE_PATH", tmp_path / "agy.json")
    monkeypatch.setattr(cu, "npm_prefix", lambda cli="claude": None)


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _manifest(monkeypatch, payload, seen=None):
    import urllib.request

    def fake_urlopen(req, timeout=None):
        if seen is not None:
            seen.append((req.full_url, timeout, dict(req.header_items())))
        if isinstance(payload, Exception):
            raise payload
        return _Resp(payload if isinstance(payload, bytes) else json.dumps(payload).encode())
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


# ── where agy is ──────────────────────────────────────────────────────────────────

def test_agy_path_prefers_path_then_googles_install_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(cu.shutil, "which", lambda name: r"C:\on\path\agy.exe")
    assert cu.agy_path() == r"C:\on\path\agy.exe"
    monkeypatch.setattr(cu.shutil, "which", lambda name: None)
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        exe = tmp_path / "agy" / "bin" / "agy.exe"
    else:
        monkeypatch.setenv("HOME", str(tmp_path))
        exe = tmp_path / ".local" / "bin" / "agy"
    assert cu.agy_path() is None                       # not installed
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    assert cu.agy_path() == str(exe)


def test_npm_never_claims_agy(monkeypatch):
    """Even with an npm-looking `agy` shim beside a node_modules folder on PATH, npm_prefix
    must not answer for agy (it once looked up `claude` for any non-codex name)."""
    monkeypatch.setattr(cu, "npm_prefix", _REAL_NPM_PREFIX)
    monkeypatch.setattr(cu.shutil, "which", lambda name: r"C:\npm\%s.cmd" % name)
    monkeypatch.setattr(cu.os.path, "isdir", lambda p: True)
    assert cu.npm_prefix("agy") is None
    assert cu.npm_managed("agy") is False
    assert cu.npm_prefix("claude") is not None          # the probe itself does say yes


# ── version + manifest ────────────────────────────────────────────────────────────

def test_agy_version_parses_the_plain_version(monkeypatch):
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    seen = []
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: seen.append(argv) or (0, "1.6.0\n", ""))
    assert cu.agy_version() == "1.6.0"
    assert seen == [["agy.exe", "--version"]]
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (1, "", "boom"))
    assert cu.agy_version() is None
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: None)
    assert cu.agy_version() is None
    monkeypatch.setattr(cu, "agy_path", lambda: None)
    assert cu.agy_version() is None


@pytest.mark.parametrize("plat,machine,env,want", [
    ("win32", "AMD64", {"PROCESSOR_ARCHITECTURE": "AMD64"}, "windows_amd64"),
    ("win32", "ARM64", {"PROCESSOR_ARCHITECTURE": "ARM64"}, "windows_arm64"),
    # a 32-bit Python on 64-bit Windows: what install.ps1 reads first
    ("win32", "x86", {"PROCESSOR_ARCHITECTURE": "x86", "PROCESSOR_ARCHITEW6432": "AMD64"},
     "windows_amd64"),
    ("win32", "x86", {"PROCESSOR_ARCHITECTURE": "x86"}, None),
    ("darwin", "arm64", {}, "darwin_arm64"),
    ("darwin", "x86_64", {}, "darwin_amd64"),
    ("linux", "aarch64", {}, "linux_arm64"),
    ("linux", "x86_64", {}, "linux_amd64"),
    ("freebsd13", "amd64", {}, None),
])
def test_manifest_platform_names_match_googles_installers(monkeypatch, plat, machine, env, want):
    monkeypatch.setattr(cu.sys, "platform", plat)
    monkeypatch.setattr(cu.platform, "machine", lambda: machine)
    for k in ("PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert cu._agy_platform() == want


def test_latest_comes_from_this_platforms_manifest(monkeypatch):
    monkeypatch.setattr(cu, "_agy_platform", lambda: "windows_amd64")
    seen = []
    _manifest(monkeypatch, {"version": "1.7.2", "url": "https://x", "sha512": "ab"}, seen)
    assert cu._agy_latest() == "1.7.2"
    url, timeout, headers = seen[0]
    assert url == cu._AGY_MANIFEST_BASE + "windows_amd64.json"
    assert url.startswith("https://")
    assert timeout == cu._AGY_MANIFEST_TIMEOUT
    assert headers.get("User-agent") == "claude-overlay"      # generic, nothing personal


@pytest.mark.parametrize("payload", [
    OSError("offline"), b"<html>proxy login</html>", b"[]", {"version": None},
    {"version": "latest"}, {"version": 1.7}, {"url": "https://x"},
])
def test_a_bad_or_unreachable_manifest_is_none(monkeypatch, payload):
    monkeypatch.setattr(cu, "_agy_platform", lambda: "windows_amd64")
    _manifest(monkeypatch, payload)
    assert cu._agy_latest() is None


def test_no_build_for_this_platform_asks_nothing(monkeypatch):
    monkeypatch.setattr(cu, "_agy_platform", lambda: None)
    _manifest(monkeypatch, AssertionError("must not be fetched"))
    assert cu._agy_latest() is None


# ── check_update ──────────────────────────────────────────────────────────────────

def _versions(monkeypatch, installed, latest):
    monkeypatch.setattr(cu, "agy_version", lambda: installed)
    monkeypatch.setattr(cu, "_agy_latest", lambda: latest)


def test_check_needs_no_npm(monkeypatch):
    monkeypatch.setattr(cu, "_find_npm", lambda: None)
    _versions(monkeypatch, "1.6.0", "1.7.0")
    assert cu.check_update(force=True, cli="agy") == {
        "installed": "1.6.0", "latest": "1.7.0", "behind": True}
    # ...while Claude and Codex still need it, exactly as before
    assert cu.check_update(force=True, cli="codex") is None
    assert cu.check_update(force=True) is None


def test_check_up_to_date_writes_its_own_cache_and_reads_it_back(monkeypatch):
    _versions(monkeypatch, "1.6.0", "1.6.0")
    assert cu.check_update(force=True, cli="agy")["behind"] is False
    cached = json.loads(cu._AGY_CACHE_PATH.read_text("utf-8"))
    assert cached["result"]["installed"] == "1.6.0"
    _versions(monkeypatch, None, None)                     # would be None if consulted
    assert cu.check_update(cli="agy") == {"installed": "1.6.0", "latest": "1.6.0",
                                          "behind": False}


def test_a_stale_cache_is_rechecked(monkeypatch):
    cu._AGY_CACHE_PATH.write_text(json.dumps({
        "ts": time.time() - cu._CHECK_INTERVAL_S - 5,
        "result": {"installed": "1.0.0", "latest": "1.0.0", "behind": False}}), "utf-8")
    _versions(monkeypatch, "1.6.0", "1.8.0")
    assert cu.check_update(cli="agy")["behind"] is True


def test_not_installed_or_offline_is_none_and_not_cached(monkeypatch):
    _versions(monkeypatch, None, "1.7.0")
    assert cu.check_update(force=True, cli="agy") is None
    _versions(monkeypatch, "1.6.0", None)
    assert cu.check_update(force=True, cli="agy") is None
    assert not cu._AGY_CACHE_PATH.exists()


def test_numeric_compare(monkeypatch):
    _versions(monkeypatch, "1.9.0", "1.10.0")
    assert cu.check_update(force=True, cli="agy")["behind"] is True


# ── run_update ────────────────────────────────────────────────────────────────────

def test_run_update_runs_agy_update_and_marks_the_cache(monkeypatch):
    monkeypatch.setattr(cu, "_find_npm", lambda: None)        # npm is irrelevant to agy
    monkeypatch.setattr(cu, "agy_path", lambda: r"C:\agy\agy.exe")
    seen = []
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: seen.append((argv, timeout))
                        or (0, "✓ Updated to 1.7.0\n", ""))
    monkeypatch.setattr(cu, "agy_version", lambda: "1.7.0")
    assert cu.run_update(cli="agy") == (True, "1.7.0")
    assert seen == [([r"C:\agy\agy.exe", "update"], cu._INSTALL_TIMEOUT)]
    assert json.loads(cu._AGY_CACHE_PATH.read_text("utf-8"))["result"] == {
        "installed": "1.7.0", "latest": "1.7.0", "behind": False}


def test_run_update_when_already_latest_is_a_success(monkeypatch):
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (
        0, "⟳ Checking for updates... (current version 1.6.0)\n"
           "✓ You are already on the latest version.\n", ""))
    monkeypatch.setattr(cu, "agy_version", lambda: "1.6.0")
    assert cu.run_update(cli="agy") == (True, "1.6.0")


def test_an_update_that_leaves_agy_behind_is_not_a_success(monkeypatch):
    """Exit 0, but agy still reports the old version while the last check knew a newer one:
    saying "updated" would be contradicted by the notice at the next launch."""
    cu._save_cache({"installed": "1.6.0", "latest": "1.7.0", "behind": True},
                   cu._AGY_CACHE_PATH)
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (0, "", ""))
    monkeypatch.setattr(cu, "agy_version", lambda: "1.6.0")
    ok, why = cu.run_update(cli="agy")
    assert ok is False and "1.6.0" in why and "1.7.0" in why


def test_run_update_without_agy_or_a_launch_says_why(monkeypatch):
    monkeypatch.setattr(cu, "agy_path", lambda: None)
    assert cu.run_update(cli="agy") == (False, "the agy CLI isn't installed")
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: None)
    assert cu.run_update(cli="agy") == (False, "couldn't launch agy")


def test_a_busy_binary_says_to_close_other_agy_windows(monkeypatch):
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (
        1, "", "rename agy.exe: The process cannot access the file because it is being "
               "used by another process."))
    ok, why = cu.run_update(cli="agy")
    assert ok is False
    assert why.startswith("a running agy process is using the CLI")
    assert not cu._AGY_CACHE_PATH.exists()


def test_other_failures_surface_agys_last_line_without_its_glyph(monkeypatch):
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (
        1, "⟳ Checking for updates... (current version 1.6.0)\n"
           "✗ Failed to download update: dial tcp: i/o timeout.\n", ""))
    ok, why = cu.run_update(cli="agy")
    assert (ok, why) == (False, "Failed to download update: dial tcp: i/o timeout")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (3, "", ""))
    assert cu.run_update(cli="agy") == (False, "agy update exited with code 3")
    monkeypatch.setattr(cu, "_run_exe", lambda argv, timeout: (1, "", "Access is denied."))
    assert cu.run_update(cli="agy") == (False, "permission denied replacing the agy binary")


# ── can_auto_update ───────────────────────────────────────────────────────────────

def test_can_auto_update(monkeypatch):
    monkeypatch.setattr(cu, "agy_path", lambda: "agy.exe")
    assert cu.can_auto_update("agy") is True
    monkeypatch.setattr(cu, "agy_path", lambda: None)
    assert cu.can_auto_update("agy") is False
    # Claude and Codex: exactly npm_managed
    monkeypatch.setattr(cu, "npm_prefix", lambda cli="claude": "/npm" if cli == "codex" else None)
    assert cu.can_auto_update("codex") is True
    assert cu.can_auto_update("claude") is False
    assert cu.can_auto_update() is False


@pytest.mark.skipif(sys.platform != "win32", reason="CREATE_NO_WINDOW")
def test_run_exe_starts_no_console_and_reads_nothing_from_stdin(monkeypatch):
    seen = {}

    class R:
        returncode, stdout, stderr = 0, b"1.6.0\n", b""

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return R()
    monkeypatch.setattr(cu.subprocess, "run", fake_run)
    assert cu._run_exe(["agy.exe", "--version"], 5) == (0, "1.6.0\n", "")
    assert seen["argv"] == ["agy.exe", "--version"]           # no cmd /c: a real .exe
    assert seen["creationflags"] == 0x08000000
    assert seen["stdin"] is cu.subprocess.DEVNULL
