"""Render CLAUDE.md and copy extra config files into the session config dir."""

import shutil
from pathlib import Path, PurePosixPath

from claude_code_wrapper.config import ClaudeConfig, PromptsConfig

from .claude_json import atomic_write
from .errors import BootstrapError

MARKER = "<!-- written by claude-code-wrapper -->"

PEERS_INSTRUCTIONS = """\
## Messaging other agents

You can message the main agents of other ccw sessions, possibly in other containers.
List them with `mcp__ccw__peers`. Send with `mcp__ccw__send_message` to an address of the form
`<instance>/<session id>`. A message from a peer arrives framed in
`<agent-message from="..." msg_id="...">`, as a new turn or, while you are working, within your
current turn. `lane` picks how yours arrives at a busy peer: `regular` (default) reaches it as
soon as it can without interrupting, `interrupt` makes it take yours now (use rarely), `idle`
waits for its next tool boundary.
Reply with `mcp__ccw__send_message` to its `from` only when a reply is needed; do not send
acknowledgements. Pass `notify_when_idle: true` to get
a `<peer-idle-notice>` when the peer has finished; a `<peer-delivery-failed>` notice means the
message was rejected or dropped. Never use SendMessage or ListAgents."""


SYSTEM_APPEND_FILE = "system-append.md"


def _write_or_remove(target: Path, text: str, *, marker: bool) -> Path | None:
    if text:
        atomic_write(target, (MARKER + "\n" + text) if marker else text, mode=0o644)
        return target
    if target.is_file() and (not marker or target.read_text(encoding="utf-8").startswith(MARKER)):
        target.unlink()
    return None


def _leader_rules(rules_dir: str) -> str:
    """Concatenate the `*.md` files of the leader rules dir; missing or empty gives ''."""
    if not rules_dir:
        return ""
    root = Path(rules_dir)
    try:
        files = sorted(p for p in root.glob("*.md") if p.is_file())
        parts = []
        for p in files:
            body = p.read_text(encoding="utf-8", errors="replace").rstrip()
            parts.append(f"# {p.name}\n{body}")
    except OSError:
        return ""
    return "\n\n".join(parts)


def write_instructions(
    config_dir: str | Path,
    prompts_cfg: PromptsConfig,
    peers: bool = False,
    leader_rules_dir: str = "",
) -> Path | None:
    """Write `CLAUDE.md` (global file only) and `system-append.md` (system_append + peers text).

    `system-append.md` is passed to claude with `--append-system-prompt-file`; it is rewritten
    on every launch and removed when empty. Leader rules (`*.md` in `leader_rules_dir`) are
    appended to it, never to CLAUDE.md. Returns the CLAUDE.md path, or None when absent.
    """
    root = Path(config_dir)
    global_text = ""
    if prompts_cfg.global_claude_md:
        source = Path(prompts_cfg.global_claude_md)
        try:
            global_text = source.read_text(encoding="utf-8")
        except OSError as exc:
            raise BootstrapError(f"cannot read global_claude_md {source}: {exc}") from exc
    leader = _leader_rules(leader_rules_dir)
    append = [
        p for p in (prompts_cfg.system_append, PEERS_INSTRUCTIONS if peers else "", leader) if p
    ]
    _write_or_remove(root / SYSTEM_APPEND_FILE, "\n\n".join(append), marker=False)
    return _write_or_remove(root / "CLAUDE.md", global_text, marker=True)


def copy_config_files(config_dir: str | Path, claude_cfg: ClaudeConfig) -> None:
    root = Path(config_dir).resolve()
    for item in claude_cfg.config_files:
        if PurePosixPath(item.target).is_absolute() or Path(item.target).is_absolute():
            raise BootstrapError(f"config_files target must be relative: {item.target}")
        dest = (root / item.target).resolve()
        if not dest.is_relative_to(root) or dest == root:
            raise BootstrapError(f"config_files target escapes config dir: {item.target}")
        source = Path(item.source)
        if not source.exists():
            raise BootstrapError(f"config_files source not found: {item.source}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if source.is_dir():
            shutil.copytree(source, dest, dirs_exist_ok=True)
        else:
            shutil.copyfile(source, dest)
