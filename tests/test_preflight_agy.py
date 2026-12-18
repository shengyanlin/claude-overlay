"""preflight's AGY lines (Diagnose.cmd, the startup guard, the end of setup/update): the
`agy` CLI is the titlebar's third agent, so its absence -- or a signed-out agy -- is a WARN
that says what to do, never a FAIL: Claude mode doesn't need it."""
import os
import sys

import preflight


def _keys(problems):
    return {p.key: p for p in problems}


def test_no_agy_is_a_warning_that_says_how_to_install(monkeypatch):
    monkeypatch.setattr(preflight, "_agy_cli_path", lambda: None)
    def not_asked(exe):
        raise AssertionError("a missing agy can't be asked whether it's signed in")
    monkeypatch.setattr(preflight, "_agy_signed_in", not_asked)
    p = _keys(preflight.check())["agy-cli"]
    assert p.level == preflight.WARN
    assert "Claude mode works" in p.what
    if sys.platform == "darwin":                  # each system's own installer and line
        assert "install-agy.sh" in p.fix
        assert "curl -fsSL https://antigravity.google/cli/install.sh | bash" in p.fix
    else:
        assert "install-agy.cmd" in p.fix
        assert "irm https://antigravity.google/cli/install.ps1 | iex" in p.fix
    assert "agy login" in p.fix


def test_signed_out_agy_is_a_warning_too(monkeypatch):
    monkeypatch.setattr(preflight, "_agy_cli_path", lambda: r"C:\x\agy.exe")
    asked = []
    monkeypatch.setattr(preflight, "_agy_signed_in", lambda exe: asked.append(exe) or False)
    keys = _keys(preflight.check())
    assert asked == [r"C:\x\agy.exe"]
    assert "agy-cli" not in keys
    assert keys["agy-login"].level == preflight.WARN
    assert "agy login" in keys["agy-login"].fix


def test_signed_in_or_unknown_says_nothing(monkeypatch):
    monkeypatch.setattr(preflight, "_agy_cli_path", lambda: r"C:\x\agy.exe")
    for state in (True, None):                  # None: agy didn't answer -- don't guess
        monkeypatch.setattr(preflight, "_agy_signed_in", lambda exe, s=state: s)
        keys = _keys(preflight.check())
        assert "agy-cli" not in keys and "agy-login" not in keys


def test_agy_never_blocks_the_summary(monkeypatch):
    monkeypatch.setattr(preflight, "_agy_cli_path", lambda: None)
    problems = [p for p in preflight.check() if p.key.startswith("agy")]
    assert problems and all(p.level == preflight.WARN for p in problems)


def test_agy_is_found_where_googles_installer_puts_it_even_off_path(monkeypatch, tmp_path):
    if sys.platform == "win32":
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
        exe = tmp_path / "agy" / "bin" / "agy.exe"
    else:
        monkeypatch.setattr(preflight.os.path, "expanduser", lambda p: str(tmp_path))
        exe = tmp_path / ".local" / "bin" / "agy"
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert preflight._agy_cli_path() is None
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    if sys.platform != "win32":
        os.chmod(exe, 0o755)
    assert os.path.normcase(preflight._agy_cli_path()) == os.path.normcase(str(exe))


def test_signed_in_reads_agys_exit_code(monkeypatch):
    seen = {}

    class R:
        def __init__(self, rc, out=b""):
            self.returncode, self.stdout, self.stderr = rc, out, b""

    def fake_run(argv, **kw):
        seen.update(kw, argv=argv)
        return R(seen.get("rc", 0))
    monkeypatch.setattr(preflight.subprocess, "run", fake_run)
    assert preflight._agy_signed_in("agy.exe") is True
    assert seen["argv"] == ["agy.exe", "login", "--status"]
    assert seen["timeout"] and seen["stdin"] is preflight.subprocess.DEVNULL
    if sys.platform == "win32":
        assert seen["creationflags"] == 0x08000000       # no console flash under pythonw
    seen["rc"] = 1
    assert preflight._agy_signed_in("agy.exe") is False

    def boom(argv, **kw):
        raise OSError("gone")
    monkeypatch.setattr(preflight.subprocess, "run", boom)
    assert preflight._agy_signed_in("agy.exe") is None


def test_offline_is_not_reported_as_signed_out(monkeypatch):
    """Offline, `agy login --status` exits 1 too ("could not verify saved credentials"):
    unknown, not signed out."""
    class R:
        returncode, stdout = 1, b""
        stderr = b"Error: could not verify saved credentials: Post ...: dial tcp"
    monkeypatch.setattr(preflight.subprocess, "run", lambda argv, **kw: R())
    assert preflight._agy_signed_in("agy") is None
