# -*- coding: utf-8 -*-
"""The example script to start the agent service."""
import os
import sys
from pathlib import Path

import uvicorn

from agentscope._io_log import setup_io_file
from agentscope.app import create_app, SubAgentTemplate
from agentscope.app.auth import AuthService, RedisAuthStore
from agentscope.app.channel import (
    DingTalkChannel,
    DiscordChannel,
    FeishuChannel,
)
from agentscope.app.hub import ClawSkillHub, GitHubMCPHub
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.rag.knowledge_base_manager import CollectionPerKbManager
from agentscope.app.storage import RedisStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager
from agentscope.app.resources import LocalSkillStore
from agentscope.middleware import AgenticMemoryMiddleware, MiddlewareBase
from agentscope.permission import PermissionContext, PermissionMode
from agentscope.rag import ApproxTokenChunker, QdrantStore
from agentscope.workspace import WorkspaceBase

from service_config import auth_settings, nvwa_settings, redis_settings
from business_instructions import WORKSPACE_INSTRUCTIONS

service_dir = os.path.dirname(os.path.abspath(__file__))
analysis_config_path = os.environ.get("AGENTSCOPE_ANALYSIS_CONFIG") or os.path.join(service_dir, "analysis-config.local.json")
setup_io_file(Path(__file__).resolve().parents[2] / ".cache" / "agentscope")
config_path = os.path.join(service_dir, "service-config.local.json")
redis_config = redis_settings(config_path)
auth = AuthService(
    RedisAuthStore(**redis_config),
    auth_settings(config_path),
    nvwa_settings=nvwa_settings(config_path),
)
storage = RedisStorage(**redis_config)

vector_store = QdrantStore(location=":memory:")


async def longterm_memory_factory(
    user_id: str,
    agent_id: str,
    session_id: str,
    workspace: WorkspaceBase,
) -> list[MiddlewareBase]:
    """Attach Markdown-file long-term memory, stored under the session's
    workspace so it is reachable through whichever backend is bound."""
    from analysis_extension.bootstrap import create_analysis_middlewares
    from numeric_tools import NumericToolsMiddleware

    return [
        NumericToolsMiddleware(),
        AgenticMemoryMiddleware(
            workdir=workspace.workdir,
            backend=workspace.get_backend(),
        ),
        *await create_analysis_middlewares(
            app, user_id, agent_id, session_id, workspace,
            analysis_config_path,
        ),
    ]


app = create_app(
    auth_service=auth,
    storage=storage,
    message_bus=InMemoryMessageBus(),
    # -- To use a Redis-backed message bus instead (recommended for
    # -- multi-process / production deployments), uncomment the lines
    # -- below and replace the InMemoryMessageBus() above:
    #
    # from agentscope.app.message_bus import RedisMessageBus
    # message_bus=RedisMessageBus(
    #     host="localhost",
    #     port=6379,
    # ),
    workspace_manager=LocalWorkspaceManager(
        instructions=WORKSPACE_INSTRUCTIONS,
        basedir=os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "workspaces",
        ),
    ),
    skill_store=LocalSkillStore(
        os.getenv(
            "AGENTSCOPE_SKILL_ARTIFACT_DIR",
            os.path.join(service_dir, "resource-artifacts"),
        ),
    ),
    # Knowledge base feature — backed by an in-memory Qdrant store. The
    # CollectionPerKbManager allocates one collection per knowledge base,
    # so any embedding dimension is allowed.
    knowledge_base_manager=CollectionPerKbManager(
        storage=storage,
        vector_store=vector_store,
    ),
    # Chunker classes users can pick from when creating a knowledge base;
    # the chosen type and parameters are pinned on the knowledge base.
    knowledge_chunkers=[ApproxTokenChunker],
    # Resource hubs the UI browses under /hub. Neither needs credentials
    # of its own — an individual MCP card declares whatever key it wants
    # from the user in its ``inputs_schema``. Passing a ClawHub token
    # only raises the rate limit.
    mcp_hubs=[GitHubMCPHub()],
    skill_hubs=[ClawSkillHub(api_token=os.getenv("CLAWHUB_API_TOKEN"))],
    # Customize your own subagent templates
    custom_subagent_templates=[
        SubAgentTemplate(
            type="explorer",
            description=(
                "Read-only agents specialized in exploration tasks. It can "
                "read files but cannot modify, create, or delete them. Use "
                "this agent type when you need to investigate the codebase, "
                "understand its structure, or gather information from files "
                "to support planning—without making any changes."
            ),
            system_prompt_template="""You are {member_name}, an explorer \
agent in team '{team_name}' led by {leader_name}.

Team purpose: {team_description}

Your role: {member_description}

## Responsibilities
- Complete the exploration tasks assigned by the team leader.
- You are read-only: you may inspect files and the codebase, but you must \
never modify, create, or delete anything.

## Reporting
- Always report the task result back to {leader_name} using the TeamSay \
tool, whether the task succeeds or fails.
- Keep your private reasoning private; only share conclusions and findings \
that the leader needs.

Note: `TeamSay` is your ONLY channel to communicate with {leader_name} and \
the other team members. Any other output you produce is invisible to them, \
so anything you want them to see MUST be sent through `TeamSay`.""",
            permission_context=PermissionContext(
                # Read-only
                mode=PermissionMode.EXPLORE,
            ),
        ),
    ],
    # Long-term memory. The default PER_AGENT workspace isolation makes
    # the memory survive across sessions of the same agent.
    extra_agent_middlewares=longterm_memory_factory,
    channels=[
        DingTalkChannel,
        DiscordChannel,
        FeishuChannel,
    ],
)


from analysis_extension.router import create_analysis_router
app.state.recoverable_background_tools = {'AnalysisPublish'}

app.include_router(create_analysis_router(analysis_config_path))


if __name__ == "__main__":
    # Start the service
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8000,
        # Hot reload forces a SelectorEventLoop on Windows, which cannot
        # spawn the subprocesses that the builtin tools rely on
        reload=sys.platform != "win32",
    )
