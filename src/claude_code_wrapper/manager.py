"""Multi-session manager: the one place the parts are composed (D4, D2, D12, D14, D11).

Each session owns `<paths.sessions_root>/<session_id>/` (`session.json`, `config/` as its
`CLAUDE_CONFIG_DIR`, `events.jsonl`, `turns.jsonl`, `gitconfig`, `setup.done`) and a workdir
(`<paths.workdir_root>/<name>` for modes empty and clone, a mounted absolute path otherwise).

`create` prepares everything from config before claude starts, one small named step at a time;
`session.json` records the running step, so a failure names it (`CreateFailed(step, message)`).
`destroy` keeps every file unless `purge=True` (D19), and never deletes a mounted workdir.
`resume` relaunches a stopped session with `--resume` in the same config dir and workdir. A turn
still `running` in its turns.jsonl (a shutdown marked it `interrupted`, or a killed process left it)
is handed to the fresh session, which continues it or fails it `service_shutdown` (D5); only
`shutdown` stops sessions with cause `shutdown`, every other stop fails the turn `session_stopped`,
as does a delete of a stopped session whose turn an earlier process left running. With
`sessions.resume_on_start`, `load_persisted` resumes the sessions a shutdown left with a turn.

`session.json` never holds a secret value: the per-session env override is stored without its
secret fields, so a resume must resend them (D24). The session `callbackUrl` is persisted and is
the router's default callback when a turn has none (D20).
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import inspect
import json
import logging
import re
import secrets
import shutil
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from .bootstrap import (
    SYSTEM_APPEND_FILE,
    atomic_write,
    copy_config_files,
    ensure_config_dir,
    link_shared_dirs,
    seed_claude_json,
    write_instructions,
)
from .bootstrap.settings import permission_timeouts, relay_timeouts, render_settings
from .claude_env import SECRET_KEY_RE, ClaudeEnv, listed_values, without_secrets
from .commands import CommandRejected, effective_commands
from .config import CommandsConfig, CommandsOverride, Config, InitialPromptTemplate
from .disk_redact import clear_marker, is_marked, redact_session_dir
from .events import EventLog
from .hooks import (
    RETRY_BASE_SECONDS,
    HookDispatcher,
    HookOutcome,
    build_payload,
    gate_fail_mode,
    instance_dispatcher,
)
from .managed_settings import Drift, ManagedSettings
from .metrics import Metrics
from .notes import NoteStore
from .peer_service import PeerService
from .plugins import install_plugins
from .pressure import PressureState
from .prompts import render_template, resolve_prompt
from .redact import Redactor
from .router import DEFAULT_DENY_REASON, SessionInfo, SessionRouter, TurnVetoed
from .session import (
    PROJECT_DIR_NAME,
    PUBLIC_STATES,
    Session,
    SessionSpec,
    StopCause,
    TurnRejected,
    allowed_env,
    build_env,
    slash_command,
    transcript_path_for,
)
from .terminals import CLOSE_GRACE_SECONDS, SessionNotActive, ShellTarget, TerminalRegistry
from .tooling import install_workdir, mise_env
from .turns import TurnStore, now_iso
from .usage_forward import UsageForwarder
from .workdir import prepare_workdir, run_setup_commands, write_gitconfig

log = logging.getLogger(__name__)

#: Where `sessions.exit_when_dead` leaves a Kubernetes termination message.
TERMINATION_LOG = "/dev/termination-log"

#: How often the idle reaper looks for sessions idle longer than `idle_timeout_seconds`.
REAPER_INTERVAL_SECONDS = 30.0
# Shares of `limits.shutdown_timeout_seconds` (see SessionManager.shutdown).
SHUTDOWN_GRACE_SHARE = 0.3
SHUTDOWN_CLOSE_SHARE = 0.15
SHUTDOWN_HOOK_SHARE = 0.25
SHUTDOWN_STOP_SHARE = 0.75
SHUTDOWN_KILL_CLOSE_SHARE = 0.1
SESSION_ID_RE = re.compile(r"^ses_[0-9a-f]{12}$")
META_FILE = "session.json"
#: Longest `message` of a `bootstrap_step` entry.
BOOTSTRAP_MESSAGE_MAX = 200
#: Persisted states whose claude died with the previous service process.
LIVE_STATES = ("creating", "ready", "busy")
#: Claude session ids a session's `/clear`s left behind, kept in meta (newest last).
MAX_PREVIOUS_CLAUDE_IDS = 16


class ManagerError(Exception):
    """Base of the manager's errors; `code` is the API error code."""

    code = "error"


class SessionNotFound(ManagerError):
    code = "not_found"

    def __init__(self, session_id: str) -> None:
        super().__init__(f"session {session_id!r} not found")
        self.session_id = session_id


class TooManySessions(ManagerError):
    code = "too_many_sessions"

    def __init__(self, limit: int) -> None:
        super().__init__(f"sessions.max_sessions ({limit}) reached")
        self.limit = limit


class CreateVetoed(ManagerError):
    code = "vetoed"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ResumeVetoed(CreateVetoed):
    """An `onResume` hook denied the resume."""


class CreateFailed(ManagerError):
    """A create or resume step failed; `message` is redacted."""

    code = "create_failed"

    def __init__(self, step: str, message: str) -> None:
        super().__init__(f"step {step} failed: {message}")
        self.step = step
        self.message = message


class ResumeUnavailable(ManagerError):
    code = "not_resumable"

    def __init__(self, session_id: str, reason: str) -> None:
        super().__init__(f"session {session_id} cannot be resumed: {reason}")
        self.session_id = session_id
        self.reason = reason


class InvalidState(ManagerError):
    """The operation does not apply to the session's (or the manager's) current state."""

    code = "invalid_state"

    def __init__(self, session_id: str | None, state: str, message: str = "") -> None:
        subject = f"session {session_id}" if session_id else "manager"
        super().__init__(message or f"{subject} is {state}")
        self.session_id = session_id
        self.state = state


class InvalidRequest(ManagerError, ValueError):
    """The merged env (config default plus override) does not validate."""

    code = "invalid_request"


class CreateSessionRequest(BaseModel):
    """`POST /v1/sessions` body. `workdir` is a mounted absolute path (mode mounted) or a
    workdir name (modes empty and clone); `env` is a partial `ClaudeEnv` override."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    workdir: str | None = None
    model: str | None = None
    effort: str | None = None
    env: ClaudeEnv | None = None  # type: ignore[valid-type]
    prompt: str | None = None
    template: str | None = None
    variables: dict[str, str] | None = None
    callback_url: str | None = Field(default=None, alias="callbackUrl")
    commands: CommandsOverride | None = None


class _StepFailed(Exception):
    def __init__(self, step: str, cause: BaseException) -> None:
        super().__init__(step)
        self.step = step
        self.cause = cause


class _ManagedRouter(SessionRouter):
    """The event router, also telling the manager about public state changes."""

    def __init__(self, *args: Any, on_state_change: Callable[[str], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._on_state_change = on_state_change

    def on_state(self, state: str) -> None:
        super().on_state(state)
        self._on_state_change(state)


@dataclass
class _Active:
    """A session this process runs (or is creating, resuming or closing)."""

    meta: dict[str, Any]
    session_dir: Path
    override: Any
    claude_env: Any
    hook_token: str
    phase: str = "creating"  # creating | running | closing
    workdir: Path | None = None
    event_log: EventLog | None = None
    turns: TurnStore | None = None
    dispatcher: HookDispatcher | None = None
    dispatcher_cwd: Path | None = None
    router: SessionRouter | None = None
    session: Session | None = None
    task: asyncio.Task[Any] | None = None
    background: set[asyncio.Task[Any]] = field(default_factory=set)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    activated: float = field(default_factory=time.time)
    hook_outputs: list[dict[str, Any]] = field(default_factory=list)
    closed_emitted: bool = False

    @property
    def session_id(self) -> str:
        return str(self.meta["session_id"])

    @property
    def config_dir(self) -> Path:
        return self.session_dir / "config"


def _is_secret_extra(name: str, listed: frozenset[str]) -> bool:
    return bool(SECRET_KEY_RE.search(name)) or name in listed


def _persistable_env(env: Any, secret_env: Iterable[str] = ()) -> dict[str, Any]:
    """The override as stored in session.json: every set field except secret ones (secret-kind
    fields, `extra` names matching `SECRET_KEY_RE` or listed in `claude.secret_env`)."""
    out: dict[str, Any] = {}
    for name in sorted(env.model_fields_set):
        if name == "extra":
            continue
        value = getattr(env, name)
        if not isinstance(value, SecretStr):
            out[name] = value
    listed = frozenset(secret_env)
    extra = {k: v for k, v in env.extra.items() if not _is_secret_extra(k, listed)}
    if extra:
        out["extra"] = extra
    return out


def _has_secret_override(env: Any, secret_env: Iterable[str] = ()) -> bool:
    """Whether the override holds a value `_persistable_env` leaves out: a later process cannot
    know it, so it cannot vouch that the session's files are redacted (`secret_override`)."""
    listed = frozenset(secret_env)
    return any(isinstance(getattr(env, name), SecretStr) for name in env.model_fields_set) or any(
        v and _is_secret_extra(k, listed) for k, v in env.extra.items()
    )


