# -*- coding: utf-8 -*-
"""Session router — create, list, update, delete, stream, and get messages."""

import asyncio
from contextlib import asynccontextmanager, suppress
import json
from typing import AsyncGenerator

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from ..._utils._common import _generate_id
from ..access import ResourceKind
from .._service._resource_config_service import ResourceConfigService
from ..deps import (
    get_chat_service,
    get_current_user_id,
    get_message_bus,
    get_resource_access_service,
    get_session_service,
    get_storage,
    get_workspace_manager,
)
from ._schema import (
    CreateSessionRequest,
    CreateSessionResponse,
    InterruptSessionResponse,
    ListMessagesResponse,
    ListSessionsResponse,
    SessionStatusResponse,
    SessionView,
    TeamDetailResponse,
    TeamMemberView,
    UpdateSessionRequest,
)
from ..message_bus import MessageBus, MessageBusKeys
from .._service import (
    AgentView,
    ResourceAccessService,
    ChatService,
    SessionService,
    SessionStatus,
    SessionProjection,
    SubagentHitlProjector,
)
from ..storage import (
    ChatModelConfig,
    RealtimeModelConfig,
    SessionKnowledgeConfig,
    TTSModelConfig,
    SessionConfig,
    SessionNaming,
    SessionRecord,
    StorageBase,
    TeamRecord,
)
from ...message import ToolCallState
from ...state import ToolContext
from ..storage._utils import _ensure_team_members, _resolve_team_leader
from ...event import CustomEvent
from ..workspace_manager import LocalWorkspaceManager, WorkspaceManagerBase
from ..workspace_manager._base import is_private_session_workspace, private_session_workspace


async def _build_team_detail(
    storage: StorageBase,
    access: ResourceAccessService,
    user_id: str,
    team: TeamRecord,
) -> TeamDetailResponse:
    """Resolve a team's leader agent + member agents into a
    :class:`TeamDetailResponse` for the session list endpoint.

    Args:
        storage (`StorageBase`):
            Application storage. Used to look up the leader session,
            each member agent, and each member's session.
        access (`ResourceAccessService`):
            Resolves roster agents against the viewer's current grants.
        user_id (`str`):
            The owner user id.
        team (`TeamRecord`):
            The team to resolve. Caller has already loaded it.

    Returns:
        `TeamDetailResponse`:
            The team plus its resolved leader and member agents (each
            member paired with its session id when available).
    """
    leader_agent: AgentView | None = None
    leader = await _resolve_team_leader(storage, user_id, team)
    if leader is not None:
        leader_agent = AgentView.model_validate(
            {
                **leader.agent.model_dump(),
                "editable": leader.agent.user_id == user_id,
            },
        )

    members: list[TeamMemberView] = []
    for member in await _ensure_team_members(storage, user_id, team):
        agent = await access.try_resolve_agent(user_id, member.agent_id)
        if agent is None or agent.user_id != member.owner_id:
            continue
        # Use the member's team-scoped session id directly; an invited
        # agent has multiple sessions and only ``member.session_id``
        # belongs to this team. A member whose owner is not the current
        # user was invited from another user's pool — read-only here.
        members.append(
            TeamMemberView(
                agent=AgentView.model_validate(
                    {
                        **agent.model_dump(),
                        "editable": member.owner_id == user_id,
                    },
                ),
                session_id=member.session_id,
            ),
        )

    return TeamDetailResponse(
        team=team,
        leader_agent=leader_agent,
        members=members,
    )


session_router = APIRouter(
    prefix="/sessions",
    tags=["sessions"],
    responses={404: {"description": "Not found"}},
)


