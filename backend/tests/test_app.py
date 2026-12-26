import asyncio
import json
from datetime import date
import httpx
import pytest
from fastapi.testclient import TestClient
from auth_helpers import register_owner
from app.config import Settings
from app.main import create_app
from app.models import TravelRequest, PlanResult, validate_plan
from app.storage import Store, QueueFull, IdempotencyConflict
from app.workflow import Workflow
from app.providers import Providers, ProviderError


def payload(**extra):
    return {'destination': '杭州', 'start_date': '2026-12-10', 'end_date': '2026-12-12',
            'group_size': 2, 'budget_total': 3000, 'interests': ['文化', '美食'], **extra}


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_path=str(tmp_path/'test.sqlite'), openai_api_key='')


def complete(client, task_id):
    import time
    for _ in range(200):
        task = client.get('/api/v1/tasks/' + task_id).json()
        if task['status'] in ('completed', 'partial', 'failed'):
            return task
        time.sleep(.01)
    pytest.fail('demo task did not finish')


def test_demo_end_to_end_and_replay_reads(settings):
    with TestClient(create_app(settings)) as c:
        register_owner(c)
        response = c.post('/api/v1/tasks', headers={'Idempotency-Key': 'a'}, json=payload())
        assert response.status_code == 202
        tid = response.json()['id']
        task = complete(c, tid)
        assert task['status'] == 'completed', task
        assert len(task['result']['days']) == 3
        assert task['stats']['model_calls'] == task['stats']['search_calls'] == 0
        assert task['result']['warnings']
        assert task['sources'] == []
        events = c.get(f'/api/v1/tasks/{tid}/events').json()['items']
        assert events[0]['type'] == 'task_queued'
        assert events[-1]['type'] == 'task_completed'
        ids = {e['node_id'] for e in events if e['type'] == 'node_completed'}
        assert ids == {'brief', 'advisor', 'weather', 'budget', 'itinerary', 'validate'}
        cursor = events[5]['seq']
        later = c.get(f'/api/v1/tasks/{tid}/events?after={cursor}').json()['items']
        assert later == events[6:]
        sse = c.get(f'/api/v1/tasks/{tid}/stream', headers={'Last-Event-ID': str(cursor)})
        assert 'event: end' in sse.text
        assert f'id: {cursor}\n' not in sse.text
        assert str(events[-1]['seq']) in sse.text
        assert c.get('/api/v1/tasks').json()['total'] == 1
        assert 'result' in c.get('/api/v1/tasks').json()['items'][0]
        summary=c.get('/api/v1/tasks?summary=true').json()
        assert summary['items'][0]['id']==tid
        assert summary['items'][0]['request']['destination']=='杭州'
        assert 'nodes' not in summary['items'][0] and 'result' not in summary['items'][0]
        assert c.get(f'/api/v1/tasks/{tid}').json()['stats'] == task['stats']
        assert c.get(f'/api/v1/tasks/{tid}/nodes/itinerary').json()['node']['status'] == 'partial'
        assert c.get(f'/api/v1/tasks/{tid}/export').json()['plan']['total_cost'] == task['result']['total_cost']
        assert '全体' in c.get(f'/api/v1/tasks/{tid}/export?format=markdown').text


@pytest.mark.parametrize('change', [{'group_size': 0}, {'group_size': 21}, {'end_date': '2026-12-09'},
                                      {'end_date': '2027-01-10'}, {'start_date': 'bad'}, {'budget_total': -1}, {'destination': '  '}])
def test_request_validation(settings, change):
    with TestClient(create_app(settings)) as c:
        register_owner(c)
        assert c.post('/api/v1/tasks', headers={'Idempotency-Key': 'invalid'}, json=payload(**change)).status_code == 422


def test_idempotency_queue_and_recovery(settings):
    s = Store(settings.database_path)
    req = TravelRequest(**payload())
    task = s.create(req, 'same', 1)
    assert s.create(req, 'same', 1).id == task.id
    with pytest.raises(IdempotencyConflict):
        s.create(TravelRequest(**payload(destination='上海')), 'same', 1)
    with pytest.raises(QueueFull):
        s.create(req, 'second', 1)
    s.emit(task.id, 'task_started', {'status': 'running'}, status='running')
    second = s.create(req, 'second', 1)
    s.emit(task.id, 'node_started', {}, 'brief', node_patch={'status': 'running'})
    s.recover()
    assert s.get(task.id).status == 'failed'
    assert s.get(task.id).nodes['brief']['status'] == 'failed'
    assert s.next_queued() == second.id
    assert s.events(task.id)[-1]['type'] == 'task_failed'


