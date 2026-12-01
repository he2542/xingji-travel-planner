import asyncio
import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from typing import Annotated
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse, Response, JSONResponse
from .config import Settings
from .storage import Store, QueueFull, IdempotencyConflict, CorrectionConflict
from .service import TaskService
from .workflow import NODES
from .providers import Providers, ProviderError
from .models import (TravelRequest, TaskView, TaskPage, TaskSummaryPage, EventPage, WorkflowView, ParseRequest,
                     ParseResponse, TERMINAL, TaskMemory, TaskCorrectionRequest)


def create_app(settings: Settings | None = None):
    settings = settings or Settings()
    store = Store(settings.database_path)
    service = TaskService(store, settings)

    @asynccontextmanager
    async def lifespan(app):
        await service.start()
        yield
        await service.stop()

    app = FastAPI(title='行迹 · 协作旅行工作台', version='1.0.0', lifespan=lifespan, root_path=settings.root_path,
                  docs_url='/api/docs', openapi_url='/api/openapi.json', redoc_url=None)
    app.state.store, app.state.service, app.state.settings = store, service, settings

    @app.middleware('http')
    async def protect_origin(request: Request, call_next):
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            origin = request.headers.get('origin')
            allowed = {s.rstrip('/') for s in settings.allowed_origins.split(',')}
            if (origin and origin.rstrip('/') not in allowed) or request.headers.get('sec-fetch-site') == 'cross-site':
                return JSONResponse({'detail': '请求来源不受信任'}, status_code=403)
        response = await call_next(request)
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.exception_handler(KeyError)
    async def not_found(request, error):
        return JSONResponse({'detail': '任务不存在'}, status_code=404)

    @app.exception_handler(QueueFull)
    async def queue_full(request, error):
        return JSONResponse({'detail': '排队任务已满，请稍后再试'}, status_code=429)

    @app.exception_handler(IdempotencyConflict)
    async def idempotency_conflict(request, error):
        return JSONResponse({'detail': '同一幂等标识已用于其他请求'}, status_code=409)

    @app.get('/api/health')
    async def health():
        return {'status': 'ok'}

    @app.get('/api/v1/readiness')
    async def readiness():
        return {'live_ready': settings.ready, 'model': settings.openai_model if settings.ready else None,
                'demo_ready': True}

    @app.get('/api/v1/workflow', response_model=WorkflowView)
    async def workflow():
        return {'nodes': NODES}

    @app.post('/api/v1/tasks', response_model=TaskView, status_code=202)
    async def create(request: TravelRequest, idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
        if request.mode == 'live' and not settings.ready:
            raise HTTPException(503, '模型尚未配置，请填写项目 .env 后重启服务')
        return service.create(request, idempotency_key)

    @app.get('/api/v1/tasks', response_model=TaskPage | TaskSummaryPage)
    async def listing(offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100), summary: bool = False):
        return TaskSummaryPage.model_validate(store.summaries(offset,limit)) if summary else TaskPage.model_validate(store.listing(offset, limit))

    @app.get('/api/v1/tasks/{task_id}', response_model=TaskView)
    async def detail(task_id: uuid.UUID):
        return store.get(str(task_id))

    @app.post('/api/v1/tasks/{task_id}/retry', response_model=TaskView, status_code=202)
    async def retry(task_id: uuid.UUID, idempotency_key: Annotated[str, Header(min_length=1, max_length=128)]):
        old = store.get(str(task_id))
        if old.status != 'failed':
            raise HTTPException(409, '只有失败任务可以重试')
        if old.request.mode == 'live' and not settings.ready:
            raise HTTPException(503, '模型尚未配置')
        return service.create(old.request, 'retry:' + str(task_id) + ':' + idempotency_key, old.id)

    @app.post('/api/v1/tasks/{task_id}/resume', response_model=TaskView, status_code=202)
    async def resume(task_id: uuid.UUID):
        old = store.get(str(task_id))
        if old.status != 'failed' or store.get_checkpoint(old.id) is None:
            raise HTTPException(409, '只有存在检查点的失败任务可以断点恢复')
        if old.request.mode == 'live' and not settings.ready:
            raise HTTPException(503, '模型尚未配置')
        try:
            return service.resume(old.id)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get('/api/v1/tasks/{task_id}/memory', response_model=TaskMemory)
    async def memory(task_id: uuid.UUID):
        store.get(str(task_id))
        return store.get_memory(str(task_id))

    @app.post('/api/v1/tasks/{task_id}/correct', response_model=TaskView, status_code=202)
    async def correct(task_id: uuid.UUID, correction: TaskCorrectionRequest):
        try:
            return await service.correct(str(task_id), correction)
        except CorrectionConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get('/api/v1/tasks/{task_id}/events', response_model=EventPage)
    async def events(task_id: uuid.UUID, after: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=1000)):
        store.get(str(task_id))
        items = store.events(str(task_id), after, limit)
        return {'items': items, 'next_after': items[-1]['seq'] if items else after}

    @app.get('/api/v1/tasks/{task_id}/stream')
    async def stream(task_id: uuid.UUID, request: Request, after: int = Query(0, ge=0), last_event_id: str | None = Header(None)):
        tid = str(task_id)
        store.get(tid)
        try:
            cursor = max(after, int(last_event_id or 0))
        except ValueError:
            raise HTTPException(400, '无效事件序号')
        async def generate():
            nonlocal cursor
            while not await request.is_disconnected():
                items = store.events(tid, cursor)
                for item in items:
                    cursor = item['seq']
                    yield f'id: {cursor}\nevent: update\ndata: {json.dumps(item, ensure_ascii=False)}\n\n'
                if len(items) == 500:
                    continue
                if store.get(tid).status in TERMINAL:
                    yield 'event: end\ndata: {}\n\n'
                    break
                yield ': heartbeat\n\n'
                await asyncio.sleep(1)
        return StreamingResponse(generate(), media_type='text/event-stream',
                                 headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-cache'})

    @app.get('/api/v1/tasks/{task_id}/nodes/{node_id}')
    async def node_detail(task_id: uuid.UUID, node_id: str):
        task = store.get(str(task_id))
        if node_id not in task.nodes:
            raise HTTPException(404, '该节点尚未执行')
        return {'node': task.nodes[node_id], 'events': [e for e in store.events(task.id, limit=1000) if e['node_id'] == node_id]}

    @app.get('/api/v1/tasks/{task_id}/export')
    async def export(task_id: uuid.UUID, format: str = Query('json', pattern='^(json|markdown)$')):
        task = store.get(str(task_id))
        if not task.result:
            raise HTTPException(409, '任务尚无可导出的行程')
        content = {'request': task.request.model_dump(mode='json'), 'plan': task.result.model_dump(mode='json'),
                   'sources': [s.model_dump(mode='json') for s in task.sources], 'nodes': task.nodes}
        if format == 'json':
            return Response(json.dumps(content, ensure_ascii=False, indent=2), media_type='application/json',
                            headers={'Content-Disposition': f'attachment; filename="xingji-{task.id}.json"'})
        lines = ['# ' + task.request.destination + '旅行计划', '', task.result.summary,
                 '', '**模式：' + ('演示样例' if task.request.mode == 'demo' else '真实生成') + '**',
                 '', task.result.budget_note]
        for day in task.result.days:
            lines += ['', '## ' + str(day.date) + ' · ' + day.title]
            for a in day.activities:
                lines += [f'- {a.start}–{a.end} {a.title} · ¥{a.cost:g}（全体）', '  ' + a.description,
                          '  来源 ID：' + (', '.join(a.source_ids) or '无在线来源')]
        lines += ['', f'总估算：¥{task.result.total_cost:g}', '', '## 说明'] + ['- ' + w for w in task.result.warnings]
        lines += ['', '## 来源'] + [f'- {s.id}：{s.title} {s.url}（{s.fetched_at}）' for s in task.sources]
        return Response('\n'.join(lines), media_type='text/markdown',
                        headers={'Content-Disposition': f'attachment; filename="xingji-{task.id}.md"'})

    @app.post('/api/v1/requirements/parse', response_model=ParseResponse)
    async def parse(request: ParseRequest):
        if request.mode == 'demo':
            text = request.message
            extracted = {}
            for city in ('杭州', '上海', '北京', '成都', '西安', '南京', '苏州', '厦门', '广州', '深圳', '重庆'):
                if city in text:
                    extracted['destination'] = city
                    break
            dates = re.findall(r'\d{4}-\d{2}-\d{2}', text)
            if dates:
                extracted['start_date'] = dates[0]
                if len(dates) > 1:
                    extracted['end_date'] = dates[1]
                else:
                    days = re.search(r'(\d{1,2})\s*天', text)
                    try:
                        extracted['end_date'] = str(date.fromisoformat(dates[0]) + timedelta(days=int(days[1]) - 1)) if days else dates[0]
                    except ValueError:
                        extracted.pop('start_date', None)
            persons, budget = re.search(r'(\d{1,2})\s*[人位]', text), re.search(r'预算\s*(\d+(?:\.\d+)?)', text)
            if persons:
                extracted['group_size'] = int(persons[1])
            if budget:
                extracted['budget_total'] = float(budget[1])
            extracted['interests'] = [w for w in ('美食', '文化', '自然', '摄影', '徒步', '亲子') if w in text]
            missing = [k for k in ('destination', 'start_date', 'end_date') if k not in extracted]
            return ParseResponse(extracted=extracted, missing=missing, message='演示模式使用关键词与明确日期提取；请在表单核对后提交。')
        if not settings.ready:
            raise HTTPException(503, '模型尚未配置')
        provider = Providers(settings, False, lambda *args: None)
        try:
            result = await provider.model('parse', '提取旅行需求，extracted 只允许 TravelRequest 中除 mode 外的字段。日期使用 YYYY-MM-DD，模糊时间请放入 missing 并要求补充，不自行补造。budget_total 为全体总预算 CNY。不要创建任务。',
                                          {'message': request.message, 'today': str(date.today()), 'request_schema': TravelRequest.model_json_schema()}, ParseResponse)
            result.extracted = {k: v for k, v in result.extracted.items() if k in TravelRequest.model_fields and k != 'mode'}
            return result
        except ProviderError as e:
            raise HTTPException(502, str(e)) from None
        finally:
            await provider.close()

    return app


app = create_app()