async def _ensure_credential_exists(
    access: ResourceAccessService,
    user_id: str,
    config: ChatModelConfig | RealtimeModelConfig | TTSModelConfig | None,
) -> None:
    """Validate that the credential referenced by ``config`` is visible to
    the given user (own or shared). No-op when ``config`` is ``None``.

    Args:
        access (`ResourceAccessService`): Injected access service.
        user_id (`str`): The authenticated user ID.
        config (`ChatModelConfig | RealtimeModelConfig | TTSModelConfig | \
            None`): Model config to validate. Pass ``None`` to skip the check.

    Raises:
        `HTTPException`: 404 if the credential does not exist or is not
            visible to the user.
    """
    if config is None:
        return
    # ``get_resource`` raises 404 when the credential is neither owned
    # nor shared to the viewer — exactly the semantics we want.
    await access.get_resource(
        user_id,
        ResourceKind.CREDENTIAL,
        config.credential_id,
    )


async def _ensure_knowledge_bases_exist(
    access: ResourceAccessService,
    user_id: str,
    config: SessionKnowledgeConfig | None,
) -> None:
    """Validate every KB id in ``config`` is visible to the given user.

    No-op when ``config`` is ``None`` or its ``knowledge_base_ids``
    list is empty.

    Args:
        access (`ResourceAccessService`): Injected access service.
        user_id (`str`): The authenticated user ID.
        config (`SessionKnowledgeConfig | None`):
            Knowledge config to validate.  Pass ``None`` to skip.

    Raises:
        `HTTPException`: 404 if any KB id is not visible to the user.
    """
    if config is None or not config.knowledge_base_ids:
        return
    for kb_id in config.knowledge_base_ids:
        await access.get_resource(
            user_id,
            ResourceKind.KNOWLEDGE_BASE,
            kb_id,
        )


@session_router.get(
    "/",
    response_model=ListSessionsResponse,
    summary="List sessions for an agent",
)
async def list_sessions(
    agent_id: str = Query(description="Filter sessions by agent ID."),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    access: ResourceAccessService = Depends(get_resource_access_service),
    message_bus: MessageBus = Depends(get_message_bus),
) -> ListSessionsResponse:
    """Return all sessions for an agent as enriched
    :class:`SessionView` entries.

    Each entry bundles what the chat UI needs to render without
    follow-up requests: the session record, its status, and — when
    the session participates in a team — the resolved team detail
    (leader agent + member agents with their session ids).

    The record arrives trimmed: ``state.context``, ``state.summary``
    and ``state.tool_context`` are cleared, since they hold the model's
    conversation and every file it has read. Fetch a session's messages
    from ``GET /sessions/{id}/messages`` instead.

    Args:
        agent_id (`str`):
            Agent whose sessions to list. May be an agent shared to
            the viewer through :class:`ResourceAccessPolicyBase`;
            the returned sessions are still the viewer's own.
        user_id (`str`):
            Injected authenticated user ID.
        storage (`StorageBase`):
            Injected storage backend.
        access (`ResourceAccessService`):
            Injected resource access service; used to validate that
            the target agent is visible to the viewer.
        message_bus (`MessageBus`):
            Injected message bus (used for ``session_is_running``).

    Returns:
        `ListSessionsResponse`:
            Enriched session views and their count.

    Raises:
        `HTTPException`: 404 if the agent is not visible to the caller.
    """
    # Verify visibility (own or shared) — raises 404 otherwise. Sessions
    # themselves are always looked up under ``user_id``, so a viewer
    # only ever sees their own runs of a shared agent.
    await access.resolve_agent(user_id, agent_id)

    summaries = await storage.list_session_summaries(user_id, agent_id)
    views: list[SessionView] = []
    for summary in summaries:
        session = summary.session
        team_detail = None
        if session.team_id:
            team_record = await storage.get_team(user_id, session.team_id)
            if team_record is not None:
                team_detail = await _build_team_detail(
                    storage,
                    access,
                    user_id,
                    team_record,
                )
        is_running = await message_bus.is_locked(
            MessageBusKeys.session_lock(session.id),
        )
        # Derived before the trim below, which drops the context it reads.
        session_status = (
            SessionStatus.RUNNING
            if is_running
            else SessionStatus(summary.parked_status)
        )
        views.append(
            SessionView(
                # ``context`` is the conversation the model sees,
                # ``summary`` its compressed form, and ``tool_context``
                # caches every file read — megabytes a session, none of
                # which a sidebar renders.
                session=session.model_copy(
                    update={
                        "state": session.state.model_copy(
                            update={
                                "context": [],
                                "summary": "",
                                "tool_context": ToolContext(),
                            },
                        ),
                    },
                ),
                is_running=is_running,
                status=session_status,
                team=team_detail,
            ),
        )
    return ListSessionsResponse(sessions=views, total=len(views))


