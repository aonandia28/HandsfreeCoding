import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ccvb.config import Config  # noqa: E402
from ccvb.registry import Registry  # noqa: E402

FAKE = Path(__file__).with_name("fake_claude.py")


@pytest.fixture
def env(tmp_path, monkeypatch):
    os.chmod(FAKE, os.stat(FAKE).st_mode | stat.S_IEXEC)
    projects = tmp_path / "projects"
    for name in ("api", "web-app", "web-admin"):
        (projects / name).mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    log = tmp_path / "claude.log"
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(log))
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "ok")
    monkeypatch.setenv("CCVB_STATE_DIR", str(state))
    monkeypatch.setenv("CCVB_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CCVB_SOCKET", str(tmp_path / "ccvb.sock"))
    monkeypatch.setattr("ccvb.bridge.PERMISSION_NOTIFY_GRACE", 0.05)
    cfg = Config()
    cfg.claude.binary = str(FAKE)
    cfg.claude.project_roots = [str(projects)]
    cfg.server.token = "test-token"
    cfg.server.port = 0
    return SimpleNamespace(tmp=tmp_path, projects=projects, state=state, log=log, cfg=cfg,
                           registry=Registry(state / "state.json"))


def read_log(path: Path) -> list[dict]:
    import json
    if not path.exists():
        return []
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


@pytest.fixture
def fake_terminal():
    """A live process standing in for an interactive claude in a terminal."""
    procs = []

    def make():
        from ccvb.hook import _read_proc
        p = subprocess.Popen(["sleep", "60"])
        procs.append(p)
        info = _read_proc(p.pid)
        return p, info[1]

    yield make
    for p in procs:
        p.kill()
        p.wait()


# --------------------------------------------------------------- fake Claude API
def text_block(t):
    return SimpleNamespace(type="text", text=t)


def tool_block(name, inp, id="tu_1"):
    return SimpleNamespace(type="tool_use", name=name, input=inp, id=id)


def response(*blocks, stop=None):
    if stop is None:
        stop = "tool_use" if any(b.type == "tool_use" for b in blocks) else "end_turn"
    return SimpleNamespace(stop_reason=stop, content=list(blocks))


class FakeMessages:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    async def create(self, **kw):
        self.calls.append(kw)
        if not self.script:
            raise AssertionError("fake Claude API called more times than scripted")
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item(kw) if callable(item) else item


class FakeClient:
    def __init__(self, script):
        self.messages = FakeMessages(script)
        self.beta = SimpleNamespace(messages=self.messages)


@pytest.fixture
def fake_api():
    return FakeClient
