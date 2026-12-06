# -*- coding: utf-8 -*-
"""The lifespan of the agent service."""

import asyncio
import socket
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from typing import TYPE_CHECKING, Any, AsyncIterator

from ._manager import (
    BackgroundTaskManager,
    CancelDispatcher,
    ChatRunRegistry,
    SchedulerManager,
    WakeupDispatcher,
)
from ._service import (
    ChannelService,
    CredentialBindingService,
    ChatService,
    IndexSweeper,
    IndexTaskConsumer,
    IndexWorker,
    KnowledgeBaseService,
    RealtimeService,
    ResourceAccessService,
    SessionService,
    SOPService,
    WorkspaceService,
)

if TYPE_CHECKING:
    from fastapi import FastAPI
else:
    FastAPI = Any


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Manage startup and shutdown of all application-wide resources.

    Every resource with a lifecycle is an async context manager and is
    entered through a single :class:`AsyncExitStack`. The stack tears
    them down in reverse order on shutdown — including when an entry
    later in the sequence raises during startup, so no resource leaks
    on partial failure.

    Service-layer ``ChatService`` and ``SessionService`` have no
    lifecycle of their own and are constructed inline.
    """
    storage = app.state.storage
    message_bus = app.state.message_bus
    workspace_manager = app.state.workspace_manager
    knowledge_base_manager = app.state.knowledge_base_manager
    blob_store = app.state.blob_store
    enable_index_worker = app.state.enable_index_worker
    enable_channel_worker = app.state.enable_channel_worker
    enable_scheduler = app.state.enable_scheduler
    resource_access_policy = app.state.resource_access_policy

    async with AsyncExitStack() as stack:
        await stack.enter_async_context(storage)
        # Resolve defaults through the same visibility policy as chat, before
        # schedulers/channels can create sessions for shared agents.
        resource_access_service = ResourceAccessService(
            storage=storage,
            policy=resource_access_policy,
        )
        app.state.resource_access_service = resource_access_service
        app.state.resource_service.access = resource_access_service
        storage.bind_session_agent_resolver(
            resource_access_service.try_resolve_agent,
        )
        stack.callback(storage.bind_session_agent_resolver, None)
        auth_service = getattr(app.state, "auth_service", None)
        if auth_service is not None:
            await stack.enter_async_context(auth_service)
        await stack.enter_async_context(message_bus)
        await stack.enter_async_context(workspace_manager)
        if knowledge_base_manager is not None:
            # ``KnowledgeBaseManagerBase.__aenter__`` enters the bound
            # vector store too, so a single context covers both.
            await stack.enter_async_context(knowledge_base_manager)
        if blob_store is not None:
            await stack.enter_async_context(blob_store)

        resource_service = app.state.resource_service
        # Registered before runtimes: connections close after their users.
        stack.push_async_callback(resource_service.close)

        # Hubs live as long as the process so each can hold one client
        # to its registry, instead of re-handshaking per catalog page.
        for hub in (
            *app.state.mcp_hubs.values(),
            *app.state.skill_hubs.values(),
        ):
            await stack.enter_async_context(hub)

        bg_manager = await stack.enter_async_context(
            BackgroundTaskManager(message_bus=message_bus),
        )
        app.state.background_task_manager = bg_manager

        # Per-process registry of in-flight chat-run asyncio tasks.
        # Entered before the wake-up + cancel dispatchers so they can
        # share the same registry; exited last so its shutdown can
        # cancel any leftover runs after the dispatchers stop.
        chat_run_registry = await stack.enter_async_context(ChatRunRegistry())
        app.state.chat_run_registry = chat_run_registry

        # Scheduler is independent of ChatService now (its fire path
        # pushes to inbox + enqueues wakeup via the bus), so we build it
        # before ChatService and inject it via the constructor.
        scheduler = await stack.enter_async_context(
            SchedulerManager(
                storage=storage,
                message_bus=message_bus,
                workspace_manager=workspace_manager,
                enabled=enable_scheduler,
                auth_service=auth_service,
            ),
        )
        app.state.scheduler_manager = scheduler

        # Channel wiring is built here (before ChatService) so the chat
        # service can hand the client factory to get_toolkit: a session
        # that came from a channel gets that channel's platform tools.
        # The clients hold no connection, so they exist in every process
        # regardless of who runs the dispatcher.
        from .channel import (
            ChannelClients,
            ChannelGateway,
            ChannelLifecycleDispatcher,
        )

        # Only wire the channel subsystem when channel types are
        # registered — otherwise the dispatcher's reconcile would hit
        # storage backends that don't implement channel methods.
        channel_type_registry = app.state.channel_type_registry
        channel_clients = None
        channel_dispatcher = None
        if channel_type_registry:
            channel_clients = await stack.enter_async_context(
                ChannelClients(
                    storage=storage,
                    message_bus=message_bus,
                    type_registry=channel_type_registry,
                ),
            )
            app.state.channel_service = ChannelService(
                storage=storage,
                message_bus=message_bus,
                type_registry=channel_type_registry,
            )
            # Binding sessions live in the bus and hold no connection,
            # so this is available wherever the channel API is.
            app.state.credential_binding_service = CredentialBindingService(
                message_bus=message_bus,
                type_registry=channel_type_registry,
            )
            # The dispatcher is what holds the long connections, so a
            # deployment that runs dedicated channel workers turns it
            # off here and every replica stays connection-free.
            if enable_channel_worker:
                channel_dispatcher = ChannelLifecycleDispatcher(
                    storage=storage,
                    message_bus=message_bus,
                    type_registry=channel_type_registry,
                    gateway=ChannelGateway(
                        storage=storage,
                        message_bus=message_bus,
                        workspace_manager=workspace_manager,
                        auth_service=auth_service,
                    ),
                )
        app.state.channel_clients = channel_clients
        app.state.channel_dispatcher = channel_dispatcher

        chat_service = ChatService(
            resource_service=resource_service,
            storage=storage,
            workspace_manager=workspace_manager,
            scheduler_manager=scheduler,
            background_task_manager=bg_manager,
            message_bus=message_bus,
            resource_access_service=resource_access_service,
            knowledge_base_manager=knowledge_base_manager,
            extra_agent_middlewares=app.state.extra_agent_middlewares,
            extra_agent_tools=app.state.extra_agent_tools,
            custom_subagent_templates=app.state.custom_subagent_templates,
            custom_agent_cls=app.state.custom_agent_cls,
            channel_clients=channel_clients,
        )
        app.state.chat_service = chat_service

        from ._service._message_queue import MessageQueueService
        message_queue_service = await stack.enter_async_context(MessageQueueService(
            storage, message_bus, chat_service, chat_run_registry,
            resource_access_service, auth_service,
        ))
        app.state.message_queue_service = message_queue_service
        chat_service.message_queue_service = message_queue_service

        app.state.realtime_service = RealtimeService(
            resource_service=resource_service,
            storage=storage,
            workspace_manager=workspace_manager,
            scheduler_manager=scheduler,
            background_task_manager=bg_manager,
            message_bus=message_bus,
            resource_access_service=resource_access_service,
            extra_agent_tools=app.state.extra_agent_tools,
            custom_subagent_templates=app.state.custom_subagent_templates,
            channel_clients=channel_clients,
        )

        app.state.session_service = SessionService(
            storage=storage,
            message_bus=message_bus,
            recoverable_tools=getattr(app.state, 'recoverable_background_tools', ()),
            workspace_manager=workspace_manager,
            resource_service=app.state.resource_service,
        )

        # On the stack so its detached advances stop before storage closes.
        sop_service = await stack.enter_async_context(
            SOPService(
                storage=storage,
                workspace_manager=workspace_manager,
                message_bus=message_bus,
                chat=chat_service,
                session_service=app.state.session_service,
            ),
        )
        app.state.sop_service = sop_service
        # So a turn resuming a step carries its run on.
        chat_service.sop_service = sop_service

        app.state.workspace_service = WorkspaceService(
            storage=storage,
            workspace_manager=workspace_manager,
            download_secret=app.state.download_secret,
        )

        # ---------------- Knowledge-base wiring ----------------
        knowledge_base_service = None
        if knowledge_base_manager is not None:
            # Indexing is uniformly driven by the message bus: the
            # service publishes an index-task entry, and a consumer
            # (in-process or in a dedicated worker process) drains it.
            #
            # * Embedded — ``enable_index_worker=True``: this lifespan
            #   additionally starts an :class:`IndexWorker` plus an
            #   :class:`IndexTaskConsumer` that subscribes to the same
            #   channel. The ``InMemoryMessageBus`` makes the round
            #   trip near-free; everything runs in one binary.
            #
            # * Dedicated — ``enable_index_worker=False``: this
            #   lifespan does NOT start a worker. One or more separate
            #   processes (``python -m agentscope.app.rag.index_worker``)
            #   run their own consumer + worker pair subscribed to the
            #   same channel.
            #
            # The sweeper STILL runs in the API process either way,
            # because the API is the only resource guaranteed to be
            # live whenever uploads happen — if the publish ever races
            # a worker restart the durable queue catches the task, and
            # if the queue write itself failed the sweeper eventually
            # re-enqueues from storage.
            if enable_index_worker:
                node_id = f"{socket.gethostname()}:{uuid.uuid4().hex[:8]}"
                worker = IndexWorker(
                    storage=storage,
                    blob_store=blob_store,
                    knowledge_base_manager=knowledge_base_manager,
                    parsers=app.state.knowledge_parsers,
                    chunkers=app.state.knowledge_chunkers,
                    node_id=node_id,
                )
                await stack.enter_async_context(
                    IndexTaskConsumer(
                        message_bus=message_bus,
                        worker=worker,
                    ),
                )

            sweeper = IndexSweeper(
                storage=storage,
                message_bus=message_bus,
            )
            await sweeper.start()
            stack.push_async_callback(sweeper.stop)

            knowledge_base_service = KnowledgeBaseService(
                storage=storage,
                knowledge_base_manager=knowledge_base_manager,
                blob_store=blob_store,
                message_bus=message_bus,
                resource_access_service=resource_access_service,
                chunkers=app.state.knowledge_chunkers,
            )

        app.state.knowledge_base_service = knowledge_base_service

        # Dispatchers need live references somewhere, or they would be
        # garbage-collected; the AsyncExitStack holds those references
        # for us, so we don't need local bindings or app.state slots.
        await stack.enter_async_context(
            WakeupDispatcher(
                message_bus=message_bus,
                storage=storage,
                chat_service=chat_service,
                chat_run_registry=chat_run_registry,
                auth_service=auth_service,
            ),
        )
        await stack.enter_async_context(
            CancelDispatcher(
                message_bus=message_bus,
                registry=chat_run_registry,
                bg_manager=bg_manager,
                realtime_connections=app.state.realtime_connections,
            ),
        )

        # Start the channel reconcile/heartbeat/outbound loops (the
        # dispatcher itself was built above, before ChatService) — only
        # when the channel subsystem is enabled.
        if channel_dispatcher is not None:
            await stack.enter_async_context(channel_dispatcher.lifespan())

        async def _close_realtime_connections() -> None:
            connections = list(app.state.realtime_connections.values())
            app.state.realtime_connections.clear()
            if connections:
                await asyncio.gather(
                    *(connection.close() for connection in connections),
                    return_exceptions=True,
                )

        stack.push_async_callback(_close_realtime_connections)

        if auth_service is not None:
            monitor = asyncio.create_task(auth_service.monitor_runtime(app))

            async def _stop_auth_monitor() -> None:
                monitor.cancel()
                await asyncio.gather(monitor, return_exceptions=True)

            stack.push_async_callback(_stop_auth_monitor)

        yield