@session_router.post(
    "/",
    response_model=CreateSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a new session",
)
async def create_session(
    body: CreateSessionRequest,
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
    access: ResourceAccessService = Depends(get_resource_access_service),
) -> CreateSessionResponse:
    """Create a new session with the given agent and workspace binding.

    Args:
        body (`CreateSessionRequest`): Agent, workspace, and model config.
        user_id (`str`): Injected authenticated user ID.
        storage (`StorageBase`): Injected storage backend.
        workspace_manager (`WorkspaceManagerBase`): Injected workspace
            manager; consulted via
            :meth:`WorkspaceManagerBase.assign_workspace_id` to fill in
            ``workspace_id`` when the request body omits it.
        access (`ResourceAccessService`): Injected access service.

    Returns:
        `CreateSessionResponse`: The session identifier and initial view.

    Raises:
        `HTTPException`: 404 if the agent / credential / knowledge base
            is not visible to the caller.
    """
    # Agent must be visible to the caller (own or shared).
    agent = await access.resolve_agent(user_id, body.agent_id)
    from ..storage._agent_defaults import MODEL_FIELDS
    inherited = [key for key in MODEL_FIELDS if key not in body.model_fields_set]
    resource_config = await ResourceConfigService(
        storage, access
    ).validate_config(
        user_id,
        user_id,
        body.resource_config,
        agent_config=agent.data.resource_config,
    )

    # Sharing an agent does not implicitly share its credentials or KBs.
    # Validate the effective defaults too, while preserving explicit nulls.
    for field in MODEL_FIELDS:
        value = (
            getattr(agent.data.defaults, field)
            if agent.data.defaults is not None and field in inherited
            else getattr(body, field)
        )
        if field == "knowledge_config":
            await _ensure_knowledge_bases_exist(access, user_id, value)
        else:
            await _ensure_credential_exists(access, user_id, value)

    if body.workspace_id and (body.private_workspace or is_private_session_workspace(body.workspace_id)):
        raise HTTPException(422, "A private session workspace cannot be supplied as a shared binding.")
    session_id = _generate_id() if body.private_workspace else None
    if body.private_workspace:
        if not isinstance(workspace_manager, LocalWorkspaceManager):
            raise HTTPException(422, "Private session directories require a local workspace manager.")
        resolved_workspace_id = private_session_workspace(user_id, body.agent_id, session_id)
    else:
        resolved_workspace_id = body.workspace_id or await workspace_manager.assign_workspace_id(
            user_id=user_id, agent_id=body.agent_id, session_id=_generate_id(),
        )

    session_record = await storage.upsert_session(
        user_id=user_id,
        agent_id=body.agent_id,
        session_id=session_id,
        config=SessionConfig(
            workspace_id=resolved_workspace_id,
            **({"inherited_fields": [*inherited, "permission_mode"]}
               if agent.data.defaults is not None else {}),
            resource_config=resource_config,
            chat_model_config=body.chat_model_config,
            fallback_chat_model_config=body.fallback_chat_model_config,
            tts_model_config=body.tts_model_config,
            realtime_model_config=body.realtime_model_config,
            knowledge_config=body.knowledge_config,
            # A caller that named the session owns that name; anything
            # else starts on the creation timestamp and is the server's
            # to replace once the conversation says what it is about.
            naming=SessionNaming(auto=body.name is None),
            **({"name": body.name} if body.name is not None else {}),
        ),
    )
    return CreateSessionResponse(
        session_id=session_record.id,
        view=SessionView(
            session=session_record,
            is_running=False,
            status=SessionStatus.IDLE,
        ),
    )


