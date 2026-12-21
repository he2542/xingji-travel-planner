import hashlib
import re
import smtplib
import ssl
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, get_ident
from unittest.mock import MagicMock, call

import pytest
from fastapi.testclient import TestClient

from app.auth import generate_email_code, hash_email_code
from app.config import Settings
from app.mailer import send_verification_email
from app.main import create_app
from app.models import TravelRequest
from app.providers import Providers
from app.storage import Store, CodeCooldownError, CodeDailyLimitError, InvalidVerificationCode


AUTH = '/api/v1/auth'
EMAIL = 'alice@example.test'
PASSWORD = 'password-for-tests'
ACCOUNT = {'email': EMAIL, 'password': PASSWORD}
SMTP_SECRET = 'secret-test-smtp-password'


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_path=str(tmp_path / 'codes.sqlite3'))


@pytest.fixture
def client(settings):
    settings.email_code_dev_echo = True
    with TestClient(create_app(settings)) as client:
        yield client


def send(client, purpose='register', email=EMAIL):
    return client.post(AUTH + '/send-code', json={'email': email, 'purpose': purpose})


def login(client, code, email=EMAIL):
    return client.post(AUTH + '/login-code', json={'email': email, 'verification_code': code})


def register(client, **extra):
    return client.post(AUTH + '/register', json={**ACCOUNT, 'username': '测试用户', **extra})


def wrong(code):
    return f'{(int(code) + 1) % 1_000_000:06d}'


def test_default_password_auth_and_disabled_routes(settings):
    assert not settings.smtp_ready and not settings.email_code_dev_echo
    with TestClient(create_app(settings)) as client:
        ready = client.get('/api/v1/readiness').json()
        assert ready['email_code_enabled'] is False
        assert ready['email_code_cooldown_seconds'] == 60
        assert register(client).status_code == 201
        client.post(AUTH + '/logout')
        assert client.post(AUTH + '/login', json=ACCOUNT).status_code == 200
        for response in (send(client), login(client, '123456')):
            assert response.status_code == 503
            assert response.json()['detail'] == '邮件验证码服务尚未配置'


def test_code_format_and_hash_scope(monkeypatch):
    monkeypatch.setattr('secrets.randbelow', lambda bound: 42)
    assert generate_email_code() == '000042'
    digest = hash_email_code(' ALICE@Example.test ', 'register', ' 000042 ')
    assert digest == hashlib.sha256(b'register:alice@example.test:000042').hexdigest()
    assert digest != hash_email_code(EMAIL, 'login', '000042')
    assert digest != hash_email_code('bob@example.test', 'register', '000042')


def test_registration_checks_before_consumption(client, settings, caplog):
    settings.live_invite_code = 'valid-invite'
    caplog.set_level('INFO', logger='app.main')
    assert client.get('/api/v1/readiness').json()['email_code_enabled'] is True
    result = send(client, email=' Alice@EXAMPLE.test ').json()
    code = result['dev_code']
    assert re.fullmatch(r'[0-9]{6}', code)
    assert result == {'ok': True, 'dev_code': code, 'cooldown_seconds': 60, 'expires_in_seconds': 600}
    assert '开发模式' in caplog.text and code not in caplog.text
    assert register(client).status_code == 400
    assert register(client, verification_code='   ').status_code == 400
    assert register(client, verification_code=code, invite_code='wrong').status_code == 400
    assert register(client, verification_code=code, password='short').status_code == 422
    bad = register(client, verification_code=wrong(code))
    assert bad.status_code == 400 and bad.json()['detail'] == '验证码不正确'
    store = client.app.state.store
    digest = hash_email_code(EMAIL, 'register', code)
    with store.connection() as db:
        row = db.execute('SELECT * FROM email_codes').fetchone()
        assert row['code_hash'] == digest and row['attempts'] == 1 and row['consumed_at'] is None
        assert datetime.fromisoformat(row['expires_at']) - datetime.fromisoformat(row['created_at']) == timedelta(minutes=10)
    response = register(client, verification_code=f' {code} ', invite_code=settings.live_invite_code)
    assert response.status_code == 201 and response.json()['can_live'] is True
    assert client.get(AUTH + '/me').json()['user'] == response.json()
    assert register(client, verification_code=code).status_code == 409
    with pytest.raises(InvalidVerificationCode, match='无效或已过期'):
        store.verify_and_consume_email_code(EMAIL, 'register', digest, max_attempts=5)


