"""服务生命周期内的后台维护；会话装配不触发或等待清理。"""
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from time import perf_counter

from agentscope._logging import logger

from .activation import load_config
from .models import Limits
from .store import AnalysisStore


def run_maintenance(config_path, stop, poll_seconds=30):
    root = Path(config_path).resolve().parent / 'analysis-data'
    while not stop.is_set():
        try:
            config = load_config(config_path)
            capabilities = config.get('capabilities', {})
            enabled = config.get('activation', 'auto') != 'disabled' and any(
                capabilities.get(name, True) for name in ('analysis', 'reports'))
            # 空服务不创建数据库；首个会话创建后，下次巡检即可维护。
            if enabled and root.is_dir():
                started = perf_counter()
                store = AnalysisStore(root, Limits(**config.get('limits', {})))
                from .execution_recovery import reap_expired_containers
                store.recover_expired_python()
                asyncio.run(reap_expired_containers())
                result = store.collect_expired_if_due(stop=stop)
                if result.get('performed'):
                    logger.info('分析存储后台维护 耗时毫秒=%.2f 结果=%s',
                                (perf_counter() - started) * 1000, result)
        except Exception:
            # 维护失败可以重试，不影响会话接收、模型调用或答复。
            logger.exception('分析存储后台维护失败，将在下次巡检重试')
        stop.wait(poll_seconds)


async def recover_waiting_publications(store, sessions):
    for owner, turn_key in await asyncio.to_thread(store.waiting_publications):
        try:
            # The session store supplies the parked state. The session service
            # checks the live execution lease before scheduling the original call.
            status = await sessions.get_session_status(owner.user_id, owner.agent_id, owner.session_id)
            if status is None or status == 'idle':
                await asyncio.to_thread(store.unwatch_publication, owner, turn_key)
        except Exception:
            logger.exception('恢复后台发布失败，下次巡检将重试，会话=%s', owner.session_id)


async def watch_publications(config_path, sessions):
    root = Path(config_path).resolve().parent / 'analysis-data'
    store = None
    while True:
        try:
            if store is None and (root / 'analysis.sqlite3').is_file():
                store = await asyncio.to_thread(AnalysisStore, root)
            if store is not None:
                await recover_waiting_publications(store, sessions)
        except Exception:
            logger.exception('读取待恢复的后台发布登记失败，下次巡检将重试')
        await asyncio.sleep(30)


def maintenance_lifespan(config_path):
    @asynccontextmanager
    async def lifespan(app):
        stop = Event()
        task = asyncio.create_task(asyncio.to_thread(run_maintenance, config_path, stop),
                                   name='analysis-storage-maintenance')
        sessions = getattr(app.state, 'session_service', None)
        watcher = asyncio.create_task(watch_publications(config_path, sessions)) if sessions else None
        try:
            yield
        finally:
            # to_thread 的取消不会停止线程：通知扫描协作退出，并等它释放数据库。
            stop.set()
            if watcher:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)
            await asyncio.shield(task)
    return lifespan
