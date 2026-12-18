@echo off
rem Set up AGY mode (the titlebar's Claude | Codex | AGY switch): install the Antigravity CLI
rem (`agy`, Google's) if it is missing, and sign in to it.
rem
rem ONE script, three callers, so the three can't drift apart -- the same callers and modes
rem as install-codex.cmd:
rem   setup.cmd             --from-setup    a fresh install: installs, then offers sign-in.
rem   (double-clicked)      (no args)       the same, then waits so the result can be read.
rem   update.cmd --finish   --from-update   an update. An install older than AGY mode never
rem                                         got the CLI from setup. Asks before installing,
rem                                         and remembers a "no" so the next update doesn't
rem                                         ask again (the overlay's button still works).
rem   the overlay           --from-app      its "Set up AGY" button: the user already asked,
rem                                         so the CLI and the sign-in aren't asked about
rem                                         again; waits at the end only when something is
rem                                         left to read.
rem
rem Never fatal for a caller -- Claude mode doesn't need any of this. The exit code says how
rem far it got, and the overlay reads it:
rem   0 = agy installed and signed in   2 = installed, not signed in   3 = not installed
rem
rem A setup that was TRIED and didn't finish -- the install or the sign-in failed; a "no" is
rem not a failure -- is written to %LOCALAPPDATA%\claude-overlay\agy-setup-result as
rem "<mode> <exit code> <what failed>" (install-failed / login-failed) when setup or an
rem update ran it, and the overlay's next launch says so with a retry button. The pause at
rem the end has the same reason as install-codex.cmd's: the app's Update button closes this
rem window when the update succeeds, and a failed AGY setup doesn't fail the update.
rem
rem Installing is Google's own installer, install.ps1 from antigravity.google -- downloaded
rem to a temp file and run with -File, NOT piped into `iex`: the file that runs is the file
rem that downloaded, and a broken download is a clear error rather than half a script. That
rem installer checks the binary's SHA-512 against Google's release manifest, puts agy.exe in
rem %LOCALAPPDATA%\agy\bin (no admin) and adds that folder to the user PATH for NEW
rem consoles -- this one gets it below, before the first `where agy`.
rem
rem DisableDelayedExpansion because update.cmd calls this with delayed expansion ON, and
rem `call` shares the caller's setting: a lone "!" in the messages below would vanish.
rem goto-structured on purpose, like install-codex.cmd: no parenthesized blocks to expand a
rem variable at parse time, before the line that set it.
setlocal EnableExtensions DisableDelayedExpansion
set "MODE=%~1"
set "STATEDIR=%LOCALAPPDATA%\claude-overlay"
set "DECLINED=%STATEDIR%\agy-setup-declined"
set "RESULT=%STATEDIR%\agy-setup-result"
rem What failed, when something did: install-failed / login-failed. Stays empty for a
rem success and for a "no", so neither is reported later as a failure.
set "WHY="
rem Where Google's installer puts agy. A session started before the install (or this very
rem console, right after it) has a PATH without it.
set "PATH=%LOCALAPPDATA%\agy\bin;%PATH%"
echo.

where agy >nul 2>nul
if not errorlevel 1 goto found
if /i not "%MODE%"=="--from-update" goto install
if exist "%DECLINED%" goto skipped
echo [NOTE] New in this version: AGY mode -- switch the overlay to Google's Antigravity CLI
echo        (agy) from its titlebar, on your own Google sign-in. It needs the agy CLI, which
echo        isn't on this PC yet. Claude mode works the same either way.
set "ANS=Y"
set /p ANS="Install the Antigravity CLI now (Google's installer, no admin needed)? [Y/n] "
if /i "%ANS:~0,1%"=="n" goto decline

:install
echo [!] 'agy' CLI not found -- installing it for AGY mode (the Antigravity CLI, Google's
echo     official installer).
set "WHY=install-failed"
rem Bare `powershell`, not a full path: it is on every Windows PATH, and the test suite
rem stands in a fake for it.
where powershell >nul 2>nul
if errorlevel 1 goto nops
if not defined TEMP set "TEMP=%LOCALAPPDATA%\Temp"
set "AGYPS=%TEMP%\claude-overlay-agy-install-%RANDOM%.ps1"
echo     Downloading Google's installer (https://antigravity.google/cli/install.ps1) ...
rem The temp path goes in through the environment ($env:AGYPS), so no quoting of a path
rem with spaces or an & happens on this command line.
call powershell -NoProfile -ExecutionPolicy Bypass -Command "try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}; $ProgressPreference = 'SilentlyContinue'; Invoke-WebRequest -UseBasicParsing -Uri 'https://antigravity.google/cli/install.ps1' -OutFile $env:AGYPS"
if errorlevel 1 goto dlfail
if not exist "%AGYPS%" goto dlfail
echo     Running it ...
call powershell -NoProfile -ExecutionPolicy Bypass -File "%AGYPS%"
set "PSRC=%errorlevel%"
del "%AGYPS%" >nul 2>nul
where agy >nul 2>nul
if errorlevel 1 goto installfail
set "WHY="
echo [OK] agy CLI installed.
goto login

:nops
echo [!] PowerShell isn't on this PC's PATH, and Google's installer is a PowerShell script.
goto manual

:dlfail
del "%AGYPS%" >nul 2>nul
echo [!] Couldn't download Google's installer -- PowerShell's message above says why: no
echo     network, a proxy that blocks antigravity.google, or a security policy.
goto manual

:installfail
echo [!] Google's installer ran ^(exit code %PSRC%^) but agy still isn't in
echo     "%LOCALAPPDATA%\agy\bin" -- its messages above say why.
goto manual

:found
echo [OK] agy CLI found.

:login
call agy login --status >nul 2>nul
if not errorlevel 1 goto ready
if /i "%MODE%"=="--from-app" goto dologin
if /i "%MODE%"=="--from-update" if exist "%DECLINED%" goto notsigned
set "ANS=Y"
set /p ANS="Sign in to AGY now with 'agy login' (a browser opens)? [Y/n] "
if /i "%ANS:~0,1%"=="n" goto declinelogin
:dologin
set "WHY=login-failed"
call agy login
call agy login --status >nul 2>nul
if not errorlevel 1 goto ready

:notsigned
echo [NOTE] The agy CLI is installed but not signed in. Before you switch the overlay to
echo        AGY, run   agy login   once -- or click AGY in the titlebar, which offers it.
set "RC=2"
goto end

:ready
set "WHY="
echo [OK] agy is signed in -- click AGY in the overlay's titlebar to use it.
if exist "%DECLINED%" del "%DECLINED%" >nul 2>nul
set "RC=0"
goto end

:declinelogin
set "WHY="
if /i "%MODE%"=="--from-update" call :remember
goto notsigned

:decline
set "WHY="
if /i "%MODE%"=="--from-update" call :remember
:manual
echo [NOTE] Antigravity CLI not installed. Claude mode works without it. For AGY mode later,
echo        click AGY in the overlay's titlebar ^(it offers to set it up^), or double-click
echo        install-agy.cmd in the app folder, or in PowerShell run:
echo          irm https://antigravity.google/cli/install.ps1 ^| iex
echo          agy login
set "RC=3"
goto end

:skipped
echo [NOTE] AGY mode isn't set up ^(you skipped it before^). To set it up, click AGY in the
echo        overlay's titlebar, or run install-agy.cmd in the app folder.
set "RC=3"
goto end

:remember
if not exist "%STATEDIR%" mkdir "%STATEDIR%" >nul 2>nul
echo declined> "%DECLINED%"
exit /b 0

:record
rem "<mode> <exit code> <what failed>", read by the overlay at its next launch. Only setup's
rem and an update's runs: the app's button reads the exit code itself, and a double-click
rem pauses on the result. The redirection goes first so a trailing digit can't become a
rem handle number.
if /i not "%MODE%"=="--from-update" if /i not "%MODE%"=="--from-setup" exit /b 0
if not exist "%STATEDIR%" mkdir "%STATEDIR%" >nul 2>nul
> "%RESULT%" echo %MODE% %RC% %WHY%
exit /b 0

:end
rem Any finished setup clears an older failure record; a failed one writes a fresh one.
if "%RC%"=="0" if exist "%RESULT%" del "%RESULT%" >nul 2>nul
if defined WHY call :record
rem The app's Update button closes this window as soon as the update succeeds, and a failed
rem AGY setup doesn't fail the update -- so without this pause the reason printed above
rem vanished unread. Only when something was tried and failed: a "no" was the user's choice.
if not defined WHY goto endwait
if /i not "%MODE%"=="--from-update" goto endwait
if not defined OV_UPDATE_AUTO goto endwait
echo.
echo [NOTE] AGY setup didn't finish -- what went wrong is above. The update itself is done:
echo        press a key and the overlay restarts, where clicking AGY offers to try again.
pause
:endwait
rem The overlay's button opened this window and waits for it: keep the window up only when
rem it has something left to say. Double-clicked, it always waits: the window is all there
rem is. setup/update have their own endings.
if /i "%MODE%"=="--from-app" if not "%RC%"=="0" pause
if "%MODE%"=="" pause
endlocal & exit /b %RC%
