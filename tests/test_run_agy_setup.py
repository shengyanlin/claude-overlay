"""win32utils.run_agy_setup -- the overlay's "Set up AGY" button: install-agy.cmd --from-app
in its own console, its exit code handed back (0 / 2 / 3), None when it can't run."""
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the cmd.exe launch")

if sys.platform == "win32":      # importing it elsewhere fails at collection (ctypes.windll)
    import win32utils


def test_it_runs_the_script_in_the_app_folder_and_returns_its_exit_code(tmp_path, monkeypatch):
    """Really runs cmd (in this console, not a new one), from a folder whose name has an &
    and parentheses, so the quoting is what's tested, not a mock of it."""
    app = tmp_path / "Tools&Apps (x86)"
    app.mkdir()
    (app / "install-agy.cmd").write_text(
        '@echo %~1> "%~dp0seen.txt"\n@if "%~1"=="--from-app" exit /b 2\n@exit /b 1\n')
    monkeypatch.setattr(win32utils, "_CREATE_NEW_CONSOLE", 0)
    assert win32utils.run_agy_setup(str(app)) == 2
    assert (app / "seen.txt").read_text().strip() == "--from-app"


def test_it_gets_its_own_console_and_the_inherited_environment(tmp_path, monkeypatch):
    (tmp_path / "install-agy.cmd").write_text("rem")
    seen = {}

    class P:
        def wait(self):
            return 0

    def fake_popen(args, **kw):
        seen.update(kw, args=args)
        return P()
    monkeypatch.setattr(win32utils.subprocess, "Popen", fake_popen)
    assert win32utils.run_agy_setup(str(tmp_path)) == 0
    assert seen["creationflags"] & 0x00000010                 # CREATE_NEW_CONSOLE
    assert '"%s"' % (tmp_path / "install-agy.cmd") in seen["args"]
    assert "--from-app" in seen["args"]
    assert "PATH" in {k.upper() for k in seen["env"]}
    assert seen["cwd"] == str(tmp_path)


def test_without_the_script_or_on_a_failed_launch_is_none(tmp_path, monkeypatch):
    assert win32utils.run_agy_setup(str(tmp_path)) is None
    (tmp_path / "install-agy.cmd").write_text("rem")

    def boom(*a, **k):
        raise OSError("nope")
    monkeypatch.setattr(win32utils.subprocess, "Popen", boom)
    assert win32utils.run_agy_setup(str(tmp_path)) is None
