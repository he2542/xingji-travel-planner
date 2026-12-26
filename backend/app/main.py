import asyncio
import hmac
import json
import logging
import re
import uuid
from contextlib import ExitStack, asynccontextmanager
from datetime import date, timedelta
from typing import Annotated
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse, Response, JSONResponse
from starlette.datastructures import MutableHeaders
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from .auth import (generate_email_code, generate_session_token, hash_email_code, hash_password,
                   hash_token, verify_password)
from .mailer import MailDeliveryError, send_verification_email
from .ratelimit import RateLimiter, SSEGuard, client_ip
from .config import Settings
from .storage import (Store, DailyLimitExceeded, EmailExists, QueueFull, IdempotencyConflict, CorrectionConflict,
                      CodeCooldownError, CodeDailyLimitError, InvalidVerificationCode)
from .service import TaskService
from .workflow import NODES
from .providers import Providers, ProviderError
from .models import (TravelRequest, TaskView, TaskPage, TaskSummaryPage, EventPage, WorkflowView, ParseRequest,
                     ParseResponse, TERMINAL, TaskMemory, TaskCorrectionRequest,
                     RegisterRequest, LoginRequest, ActivateLiveRequest, UserView, AuthSessionView,
                     SendCodeRequest, SendCodeResponse, CodeLoginRequest,
                     AdminUserView, AdminUserPage, AdminUserUpdateRequest)


logger = logging.getLogger(__name__)


class GuardedStream(StreamingResponse):
    def __init__(self, content, slots):
        super().__init__(content, media_type='text/event-stream',
                         headers={'X-Accel-Buffering': 'no', 'Cache-Control': 'no-cache'})
        self.slots = slots

    async def __call__(self, scope, receive, send):
        # A disconnect before the first iteration skips the generator's finally.
        with self.slots:
            await super().__call__(scope, receive, send)


class RequestProtection:
    def __init__(self, app, settings, limiter):
        self.app = app
        self.settings = settings
        self.limiter = limiter
        self.origins = {s.strip().rstrip('/') for s in settings.allowed_origins.split(',') if s.strip()}

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        request = Request(scope, receive)

        async def reject(status, detail, headers=None):
            await JSONResponse({'detail': detail}, status, headers)(scope, receive, send)

        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            origin = request.headers.get('origin')
            if (origin and origin.rstrip('/') not in self.origins) or request.headers.get('sec-fetch-site') == 'cross-site':
                return await reject(403, '请求来源不受信任')
        maximum = self.settings.max_request_bytes
        try:
            length = int(request.headers.get('content-length', '0'))
            if length < 0:
                raise ValueError
        except ValueError:
            return await reject(400, '无效请求长度')
        if length > maximum:
            return await reject(413, '请求体过大')
        ip = client_ip(request, self.settings.trust_proxy_headers)
        request.state.ip = ip
        path = scope['path'].removeprefix(scope.get('root_path', ''))
        if self.settings.rate_limit_enabled and request.method == 'GET' and path.startswith('/api/v1/'):
            allowed, retry = self.limiter.check('read', ip, self.settings.read_rate_limit)
            if not allowed:
                return await reject(429, '请求过于频繁', {'Retry-After': str(retry)})

        # Bound chunked bodies before FastAPI buffers or parses them.
        body = bytearray()
        while True:
            message = await receive()
            if message['type'] == 'http.disconnect':
                return
            chunk = message.get('body', b'')
            if len(body) + len(chunk) > maximum:
                return await reject(413, '请求体过大')
            body.extend(chunk)
            if not message.get('more_body'):
                break

        async def replay():
            nonlocal body
            if body is None:
                return await receive()
            data, body = bytes(body), None
            return {'type': 'http.request', 'body': data, 'more_body': False}

        async def send_protected(message):
            if message['type'] == 'http.response.start':
                headers = MutableHeaders(scope=message)
                headers['X-Content-Type-Options'] = 'nosniff'
                headers['Cache-Control'] = 'no-store'
            await send(message)

        await self.app(scope, replay, send_protected)