def test_duplicate_email_does_not_consume_code(client):
    code = send(client).json()['dev_code']
    store = client.app.state.store
    store.create_user(EMAIL, 'unused', 'Alice')
    assert register(client, verification_code=code).status_code == 409
    with store.connection() as db:
        assert db.execute('SELECT consumed_at FROM email_codes').fetchone()[0] is None


def test_login_session_and_account_checks(client, settings):
    assert send(client, 'login').status_code == 404
    assert login(client, '123456').status_code == 401
    store = client.app.state.store
    user = store.create_user(EMAIL, 'unused', 'Alice')
    assert send(client).status_code == 409
    code = send(client, 'login').json()['dev_code']
    assert login(client, wrong(code)).status_code == 401
    response = login(client, f' {code} ', EMAIL.upper())
    assert response.status_code == 200 and response.json()['id'] == user['id']
    assert 'HttpOnly' in response.headers['set-cookie']
    assert client.cookies[settings.session_cookie_name]
    assert client.get(AUTH + '/me').json()['user'] == response.json()
    assert client.get('/api/v1/tasks').json() == {'items': [], 'total': 0}
    client.post(AUTH + '/logout')
    reused = login(client, code)
    assert reused.status_code == 401 and reused.json()['detail'] == '验证码无效、不正确或已过期'
    assert client.get('/api/v1/tasks').status_code == 401
    store.update_user(user['id'], is_active=False)
    assert send(client, 'login').status_code == 403
    assert login(client, code).status_code == 403
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM email_codes').fetchone()[0] == 1


@pytest.mark.parametrize('purpose', ['register', 'login'])
def test_fifth_wrong_attempt_burns_code(client, purpose):
    store = client.app.state.store
    if purpose == 'login':
        store.create_user(EMAIL, 'unused', 'Alice')
    code = send(client, purpose).json()['dev_code']
    for attempt in range(1, 7):
        value = code if attempt == 6 else wrong(code)
        if purpose == 'login':
            assert login(client, value).status_code == 401
        else:
            assert register(client, verification_code=value).status_code == 400
        with store.connection() as db:
            row = db.execute('SELECT attempts,consumed_at FROM email_codes').fetchone()
            assert row['attempts'] == min(attempt, 5)
            assert (row['consumed_at'] is not None) == (attempt >= 5)


def test_cooldown_and_shared_daily_limit(client, settings):
    settings.email_code_daily_limit = 2
    code = send(client).json()['dev_code']
    response = send(client, email=EMAIL.upper())
    assert response.status_code == 429 and 1 <= int(response.headers['Retry-After']) <= 60
    assert register(client, verification_code=code).status_code == 201
    assert send(client, 'login').status_code == 200
    settings.email_code_cooldown_seconds = 0
    limited = send(client, 'login')
    assert limited.status_code == 429 and limited.json()['detail'] == '今日该邮箱验证码发送已达上限'
    assert send(client, email='other@example.test').status_code == 200


def test_ip_and_auth_buckets(client, settings):
    settings.auth_rate_limit = 1
    for i in range(6):
        assert send(client, email=f'{i}@example.test').status_code == 200
    limited = send(client)
    assert limited.status_code == 429 and int(limited.headers['Retry-After']) > 0
    assert login(client, '123456').status_code == 401
    assert login(client, '123456').status_code == 429


@pytest.fixture
def smtp(settings, monkeypatch):
    settings.smtp_host = 'smtp.example.test'
    settings.smtp_username = 'sender@example.test'
    settings.smtp_password = SMTP_SECRET
    ssl_client, plain_client = MagicMock(), MagicMock()
    monkeypatch.setattr(smtplib, 'SMTP_SSL', ssl_client)
    monkeypatch.setattr(smtplib, 'SMTP', plain_client)
    return ssl_client, plain_client


