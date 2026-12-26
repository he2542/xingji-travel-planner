import asyncio
import json
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from decimal import Decimal
from itertools import product
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.models import TravelRequest
from app.observability import ObservationHandle, Observability
from app.providers import Providers
from app.service import TaskService
from app.storage import Store
from app.workflow import Workflow


class FakeClient:
    def __init__(self, fail=None):
        self.fail = fail
        self.events = []
        self.spans = []
        self.current = ContextVar('current', default=None)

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
        return self.scope(fields)

    @contextmanager
    def scope(self, fields):
        name = fields['name']
        self.record('enter', name=name)
        # 并行节点分别继承父级上下文，不能按全局事件顺序推断嵌套。
        span = dict(fields, parent=self.current.get(), updates=[])
        self.spans.append(span)
        token = self.current.set(span)
        try:
            yield self
        except Exception:
            self.record('raw_exception')
            raise
        finally:
            self.current.reset(token)
            self.record('exit', name=name)

    def update(self, **fields):
        self.current.get()['updates'].append(fields)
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


WEATHER = {'destination': '杭州', 'start_date': '2026-12-10', 'end_date': '2026-12-11'}
TRACE = 'xingji.travel_workflow'


@pytest.fixture
def offline(tmp_path, settings, monkeypatch):
    settings.database_path = str(tmp_path / 'observations.sqlite3')
    settings.openai_base_url = 'https://model.test/v1'
    responses = []

    def respond(request):
        if request.url.host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 120}]})
        if request.url.host == 'api.open-meteo.com':
            return httpx.Response(200, json={'daily': {'time': ['2026-12-10', '2026-12-11']}})
        assert request.url.host == 'model.test'
        reply = responses.pop(0)
        if isinstance(reply, int):
            return httpx.Response(reply)
        return httpx.Response(200, json={'choices': [{'message': reply}],
                                         'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client_class(transport=httpx.MockTransport(respond), **kw))
    return responses


@pytest.fixture
async def live(offline, settings, client):
    store = Store(settings.database_path)
    task = store.create(TravelRequest(**WEATHER, mode='live'), 'live', 10)
    workflow = Workflow(task.id, task.request, store, settings, observability=Observability(client))
    yield workflow
    await workflow.providers.close()


def assert_trace_scores(client, *, valid, repaired, warnings=None, contexts=()):
    enter = client.events.index(('enter', {'name': TRACE}))
    exit_index = client.events.index(('exit', {'name': TRACE}))
    scores = {}
    for index, (action, fields) in enumerate(client.events):
        if action == 'score':
            assert enter < index < exit_index
            assert fields['name'] not in scores
            scores[fields['name']] = fields
    expected = {
        'plan_valid': dict(name='plan_valid', value=valid, data_type='BOOLEAN'),
        'repair_triggered': dict(name='repair_triggered', value=repaired, data_type='BOOLEAN'),
        'deterministic_fixed': dict(name='deterministic_fixed', value=0, data_type='BOOLEAN',
                                    metadata={'fix_count': 0}),
    }
    if repaired:
        expected['patch_repair_used'] = dict(name='patch_repair_used', value=0, data_type='BOOLEAN')
    if warnings is not None:
        expected['warnings_count'] = dict(name='warnings_count', value=warnings, data_type='NUMERIC')
    if contexts:
        raw = sum(c['raw_chars'] for c in contexts)
        selected = sum(c['selected_chars'] for c in contexts)
        expected['context_saved_ratio'] = dict(
            name='context_saved_ratio', value=round((raw - selected) / raw, 4), data_type='NUMERIC',
            metadata={'raw_chars': raw, 'selected_chars': selected})
    assert scores == expected


async def test_demo_trace_with_task_owner(offline, settings, client):
    store = Store(settings.database_path)
    user_id = store.create_user('user@example.com', 'hash', '用户')['id']
    service = TaskService(store, settings, Observability(client))
    task = service.create(TravelRequest(**WEATHER), 'demo', user_id=user_id)
    await service.start()
    try:
        async with asyncio.timeout(5):
            while ('flush', {}) not in client.events:
                await asyncio.sleep(.01)
        saved = store.get(task.id)
        assert saved.status == 'completed'
        assert_trace_scores(client, valid=1, repaired=0, warnings=len(saved.result.warnings))
        assert client.events[0] == ('propagate', dict(trace_name=TRACE, user_id=user_id, session_id=task.id,
            tags=['mode:demo', 'memory:v0', 'verifier:v2'],
            metadata=dict(destination='杭州', group_size=2, budget_total=3000, resumed=False)))
        root, *nodes = client.spans
        assert root['name'] == TRACE and root['input'] == task.request.model_dump(mode='json')
        assert root['updates'] == [dict(output=dict(status='completed', total_cost=saved.result.total_cost,
            days=2, warnings_count=len(saved.result.warnings)), metadata={'stats': saved.stats})]
        assert len(nodes) == 6 and all(n['parent'] is root for n in nodes)
        assert {n['name']: n['as_type'] for n in nodes} == {
            'node:brief': 'span', 'node:advisor': 'agent', 'node:weather': 'span',
            'node:budget': 'agent', 'node:itinerary': 'agent', 'node:validate': 'evaluator'}
        assert client.events[-3:] == [('exit', {'name': TRACE}), ('detach', {}), ('flush', {})]
    finally:
        await service.stop()


async def test_live_scores_after_repair(live, offline, client):
    note = {'content': json.dumps({'summary': '完成'})}
    plan = live.demo_plan()
    draft = plan.model_copy(deep=True)
    for day in draft.days:
        day.activities[1].start = '10:00'
    offline.extend([note, note, {'content': draft.model_dump_json()}, {'content': plan.model_dump_json()}])
    await live.run()
    saved = live.store.get(live.task_id)
    assert saved.status == 'partial' and saved.result.total_cost == plan.total_cost
    assert live.attempts['repair'] == 1
    contexts = [e['data'] for e in live.store.events(live.task_id) if e['type'] == 'context_selected']
    assert len(contexts) == 4
    assert_trace_scores(client, valid=1, repaired=1, warnings=len(saved.result.warnings), contexts=contexts)


async def test_live_generation_and_tool_parent(live, offline, client):
    call = {'id': 'w', 'type': 'function', 'function': {
        'name': 'get_weather_forecast', 'arguments': json.dumps(WEATHER)}}
    note = {'role': 'assistant', 'content': json.dumps({'summary': '完成'})}
    offline.extend([429, {'role': 'assistant', 'tool_calls': [call]}, note, note,
                    {'role': 'assistant', 'content': live.demo_plan().model_dump_json()}])
    await live.run()
    assert live.store.get(live.task_id).status == 'partial'
    advisor, = [s for s in client.spans if s['name'] == 'node:advisor']
    retry, first, tool, last = [s for s in client.spans if s['parent'] is advisor]
    assert retry['updates'][0]['level'] == 'ERROR'
    assert [s['metadata']['attempt'] for s in (retry, first, last)] == [1, 2, 1]
    for generation in (first, last):
        assert generation['name'] == 'llm:advisor' and generation['as_type'] == 'generation'
        assert generation['updates'][0]['usage_details'] == {'input': 10, 'output': 5}
    assert tool['name'] == 'tool:get_weather_forecast' and tool['as_type'] == 'tool'
    assert tool['metadata'] == {'node': 'advisor', 'call_index': 0}
    assert tool['updates'][0]['output']['ok'] and last['input'][-1]['role'] == 'tool'


async def test_weather_events_belong_to_advisor(live):
    for _ in range(2):
        await live.tools.execute('get_weather_forecast', WEATHER, node='advisor')
    events = [e for e in live.store.events(live.task_id) if e['type'].startswith('tool_')]
    assert [e['type'] for e in events if e['data']['tool'] == 'weather'] == [
        'tool_started', 'tool_completed', 'tool_cached']
    assert {e['node_id'] for e in events} == {'advisor'}


async def test_weather_error_and_tool_rejections(live, client, monkeypatch):
    execute = live.tools.execute
    monkeypatch.setattr(live.providers.client, 'get', AsyncMock(side_effect=httpx.ConnectError('离线')))
    await execute('get_weather_forecast', WEATHER, node='advisor')
    error, = [e for e in live.store.events(live.task_id) if e['type'] == 'tool_error']
    assert error['node_id'] == 'advisor'
    monkeypatch.setattr(live.providers, 'weather', AsyncMock(side_effect=TimeoutError))
    for name, args, limit, code, level in [
        ('unknown', {}, 6, 'unknown_tool', 'WARNING'),
        ('get_weather_forecast', {}, 6, 'invalid_arguments', 'WARNING'),
        ('get_weather_forecast', WEATHER, 0, 'quota_exceeded', 'WARNING'),
        ('get_weather_forecast', WEATHER, 6, 'timeout', 'ERROR'),
    ]:
        result = await execute(name, args, node='advisor', max_tool_calls=limit)
        assert result['error_code'] == code
        assert client.spans[-1]['updates'] == [dict(output=result, level=level, status_message=result['message'])]


async def test_interruption_with_checkpoint_skips_scores(live, client, monkeypatch):
    graph = Mock(ainvoke=AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(live, 'graph', lambda: graph)
    monkeypatch.setattr(live.store, 'get_checkpoint', Mock(side_effect=[None, {'completed_nodes': ['brief']}]))
    with pytest.raises(asyncio.CancelledError):
        await live.run()
    assert client.spans[0]['updates'][-1]['level'] == 'ERROR'
    assert not any(action == 'score' for action, _ in client.events)


async def test_failed_trace_and_checkpoint_reuse(live, offline, client):
    offline.append(401)
    await live.run()
    failed = live.store.get(live.task_id)
    assert failed.status == 'failed' and '认证失败' in failed.error
    contexts = [e['data'] for e in live.store.events(live.task_id) if e['type'] == 'context_selected']
    assert_trace_scores(client, valid=0, repaired=0, contexts=contexts)
    generation, = [s for s in client.spans if s['name'] == 'llm:advisor']
    assert generation['updates'] == [dict(level='ERROR', status_message=failed.error)]
    assert client.spans[0]['updates'] == [dict(level='ERROR', status_message=failed.error,
                                               output={'status': 'failed', 'error': failed.error})]
    assert client.events[-1] == ('flush', {})
    task = live.store.resume(live.task_id)
    client.spans.clear()
    note = {'content': json.dumps({'summary': '完成'})}
    offline.extend([note, note, {'content': live.demo_plan().model_dump_json()}])
    await Workflow(task.id, task.request, live.store, live.settings, observability=live.observability).run()
    assert live.store.get(task.id).status == 'partial'
    root, brief = client.spans[:2]
    assert root['metadata']['resumed'] and brief['name'] == 'node:brief'
    assert brief['metadata'] == {'skipped': True, 'checkpoint_reused': True}
    assert brief['updates'] == [{'output': {'skipped': True}}]


@pytest.mark.parametrize('owned', [True, False])
async def test_service_observability_lifecycle(offline, settings, client, monkeypatch, owned):
    obs = Observability(client)
    factory = Mock(return_value=obs)
    monkeypatch.setattr(Observability, 'from_settings', factory)
    if owned:
        app = create_app(settings)
        service = app.state.service
        assert app.state.observability is service.observability is obs
        factory.assert_called_once_with(settings)
    else:
        service = TaskService(Store(settings.database_path), settings, observability=obs)
        factory.assert_not_called()
    await service.start()
    await service.stop()
    assert service.runner.done()
    assert client.events == [('shutdown' if owned else 'flush', {})]