def create_app(settings: Settings | None = None):
    settings = settings or Settings()
    store = Store(settings.database_path)
    store.bootstrap_accounts(settings)
    store.purge_expired_sessions()
    store.purge_expired_codes(settings.email_code_cooldown_seconds)
    service = TaskService(store, settings)

    @asynccontextmanager
    async def lifespan(app):
        await service.start()
        yield
        await service.stop()

    app = FastAPI(title='行迹 · 协作旅行工作台', version='1.0.0', lifespan=lifespan, root_path=settings.root_path,
                  docs_url='/api/docs', openapi_url='/api/openapi.json', redoc_url=None)
    app.state.store, app.state.service, app.state.settings = store, service, settings
    app.state.observability = service.observability

    limiter = app.state.rate_limiter = RateLimiter()
    guard = app.state.sse_guard = SSEGuard()
    app.add_middleware(RequestProtection, settings=settings, limiter=limiter)

    def throttle(bucket, key, limit):
        if settings.rate_limit_enabled:
            allowed, retry = limiter.check(bucket, key, limit)
            if not allowed:
                raise HTTPException(429, '请求过于频繁', headers={'Retry-After': str(retry)})

    async def auth_limit(request: Request):
        throttle('auth', request.state.ip, settings.auth_rate_limit)

    async def email_code_limit(request: Request):
        throttle('email_code', request.state.ip, settings.email_code_rate_limit)

    async def current_user(request: Request):
        token = request.cookies.get(settings.session_cookie_name)
        return store.get_session_user(hash_token(token)) if token else None

    async def require_user(user=Depends(current_user)):
        if not user:
            raise HTTPException(401, '请先登录后再继续操作')
        return user

    async def require_admin(user=Depends(require_user)):
        if user['role'] != 'admin':
            raise HTTPException(403, '需要管理员权限')
        return user

    async def writer(user=Depends(require_user)):
        throttle('write', user['id'], settings.write_rate_limit)
        return user

    def check_live(user, mode, *, existing=False):
        if mode != 'live':
            return
        if not user['can_live']:
            raise HTTPException(403, '当前账号仅支持演示模式，请输入邀请码或联系管理员开通真实生成权限')
        if existing and user['role'] != 'admin' and store.count_user_live_tasks_today(user['id']) >= settings.live_daily_limit:
            raise DailyLimitExceeded()
        if not settings.ready:
            raise HTTPException(503, '模型尚未配置，请填写项目 .env 后重启服务')

    def check_invite(code):
        expected = settings.live_invite_code.strip()
        if not expected or not hmac.compare_digest(expected.encode(), code.strip().encode()):
            raise HTTPException(400, '邀请码无效')

    def sign_in(user, response):
        token, digest = generate_session_token()
        if not store.create_session(user['id'], digest, settings.session_ttl_days):
            raise HTTPException(403, '账号已禁用')
        response.set_cookie(settings.session_cookie_name, token, max_age=settings.session_ttl_days * 86400,
                            httponly=True, secure=settings.cookie_secure, samesite='lax')
        return UserView(**{field: user[field] for field in UserView.model_fields})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, error):
        # FastAPI's default errors echo invalid input, including credentials and codes.
        if '/api/v1/auth/' in request.url.path or '/api/v1/admin/' in request.url.path:
            return JSONResponse({'detail': '账号信息格式不正确'}, status_code=422)
        return await request_validation_exception_handler(request, error)

    @app.exception_handler(DailyLimitExceeded)
    async def daily_limit(request, error):
        return JSONResponse({'detail': '今日真实生成任务已达上限'}, status_code=429)

    @app.get('/api/v1/auth/me', response_model=AuthSessionView)
    async def me(user=Depends(current_user)):
        return {'authenticated': user is not None, 'user': user}

    def require_email_codes():
        if not settings.email_code_enabled:
            raise HTTPException(503, '邮件验证码服务尚未配置')

    def consume_code(email, purpose, code):
        store.verify_and_consume_email_code(email, purpose, hash_email_code(email, purpose, code),
                                            max_attempts=settings.email_code_max_attempts)

    @app.post('/api/v1/auth/send-code', response_model=SendCodeResponse, dependencies=[Depends(email_code_limit)])
    async def send_code(data: SendCodeRequest):
        require_email_codes()
        user = store.get_user_by_email(data.email)
        if data.purpose == 'register':
            if user:
                raise HTTPException(409, '该邮箱已注册')
        elif not user:
            raise HTTPException(404, '该邮箱尚未注册')
        elif not user['is_active']:
            raise HTTPException(403, '账号已禁用')

        code = generate_email_code()
        try:
            code_id = store.issue_email_code(
                data.email, data.purpose, hash_email_code(data.email, data.purpose, code),
                ttl_seconds=settings.email_code_ttl_seconds, cooldown_seconds=settings.email_code_cooldown_seconds,
                daily_limit=settings.email_code_daily_limit)
        except CodeCooldownError as exc:
            raise HTTPException(429, str(exc), headers={'Retry-After': str(exc.retry_after)}) from None
        except CodeDailyLimitError:
            raise HTTPException(429, '今日该邮箱验证码发送已达上限') from None

        dev_code = None
        if settings.smtp_ready:
            try:
                await send_verification_email(settings, data.email, code, data.purpose)
            except MailDeliveryError:
                store.revoke_email_code(code_id)
                raise HTTPException(502, '验证码邮件发送失败，请稍后重试') from None
        elif settings.email_code_dev_echo:
            logger.info('开发模式已返回邮箱验证码，用途为 %s', data.purpose)
            dev_code = code
        return SendCodeResponse(cooldown_seconds=settings.email_code_cooldown_seconds,
                                expires_in_seconds=settings.email_code_ttl_seconds, dev_code=dev_code)

    @app.post('/api/v1/auth/register', response_model=UserView, status_code=201, dependencies=[Depends(auth_limit)])
    def register(data: RegisterRequest, response: Response):
        if settings.email_code_enabled and store.get_user_by_email(data.email):
            raise HTTPException(409, '该邮箱已注册')
        if data.invite_code:
            check_invite(data.invite_code)
        if settings.email_code_enabled:
            if not data.verification_code.strip():
                raise HTTPException(400, '请输入邮箱验证码')
            try:
                consume_code(data.email, 'register', data.verification_code)
            except InvalidVerificationCode as exc:
                raise HTTPException(400, str(exc)) from None
        try:
            user = store.create_user(data.email, hash_password(data.password), data.username,
                                     can_live=bool(data.invite_code))
        except EmailExists:
            raise HTTPException(409, '该邮箱已注册') from None
        return sign_in(user, response)

    @app.post('/api/v1/auth/login', response_model=UserView, dependencies=[Depends(auth_limit)])
    def login(data: LoginRequest, response: Response):
        user = store.get_user_by_email(data.email)
        if not verify_password(data.password, user['password_hash'] if user else None):
            raise HTTPException(401, '邮箱或密码错误')
        if not user['is_active']:
            raise HTTPException(403, '账号已禁用')
        return sign_in(user, response)

    @app.post('/api/v1/auth/login-code', response_model=UserView, dependencies=[Depends(auth_limit)])
    def login_code(data: CodeLoginRequest, response: Response):
        require_email_codes()
        user = store.get_user_by_email(data.email)
        if not user:
            raise HTTPException(401, '邮箱或验证码错误')
        if not user['is_active']:
            raise HTTPException(403, '账号已禁用')
        try:
            consume_code(data.email, 'login', data.verification_code)
        except InvalidVerificationCode:
            raise HTTPException(401, '验证码无效、不正确或已过期') from None
        return sign_in(user, response)

    @app.post('/api/v1/auth/logout')
    async def logout(request: Request, response: Response):
        token = request.cookies.get(settings.session_cookie_name)
        if token:
            store.delete_session(hash_token(token))
        response.delete_cookie(settings.session_cookie_name, httponly=True, secure=settings.cookie_secure, samesite='lax')
        return {'ok': True}

    @app.post('/api/v1/auth/activate-live', response_model=UserView)
    async def activate_live(data: ActivateLiveRequest, user=Depends(require_user), _=Depends(auth_limit)):
        check_invite(data.invite_code)
        store.update_user(user['id'], can_live=True)
        return {**user, 'can_live': True}

    @app.get('/api/v1/admin/users', response_model=AdminUserPage)
    async def users(admin=Depends(require_admin)):
        items = store.list_users()
        return {'items': items, 'total': len(items)}

    @app.patch('/api/v1/admin/users/{user_id}', response_model=AdminUserView)
    async def update_user(user_id: str, data: AdminUserUpdateRequest, admin=Depends(require_admin)):
        if user_id == admin['id'] and data.is_active is False:
            raise HTTPException(400, '不能禁用自己的账号')
        try:
            return store.update_user(user_id, **data.model_dump())
        except KeyError:
            raise HTTPException(404, '用户不存在') from None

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
                'demo_ready': True, 'invite_code_enabled': bool(settings.live_invite_code.strip()),
                'email_code_enabled': settings.email_code_enabled,
                'email_code_cooldown_seconds': settings.email_code_cooldown_seconds}

    @app.get('/api/v1/workflow', response_model=WorkflowView)
    async def workflow():
        return {'nodes': NODES}

    IdempotencyKey = Annotated[str, Header(min_length=1, max_length=128)]

    @app.post('/api/v1/tasks', response_model=TaskView, status_code=202)
    async def create(request: TravelRequest, idempotency_key: IdempotencyKey, user=Depends(writer)):
        check_live(user, request.mode)
        return service.create(request, idempotency_key, user_id=user['id'])

    @app.get('/api/v1/tasks', response_model=TaskPage | TaskSummaryPage)
    async def listing(offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=100),
                      summary: bool = False, user=Depends(require_user)):
        if summary:
            return TaskSummaryPage.model_validate(store.summaries(offset, limit, user_id=user['id']))
        return TaskPage.model_validate(store.listing(offset, limit, user_id=user['id']))

    @app.get('/api/v1/tasks/{task_id}', response_model=TaskView)
    async def detail(task_id: uuid.UUID, user=Depends(require_user)):
        return store.get(str(task_id), user_id=user['id'])

    @app.post('/api/v1/tasks/{task_id}/retry', response_model=TaskView, status_code=202)
    async def retry(task_id: uuid.UUID, idempotency_key: IdempotencyKey, user=Depends(writer)):
        old = store.get(str(task_id), user_id=user['id'])
        check_live(user, old.request.mode)
        if old.status != 'failed':
            raise HTTPException(409, '只有失败任务可以重试')
        return service.create(old.request, f'retry:{task_id}:{idempotency_key}', old.id, user_id=user['id'])

    @app.post('/api/v1/tasks/{task_id}/resume', response_model=TaskView, status_code=202)
    async def resume(task_id: uuid.UUID, user=Depends(writer)):
        old = store.get(str(task_id), user_id=user['id'])
        check_live(user, old.request.mode, existing=True)
        if old.status != 'failed' or store.get_checkpoint(old.id, user_id=user['id']) is None:
            raise HTTPException(409, '只有存在检查点的失败任务可以断点恢复')
        try:
            return service.resume(old.id, user_id=user['id'])
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get('/api/v1/tasks/{task_id}/memory', response_model=TaskMemory)
    async def memory(task_id: uuid.UUID, user=Depends(require_user)):
        return store.get_memory(str(task_id), user_id=user['id'])

    @app.post('/api/v1/tasks/{task_id}/correct', response_model=TaskView, status_code=202)
    async def correct(task_id: uuid.UUID, correction: TaskCorrectionRequest, user=Depends(writer)):
        task = store.get(str(task_id), user_id=user['id'])
        check_live(user, task.request.mode, existing=True)
        try:
            return await service.correct(task.id, correction, user_id=user['id'])
        except CorrectionConflict as exc:
            raise HTTPException(409, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.get('/api/v1/tasks/{task_id}/events', response_model=EventPage)
    async def events(task_id: uuid.UUID, after: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=1000),
                     user=Depends(require_user)):
        items = store.events(str(task_id), after, limit, user_id=user['id'])
        return {'items': items, 'next_after': items[-1]['seq'] if items else after}

    @app.get('/api/v1/tasks/{task_id}/stream')
    async def stream(task_id: uuid.UUID, request: Request, after: int = Query(0, ge=0), last_event_id: str | None = Header(None),
                     user=Depends(require_user)):
        tid = str(task_id)
        store.get(tid, user_id=user['id'])
        try:
            cursor = max(after, int(last_event_id or 0))
        except ValueError:
            raise HTTPException(400, '无效事件序号')
        slots = ExitStack()
        for key in (f"user:{user['id']}", f'ip:{request.state.ip}'):
            if not guard.acquire(key, settings.max_sse_per_user):
                slots.close()
                raise HTTPException(429, '并发事件流已达上限', headers={'Retry-After': '1'})
            slots.callback(guard.release, key)

        async def generate():
            nonlocal cursor
            try:
                while not await request.is_disconnected() and await current_user(request):
                    items = store.events(tid, cursor, user_id=user['id'])
                    for item in items:
                        cursor = item['seq']
                        yield f'id: {cursor}\nevent: update\ndata: {json.dumps(item, ensure_ascii=False)}\n\n'
                    if len(items) == 500:
                        continue
                    if store.get(tid, user_id=user['id']).status in TERMINAL:
                        yield 'event: end\ndata: {}\n\n'
                        break
                    yield ': heartbeat\n\n'
                    await asyncio.sleep(1)
            finally:
                slots.close()

        return GuardedStream(generate(), slots)

    @app.get('/api/v1/tasks/{task_id}/nodes/{node_id}')
    async def node_detail(task_id: uuid.UUID, node_id: str, user=Depends(require_user)):
        task = store.get(str(task_id), user_id=user['id'])
        if node_id not in task.nodes:
            raise HTTPException(404, '该节点尚未执行')
        return {'node': task.nodes[node_id], 'events': [e for e in store.events(task.id, limit=1000, user_id=user['id']) if e['node_id'] == node_id]}

    @app.get('/api/v1/tasks/{task_id}/export')
    async def export(task_id: uuid.UUID, request: Request, format: str = Query('json', pattern='^(json|markdown)$'),
                     user=Depends(require_user)):
        throttle('export', f"{request.state.ip}:{user['id']}", settings.export_rate_limit)
        task = store.get(str(task_id), user_id=user['id'])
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
    async def parse(request: ParseRequest, user=Depends(writer)):
        check_live(user, request.mode)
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