@session_router.delete(
    "/{session_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a session",
)
async def delete_session(
    session_id: str,
    agent_id: str = Query(description="Agent the session belongs to."),
    user_id: str = Depends(get_current_user_id),
    session_service: SessionService = Depends(get_session_service),
) -> None:
    """Permanently delete a session and all its associated state.

    Cancels any in-flight chat run for this session (and for every
    worker session if this one is a team leader) before dropping
    storage records and bus state. The cancel path is cross-process:
    whichever worker is actually running the session will receive the
    cancel broadcast and abort.

    Args:
        session_id (`str`): The session to delete.
        agent_id (`str`): The agent the session belongs to.
        user_id (`str`): Injected authenticated user ID.
        session_service (`SessionService`): Injected session service.

    Raises:
        `HTTPException`: 404 if the session does not exist or does not belong
            to the authenticated user.
    """
    deleted = await session_service.delete_session(
        user_id,
        agent_id,
        session_id,
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )


@session_router.post(
    "/{session_id}/interrupt",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Interrupt a running or HITL-parked chat run for a session",
    responses={
        404: {"description": "Session not found."},
    },
)
async def interrupt_session(
    session_id: str,
    agent_id: str = Query(description="Agent the session belongs to."),
    user_id: str = Depends(get_current_user_id),
    chat_service: ChatService = Depends(get_chat_service),
) -> InterruptSessionResponse:
    """Request interruption of an in-progress reply for a session.

    Thin HTTP wrapper around :meth:`ChatService.interrupt`; see that
    method for the running vs not-running dispatch. Idempotent — an
    idle target session is a silent no-op at the agent layer.

    Args:
        session_id: The session whose reply should be interrupted.
        agent_id: The agent that owns the session.
        user_id: Injected authenticated user id.
        chat_service: Injected chat service.

    Returns:
        202 with :class:`InterruptSessionResponse` echoing the
        session id.

    Raises:
        HTTPException: 404 if the session does not exist.
    """
    try:
        await chat_service.interrupt(user_id, session_id, agent_id)
    except LookupError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e),
        ) from e
    return InterruptSessionResponse(session_id=session_id)


