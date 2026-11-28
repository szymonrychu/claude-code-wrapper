"""sessions.subagent_guard: PreToolUse denies waiting in subagents and whole reads of big files."""

from __future__ import annotations

import json

import pytest
from test_router import Harness

from claude_code_wrapper.guards import WAIT_DENY_REASON

pytestmark = pytest.mark.critical

BIG = "x" * 8001
SMALL = "x" * 100


def make(tmp_path, guard=None):
    h = Harness(tmp_path, sessions={"subagent_guard": guard} if guard is not None else None)
    (h.workdir / "big.txt").write_text(BIG)
    (h.workdir / "small.txt").write_text(SMALL)
    return h


async def call(h, tool, tool_input, agent_id=None):
    payload = {"tool_use_id": "t1", "tool_name": tool, "tool_input": tool_input}
    payload["cwd"] = str(h.workdir)
    if agent_id is not None:
        payload["agent_id"] = agent_id
    r = await h.router.handle_claude_hook("PreToolUse", payload)
    if not r["stdout"]:
        return None
    out = json.loads(r["stdout"])["hookSpecificOutput"]
    return out["permissionDecisionReason"] if out.get("permissionDecision") == "deny" else None


WAITS = [
    ("Bash", {"command": "sleep 30"}),
    ("Bash", {"command": "until curl x; do sleep 1; done"}),
    ("Bash", {"command": "while true; do x; done"}),
    ("Bash", {"command": "cat f | while read l; do echo $l; done"}),
    ("Bash", {"command": "make build", "run_in_background": True}),
    ("Monitor", {"command": "tail -f log"}),
]


@pytest.mark.parametrize(("tool", "tool_input"), WAITS)
async def test_wait_denied_in_subagent(tmp_path, tool, tool_input):
    h = make(tmp_path)
    assert await call(h, tool, tool_input, agent_id="ag1") == WAIT_DENY_REASON
    (ev,) = h.events("tool_denied")
    assert ev.data["agent_id"] == "ag1" and ev.data["reason"] == WAIT_DENY_REASON
    await h.router.close()


@pytest.mark.parametrize(("tool", "tool_input"), WAITS)
async def test_wait_allowed_for_main_agent(tmp_path, tool, tool_input):
    h = make(tmp_path)
    assert await call(h, tool, tool_input) is None
    await h.router.close()


@pytest.mark.parametrize("command", ["grep sleep f", "echo 'while'", "echo do; ls"])
async def test_wait_not_triggered_by_word_in_string(tmp_path, command):
    h = make(tmp_path)
    assert await call(h, "Bash", {"command": command}, agent_id="ag1") is None
    await h.router.close()


@pytest.mark.parametrize(
    ("tool", "tool_input", "denied"),
    [
        ("Bash", {"command": "cat big.txt"}, True),
        ("Bash", {"command": "cat big.txt | grep x"}, True),
        ("Bash", {"command": "cat small.txt"}, False),
        ("Bash", {"command": "cat big.txt | head"}, False),
        ("Bash", {"command": "cat big.txt | tail -n 5"}, False),
        ("Bash", {"command": "cat big.txt | sed -n 1,5p"}, False),
        ("Bash", {"command": "cat big.txt > copy.txt"}, False),
        ("Bash", {"command": "cat missing.txt"}, False),
        ("Bash", {"command": "cat ."}, False),
        ("Read", {"file_path": "big.txt"}, True),
        ("Read", {"file_path": "big.txt", "limit": 100}, False),
        ("Read", {"file_path": "small.txt"}, False),
        ("Read", {"file_path": "missing.txt"}, False),
    ],
)
@pytest.mark.parametrize("agent_id", [None, "ag1"])
async def test_large_read(tmp_path, tool, tool_input, denied, agent_id):
    h = make(tmp_path)
    reason = await call(h, tool, tool_input, agent_id=agent_id)
    if denied:
        assert "offset/limit" in reason and "sed -n" in reason
    else:
        assert reason is None
    await h.router.close()


async def test_guard_disabled_by_config(tmp_path):
    h = make(tmp_path, {"deny_wait": False, "cat_max_chars": None})
    assert await call(h, "Bash", {"command": "sleep 30"}, agent_id="ag1") is None
    assert await call(h, "Monitor", {"command": "tail -f log"}, agent_id="ag1") is None
    assert await call(h, "Bash", {"command": "cat big.txt"}, agent_id="ag1") is None
    assert await call(h, "Read", {"file_path": "big.txt"}) is None
    await h.router.close()
