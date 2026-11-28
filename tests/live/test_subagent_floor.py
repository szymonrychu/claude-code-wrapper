"""The subagent context floor: what one general-purpose agent costs before it does any work.

Per lever (a file or setting that feeds the agent's first request) a session dispatches one
agent with `reply OK`; the floor is input + cache_creation + cache_read of the first subagent
`usage` event. Against the fake Messages API (scripts/live-claude.sh) input_tokens is a size
proxy of the request (about 4 bytes per token), so the table compares levers; absolute
numbers come from running the same tests against a real API. Each run appends one JSON row
to $FLOOR_OUT (when set) and prints it.
"""

from __future__ import annotations

import json
import os
import shlex
from typing import Any

import pytest

from .conftest import (
    SESSIONS_ROOT,
    WORKDIR_ROOT,
    Live,
    api_log,
    in_container,
    live_prompt,
    wait_for,
)

pytestmark = pytest.mark.live

GLOBAL_SENTINEL = "FLOOR-SENTINEL-GLOBAL"
PROJECT_SENTINEL = "FLOOR-SENTINEL-PROJECT"
RULE_SENTINEL = "FLOOR-SENTINEL-RULE"
#: Roughly 2 KB of filler per file so a dropped file is visible in the size proxy.
FILLER = "Keep answers short and use plain ASCII only. " * 45

OMIT_AGENT = "---\nname: floor-omit\ndescription: floor probe\nomitClaudeMd: true\n---\nreply OK\n"

#: lever -> (session env override, files kept, subagent_type)
LEVERS: dict[str, tuple[dict[str, str], set[str], str]] = {
    "baseline": ({}, {"global", "project", "rules"}, "general-purpose"),
    "no_global_claude_md": ({}, {"project", "rules"}, "general-purpose"),
    "no_project_claude_md": ({}, {"global", "rules"}, "general-purpose"),
    "empty_rules_dir": ({}, {"global", "project"}, "general-purpose"),
    "tool_search_on": (
        {"enable_tool_search": "true"},
        {"global", "project", "rules"},
        "general-purpose",
    ),
    "tool_search_off": (
        {"enable_tool_search": "false"},
        {"global", "project", "rules"},
        "general-purpose",
    ),
    "omit_claude_md": ({}, {"global", "project", "rules"}, "floor-omit"),
}


def _write(path: str, text: str) -> None:
    in_container(
        "sh",
        "-c",
        f"mkdir -p $(dirname {shlex.quote(path)}) && "
        f"printf %s {shlex.quote(text)} > {shlex.quote(path)}",
    )


def _sub_request(case: str) -> dict[str, Any]:
    found = [r for r in api_log() if r["case"] == case]
    assert found, f"no request of case {case}"
    return found[0]["body"]


@pytest.mark.parametrize("lever", list(LEVERS))
def test_subagent_floor(live: Live, lever: str) -> None:
    env, keep, agent_type = LEVERS[lever]
    name = f"floor-{lever}".replace("_", "-")
    if agent_type == "floor-omit":
        # Claude Code loads agent files at start, so the agent exists before the session does.
        _write(f"{WORKDIR_ROOT}/{name}/.claude/agents/floor-omit.md", OMIT_AGENT)
    session = live.create_session(
        name,
        **({"workdir": name} if agent_type == "floor-omit" else {}),
        **({"env": env} if env else {}),
    )
    sid, workdir = session["session_id"], session["workdir"]
    config = f"{SESSIONS_ROOT}/{sid}/config"
    try:
        if "global" in keep:
            _write(f"{config}/CLAUDE.md", f"{GLOBAL_SENTINEL}\n{FILLER}\n")
        if "project" in keep:
            _write(f"{workdir}/CLAUDE.md", f"{PROJECT_SENTINEL}\n{FILLER}\n")
        if "rules" in keep:
            _write(f"{config}/rules/floor.md", f"{RULE_SENTINEL}\n{FILLER}\n")
        live.clear(sid)
        case = f"floor-{lever}-{sid[-6:]}"
        turn = live.turn(
            sid,
            live_prompt(
                case,
                "Agent",
                {
                    "description": "floor probe",
                    "subagent_type": agent_type,
                    "prompt": f"LIVE-CASE:{case}-sub reply OK",
                },
            ),
        )
        assert turn["state"] == "completed", turn
        usage = wait_for(
            lambda: [e for e in live.events(sid, "usage") if e["data"].get("agent_id")],
            "the subagent usage event",
        )[0]["data"]
        floor = (
            usage["input_tokens"]
            + usage["cache_creation_input_tokens"]
            + usage["cache_read_input_tokens"]
        )
        request = _sub_request(f"{case}-sub")
        text = json.dumps(request)
        main = json.dumps(_sub_request(case))
        row = {
            "lever": lever,
            "floor_tokens": floor,
            "global_claude_md_in_main": GLOBAL_SENTINEL in main,
            "global_claude_md_in_agent": GLOBAL_SENTINEL in text,
            "project_claude_md_in_main": PROJECT_SENTINEL in main,
            "project_claude_md_in_agent": PROJECT_SENTINEL in text,
            "rules_in_agent": RULE_SENTINEL in text,
            "tool_search_in_agent": any(
                t.get("name") == "ToolSearch" for t in request.get("tools") or []
            ),
            "agent_tool_count": len(request.get("tools") or []),
        }
        print("FLOOR-ROW " + json.dumps(row))
        if out := os.environ.get("FLOOR_OUT"):
            with open(out, "a") as f:
                f.write(json.dumps(row) + "\n")
        assert floor > 0
        # Which context files reach the agent: the kept ones, except that omitClaudeMd drops
        # both CLAUDE.md files and the rules (binding note, 2.1.323).
        want = set() if agent_type == "floor-omit" else keep
        assert (GLOBAL_SENTINEL in text) == ("global" in want), row
        assert (PROJECT_SENTINEL in text) == ("project" in want), row
        assert (RULE_SENTINEL in text) == ("rules" in want), row
        # The main agent always sees the files that are in place; the agent's own copy is what
        # the levers are measured on (the rows record it, omitClaudeMd must drop the project one).
        assert row["project_claude_md_in_main"] == ("project" in keep), row
        if agent_type == "floor-omit":
            assert not row["project_claude_md_in_agent"], row
    finally:
        live.api.delete(f"/v1/sessions/{sid}")