@session_router.patch(
    "/{session_id}",
    response_model=SessionRecord,
    summary="Update a session",
)
async def update_session(
    session_id: str,
    body: UpdateSessionRequest,
    agent_id: str = Query(description="Agent the session belongs to."),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    access: ResourceAccessService = Depends(get_resource_access_service),
    message_bus: MessageBus = Depends(get_message_bus),
) -> SessionRecord:
    """Update the configuration of an existing session.

    Rejected while a chat run holds the session: the agent snapshots
    its configuration once at run start, so a mid-run change would be
    ignored for the current reply anyway — and writing it would race
    the run's own state persistence.

    Args:
        session_id (`str`): The session to update.
        body (`UpdateSessionRequest`): Fields to update.
        user_id (`str`): Injected authenticated user ID.
        storage (`StorageBase`): Injected storage backend.
        access (`ResourceAccessService`): Injected access service.
        message_bus (`MessageBus`): Injected message bus; used to
            detect an in-flight run.

    Returns:
        `SessionRecord`: The full session record after the update.

    Raises:
        `HTTPException`: 404 if the session does not exist, or if the
            referenced credential / KB is not visible to the caller;
            409 if a chat run is currently active on the session.
    """
    existing = await storage.get_session(user_id, agent_id, session_id)
    if existing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )

    # Checked after the 404 so a missing session reports as missing, and
    # before the validation round trips below so we fail fast.
    if body.model_fields_set - {
        "resource_config"
    } and await message_bus.is_locked(MessageBusKeys.session_lock(session_id)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Cannot modify session configuration while the session "
                "is running."
            ),
        )

    await _ensure_credential_exists(access, user_id, body.chat_model_config)
    await _ensure_credential_exists(
        access,
        user_id,
        body.fallback_chat_model_config,
    )
    await _ensure_credential_exists(access, user_id, body.tts_model_config)
    await _ensure_credential_exists(
        access,
        user_id,
        body.realtime_model_config,
    )
    await _ensure_knowledge_bases_exist(
        access,
        user_id,
        body.knowledge_config,
    )

    if body.inherit_defaults:
        from ..storage._agent_defaults import DEFAULT_FIELDS, MODEL_FIELDS
        if not set(body.inherit_defaults) <= set(DEFAULT_FIELDS):
            raise HTTPException(422, "Unknown default field.")
        if set(body.inherit_defaults) & body.model_fields_set:
            raise HTTPException(422, "Cannot inherit and override the same field.")
        agent = await access.resolve_agent(user_id, agent_id)
        if agent.data.defaults is None:
            raise HTTPException(409, "请先在智能体管理中保存默认配置。")
        for field in set(body.inherit_defaults) & set(MODEL_FIELDS):
            value = getattr(agent.data.defaults, field)
            if field == "knowledge_config":
                await _ensure_knowledge_bases_exist(access, user_id, value)
            else:
                await _ensure_credential_exists(access, user_id, value)

    # PATCH semantics: only fields explicitly present in the request body are
    # applied. ``exclude_unset=True`` lets clients distinguish "leave
    # unchanged" (omit) from "clear" (send ``null``) — required for clearing
    # ``fallback_chat_model_config``.
    config_updates = body.model_dump(
        exclude_unset=True,
        exclude={"permission_mode", "inherit_defaults"},
    )
    # An explicit rename settles the name for good — auto-naming must
    # not overwrite what the user just typed.
    if "name" in config_updates:
        config_updates["naming"] = {
            **existing.config.naming.model_dump(),
            "auto": False,
        }

    if "resource_config" in config_updates:
        if body.resource_config is None:
            raise HTTPException(422, "resource_config must be an object.")
        agent = await access.resolve_agent(user_id, agent_id)
        validated = await ResourceConfigService(
            storage, access
        ).validate_config(
            user_id,
            user_id,
            body.resource_config,
            existing.config.resource_config,
            agent.data.resource_config,
        )
        config_updates["resource_config"] = validated.model_dump()

    def mutate(latest):
        if (
            "resource_config" in config_updates
            and latest.config.resource_config
            != existing.config.resource_config
        ):
            raise HTTPException(
                409,
                "Resource bindings changed. Reload the session before saving.",
            )
        inherited = set(latest.config.inherited_fields)
        inherited.difference_update(body.model_fields_set)
        if body.inherit_defaults is not None:
            inherited.update(body.inherit_defaults)
        config_updates["inherited_fields"] = sorted(inherited)
        latest.config = SessionConfig.model_validate(
            {**latest.config.model_dump(mode="json"), **config_updates},
        )
        if body.permission_mode is not None:
            latest.state.permission_context.mode = body.permission_mode

    await storage.mutate_session(user_id, agent_id, session_id, mutate)
    return await storage.get_session(user_id, agent_id, session_id)


# ----------------------------------------------------------------------
# Messages: fetch persisted messages for a session
# ----------------------------------------------------------------------


