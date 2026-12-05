"""Install/uninstall the Claude Code hooks and the systemd user service."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

MARKER = "ccvb.hook"
# event -> run in background (never delays Claude Code)?
HOOK_EVENTS = {
    "SessionStart": True,
    "UserPromptSubmit": True,
    "Stop": True,
    "Notification": True,
    # Sync so it runs before the process exits; the hook itself takes ~50ms.
    "SessionEnd": False,
    # Sync: its output is the decision. Claude Code runs it alongside its own
    # dialog; the daemon answers at once unless you're away.
    "PermissionRequest": False,
}
HOOK_TIMEOUTS = {"PermissionRequest": 600}


def claude_settings_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    return Path(base) / "settings.json"


def hook_command(python: str | None = None) -> str:
    return f"{shlex.quote(python or sys.executable)} -m {MARKER}"


def _is_ours(h: dict) -> bool:
    return MARKER in str(h.get("command", ""))


def _load(path: Path) -> dict:
    if not path.exists():
        return {}
    text = path.read_text()
    if not text.strip():
        return {}
    try:
        data = json.loads(text)
    except ValueError as e:
        raise SystemExit(f"{path} is not valid JSON ({e}); fix it first, I won't overwrite it")
    if not isinstance(data, dict):
        raise SystemExit(f"{path} isn't a JSON object; fix it first")
    return data


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        backup = path.with_name(f"settings.json.ccvb-backup-{int(time.time())}")
        shutil.copy2(path, backup)
    tmp = path.with_suffix(".ccvb-tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(path)


def strip_hooks(data: dict) -> dict:
    hooks = data.get("hooks") or {}
    for event in list(hooks.keys()):
        groups = []
        for g in hooks[event] or []:
            inner = [h for h in (g.get("hooks") or []) if not _is_ours(h)]
            if inner:
                groups.append({**g, "hooks": inner})
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    return data


def add_hooks(data: dict, command: str) -> dict:
    data = strip_hooks(data)
    hooks = data.setdefault("hooks", {})
    for event, background in HOOK_EVENTS.items():
        entry = {"type": "command", "command": command, "timeout": HOOK_TIMEOUTS.get(event, 5)}
        if background:
            entry["async"] = True
        hooks.setdefault(event, []).append({"hooks": [entry]})
    return data


def installed(data: dict) -> list[str]:
    found = []
    for event, groups in (data.get("hooks") or {}).items():
        for g in groups or []:
            if any(_is_ours(h) for h in g.get("hooks") or []):
                found.append(event)
    return found


def install_hooks(path: Path | None = None, python: str | None = None) -> Path:
    path = path or claude_settings_path()
    data = add_hooks(_load(path), hook_command(python))
    _write(path, data)
    return path


def uninstall_hooks(path: Path | None = None) -> Path:
    path = path or claude_settings_path()
    if path.exists():
        _write(path, strip_hooks(_load(path)))
    return path


# ------------------------------------------------------------------ systemd
UNIT_NAME = "ccvb.service"


def unit_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return Path(base) / "systemd" / "user" / UNIT_NAME


def unit_text(python: str | None = None) -> str:
    py = python or sys.executable
    # Capture PATH so the service finds claude, tmux and tailscale like your shell does.
    path_env = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    return f"""[Unit]
Description=Claude Code Voice Bridge
After=network-online.target
Wants=network-online.target

[Service]
ExecStart={py} -m ccvb run
Restart=always
RestartSec=3
Environment=PYTHONUNBUFFERED=1
Environment="PATH={path_env}"
# Optional: ANTHROPIC_API_KEY=... (not needed if you ran `ant auth login`)
EnvironmentFile=-%h/.config/ccvb/env

[Install]
WantedBy=default.target
"""


def install_service(python: str | None = None) -> Path:
    p = unit_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(unit_text(python))
    _systemctl("daemon-reload")
    _systemctl("enable", "--now", UNIT_NAME)
    _systemctl("restart", UNIT_NAME)
    return p


def uninstall_service() -> None:
    _systemctl("disable", "--now", UNIT_NAME, check=False)
    try:
        unit_path().unlink()
    except OSError:
        pass
    _systemctl("daemon-reload", check=False)


def _systemctl(*args: str, check: bool = True) -> None:
    if not shutil.which("systemctl"):
        raise SystemExit("systemctl not found; run `ccvb run` under your own supervisor instead")
    r = subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise SystemExit(f"systemctl --user {' '.join(args)} failed: {(r.stderr or r.stdout).strip()}")
