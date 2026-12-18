#!/bin/bash
# Set up AGY mode (macOS): install Google's `agy` CLI and sign it in.
#
# install-codex.sh's twin for the switch's third agent - same modes, same exit codes,
# the same two marker files (agy-setup-*), because the overlay reads them the same way:
#
#   install-agy.sh                 run by hand: install, then offer to sign in.
#   install-agy.sh --from-setup    from setup.command.
#   install-agy.sh --from-update   from update.command: ASKS before installing, and a
#                                  "no" is remembered so later updates don't ask again.
#   install-agy.sh --from-app      the overlay's "Set up AGY" button: installs and
#                                  signs in without asking (the click was the answer).
#
#   exit 0  installed and signed in      exit 2  installed, not signed in
#   exit 3  not installed
#
#   <state>/agy-setup-declined     the user said no during an update.
#   <state>/agy-setup-result       "<mode> <exit code> <what failed>", left when a setup
#                                  that was TRIED didn't finish; the overlay says so at
#                                  its next launch.
#
# The install is the official one (https://antigravity.google/cli/install.sh) without its
# two changes to the Mac - it strips the quarantine flag and runs `agy install`, which
# edits the shell profiles. Here the download is checked against the manifest's SHA-512
# AND Google's code signature, then put in ~/.local/bin, which the overlay and these
# scripts already search. agy updates itself on every launch, so one that is there is
# never replaced.

OV_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$OV_REPO/mac-common.sh"
ov_path

MODE="$1"
DECLINED="$OV_STATE/agy-setup-declined"
RESULT="$OV_STATE/agy-setup-result"
AGY_DIR="$HOME/.local/bin"
MANIFESTS="https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests"
GOOGLE_TEAM="EQHXZ8M8AV"               # Developer ID Application: Google LLC
WHY=""
RC=3

remember() { mkdir -p "$OV_STATE" 2>/dev/null; echo declined > "$DECLINED"; }

finish() {
  [ "$RC" = "0" ] && rm -f "$RESULT" 2>/dev/null
  if [ -n "$WHY" ]; then
    case "$MODE" in
      --from-update|--from-setup)
        mkdir -p "$OV_STATE" 2>/dev/null
        echo "$MODE $RC $WHY" > "$RESULT" ;;
    esac
    if [ "$MODE" = "--from-update" ] && [ -n "$OV_UPDATE_AUTO" ]; then
      # As in install-codex.sh: an automatic update's window closes by itself on success,
      # so a failed setup inside it holds the window, or the reason scrolls away unread.
      echo
      echo "[NOTE] AGY setup didn't finish -- what went wrong is above. The update itself"
      echo "       is done: press Return and the overlay restarts, where clicking AGY"
      echo "       offers to try again."
      ov_pause "Press Return to continue... "
    fi
  fi
  if [ "$MODE" = "--from-app" ] && [ "$RC" != "0" ]; then ov_pause; fi
  [ -z "$MODE" ] && ov_pause
  exit "$RC"
}

manual() {
  echo "[NOTE] agy CLI not installed. Claude mode works without it. For AGY mode later,"
  echo "       click AGY in the overlay's titlebar (it offers to set it up), or run:"
  echo "         curl -fsSL https://antigravity.google/cli/install.sh | bash"
  echo "         agy login"
  RC=3; finish
}

not_signed() {
  # ~/.local/bin is on the overlay's PATH, not necessarily on a new Terminal's: name the file.
  local run="agy"
  [ "$(command -v agy)" = "$AGY_DIR/agy" ] && run="~/.local/bin/agy"
  echo "[NOTE] The agy CLI is installed but not signed in. Before you switch the overlay to"
  echo "       AGY, run   $run login   once in Terminal -- or click AGY in the titlebar,"
  echo "       which offers it."
  RC=2; finish
}

signed_in() {
  local out
  if out="$(agy login --status 2>&1)"; then
    WHY=""
    echo "[OK] agy is signed in -- click AGY in the overlay's titlebar to use it."
    rm -f "$DECLINED" 2>/dev/null
    RC=0; finish
  fi
  case "$out" in
    *"could not verify"*)                # offline: agy can't check its login - not a sign-out
      echo "[NOTE] agy couldn't reach Google to check its sign-in (offline?). Nothing to do"
      echo "       now; if it isn't signed in, the overlay says so when you switch to AGY."
      WHY=""; RC=2; finish ;;
  esac
  return 1
}

# One string from the (flat) manifest: read as JSON by the overlay's Python, or with the
# official installer's own sed when there is none.
manifest_field() {                     # $1 = the manifest file, $2 = the key
  local py="${OV_PYTHON:-$OV_PY}"
  if [ -x "$py" ]; then
    "$py" -I -c 'import json, sys
v = json.load(open(sys.argv[1])).get(sys.argv[2])
print(v if isinstance(v, str) else "")' "$1" "$2" 2>/dev/null
  else
    sed -n 's/.*"'"$2"'"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$1" | head -1
  fi
}