@session_router.get(
    "/{session_id}/messages",
    response_model=ListMessagesResponse,
    summary="List messages for a session",
)
async def list_messages(
    session_id: str,
    agent_id: str = Query(description="Agent the session belongs to."),
    before: str | None = Query(
        None,
        description=(
            "A message ID used as the pagination cursor. Omit to get "
            "the latest page. Provide a message ID from a previous "
            "response to load older messages."
        ),
    ),
    offset: int | None = Query(
        None,
        deprecated=True,
        description=(
            "**Deprecated.** Use ``before`` for cursor-based pagination. "
            "This parameter is always ignored."
        ),
    ),
    limit: int = Query(50, ge=1, le=200, description="Max messages."),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    message_bus: MessageBus = Depends(get_message_bus),
    session_service: SessionService = Depends(get_session_service),
) -> ListMessagesResponse:
    """Return persisted messages for a session with cursor-based
    pagination.

    Args:
        session_id: The session to query.
        agent_id: Agent the session belongs to.
        before: A message ID used as the pagination cursor. Omit for
            the latest page; provide a message ID from a previous
            response to load older messages.
        offset: **Deprecated.** Numeric offset, always ignored. Still
            accepted for backward compatibility.
        limit: Maximum number of messages to return.
        user_id: Injected authenticated user ID.
        storage: Injected storage backend.
        message_bus: Injected message bus.

    Returns:
        Messages, their replay cursor, running status, and whether more
        pages exist.
    """
    summary = await storage.get_session_summary(user_id, agent_id, session_id)
    if summary is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )

    # Forward deprecated offset via kwargs so storage can warn.
    if before is None and offset is None and summary.parked_status == SessionStatus.AWAITING_EXTERNAL_RESULT:
        await session_service.recover_waiting(summary, user_id, agent_id, session_id)
    extra: dict = {}
    if offset is not None:
        extra["offset"] = offset

    event_cursor = None
    if before is not None or offset is not None:
        messages, has_more = await storage.list_messages(
            user_id,
            session_id,
            limit=limit,
            before=before,
            **extra,
        )
    else:
        checkpoint_key = MessageBusKeys.session_event_checkpoint(session_id)
        async with message_bus.acquire_lock(
            MessageBusKeys.session_event_checkpoint_lock(session_id),
            ttl_secs=(MessageBusKeys.SESSION_EVENT_CHECKPOINT_LOCK_TTL_SECS),
        ):
            event_cursor = await message_bus.registry_get(
                checkpoint_key,
                MessageBusKeys.SESSION_EVENT_CURSOR_FIELD,
            )
            messages, has_more = await storage.list_messages(
                user_id,
                session_id,
                limit=limit,
                before=before,
                **extra,
            )
    return ListMessagesResponse(
        messages=messages,
        event_cursor=event_cursor,
        is_running=await message_bus.is_locked(
            MessageBusKeys.session_lock(session_id),
        ),
        has_more=has_more,
    )


# ----------------------------------------------------------------------
# Status probe: unified session status (cluster liveness + parking state)
# ----------------------------------------------------------------------


@session_router.get(
    "/{session_id}/status",
    response_model=SessionStatusResponse,
    summary="Probe the session's high-level status",
)
async def get_session_status(
    session_id: str,
    agent_id: str = Query(description="Agent the session belongs to."),
    user_id: str = Depends(get_current_user_id),
    session_service: SessionService = Depends(get_session_service),
) -> SessionStatusResponse:
    """Return the unified :class:`SessionStatus` for a session.

    Ownership validation, cluster-liveness probing, and parked-state
    derivation are all delegated to
    :meth:`SessionService.get_session_status` — see that method for
    the precedence rules that collapse the two orthogonal signals
    (message-bus run lock + persisted context tail) into a single
    four-valued enum.

    Args:
        session_id (`str`):
            The session to probe.
        agent_id (`str`):
            The agent that owns the session (ownership validation).
        user_id (`str`):
            Injected authenticated user ID.
        session_service (`SessionService`):
            Injected session service. Owns both storage and message
            bus dependencies so the composed answer is derived in a
            single layer.

    Returns:
        `SessionStatusResponse`:
            The probed session id and its unified status.

    Raises:
        `HTTPException`: 404 if the session does not exist or does not
            belong to the authenticated user.
    """
    session_status = await session_service.get_session_status(
        user_id,
        agent_id,
        session_id,
    )
    if session_status is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )
    return SessionStatusResponse(
        session_id=session_id,
        status=session_status,
    )


# ----------------------------------------------------------------------
# Stream: live SSE connection for session events
# ----------------------------------------------------------------------

# SSE heartbeat comment frames keep idle streams open through proxies.
_HEARTBEAT_INTERVAL_SECS = 30
_SUBSCRIBE_TIMEOUT_SECS = 5.0
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


