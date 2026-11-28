"""Agent frontmatter is honoured by real Claude Code: model, tools, maxTurns (A5), and the
CLAUDE_CODE_MAX_TURNS effect on an interactive main agent.

The probe agent is a project agent file written into the session workdir (the frontmatter
semantics match a plugin agent for these fields). `effort` is asserted from the request
(output_config.effort, present in 2.1.323). Subagent behaviour is read
from the subagent transcript on disk, never from what the agent says.
"""

from __future__ import annotations

import json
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

PROBE_AGENT = """---
name: fm-probe
description: frontmatter probe
model: haiku
effort: low
tools: [Read]
maxTurns: 2
---
You are a probe. Do what the prompt asks.
"""
READ = {"file_path": "/etc/hostname"}


def _transcripts(sid: str) -> list[dict[str, Any]]:
    """Every record of every subagent transcript of the session."""
    out = in_container(
        "sh",
        "-c",
        f"cat {SESSIONS_ROOT}/{sid}/config/projects/*/*/subagents/agent-*.jsonl",
        check=False,
    )
    records = []
    for line in out.stdout.splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:  # a line still being written
            continue
    return records


def test_agent_frontmatter_honoured(live: Live) -> None:
    _write_agent(f"{WORKDIR_ROOT}/fm-probe")  # agent files load at claude start
    session = live.create_session("fm-probe", workdir="fm-probe")
    sid = session["session_id"]
    try:
        live.clear(sid)
        sub = f"fm-sub-{sid[-6:]}"
        prompt = f"LIVE-CASE:{sub} LIVE-REPEAT:6 LIVE-TOOL:" + json.dumps(
            {"name": "Read", "input": READ}
        )
        turn = live.turn(
            sid,
            live_prompt(
                "fm",
                "Agent",
                {"description": "probe", "subagent_type": "fm-probe", "prompt": prompt},
            ),
        )
        assert turn["state"] == "completed", turn
        records = wait_for(
            lambda: [r for r in _transcripts(sid) if r.get("type") == "assistant"],
            "the subagent transcript",
        )
        assistant = records
        models = {r["message"]["model"] for r in assistant}
        assert models and all(m.startswith("claude-haiku") for m in models), models
        requests = [r["body"] for r in api_log() if r["case"] == sub]
        assert requests
        offered = {t.get("name") for t in requests[0].get("tools") or []}
        assert offered == {"Read"}, offered
        # One transcript record may be written per content block: count distinct messages.
        message_ids = {r["message"]["id"] for r in assistant}
        assert 1 <= len(message_ids) <= 2, message_ids
        assert requests[0].get("output_config", {}).get("effort") == "low"
    finally:
        live.api.delete(f"/v1/sessions/{sid}")


def _write_agent(workdir: str) -> None:
    in_container(
        "sh",
        "-c",
        f"mkdir -p {workdir}/.claude/agents && printf %s {shlex.quote(PROBE_AGENT)}"
        f" > {workdir}/.claude/agents/fm-probe.md",
    )


def test_max_turns_env_main_agent(live: Live) -> None:
    """Probe, observed on 2.1.323: CLAUDE_CODE_MAX_TURNS=3 does NOT cap an interactive main
    agent (a turn needing 5 tool calls completes all 5). A failure means the cap now applies
    and the orchestrator setting that relies on it needs a second look."""
    session = live.create_session("fm-max-turns", env={"claude_code_max_turns": 3})
    sid = session["session_id"]
    try:
        live.clear(sid)
        case = f"fm-main-{sid[-6:]}"
        prompt = f"LIVE-CASE:{case} LIVE-REPEAT:5 LIVE-TOOL:" + json.dumps(
            {"name": "Read", "input": READ}
        )
        turn = live.turn(sid, prompt)
        reads = [r for r in api_log() if r["case"] == case and r["reply"][0] == "tool"]
        assert turn["state"] == "completed", turn
        assert len(reads) == 5, len(reads)
    finally:
        live.api.delete(f"/v1/sessions/{sid}")