install_agy() {
  local plat tmp url want got version bin
  case "$(uname -m)" in
    arm64|aarch64) plat="darwin_arm64" ;; x86_64) plat="darwin_amd64" ;; *) return 1 ;;
  esac
  tmp="$(mktemp -d)" || return 1
  curl -fsSL -o "$tmp/manifest.json" "$MANIFESTS/$plat.json" || { rm -rf "$tmp"; return 1; }
  url="$(manifest_field "$tmp/manifest.json" url)"
  want="$(manifest_field "$tmp/manifest.json" sha512)"
  version="$(manifest_field "$tmp/manifest.json" version)"
  if [ -z "$url" ] || [ -z "$want" ]; then
    echo "    Google's manifest names no download or no checksum - not installing."
    rm -rf "$tmp"; return 1
  fi
  case "$url" in                       # https only - and never something curl reads as an option
    https://*) ;;
    *) echo "    Google's manifest names a download that isn't https - not installing."
       rm -rf "$tmp"; return 1 ;;
  esac
  echo "    Downloading agy $version (about 300 MB) ..."
  curl -fL --proto '=https' --proto-redir '=https' --progress-bar -o "$tmp/download" \
       --url "$url" || { rm -rf "$tmp"; return 1; }
  got="$(shasum -a 512 "$tmp/download" | cut -d' ' -f1)"
  if [ "$want" != "$got" ]; then
    echo "    The download doesn't match the manifest's checksum - not using it."
    rm -rf "$tmp"; return 1
  fi
  bin="$tmp/download"
  case "$url" in
    *.tar.gz*)
      tar -xzf "$tmp/download" -C "$tmp" antigravity 2>/dev/null \
        || { echo "    The download has no agy in it - not using it."; rm -rf "$tmp"; return 1; }
      bin="$tmp/antigravity" ;;
  esac
  # Valid, issued by Apple, and to Google's team - not just a signature that names it.
  if ! codesign --verify --strict \
       -R "=anchor apple generic and certificate leaf[subject.OU] = \"$GOOGLE_TEAM\"" "$bin"; then
    echo "    The download isn't signed by Google (Developer ID $GOOGLE_TEAM) - not using it."
    rm -rf "$tmp"; return 1
  fi
  mkdir -p "$AGY_DIR" && install -m 755 "$bin" "$AGY_DIR/agy"
  local rc=$?
  rm -rf "$tmp"
  return $rc
}

echo
if command -v agy >/dev/null 2>&1; then
  echo "[OK] agy CLI found."
else
  if [ "$MODE" = "--from-update" ]; then
    if [ -e "$DECLINED" ]; then
      echo "[NOTE] AGY mode isn't set up (you skipped it before). To set it up, click"
      echo "       AGY in the overlay's titlebar, or run install-agy.sh in the app folder."
      RC=3; finish
    fi
    echo "[NOTE] New in this version: AGY mode -- a third agent on the overlay's"
    echo "       titlebar switch, Google's AGY CLI. It needs the agy CLI, which isn't"
    echo "       on this Mac yet. Claude mode works the same either way."
    if ! ov_ask "Install the agy CLI now (about 300 MB, from Google)?" 1; then
      remember; manual
    fi
  fi
  # Setup asks too: unlike Codex's few MB, this is a 300 MB download for an optional mode.
  # (No terminal to ask = install, as setup always did.)
  if [ "$MODE" = "--from-setup" ] \
     && ! ov_ask "Install the agy CLI for AGY mode now (about 300 MB, from Google)?" 0; then
    manual
  fi
  echo "[!] 'agy' CLI not found -- installing it for AGY mode."
  WHY="install-failed"
  if ! install_agy || ! command -v agy >/dev/null 2>&1; then
    echo "[!] The agy CLI couldn't be installed -- the reason is above. A certificate error"
    echo "    on a network that inspects HTTPS: ask IT for this network's root certificate."
    manual
  fi
  WHY=""
  echo "[OK] agy CLI installed in $AGY_DIR."
fi

# ── sign in ──
signed_in
if [ "$MODE" != "--from-app" ]; then
  if [ "$MODE" = "--from-update" ] && [ -e "$DECLINED" ]; then
    not_signed
  fi
  if ! ov_ask "Sign in to agy now with 'agy login' (a browser opens)?" 1; then
    WHY=""
    [ "$MODE" = "--from-update" ] && remember
    not_signed
  fi
fi
WHY="login-failed"
agy login
signed_in
not_signed