def _epoch(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except ValueError:
        return None


class SessionManager:
    """Runs up to `sessions.max_sessions` claude sessions and keeps every past one on disk.

    `started` is set by service-main once config, global mise, `load_persisted()` and both
    listeners are up (readiness). `internal_url` may be replaced once the internal port is bound.
    """

    def __init__(
        self,
        cfg: Config,
        *,
        internal_url: str,
        service_env: Mapping[str, str],
        redactor: Redactor,
        api_url: str = "",
        relay_command: str | None = None,
        reaper_interval: float = REAPER_INTERVAL_SECONDS,
        metrics: Metrics | None = None,
        on_exit_request: Callable[[int], None] | None = None,
        usage: UsageForwarder | None = None,
        managed_settings: ManagedSettings | None = None,
    ) -> None:
        self.metrics = metrics
        #: The managed-settings file owner; None or not active = the relay stays in settings.json.
        self.managed_settings = managed_settings
        if managed_settings is not None:
            managed_settings.on_drift = self._on_managed_drift
        #: Takes every session's statusLine rate limits (`usage.endpoint` set), else None.
        self.usage = usage
        self._on_exit_request = on_exit_request
        self._created_any = False
        self.cfg = cfg
        self.internal_url = internal_url
        self.service_env = dict(service_env)
        self.api_url = api_url
        self.redactor = redactor
        # `claude.secret_env`: values only the claude child gets, masked at any length.
        self.redactor.add(cfg.claude.listed_secret_values(self.service_env), min_len=1)
        # The config-level secrets every session gets (`_activate` adds them per session too):
        # the start pass over dirs a killed process left runs before any session activates.
        self.redactor.add(cfg.claude.env.secret_values())
        self.started = False
        #: Set by POST /v1/shutdown/handoff/skip: SIGTERM runs no handoff routine.
        self.skip_shutdown_handoff = False
        self._relay_command = relay_command
        self._reaper_interval = reaper_interval
        self._root = Path(cfg.paths.sessions_root)
        self._active: dict[str, _Active] = {}
        #: In-memory notes inbox per session (`notes.enabled`); nothing is persisted.
        self._notes: dict[str, NoteStore] = {}
        #: In-memory pressure policy per session (`pressure.enabled`); the client re-pushes.
        self._pressure: dict[str, PressureState] = {}
        self._dispatchers: set[HookDispatcher] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._reaper: asyncio.Task[None] | None = None
        self._closing = False
        #: Built by `start_peers` when `peers.enabled`; None means no peer traffic at all.
        self.peers: PeerService | None = None
        self._peers_joined = not cfg.peers.enabled
        self._peers_left = False
        #: Interactive shells of the running sessions (closed with their session).
        self.terminals = TerminalRegistry(cfg.limits, self._terminal_target)

    # ------------------------------------------------------------------ peers

    async def start_peers(
        self, public_port: int, *, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        """Build the peer service and join the mesh; no-op when peers are disabled.

        `create` and `resume` are refused (`peers joining`) until the join returned.
        """
        if not self.cfg.peers.enabled or self.peers is not None:
            return
        dispatcher = instance_dispatcher(
            self.cfg, self.redactor, service_env=self.service_env, api_url=self.api_url
        )
        self._dispatchers.add(dispatcher)
        self.peers = PeerService(
            self.cfg.peers,
            public_port=public_port,
            redactor=self.redactor,
            dispatcher=dispatcher,
            metrics=self.metrics,
            transport=transport,
        )
        await self.peers.join()
        self._peers_joined = True

    async def leave_peers(self) -> None:
        """Announce departure once; later calls are no-ops."""
        if self.peers is None or self._peers_left:
            return
        self._peers_left = True
        await self.peers.leave()

    async def stop_peers(self, drain_timeout: float) -> None:
        if self.peers is not None:
            await self.peers.stop(drain_timeout)

    @property
    def _peers_on(self) -> bool:
        return self.cfg.peers.enabled

    # ------------------------------------------------------------------ lookup

    def active_ids(self) -> list[str]:
        return list(self._active)

    def check_managed_settings(self, trigger: str) -> None:
        """Run the managed-settings tamper check (no-op without the file owner); a drift is
        fanned out by `_on_managed_drift`."""
        if self.managed_settings is not None:
            self.managed_settings.check(trigger)  # type: ignore[arg-type]

    def _on_managed_drift(self, drift: Drift) -> None:
        """Log kind and trigger only, and emit `managed_settings_restored` to every session."""
        if drift.restored:
            log.warning("managed settings drift %s restored (%s)", drift.kind, drift.trigger)
        else:
            log.error("managed settings drift %s NOT restored (%s)", drift.kind, drift.trigger)
        for sid in self.active_ids():
            ctx = self._active.get(sid)
            if ctx is not None and ctx.router is not None:
                ctx.router.emit_event("managed_settings_restored", drift.to_event())

    def get(self, session_id: str) -> dict[str, Any]:
        ctx = self._active.get(session_id)
        if ctx is not None:
            return self._snapshot(ctx)
        return self._persisted_snapshot(self._read_meta(session_id))

    def list(self, state: str | None = None) -> list[dict[str, Any]]:
        """Active sessions plus every persisted one, optionally filtered by public state."""
        if state is not None and state not in PUBLIC_STATES:
            raise ValueError(f"state must be one of {', '.join(PUBLIC_STATES)}, got {state!r}")
        out = [self._snapshot(ctx) for ctx in list(self._active.values())]
        for meta in self._scan():
            if meta["session_id"] not in self._active:
                out.append(self._persisted_snapshot(meta))
        if state is not None:
            out = [s for s in out if s["state"] == state]
        return sorted(out, key=lambda s: (s.get("created_at") or "", s["session_id"]))

    def router(self, session_id: str) -> SessionRouter:
        """The live router (internal API); `InvalidState` when the session is not running."""
        ctx = self._active.get(session_id)
        if ctx is not None and ctx.router is not None:
            return ctx.router
        meta = self._read_meta(session_id)
        raise InvalidState(session_id, str(meta.get("state")))

    def inflight_source(self, session_id: str) -> SimpleNamespace:
        """Router, workdir and tenure start for the in-flight inventory; `InvalidState` unless
        the session is running."""
        ctx = self._active.get(session_id)
        if ctx is None or ctx.router is None or ctx.workdir is None:
            meta = self._read_meta(session_id)
            raise InvalidState(session_id, str(meta.get("state")))
        since = datetime.fromisoformat(str(ctx.meta["created_at"]).replace("Z", "+00:00"))
        return SimpleNamespace(router=ctx.router, workdir=ctx.workdir, since=since)

    def note_store(self, session_id: str) -> NoteStore:
        """The session's notes inbox, created on first use; `InvalidState` unless running."""
        if session_id not in self._active:
            meta = self._read_meta(session_id)
            raise InvalidState(session_id, str(meta.get("state")))
        return self._notes_for(session_id)

    def pressure_state(self, session_id: str) -> PressureState:
        """The session's pressure state, created on first use; `InvalidState` unless running."""
        if session_id not in self._active:
            meta = self._read_meta(session_id)
            raise InvalidState(session_id, str(meta.get("state")))
        return self._pressure_for(session_id)

    def pressure_context(self, session_id: str) -> dict[str, Any] | None:
        """The live context gauge (None when unknown or the session is not running)."""
        ctx = self._active.get(session_id)
        if ctx is None or ctx.router is None or ctx.router.context is None:
            return None
        return dict(ctx.router.context)

    def _pressure_for(self, session_id: str) -> PressureState:
        state = self._pressure.get(session_id)
        if state is None:
            state = self._pressure[session_id] = PressureState(self.cfg.pressure)
        return state

    def _notes_for(self, session_id: str) -> NoteStore:
        store = self._notes.get(session_id)
        if store is None:
            store = self._notes[session_id] = NoteStore(
                self.cfg.notes.max_notes, self.cfg.notes.max_keyed_notes
            )
        return store

    def hook_token_matches(self, session_id: str, token: str | None) -> bool:
        ctx = self._active.get(session_id)
        if ctx is None or not token:
            return False
        return hmac.compare_digest(ctx.hook_token.encode(), token.encode())

    def transcript_path(self, session_id: str) -> str | None:
        """The main transcript file: the live session's, else the persisted layout's."""
        ctx = self._active.get(session_id)
        if ctx is not None and ctx.session is not None:
            return str(ctx.session.transcript_path)
        meta = self._read_meta(session_id)
        claude_sid = meta.get("claude_session_id")
        if not claude_sid:
            return None
        return str(
            self._session_dir(session_id)
            / "config"
            / "projects"
            / PROJECT_DIR_NAME
            / f"{claude_sid}.jsonl"
        )

    def open_event_log(self, session_id: str) -> EventLog:
        """The live EventLog, else a read-only one opened from the session dir."""
        ctx = self._active.get(session_id)
        if ctx is not None and ctx.event_log is not None:
            return ctx.event_log
        self._read_meta(session_id)
        return EventLog(
            self._session_dir(session_id) / "events.jsonl",
            session_id,
            ring_size=self.cfg.limits.event_ring_size,
            max_bytes=self.cfg.limits.event_log_max_bytes,
            readonly=True,
        )

    def open_turns(self, session_id: str) -> TurnStore:
        """The live TurnStore, else a read-only one opened from the session dir."""
        ctx = self._active.get(session_id)
        if ctx is not None and ctx.turns is not None:
            return ctx.turns
        self._read_meta(session_id)
        return TurnStore(self._session_dir(session_id) / "turns.jsonl", readonly=True)

    # ------------------------------------------------------------------ create

    async def create(self, req: CreateSessionRequest | Mapping[str, Any]) -> dict[str, Any]:
        """Prepare and start a session; returns its ready snapshot once onCreate passed.

        The initial prompt is submitted in a tracked background task, never awaited here.
        """
        if not isinstance(req, CreateSessionRequest):
            req = CreateSessionRequest.model_validate(req)
        self._check_open()
        self._check_peers_joined()
        initial = self._initial_prompt(req)
        self._check_reserved_mcp(req)
        override = req.env if req.env is not None else ClaudeEnv()
        claude_env = self._merge_env(override)
        self._check_capacity()
        session_id = self._new_session_id()
        now = now_iso()
        meta: dict[str, Any] = {
            "session_id": session_id,
            "claude_session_id": str(uuid.uuid4()),
            "name": req.name,
            "workdir": None,
            "workdir_mode": self.cfg.init.workdir.mode,
            "model": req.model or self.cfg.claude.model,
            "effort": req.effort or self.cfg.claude.effort,
            "env": _persistable_env(override, self.cfg.claude.secret_env),
            "secret_override": _has_secret_override(override, self.cfg.claude.secret_env),
            "callbackUrl": req.callback_url,
            "commands": req.commands.model_dump(exclude_none=True) if req.commands else None,
            "created_at": now,
            "updated_at": now,
            "state": "creating",
            "step": None,
            "error": None,
            "last_activity_at": now,
            "claude_started": False,
        }
        ctx = self._activate(meta, override, claude_env)
        try:
            await self._step(ctx, "session_dir", self._open_session_dir, ctx)
            ctx.workdir = await self._step(
                ctx, "prepare_workdir", self._prepare_workdir, ctx, req.workdir
            )
            ctx.meta["workdir"] = str(ctx.workdir)
            gitconfig = ctx.session_dir / "gitconfig"
            await self._step(
                ctx,
                "write_gitconfig",
                write_gitconfig,
                ctx.session_dir,
                self.cfg.init.git,
                ctx.workdir,
            )
            await self._step(
                ctx,
                "run_setup_commands",
                run_setup_commands,
                self.cfg.init.setup_commands,
                ctx.workdir,
                self._tool_env(ctx, gitconfig),
                ctx.session_dir / "setup.done",
            )
            await self._step(
                ctx,
                "install_workdir",
                install_workdir,
                self.cfg.mise,
                ctx.workdir,
                self._tool_env(ctx, gitconfig),
            )
            await self._bootstrap(ctx)
            await self._launch(ctx, resume=False)
        except _StepFailed as exc:
            self._count_created("failed")
            raise await self._fail(ctx, exc, "create_failed") from exc.cause
        except asyncio.CancelledError:
            await asyncio.shield(self._abandon(ctx, cause=self._stop_cause()))
            raise
        finally:
            ctx.task = None
        if initial:  # tracked, not awaited: it first runs after this returns
            self._set_step(ctx, "initial_prompt")
            self._track(ctx, self._initial_turn(ctx, initial))
        self._set_step(ctx, "ready")
        self._count_created("ok")
        self._created_any = True
        return self._snapshot(ctx)

    def _count_created(self, result: str) -> None:
        if self.metrics is not None:
            self.metrics.sessions_created(result)

    def _initial_prompt(self, req: CreateSessionRequest) -> str | None:
        text = resolve_prompt(
            self.cfg,
            text=req.prompt or None,
            template=req.template,
            variables=req.variables,
            required=False,
        )
        if text:
            return text
        configured = self.cfg.prompts.initial_prompt
        if isinstance(configured, InitialPromptTemplate):
            return render_template(self.cfg, configured.template, configured.variables)
        return configured or None

    async def _initial_turn(self, ctx: _Active, text: str) -> None:
        """Submit the initial prompt; a slash prompt runs as a client command instead (D3)."""
        assert ctx.router is not None
        message = None
        try:
            marker = self.cfg.sessions.trailing_marker_pattern
            if (command := slash_command(text, marker)) is not None:
                ctx.router.request_command(*command, origin="client")
            else:
                await ctx.router.submit_turn(text, origin="initial")
            return
        except CommandRejected as exc:
            reason, message = exc.code, exc.message
        except (TurnVetoed, TurnRejected) as exc:
            reason = exc.reason
        except Exception as exc:  # noqa: BLE001 - reported as an event, the session stays up
            log.exception("session %s: initial turn failed", ctx.session_id)
            reason = f"{type(exc).__name__}: {exc}"
        self._emit(
            ctx,
            "error",
            {
                "kind": "initial_turn_rejected",
                "reason": reason,
                "message": f"initial turn rejected: {message or reason}",
            },
        )

    # ------------------------------------------------------------------ shared steps

    async def _bootstrap(self, ctx: _Active) -> None:
        """Config-dir rendering, plugins and settings: run by create and by resume."""
        peers = self._peers_on
        ccw_mcp = bool(self._commands_for(ctx.meta).agent) or peers
        await self._step(ctx, "ensure_config_dir", ensure_config_dir, ctx.config_dir)
        await self._step(
            ctx,
            "seed_claude_json",
            seed_claude_json,
            ctx.config_dir,
            ctx.workdir,
            self.cfg.claude,
            ctx.claude_env,
            ccw_mcp,
        )
        await self._step(
            ctx,
            "write_instructions",
            write_instructions,
            ctx.config_dir,
            self.cfg.prompts,
            peers,
            self.cfg.sessions.leader_rules_dir,
        )
        await self._step(
            ctx, "copy_config_files", copy_config_files, ctx.config_dir, self.cfg.claude
        )
        await self._step(
            ctx,
            "link_shared_dirs",
            link_shared_dirs,
            ctx.config_dir,
            self.cfg.paths.shared_claude_dir,
        )
        await self._step(ctx, "install_plugins", self._install_plugins, ctx)
        # A tamper made while no session ran must be undone before claude reads the file.
        self.check_managed_settings("boot")
        await self._step(
            ctx,
            "render_settings",
            render_settings,
            ctx.config_dir,
            self.cfg,
            self._relay_command,
            ccw_mcp,
            peers,
            self._commands_for(ctx.meta).permission_hold_seconds,
            self.managed_settings is not None and self.managed_settings.active,
        )

    async def _launch(self, ctx: _Active, *, resume: bool) -> None:
        """Child env, wiring, claude start and the onCreate/onResume gate."""
        env = await self._step(ctx, "child_env", self._child_env, ctx)
        await self._step(ctx, "wire", self._wire, ctx, env, resume)
        assert ctx.session is not None
        ctx.meta["claude_started"] = True
        await self._step(ctx, "start", ctx.session.start)
        event = "onResume" if resume else "onCreate"
        outcome: HookOutcome = await self._step(
            ctx,
            "on_resume" if resume else "on_create",
            self._fire,
            ctx,
            event,
            self._snapshot(ctx, state="ready"),
        )
        if outcome.decision == "deny":
            reason = outcome.reason or DEFAULT_DENY_REASON
            log.info("session %s: %s vetoed: %s", ctx.session_id, event, reason)
            await self._teardown(ctx, self.cfg.limits.shutdown_timeout_seconds)
            ctx.meta.update(state="stopped", error=None)
            self._finish(ctx)
            if not resume:
                self._count_created("vetoed")
            raise (ResumeVetoed if resume else CreateVetoed)(reason)
        await self._step(ctx, "publish_peer", self._publish_peer, ctx)
        ctx.phase = "running"
        ctx.activated = time.time()
        ctx.meta.update(state=self._live_state(ctx), error=None)
        self._save(ctx)
        self._ensure_reaper()

    def _publish_peer(self, ctx: _Active) -> None:
        if self.peers is None or ctx.router is None:
            return
        name = ctx.meta.get("name") or ctx.session_id
        self.peers.register(ctx.session_id, ctx.router, name=str(name), cwd=str(ctx.workdir))

    def _open_session_dir(self, ctx: _Active) -> None:
        ctx.session_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        clear_marker(ctx.session_dir)  # claude writes here again: unredacted until it stops
        if ctx.event_log is None:
            ctx.event_log = EventLog(
                ctx.session_dir / "events.jsonl",
                ctx.session_id,
                ring_size=self.cfg.limits.event_ring_size,
                max_bytes=self.cfg.limits.event_log_max_bytes,
            )

    async def _prepare_workdir(self, ctx: _Active, requested: str | None) -> Path:
        mounted = self.cfg.init.workdir.mode == "mounted"
        return await prepare_workdir(
            self.cfg.init,
            self.cfg.paths.workdir_root,
            session_id=ctx.session_id,
            name=None if mounted else requested,
            path_override=requested if mounted else None,
            env=self._tool_env(ctx, None),
        )

    async def _install_plugins(self, ctx: _Active) -> None:
        plugins = self.cfg.plugins
        if not (plugins.marketplaces or plugins.install):
            return
        assert ctx.workdir is not None
        report = await install_plugins(
            plugins,
            claude_binary=self.cfg.claude.binary,
            config_dir=ctx.config_dir,
            workdir=ctx.workdir,
            env=self._tool_env(ctx, ctx.session_dir / "gitconfig"),
        )
        for warning in report.warnings:
            log.warning("session %s: %s", ctx.session_id, self.redactor.redact(warning))

    def _tool_env(self, ctx: _Active, gitconfig: Path | None) -> dict[str, str]:
        """Env for git, setup commands, mise and plugin installs: what the child gets from the
        service and config (base vars, passthrough, claude env, mise), without the CCW_* relay
        plumbing, the Claude credentials and the `claude.secret_env` names, which only the claude
        child gets. These children run repo-controlled code (a cloned repo's mise.toml, setup
        commands in it), so the result drops those names even when `claude.passthrough_env` or
        `claude.env` set them."""
        env = allowed_env(
            self.service_env,
            self.cfg.claude.passthrough_env,
            self.cfg.claude.passthrough_env_exclude,
        )
        env.update(ctx.claude_env.to_env())
        env.update(mise_env(self.cfg.mise))
        env["CLAUDE_CONFIG_DIR"] = str(ctx.config_dir)
        if gitconfig is not None and gitconfig.is_file():
            env["GIT_CONFIG_GLOBAL"] = str(gitconfig)
        return without_secrets(env, self.cfg.claude.secret_env)

    def _terminal_target(self, session_id: str) -> ShellTarget:
        """Workdir and env of a running session's shells: the env claude gets without the
        `claude.secret_env` names (the registry scrubs the other secrets). `SessionNotFound` when
        unknown, `SessionNotActive` otherwise."""
        ctx = self._active.get(session_id)
        if ctx is None:
            raise SessionNotActive(session_id, str(self._read_meta(session_id).get("state")))
        if self._closing or ctx.phase != "running" or ctx.workdir is None:
            raise SessionNotActive(session_id, self._snapshot(ctx)["state"])
        env = {k: v for k, v in self._child_env(ctx).items() if k not in self.cfg.claude.secret_env}
        return ShellTarget(workdir=str(ctx.workdir), env=env)

    def _gate_fail(self) -> str:
        return gate_fail_mode(self.cfg.hooks)

    def _child_env(self, ctx: _Active) -> dict[str, str]:
        return build_env(
            service_env=self.service_env,
            claude_env=ctx.claude_env,
            config_dir=str(ctx.config_dir),
            gitconfig=str(ctx.session_dir / "gitconfig"),
            session_id=ctx.session_id,
            internal_url=self.internal_url,
            hook_token=ctx.hook_token,
            gate_fail=self._gate_fail(),
            gate_timeout=relay_timeouts(self.cfg).attempt_timeout,
            permission_timeout=permission_timeouts(
                self._commands_for(ctx.meta).permission_hold_seconds
            ).relay_timeout,
            mise_env=mise_env(self.cfg.mise),
            passthrough=self.cfg.claude.passthrough_env,
            passthrough_exclude=self.cfg.claude.passthrough_env_exclude,
            peers=self._peers_on,
        )

    def _launch_extra_args(self, ctx: _Active) -> list[str]:
        """`claude.extra_args` plus the system-append file flag when bootstrap wrote one."""
        args = list(self.cfg.claude.extra_args)
        assert ctx.config_dir is not None
        path = Path(ctx.config_dir) / SYSTEM_APPEND_FILE
        if path.is_file():
            args += ["--append-system-prompt-file", str(path)]
        return args

    def _wire(self, ctx: _Active, env: dict[str, str], resume: bool) -> None:
        assert ctx.event_log is not None and ctx.workdir is not None
        meta = ctx.meta
        ctx.turns = TurnStore(ctx.session_dir / "turns.jsonl")
        ctx.router = _ManagedRouter(
            None,
            ctx.event_log,
            self._dispatcher(ctx),
            self.redactor,
            self.cfg,
            session_info=SessionInfo(
                session_id=ctx.session_id,
                claude_session_id=str(meta["claude_session_id"]),
                workdir=str(ctx.workdir),
                callback_url=meta.get("callbackUrl"),
            ),
            metrics=self.metrics,
            commands=self._commands_for(meta),
            on_state_change=lambda state: self._on_session_state(ctx, state),
            managed_check=self.check_managed_settings,
        )
        if self.cfg.notes.enabled:
            ctx.router.notes = self._notes_for(ctx.session_id)
        if self.cfg.pressure.enabled:
            ctx.router.pressure = self._pressure_for(ctx.session_id)
        if self.usage is not None:
            ctx.router.on_rate_limits = self.usage.offer
        ctx.router.on_claude_session_change = functools.partial(self._on_claude_session_change, ctx)
        spec = SessionSpec(
            session_id=ctx.session_id,
            claude_session_id=str(meta["claude_session_id"]),
            workdir=str(ctx.workdir),
            config_dir=str(ctx.config_dir),
            session_dir=str(ctx.session_dir),
            binary=self.cfg.claude.binary,
            model=meta.get("model") or "",
            effort=meta.get("effort") or "",
            extra_args=self._launch_extra_args(ctx),
            env=env,
            boot=self.cfg.claude.boot,
            max_restarts=self.cfg.sessions.max_restarts,
            resume=resume,
            permission_mode=self.cfg.claude.permission_mode,
            sessions=self.cfg.sessions,
            limits=self.cfg.limits,
            secret_env=tuple(self.cfg.claude.secret_env),
        )
        # After a /clear with no turn since, the new id has no transcript yet: claude starts it
        # fresh with --session-id (the cleared state), never --resume.
        spec.resume = resume and Path(transcript_path_for(spec)).is_file()
        # A turn the previous process left running (D5): the resumed session continues it.
        interrupted = ctx.turns.current if resume else None
        ctx.session = Session(spec, ctx.router, turn_store=ctx.turns, resume_turn=interrupted)

    def _on_claude_session_change(
        self, ctx: _Active, claude_session_id: str, transcript_path: str, previous: str
    ) -> None:
        """`/clear` moved claude to a new session id: persist it now, not at teardown, so a
        kill after the clear resumes the cleared conversation. The snapshot, the manager hook
        payloads and `transcript_path()` read it from meta."""
        meta = ctx.meta
        meta["claude_session_id"] = claude_session_id
        meta["transcript_path"] = transcript_path
        earlier = list(meta.get("previous_claude_session_ids") or [])
        meta["previous_claude_session_ids"] = [*earlier, previous][-MAX_PREVIOUS_CLAUDE_IDS:]
        self._save(ctx)

    async def _step(self, ctx: _Active, name: str, fn: Callable[..., Any], *args: Any) -> Any:
        """Record `name` as the running step, run it; any failure becomes `_StepFailed`."""
        try:
            self._set_step(ctx, name)
            self._bootstrap_step(ctx, name, "running")
            result = fn(*args)
            if inspect.isawaitable(result):
                result = await result
            self._bootstrap_step(ctx, name, "succeeded")
            return result
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._bootstrap_step(ctx, name, "failed", str(exc) or type(exc).__name__)
            if isinstance(exc, CreateVetoed):
                raise
            raise _StepFailed(name, exc) from exc

    def _bootstrap_step(
        self, ctx: _Active, name: str, status: str, message: str | None = None
    ) -> None:
        """Record a step's progress in the snapshot and emit `bootstrap_step`. The message is
        redacted, one line and at most `BOOTSTRAP_MESSAGE_MAX` characters."""
        steps: list[dict[str, Any]] = ctx.meta.setdefault("bootstrap", {}).setdefault("steps", [])
        now = now_iso()
        entry = next((e for e in steps if e["step"] == name), None)
        if status == "running" or entry is None:
            steps[:] = [e for e in steps if e["step"] != name]
            entry = {"step": name, "status": status, "message": None, "started_at": now}
            steps.append(entry)
        entry["status"] = status
        entry["finished_at"] = None if status == "running" else now
        if message is not None:
            text = " ".join(str(self.redactor.redact(message)).split())
            if len(text) > BOOTSTRAP_MESSAGE_MAX:
                text = text[: BOOTSTRAP_MESSAGE_MAX - 3] + "..."
            entry["message"] = text
        data = {k: entry[k] for k in ("step", "status", "message", "started_at", "finished_at")}
        self._emit(ctx, "bootstrap_step", data)

    async def _fail(self, ctx: _Active, exc: _StepFailed, kind: str) -> CreateFailed:
        """A create/resume step failed: record it, report it, stop claude, free the slot."""
        cause = exc.cause
        message = self.redactor.redact(str(cause) or type(cause).__name__)
        log.error("session %s: step %s failed: %s", ctx.session_id, exc.step, message)
        ctx.meta.update(state="failed", step=exc.step, error={"step": exc.step, "message": message})
        with contextlib.suppress(Exception):
            self._save(ctx)
        data = {"kind": kind, "step": exc.step, "message": message}
        self._emit(ctx, "error", data)
        await self._fire(ctx, "onError", data)
        await self._teardown(ctx, self.cfg.limits.shutdown_timeout_seconds)
        self._finish(ctx)
        return CreateFailed(exc.step, message)

    async def _abandon(
        self, ctx: _Active, close_timeout: float = 0.0, *, cause: StopCause = "stop"
    ) -> None:
        """A create/resume was cancelled, or a session outlived the shutdown bound: kill
        claude and record it (a failed or dead state is kept)."""
        await self._teardown(ctx, 0, close_timeout=close_timeout, cause=cause)
        if ctx.meta.get("state") in ("failed", "dead"):
            pass
        elif ctx.meta.get("claude_started"):
            ctx.meta.update(state="stopped")
        else:
            step = ctx.meta.get("step") or "session_dir"
            ctx.meta.update(state="failed", error={"step": step, "message": "cancelled"})
        self._finish(ctx)

    # ------------------------------------------------------------------ destroy

    async def destroy(
        self, session_id: str, purge: bool = False, hook_input: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Stop the session and fire onDestroy with `hook_input` as `data.input`; files stay
        unless `purge` (D19). The result carries `hook_outputs` of the blocking actions."""
        ctx = self._active.get(session_id)
        outputs: list[dict[str, Any]] = []
        if ctx is not None:
            if ctx.phase == "creating":
                raise InvalidState(session_id, "creating")
            if ctx.phase == "closing":
                await ctx.closed.wait()
            else:
                if self._destroy_empties_service(ctx):
                    await asyncio.shield(self.leave_peers())
                # Shielded: a caller that goes away never leaves a session half destroyed.
                await asyncio.shield(
                    self._start_destroy(
                        ctx,
                        grace=self.cfg.limits.shutdown_timeout_seconds,
                        hook_timeout=self._hook_bound("onDestroy"),
                        hook_input=hook_input,
                    )
                )
            outputs = ctx.hook_outputs
        else:
            self._end_left_turn(session_id)
        snapshot = self._persisted_snapshot(self._read_meta(session_id))
        snapshot["hook_outputs"] = list(outputs)
        if purge:
            self._purge(session_id)
            snapshot["purged"] = True
        self._maybe_exit_when_empty()
        return snapshot

    def _end_left_turn(self, session_id: str) -> None:
        """A delete of a session that is not running: the turn an earlier process left
        `running` (a shutdown or a kill cut it off) fails `session_stopped`, never continued."""
        self._read_meta(session_id)  # an unknown session is not found
        store = TurnStore(self._session_dir(session_id) / "turns.jsonl")
        record = store.current
        if record is None:
            return
        record.state, record.error, record.interrupted = "failed", "session_stopped", None
        record.completed_at = now_iso()
        store.put(record)
        log.info("session %s: deleted, turn %s failed", session_id, record.turn_id)

    def _request_exit(self, code: int) -> None:
        if self._on_exit_request is not None and not self._closing:
            self._on_exit_request(code)

    def _destroy_empties_service(self, ctx: _Active) -> bool:
        """True when destroying `ctx` leaves no active session under `exit_when_last_destroyed`."""
        return (
            self.cfg.sessions.exit_when_last_destroyed
            and self._created_any
            and list(self._active.values()) == [ctx]
        )

    def _maybe_exit_when_empty(self) -> None:
        """`sessions.exit_when_last_destroyed`: nothing active after a session was created."""
        if self.cfg.sessions.exit_when_last_destroyed and self._created_any and not self._active:
            self._request_exit(0)

    def _exit_for_dead(self, ctx: _Active, last_fatal: str | None) -> None:
        """`sessions.exit_when_dead`: leave a termination message, then ask for exit 3."""
        if not self.cfg.sessions.exit_when_dead or self._closing:
            return
        message = f"session {ctx.session_id} dead: {last_fatal or 'claude exited'}"
        with contextlib.suppress(OSError):
            Path(TERMINATION_LOG).write_text(message, encoding="utf-8")
        self._request_exit(3)

    def _start_destroy(
        self,
        ctx: _Active,
        *,
        grace: float,
        hook_timeout: float,
        close_timeout: float | None = None,
        hook_input: dict[str, Any] | None = None,
        cause: StopCause = "stop",
    ) -> asyncio.Task[None]:
        """Run the destroy as a tracked task (shutdown awaits, and past its bound cancels)."""
        ctx.phase = "closing"
        return self._spawn(
            self._destroy_active(
                ctx,
                grace=grace,
                hook_timeout=hook_timeout,
                close_timeout=close_timeout,
                hook_input=hook_input,
                cause=cause,
            )
        )

    async def _destroy_active(
        self,
        ctx: _Active,
        *,
        grace: float,
        hook_timeout: float,
        close_timeout: float | None = None,
        hook_input: dict[str, Any] | None = None,
        cause: StopCause = "stop",
    ) -> None:
        try:
            await self._teardown(
                ctx, grace, close_timeout=close_timeout, emit_closed=False, cause=cause
            )
            ctx.meta.update(state="stopped")
            self._save(ctx)
            loop = asyncio.get_running_loop()
            deadline = loop.time() + max(hook_timeout, 0.0)
            data = {**self._snapshot(ctx, state="stopped"), "input": hook_input}
            try:
                outcome = await asyncio.wait_for(
                    self._fire(ctx, "onDestroy", data), max(hook_timeout, 0.0)
                )
                ctx.hook_outputs = list(outcome.outputs)
            except TimeoutError:
                log.warning("session %s: onDestroy exceeded %gs", ctx.session_id, hook_timeout)
            self._emit(ctx, "destroy_output", {"outputs": ctx.hook_outputs})
            self._emit_closed(ctx)
            if ctx.dispatcher is not None:
                # Awaited: non-blocking actions (and other hooks still running) finish too.
                await ctx.dispatcher.drain(max(deadline - loop.time(), 0.0))
        finally:
            # Cancelled by shutdown before claude was down: its kill path finishes the ctx.
            self._emit_closed(ctx)
            if self._active.get(ctx.session_id) is not ctx:
                self._finish(ctx)

    def _emit_closed(self, ctx: _Active) -> None:
        """The single `session_closed` of a session (the router no longer emits it)."""
        if ctx.router is not None and not ctx.closed_emitted:
            ctx.closed_emitted = True
            self._emit(ctx, "session_closed", {})

    async def _teardown(  # noqa: C901, PLR0912
        self,
        ctx: _Active,
        grace: float,
        *,
        close_timeout: float | None = None,
        emit_closed: bool = True,
        cause: StopCause = "stop",
    ) -> None:
        """Stop claude (if started), the session's shells and the router (its drain bounded
        by `close_timeout`, else the router default); the slot is free afterwards. `cause`
        `shutdown` leaves the running turn running for a resume (`Session.stop`)."""
        ctx.phase = "closing"
        shells = asyncio.ensure_future(
            self.terminals.close_session(ctx.session_id, min(grace, CLOSE_GRACE_SECONDS))
        )
        for task in list(ctx.background):
            task.cancel()
        if ctx.session is not None:
            try:
                await ctx.session.stop(grace, cause=cause)
            except Exception:
                log.exception("session %s: stopping claude failed", ctx.session_id)
            ctx.meta["transcript_path"] = ctx.session.transcript_path
        if self.peers is not None:
            self.peers.unregister(ctx.session_id)
        if ctx.router is not None:
            try:
                if close_timeout is None:
                    await ctx.router.close(emit_closed=False)
                else:
                    await ctx.router.close(drain_timeout=close_timeout, emit_closed=False)
            except Exception:
                log.exception("session %s: closing the router failed", ctx.session_id)
        try:
            await shells
        except Exception:
            log.exception("session %s: closing the terminals failed", ctx.session_id)
        if ctx.session is None or ctx.session.state == "stopped":  # claude no longer writes
            await self._redact_disk(ctx.session_dir)
        if emit_closed:
            self._emit_closed(ctx)
        if self._active.get(ctx.session_id) is ctx:
            del self._active[ctx.session_id]
            self._notes.pop(ctx.session_id, None)
            self._pressure.pop(ctx.session_id, None)
            if self.metrics is not None:
                self.metrics.session_closed()
                self.metrics.pressure_level_remove(ctx.session_id)

    def _finish(self, ctx: _Active) -> None:
        """Persist the final metadata and close the event log."""
        with contextlib.suppress(Exception):
            self._save(ctx)
        if ctx.event_log is not None:
            ctx.event_log.close()
        ctx.closed.set()

    def _purge(self, session_id: str) -> None:
        meta = self._read_meta(session_id)
        workdir = meta.get("workdir")
        delete_workdir = (
            meta.get("workdir_mode") in ("empty", "clone")
            and bool(workdir)
            and self._owns_workdir(session_id, Path(str(workdir)))
        )
        shutil.rmtree(self._session_dir(session_id), ignore_errors=True)
        if delete_workdir:
            shutil.rmtree(str(workdir), ignore_errors=True)
            log.info("session %s: purged workdir %s", session_id, workdir)

    def _owns_workdir(self, session_id: str, workdir: Path) -> bool:
        """Only a workdir under workdir_root that no other session uses may be deleted."""
        root = Path(self.cfg.paths.workdir_root).resolve()
        target = workdir.resolve()
        if target == root or not target.is_relative_to(root):
            return False
        for meta in self._scan():
            other = meta.get("workdir")
            if meta["session_id"] != session_id and other and Path(other).resolve() == target:
                return False
        return True

    # ------------------------------------------------------------------ resume

    async def resume(
        self, session_id: str, env: Any | Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Relaunch a stopped, dead or failed-after-start session with `--resume`.

        `env` is the resume request's override, applied over the persisted non-secret one;
        secret overrides are never persisted and must be resent here (D24).
        """
        self._check_open()
        self._check_peers_joined()
        ctx = self._active.get(session_id)
        if ctx is not None:
            if ctx.phase == "running" and ctx.session is not None and ctx.session.state == "dead":
                await self._retire(ctx)
            else:
                raise InvalidState(session_id, self._snapshot(ctx)["state"])
        meta = self._read_meta(session_id)
        self._check_resumable(meta)
        resend = ClaudeEnv.model_validate(env) if isinstance(env, Mapping) else env
        try:
            persisted = ClaudeEnv.model_validate(meta.get("env") or {})
        except ValidationError as exc:
            raise ResumeUnavailable(
                session_id, f"persisted env no longer validates: {exc}"
            ) from exc
        override = persisted.merged(resend) if resend is not None else persisted
        claude_env = self._merge_env(override)
        self._check_capacity()
        meta.update(
            state="creating",
            error=None,
            env=_persistable_env(override, self.cfg.claude.secret_env),
            secret_override=_has_secret_override(override, self.cfg.claude.secret_env),
        )
        ctx = self._activate(meta, override, claude_env)
        ctx.workdir = Path(str(meta["workdir"]))
        try:
            await self._step(ctx, "session_dir", self._open_session_dir, ctx)
            await self._bootstrap(ctx)
            await self._launch(ctx, resume=True)
        except _StepFailed as exc:
            raise await self._fail(ctx, exc, "resume_failed") from exc.cause
        except asyncio.CancelledError:
            await asyncio.shield(self._abandon(ctx, cause=self._stop_cause()))
            raise
        finally:
            ctx.task = None
        self._set_step(ctx, "ready")
        return self._snapshot(ctx)

    def _check_resumable(self, meta: dict[str, Any]) -> None:
        session_id = str(meta["session_id"])
        state = meta.get("state")
        if state not in ("stopped", "dead") and not (
            state == "failed" and meta.get("claude_started")
        ):
            raise ResumeUnavailable(session_id, f"state is {state}")
        config_dir = self._session_dir(session_id) / "config"
        if not config_dir.is_dir():
            raise ResumeUnavailable(session_id, "config dir is missing")
        transcript = meta.get("transcript_path") or str(
            config_dir / "projects" / PROJECT_DIR_NAME / f"{meta['claude_session_id']}.jsonl"
        )
        # After a /clear claude took turns before; the new id has no transcript until its first
        # turn, and the resume starts it fresh (`_wire`).
        if not Path(transcript).is_file() and not meta.get("previous_claude_session_ids"):
            raise ResumeUnavailable(session_id, "no transcript (claude never took a turn)")
        workdir = meta.get("workdir")
        if not workdir or not Path(str(workdir)).is_dir():
            raise ResumeUnavailable(session_id, f"workdir {workdir!r} is missing")

    async def _retire(self, ctx: _Active) -> None:
        """A running session's claude is dead for good: release it, keep state `dead`."""
        if ctx.phase != "running":
            return
        last_fatal = ctx.session.last_fatal if ctx.session is not None else None
        await self._teardown(ctx, 0)
        ctx.meta.update(state="dead")
        self._finish(ctx)
        self._exit_for_dead(ctx, last_fatal)

    # ------------------------------------------------------------------ service lifecycle

    async def load_persisted(self) -> None:
        """After a service start: sessions persisted as live (creating, ready, busy) are
        stopped (their claude died with the old process), and resumed when
        `sessions.resume_on_start`, as is a stopped session whose turn a graceful shutdown
        left running (`interrupted="shutdown"`, D5); a user stop or delete ended its turn, so
        such a session is never resumed here. A create cut short before claude took a turn has
        no transcript, so its resume is refused as unavailable and it stays stopped."""
        await self._redact_left_dirs()
        to_resume: list[str] = []
        for meta in self._scan():
            session_id = meta["session_id"]
            if session_id in self._active:
                continue
            if meta.get("state") == "stopped" and self._shutdown_left_turn(session_id):
                to_resume.append(session_id)
                continue
            if meta.get("state") not in LIVE_STATES:
                continue
            to_resume.append(session_id)
            meta.update(state="stopped", updated_at=now_iso())
            self._write_meta(session_id, meta)
        if self.cfg.sessions.resume_on_start:
            for session_id in to_resume:
                try:
                    await self.resume(session_id)
                except ManagerError as exc:
                    log.warning("session %s: not resumed on start: %s", session_id, exc)
                except Exception:
                    log.exception("session %s: resume on start failed", session_id)
        self._ensure_reaper()

    async def _redact_disk(self, session_dir: Path, *, mark: bool = True) -> None:
        """Claude has stopped: redact its on-disk material and mark the dir (`disk_redact`).
        Run in a thread; a failure leaves the dir unmarked for the next start to redo."""
        try:
            await asyncio.to_thread(redact_session_dir, session_dir, self.redactor, mark=mark)
        except Exception as exc:
            log.warning(
                "session %s: redacting files failed: %s", session_dir.name, type(exc).__name__
            )

    async def _redact_left_dirs(self) -> None:
        """A previous process may have died before redacting (SIGKILL, OOM): every session dir
        without a current marker is redacted before anything resumes."""
        if not self._root.is_dir():
            return
        for path in sorted(self._root.iterdir()):
            if (
                SESSION_ID_RE.match(path.name)
                and path.name not in self._active
                and (path / "config").is_dir()
                and not is_marked(path)
            ):
                await self._redact_disk(path, mark=self._add_left_values(path.name))

    def _add_left_values(self, session_id: str) -> bool:
        """Add the secret values a left dir's claude held, as far as this process can know them
        (the config ones merged with the persisted override, as a resume would). False when it
        cannot know them all: no readable session.json, an override that no longer validates,
        or an override that held secret values (never persisted). Such a dir is redacted with
        the known values and left unmarked."""
        try:
            meta = self._read_meta(session_id)
            claude_env = self.cfg.claude.env.merged(ClaudeEnv.model_validate(meta.get("env") or {}))
        except (SessionNotFound, ValidationError):
            return False
        self.redactor.add(claude_env.secret_values())
        self.redactor.add(listed_values(claude_env.to_env(), self.cfg.claude.secret_env), min_len=1)
        return meta.get("secret_override") is False

    def _shutdown_left_turn(self, session_id: str) -> bool:
        """Whether a graceful service shutdown left this session's turn running for a resume."""
        current = TurnStore(self._session_dir(session_id) / "turns.jsonl", readonly=True).current
        return current is not None and current.interrupted == "shutdown"

    def _ensure_reaper(self) -> None:
        idle = self.cfg.sessions.idle_timeout_seconds
        if self._reaper is None and idle > 0 and not self._closing:
            self._reaper = asyncio.ensure_future(self._reap_loop())

    async def _reap_loop(self) -> None:
        while True:
            await asyncio.sleep(self._reaper_interval)
            try:
                await self.reap_idle()
            except Exception:
                log.exception("idle reaper failed")

    async def reap_idle(self) -> list[str]:
        """Destroy (without purge) ready sessions idle longer than `idle_timeout_seconds`."""
        limit = self.cfg.sessions.idle_timeout_seconds
        if limit <= 0:
            return []
        now = time.time()
        reaped: list[str] = []
        for ctx in list(self._active.values()):
            if ctx.phase != "running" or ctx.session is None or ctx.session.state != "ready":
                continue
            idle = now - self._last_activity(ctx)
            if idle > limit:
                log.info("session %s: idle for %.0fs, stopping", ctx.session_id, idle)
                await self.destroy(ctx.session_id)  # may request the exit
                reaped.append(ctx.session_id)
        return reaped

    async def shutdown(self) -> None:
        """Stop every active session and every terminal concurrently within
        `shutdown_timeout_seconds`, then drain the hook dispatchers.

        The bound is split: claude stops (SIGKILL after 30% of it), the router drains (15%)
        and onDestroy runs (25%) inside the first 75%, destroys already in flight are
        hurried to the same grace, and creates are cancelled. Whatever is still running
        then is cancelled and killed outright, and the dispatchers drain in the rest.
        Sessions stop with cause `shutdown`: a running turn stays running (D5)."""
        self._closing = True
        total = self.cfg.limits.shutdown_timeout_seconds
        loop = asyncio.get_running_loop()
        deadline = loop.time() + total
        # The leave comes first and its time comes out of the shutdown budget.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.leave_peers(), total)
        budget = max(deadline - loop.time(), 0.0)
        grace = budget * SHUTDOWN_GRACE_SHARE
        if self._reaper is not None:
            self._reaper.cancel()  # a reap in progress carries on in its destroy task
            await asyncio.gather(self._reaper, return_exceptions=True)
            self._reaper = None
        # Every shell goes, with its reaper; bounded with the sessions by the stop share.
        terminals = asyncio.ensure_future(self.terminals.shutdown(min(grace, CLOSE_GRACE_SECONDS)))
        contexts = list(self._active.values())
        for ctx in contexts:
            if ctx.phase == "running":
                self._start_destroy(
                    ctx,
                    grace=grace,
                    hook_timeout=min(self._hook_bound("onDestroy"), budget * SHUTDOWN_HOOK_SHARE),
                    close_timeout=budget * SHUTDOWN_CLOSE_SHARE,
                    hook_input=None,
                    cause="shutdown",
                )
                continue
            if ctx.phase == "creating" and ctx.task is not None and not ctx.task.done():
                ctx.task.cancel()
            elif ctx.session is not None:  # already closing: hurry claude to the same grace
                self._spawn(ctx.session.stop(grace))
        waits: list[asyncio.Future[Any]] = [
            asyncio.ensure_future(ctx.closed.wait()) for ctx in contexts
        ]
        waits.extend(self._tasks)
        waits.append(terminals)
        if waits:
            await asyncio.wait(waits, timeout=budget * SHUTDOWN_STOP_SHARE)
        # Past the stop share: cancel what is left, then kill whatever claude still runs.
        late = [
            task
            for task in (*waits, *(ctx.task for ctx in contexts if ctx.task is not None))
            if not task.done()
        ]
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)
        leftovers = list(self._active.values())
        for ctx in leftovers:
            log.warning(
                "session %s: not stopped within the shutdown bound, killing", ctx.session_id
            )
        close_timeout = budget * SHUTDOWN_KILL_CLOSE_SHARE
        await asyncio.gather(
            *(self._abandon(ctx, close_timeout, cause="shutdown") for ctx in leftovers),
            return_exceptions=True,
        )
        await self.stop_peers(max(deadline - loop.time(), 0.0))
        remaining = max(deadline - loop.time(), 0.0)
        await asyncio.gather(
            *(d.drain(remaining) for d in self._dispatchers), return_exceptions=True
        )

    # ------------------------------------------------------------------ internals

    def _commands_for(self, meta: Mapping[str, Any]) -> CommandsConfig:
        """The service `sessions.commands` with the session's persisted override applied."""
        stored = meta.get("commands")
        try:
            override = CommandsOverride.model_validate(stored) if stored else None
        except ValidationError:
            log.warning(
                "session %s: persisted commands override is invalid", meta.get("session_id")
            )
            override = None
        return effective_commands(self.cfg.sessions.commands, override)

    def _stop_cause(self) -> StopCause:
        """`shutdown` while the service shuts down, else `stop`."""
        return "shutdown" if self._closing else "stop"

    def _check_open(self) -> None:
        if self._closing:
            raise InvalidState(None, "shutting_down", "the service is shutting down")

    def _check_peers_joined(self) -> None:
        if not self._peers_joined:
            raise InvalidState(None, "peers_joining", "peers joining")

    def _check_reserved_mcp(self, req: CreateSessionRequest) -> None:
        override = req.commands
        if override is None or not override.agent or "ccw" not in self.cfg.claude.mcp_servers:
            return
        raise InvalidRequest(
            "commands.agent: claude.mcp_servers.ccw: "
            "the name ccw is reserved for the ccw command server"
        )

    def _check_capacity(self) -> None:
        live = sum(ctx.phase in ("creating", "running") for ctx in self._active.values())
        if live >= self.cfg.sessions.max_sessions:
            raise TooManySessions(self.cfg.sessions.max_sessions)

    def _merge_env(self, override: Any) -> Any:
        try:
            merged = self.cfg.claude.env.merged(override)
        except ValidationError as exc:
            raise InvalidRequest(f"env: {exc}") from exc
        for warning in merged.warnings():
            log.warning("%s", warning)
        return merged

    def _activate(self, meta: dict[str, Any], override: Any, claude_env: Any) -> _Active:
        """Register a session as active (no await since the capacity check)."""
        ctx = _Active(
            meta=meta,
            session_dir=self._session_dir(str(meta["session_id"])),
            override=override,
            claude_env=claude_env,
            hook_token=secrets.token_urlsafe(32),
        )
        self.redactor.add([*claude_env.secret_values(), ctx.hook_token])
        self.redactor.add(listed_values(claude_env.to_env(), self.cfg.claude.secret_env), min_len=1)
        ctx.task = asyncio.current_task()
        self._active[ctx.session_id] = ctx
        if self.metrics is not None:
            self.metrics.session_opened()
        return ctx

    def _new_session_id(self) -> str:
        while True:
            session_id = "ses_" + secrets.token_hex(6)
            if session_id not in self._active and not self._session_dir(session_id).exists():
                return session_id

    def _session_dir(self, session_id: str) -> Path:
        return self._root / session_id

    def _read_meta(self, session_id: str) -> dict[str, Any]:
        if not SESSION_ID_RE.match(session_id or ""):
            raise SessionNotFound(session_id)
        try:
            meta = json.loads((self._session_dir(session_id) / META_FILE).read_text())
        except (OSError, ValueError) as exc:
            raise SessionNotFound(session_id) from exc
        if not isinstance(meta, dict) or meta.get("session_id") != session_id:
            raise SessionNotFound(session_id)
        return meta

    def _scan(self) -> list[dict[str, Any]]:
        out = []
        for path in sorted(self._root.glob(f"*/{META_FILE}")):
            with contextlib.suppress(SessionNotFound):
                out.append(self._read_meta(path.parent.name))
        return out

    def _write_meta(self, session_id: str, meta: dict[str, Any]) -> None:
        path = self._session_dir(session_id) / META_FILE
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write(path, json.dumps(meta, indent=2, sort_keys=True) + "\n")

    def _save(self, ctx: _Active) -> None:
        ctx.meta["updated_at"] = now_iso()
        ctx.meta["last_activity_at"] = self._last_activity_iso(ctx)
        self._write_meta(ctx.session_id, ctx.meta)

    def _set_step(self, ctx: _Active, step: str) -> None:
        ctx.meta["step"] = step
        self._save(ctx)

    def _on_session_state(self, ctx: _Active, state: str) -> None:
        if ctx.phase != "running":
            return
        ctx.meta["state"] = state
        with contextlib.suppress(Exception):
            self._save(ctx)
        if state == "dead":  # out of restarts: release the slot, keep the files
            self._spawn(self._retire(ctx))

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        """A manager-level task (destroy, release, hurry) that shutdown waits for."""
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def _track(self, ctx: _Active, coro: Any) -> None:
        task = asyncio.ensure_future(coro)
        ctx.background.add(task)
        task.add_done_callback(ctx.background.discard)

    def _dispatcher(self, ctx: _Active) -> HookDispatcher:
        """The session's dispatcher; hooks run in the workdir once it exists."""
        cwd = ctx.workdir if ctx.workdir is not None and ctx.workdir.is_dir() else None
        if cwd is None:
            cwd = ctx.session_dir if ctx.session_dir.is_dir() else Path(self._root)
        if ctx.dispatcher is None or ctx.dispatcher_cwd != cwd:
            state_dir = ctx.session_dir / "hook-state"
            state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            state_dir.chmod(0o700)
            ctx.dispatcher = HookDispatcher(
                self.cfg.hooks,
                self.redactor,
                base_env=self.service_env,
                default_cwd=cwd,
                config_dir=ctx.config_dir,
                state_dir=state_dir,
                api_url=self.api_url,
            )
            ctx.dispatcher_cwd = cwd
            self._dispatchers.add(ctx.dispatcher)
        return ctx.dispatcher

    async def _fire(self, ctx: _Active, event: str, data: Mapping[str, Any]) -> HookOutcome:
        payload = build_payload(
            event,
            session_id=ctx.session_id,
            claude_session_id=str(ctx.meta.get("claude_session_id") or ""),
            turn_id=None,
            workdir=str(ctx.workdir or ""),
            data=data,
        )
        try:
            return await self._dispatcher(ctx).fire(event, payload)
        except Exception:  # noqa: BLE001 - user hooks never break the manager
            log.exception("session %s: firing %s failed", ctx.session_id, event)
            return HookOutcome()

    def _emit(self, ctx: _Active, type: str, data: dict[str, Any]) -> None:
        if ctx.event_log is None:
            return
        try:
            ctx.event_log.append(type, self.redactor.redact_obj(data))
        except Exception:
            log.exception("session %s: emitting %s failed", ctx.session_id, type)

    def _hook_bound(self, event: str) -> float:
        """How long the awaited actions of `event` can take (timeouts and webhook retries)."""
        bound = 0.0
        for action in self.cfg.hooks.for_event(event):
            retries = getattr(action, "retries", 0)
            bound = max(
                bound,
                action.timeout_seconds * (retries + 1) + RETRY_BASE_SECONDS * (2**retries - 1),
            )
        return bound + 1.0

    def _last_activity(self, ctx: _Active) -> float:
        """Newest event that is real activity: an idle-origin (auto-compact) run is not."""
        stamp = 0.0
        if ctx.event_log is not None:
            skip = ctx.router.idle_ranges() if ctx.router is not None else []
            for ev in reversed(ctx.event_log.last(self.cfg.limits.event_ring_size)):
                if not any(lo <= ev.seq <= hi for lo, hi in skip):
                    stamp = _epoch(ev.ts) or 0.0
                    break
        return max(stamp, ctx.activated)

    def _last_activity_iso(self, ctx: _Active) -> str:
        last = ctx.event_log.last(1) if ctx.event_log is not None else []
        if last:
            return last[0].ts
        return str(ctx.meta.get("last_activity_at") or ctx.meta.get("created_at") or now_iso())

    def _live_state(self, ctx: _Active) -> str:
        if ctx.session is None:
            return str(ctx.meta.get("state") or "creating")
        return str(ctx.session.snapshot()["state"])

    # ------------------------------------------------------------------ snapshots

    def _snapshot(self, ctx: _Active, state: str | None = None) -> dict[str, Any]:
        session = ctx.session
        live = session.snapshot() if session is not None else {}
        if state is None:
            if ctx.phase == "creating":
                state = "creating"
            elif ctx.phase == "closing":
                state = "dead" if ctx.meta.get("state") == "dead" else "stopped"
            else:
                state = str(live.get("state") or ctx.meta.get("state"))
        current = session.current_turn if session is not None else None
        turns = ctx.turns.list() if ctx.turns is not None else []
        return self._compose(
            ctx.meta,
            state=state,
            env=ctx.claude_env.redacted(self.cfg.claude.secret_env),
            turns_completed=sum(t.state == "completed" for t in turns),
            current=current,
            live=live,
            last_activity_at=self._last_activity_iso(ctx),
            outstanding_subagents=(
                ctx.router.outstanding_subagents if ctx.router is not None else 0
            ),
            context=ctx.router.context if ctx.router is not None else None,
        )

    def _persisted_snapshot(self, meta: dict[str, Any]) -> dict[str, Any]:
        session_id = str(meta["session_id"])
        try:
            env = self.cfg.claude.env.merged(
                ClaudeEnv.model_validate(meta.get("env") or {})
            ).redacted(self.cfg.claude.secret_env)
        except ValidationError:
            env = dict(meta.get("env") or {})
        turns = TurnStore(self._session_dir(session_id) / "turns.jsonl", readonly=True).list()
        return self._compose(
            meta,
            state=str(meta.get("state")),
            env=env,
            turns_completed=sum(t.state == "completed" for t in turns),
            current=None,
            live={},
            last_activity_at=meta.get("last_activity_at"),
        )

    @staticmethod
    def _compose(
        meta: dict[str, Any],
        *,
        state: str,
        env: dict[str, Any],
        turns_completed: int,
        current: Any,
        live: dict[str, Any],
        last_activity_at: str | None,
        outstanding_subagents: int = 0,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "session_id": meta["session_id"],
            "claude_session_id": meta.get("claude_session_id"),
            "name": meta.get("name"),
            "state": state,
            "step": meta.get("step"),
            "error": meta.get("error"),
            "bootstrap": meta.get("bootstrap") or {"steps": []},
            "waiting": live.get("waiting"),
            "workdir": meta.get("workdir"),
            "workdir_mode": meta.get("workdir_mode"),
            "model": meta.get("model"),
            "effort": meta.get("effort"),
            "created_at": meta.get("created_at"),
            "updated_at": meta.get("updated_at"),
            "last_activity_at": last_activity_at,
            "idle_since": live.get("idle_since") if state == "ready" else None,
            "turns_completed": turns_completed,
            "outstanding_subagents": outstanding_subagents,
            "current_turn_id": current.turn_id if current is not None else None,
            "stall_suspected_since": (
                current.stall_suspected_since if current is not None else None
            ),
            "last_fatal": live.get("last_fatal"),
            "permission_mode_state": live.get("permission_mode_state"),
            "permission_mode_reason": live.get("permission_mode_reason"),
            "auth_state": live.get("auth_state"),
            "auth_reason": live.get("auth_reason"),
            "restarts": live.get("restarts", 0),
            "pid": live.get("pid"),
            "context": dict(context) if context is not None else None,
            "env": env,
            "callbackUrl": meta.get("callbackUrl"),
        }