@asynccontextmanager
async def _subscribe_live_events(
    message_bus: MessageBus,
    key: str,
) -> AsyncGenerator[asyncio.Queue[dict | None], None]:
    """Buffer live events while the stream sends its initial frames."""
    ready = asyncio.Event()
    queue: asyncio.Queue[dict | None] = asyncio.Queue()

    async def feed() -> None:
        try:
            async for event in message_bus.subscribe(key, on_ready=ready.set):
                queue.put_nowait(event)
        finally:
            queue.put_nowait(None)

    feeder = asyncio.create_task(feed())
    try:
        await asyncio.wait_for(ready.wait(), timeout=_SUBSCRIBE_TIMEOUT_SECS)
        yield queue
    finally:
        feeder.cancel()
        with suppress(asyncio.CancelledError):
            await feeder


@session_router.get(
    "/title-updates",
    summary="Subscribe to session title updates (SSE)",
)
async def stream_session_title_updates(
    user_id: str = Depends(get_current_user_id),
    message_bus: MessageBus = Depends(get_message_bus),
) -> StreamingResponse:
    """Notify the owner's chat page when an agent's session list changes."""
    return _session_updates_response(message_bus, user_id, include_activity=False)


@session_router.get("/updates", summary="Subscribe to the owner's session updates (SSE)")
async def stream_session_updates(
    user_id: str = Depends(get_current_user_id),
    message_bus: MessageBus = Depends(get_message_bus),
) -> StreamingResponse:
    """Recover recent completions, then stream live activity and titles."""
    return _session_updates_response(message_bus, user_id, include_activity=True)


def _session_updates_response(
    message_bus: MessageBus, user_id: str, *, include_activity: bool,
) -> StreamingResponse:
    async def stream() -> AsyncGenerator[str, None]:
        key = MessageBusKeys.session_updates(user_id)
        async with _subscribe_live_events(message_bus, key) as queue:
            replayed: set[str] = set()
            if include_activity:
                # Subscribe first so a completion cannot be lost between
                # reading the journal and starting live delivery.
                entries = await message_bus.log_read(
                    key, max_count=MessageBusKeys.SESSION_COMPLETION_REPLAY_MAX_LEN * 2,
                )
                for entry_id, event in entries:
                    replayed.add(entry_id)
                    payload = {**event, "replayed": True}
                    yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
            yield 'data: {"type":"ready"}\n\n'
            while True:
                try:
                    event = await asyncio.wait_for(
                        queue.get(), timeout=_HEARTBEAT_INTERVAL_SECS,
                    )
                except asyncio.TimeoutError:
                    yield ":\n\n"
                    continue
                if event is None:
                    break
                if event.get("_entry_id") in replayed or (
                    not include_activity and event.get("type") != "title_updated"
                ):
                    continue
                payload = {key: value for key, value in event.items() if key != "_entry_id"}
                yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    return StreamingResponse(
        stream(), media_type="text/event-stream", headers=_SSE_HEADERS,
    )


async def _worker_still_asking(
    storage: StorageBase,
    user_id: str,
    worker_agent_id: str,
    worker_session_id: str,
    reply_id: str,
) -> bool:
    """Return whether a worker session is still parked on the ASKING
    tool call identified by ``reply_id``.

    This is the reconcile-on-read check (design §3.5): the worker
    session's own ``state.context`` is the single source of truth for
    "does this confirmation still need answering". A leader-side
    pending projection whose worker has already resolved / cancelled
    the call is a ghost and must not be replayed.

    Mirrors the wakeup guard in
    :meth:`ChatService._run_impl` — a request is "still asking" when
    the tail ``AssistantMsg`` of the worker carries a tool call in
    ``ASKING`` or ``SUBMITTED`` state for the matching ``reply_id``.

    Args:
        storage (`StorageBase`):
            Application storage.
        user_id (`str`):
            The owner user id.
        worker_agent_id (`str`):
            The worker agent that owns the session.
        worker_session_id (`str`):
            The worker session to inspect.
        reply_id (`str`):
            The reply id the pending request belongs to.

    Returns:
        `bool`:
            ``True`` if the worker is still awaiting confirmation for
            ``reply_id``; ``False`` otherwise (resolved, cancelled, or
            the session/record is gone).
    """
    session = await storage.get_session(
        user_id,
        worker_agent_id,
        worker_session_id,
    )
    if session is None or not session.state.context:
        return False
    last_msg = session.state.context[-1]
    if last_msg.role != "assistant" or last_msg.id != reply_id:
        return False
    return any(
        tc.state in (ToolCallState.ASKING, ToolCallState.SUBMITTED)
        for tc in last_msg.get_content_blocks("tool_call")
    )


