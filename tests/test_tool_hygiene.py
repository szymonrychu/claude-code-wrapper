"""sessions.tool_hygiene: PreToolUse denies waiting in subagents and whole reads of big files."""

from __future__ import annotations

import json

import pytest
from test_router import Harness

from claude_code_wrapper.tool_hygiene import LARGE_READ_DENY_REASON, WAIT_DENY_REASON

pytestmark = pytest.mark.critical

BIG = "x" * 8001
HALF = "x" * 5000
SMALL = "x" * 100
LARGE_READ = LARGE_READ_DENY_REASON.format(max_bytes=8000)


def make(tmp_path, hygiene=None):
    h = Harness(tmp_path, sessions={"tool_hygiene": hygiene} if hygiene is not None else None)
    for name, text in [("big.txt", BIG), ("half.txt", HALF), ("small.txt", SMALL)]:
        (h.workdir / name).write_text(text)
    (h.workdir / "big.png").write_text(BIG)
    (h.workdir / "big.bin").write_bytes(b"\0" + BIG.encode())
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
    ("Bash", {"command": "timeout 5 nice -n 10 env A=1 /bin/sleep 1"}),
    ("Bash", {"command": "sudo sleep 1"}),
    ("Bash", {"command": "setsid sleep 1"}),
    ("Bash", {"command": "ionice -c3 sleep 1"}),
    ("Bash", {"command": "bash -lc 'ls; sleep 1'"}),
    ("Bash", {"command": "watch ls"}),
    ("Bash", {"command": "make & wait"}),
    ("Bash", {"command": "ls # note\nsleep 1"}),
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


@pytest.mark.parametrize(
    "command",
    [
        "grep sleep f",
        "echo 'while'",
        "echo do; ls",
        "cat > f <<'EOF'\nsleep 1\nwhile x; do y; done\nEOF\nls",
        "echo 'a\nsleep 1'",
        "ls # ; sleep 1",
        "kubectl wait --for=condition=Ready pod/x",
        "gh run watch 1",
    ],
)
async def test_wait_not_triggered_by_non_command_word(tmp_path, command):
    h = make(tmp_path)
    assert await call(h, "Bash", {"command": command}, agent_id="ag1") is None
    await h.router.close()


@pytest.mark.parametrize(
    ("tool", "tool_input", "denied"),
    [
        ("Bash", {"command": "cat big.txt"}, True),
        ("Bash", {"command": "cat big.txt | tee copy.txt | less"}, True),
        ("Bash", {"command": "cat -n -- big.txt"}, True),
        ("Bash", {"command": "cat half.txt half.txt"}, True),
        ("Bash", {"command": "cat small.txt"}, False),
        ("Bash", {"command": "cat big.txt | grep x"}, False),
        ("Bash", {"command": "cat big.txt > copy.txt"}, False),
        ("Bash", {"command": "cat missing.txt"}, False),
        ("Bash", {"command": "cat ."}, False),
        ("Bash", {"command": "cat big.bin"}, False),
        ("Read", {"file_path": "big.txt"}, True),
        ("Read", {"file_path": "big.txt", "limit": 100}, False),
        ("Read", {"file_path": "big.txt", "pages": "1-2"}, False),
        ("Read", {"file_path": "big.png"}, False),
        ("Read", {"file_path": "big.bin"}, False),
        ("Read", {"file_path": "small.txt"}, False),
        ("Read", {"file_path": "missing.txt"}, False),
    ],
)
@pytest.mark.parametrize("agent_id", [None, "ag1"])
async def test_large_read(tmp_path, tool, tool_input, denied, agent_id):
    h = make(tmp_path)
    reason = await call(h, tool, tool_input, agent_id=agent_id)
    assert reason == (LARGE_READ if denied else None)
    await h.router.close()


@pytest.mark.parametrize(
    ("tool", "tool_input"),
    [("Read", {"file_path": "big.txt"}), ("Bash", {"command": "cat big.txt"})],
)
async def test_large_file_that_cannot_be_read_is_allowed(tmp_path, tool, tool_input):
    h = make(tmp_path)
    (h.workdir / "big.txt").chmod(0)
    assert await call(h, tool, tool_input) is None
    await h.router.close()


async def test_hygiene_disabled_by_config(tmp_path):
    h = make(tmp_path, {"deny_wait": False, "read_max_bytes": None})
    assert await call(h, "Bash", {"command": "sleep 30"}, agent_id="ag1") is None
    assert await call(h, "Monitor", {"command": "tail -f log"}, agent_id="ag1") is None
    assert await call(h, "Bash", {"command": "cat big.txt"}, agent_id="ag1") is None
    assert await call(h, "Read", {"file_path": "big.txt"}) is None
    await h.router.close()
