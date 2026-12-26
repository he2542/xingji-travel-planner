from contextlib import contextmanager
from datetime import date
from decimal import Decimal
from itertools import product
from unittest.mock import Mock

import pytest

from app.config import Settings
from app.observability import ObservationHandle, Observability
from app.providers import Providers


class FakeClient:
    def __init__(self, fail=None):
        self.fail = fail
        self.events = []

    def record(self, action, **fields):
        self.events.append((action, fields))
        if action == self.fail:
            raise RuntimeError('SDK 故障 sdk-private-key')

    @contextmanager
    def propagate(self, **attrs):
        self.record('propagate', **attrs)
        try:
            yield
        finally:
            self.record('detach')

    def start_as_current_observation(self, **fields):
        self.record('start', **fields)
        return self.scope(fields['name'])

    @contextmanager
    def scope(self, name):
        self.record('enter', name=name)
        try:
            yield self
        except Exception:
            self.record('raw_exception')
            raise
        finally:
            self.record('exit', name=name)

    def update(self, **fields):
        self.record('update', **fields)

    def score_current_trace(self, **fields):
        self.record('score', **fields)

    def flush(self):
        self.record('flush')

    def shutdown(self):
        self.record('shutdown')


@pytest.fixture
def client(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr('langfuse.propagate_attributes', fake.propagate)
    return fake


@pytest.fixture
def settings():
    return Settings(langfuse_enabled=True, langfuse_public_key=' pk-test ', langfuse_secret_key=' sk-test ',
                    langfuse_base_url='https://langfuse.test', langfuse_environment='test', langfuse_timeout=3,
                    openai_api_key='model-private-key')


def run_business(obs):
    with obs.trace('trip') as root:
        assert isinstance(root, ObservationHandle)
        with obs.observation('plan') as handle:
            handle.update(output='完成')
        obs.score_current_trace('valid', 1)
        obs.flush()
        return 42


@pytest.mark.parametrize('enabled,public,secret', list(product([False, True], ['', ' ', 'pk'], ['', '\t', 'sk'])))
def test_ready_and_noop(enabled, public, secret):
    config = Settings(langfuse_enabled=enabled, langfuse_public_key=public, langfuse_secret_key=secret)
    ready = enabled and public == 'pk' and secret == 'sk'
    assert config.langfuse_ready is ready
    if not ready:
        factory, sanitize = Mock(), Mock()
        obs = Observability.from_settings(config, client_factory=factory, sanitize=sanitize)
        assert not obs.enabled
        assert run_business(obs) == 42
        obs.shutdown()
        factory.assert_not_called()
        sanitize.assert_not_called()


def test_defaults_and_repr(settings):
    config = Settings()
    assert not config.langfuse_enabled and not config.langfuse_ready
    assert config.langfuse_public_key == config.langfuse_secret_key == ''
    assert config.langfuse_base_url == 'https://cloud.langfuse.com'
    assert config.langfuse_environment == 'development'
    assert config.langfuse_timeout == 5
    assert 'pk-test' not in repr(settings) and 'sk-test' not in repr(settings)


def test_disabled_does_not_touch_sdk(monkeypatch):
    factory, propagate = Mock(), Mock()
    monkeypatch.setattr('langfuse.Langfuse', factory)
    monkeypatch.setattr('langfuse.propagate_attributes', propagate)
    obs = Observability.from_settings(Settings())
    assert run_business(obs) == 42
    with pytest.raises(ValueError, match='业务失败'):
        with obs.trace('trip'):
            raise ValueError('业务失败')
    factory.assert_not_called()
    propagate.assert_not_called()


def test_nested_observations(settings, client):
    factory = Mock(return_value=client)
    obs = Observability.from_settings(settings, client_factory=factory)
    assert obs.enabled
    factory.assert_called_once_with(public_key='pk-test', secret_key='sk-test', base_url='https://langfuse.test',
                                    environment='test', timeout=3, tracing_enabled=True)
    meta = {'city': '成都'}
    usage = {'input': 10, 'output': 4}
    with obs.trace('trip', user_id='u1', session_id='s1', tags=['demo'], metadata=meta, input='行程') as root:
        with obs.observation('plan', as_type='agent'):
            with obs.observation('llm', as_type='generation', model='test-model',
                                 model_parameters={'temperature': 0.2}) as generation:
                generation.update(output='查询', usage_details=usage)
                with obs.observation('search', as_type='tool', input='天气'):
                    pass
        root.update(output='完成', metadata=meta)
        obs.score_current_trace('valid', 0, data_type='NUMERIC', comment='复核', metadata=meta)
    obs.flush()
    obs.shutdown()

    assert client.events == [
        ('propagate', dict(trace_name='trip', user_id='u1', session_id='s1', tags=['demo'],
                           metadata=meta, environment='test')),
        ('start', dict(name='trip', as_type='span', input='行程', metadata=meta)),
        ('enter', dict(name='trip')),
        ('start', dict(name='plan', as_type='agent')),
        ('enter', dict(name='plan')),
        ('start', dict(name='llm', as_type='generation', model='test-model', model_parameters={'temperature': 0.2})),
        ('enter', dict(name='llm')),
        ('update', dict(output='查询', usage_details=usage)),
        ('start', dict(name='search', as_type='tool', input='天气')),
        ('enter', dict(name='search')),
        ('exit', dict(name='search')),
        ('exit', dict(name='llm')),
        ('exit', dict(name='plan')),
        ('update', dict(output='完成', metadata=meta)),
        ('score', dict(name='valid', value=0, data_type='NUMERIC', comment='复核', metadata=meta)),
        ('exit', dict(name='trip')),
        ('detach', {}), ('flush', {}), ('shutdown', {}),
    ]


def test_empty_attributes_omitted(client):
    with Observability(client).trace('trip', user_id='', session_id='  ', tags=[], metadata={},
                                     input={'start_date': date(2026, 12, 26), 'budget': Decimal('3500.50')}):
        pass
    assert client.events[0] == ('propagate', {'trace_name': 'trip'})
    assert client.events[1][1]['input'] == {'start_date': '2026-12-26', 'budget': 3500.5}


@pytest.mark.parametrize('broken', [False, True])
def test_default_redaction(client, broken, caplog):
    def fail(_):
        raise ValueError('sanitize-private')

    obs = Observability(client, sanitize=fail if broken else None)
    fields = {key: f'private-{i}' for i, key in enumerate((
        'langfuse_secret_key', 'langfuse_public_key', 'openai_api_key', 'password',
        'token', 'api_key', 'secret', 'Authorization',
    ))}
    with obs.trace('trip', metadata=fields, input=[fields]) as handle:
        handle.update(output=fields, metadata=fields, status_message='password=private-status')
        obs.score_current_trace('valid', 1, metadata=fields, comment='Authorization: Bearer private-comment')
    assert client.events[0][1]['metadata'] == dict.fromkeys(fields, '[REDACTED]')
    assert 'private-' not in repr(client.events)
    assert 'sanitize-private' not in caplog.text
    assert fields['password'] == 'private-3'


async def test_provider_and_observation_redaction(settings, client):
    settings.live_invite_code = 'invite-private'
    provider = Providers(settings, demo=True, emit=None)
    fields = dict(langfuse_public_key='hidden-public', langfuse_secret_key='hidden-secret',
                  openai_api_key='hidden-model', password='hidden-password')
    payload = {'nested': [fields], 'pk-test': 'sk-test model-private-key', 'city': '成都'}
    try:
        cleaned = provider.clean(payload)
        assert cleaned == {'nested': [dict.fromkeys(fields, '[REDACTED]')],
                           '[REDACTED]': '[REDACTED] [REDACTED]', 'city': '成都'}
        sanitize = Mock(wraps=provider.clean)
        obs = Observability.from_settings(settings, client_factory=Mock(return_value=client), sanitize=sanitize)
        with obs.trace('trip', input=payload, metadata=fields) as handle:
            handle.update(output=payload, status_message='邀请码 invite-private')
            obs.score_current_trace('valid', 1, comment='pk-test', metadata=fields)
        assert sanitize.called
        assert client.events[1][1]['input'] == cleaned
        for secret in (*fields.values(), 'pk-test', 'sk-test', 'model-private-key', 'invite-private'):
            assert secret not in repr(client.events)
    finally:
        await provider.close()


@pytest.mark.parametrize('fail', [None, 'update', 'exit'])
def test_business_exception_preserved(settings, client, fail):
    client.fail = fail
    obs = Observability.from_settings(settings, client_factory=Mock(return_value=client))
    error = ValueError('请求失败 sk-test')
    with pytest.raises(ValueError) as caught:
        with obs.trace('trip'):
            with obs.observation('plan'):
                raise error
    assert caught.value is error
    assert client.events.count(('update', dict(level='ERROR', status_message='请求失败 [REDACTED]'))) == 2
    assert 'sk-test' not in repr(client.events)
    assert ('raw_exception', {}) not in client.events


def test_init_failure(settings, caplog):
    factory = Mock(side_effect=RuntimeError('sdk-private-key'))
    obs = Observability.from_settings(settings, client_factory=factory)
    factory.assert_called_once()
    assert not obs.enabled
    assert run_business(obs) == 42
    assert '初始化' in caplog.text and 'sdk-private-key' not in caplog.text


@pytest.mark.parametrize('action', ['propagate', 'start', 'enter', 'update', 'exit', 'detach', 'score', 'flush', 'shutdown'])
def test_sdk_failure_isolated(client, action, caplog):
    client.fail = action
    obs = Observability(client)
    assert run_business(obs) == 42
    obs.shutdown()
    actions = [event for event, _ in client.events]
    assert action in actions
    assert actions.count('score') == 1
    assert any(r.name == 'app.observability' and r.levelname == 'WARNING' for r in caplog.records)
    assert 'sdk-private-key' not in caplog.text
