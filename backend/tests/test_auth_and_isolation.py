import asyncio
import hashlib
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta

import pytest
from fastapi.testclient import TestClient

from app.auth import (default_username, generate_session_token, hash_password, hash_token,
                      normalize_email, validate_password, verify_password)
from app.config import Settings
from app.main import create_app
from app.models import ParseResponse, TravelRequest, now
from app.providers import Providers
from app.ratelimit import RateLimiter
from app.storage import Store, DailyLimitExceeded, EmailExists
from app.workflow import Workflow


AUTH = '/api/v1/auth'
TASKS = '/api/v1/tasks'
PARSE = '/api/v1/requirements/parse'
ADMIN = '/api/v1/admin/users'
READY = '/api/v1/readiness'
EMAIL = 'alice@example.test'
PASSWORD = 'test-password-123'
INVITE = '测试邀请码'
TRIP = {'destination': '杭州', 'start_date': '2026-12-10', 'end_date': '2026-12-11'}


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_path=str(tmp_path / 'accounts.sqlite3'), openai_api_key='offline',
                    live_invite_code=INVITE, rate_limit_enabled=False, cookie_secure=False,
                    initial_user_email='', admin_email='', root_path='', trust_proxy_headers=False)


@pytest.fixture
def app(settings):
    return create_app(settings)


def register(client, email=EMAIL, username='测试旅人', **extra):
    response = client.post(AUTH + '/register', json={'email': email, 'password': PASSWORD, 'username': username, **extra})
    assert response.status_code == 201, response.text
    return response.json()


def login(client, email=EMAIL, password=PASSWORD):
    return client.post(AUTH + '/login', json={'email': email, 'password': password})


def submit(client, key='shared', **extra):
    return client.post(TASKS, headers={'Idempotency-Key': key}, json={**TRIP, **extra})


def test_password_email_and_tokens():
    assert normalize_email(' Alice@EXAMPLE.Test ') == EMAIL
    assert default_username('x' * 50 + '@example.test') == 'x' * 40
    assert default_username(EMAIL, ' 用户 ') == '用户'
    assert validate_password('  abcdef  ') == '  abcdef  '
    for email in ('a@@b.c', 'a@b', '@b.c', 'a@b..c', 'a b@example.test', 'x' * 251 + '@b.c'):
        with pytest.raises(ValueError):
            normalize_email(email)
    for password in ('short', ' ' * 8, 'a' * 129):
        with pytest.raises(ValueError):
            validate_password(password)
    encoded = hash_password(PASSWORD)
    scheme, salt, digest = encoded.split('$')
    assert scheme == 'scrypt' and len(salt) == 32 and len(digest) == 64
    assert digest == hashlib.scrypt(PASSWORD.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1, dklen=32).hex()
    assert hash_password(PASSWORD) != encoded
    assert verify_password(PASSWORD, encoded)
    assert not verify_password('wrong', encoded)
    assert not verify_password(PASSWORD, 'scrypt$invalid$hash')
    token, hashed = generate_session_token()
    assert hash_token(token) == hashed == hashlib.sha256(token.encode()).hexdigest()


def test_cookie_session_lifecycle_and_conflicts(app):
    c = TestClient(app)
    store = app.state.store
    anonymous = {'authenticated': False, 'user': None}
    assert c.get(AUTH + '/me').json() == anonymous
    data = {'email': ' ALICE@example.TEST ', 'password': PASSWORD, 'username': ' alice '}
    response = c.post(AUTH + '/register', json=data)
    assert response.status_code == 201
    user = response.json()
    assert user['email'] == EMAIL and user['username'] == 'alice'
    assert user['role'] == 'user' and user['can_live'] is False and user['is_active'] is True
    assert set(user) == {'id', 'email', 'username', 'role', 'can_live', 'is_active', 'created_at'}
    cookie = response.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'samesite=lax' in cookie and 'max-age=1209600' in cookie
    raw = c.cookies['xingji_session']
    with store.connection() as db:
        row = dict(db.execute('SELECT * FROM sessions').fetchone())
        assert row['token_hash'] == hash_token(raw) and raw not in str(row)
        assert datetime.fromisoformat(row['expires_at']) - datetime.fromisoformat(row['created_at']) == timedelta(days=14)
    assert c.get(AUTH + '/me').json() == {'authenticated': True, 'user': user}
    assert c.post(AUTH + '/register', json={**data, 'email': EMAIL}).status_code == 409
    assert c.post(AUTH + '/logout').json() == {'ok': True}
    assert 'xingji_session' not in c.cookies
    assert store.get_session_user(hash_token(raw)) is None
    assert c.get(AUTH + '/me').json() == anonymous
    for email in (EMAIL, 'missing@example.test'):
        assert login(c, email, 'wrong').status_code == 401
        error = login(c, email, 'wrong-password')
        assert error.status_code == 401 and error.json()['detail'] == '邮箱或密码错误'
    assert login(c).json() == user
    assert c.cookies['xingji_session'] != raw
    assert c.get(AUTH + '/me').json()['user'] == user


