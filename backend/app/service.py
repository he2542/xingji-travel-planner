import asyncio
from .workflow import Workflow


class TaskService:
    def __init__(self, store, settings):
        self.store, self.settings = store, settings
        self.wake = asyncio.Event()
        self.runner = None

    async def start(self):
        self.store.recover()
        self.runner = asyncio.create_task(self.loop())

    async def stop(self):
        if self.runner:
            self.runner.cancel()
            try:
                await self.runner
            except asyncio.CancelledError:
                pass

    async def loop(self):
        while True:
            self.wake.clear()
            task_id = self.store.next_queued()
            if task_id:
                task = self.store.get(task_id)
                await Workflow(task_id, task.request, self.store, self.settings).run()
            else:
                await self.wake.wait()

    def create(self, request, key, parent_id=None):
        task = self.store.create(request, key, self.settings.queue_limit, parent_id)
        self.wake.set()
        return task

    def resume(self, task_id):
        task = self.store.resume(task_id)
        self.wake.set()
        return task
