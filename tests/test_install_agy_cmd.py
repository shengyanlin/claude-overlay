"""install-agy.cmd -- the one place AGY mode (the Antigravity CLI, `agy`) gets set up:
setup.cmd, update.cmd and the overlay's "Set up AGY" button all call it.

Modeled on test_install_codex_cmd.py: the real script runs under cmd.exe against fake
`powershell` / `agy` shims on an isolated PATH (LOCALAPPDATA and TEMP point into tmp, and
the real PowerShell folder is not on PATH), and these pin what each caller gets: the exit
code the overlay reads, what is asked, the remembered "no", the failure record -- and that
Google's installer is downloaded to a file and run with -File, never piped into iex.
"""
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "install-agy.cmd")

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="cmd.exe script")

# `agy login --status` exits 0 once tmp\signed-in exists; `agy login` creates it.
FAKE_AGY = r"""@echo off
echo agy %*>> "%FAKE_LOG%"
if "%1"=="login" if "%2"=="--status" (
  if exist "%FAKE_ROOT%\signed-in" exit /b 0
  exit /b 1
)
if "%1"=="login" if not "%FAKE_LOGIN_FAILS%"=="1" echo yes> "%FAKE_ROOT%\signed-in"
exit /b 0
"""
# powershell -Command "... Invoke-WebRequest ... -OutFile $env:AGYPS" (the download) writes a
# stand-in installer at %AGYPS%; powershell -File <it> (Google's installer) puts agy into
# %LOCALAPPDATA%\agy\bin, as the real one does.
#   FAKE_DL_FAILS: the download fails (no network, a proxy).
#   FAKE_INSTALL_FAILS: the installer runs and fails (exit 1), leaving no agy.
#   FAKE_INSTALL_NOOP: the installer exits 0 and still leaves no agy.
FAKE_POWERSHELL = r"""@echo off
echo powershell %*>> "%FAKE_LOG%"
if /i "%~4"=="-Command" goto dl
if /i "%~4"=="-File" goto run
exit /b 9
:dl
if "%FAKE_DL_FAILS%"=="1" exit /b 1
echo fake-installer> "%AGYPS%"
exit /b 0
:run
if not exist "%~5" exit /b 8
echo ran-installer %~5>> "%FAKE_LOG%"
if "%FAKE_INSTALL_FAILS%"=="1" exit /b 1
if "%FAKE_INSTALL_NOOP%"=="1" exit /b 0
if not exist "%LOCALAPPDATA%\agy\bin" mkdir "%LOCALAPPDATA%\agy\bin"
copy /y "%FAKE_ROOT%\agy.src" "%LOCALAPPDATA%\agy\bin\agy.cmd" >nul
exit /b 0
"""


@pytest.fixture
def box(tmp_path):
    """An isolated machine: nothing installed until a test says so."""
    for d in ("local", "bin", "temp"):
        (tmp_path / d).mkdir(parents=True)
    (tmp_path / "agy.src").write_text(FAKE_AGY)
    (tmp_path / "powershell.src").write_text(FAKE_POWERSHELL)
    sysroot = os.environ.get("SystemRoot", r"C:\Windows")
    env = {
        "PATH": str(tmp_path / "bin") + ";" + os.path.join(sysroot, "System32") + ";" + sysroot,
        "SystemRoot": sysroot,
        "ComSpec": os.environ.get("ComSpec", os.path.join(sysroot, "System32", "cmd.exe")),
        "PATHEXT": ".COM;.EXE;.BAT;.CMD",
        "LOCALAPPDATA": str(tmp_path / "local"),
        "TEMP": str(tmp_path / "temp"),
        "FAKE_ROOT": str(tmp_path),
        "FAKE_LOG": str(tmp_path / "log.txt"),
    }

    class Box:
        root = tmp_path
        declined = tmp_path / "local" / "claude-overlay" / "agy-setup-declined"
        result = tmp_path / "local" / "claude-overlay" / "agy-setup-result"
        installed_agy = tmp_path / "local" / "agy" / "bin" / "agy.cmd"

        def has(self, *tools):
            for t in tools:
                src = {"agy": "agy.src", "powershell": "powershell.src"}[t]
                (tmp_path / "bin" / f"{t}.cmd").write_text((tmp_path / src).read_text())

        def installed_by_google(self):
            """agy where Google's installer puts it -- and NOT on PATH (a console opened
            before the install)."""
            self.installed_agy.parent.mkdir(parents=True, exist_ok=True)
            self.installed_agy.write_text(FAKE_AGY)

        def signed_in(self):
            (tmp_path / "signed-in").write_text("yes")

        def run(self, *args, answers="", **extra):
            # From a FILE, not a pipe: on a pipe the first `set /p` swallows every buffered
            # line (see test_install_codex_cmd.py).
            e = dict(env, **extra)
            f = tmp_path / "answers.txt"
            f.write_text(answers)
            with open(f) as stdin:
                p = subprocess.run(["cmd", "/c", SCRIPT, *args], stdin=stdin, env=e,
                                   capture_output=True, text=True, timeout=60)
            return p.returncode, p.stdout

        def log(self):
            f = tmp_path / "log.txt"
            return f.read_text() if f.exists() else ""

        def ps_lines(self):
            return [l for l in self.log().splitlines() if l.startswith("powershell ")]

    return Box()