@pytest.mark.parametrize('bad', [
    {'email': 'bad'}, {'password': 'short'}, {'password': ' ' * 10}, {'password': 'a' * 129},
    {'username': ''}, {'username': '   '}, {'username': 'a' * 41},
    {'role': 'admin'}, {'can_live': True}, {'invite_code': 'a' * 129},
])
def test_registration_validation_does_not_echo_secrets(app, bad):
    data = {'email': EMAIL, 'password': PASSWORD, 'username': '测试旅人', 'invite_code': INVITE, **bad}
    response = TestClient(app).post(AUTH + '/register', json=data)
    assert response.status_code == 422
    assert data['password'] not in response.text and data['invite_code'] not in response.text
    assert app.state.store.list_users() == []


def test_cookie_options_and_expiry(settings):
    settings.session_cookie_name = 'custom_cookie'
    settings.cookie_secure = True
    settings.session_ttl_days = 1
    app = create_app(settings)
    c = TestClient(app, base_url='https://testserver')
    user = register(c, username='旅行者')
    assert user['username'] == '旅行者'
    cookie = next(iter(c.cookies.jar))
    assert cookie.secure and cookie.name == 'custom_cookie'
    store = app.state.store
    assert c.get(AUTH + '/me').json()['authenticated']
    store.create_session(user['id'], 'expired', -1)
    assert store.get_session_user('expired') is None
    assert store.purge_expired_sessions() == 1
    store.delete_user_sessions(user['id'])
    assert c.get(TASKS).status_code == 401


def test_invitation_and_live_access(app, monkeypatch):
    c = TestClient(app)
    assert c.get(READY).json()['invite_code_enabled'] is True
    bad = {'invite_code': 'wrong'}
    assert c.post(AUTH + '/register', json={'email': EMAIL, 'password': PASSWORD, 'username': '测试旅人', **bad}).status_code == 400
    assert c.post(AUTH + '/activate-live', json=bad).status_code == 401
    assert register(c)['can_live'] is False
    assert submit(c).status_code == 202
    parse = {'message': '杭州旅行', 'mode': 'live'}
    denied = submit(c, 'live', mode='live')
    assert denied.status_code == 403
    assert denied.json()['detail'] == '当前账号仅支持演示模式，请输入邀请码或联系管理员开通真实生成权限'
    assert c.post(PARSE, json=parse).status_code == 403
    assert c.post(AUTH + '/activate-live', json=bad).status_code == 400
    assert c.post(AUTH + '/activate-live', json={'invite_code': INVITE}).json()['can_live'] is True
    assert c.get(AUTH + '/me').json()['user']['can_live'] is True
    assert submit(c, 'live', mode='live').status_code == 202

    async def model(self, *args):
        return ParseResponse(extracted={'destination': '杭州'}, missing=[], message='ok')

    monkeypatch.setattr(Providers, 'model', model)
    assert c.post(PARSE, json=parse).json()['extracted'] == {'destination': '杭州'}
    other = TestClient(app)
    assert register(other, 'bob@example.test', invite_code=INVITE)['can_live'] is True
    assert submit(other, mode='live').status_code == 202


def test_disabled_invites(settings):
    settings.live_invite_code = '  '
    c = TestClient(create_app(settings))
    assert c.get(READY).json()['invite_code_enabled'] is False
    register(c)
    assert c.post(AUTH + '/activate-live', json={'invite_code': '  '}).status_code == 400
    assert c.post(AUTH + '/activate-live', json={'invite_code': INVITE}).status_code == 400


