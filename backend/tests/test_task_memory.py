import asyncio
import json
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient
from auth_helpers import register_owner

from app.main import create_app
from app.memory import affected_nodes, parse_correction_message, merge_correction, extract_changes
from app.models import TaskMemory, TaskCorrectionRequest
from app.providers import Providers
from app.service import TaskService
from app.storage import Store, CorrectionConflict
from app.workflow import Workflow
from test_checkpoint_recovery import settings, network, request, finished


def run(store, settings, tid):
    asyncio.run(Workflow(tid, store.get(tid).request, store, settings).run())
    assert store.get(tid).status in ('completed', 'partial'), store.get(tid).error


def executions(store, tid):
    return [e['node_id'] for e in store.events(tid, limit=1000) if e['type'] == 'node_started']


def test_live_consecutive_corrections(settings, network, monkeypatch):
    contexts = []
    original = Providers._model_body

    def capture(self, instruction, context, schema):
        contexts.append(deepcopy(context))
        return original(self, instruction, context, schema)

    monkeypatch.setattr(Providers, '_model_body', capture)
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    store = app.state.store
    task = store.create(request(), 'memory', 10, user_id=owner)
    run(store, settings, task.id)
    prefix = f'/api/v1/tasks/{task.id}'
    before = store.get(task.id)
    cp = store.get_checkpoint(task.id)
    counts, events = network.copy(), executions(store, task.id)
    response = client.post(prefix + '/correct', json={'message': '改成三个人'})
    assert response.status_code == 202, response.text
    assert response.json()['id'] == task.id and response.json()['result'] is None
    queued = store.get_checkpoint(task.id)
    assert set(queued['completed_nodes']) == {'advisor', 'weather'}
    for field in ('tool_cache', 'sources', 'stats'):
        assert queued[field] == cp[field]
    assert queued['state']['checks'] == 0 and not queued['state']['repaired']
    assert 'result' not in queued['state'] and 'errors' not in queued['state']
    run(store, settings, task.id)
    after = store.get(task.id)
    assert after.request.group_size == 3
    assert after.nodes['advisor'] == before.nodes['advisor']
    assert after.nodes['weather'] == before.nodes['weather']
    for key in ('advisor', 'html.duckduckgo.com', 'geocoding-api.open-meteo.com', 'api.open-meteo.com'):
        assert network[key] == counts[key]
    assert network['budget'] > counts['budget'] and network['itinerary'] > counts['itinerary']
    assert set(executions(store, task.id)[len(events):]) == {'brief', 'budget', 'itinerary', 'validate'}
    memory = client.get(prefix + '/memory').json()
    assert memory['version'] == 1
    counts, events = network.copy(), executions(store, task.id)
    response = client.post(prefix + '/correct', json={'message': '第二天别安排户外'})
    assert response.status_code == 202, response.text
    assert set(store.get_checkpoint(task.id)['completed_nodes']) == {'advisor', 'weather', 'budget'}
    run(store, settings, task.id)
    final = store.get(task.id)
    assert final.request.group_size == 3 and final.id == task.id
    for key in counts:
        if key not in ('model.test', 'itinerary'):
            assert network[key] == counts[key]
    assert final.nodes['budget'] == after.nodes['budget']
    assert set(executions(store, task.id)[len(events):]) == {'brief', 'itinerary', 'validate'}
    memory = client.get(prefix + '/memory').json()
    assert memory['version'] == 2 and len(memory['history']) == 2
    assert list(memory['day_constraints']) == ['2026-12-11']
    assert memory['history'][0]['changes'] == {'group_size': 3}
    assert memory['history'][1]['preserved_nodes'] == ['advisor', 'weather', 'budget']
    context = [c for c in contexts if 'sources' in c][-1]
    assert context['constraints']['memory']['version'] == 2
    assert '户外' in context['constraints']['memory']['day_constraints']['2026-12-11'][0]
    assert context['constraints']['group_size'] == 3
    assert len([e for e in store.events(task.id) if e['type'] == 'memory_updated']) == 2
    assert Store(settings.database_path).get_memory(task.id).version == 2


