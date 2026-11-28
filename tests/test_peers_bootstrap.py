"""Peer session bootstrap: env, settings and CLAUDE.md per session (design D3, D4)."""

import json

import pytest

from claude_code_wrapper.bootstrap.instructions import write_instructions
from claude_code_wrapper.bootstrap.settings import PEERS_ALLOW, render_settings
from claude_code_wrapper.claude_env import ClaudeEnv
from claude_code_wrapper.config import Config, PromptsConfig
from claude_code_wrapper.session import build_env

RELAY = "/opt/ccw-hook"


def _env(**kw):
    base = {
        "service_env": {"PATH": "/usr/bin", "CLAUDE_CODE_HARBOR_KITE": "1"},
        "claude_env": ClaudeEnv(extra={"CLAUDE_CODE_HARBOR_KITE": "1"}),
        "config_dir": "/s/config",
        "gitconfig": "/s/gitconfig",
        "session_id": "ses_1",
        "internal_url": "http://127.0.0.1:8090",
        "hook_token": "tok",
        "gate_fail": "deny",
        "gate_timeout": 14.0,
        "permission_timeout": 1815.0,
        "mise_env": {},
        "passthrough": ["CLAUDE_CODE_HARBOR_KITE"],
    }
    base.update(kw)
    return build_env(**base)


def test_env_harbor_kite_off():
    assert _env(peers=True)["CLAUDE_CODE_HARBOR_KITE"] == "0"
    assert _env() == _env(peers=False)
    assert _env()["CLAUDE_CODE_HARBOR_KITE"] != "0"


def _settings(tmp_path, cfg=None, **kw):
    return render_settings(tmp_path, cfg or Config(), relay_command=RELAY, **kw)


def test_settings_deny_and_allow(tmp_path):
    doc = _settings(tmp_path, peers=True)
    perms = doc["permissions"]
    assert {"SendMessage", "ListAgents"} <= set(perms["deny"])
    assert set(PEERS_ALLOW) == {"mcp__ccw__peers", "mcp__ccw__send_message"}
    assert set(PEERS_ALLOW) <= set(perms["allow"])
    assert perms["deny"].count("SendMessage") == 1


def test_settings_peers_no_duplicates(tmp_path):
    cfg = Config.model_validate(
        {
            "claude": {
                "permissions": {
                    "allow": ["mcp__ccw__peers"],
                    "deny": ["SendMessage"],
                }
            }
        }
    )
    perms = _settings(tmp_path, cfg, peers=True)["permissions"]
    assert perms["deny"].count("SendMessage") == 1
    assert perms["deny"].count("ListAgents") == 1
    assert perms["allow"].count("mcp__ccw__peers") == 1
    assert perms["allow"].count("mcp__ccw__send_message") == 1


def test_settings_rerender_without_peers_removes_ccw_allow(tmp_path):
    _settings(tmp_path, peers=True)
    perms = _settings(tmp_path)["permissions"]
    assert not set(PEERS_ALLOW) & set(perms["allow"])
    assert "SendMessage" not in perms["deny"]


def test_settings_disabled_unchanged(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    render_settings(a, Config(), relay_command=RELAY)
    render_settings(b, Config(), relay_command=RELAY, peers=False)
    # the bypass write fence names the session config dir, which differs between a and b
    first = (a / "settings.json").read_text().replace(str(a), "<config>")
    second = (b / "settings.json").read_text().replace(str(b), "<config>")
    assert first == second
    assert "SendMessage" not in json.loads((a / "settings.json").read_text())["permissions"]["deny"]


def _prompts(**kw):
    return PromptsConfig.model_validate(kw)


def test_instructions_paragraph(tmp_path):
    write_instructions(tmp_path, _prompts(), peers=True)
    text = (tmp_path / "system-append.md").read_text()
    for needle in (
        "mcp__ccw__peers",
        "mcp__ccw__send_message",
        "<instance>/<session id>",
        "<agent-message from=",
        "msg_id=",
        "notify_when_idle",
        "<peer-idle-notice>",
        "<peer-delivery-failed>",
        "SendMessage",
        "ListAgents",
    ):
        assert needle in text


def test_instructions_peers_after_configured_parts(tmp_path):
    write_instructions(tmp_path, _prompts(system_append="BASE RULES"), peers=True)
    text = (tmp_path / "system-append.md").read_text()
    assert text.index("BASE RULES") < text.index("mcp__ccw__peers")


def test_no_append_file_without_text_or_peers(tmp_path):
    write_instructions(tmp_path, _prompts())
    assert not (tmp_path / "system-append.md").exists()


def test_system_append_only_without_peers(tmp_path):
    write_instructions(tmp_path, _prompts(system_append="BASE RULES"))
    assert (tmp_path / "system-append.md").read_text() == "BASE RULES"


def test_leader_rules_in_append_file_not_claude_md(tmp_path):
    rules = tmp_path / "rules-leader"
    rules.mkdir()
    (rules / "b.md").write_text("SECOND-RULE")
    (rules / "a.md").write_text("FIRST-RULE")
    (rules / "skip.txt").write_text("IGNORED")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    claude_md = tmp_path / "global.md"
    claude_md.write_text("GLOBAL-ONLY")
    write_instructions(
        cfg,
        _prompts(system_append="BASE", global_claude_md=str(claude_md)),
        leader_rules_dir=str(rules),
    )
    text = (cfg / "system-append.md").read_text()
    assert text.startswith("BASE")
    assert text.index("# a.md\nFIRST-RULE") < text.index("# b.md\nSECOND-RULE")
    assert "IGNORED" not in text
    claude_text = (cfg / "CLAUDE.md").read_text()
    assert "GLOBAL-ONLY" in claude_text
    assert "FIRST-RULE" not in claude_text
    assert "SECOND-RULE" not in claude_text
    assert not (cfg / "rules").exists()


def test_leader_rules_non_utf8_file_still_bootstraps(tmp_path):
    rules = tmp_path / "rules-leader"
    rules.mkdir()
    (rules / "a.md").write_bytes("caf\xe9 rule".encode("latin-1"))
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    write_instructions(cfg, _prompts(system_append="BASE"), leader_rules_dir=str(rules))
    assert "rule" in (cfg / "system-append.md").read_text()


@pytest.mark.parametrize("sub", ["missing", "empty"])
def test_leader_rules_dir_missing_or_empty_is_fine(tmp_path, sub):
    rules = tmp_path / sub
    if sub == "empty":
        rules.mkdir()
    write_instructions(tmp_path, _prompts(), leader_rules_dir=str(rules))
    assert not (tmp_path / "system-append.md").exists()


def test_global_claude_md_excludes_system_append(tmp_path):
    write_instructions(tmp_path, _prompts(system_append="SENTINEL-APPEND"), peers=True)
    assert not (tmp_path / "CLAUDE.md").exists()
    assert "SENTINEL-APPEND" in (tmp_path / "system-append.md").read_text()


def test_system_append_file_rewritten_on_relaunch(tmp_path):
    write_instructions(tmp_path, _prompts(system_append="BASE"), peers=True)
    assert "mcp__ccw__peers" in (tmp_path / "system-append.md").read_text()
    write_instructions(tmp_path, _prompts(system_append="BASE"), peers=False)
    assert (tmp_path / "system-append.md").read_text() == "BASE"
    write_instructions(tmp_path, _prompts(), peers=False)
    assert not (tmp_path / "system-append.md").exists()