def test_all_task_routes_enforce_ownership_and_idempotency(app):
    a, b, guest = (TestClient(app) for _ in range(3))
    owner = register(a)
    register(b, 'bob@example.test')
    tid = submit(a).json()['id']
    assert submit(a).json()['id'] == tid
    assert submit(a, destination='上海').status_code == 409
    store = app.state.store
    with store.connection() as db:
        assert db.execute('SELECT idem FROM tasks').fetchone()[0] == owner['id'] + ':shared'
    for suffix in ('', '?summary=true'):
        assert b.get(TASKS + suffix).json() == {'items': [], 'total': 0}
        assert guest.get(TASKS + suffix).status_code == 401
    assert submit(guest).status_code == 401
    assert guest.post(PARSE, json={'message': '杭州'}).status_code == 401
    paths = [('GET', s, {}) for s in ('', '/nodes/brief', '/events', '/stream', '/export', '/memory')]
    paths += [('POST', '/retry', {'headers': {'Idempotency-Key': 'retry'}}),
              ('POST', '/resume', {}), ('POST', '/correct', {'json': {'message': '改为三人'}})]
    for client, status, detail in ((b, 404, '任务不存在'), (guest, 401, '请先登录后再继续操作')):
        for method, path, kwargs in paths:
            response = client.request(method, f'{TASKS}/{tid}{path}', **kwargs)
            assert response.status_code == status, (path, response.text)
            assert response.json() == {'detail': detail}
    other = submit(b, destination='北京').json()['id']
    assert tid != other
    for client, expected in ((a, tid), (b, other)):
        for suffix in ('', '?summary=true'):
            page = client.get(TASKS + suffix).json()
            assert page['total'] == 1 and page['items'][0]['id'] == expected
    assert store.get_memory(tid).version == 0
    assert len(store.events(tid)) == 1


def legacy_db(settings, version=3):
    ids = [str(uuid.uuid4()) for _ in range(2)]
    db = sqlite3.connect(settings.database_path)
    try:
        db.executescript('''
            CREATE TABLE tasks(
                id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL, request TEXT NOT NULL, result TEXT,
                nodes TEXT NOT NULL DEFAULT '{}', sources TEXT NOT NULL DEFAULT '[]',
                stats TEXT NOT NULL DEFAULT '{}', error TEXT, parent_id TEXT,
                idem TEXT UNIQUE, request_hash TEXT NOT NULL);
        ''')
        db.execute(f'PRAGMA user_version={version}')
        for tid, mode in zip(ids, ('demo', 'live')):
            raw = TravelRequest(**TRIP, mode=mode).model_dump_json()
            db.execute('''INSERT INTO tasks(id,status,created_at,updated_at,request,idem,request_hash)
                          VALUES(?,?,?,?,?,?,?)''',
                       (tid, 'failed', now(), now(), raw, tid, hashlib.sha256(raw.encode()).hexdigest()))
        db.commit()
    finally:
        db.close()
    return set(ids)


