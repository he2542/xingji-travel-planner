import asyncio
from .workflow import Workflow
from .memory import extract_changes, merge_correction, affected_nodes
from .models import TERMINAL
from .observability import Observability
from .storage import CorrectionConflict


class TaskService:
    def __init__(self, store, settings, observability=None):
        self.store, self.settings = store, settings
        self._owns_observability = observability is None
        self.observability = Observability.from_settings(settings) if self._owns_observability else observability
        self.wake = asyncio.Event()
        self.runner = None

    async def start(self):
        self.store.recover()
        self.runner = asyncio.create_task(self.loop())

    async def stop(self):
        try:
            if self.runner:
                self.runner.cancel()
                await self.runner
        except asyncio.CancelledError:
            pass
        finally:
            if self._owns_observability:
                self.observability.shutdown()
            else:
                self.observability.flush()

    async def loop(self):
        while True:
            self.wake.clear()
            task_id = self.store.next_queued()
            if task_id:
                user_id = None
                if self.observability.enabled:
                    # 从同一行读取任务归属，保持对外 TaskView 不变。
                    with self.store.connection() as db:
                        row = self.store._owned_row(db, task_id, None)
                        task, user_id = self.store.decode(row), row['user_id']
                else:
                    task = self.store.get(task_id)
                await Workflow(task_id, task.request, self.store, self.settings,
                               observability=self.observability, user_id=user_id).run()
            else:
                await self.wake.wait()

    def create(self, request, key, parent_id=None, user_id=None):
        task = self.store.create(request, key, self.settings.queue_limit, parent_id, user_id=user_id,
                                 live_daily_limit=self.settings.live_daily_limit)
        self.wake.set()
        return task

    def resume(self, task_id, user_id=None):
        task = self.store.resume(task_id, user_id=user_id)
        self.wake.set()
        return task

    async def correct(self, task_id, correction, user_id=None):
        task = self.store.get(task_id, user_id=user_id)
        if task.status not in TERMINAL:
            raise CorrectionConflict('只有已完成、部分完成或失败的任务可以更正')
        memory = self.store.get_memory(task_id, user_id=user_id)
        changes = await extract_changes(correction, task.request, self.settings)
        request, memory = merge_correction(task.request, memory, changes)
        task = self.store.apply_correction(task_id, request, memory, affected_nodes(set(changes)),
                                           changes, correction.message, user_id=user_id)
        self.wake.set()
        return task
