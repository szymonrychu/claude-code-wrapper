"""Tool hygiene (sessions.tool_hygiene): pure PreToolUse checks.

Each check returns a deny reason or None. Anything it cannot parse, stat or read fails open.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

WAIT_DENY_REASON = "Subagents do not wait: return your result now; the leader owns waiting."
LARGE_READ_DENY_REASON = (
    "This read is over {max_bytes} bytes; read only the part you need: "
    "pass Read a `limit` (offset optional), or use Bash `sed -n a,bp <file>`."
)

_OPERATOR_CHARS = "();<>|&\n"
#: Words after which the next word is a command word again.
_COMMAND_START = {"do", "then", "else", "elif", "if", "while", "until", "{", "!", "time"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_WAITS = {"sleep", "watch", "wait"}
#: Prefixes that run the next word as the command; their flags, VAR=x and durations are skipped.
_WRAPPERS = {
    *("timeout", "nohup", "env", "command", "exec", "nice", "stdbuf", "xargs"),
    *("sudo", "setsid", "ionice"),
}
_WRAPPER_ARG = re.compile(r"-.*|[A-Za-z_][A-Za-z0-9_]*=.*|\d+(\.\d+)?[smhd]?", re.S)
_SHELLS = {"bash", "sh"}
#: A cat piped only into these still dumps the whole file.
_PASS_THROUGH = {"cat", "less", "more", "tee"}
#: Read renders these itself (images, PDFs, notebooks): not a text read.
_NOT_TEXT = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".pdf", ".ipynb"}
_SNIFF_BYTES = 4096
_HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
#: Quoted text or an escape (kept), else an unquoted `#` at word start up to the newline (dropped).
_COMMENT = re.compile(r"""('[^']*'|"(?:\\.|[^"\\])*"|\\.)|(?<![^\s();<>|&])#[^\n]*""", re.S)


def _strip_heredocs(command: str) -> str:
    """Drop heredoc bodies (data, not commands) up to their terminator line."""
    kept: list[str] = []
    pending: list[tuple[str, bool]] = []
    for line in command.split("\n"):
        if pending:
            word, tabs = pending[0]
            if (line.lstrip("\t") if tabs else line) == word:
                pending.pop(0)
            continue
        kept.append(line)
        pending = [(m.group(3), bool(m.group(1))) for m in _HEREDOC.finditer(line)]
    return "\n".join(kept)


def _tokens(command: str) -> list[str]:
    """Shell-ish tokens: words with quotes removed, operators (newline included) as tokens."""
    text = _COMMENT.sub(lambda m: m.group(1) or "", _strip_heredocs(command))
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_OPERATOR_CHARS)
    lexer.commenters = ""
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return list(lexer)


def bash_tokens(tool_input: Mapping[str, Any]) -> list[str] | None:
    """The Bash `command` tokenised once for every check; None when absent or unparsable."""
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    try:
        return _tokens(command)
    except ValueError:
        return None


def _is_operator(token: str) -> bool:
    return bool(token) and all(c in _OPERATOR_CHARS for c in token)


def _simple_commands(tokens: list[str]) -> Iterator[list[str]]:
    words: list[str] = []
    for token in tokens:
        if _is_operator(token):
            if words:
                yield words
            words = []
        else:
            words.append(token)
    if words:
        yield words


def _shell_c_words(args: list[str], depth: int) -> list[str]:
    """Command words of `bash|sh [-flags] -c '<cmd>'`."""
    for i, arg in enumerate(args):
        if not arg.startswith("-") or arg.startswith("--"):
            return []
        if "c" in arg and i + 1 < len(args):
            try:
                return _command_words(_tokens(args[i + 1]), depth)
            except ValueError:
                return []
    return []


def _command_words(tokens: list[str], depth: int = 1) -> list[str]:
    """Basenames in command position, through keywords, VAR=x and wrapper prefixes."""
    words: list[str] = []
    for cmd in _simple_commands(tokens):
        i = 0
        while i < len(cmd):
            if _ASSIGNMENT.match(cmd[i]):
                i += 1
                continue
            word = cmd[i].rsplit("/", 1)[-1]
            words.append(word)
            i += 1
            if word in _WRAPPERS:
                while i < len(cmd) and _WRAPPER_ARG.fullmatch(cmd[i]):
                    i += 1
            elif word not in _COMMAND_START:
                if word in _SHELLS and depth:
                    words += _shell_c_words(cmd[i:], depth - 1)
                break
    return words


def wait_deny_reason(
    tool_name: str, tool_input: Mapping[str, Any], agent_id: str | None, tokens: list[str] | None
) -> str | None:
    """Deny a subagent's waiting: Monitor, background Bash, sleep/watch/wait, until/while loops."""
    if not agent_id or tool_name not in ("Monitor", "Bash"):
        return None
    if tool_name == "Monitor" or tool_input.get("run_in_background") is True:
        return WAIT_DENY_REASON
    words = set(_command_words(tokens or []))
    loops = bool({"until", "while"} & words) and "do" in words
    return WAIT_DENY_REASON if words & _WAITS or loops else None


def _cat_targets(tokens: list[str]) -> list[str]:
    """Files of a leading `cat` that is unpiped or piped only into cat/less/more/tee."""
    if not tokens or tokens[0].rsplit("/", 1)[-1] != "cat":
        return []
    stages: list[list[str]] = [[]]
    for token in tokens[1:]:
        if token == "|":
            stages.append([])
        elif _is_operator(token):
            return []
        else:
            stages[-1].append(token)
    if any(not stage or stage[0] not in _PASS_THROUGH for stage in stages[1:]):
        return []
    targets: list[str] = []
    options = True
    for arg in stages[0]:
        if options and arg == "--":
            options = False
        elif not (options and arg.startswith("-")):
            targets.append(arg)
    return targets


def read_targets(
    tool_name: str, tool_input: Mapping[str, Any], tokens: list[str] | None
) -> list[str]:
    """Paths an unranged text read would dump whole: Read without limit/pages, or a bare cat."""
    if tool_name == "Bash":
        return _cat_targets(tokens or [])
    path = tool_input.get("file_path")
    if tool_name != "Read" or not isinstance(path, str):
        return []
    if tool_input.get("limit") is not None or tool_input.get("pages") is not None:
        return []
    return [] if Path(path).suffix.lower() in _NOT_TEXT else [path]


def _text_size(path: str, cwd: Path) -> int:
    """Byte size of a readable regular text file; 0 for anything else (fails open)."""
    try:
        full = cwd / Path(path).expanduser()
        if not full.is_file():
            return 0
        with full.open("rb") as f:
            head = f.read(_SNIFF_BYTES)
            size = os.fstat(f.fileno()).st_size
    except (OSError, ValueError):
        return 0
    return 0 if b"\0" in head else size


def large_read_reason(targets: list[str], cwd: Path, max_bytes: int) -> str | None:
    """Deny when the targets (relative to cwd) hold over max_bytes of text. Blocking I/O."""
    if sum(_text_size(t, cwd) for t in targets) <= max_bytes:
        return None
    return LARGE_READ_DENY_REASON.format(max_bytes=max_bytes)
