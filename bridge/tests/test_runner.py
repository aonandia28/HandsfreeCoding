import asyncio
import shutil
import subprocess
import time

import pytest

from ccvb.registry import Attachment, BUSY, IDLE, WAITING
from ccvb.runner import Runner, DeliveryError, parse_result
from conftest import read_log


class Collector:
    def __init__(self):
        self.results = []
        self.event = asyncio.Event()

    async def __call__(self, res):
        self.results.append(res)
        self.event.set()

    async def wait(self, n=1, timeout=10):
        t0 = time.time()
        while len(self.results) < n:
            self.event.clear()
            await asyncio.wait_for(self.event.wait(), timeout - (time.time() - t0))
        return self.results[n - 1]


@pytest.fixture
def runner(env):
    col = Collector()
    return Runner(env.cfg, env.registry, col), col


async def test_resume_detached_session(env, runner):
    r, col = runner
    s = env.registry.upsert("sess-1", cwd=str(env.projects / "api"))
    status = await r.deliver(s, "add rate limiting\nto signup")
    assert status == "sent to api"
    res = await col.wait()
    assert res.ok and res.session_id == "sess-1" and not res.forked
    assert res.text == "Done: add rate limiting\nto signup"
    call = read_log(env.log)[0]
    assert call["args"][:3] == ["-p", "--output-format", "json"]
    assert "--resume" in call["args"] and "sess-1" in call["args"]
    assert "--fork-session" not in call["args"]
    assert ["--permission-mode", "acceptEdits"] == call["args"][3:5]
    assert call["prompt"] == "add rate limiting\nto signup"  # via stdin, multi-line intact
    assert call["cwd"] == str(env.projects / "api")
    assert call["spawned"] == "1"
    assert s.status == IDLE


async def test_attached_terminal_without_tmux_forks(env, runner, fake_terminal):
    r, col = runner
    p, start = fake_terminal()
    s = env.registry.upsert("sess-2", cwd=str(env.projects / "api"))
    s.attached = Attachment(pid=p.pid, starttime=start)
    status = await r.deliver(s, "fix the test")
    assert "forked copy" in status
    res = await col.wait()
    assert res.ok and res.forked and res.session_id != "sess-2"
    assert "--fork-session" in read_log(env.log)[0]["args"]
    # The fork takes over the label; the original is marked superseded and follows to the fork.
    assert s.superseded_by == res.session_id
    fork = env.registry.get(res.session_id)
    assert fork.label == "api" and s.label.startswith("api@")
    assert env.registry.resolve("api").id == res.session_id
    assert p.poll() is None  # terminal untouched


async def test_attached_terminal_takeover(env, runner, fake_terminal):
    env.cfg.claude.attached_policy = "takeover"
    r, col = runner
    p, start = fake_terminal()
    s = env.registry.upsert("sess-3", cwd=str(env.projects / "api"))
    s.attached = Attachment(pid=p.pid, starttime=start)
    status = await r.deliver(s, "go")
    assert status == "sent to api"
    res = await col.wait()
    assert res.ok and res.session_id == "sess-3" and not res.forked
    p.wait(timeout=5)
    assert "--fork-session" not in read_log(env.log)[0]["args"]


async def test_attached_terminal_refuse(env, runner, fake_terminal):
    env.cfg.claude.attached_policy = "refuse"
    r, _ = runner
    p, start = fake_terminal()
    s = env.registry.upsert("sess-4", cwd=str(env.projects / "api"))
    s.attached = Attachment(pid=p.pid, starttime=start)
    with pytest.raises(DeliveryError, match="open in a terminal"):
        await r.deliver(s, "go")
    assert read_log(env.log) == []


