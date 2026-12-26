import asyncio
import json
import sqlite3
from collections import Counter
from copy import deepcopy

import httpx
import pytest
from fastapi.testclient import TestClient
from auth_helpers import register_owner

from app.config import Settings
from app.main import create_app
from app.models import TravelRequest, validate_plan
from app.providers import Providers
from app.service import TaskService
from app.storage import Store
from app.workflow import Workflow


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_path=str(tmp_path / 'recovery.sqlite3'),
                    openai_api_key='offline', openai_base_url='https://model.test/v1')


def request(mode='live'):
    return TravelRequest(destination='杭州', start_date='2026-12-10', end_date='2026-12-11',
                         budget_total=1000, mode=mode)


@pytest.fixture
def network(monkeypatch):
    counts = Counter()
    client_class = httpx.AsyncClient

    def respond(req):
        host = req.url.host
        counts[host] += 1
        if host == 'html.duckduckgo.com':
            return httpx.Response(200, text='<div class="result"><a class="result__a" '
                                  'href="https://example.com/guide">Guide</a></div>')
        if host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 120}]})
        if host == 'api.open-meteo.com':
            return httpx.Response(200, json={'daily': {'time': ['2026-12-10', '2026-12-11'],
                                                     'temperature_2m_max': [15, 16]}})
        assert host == 'model.test', f'Unexpected network request: {req.url}'
        body = json.loads(req.content)
        context = json.loads(body['messages'][1]['content'])
        tools = {t['function']['name'] for t in body.get('tools', [])}
        if 'search_travel_info' in tools:
            node = 'advisor'
        elif 'sources' in context:
            node = 'repair' if 'plan' in context else 'itinerary'
        else:
            node = 'budget'
        counts[node] += 1
        if node == 'advisor' and not any(m['role'] == 'tool' for m in body['messages']):
            args = [('search_travel_info', {'query': '杭州文化'}),
                    ('get_weather_forecast', {'destination': '杭州', 'start_date': '2026-12-10',
                                              'end_date': '2026-12-11'})]
            message = {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': str(i), 'type': 'function', 'function': {'name': name, 'arguments': json.dumps(arg)}}
                for i, (name, arg) in enumerate(args)]}
        else:
            result = {'summary': 'Offline note'}
            if node in ('itinerary', 'repair'):
                sids = [s['id'] for s in context.get('sources', []) if s.get('kind') == 'search'][:1]
                result = {'summary': 'Offline plan', 'total_cost': 200, 'days': [
                    {'date': day, 'title': 'Culture', 'estimated_cost': 100, 'activities': [
                        {'title': f'Museum {i + 1}', 'start': '09:00', 'end': '11:00', 'cost': 100,
                         'source_ids': sids}]}
                    for i, day in enumerate(('2026-12-10', '2026-12-11'))]}
            message = {'role': 'assistant', 'content': json.dumps(result)}
        return httpx.Response(200, json={'choices': [{'message': message}],
                                        'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client_class(**kw, transport=httpx.MockTransport(respond)))
    return counts


async def finished(store, tid):
    async with asyncio.timeout(5):
        while store.get(tid).status not in ('completed', 'partial', 'failed'):
            await asyncio.sleep(.01)
    return store.get(tid)


async def restart(store, settings):
    recovered = Store(settings.database_path)
    service = TaskService(recovered, settings)
    await service.start()
    return recovered, service


@pytest.mark.parametrize('slow_node', ['advisor', 'weather'])
async def test_restart_after_budget(settings, network, monkeypatch, slow_node):
    store = Store(settings.database_path)
    old = TaskService(store, settings)
    reached = asyncio.Event()
    original = Workflow.itinerary
    slow_action = getattr(Workflow, slow_node)

    async def delayed(self, state):
        await asyncio.sleep(.02)
        return await slow_action(self, state)

    monkeypatch.setattr(Workflow, slow_node, delayed)

    async def crash(self, state):
        reached.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Workflow, 'itinerary', crash)
    task = old.create(request(), 'budget-restart')
    await old.start()
    await asyncio.wait_for(reached.wait(), 5)
    checkpoint = store.get_checkpoint(task.id)
    assert set(checkpoint['completed_nodes']) == {'brief', 'advisor', 'weather', 'budget'}
    assert set(checkpoint['state']['outputs']) == {'brief', 'advisor', 'weather', 'budget'}
    before = deepcopy(store.get(task.id).nodes)
    counts = network.copy()
    await old.stop()
    assert store.get(task.id).status == 'running'
    monkeypatch.setattr(Workflow, 'itinerary', original)
    recovered, service = await restart(store, settings)
    try:
        result = await finished(recovered, task.id)
    finally:
        await service.stop()
    assert result.status in ('completed', 'partial'), result.error
    assert result.id == task.id and recovered.listing()['total'] == 1
    assert not validate_plan(result.result, result.request, result.sources)
    for node in ('brief', 'advisor', 'weather', 'budget'):
        assert result.nodes[node] == before[node]
    for action in ('advisor', 'budget', 'html.duckduckgo.com', 'api.open-meteo.com', 'geocoding-api.open-meteo.com'):
        assert network[action] == counts[action]
    assert network['itinerary'] == 1
    assert [s.model_dump(mode='json') for s in result.sources] == checkpoint['sources']
    assert len(result.sources) == 2
    assert result.stats['model_calls'] == network['model.test'] == 4
    assert result.stats['search_calls'] == 1 and result.stats['tool_calls'] == 2
    assert result.stats['input_tokens'] == 40 and result.stats['output_tokens'] == 20
    events = recovered.events(task.id)
    assert {'task_recovered', 'task_resumed', 'node_skipped'} <= {e['type'] for e in events}
    assert {e['node_id'] for e in events if e['type'] == 'node_skipped'} == {'brief', 'advisor', 'weather', 'budget'}


async def test_tools_survive_advisor_crash(settings, network, monkeypatch):
    store = Store(settings.database_path)
    service = TaskService(store, settings)
    reached = asyncio.Event()
    original = Providers._completion
    first = True

    async def crash(self, node, body):
        nonlocal first
        if first and node == 'advisor' and any(m['role'] == 'tool' for m in body['messages']):
            first = False
            reached.set()
            await asyncio.Event().wait()
        return await original(self, node, body)

    monkeypatch.setattr(Providers, '_completion', crash)
    task = service.create(request(), 'tools-restart')
    await service.start()
    await asyncio.wait_for(reached.wait(), 5)
    cp = store.get_checkpoint(task.id)
    assert 'advisor' not in cp['completed_nodes']
    assert cp['tool_cache']['search_cache'] and cp['tool_cache']['weather_cache']
    source_ids = {s['id'] for s in cp['sources']}
    await service.stop()
    recovered, new = await restart(store, settings)
    try:
        result = await finished(recovered, task.id)
    finally:
        await new.stop()
    assert result.status in ('completed', 'partial'), result.error
    assert result.id == task.id and not validate_plan(result.result, result.request, result.sources)
    assert {s.id for s in result.sources} == source_ids
    assert all(network[host] == 1 for host in ('html.duckduckgo.com', 'api.open-meteo.com', 'geocoding-api.open-meteo.com'))
    assert result.stats['model_calls'] == network['model.test'] == 5
    assert result.stats['input_tokens'] == 50 and result.stats['search_calls'] == 1
    assert result.stats['tool_calls'] == 4
    events = recovered.events(task.id)
    recovered_seq = next(e['seq'] for e in events if e['type'] == 'task_recovered')
    assert {'search', 'weather'} <= {e['data']['tool'] for e in events
                                   if e['type'] == 'tool_cached' and e['seq'] > recovered_seq}


def test_schema_upgrade_and_partial_upsert(settings):
    store = Store(settings.database_path)
    task = store.create(request(), 'schema', 10)
    with store.connection() as db:
        db.execute('DROP TABLE checkpoints')
        db.execute('PRAGMA user_version=1')
    store = Store(settings.database_path)
    with store.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
    assert store.get(task.id).id == task.id and store.get_checkpoint(task.id) is None
    store.save_checkpoint(task.id, state={'outputs': {'brief': {'summary': 'saved'}}}, completed_nodes=['brief'])
    store.save_checkpoint(task.id, stats={'calls': 3})
    cp = store.get_checkpoint(task.id)
    assert cp['completed_nodes'] == ['brief'] and cp['state']['outputs']['brief']['summary'] == 'saved'
    assert cp['stats'] == {'calls': 3} and cp['sources'] == [] and cp['tool_cache'] == {}


def test_emit_checkpoint_atomic_rollback(settings, monkeypatch):
    store = Store(settings.database_path)
    task = store.create(request(), 'atomic', 10)
    before = store.get(task.id).model_dump()
    original = store._save_checkpoint

    def fail(db, *args, **kw):
        original(db, *args, **kw)
        raise sqlite3.OperationalError('injected write failure')

    monkeypatch.setattr(store, '_save_checkpoint', fail)
    with pytest.raises(sqlite3.OperationalError):
        store.emit(task.id, 'node_completed', {}, 'brief', status='running',
                   node_patch={'status': 'completed'}, checkpoint={'completed_nodes': ['brief']})
    assert store.get(task.id).model_dump() == before
    assert [e['type'] for e in store.events(task.id)] == ['task_queued']
    assert store.get_checkpoint(task.id) is None


@pytest.mark.parametrize('cache', [None, {}, {'search_cache': {'query': []}}])
def test_recovery_requires_progress(settings, cache):
    store = Store(settings.database_path)
    task = store.create(request(), 'progress', 10)
    store.emit(task.id, 'node_started', {}, 'advisor', status='running', node_patch={'status': 'running'})
    if cache is not None:
        store.save_checkpoint(task.id, tool_cache=cache)
    store.recover()
    expected = 'queued' if cache else 'failed'
    assert store.get(task.id).status == expected
    assert store.get(task.id).nodes['advisor']['status'] == ('interrupted' if cache else 'failed')


def test_resume_api_same_task(settings):
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    store = app.state.store
    task = store.create(request('demo'), 'manual', 10, user_id=owner)
    store.emit(task.id, 'task_failed', {}, status='failed', error='injected')
    assert client.post(f'/api/v1/tasks/{task.id}/resume').status_code == 409
    store.save_checkpoint(task.id, state={'outputs': {'brief': {'summary': 'saved'}}}, completed_nodes=['brief'])
    with client:
        response = client.post(f'/api/v1/tasks/{task.id}/resume')
        assert response.status_code == 202
        assert response.json()['id'] == task.id and response.json()['status'] == 'queued'
        assert response.json()['error'] is None
        import time
        for _ in range(200):
            if store.get(task.id).status == 'completed':
                break
            time.sleep(.01)
        assert store.get(task.id).status == 'completed'
        assert client.post(f'/api/v1/tasks/{task.id}/resume').status_code == 409
        assert store.listing()['total'] == 1
        assert 'task_resumed_queued' in {e['type'] for e in store.events(task.id)}


def test_resume_unconfigured_live_and_store_guards(settings):
    settings.openai_api_key = ''
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    store = app.state.store
    task = store.create(request(), 'guards', 10, user_id=owner)
    with pytest.raises(ValueError, match='失败'):
        store.resume(task.id)
    store.emit(task.id, 'task_failed', {}, status='failed')
    with pytest.raises(ValueError, match='检查点'):
        store.resume(task.id)
    store.save_checkpoint(task.id, completed_nodes=['brief'])
    assert client.post(f'/api/v1/tasks/{task.id}/resume').status_code == 503
    assert store.get(task.id).status == 'failed'
    assert client.post('/api/v1/tasks/00000000-0000-0000-0000-000000000000/resume').status_code == 404


async def test_snapshot_json_roundtrip(settings, network):
    p = Providers(settings, False, lambda *args: None)
    try:
        await p.search('advisor', '杭州文化')
        await p.weather('杭州', request().start_date, request().end_date)
        p.calls, p.tool_calls, p.input_tokens, p.output_tokens, p.usage_known = 3, 2, 30, 15, False
        snapshot = json.loads(json.dumps(p.export_snapshot()))
    finally:
        await p.close()
    restored = Providers(settings, False, lambda *args: None)
    try:
        restored.restore_snapshot(snapshot)
        assert restored.export_snapshot() == snapshot
        before = network.copy()
        await restored.search('advisor', '杭州文化')
        await restored.weather('杭州', request().start_date, request().end_date)
        assert network == before
        assert restored.stats()['input_tokens'] is None
    finally:
        await restored.close()


@pytest.mark.parametrize('after_repair', [False, True])
async def test_restart_reuses_itinerary_and_repair(settings, network, monkeypatch, after_repair):
    store = Store(settings.database_path)
    service = TaskService(store, settings)
    reached = asyncio.Event()
    original_itinerary, original_validate = Workflow.itinerary, Workflow.validate

    async def invalid_plan(self, state):
        update = await original_itinerary(self, state)
        for day in update['result']['days']:
            day['activities'][0]['end'] = '09:00'
        return update

    async def crash(self, state):
        if bool(state.get('repaired')) == after_repair:
            reached.set()
            await asyncio.Event().wait()
        return await original_validate(self, state)

    if after_repair:
        monkeypatch.setattr(Workflow, 'itinerary', invalid_plan)
    monkeypatch.setattr(Workflow, 'validate', crash)
    task = service.create(request(), 'late-restart')
    await service.start()
    await asyncio.wait_for(reached.wait(), 5)
    checkpoint = store.get_checkpoint(task.id)
    assert 'itinerary' in checkpoint['completed_nodes']
    assert ('repair' in checkpoint['completed_nodes']) == after_repair
    before = network.copy()
    await service.stop()
    monkeypatch.setattr(Workflow, 'validate', original_validate)
    recovered, new = await restart(store, settings)
    try:
        result = await finished(recovered, task.id)
    finally:
        await new.stop()
    assert result.status in ('completed', 'partial'), result.error
    assert not validate_plan(result.result, result.request, result.sources)
    assert network == before
    assert result.stats['model_calls'] == (5 if after_repair else 4)
    assert result.result.total_cost == 200
