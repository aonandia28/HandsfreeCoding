# Claude Code Voice Bridge

Steer your Claude Code sessions hands-free through AirPods while you're away from the desk.

When a session finishes a turn or needs you, your phone tells you what happened in a couple of spoken sentences. Then it listens. You talk it through with a relay agent that knows what just happened. It can push back, ask a question, or point out something you missed. When you've decided, it turns what you said into a clean instruction and sends it into **that same session** with full context. Repeat.

```
Claude Code (your PC)                      ccvb daemon (your PC)                  Bridge app (iPhone)
 session finishes a turn --hook-->  registry + relay agent (Claude API)  --wss over Tailscale-->  speaks it, opens mic
                                                                                                         |
 same session continues  <--tmux / claude --resume--  clean instruction  <--------  your spoken reply  <--
```

- **Works anywhere.** The phone reaches the PC over Tailscale. Nothing is exposed to the public internet.
- **Hands-free.** The app speaks each update, then listens automatically. You can also squeeze an AirPod stem or use a wake phrase to talk.
- **Same session, full context.** Replies continue the exact session. If it's open in a terminal inside tmux, the reply gets typed into that terminal.
- **Multiple sessions.** Every update starts with the project name. Replies go to the session you were just told about unless you name another one.
- **New sessions from your phone.** "Start a session in web and fix the flaky login test."
- **Permission prompts by voice.** "api wants to run npm install. Approve?" Answer yes, no, or "no, use pnpm instead".
- **Only pings you in away mode.** Away mode turns itself off when you type into a session at the desk.
- **Locked down.** Only your tailnet can reach it, every connection needs a pairing token, and the daemon binds to localhost only.
- **Never slows Claude Code down.** Hooks run in the background and give up after 300ms if the daemon is down. The permission hook runs alongside Claude Code's own dialog, so the terminal never waits on your phone.
- **Clear one-line errors.** "api: claude failed: session file is locked", spoken and shown. Never silence.

## Repo layout

| Path | What |
|---|---|
| `bridge/` | `ccvb`, the Python daemon, hooks and CLI. Runs as a systemd user service. |
| `ios/` | Bridge, the SwiftUI iPhone app. The Xcode project is generated with XcodeGen. |
| `.github/workflows/` | Daemon tests, plus an iOS build and TestFlight upload on GitHub's macOS runners. |

## Setup: PC (about 5 minutes)

Requirements: Linux, Python 3.11+, Claude Code, tmux (recommended), and Tailscale.

```bash
git clone https://github.com/aonandia28/HandsfreeCoding && cd HandsfreeCoding
pipx install './bridge[qr]'          # or: python3 -m venv ~/.ccvb && ~/.ccvb/bin/pip install './bridge[qr]'
ant auth login                       # Claude API access for the relay (or put ANTHROPIC_API_KEY=... in ~/.config/ccvb/env)
ccvb setup                           # writes config, installs hooks, installs + starts the service
ccvb doctor                          # everything should say ok (sends one tiny real relay request, about 1 cent)
```