def test_origins_readiness_missing_and_parse(settings):
    with TestClient(create_app(settings)) as c:
        register_owner(c)
        assert c.post('/api/v1/tasks', headers={'Origin': 'https://evil.example', 'Idempotency-Key': 'x'}, json=payload()).status_code == 403
        assert c.post('/api/v1/tasks', headers={'Sec-Fetch-Site': 'cross-site', 'Idempotency-Key': 'x'}, json=payload()).status_code == 403
        assert c.post('/api/v1/tasks', headers={'Idempotency-Key': 'live'}, json=payload(mode='live')).status_code == 503
        assert c.get('/api/v1/readiness').json()['live_ready'] is False
        assert c.get('/api/health').json() == {'status': 'ok'}
        assert c.get('/api/v1/tasks/'+str(__import__('uuid').uuid4())).status_code == 404
        parse = c.post('/api/v1/requirements/parse', json={'message': '2026-12-10去杭州玩3天，2人，预算3000，美食'}).json()
        assert parse['extracted']['end_date'] == '2026-12-12'
        assert parse['extracted']['budget_total'] == 3000
        assert c.get('/api/v1/tasks').json()['total'] == 0


def test_rules_detect_dates_overlap_costs_sources(settings):
    req = TravelRequest(**payload())
    s = Store(settings.database_path)
    w = Workflow('not-saved', req, s, settings)
    plan = w.demo_plan()
    assert validate_plan(plan, req, []) == []
    plan.days[0].activities[1].start = '10:00'
    plan.days[0].activities[0].source_ids = ['made-up']
    plan.days[0].estimated_cost += 50
    plan.days.pop()
    issues = validate_plan(plan, req, [])
    assert any('日期' in e for e in issues)
    assert any('重叠' in e for e in issues)
    assert any('来源' in e for e in issues)
    assert any('加总' in e for e in issues)


@pytest.mark.asyncio
async def test_model_auth_redaction_and_retry(settings):
    settings.openai_api_key = 'secret-for-test'
    events=[]
    p=Providers(settings,False,lambda *x:events.append(x))
    await p.client.aclose()
    p.client=httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(401,json={'error': settings.openai_api_key})))
    with pytest.raises(ProviderError, match='认证失败'):
        from app.models import Note
        await p.model('advisor','test',{},Note)
    assert p.calls == 1
    assert 'secret-for-test' not in json.dumps(events)
    assert p.clean({'message':'secret-for-test'})['message'] == '[REDACTED]'
    await p.close()
    p=Providers(settings,False,lambda *x:None)
    await p.client.aclose()
    p.client=httpx.AsyncClient(transport=httpx.MockTransport(lambda req:httpx.Response(503)))
    with pytest.raises(ProviderError, match='临时不可用'):
        await p.model('advisor','test',{},Note)
    assert p.calls==2
    await p.close()


@pytest.mark.asyncio
async def test_search_weather_failure_and_timeout(settings,monkeypatch):
    p=Providers(settings,False,lambda *x:None)
    await p.client.aclose()
    def timeout(req):
        raise httpx.ReadTimeout('timeout')
    p.client=httpx.AsyncClient(transport=httpx.MockTransport(timeout))
    assert await p.search('advisor','杭州') == []
    weather=await p.weather('杭州',date(2026,12,1),date(2026,12,2))
    assert weather['warnings'] and weather['days']==[]
    await p.close()
    settings.task_timeout=.02
    s=Store(settings.database_path)
    req=TravelRequest(**payload())
    t=s.create(req,'timeout',10)
    async def slow(self,state):
        await asyncio.sleep(5)
    monkeypatch.setattr(Workflow,'advisor',slow)
    await Workflow(t.id,req,s,settings).run()
    assert s.get(t.id).status=='failed'
    assert '总时限' in s.get(t.id).error


@pytest.mark.asyncio
async def test_one_repair_and_dependency_order(settings,monkeypatch):
    s=Store(settings.database_path);req=TravelRequest(**payload());t=s.create(req,'repair',10)
    original=Workflow.itinerary
    async def bad(self,state):
        update=await original(self,state)
        update['result']['days'][0]['activities'][1]['start']='10:00'
        return update
    async def repair(self,state):
        good=self.demo_plan().model_dump(mode='json')
        return {'result':good,'repaired':True,'outputs':{'repair':good}}
    monkeypatch.setattr(Workflow,'itinerary',bad)
    monkeypatch.setattr(Workflow,'repair',repair)
    await Workflow(t.id,req,s,settings).run()
    assert s.get(t.id).status=='completed'
    events=s.events(t.id)
    assert len([e for e in events if e['type']=='node_started' and e['node_id']=='repair'])==1
    starts={e['node_id']:e['seq'] for e in events if e['type']=='node_started'}
    dones={e['node_id']:e['seq'] for e in events if e['type']=='node_completed'}
    assert starts['budget']>max(dones['weather'],dones['advisor'])
    assert s.get(t.id).nodes['validate']['attempt']==2