@pytest.mark.parametrize('version', [1, 2, 3])
def test_migration_and_bootstrap(settings, version):
    ids = legacy_db(settings, version)
    settings.initial_user_email, settings.initial_user_password = EMAIL, PASSWORD
    settings.admin_email, settings.admin_password = 'admin@example.test', 'admin-password'
    store = Store(settings.database_path)
    store.bootstrap_accounts(settings)
    owner = store.get_user_by_email(EMAIL)
    admin = store.get_user_by_email(settings.admin_email)
    assert owner['can_live'] and owner['role'] == 'user'
    assert admin['can_live'] and admin['role'] == 'admin' and admin['is_active']
    assert {item.id for item in store.listing(user_id=owner['id'])['items']} == ids
    assert store.summaries(user_id=admin['id'])['total'] == 0
    assert store.count_user_live_tasks_today(owner['id']) == 1
    with store.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
        assert [row['name'] for row in db.execute('PRAGMA table_info(tasks)')].count('user_id') == 1
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert {'tasks_user_created', 'sessions_user', 'sessions_expires'} <= {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert {row[0] for row in db.execute('SELECT idem FROM tasks')} == ids
    settings.initial_user_password = settings.admin_password = 'new-password'
    store.update_user(admin['id'], can_live=False, is_active=False)
    store.update_user(owner['id'], can_live=False)
    app = create_app(settings)
    c = TestClient(app)
    assert login(c).json()['can_live'] is True
    assert c.get(TASKS).json()['total'] == 2
    assert login(c, settings.admin_email, 'admin-password').json()['can_live'] is True
    assert c.get(TASKS).json()['total'] == 0
    users = c.get(ADMIN).json()
    assert users['total'] == 2
    assert users['items'][1]['task_count'] == 2 and users['items'][1]['live_today_count'] == 1


@pytest.mark.parametrize('same_email', [True, False])
def test_admin_fallback_and_shared_bootstrap_account(settings, same_email):
    ids = legacy_db(settings)
    store = Store(settings.database_path)
    store.bootstrap_accounts(settings)
    assert not store.list_users() and store.listing()['total'] == 2
    settings.admin_email, settings.admin_password = EMAIL, PASSWORD
    if same_email:
        settings.initial_user_email, settings.initial_user_password = EMAIL.upper(), 'different-password'
    store.bootstrap_accounts(settings)
    [admin] = store.list_users()
    assert admin['role'] == 'admin' and admin['can_live']
    assert verify_password(PASSWORD, store.get_user_by_id(admin['id'])['password_hash'])
    assert {task.id for task in store.listing(user_id=admin['id'])['items']} == ids


def test_admin_permissions_statistics_and_revocation(settings):
    settings.admin_email, settings.admin_password = 'admin@example.test', 'admin-password'
    app = create_app(settings)
    store = app.state.store
    admin, c, second = (TestClient(app) for _ in range(3))
    assert admin.get(ADMIN).status_code == 401
    manager = login(admin, settings.admin_email, settings.admin_password).json()
    user = register(c)
    assert login(second).status_code == 200
    url = ADMIN + '/' + user['id']
    assert c.get(ADMIN).status_code == 403
    assert c.patch(url, json={'can_live': True}).status_code == 403
    assert admin.patch(ADMIN + '/' + manager['id'], json={'is_active': False}).status_code == 400
    assert admin.patch(ADMIN + '/unknown', json={'can_live': True}).status_code == 404
    for bad in ({'role': 'admin'}, {'can_live': 'false'}, {'password': 'new-password'}):
        assert admin.patch(url, json=bad).status_code == 422
    assert admin.patch(url, json={'can_live': True}, headers={'Origin': 'https://evil.test'}).status_code == 403
    assert admin.patch(url, json={'can_live': True}).json()['can_live'] is True
    tid = submit(c, mode='live').json()['id']
    assert admin.get(TASKS + '/' + tid).status_code == 404
    response = admin.get(ADMIN)
    assert 'password' not in response.text and INVITE not in response.text
    assert response.json()['total'] == 2
    assert response.json()['items'][1] == {**user, 'can_live': True, 'task_count': 1, 'live_today_count': 1}
    store.emit(tid, 'task_failed', {}, status='failed')
    store.save_checkpoint(tid, completed_nodes=['brief'])
    assert admin.patch(url, json={'can_live': False}).json()['can_live'] is False
    for action in ('correct', 'resume', 'retry'):
        assert c.post(f'{TASKS}/{tid}/{action}', headers={'Idempotency-Key': 'x'},
                      json={'message': '改为三人'}).status_code == 403
    assert admin.patch(url, json={'is_active': False}).json()['is_active'] is False
    assert c.get(TASKS).status_code == second.get(TASKS).status_code == 401
    assert login(c).status_code == 403
    assert admin.patch(url, json={'is_active': True}).status_code == 200
    assert second.get(TASKS).status_code == 401
    assert login(c).status_code == 200
    with pytest.raises(EmailExists):
        store.create_user(EMAIL.upper(), 'unused', 'test')


def test_live_daily_limit_replay_utc_and_admin(settings):
    settings.admin_email, settings.admin_password = 'admin@example.test', 'admin-password'
    settings.live_daily_limit = 1
    settings.rate_limit_enabled = True
    app = create_app(settings)
    c = TestClient(app)
    user = register(c, invite_code=INVITE)
    store = app.state.store
    tid = submit(c, mode='live').json()['id']
    assert submit(c, mode='live').json()['id'] == tid
    assert submit(c, mode='live', destination='北京').status_code == 409
    assert submit(c, 'new', mode='live').status_code == 429
    store.emit(tid, 'task_failed', {}, status='failed')
    store.save_checkpoint(tid, completed_nodes=['brief'])
    for action in ('correct', 'resume', 'retry'):
        assert c.post(f'{TASKS}/{tid}/{action}', headers={'Idempotency-Key': 'x'},
                      json={'message': '改为三人'}).status_code == 429
    assert submit(c, 'demo').status_code == 202
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    with store.connection() as db:
        db.execute('UPDATE tasks SET created_at=? WHERE id=?', (yesterday, tid))
    assert store.count_user_live_tasks_today(user['id']) == 0
    retry = c.post(f'{TASKS}/{tid}/retry', headers={'Idempotency-Key': 'x'})
    assert retry.status_code == 202 and retry.json()['parent_id'] == tid
    assert store.get(retry.json()['id'], user_id=user['id']).request.mode == 'live'
    assert store.count_user_live_tasks_today(user['id']) == 1
    assert login(c, settings.admin_email, settings.admin_password).status_code == 200
    for key in ('one', 'two'):
        assert submit(c, key, mode='live').status_code == 202


def test_concurrent_daily_limit(app):
    store = app.state.store
    uid = register(TestClient(app), invite_code=INVITE)['id']
    request = TravelRequest(**TRIP, mode='live')

    def create(i):
        try:
            return store.create(request, str(i), 10, user_id=uid, live_daily_limit=1).id
        except DailyLimitExceeded:
            return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert len([tid for tid in pool.map(create, range(4)) if tid]) == 1
    assert store.count_user_live_tasks_today(uid) == 1


def limited(response):
    assert response.status_code == 429
    assert int(response.headers['Retry-After']) >= 1


def test_auth_write_export_limits(settings):
    settings.rate_limit_enabled = True
    settings.auth_rate_limit = settings.write_rate_limit = settings.export_rate_limit = 1
    app = create_app(settings)
    c = TestClient(app)
    register(c)
    limited(login(c))
    limited(c.post(AUTH + '/activate-live', json={'invite_code': INVITE}))
    limited(c.post(AUTH + '/register', json={'email': 'bob@example.test', 'password': PASSWORD, 'username': 'Bob'}))
    tid = submit(c).json()['id']
    limited(submit(c, 'new'))
    limited(c.post(PARSE, json={'message': '杭州'}))
    for action in ('retry', 'resume', 'correct'):
        limited(c.post(f'{TASKS}/{tid}/{action}', headers={'Idempotency-Key': 'new'}, json={'message': '三人'}))
    store = app.state.store
    plan = Workflow(tid, store.get(tid).request, store, settings).demo_plan()
    store.emit(tid, 'task_completed', {}, status='completed', result=plan.model_dump(mode='json'))
    assert c.get(f'{TASKS}/{tid}/export').status_code == 200
    limited(c.get(f'{TASKS}/{tid}/export?format=markdown'))


@pytest.mark.parametrize('trusted', [True, False])
def test_read_limit_proxy_and_health(settings, trusted):
    settings.rate_limit_enabled = True
    settings.read_rate_limit = 1
    settings.trust_proxy_headers = trusted
    c = TestClient(create_app(settings), root_path='/travel')
    assert c.get('/travel' + READY).status_code == 200
    forwarded = {'X-Forwarded-For': '192.0.2.1, 192.0.2.2'}
    response = c.get(AUTH + '/me', headers=forwarded)
    if trusted:
        assert response.status_code == 200
        limited(c.get(READY, headers={'X-Forwarded-For': '192.0.2.1, 192.0.2.3'}))
        assert c.get(READY, headers={**forwarded, 'X-Real-IP': '192.0.2.3'}).status_code == 200
        limited(c.get(READY, headers={'X-Real-IP': '192.0.2.3'}))
    else:
        limited(response)
        limited(c.get(READY, headers={'X-Real-IP': '192.0.2.3'}))
    assert c.get('/api/health').status_code == 200


def test_sliding_window_and_expired_key_cleanup(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr('app.ratelimit.time.monotonic', lambda: clock[0])
    limiter = RateLimiter()
    assert limiter.check('read', 'a', 2) == (True, 0)
    clock[0] += 12.3
    assert limiter.check('read', 'a', 2) == (True, 0)
    assert limiter.check('read', 'a', 2) == (False, 48)
    for i in range(4100):
        assert limiter.check('write', str(i), 1, 10)[0]
    clock[0] = 160
    assert limiter.check('read', 'a', 2) == (True, 0)
    assert limiter.check('read', 'a', 2) == (False, 13)
    assert len(limiter._buckets) == 1


def test_body_size_declared_actual_chunked_and_csrf(settings):
    settings.max_request_bytes = 16
    c = TestClient(create_app(settings))
    url = AUTH + '/logout'
    assert c.post(url, content=b'a', headers={'Content-Length': '17'}).status_code == 413
    assert c.post(url, content=b'a' * 17, headers={'Content-Length': '1'}).status_code == 413
    assert c.post(url, content=iter([b'a' * 8, b'b' * 9])).status_code == 413
    assert c.post(url, content=b'a' * 16).status_code == 200
    for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        assert c.request(method, url, headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403


async def test_sse_in_flight_limits_and_disconnect(settings):
    settings.rate_limit_enabled = True
    settings.max_sse_per_user = 1
    settings.trust_proxy_headers = True
    app = create_app(settings)
    a, b = TestClient(app), TestClient(app)
    register(a)
    register(b, 'bob@example.test')
    tid, other = submit(a).json()['id'], submit(b).json()['id']
    url = f'{TASKS}/{tid}/stream'
    started, disconnected = asyncio.Event(), asyncio.Event()
    requests = [{'type': 'http.request', 'body': b'', 'more_body': False}]

    async def receive():
        if requests:
            return requests.pop()
        await disconnected.wait()
        return {'type': 'http.disconnect'}

    async def send(message):
        if message['type'] == 'http.response.start':
            assert message['status'] == 200
        elif message.get('body'):
            started.set()

    scope = {'type': 'http', 'method': 'GET', 'path': url, 'scheme': 'http', 'query_string': b'',
             'client': ('testclient', 1), 'server': ('testserver', 80), 'asgi': {'spec_version': '2.3'},
             'headers': [(b'cookie', f"xingji_session={a.cookies['xingji_session']}".encode())]}
    active = asyncio.create_task(app(scope, receive, send))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        for task in (tid, other):
            app.state.store.emit(task, 'task_failed', {}, status='failed')
        # Same user from a different IP, then a different user from the original IP.
        limited(a.get(url, headers={'X-Real-IP': '192.0.2.3'}))
        limited(b.get(f'{TASKS}/{other}/stream'))
        assert 'event: end' in b.get(f'{TASKS}/{other}/stream', headers={'X-Real-IP': '192.0.2.4'}).text
    finally:
        disconnected.set()
        await asyncio.wait_for(active, timeout=3)
    assert 'event: end' in a.get(url).text
    assert 'event: end' in a.get(url).text


async def test_sensitive_settings_redaction(settings):
    settings.initial_user_password = 'initial-"secret'
    settings.admin_password = 'admin-test-secret'
    settings.bocha_api_key = 'bocha-test-secret'
    secrets = [settings.initial_user_password, settings.admin_password, settings.bocha_api_key,
               settings.live_invite_code, settings.openai_api_key]
    provider = Providers(settings, False, lambda *args: None)
    try:
        assert provider.clean(secrets) == ['[REDACTED]'] * len(secrets)
        assert all(secret not in repr(settings) for secret in secrets)
        settings.live_invite_code = '3000'
        assert provider.clean({'budget_total': 3000, 'password': PASSWORD, 'note': 'code 3000'}) == {
            'budget_total': 3000, 'password': '[REDACTED]', 'note': 'code [REDACTED]'}
    finally:
        await provider.close()


def test_defaults_openapi_and_unassigned_history(settings):
    ids = legacy_db(settings)
    settings.live_invite_code = ''
    app = create_app(settings)
    c = TestClient(app)
    assert not app.state.store.list_users()
    assert c.get(READY).json()['invite_code_enabled'] is False
    schema = c.get('/api/openapi.json').json()
    assert {AUTH + suffix for suffix in ('/me', '/register', '/login', '/logout', '/activate-live')} <= schema['paths'].keys()
    assert set(schema['components']['schemas']['UserView']['properties']) == {
        'id', 'email', 'username', 'role', 'can_live', 'is_active', 'created_at'}
    register(c)
    assert c.get(TASKS).json()['total'] == 0
    for tid in ids:
        assert c.get(f'{TASKS}/{tid}').status_code == 404
    assert app.state.store.listing()['total'] == 2


def test_bootstrap_existing_accounts_keeps_password_and_owned_records(settings):
    app = create_app(settings)
    c = TestClient(app)
    owner = register(c)
    tid = submit(c).json()['id']
    manager = register(c, 'manager@example.test')
    store = app.state.store
    store.update_user(manager['id'], is_active=False)
    settings.admin_email, settings.admin_password = manager['email'], 'another-password'
    settings.initial_user_email, settings.initial_user_password = 'initial@example.test', 'initial-password'
    store.bootstrap_accounts(settings)
    promoted = login(c, manager['email']).json()
    assert promoted['role'] == 'admin' and promoted['can_live'] and promoted['is_active']
    assert store.get(tid, user_id=owner['id']).id == tid
    assert store.get_user_by_email(settings.initial_user_email)['role'] == 'user'
    assert login(c, manager['email'], settings.admin_password).status_code == 401