No `ant` yet? Install it from the [CLI quickstart](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart) (Linux), or with Go: `go install github.com/anthropics/anthropic-cli/v2/cmd/ant@latest`. Or skip it and put an API key from [platform.claude.com/settings/keys](https://platform.claude.com/settings/keys) in `~/.config/ccvb/env` as `ANTHROPIC_API_KEY=...`.

The relay agent calls the Claude API (Claude Opus 5.5 at low effort, with server-side refusal fallbacks on). That usage is billed to the API account `ant auth login` signs into, separately from your Claude Code subscription. If Claude Code ever warns that its own `/login` is expiring, run `/login` in Claude Code right away. Otherwise it can quietly switch to this API sign-in and bill your Claude Code usage to the API account.

Then connect the phone:

```bash
sudo tailscale up                    # if not already
ccvb pair                            # sets up `tailscale serve` (tailnet-only HTTPS) and prints a QR code
```

In the Tailscale admin console, open **DNS** and turn on **MagicDNS** and **HTTPS certificates**. `tailscale serve` needs both.

## Setup: iPhone

You need the Bridge app on the phone. There are two ways to get it.

**Without a Mac (TestFlight via GitHub Actions)**, one-time setup:

1. Join the Apple Developer Program ($99/yr).
2. In [developer.apple.com](https://developer.apple.com/account/resources/identifiers/list), register an App ID such as `com.yourname.bridge`.
3. In [App Store Connect](https://appstoreconnect.apple.com), create a new app with that bundle ID. Then go to **Users and Access, Integrations, App Store Connect API**, create a key with the **Admin** role, and download the `.p8`. Note its Key ID and the Issuer ID.
4. In this GitHub repo, open **Settings, Secrets and variables, Actions** and add:
   - Secrets: `ASC_KEY_ID`, `ASC_ISSUER_ID`, `ASC_KEY_P8` (the file contents), and `APPLE_TEAM_ID` (from the Membership page).
   - Variable: `BUNDLE_ID` (for example `com.yourname.bridge`).
5. Under **Actions, iOS app, Run workflow**, tick "Upload a build to TestFlight".
6. In App Store Connect, add yourself as an internal tester under TestFlight. Install TestFlight on the iPhone and install Bridge from it.

The workflow builds an unsigned archive, then Xcode signs it with Apple's cloud-managed distribution certificate using your API key and uploads it. You never handle certificates or provisioning profiles, and no registered device is needed. If that fails, it retries with a development-signed archive, which needs one registered device (your iPhone's UDID under **Certificates, Identifiers & Profiles, Devices**). Every failure ends with one error annotation on the run saying what broke.

**With a Mac:** `brew install xcodegen && cd ios && xcodegen generate && open Bridge.xcodeproj`, select your team, and run it on the phone. A free Apple ID works too; the app then needs reinstalling from Xcode every 7 days.

On first launch, scan the `ccvb pair` QR code with the **Camera app** and tap "Open in Bridge". Allow the microphone and speech recognition. Keep Tailscale connected on the phone; its VPN On Demand setting helps.

## Daily use

1. Leaving the desk: open Bridge and tap **At the desk** so it switches to **Away mode on**. Pocket the phone. Or run `ccvb away on` on the PC, or say "I'm away" to the relay.
2. When a session finishes, you hear something like: *"api: added rate limiting to login, tests pass. Claude asks whether signup should get it too."* A rising tone means the mic is open.
3. Answer naturally: *"yes, and make the limit configurable."* The relay sends a clean instruction and confirms: *"Sent to api: ..."*. A falling tone means it heard nothing.
4. Permission prompts come to you too: *"api wants to run npm install lodash. Approve?"* Say *"yes"*, *"deny"*, or *"no, use pnpm instead"* (Claude Code gets that as its next step). The terminal's own dialog stays up the whole time, so if you're at the desk you can answer there and the phone question is dropped. No answer in about 10 minutes leaves it for the desk (headless runs: denied).
5. Back at the desk: type into any session and away mode switches off automatically. Or tap the card, or run `ccvb away off`.
6. If the PC is unreachable for 20 seconds while you're away, you hear *"Problem. Lost the PC"* and the reason, then *"Reconnected to the PC"* when it's back. Anything you said in the meantime is sent when it reconnects (if that's within two minutes), and updates you missed are read out.

Things you can say:

| Say | What happens |
|---|---|
| anything about the update | the relay talks it through, then sends to the session in focus |
| "tell web to ..." | routes to another session |
| "start a session in api and ..." | new session in `~/code/api` (folders under `project_roots`) |
| "what's the status" / "sessions" | quick rundown of all sessions |
| "what exactly did it say?" | the relay reads Claude's full last message |
| "direct: run the linter" | skips the relay and sends your words verbatim |
| "yes" / "approve" / "deny" | answers a permission prompt ("yes" and "no" only right after the question) |
| "no, use pnpm instead" | denies and tells Claude Code what to do instead |
| "repeat that" | re-reads the last update |
| "cancel" / "never mind" | does nothing |
| "I'm back" | away mode off |

AirPods squeeze-to-talk: in Settings, turn off **Let music and podcasts keep playing**. A squeeze interrupts the voice, starts listening, or ends your reply. A wake phrase ("hey bridge") is also available. It uses more battery.

A Telegram fallback channel is optional. Run `ccvb setup`, paste a bot token from @BotFather and your numeric user id, then talk to the bot by text. This is handy before the app is installed.

## Sessions open in a terminal

This is the case to watch: a session is still open in a terminal on the PC while you steer it from your phone.

- **Terminal inside tmux:** the bridge types your instruction into that pane. Same live process, nothing diverges, and you'll see it all when you sit back down. **Run Claude Code inside tmux** to get this.
- **Terminal not in tmux:** two processes writing to one session would fork its history silently. Instead, the bridge resumes a copy with `claude --resume <id> --fork-session`. The copy has full context and leaves the terminal untouched, and you're told it forked. Later replies go to the fork. You can change this in the config (`attached_policy`):
  - `takeover`: stops the terminal process, then continues the real session.
  - `refuse`: does nothing and says why.
- **Not open anywhere:** `claude -p --resume <id>`. Runs are queued, one at a time per session.

Runs the bridge starts use `permission_mode = "acceptEdits"` by default. Anything else that needs permission is asked on your phone while away mode is on. Without an answer it's denied, and the relay tells you what was blocked. Set it to `auto` or `bypassPermissions` in the config if you want more autonomy while away.

## Security model

- The daemon listens on `127.0.0.1` only. `tailscale serve` (not `funnel`) exposes it as HTTPS inside your tailnet.
- Every API and WebSocket call needs the 256-bit pairing token. The token is stored in the iOS Keychain and in `~/.config/ccvb/config.toml` (mode 600). Revoke it with `ccvb rotate-token`.
- The hook socket is a Unix socket with mode 600.
- New sessions can only start in folders under your configured `project_roots`.
- Approving a permission prompt from the phone is as powerful as approving it at the desk. It's behind the same token, and it only happens while away mode is on.
- The Telegram channel (optional) accepts messages from your numeric user id only. Telegram sees the message text.

## Troubleshooting

```bash
ccvb doctor                          # checks config, hooks, credentials, daemon, tailscale
ccvb status                          # sessions the bridge knows about, away mode
ccvb ping                            # sends a test message to the phone
journalctl --user -u ccvb -f         # daemon logs
ccvb say "what's going on"           # talk to the relay from the terminal
```

| You see / hear | Fix |
|---|---|
| "Can't find your PC. Is Tailscale on?" | Turn on Tailscale on the phone, and check the PC is up |
| "PC refused. Is ccvb running and `tailscale serve` set?" | `systemctl --user status ccvb`, then `ccvb pair` |
| "Token rejected" | Run `ccvb pair` and scan again |
| "relay has no Claude API credentials" | `ant auth login` on the PC, or set `ANTHROPIC_API_KEY` in `~/.config/ccvb/env`, then `systemctl --user restart ccvb` |
| "relay can't authenticate with the Claude API" | Key or sign-in is invalid or expired: `ant auth login` again, or replace the key |
| "... is open in a terminal (not tmux), continuing in a forked copy" | Expected. Run claude inside tmux to steer the live session instead |
| "... is stuck on a prompt in its terminal" | A prompt the phone can't answer: it appeared before away mode was on, or it isn't a permission prompt. Answer it at the desk |
| Permission prompts never reach the phone | Run `ccvb hooks install` again (older installs lack the PermissionRequest hook); `ccvb doctor` flags it |
| No updates at all | Check that away mode is on, then run `ccvb hooks status` |

Config lives in `~/.config/ccvb/config.toml`:

```toml
[server]
port = 8765

[relay]
model = "claude-opus-5-5"   # e.g. "claude-haiku-5-5" for faster, cheaper replies
effort = "low"

[claude]
permission_mode = "acceptEdits"
attached_policy = "fork"    # fork | takeover | refuse
project_roots = ["~/code", "~/projects"]

[telegram]
bot_token = ""
user_id = 0
```

## Known limits (v1)

- Verified against Claude Code 2.1.337 by driving the real CLI: hook payloads, typing into a live TUI in tmux (short and long instructions), answering its permission dialog from the bridge, headless permission answers, and `--resume`. If a Claude Code update breaks something, `journalctl --user -u ccvb -f` shows what the hooks send.
- Typing into tmux assumes Claude Code's normal input mode. With vim mode on and left in normal mode, typed text would be read as vim commands.

- The app keeps working in your pocket by holding an active audio session while away mode is on, with the orange mic dot showing. If iOS kills the app, updates queue on the PC and are read out when you reopen it. Push notifications for that case are on the roadmap.
- With "let music keep playing" on, the voice talks over your music rather than ducking it.

## Roadmap

- "Always allow" for a permission prompt from the phone
- APNs push to wake the app when iOS has killed it
- Phone-call mode (CallKit) for a real back-and-forth conversation
- Natural neural voices for replies