def test_installed_and_signed_in_is_a_quiet_zero(box):
    box.has("agy", "powershell")
    box.signed_in()
    rc, out = box.run("--from-update")
    assert rc == 0, out
    assert "[Y/n]" not in out                     # nothing to ask
    assert "powershell" not in box.log()          # nothing installed
    assert "agy CLI found" in out


def test_agy_where_googles_installer_put_it_is_found_without_path(box):
    """Google's installer adds %LOCALAPPDATA%\\agy\\bin to the user PATH for NEW consoles
    only; an update started from an older one must still find it instead of reinstalling."""
    box.has("powershell")
    box.installed_by_google()
    box.signed_in()
    rc, out = box.run("--from-app")
    assert rc == 0, out
    assert "powershell" not in box.log()
    assert "agy login --status" in box.log()


def test_update_installs_the_missing_cli_and_signs_in(box):
    """No agy, an update: Enter at both questions = yes."""
    box.has("powershell")
    rc, out = box.run("--from-update", answers="\n\n")
    assert rc == 0, out
    assert box.installed_agy.exists()
    log = box.log()
    assert "https://antigravity.google/cli/install.ps1" in log
    assert "agy login" in log
    assert "[OK] agy CLI installed." in out


def test_googles_installer_is_downloaded_to_a_file_and_run_with_file_never_iex(box):
    box.has("powershell")
    rc, out = box.run("--from-app")
    assert rc == 0, out
    dl, run = box.ps_lines()
    assert "-Command" in dl and "Invoke-WebRequest" in dl and "-OutFile $env:AGYPS" in dl
    assert "Tls12" in dl
    assert run.split()[1:5] == ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File"]
    for line in box.ps_lines():
        assert "iex" not in line.lower() and "invoke-expression" not in line.lower()
    ran = [l for l in box.log().splitlines() if l.startswith("ran-installer ")]
    assert ran and ran[0].split(" ", 1)[1].startswith(str(box.root / "temp"))
    assert not list((box.root / "temp").iterdir())       # the temp installer is gone again


def test_a_temp_folder_with_an_ampersand_and_spaces_still_works(box):
    """The temp path reaches PowerShell through the environment ($env:AGYPS), so no quoting
    on a command line can break on it."""
    box.has("powershell")
    odd = box.root / "t & co (x86)"
    odd.mkdir()
    rc, out = box.run("--from-app", TEMP=str(odd))
    assert rc == 0, out
    assert box.installed_agy.exists()


def test_update_no_is_remembered_and_not_asked_again(box):
    box.has("powershell")
    rc, out = box.run("--from-update", answers="n\n")
    assert rc == 3
    assert box.declined.exists()
    assert "powershell" not in box.log()
    rc, out = box.run("--from-update", answers="")   # stdin empty: a question would hang/answer
    assert rc == 3
    assert "[Y/n]" not in out
    assert "skipped it before" in out


def test_declining_the_sign_in_on_update_is_remembered_too(box):
    box.has("agy")
    rc, out = box.run("--from-update", answers="n\n")
    assert rc == 2
    assert box.declined.exists()
    rc, out = box.run("--from-update", answers="")
    assert rc == 2 and "[Y/n]" not in out


def test_declining_the_sign_in_from_setup_is_not_remembered(box):
    box.has("agy")
    rc, out = box.run("--from-setup", answers="n\n")
    assert rc == 2
    assert not box.declined.exists()                  # only an update's "no" is remembered
    assert "agy login" in out


def test_the_app_button_ignores_an_earlier_no_and_clears_it_on_success(box):
    """The button is an explicit request: no install / sign-in questions, the remembered
    "no" doesn't apply, and a finished setup forgets it."""
    box.has("powershell")
    box.declined.parent.mkdir(parents=True)
    box.declined.write_text("declined")
    rc, out = box.run("--from-app", answers="")
    assert rc == 0, out
    assert "[Y/n]" not in out
    assert not box.declined.exists()


def test_setup_installs_without_asking_first(box):
    """setup.cmd is a fresh install the user ran on purpose: the CLI just goes on; only the
    sign-in is offered."""
    box.has("powershell")
    rc, out = box.run("--from-setup", answers="\n")
    assert rc == 0, out
    assert "Install the Antigravity CLI now" not in out
    assert "Sign in to AGY now" in out