@pytest.mark.parametrize('use_ssl,purpose,title', [(True, 'register', '注册验证码'), (False, 'login', '登录验证码')])
def test_smtp_delivery(client, settings, smtp, use_ssl, purpose, title):
    settings.smtp_use_ssl = use_ssl
    settings.smtp_port = 465 if use_ssl else 587
    settings.smtp_from = '  ' if use_ssl else ' noreply@example.test '
    if purpose == 'login':
        client.app.state.store.create_user(EMAIL, 'unused', 'Alice')
    assert settings.smtp_ready and settings.email_code_dev_echo
    response = send(client, purpose)
    assert response.status_code == 200 and response.json()['dev_code'] is None
    constructor, unused = smtp if use_ssl else smtp[::-1]
    unused.assert_not_called()
    constructor.assert_called_once()
    assert constructor.call_args.args == (settings.smtp_host, settings.smtp_port)
    kwargs = constructor.call_args.kwargs
    assert kwargs['timeout'] == 10
    server = constructor.return_value.__enter__.return_value
    if use_ssl:
        context = kwargs['context']
        server.starttls.assert_not_called()
    else:
        server.starttls.assert_called_once()
        context = server.starttls.call_args.kwargs['context']
        assert server.method_calls[0] == call.starttls(context=context)
    assert isinstance(context, ssl.SSLContext) and context.check_hostname
    server.login.assert_called_once_with(settings.smtp_username, SMTP_SECRET)
    server.send_message.assert_called_once()
    msg = server.send_message.call_args.args[0]
    assert msg['To'] == EMAIL and msg['From'] == (settings.smtp_from.strip() or settings.smtp_username)
    assert msg.get_content_charset() == 'utf-8'
    body = msg.get_content()
    assert title in msg['Subject'] and title in body and '10 分钟' in body and '切勿' in body
    code, = re.findall(r'(?<!\d)\d{6}(?!\d)', body)
    assert code not in response.text and SMTP_SECRET not in response.text
    if purpose == 'login':
        assert login(client, code).status_code == 200
    else:
        assert register(client, verification_code=code).status_code == 201


@pytest.mark.parametrize('error', [OSError, smtplib.SMTPException])
def test_smtp_failure_revokes_code_and_quota(client, settings, smtp, error):
    settings.email_code_daily_limit = 1
    settings.email_code_dev_echo = False
    server = smtp[0].return_value.__enter__.return_value
    server.send_message.side_effect = [error(SMTP_SECRET), {}]
    failed = send(client)
    assert failed.status_code == 502 and failed.json() == {'detail': '验证码邮件发送失败，请稍后重试'}
    with client.app.state.store.connection() as db:
        assert db.execute('SELECT count(*) FROM email_codes').fetchone()[0] == 0
    assert send(client).status_code == 200 and server.send_message.call_count == 2
    assert send(client).status_code == 429


async def test_async_mail_uses_worker_thread(settings, smtp):
    threads = []
    smtp[0].return_value.__enter__.return_value.send_message.side_effect = lambda msg: threads.append(get_ident())
    await send_verification_email(settings, EMAIL, '001234', 'login')
    assert len(threads) == 1 and threads[0] != get_ident()


async def test_smtp_redaction(settings, smtp):
    assert SMTP_SECRET not in repr(settings)
    settings.smtp_password = '  '
    assert not settings.smtp_ready and not settings.email_code_enabled
    settings.smtp_password = SMTP_SECRET
    providers = Providers(settings, True, None)
    try:
        redacted = providers.clean({'SMTP_PASSWORD': 'other', 'message': [f'error {SMTP_SECRET}'],
                                    SMTP_SECRET: {'verification_code': '003333'}})
        assert redacted == {'SMTP_PASSWORD': '[REDACTED]', 'message': ['error [REDACTED]'],
                            '[REDACTED]': {'verification_code': '[REDACTED]'}}
    finally:
        await providers.close()