@session_router.get(
    "/{session_id}/stream",
    summary="Subscribe to a session's event stream (SSE)",
    response_description="Server-Sent Events stream of AgentEvent objects",
)
async def stream_session_events(
    session_id: str,
    agent_id: str = Query(description="Agent the session belongs to."),
    after: str | None = Query(
        None,
        description=("Replay only events after this checkpoint cursor."),
    ),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    message_bus: MessageBus = Depends(get_message_bus),
) -> StreamingResponse:
    """Subscribe to a session's live event stream.

    Returns a ``text/event-stream`` that first replays any buffered
    events from the current run's replay log (if a run is in progress
    or just finished), then streams live events as they are produced
    by :meth:`ChatService.run`. The connection stays open
    until the client disconnects — subsequent runs on the same session
    are delivered over the same connection.

    A heartbeat comment frame (``:\\n\\n``) is sent every 30 seconds to
    keep the connection alive through reverse proxies.

    Args:
        session_id (`str`):
            The session to subscribe to.
        agent_id (`str`):
            The agent that owns the session (used for ownership
            validation).
        after (`str | None`):
            Persisted replay cursor returned by the messages endpoint.
        user_id (`str`):
            Injected authenticated user id.
        storage (`StorageBase`):
            Injected storage backend (ownership check only).
        message_bus (`MessageBus`):
            Injected message bus (replay + live subscription).

    Returns:
        `StreamingResponse`:
            SSE stream of AgentEvent frames + periodic heartbeats.
    """
    summary = await storage.get_session_summary(user_id, agent_id, session_id)
    if summary is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{session_id}' not found.",
        )

    async def _sse_generator() -> AsyncGenerator[str, None]:
        events_key = MessageBusKeys.session_events(session_id)
        # Subscribe first, then replay. Events arriving across that seam
        # are present in both paths and deduplicated by entry id.
        async with _subscribe_live_events(message_bus, events_key) as queue:
            seen_entry_ids: set[str] = set()
            for entry_id, event in await message_bus.log_read(
                events_key,
                since=after,
                max_count=MessageBusKeys.SESSION_REPLAY_MAX_LEN,
            ):
                seen_entry_ids.add(str(entry_id))
                yield f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

            # Inject pending subagent HITL cards projected onto this
            # session as a team leader. These live in a durable registry,
            # outside the replay log.
            projection = SessionProjection(message_bus)
            for payload in await projection.list(
                session_id,
                SubagentHitlProjector.KIND,
            ):
                if not await _worker_still_asking(
                    storage,
                    user_id,
                    payload["worker_agent_id"],
                    payload["worker_session_id"],
                    payload["reply_id"],
                ):
                    await projection.delete(
                        session_id,
                        SubagentHitlProjector.KIND,
                        SubagentHitlProjector.entry_id(
                            payload["worker_session_id"],
                            payload["reply_id"],
                        ),
                    )
                    continue
                custom = CustomEvent(
                    name=SubagentHitlProjector.EVT_REQUIRE,
                    value=payload,
                )
                data = json.dumps(
                    custom.model_dump(mode="json"),
                    ensure_ascii=False,
                )
                yield f"data: {data}\n\n"

            while True:
                try:
                    item = await asyncio.wait_for(
                        queue.get(),
                        timeout=_HEARTBEAT_INTERVAL_SECS,
                    )
                    if item is None:
                        break
                    entry_id = item.get("_entry_id")
                    if entry_id is not None:
                        entry_id = str(entry_id)
                        if entry_id in seen_entry_ids:
                            continue
                    payload = {
                        key: value
                        for key, value in item.items()
                        if key != "_entry_id"
                    }
                    data = json.dumps(payload, ensure_ascii=False)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ":\n\n"

    return StreamingResponse(
        _sse_generator(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
