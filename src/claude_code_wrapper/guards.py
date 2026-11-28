"""Subagent guard (sessions.subagent_guard): pure PreToolUse checks.

Each function returns a deny reason or None. Anything it cannot parse or stat fails open.
"""

from __future__ import annotations

import os
import re
import shlex
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

WAIT_DENY_REASON = "Subagents do not wait: return your result now; the leader owns waiting."
LARGE_READ_DENY_REASON = (
    "This file is over {max_chars} characters; read only the part you need: "
    "Read with offset/limit, or Bash `sed -n a,bp <file>`."
)

_OPERATOR_CHARS = "();<>|&\n"
#: Tokens after which the next word is a command word again.
_COMMAND_START = {"do", "then", "else", "elif", "if", "while", "until", "{", "!", "time"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
#: A whole read piped into one of these is ranged (head/tail default to 10 lines).
_RANGED = {"head", "tail", "sed"}


def _tokens(command: str) -> list[str]:
    """Shell-ish tokens: words with quotes removed, operators as their own tokens."""
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_OPERATOR_CHARS)
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    return list(lexer)


def _is_operator(token: str) -> bool:
    return bool(token) and all(c in _OPERATOR_CHARS for c in token)


def _command_words(tokens: list[str]) -> list[str]:
    """The words in command position (first word of each simple command)."""
    words: list[str] = []
    at_start = True
    for token in tokens:
        if _is_operator(token):
            at_start = True
        elif at_start and _ASSIGNMENT.match(token):
            continue
        elif at_start:
            words.append(token)
            at_start = token in _COMMAND_START
    return words


def _bash_command(tool_input: Mapping[str, Any]) -> list[str] | None:
    command = tool_input.get("command")
    if not isinstance(command, str):
        return None
    try:
        return _tokens(command)
    except ValueError:
        return None


def wait_deny_reason(
    tool_name: str, tool_input: Mapping[str, Any], agent_id: str | None
) -> str | None:
    """Deny a subagent's waiting: Monitor, background Bash, `sleep`, until/while loops."""
    if not agent_id or tool_name not in ("Monitor", "Bash"):
        return None
    if tool_name == "Monitor" or tool_input.get("run_in_background") is True:
        return WAIT_DENY_REASON
    words = _command_words(_bash_command(tool_input) or [])
    loops = bool({"until", "while"} & set(words)) and "do" in words
    return WAIT_DENY_REASON if "sleep" in words or loops else None


def _file_size(path: str, cwd: Path) -> int | None:
    try:
        st = os.stat(cwd / Path(path).expanduser())
    except (OSError, ValueError):
        return None
    return st.st_size if stat.S_ISREG(st.st_mode) else None


def _sole_cat_target(tokens: list[str]) -> str | None:
    """`cat <file>`, alone or piped only into something that is not head/tail/sed."""
    if len(tokens) < 2 or tokens[0] != "cat" or _is_operator(tokens[1]):
        return None
    rest = tokens[2:]
    if not rest:
        return tokens[1]
    if rest[0] != "|" or any(_is_operator(t) and t != "|" for t in rest):
        return None
    downstream = rest[1:2]
    if not downstream or downstream[0] in _RANGED:
        return None
    return tokens[1]


def large_read_reason(
    tool_name: str, tool_input: Mapping[str, Any], cwd: Path, max_chars: int
) -> str | None:
    """Deny an unranged read (`cat <file>`, Read without limit) of a file over max_chars bytes."""
    target: Any = None
    if tool_name == "Read" and tool_input.get("limit") is None:
        target = tool_input.get("file_path")
    elif tool_name == "Bash":
        tokens = _bash_command(tool_input)
        target = _sole_cat_target(tokens) if tokens else None
    if not isinstance(target, str) or target.startswith("-"):
        return None
    size = _file_size(target, cwd)
    if size is None or size <= max_chars:
        return None
    return LARGE_READ_DENY_REASON.format(max_chars=max_chars)