@pytest.mark.parametrize('route,body', [
    ('register', {**ACCOUNT, 'invite_code': 'test-invite', 'verification_code': 'code-is-too-long'}),
    ('login-code', {'email': EMAIL, 'verification_code': ' 12345 '}),
    ('login-code', {'email': 'bad', 'verification_code': '001234'}),
    ('send-code', {'email': EMAIL, 'purpose': 'reset'}),
    ('send-code', {'email': 'bad', 'purpose': 'register'}),
    ('send-code', {'email': 'local,alice@example.test', 'purpose': 'register'}),
    ('send-code', {'email': 'alice@example.test\r\nBcc:other', 'purpose': 'register'}),
])
def test_validation_never_echoes_credentials(client, route, body):
    response = client.post(f'{AUTH}/{route}', json=body)
    assert response.status_code == 422
    assert response.json() == {'detail': '账号信息格式不正确'}


def issue(store, code='123456', purpose='register', cooldown=0, limit=20):
    return store.issue_email_code(EMAIL, purpose, hash_email_code(EMAIL, purpose, code),
                                  ttl_seconds=600, cooldown_seconds=cooldown, daily_limit=limit)


def verify(store, code='123456', purpose='register'):
    return store.verify_and_consume_email_code(EMAIL, purpose, hash_email_code(EMAIL, purpose, code), max_attempts=5)


def test_resend_invalidates_only_same_purpose(settings):
    store = Store(settings.database_path)
    first = issue(store)
    issue(store, '111111', 'login')
    issue(store, '222222')
    with store.connection() as db:
        assert db.execute('SELECT consumed_at FROM email_codes WHERE id=?', (first,)).fetchone()[0]
    with pytest.raises(InvalidVerificationCode, match='不正确'):
        verify(store)
    assert verify(store, '111111', 'login') and verify(store, '222222')


def test_expiry_restart_cleanup_and_utc_quota(settings):
    store = Store(settings.database_path)
    code_id = issue(store)
    with store.connection() as db:
        db.execute('UPDATE email_codes SET expires_at=created_at')
    with pytest.raises(InvalidVerificationCode, match='无效或已过期'):
        verify(store)
    restarted = create_app(settings).state.store
    with restarted.connection() as db:
        assert db.execute('SELECT count(*) FROM email_codes').fetchone()[0] == 0
    with pytest.raises(CodeCooldownError):
        issue(restarted, cooldown=60)
    with pytest.raises(CodeDailyLimitError):
        issue(restarted, limit=1)
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    with restarted.connection() as db:
        db.execute('UPDATE expired_code_sends SET created_at=? WHERE id=?', (yesterday.isoformat(), code_id))
    assert issue(restarted, limit=1)
    with restarted.connection() as db:
        assert db.execute('SELECT count(*) FROM expired_code_sends').fetchone()[0] == 0


def test_upgrade_v4_preserves_accounts_tasks_and_sessions(settings):
    store = Store(settings.database_path)
    user = store.create_user(EMAIL, 'existing-hash', 'Alice')
    store.create_session(user['id'], 'session-hash', 1)
    trip = TravelRequest(destination='杭州', start_date='2026-12-10', end_date='2026-12-11')
    task = store.create(trip, 'travel-id', 10, user_id=user['id'])
    with store.connection() as db:
        db.executescript('DROP TABLE email_codes; DROP TABLE expired_code_sends; PRAGMA user_version=4;')
    upgraded = Store(settings.database_path)
    with upgraded.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
        assert 'email_codes_lookup' in {row['name'] for row in db.execute('PRAGMA index_list(email_codes)')}
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    assert upgraded.get_user_by_email(EMAIL) == user
    assert upgraded.get_session_user('session-hash')['id'] == user['id']
    assert upgraded.get(task.id, user['id']) == task
    assert issue(upgraded) and verify(upgraded)


def test_atomic_issue_and_single_consumer(settings):
    store = Store(settings.database_path)
    barrier = Barrier(8, timeout=10)

    def request_code(_):
        barrier.wait()
        try:
            return bool(issue(store, cooldown=60))
        except CodeCooldownError:
            return False

    def consume(_):
        barrier.wait()
        try:
            return verify(store)
        except InvalidVerificationCode:
            return False

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(request_code, range(8))) == 1
        assert sum(pool.map(consume, range(8))) == 1