async def test_demo_actual_constraint_and_service_wakeup(settings, network):
    store = Store(settings.database_path)
    service = TaskService(store, settings)
    await service.start()
    try:
        task = service.create(request('demo'), 'demo')
        await finished(store, task.id)
        await service.correct(task.id, TaskCorrectionRequest(message='改成三个人'))
        await finished(store, task.id)
        await service.correct(task.id, TaskCorrectionRequest(message='第二天别安排户外'))
        final = await finished(store, task.id)
        assert final.status == 'completed'
        assert final.request.group_size == 3
        assert '室内文化场馆' in final.result.days[1].activities[0].title
        assert '户外' in final.result.days[1].activities[0].description
        assert '城市慢行' in final.result.days[0].activities[0].title
        assert not network
    finally:
        await service.stop()


@pytest.mark.parametrize('patch,preserved', [
    ({'start_date': '2026-12-09'}, {'advisor'}),
    ({'end_date': '2026-12-12'}, {'advisor'}),
    ({'destination': '上海'}, set()),
    ({'interests': ['摄影']}, {'weather'}),
    ({'group_size': 3, 'day_constraints': {'2026-12-11': ['室内']}}, {'advisor', 'weather'}),
])
def test_dependency_invalidation(settings, network, patch, preserved):
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    store = app.state.store
    task = store.create(request('demo'), 'dependencies', 10, user_id=owner)
    run(store, settings, task.id)
    before = store.get_checkpoint(task.id)
    response = client.post(f'/api/v1/tasks/{task.id}/correct', json={'patch': patch})
    assert response.status_code == 202, response.text
    cp = store.get_checkpoint(task.id)
    assert set(cp['completed_nodes']) == preserved
    for node in preserved:
        assert cp['state']['outputs'][node] == before['state']['outputs'][node]
    run(store, settings, task.id)


@pytest.mark.parametrize('body', [{}, {'message': '   '}, {'message': '你好'},
    {'message': '第五天别安排户外'}, {'patch': {'group_size': 21}},
    {'patch': {'mode': 'live'}}, {'patch': {'day_constraints': {'2026-12-15': ['室内']}}},
    {'patch': {'avoid_preferences': '户外'}}, {'patch': {'start_date': 'bad'}}])
def test_invalid_corrections_atomic(settings, network, body):
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    store = app.state.store
    task = store.create(request('demo'), 'invalid', 10, user_id=owner)
    run(store, settings, task.id)
    before = store.get(task.id).model_dump()
    cp = store.get_checkpoint(task.id)
    response = client.post(f'/api/v1/tasks/{task.id}/correct', json=body)
    assert response.status_code == 422, response.text
    assert store.get(task.id).model_dump() == before
    assert store.get_checkpoint(task.id) == cp
    assert store.get_memory(task.id) == TaskMemory()


@pytest.mark.parametrize('status', ['queued', 'running'])
def test_running_conflict(settings, network, status):
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    task = app.state.store.create(request(), 'running', 10, user_id=owner)
    app.state.store.emit(task.id, 'test', {}, status=status)
    response = client.post(f'/api/v1/tasks/{task.id}/correct', json={'message': '改成三个人'})
    assert response.status_code == 409
    assert app.state.store.get_memory(task.id).version == 0
    assert not network


@pytest.mark.parametrize('status', ['partial', 'failed'])
def test_correction_terminal_without_checkpoint(settings, network, status):
    app = create_app(settings)
    client = TestClient(app)
    owner = register_owner(client)
    task = app.state.store.create(request('demo'), status, 10, user_id=owner)
    app.state.store.emit(task.id, 'test', {}, status=status, error='old error')
    response = client.post(f'/api/v1/tasks/{task.id}/correct', json={'patch': {'group_size': 4}})
    assert response.status_code == 202 and response.json()['error'] is None
    run(app.state.store, settings, task.id)
    assert app.state.store.get_memory(task.id).version == 1


@pytest.mark.parametrize('text,expected', [('改成三个人', 3), ('调整为4人', 4), ('改成二十个人', 20), ('改成十一人', 11)])
def test_chinese_numbers(text, expected):
    assert parse_correction_message(text, request()) == {'group_size': expected}