def test_double_clicked_it_waits_at_the_end_so_the_result_can_be_read(box):
    box.has("agy")
    box.signed_in()
    rc, by_hand = box.run(answers="\n")
    assert rc == 0
    rc, from_setup = box.run("--from-setup")
    # pause's "Press any key" is in the Windows display language: count it, don't read it
    assert len(by_hand.strip().splitlines()) == len(from_setup.strip().splitlines()) + 1


def test_a_failed_download_is_not_fatal_and_says_what_to_do(box):
    box.has("powershell")
    rc, out = box.run("--from-update", answers="\n", FAKE_DL_FAILS="1")
    assert rc == 3
    assert "Couldn't download Google's installer" in out
    assert "irm https://antigravity.google/cli/install.ps1 | iex" in out   # the manual way
    assert "Claude mode works without it" in out
    assert box.result.read_text().split() == ["--from-update", "3", "install-failed"]
    assert len(box.ps_lines()) == 1                    # nothing ran after the failed download


def test_an_installer_that_fails_or_leaves_no_agy_is_recorded(box):
    box.has("powershell")
    rc, out = box.run("--from-update", answers="\n", FAKE_INSTALL_FAILS="1")
    assert rc == 3
    assert "exit code 1" in out
    assert box.result.read_text().split() == ["--from-update", "3", "install-failed"]
    box.result.unlink()
    rc, out = box.run("--from-setup", FAKE_INSTALL_NOOP="1")
    assert rc == 3
    assert "agy still isn't in" in out
    assert box.result.read_text().split() == ["--from-setup", "3", "install-failed"]


def test_no_powershell_says_so_and_is_recorded(box):
    rc, out = box.run("--from-setup")
    assert rc == 3
    assert "PowerShell isn't on this PC's PATH" in out
    assert box.result.read_text().split() == ["--from-setup", "3", "install-failed"]


def test_a_failed_sign_in_is_recorded(box):
    box.has("agy")
    rc, _ = box.run("--from-setup", answers="\n", FAKE_LOGIN_FAILS="1")
    assert rc == 2
    assert box.result.read_text().split() == ["--from-setup", "2", "login-failed"]


def test_a_no_is_not_a_failure_and_leaves_no_record(box):
    box.has("powershell")
    rc, out = box.run("--from-update", answers="n\n", OV_UPDATE_AUTO="1")
    assert rc == 3
    assert not box.result.exists()
    assert "didn't finish" not in out                 # nothing to hold the window for


def test_the_app_buttons_run_reads_its_own_exit_code_and_leaves_no_record(box):
    box.has("powershell")
    rc, _ = box.run("--from-app", answers="\n", FAKE_DL_FAILS="1")
    assert rc == 3
    assert not box.result.exists()


def test_a_finished_setup_clears_an_older_failure_record(box):
    box.result.parent.mkdir(parents=True)
    box.result.write_text("--from-update 3 install-failed\n")
    box.has("agy")
    box.signed_in()
    rc, _ = box.run("--from-app")
    assert rc == 0
    assert not box.result.exists()


def test_a_failure_holds_the_apps_update_window_open(box):
    """The app's Update button sets OV_UPDATE_AUTO and closes the window when update.cmd
    succeeds -- which it does, AGY or not. So a failed setup waits for a key itself."""
    box.has("powershell")
    rc, auto = box.run("--from-update", answers="\n", FAKE_DL_FAILS="1", OV_UPDATE_AUTO="1")
    assert rc == 3
    assert "AGY setup didn't finish" in auto
    rc, by_hand = box.run("--from-update", answers="\n", FAKE_DL_FAILS="1")
    assert "AGY setup didn't finish" not in by_hand   # update.cmd's own ending pauses there
    assert len(auto.strip().splitlines()) > len(by_hand.strip().splitlines())


def test_a_bang_in_the_messages_survives_delayed_expansion():
    """update.cmd calls this with delayed expansion ON; the script turns it off itself."""
    text = open(SCRIPT, encoding="ascii").read()
    assert "setlocal EnableExtensions DisableDelayedExpansion" in text


def test_setup_and_update_both_call_it():
    setup = open(os.path.join(ROOT, "setup.cmd"), encoding="ascii").read()
    update = open(os.path.join(ROOT, "update.cmd"), encoding="ascii").read()
    assert 'call "%~dp0install-agy.cmd" --from-setup' in setup
    assert 'call "%~dp0install-agy.cmd" --from-update' in update
    # after Codex's step in both, and before update's closing preflight
    assert setup.index("install-codex.cmd\" --from-setup") < setup.index("install-agy.cmd\" --from-setup")
    assert update.index("install-agy.cmd\" --from-update") < update.index('preflight.py" >nul')
    assert "agy login" in setup.split("Done. Before first launch", 1)[1]
