# -*- coding: utf-8 -*-
"""The local workspace manager."""

import asyncio
import os
import shutil
import stat
import time
from collections import Counter
from pathlib import Path

from typing_extensions import deprecated

from ..._logging import logger
from ...workspace import LocalWorkspace
from ._base import (
    WorkspaceManagerBase, IsolationPolicy, is_private_session_workspace, private_session_workspace,
)


class LocalWorkspaceManager(WorkspaceManagerBase):
    """Manages LocalWorkspace instances with TTL-based lazy lifecycle.

    Workspaces are keyed by ``workspace_id`` in the cache. On cache miss
    the manager reconstructs the workspace from ``basedir/agent_id`` — the
    default workdir is deterministic. Private sessions use a separate directory
    identified by their server-issued workspace binding.
    """

    def __init__(
        self,
        basedir: str,
        *,
        isolation: IsolationPolicy = IsolationPolicy.PER_AGENT,
        default_mcps: list | None = None,
        skill_paths: list[str] | None = None,
        instructions: str | None = None,
        ttl: float = 3600.0,
    ) -> None:
        """Initialize the local workspace manager.

        Args:
            basedir (`str`):
                Root directory under which per-agent workdir are
                created.
            isolation (`IsolationPolicy`, defaults to `PER_AGENT`):
                Isolation grain for :meth:`assign_workspace_id`. See
                :class:`DockerWorkspaceManager` for semantics.
            default_mcps (`list | None`, optional):
                MCP clients seeded into brand-new workspaces.
            skill_paths (`list[str] | None`, optional):
                Skill directories seeded into brand-new workspaces.
            instructions (`str | None`, optional):
                Application workspace instructions. None keeps the coding
                workspace default; supports the workspace's placeholders.
            ttl (`float`, defaults to `3600.0`):
                Seconds before an idle cached workspace is evicted.
        """
        # Resolve the service-configured root (which may be a deployment link),
        # but keep per-agent paths unresolved so file management rejects aliases
        # inside that root, including linked agent directories.
        self._basedir = os.path.realpath(os.path.abspath(basedir))
        self._default_mcps = default_mcps or []
        self._skill_paths = skill_paths or []
        self._instructions = instructions
        self._ttl = ttl
        # workspace_id → (workspace, last_access_monotonic)
        self._cache: dict[str, tuple[LocalWorkspace, float]] = {}
        self._lock = asyncio.Lock()
        super().__init__(isolation=isolation)

    def _pop_expired(self, now: float) -> list[LocalWorkspace]:
        """Pop every cache entry whose last-access exceeds ``ttl``.

        Caller is responsible for closing the returned workspaces
        *outside* the manager lock so a slow ``close()`` does not stall
        unrelated ``get_workspace`` callers.
        """
        expired_ids = [
            wid for wid, (_, ts) in self._cache.items() if now - ts > self._ttl
        ]
        return [self._cache.pop(wid)[0] for wid in expired_ids]

    async def get_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        workspace_id: str | None = None,
    ) -> LocalWorkspace:
        """Return an initialized workspace, reconstructing from
        disk on cache miss.

        Mirrors the Docker / E2B managers' double-check pattern: a
        first lock acquisition handles the cache-hit fast path and
        collects expired entries; expired entries are then closed in
        parallel *outside* the lock; on a miss a second acquisition
        runs ``initialize()`` while holding the lock so two concurrent
        cache misses for the same ``workspace_id`` cannot create two
        workspaces.
        """
        if not workspace_id:
            workspace_id = await self.assign_workspace_id(
                user_id=user_id,
                agent_id=agent_id,
                session_id="",
            )

        private = is_private_session_workspace(workspace_id)
        if private and workspace_id != private_session_workspace(user_id, agent_id, session_id):
            raise ValueError("A private workspace belongs to its originating session.")

        # Phase 1: cache hit + collect expired.
        async with self._lock:
            now = time.monotonic()
            expired = self._pop_expired(now)
            cached = self._cache.get(workspace_id)
            if cached is not None:
                ws, _ = cached
                self._cache[workspace_id] = (ws, now)
                hit: LocalWorkspace | None = ws
            else:
                hit = None

        # Phase 2: close expired entries outside the lock, in parallel,
        # so a slow stdio MCP shutdown does not block unrelated callers.
        if expired:
            await asyncio.gather(
                *(self._safe_close(ws) for ws in expired),
                return_exceptions=True,
            )

        if hit is not None:
            return hit

        # Phase 3: build under the lock to prevent two concurrent
        # get_workspace(workspace_id=X) calls from creating two
        # workspaces for the same id.
        async with self._lock:
            cached = self._cache.get(workspace_id)
            if cached is not None:
                ws, _ = cached
                self._cache[workspace_id] = (ws, time.monotonic())
                return ws

            workdir = (str(self.agent_directory(workspace_id)) if private
                       else os.path.join(self._basedir, agent_id))
            ws = LocalWorkspace(
                workspace_id=workspace_id,
                workdir=workdir,
                default_mcps=self._default_mcps,
                skill_paths=self._skill_paths,
                **({'instructions': self._instructions} if self._instructions is not None else {}),
            )
            await ws.initialize()
            self._cache[workspace_id] = (ws, time.monotonic())
            return ws

    @deprecated(
        "LocalWorkspaceManager.create_workspace is deprecated; "
        "use get_workspace(workspace_id=None) instead.",
        category=None,
    )
    async def create_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
    ) -> LocalWorkspace:
        """Create a new workspace for the given agent and return it.

        .. deprecated::
            Use :meth:`get_workspace` with ``workspace_id=None`` — it
            falls back to :meth:`assign_workspace_id` under the
            manager's isolation policy and reuses the cache path.
        """
        del user_id, session_id  # accepted for interface parity

        workdir = os.path.join(self._basedir, agent_id)
        os.makedirs(workdir, exist_ok=True)
        ws = LocalWorkspace(
            workdir=workdir,
            default_mcps=self._default_mcps,
            skill_paths=self._skill_paths,
            **({'instructions': self._instructions} if self._instructions is not None else {}),
        )
        await ws.initialize()
        async with self._lock:
            self._cache[ws.workspace_id] = (ws, time.monotonic())
        return ws

    async def close(self, workspace_id: str) -> None:
        """Close and evict a single workspace from the cache."""
        async with self._lock:
            entry = self._cache.pop(workspace_id, None)
        if entry is None:
            return
        ws, _ = entry
        await self._safe_close(ws)

    def agent_directory(self, agent_id: str) -> Path:
        """Resolve exactly one real child of the configured local workspace root."""
        root = Path(self._basedir)
        if (not agent_id or agent_id in {".", ".."} or any(c in agent_id for c in "/\\:")
                or agent_id.rstrip(". ") != agent_id or Path(agent_id).is_reserved()):
            raise ValueError("智能体工作空间目录名无效。")
        target = root / agent_id
        if target.resolve().parent != root or target.resolve() != target:
            raise ValueError("智能体工作空间路径指向其他目录。")
        if target.exists() or target.is_symlink():
            info = target.lstat()
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("智能体工作空间不是独立目录。")
        return target

    async def exclusive_agent_directories(self, user_id: str, targets: list[str]) -> set[str]:
        if self._isolation != IsolationPolicy.PER_AGENT or self._storage is None:
            return set()
        bindings = await self._storage.local_workspace_bindings()
        if bindings is None:
            return set()
        # Local paths use the agent ID across accounts. An explicit workspace ID
        # can also be borrowed by a session of a different agent.
        paths = Counter(os.path.normcase(aid) for _, aid in bindings)
        workspaces = Counter(wid for refs in bindings.values() for wid in refs)
        cached_paths = {wid: Path(ws.workdir) for wid, (ws, _) in self._cache.items()}
        return {
            aid for aid in targets if (user_id, aid) in bindings
            and paths[os.path.normcase(aid)] == 1
            and all(workspaces[wid] == 1 and
                    (wid not in cached_paths or cached_paths[wid] == Path(self._basedir) /
                     (wid if is_private_session_workspace(wid) else aid))
                    for wid in bindings[user_id, aid])
        }

    async def remove_private_session_directory(
        self, user_id: str, agent_id: str, session_id: str, workspace_id: str,
    ) -> None:
        if private_session_workspace(user_id, agent_id, session_id) != workspace_id:
            raise ValueError("The directory is not owned by this session.")
        await self.close(workspace_id)
        directory = self.agent_directory(workspace_id)
        if directory.exists():
            await asyncio.to_thread(shutil.rmtree, directory)

    async def remove_private_agent_directory(self, user_id: str, agent_id: str) -> None:
        """Release cached handles and remove the verified exclusive agent directory."""
        def remove():
            directory = self.agent_directory(agent_id)
            if directory.exists():
                shutil.rmtree(directory)

        async with self._lock:
            target = self.agent_directory(agent_id)
            for wid, (workspace, _) in list(self._cache.items()):
                if Path(workspace.workdir) == target:
                    await workspace.close()
                    self._cache.pop(wid, None)
            await asyncio.to_thread(remove)
            self._reserved.pop((user_id, agent_id), None)

    async def close_all(self) -> None:
        """Close every cached workspace in parallel.

        Stdio MCP shutdown can be slow per workspace; doing it
        sequentially on app shutdown produces a noticeable stall, so
        we fan the calls out with :func:`asyncio.gather` (mirrors the
        Docker / E2B managers).
        """
        async with self._lock:
            entries = list(self._cache.values())
            self._cache.clear()
        if not entries:
            return
        await asyncio.gather(
            *(self._safe_close(ws) for ws, _ in entries),
            return_exceptions=True,
        )

    @staticmethod
    async def _safe_close(ws: LocalWorkspace) -> None:
        """Close a workspace, logging any failure instead of raising."""
        try:
            await ws.close()
        except Exception:
            logger.exception(
                "Failed to close LocalWorkspace %s",
                ws.workspace_id,
            )
