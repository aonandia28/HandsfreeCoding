"""ccvb command line."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import urllib.parse
from pathlib import Path

from . import config as cfgmod, paths, install


def _ctl(cmd: str, **kw) -> dict:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(5)
    try:
        s.connect(str(paths.socket_path()))
        s.sendall((json.dumps({"type": "ctl", "cmd": cmd, **kw}) + "\n").encode())
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        return json.loads(buf or b"{}")
    except (OSError, ValueError):
        raise SystemExit("ccvb daemon isn't running. Start it: systemctl --user start ccvb (or: ccvb run)")
    finally:
        s.close()


def _load_cfg() -> cfgmod.Config:
    try:
        return cfgmod.load()
    except cfgmod.ConfigError as e:
        raise SystemExit(str(e))


def _ask(prompt: str, default: str = "") -> str:
    if not sys.stdin.isatty():
        return default
    v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    return v or default


def _yes(prompt: str, default: bool = True) -> bool:
    if not sys.stdin.isatty():
        return default
    v = input(f"{prompt} [{'Y/n' if default else 'y/N'}]: ").strip().lower()
    return default if not v else v.startswith("y")


# ------------------------------------------------------------------ commands
def cmd_run(args) -> None:
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from .daemon import run
    asyncio.run(run(_load_cfg()))


def cmd_setup(args) -> None:
    path = paths.config_file()
    cfg = _load_cfg()
    created_token = cfgmod.ensure_token(cfg)
    print(f"Config: {path}")
    roots = _ask("Project folders (comma separated)", ", ".join(cfg.claude.project_roots))
    cfg.claude.project_roots = [r.strip() for r in roots.split(",") if r.strip()]
    if not cfg.telegram.bot_token and _yes("Set up the Telegram fallback channel now?", False):
        cfg.telegram.bot_token = _ask("Bot token from @BotFather")
        uid = _ask("Your numeric Telegram user id (message @userinfobot to get it)")
        cfg.telegram.user_id = int(uid) if uid.isdigit() else 0
    cfgmod.save(cfg)
    if created_token:
        print("Generated a new pairing token.")
    if _yes("Install Claude Code hooks into ~/.claude/settings.json?"):
        p = install.install_hooks()
        print(f"Hooks installed in {p} (backup saved next to it).")
    if shutil.which("systemctl") and _yes("Install and start the background service (systemd --user)?"):
        p = install.install_service()
        print(f"Service installed: {p}")
        print("Tip: `loginctl enable-linger $USER` keeps it running when you're logged out.")
    print("\nNext: `ccvb doctor`, then `ccvb pair` to connect your phone.")


def cmd_hooks(args) -> None:
    if args.action == "install":
        print(f"Hooks installed in {install.install_hooks()}")
    elif args.action == "uninstall":
        print(f"Hooks removed from {install.uninstall_hooks()}")
    else:
        data = install._load(install.claude_settings_path())
        found = install.installed(data)
        print("Installed for: " + ", ".join(found) if found else "Not installed. Run: ccvb hooks install")


def cmd_service(args) -> None:
    if args.action == "install":
        print(f"Service installed and started: {install.install_service()}")
    else:
        install.uninstall_service()
        print("Service removed.")


def _tailscale_name() -> str:
    if not shutil.which("tailscale"):
        return ""
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5).stdout
        return (json.loads(out).get("Self", {}).get("DNSName") or "").rstrip(".")
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return ""


def _serve_configured(port: int) -> bool:
    try:
        out = subprocess.run(["tailscale", "serve", "status", "--json"], capture_output=True, text=True,
                             timeout=5).stdout
        return f"127.0.0.1:{port}" in out or f"localhost:{port}" in out
    except (OSError, subprocess.TimeoutExpired):
        return False


def cmd_pair(args) -> None:
    cfg = _load_cfg()
    if cfgmod.ensure_token(cfg):
        cfgmod.save(cfg)
    url = args.url
    if not url:
        name = _tailscale_name()
        if not name:
            raise SystemExit("Tailscale isn't running on this PC. Install it (tailscale.com/download), "
                             "run `sudo tailscale up`, then try again. Or pass --url.")
        url = f"https://{name}"
        if not _serve_configured(cfg.server.port):
            print(f"Tailscale isn't forwarding HTTPS to the bridge yet. This command fixes that:\n"
                  f"  tailscale serve --bg {cfg.server.port}\n"
                  f"(It's tailnet-only. It is NOT `tailscale funnel`, which would make it public.)")
            if _yes("Run it now?"):
                r = subprocess.run(["tailscale", "serve", "--bg", str(cfg.server.port)])
                if r.returncode != 0:
                    print("That failed. Run it yourself, possibly with sudo, or enable HTTPS certificates "
                          "in the Tailscale admin console (DNS page).")
    link = "ccvb://pair?" + urllib.parse.urlencode({"url": url, "token": cfg.server.token})
    print(f"\nServer: {url}\nToken:  {cfg.server.token}\n")
    try:
        import qrcode  # optional extra
        qr = qrcode.QRCode(border=1)
        qr.add_data(link)
        qr.print_ascii(invert=True)
        print("Scan this with the iPhone Camera app, then tap 'Open in Bridge'.")
    except ImportError:
        print(f"Pairing link (install `qrcode` to get a scannable QR):\n{link}")
    if cfg.telegram.bot_token:
        print("\nTelegram fallback is configured; message your bot /away to test.")


def cmd_away(args) -> None:
    on = args.state == "on"
    r = _ctl("away", on=on)
    print(f"Away mode {'on' if r.get('away') else 'off'}")


def cmd_status(args) -> None:
    r = _ctl("status")
    st = r.get("state", {})
    print(f"Away mode: {'on' if st.get('away') else 'off'}   Focus: {st.get('focus') or '-'}")
    print(r.get("text", ""))


def cmd_say(args) -> None:
    _ctl("say", text=" ".join(args.text))
    print("Sent to the relay. Watch your phone, or `journalctl --user -u ccvb -f`.")


def cmd_ping(args) -> None:
    _ctl("ping", text=" ".join(args.text) if args.text else "")
    print("Test message sent to connected channels.")


def cmd_rotate_token(args) -> None:
    cfg = _load_cfg()
    cfg.server.token = ""
    cfgmod.ensure_token(cfg)
    cfgmod.save(cfg)
    print("New token generated. Restart the service and re-pair: systemctl --user restart ccvb && ccvb pair")


def _check_api(cfg, client=None) -> tuple[bool, str, str]:
    """One real relay request with the exact production settings (about a cent), so
    'ok' means the relay will work and a bad setting shows up now, not on a walk."""
    import anthropic
    from .relay import Relay, _api_error_line

    async def go():
        relay = Relay(cfg.relay, {}, client=client)
        relay.messages = [{"role": "user", "content": (
            "[USER] (focus: none)\nThis is a setup check. Reply with just: ok\n\n[SESSIONS]\nNo sessions yet.")}]
        if client is not None:
            return await relay._create()
        async with anthropic.AsyncAnthropic(timeout=30, max_retries=1) as c:
            relay.client = c
            return await relay._create()

    try:
        asyncio.run(go())
        return True, f"relay works (Claude API, {cfg.relay.model}, effort {cfg.relay.effort})", ""
    except Exception as e:  # noqa: BLE001
        return False, "", _api_error_line(e)


def cmd_doctor(args) -> None:
    ok = True

    def check(cond: bool, good: str, bad: str, fatal: bool = True):
        nonlocal ok
        print(("  ok   " if cond else ("  FAIL " if fatal else "  warn ")) + (good if cond else bad))
        if not cond and fatal:
            ok = False

    print("ccvb doctor")
    try:
        cfg = cfgmod.load()
        check(True, f"config loads ({paths.config_file()})", "")
    except cfgmod.ConfigError as e:
        check(False, "", str(e))
        return
    check(bool(cfg.server.token), "pairing token set", "no pairing token: run ccvb setup")
    b = cfg.claude.binary
    check(bool(shutil.which(b) or os.access(b, os.X_OK)), f"claude found ({shutil.which(b) or b})",
          f"claude binary '{b}' not found on PATH")
    check(bool(shutil.which("tmux")), "tmux installed", "tmux not installed: terminal sessions can't be typed into, "
          "they'll be forked instead", fatal=False)
    roots = [r for r in cfg.project_roots() if r.is_dir()]
    check(bool(roots), "project roots: " + ", ".join(map(str, roots)),
          "none of claude.project_roots exist: starting new sessions from the phone won't work", fatal=False)
    data = install._load(install.claude_settings_path())
    found = install.installed(data)
    check(len(found) == len(install.HOOK_EVENTS), "Claude Code hooks installed",
          f"hooks missing ({', '.join(found) or 'none'} installed): run ccvb hooks install")
    check(*_check_api(cfg))
    try:
        _ctl("status")
        check(True, "daemon running", "")
    except SystemExit:
        check(False, "", "daemon not running: systemctl --user start ccvb")
    name = _tailscale_name()
    check(bool(name), f"tailscale up ({name})", "tailscale not running: phone can't reach the PC", fatal=False)
    if name:
        check(_serve_configured(cfg.server.port), "tailscale serve forwards to the bridge",
              f"tailscale serve not set: run `tailscale serve --bg {cfg.server.port}`", fatal=False)
    tg = bool(cfg.telegram.bot_token and cfg.telegram.user_id)
    print("  info Telegram fallback " + ("on" if tg else "off"))
    print("All good." if ok else "Fix the FAIL lines above.")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="ccvb", description="Claude Code Voice Bridge")
    sub = p.add_subparsers(dest="cmd", required=True)

    r = sub.add_parser("run", help="run the daemon in the foreground")
    r.add_argument("-v", "--verbose", action="store_true")
    r.set_defaults(fn=cmd_run)

    sub.add_parser("setup", help="interactive first-time setup").set_defaults(fn=cmd_setup)

    h = sub.add_parser("hooks", help="manage Claude Code hooks")
    h.add_argument("action", choices=["install", "uninstall", "status"])
    h.set_defaults(fn=cmd_hooks)

    s = sub.add_parser("service", help="manage the systemd user service")
    s.add_argument("action", choices=["install", "uninstall"])
    s.set_defaults(fn=cmd_service)

    pa = sub.add_parser("pair", help="show the QR code / token for the phone app")
    pa.add_argument("--url", help="override server URL (default: https://<this machine's tailscale name>)")
    pa.set_defaults(fn=cmd_pair)

    a = sub.add_parser("away", help="turn away mode on or off")
    a.add_argument("state", choices=["on", "off"])
    a.set_defaults(fn=cmd_away)

    sub.add_parser("status", help="show sessions and away mode").set_defaults(fn=cmd_status)

    sa = sub.add_parser("say", help="talk to the relay from the terminal (testing)")
    sa.add_argument("text", nargs="+")
    sa.set_defaults(fn=cmd_say)

    pi = sub.add_parser("ping", help="send a test message to the phone")
    pi.add_argument("text", nargs="*")
    pi.set_defaults(fn=cmd_ping)

    sub.add_parser("rotate-token", help="invalidate the phone pairing token").set_defaults(fn=cmd_rotate_token)
    sub.add_parser("doctor", help="check the setup").set_defaults(fn=cmd_doctor)

    args = p.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
