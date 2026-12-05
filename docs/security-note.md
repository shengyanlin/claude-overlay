# ⚠️ Permissions and security

[← Back to the README](../README.md)

The default `PERMISSION_MODE = "bypassPermissions"` makes this a **fully
autonomous agent**: Claude can edit files and run commands in `WORKING_DIR`
**without asking**, and it can see your screen. Combined with screen vision, that
also lets it **act on the app you have open** — e.g. edit the document or slide
deck on your screen via Windows/COM automation (AppleScript on a Mac), and (with autosave on) persist
those edits straight to the original file. That's the magic, but it also means it
can change important documents without a confirmation step — double-check before
you let it loose on anything you can't afford to lose. If you don't want that, open
the **⚙** menu and turn on **Read-only**: it switches the live session into `"plan"`
mode (Claude looks, reads, and answers — but edits and runs nothing), and while it's
on the overlay **denies every permission escalation the agent asks for** (including
`ExitPlanMode`), so read-only can't be talked out of; flip it back for full access.
(One nuance: the CLI refuses to elevate a session to `bypassPermissions` unless it was
*launched* in it — so when the overlay started read-only, flipping the toggle off lands
on `acceptEdits` instead, which the overlay's auto-approval makes effectively full
access; where the machine's policy forbids bypass, full access is auto mode (or `default`
where auto mode is forbidden or refused) and the toggle switches straight to it. Read-only
stays plain plan mode even after auto mode: the overlay turns off Claude Code's
`useAutoModeDuringPlan` for its session, so nothing is approved behind the toggle. The
in-chat notice always names the mode you actually got.)
To *start* locked on first launch, set `PERMISSION_MODE = "plan"` — after that the
toggle's last state is remembered per-machine, and a launch says so in-chat whenever
the remembered choice differs from the configured default. (`"acceptEdits"` / `"default"` are
of limited use here: a GUI with no terminal has nowhere to show a permission prompt,
so the overlay auto-answers them — see `worker._allow_tool`.)

**The one prompt the overlay does not answer for you:** on a machine whose policy turns on
Claude Code's sandbox (`managed-settings.json`: `sandbox.enabled`), a command that asks to
run *outside* that sandbox is never approved by the overlay. Where the policy turns
`bypassPermissions` off (and leaves auto mode on), full access is auto mode, so Claude
Code's safety model decides each such request itself (`config.full_access_mode`); the
overlay doesn't ask for a mode that `managed-settings.json` forbids. (It reads only that
file and its `managed-settings.d` drop-ins; a ban delivered another way — a managed
preferences profile, say — is still enforced by the CLI, which then runs in `default`.) Whenever the request does reach the
overlay — auto mode unavailable, or a prompting mode you chose — it is shown to you as a
card in the chat — the exact command, with **Allow** and **Deny**, and how much of it the
card doesn't show if it is long — and runs only if you allow it. (Where `bypassPermissions`
is allowed and in use, it approves every call, this one included, as it always has.) Each command is asked about on its own; there is no
session-wide allow, an unanswered card declines itself, and Read-only refuses the request
without showing a card. On a Mac this is how `open` and `osascript` (the app automation
above) get to run at all. See `worker._ask_unsandboxed`.

**One thing the overlay reads that it previously didn't:** to show your plan allowance
before you've sent anything, it reads the OAuth access token the `claude` CLI already
stores in `~/.claude/.credentials.json` (on macOS: in your login keychain, read with the
same `security` tool the CLI itself uses) and sends it, once a minute, in a single
`GET https://api.anthropic.com/api/oauth/usage` — the same endpoint the CLI's own
`/usage` screen reads. That token is never stored by the overlay, never written to the
debug log, and never sent anywhere but `api.anthropic.com`; the request is a GET, so it
can't spend, change or send anything, and no token is ever refreshed (that stays the
CLI's job). Accounts authenticating another way — API key, Bedrock, Vertex, a gateway —
are skipped entirely, and every failure just leaves the gauge as it was. It's all in
[`usage.py`](../usage.py), which is short and commented for exactly this reason.