def test_preferences_and_merge():
    assert set(parse_correction_message('第一天轻松一点', request())) == {'day_constraints'}
    parsed = parse_correction_message('预算提高到5000，第一天轻松一点，不吃辣，交通改为自驾，住宿改为民宿', request())
    assert parsed['budget_total'] == 5000 and parsed['dietary_restrictions'] == '不吃辣'
    assert parsed['transportation_preference'] == '自驾' and parsed['accommodation_preference'] == '民宿'
    assert '2026-12-10' in parsed['day_constraints']
    old = TaskMemory(day_constraints={'2026-12-11': ['室内']}, avoid_preferences=['爬山'])
    _, new = merge_correction(request(), old, {'day_constraints': {'2026-12-11': ['轻松', '室内']}, 'avoid_preferences': ['户外']})
    assert new.day_constraints['2026-12-11'] == ['室内', '轻松']
    assert new.avoid_preferences == ['爬山', '户外']
    assert old.avoid_preferences == ['爬山']


def test_transaction_rollback_and_stale_version(settings, network, monkeypatch):
    store = Store(settings.database_path)
    task = store.create(request('demo'), 'rollback', 10)
    run(store, settings, task.id)
    before, cp = store.get(task.id), store.get_checkpoint(task.id)
    original = store._event
    def fail(*args, **kwargs):
        raise RuntimeError('rollback')
    monkeypatch.setattr(store, '_event', fail)
    with pytest.raises(RuntimeError):
        store.apply_correction(task.id, request(), TaskMemory(), affected_nodes({'group_size'}), {'group_size': 3}, '')
    assert store.get(task.id) == before and store.get_checkpoint(task.id) == cp
    assert store.get_memory(task.id).version == 0
    monkeypatch.setattr(store, '_event', original)
    store.apply_correction(task.id, request('demo'), TaskMemory(), affected_nodes({'group_size'}), {'group_size': 3}, '')
    run(store, settings, task.id)
    with pytest.raises(CorrectionConflict):
        store.apply_correction(task.id, request(), TaskMemory(), [], {}, '')


def test_missing_task(settings):
    client = TestClient(create_app(settings))
    register_owner(client)
    prefix = '/api/v1/tasks/00000000-0000-0000-0000-000000000000'
    assert client.get(prefix + '/memory').status_code == 404
    assert client.post(prefix + '/correct', json={'message': '改成三个人'}).status_code == 404


@pytest.mark.parametrize('field', ['day_constraints', 'avoid_preferences', 'special_requirements',
                                  'activity_level', 'dietary_restrictions'])
def test_itinerary_only_dependencies(field):
    assert affected_nodes({field}) == ['brief', 'itinerary', 'repair']


@pytest.mark.parametrize('field', ['group_size', 'budget_total', 'accommodation_preference',
                                  'transportation_preference'])
def test_budget_dependencies(field):
    assert affected_nodes({field}) == ['brief', 'budget', 'itinerary', 'repair']


async def test_model_supplement_once_strict_schema(settings, monkeypatch):
    calls = []
    async def completion(self, node, body):
        calls.append((node, body))
        return {'content': json.dumps({'destination': '上海', 'group_size': 5})}
    monkeypatch.setattr(Providers, '_completion', completion)
    correction = TaskCorrectionRequest(message='改成三个人，目的地换成上海', patch={'budget_total': 5000})
    changes = await extract_changes(correction, request(), settings)
    assert changes == {'destination': '上海', 'group_size': 3, 'budget_total': 5000}
    assert len(calls) == 1 and calls[0][0] == 'correction'
    assert 'additionalProperties' in calls[0][1]['messages'][0]['content']
    # Demo and unconfigured live requests use deterministic extraction only.
    await extract_changes(correction, request('demo'), settings)
    assert len(calls) == 1
    offline = settings.model_copy(update={'openai_api_key': ''})
    await extract_changes(correction, request(), offline)
    assert len(calls) == 1


async def test_model_supplement_rejects_unknown_fields(settings, monkeypatch):
    calls = []
    async def completion(self, node, body):
        calls.append(node)
        return {'content': '{"mode":"demo"}'}
    monkeypatch.setattr(Providers, '_completion', completion)
    with pytest.raises(ValueError):
        await extract_changes(TaskCorrectionRequest(message='换一个地方'), request(), settings)
    assert calls == ['correction']


def test_schema_upgrade_from_v2(settings):
    store = Store(settings.database_path)
    task = store.create(request('demo'), 'v2', 10)
    with store.connection() as db:
        db.execute('DROP TABLE task_memories')
        db.execute('PRAGMA user_version=2')
    upgraded = Store(settings.database_path)
    assert upgraded.get(task.id).request == task.request
    assert upgraded.get_memory(task.id) == TaskMemory()
    with upgraded.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
