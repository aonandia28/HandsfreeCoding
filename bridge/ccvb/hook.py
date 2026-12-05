"""Claude Code hook entry point: `python -m ccvb.hook`.

Runs on every registered hook event. Reads the hook JSON from stdin, adds
process info (which claude process fired it, tmux pane), and hands it to the
daemon over a Unix socket. It never blocks Claude Code: hard 300ms socket
timeout, always exits 0, never prints.

One exception: PermissionRequest. Claude Code runs that hook alongside its own
permission dialog, so waiting here holds nothing up in a terminal (you can still
answer at the desk; whichever answer comes first wins). If you're away, the
daemon asks your phone and we print its decision. Otherwise the daemon answers
"no decision" at once and Claude Code carries on as if this hook didn't exist.

Stdlib only. Do not import anything heavy here.
"""

import json
import os
import socket
import sys

from ccvb import paths

TIMEOUT = 0.3
PERMISSION_WAIT = 600  # seconds; matches the hook timeout ccvb installs


def _read_proc(pid: int):
    """Return (ppid, starttime, comm, argv) for pid, or None."""
    try:
        with open(f"/proc/{pid}/stat", "rb") as f:
            stat = f.read().decode(errors="replace")
        # comm is in parens and may contain spaces/parens: split on last ')'
        rpar = stat.rindex(")")
        comm = stat[stat.index("(") + 1 : rpar]
        fields = stat[rpar + 2 :].split()
        ppid = int(fields[1])
        starttime = int(fields[19])
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            argv = [a.decode(errors="replace") for a in f.read().split(b"\0") if a]
        return ppid, starttime, comm, argv
    except (OSError, ValueError, IndexError):
        return None


def _is_claude(comm: str, argv: list) -> bool:
    if comm == "claude":
        return True
    for a in argv[:3]:
        base = os.path.basename(a)
        if base == "claude" or base.startswith("claude-code") or a.endswith("/claude-code/cli.js"):
            return True
        if "@anthropic-ai/claude-code" in a:
            return True
    return False


def find_claude_process(start_pid: int | None = None, max_depth: int = 8):
    """Walk up from our parent to find the claude process that ran this hook."""
    pid = start_pid or os.getppid()
    for _ in range(max_depth):
        if pid <= 1:
            return None
        info = _read_proc(pid)
        if info is None:
            return None
        ppid, starttime, comm, argv = info
        if _is_claude(comm, argv):
            headless = any(a in ("-p", "--print") for a in argv)
            return {"pid": pid, "starttime": starttime, "headless": headless}
        pid = ppid
    return None


def build_message(payload: dict) -> dict:
    tmux = os.environ.get("TMUX", "")
    return {
        "type": "hook",
        "event": payload,
        "proc": find_claude_process(),
        "tmux": {"socket": tmux.split(",")[0], "pane": os.environ.get("TMUX_PANE", "")} if tmux else None,
        "spawned": os.environ.get("CCVB_SPAWNED") == "1",
    }


def send(msg: dict, sock_path: str | None = None) -> bool:
    data = (json.dumps(msg) + "\n").encode()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT)
    try:
        s.connect(sock_path or str(paths.socket_path()))
        s.sendall(data)
        return True
    except OSError:
        return False
    finally:
        s.close()


def ask_permission(msg: dict, sock_path: str | None = None, wait: float = PERMISSION_WAIT):
    """Ask the daemon for your decision. Returns a Claude Code decision dict, or
    None for "no decision" (daemon down, you're not away, no answer in time)."""
    msg = dict(msg, type="permission")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(TIMEOUT)
    try:
        s.connect(sock_path or str(paths.socket_path()))
        s.sendall((json.dumps(msg) + "\n").encode())
        s.settimeout(wait)
        buf = b""
        while not buf.endswith(b"\n"):
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
        resp = json.loads(buf) if buf.strip() else {}
    except (OSError, ValueError):
        return None
    finally:
        s.close()
    if not isinstance(resp, dict):
        return None
    if resp.get("decision") == "allow":
        return {"behavior": "allow"}
    if resp.get("decision") == "deny":
        out = {"behavior": "deny"}
        if resp.get("message"):
            out["message"] = str(resp["message"])
        return out
    return None


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            return 0
        if payload.get("hook_event_name") == "PermissionRequest":
            decision = ask_permission(build_message(payload))
            if decision:
                sys.stdout.write(json.dumps({"hookSpecificOutput": {
                    "hookEventName": "PermissionRequest", "decision": decision}}))
                sys.stdout.flush()
            return 0
        send(build_message(payload))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