@pytest.mark.skipif(not shutil.which("tmux"), reason="tmux not installed")
async def test_tmux_typing_into_live_terminal(env, runner, tmp_path):
    r, _ = runner
    sock = str(tmp_path / "tmux.sock")
    out = tmp_path / "typed.txt"
    subprocess.run(["tmux", "-S", sock, "new-session", "-d", "-x", "200", "-y", "50", f"cat > {out}"], check=True)
    try:
        pane = subprocess.run(["tmux", "-S", sock, "list-panes", "-F", "#{pane_id}"], capture_output=True,
                              text=True, check=True).stdout.strip()
        term = subprocess.Popen(["sleep", "60"])  # stands in for the claude pid
        from ccvb.hook import _read_proc
        s = env.registry.upsert("sess-5", cwd=str(env.projects / "api"))
        s.attached = Attachment(pid=term.pid, starttime=_read_proc(term.pid)[1], tmux_socket=sock, tmux_pane=pane)
        status = await r.deliver(s, "run the tests\nthen commit")
        assert status == "typed into api's terminal"
        assert s.status == BUSY
        for _ in range(50):
            if out.exists() and out.read_text().strip():
                break
            await asyncio.sleep(0.05)
        assert out.read_text().strip() == "run the tests then commit"
        assert read_log(env.log) == []  # no headless run
        s.status = WAITING
        with pytest.raises(DeliveryError, match="waiting on a prompt"):
            await r.deliver(s, "x")
        s.status = IDLE
        s.attached.tmux_pane = "%999"
        with pytest.raises(DeliveryError, match="pane %999 is gone"):
            await r.deliver(s, "x")
        term.kill()
    finally:
        subprocess.run(["tmux", "-S", sock, "kill-server"])


async def test_failures_are_one_line(env, runner, monkeypatch):
    r, col = runner
    s = env.registry.upsert("sess-6", cwd=str(env.projects / "api"))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "fail")
    await r.deliver(s, "x")
    res = await col.wait(1)
    assert not res.ok and res.error == "claude failed: Error: session file is locked"
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "error_result")
    await r.deliver(s, "x")
    res = await col.wait(2)
    assert not res.ok and "API Error: overloaded" in res.error and "\n" not in res.error
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "garbage")
    await r.deliver(s, "x")
    res = await col.wait(3)
    assert not res.ok and res.error == "claude failed: not json at all"


async def test_permission_denials_reported(env, runner, monkeypatch):
    r, col = runner
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "denied")
    s = env.registry.upsert("sess-7", cwd=str(env.projects / "api"))
    await r.deliver(s, "install deps")
    res = await col.wait()
    assert res.ok and res.denials == ["Bash: npm install left-pad"]


async def test_runs_on_same_session_are_serialized(env, runner, monkeypatch):
    r, col = runner
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "slow")
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP", "0.6")
    s = env.registry.upsert("sess-8", cwd=str(env.projects / "api"))
    first = await r.deliver(s, "one")
    await asyncio.sleep(0.2)
    second = await r.deliver(s, "two")
    assert first == "sent to api" and second.startswith("queued for api")
    await col.wait(2)
    prompts = [c["prompt"] for c in read_log(env.log)]
    assert prompts == ["one", "two"]


async def test_missing_binary_and_folder(env, runner):
    r, _ = runner
    s = env.registry.upsert("sess-9", cwd=str(env.projects / "gone"))
    with pytest.raises(DeliveryError, match="no longer exists"):
        await r.deliver(s, "x")
    env.cfg.claude.binary = "/nonexistent/claude"
    s2 = env.registry.upsert("sess-10", cwd=str(env.projects / "api"))
    with pytest.raises(DeliveryError, match="not found"):
        await r.deliver(s2, "x")


async def test_start_new_session_and_project_resolution(env, runner):
    r, col = runner
    assert r.resolve_project("api") == env.projects / "api"
    assert r.resolve_project("Web App") == env.projects / "web-app"
    assert r.resolve_project("admin") == env.projects / "web-admin"
    with pytest.raises(DeliveryError, match="several projects"):
        r.resolve_project("web")
    with pytest.raises(DeliveryError, match="no project called"):
        r.resolve_project("nope")
    with pytest.raises(DeliveryError, match="not a folder under"):
        r.resolve_project("/etc")
    status = await r.start_new("api", "write a README")
    assert status == "starting a new session in api"
    res = await col.wait()
    assert res.ok and res.new and res.session_id
    call = read_log(env.log)[0]
    assert "--resume" not in call["args"] and call["cwd"] == str(env.projects / "api")
    assert env.registry.get(res.session_id).label == "api"


def test_parse_result_handles_noise():
    assert parse_result('warn: x\n{"type":"result","result":"hi","session_id":"s"}\n')["result"] == "hi"
    assert parse_result("nothing") is None
