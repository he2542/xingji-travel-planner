import asyncio
import json
from datetime import date

import httpx
import pytest

from app.config import Settings
from app.models import Note, TravelRequest
from app.providers import Providers, ProviderError
from app.storage import Store
from app.tools import ToolRegistry, TOOLS
from app.workflow import Workflow


SEARCH = {'query': '杭州文化', 'max_results': 2}
WEATHER = {'destination': '杭州', 'start_date': '2026-12-10', 'end_date': '2026-12-11'}
BUDGET = {'budget_total': 1000, 'group_size': 2, 'days': 2, 'daily_costs': [100.1, 200.2]}


def call(name, args, ident='call-1'):
    return {'id': ident, 'type': 'function', 'function': {
        'name': name, 'arguments': args if isinstance(args, str) else json.dumps(args)}}


def selected(*calls):
    return {'role': 'assistant', 'content': None, 'tool_calls': list(calls)}


def final(value=None):
    return {'role': 'assistant', 'content': json.dumps(value if value is not None else {'summary': '完成'})}


@pytest.fixture
async def harness():
    events, requests, responses = [], [], []
    p = Providers(Settings(_env_file=None, openai_api_key='offline', openai_base_url='https://model.test/v1'),
                  False, lambda *event: events.append(event))
    await p.client.aclose()

    def respond(req):
        requests.append(req)
        if req.url.host == 'model.test':
            return httpx.Response(200, json={'choices': [{'message': responses.pop(0)}],
                                            'usage': {'prompt_tokens': 10, 'completion_tokens': 5}})
        if req.url.host == 'html.duckduckgo.com':
            return httpx.Response(200, text='<div class="result"><a class="result__a" '
                                  'href="https://example.com/guide">Guide</a></div>')
        if req.url.host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 120}]})
        assert req.url.host == 'api.open-meteo.com'
        return httpx.Response(200, json={'daily': {'time': ['2026-12-10', '2026-12-11'],
                                                 'temperature_2m_max': [15, 16]}})

    p.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    yield p, ToolRegistry(p), events, requests, responses
    await p.close()


def model_bodies(requests):
    return [json.loads(r.content) for r in requests if r.url.host == 'model.test']


async def test_three_tools_and_contract(harness):
    p, registry, events, requests, responses = harness
    responses.extend([selected(call('search_travel_info', SEARCH, 's'), call('get_weather_forecast', WEATHER, 'w'),
                               call('check_budget_allocation', BUDGET, 'b')), final()])
    result = await p.model_with_tools('advisor', 'test', {}, Note, registry, list(TOOLS))
    assert result.summary == '完成'
    assert p.stats() == {'model_calls': 2, 'search_calls': 1, 'tool_calls': 3,
                         'input_tokens': 20, 'output_tokens': 10}
    bodies = model_bodies(requests)
    assert bodies[0]['tool_choice'] == 'auto'
    assert len(bodies[0]['tools']) == 3
    messages = [m for m in bodies[1]['messages'] if m['role'] == 'tool']
    assert [m['tool_call_id'] for m in messages] == ['s', 'w', 'b']
    assert all(json.loads(m['content'])['ok'] for m in messages)
    assert json.loads(messages[-1]['content'])['data'] == {
        'total_cost': 300.3, 'per_person': 150.15, 'daily_average': 150.15,
        'budget_difference': 699.7, 'over_budget': False}
    assert len([e for e in events if e[0] == 'tool_selected']) == 3
    assert {e[1]['tool'] for e in events if e[0] == 'tool_completed'} >= set(TOOLS)


@pytest.mark.parametrize('name,args,code', [
    ('unknown', {}, 'unknown_tool'),
    ('search_travel_info', '{bad', 'invalid_arguments'),
    ('get_weather_forecast', {**WEATHER, 'end_date': '2026-12-09'}, 'invalid_arguments'),
    ('get_weather_forecast', {**WEATHER, 'end_date': '2027-02-01'}, 'invalid_arguments'),
    ('check_budget_allocation', {**BUDGET, 'budget_total': -1}, 'invalid_arguments'),
    ('check_budget_allocation', {**BUDGET, 'daily_costs': [-1, 3]}, 'invalid_arguments'),
    ('check_budget_allocation', {**BUDGET, 'daily_costs': [1]}, 'invalid_arguments'),
    ('check_budget_allocation', {**BUDGET, 'budget_total': float('inf')}, 'invalid_arguments'),
    ('search_travel_info', {**SEARCH, 'max_results': 6}, 'invalid_arguments'),
    ('search_travel_info', {'query': ' '}, 'invalid_arguments'),
    ('search_travel_info', {'query': 'a' * 121}, 'invalid_arguments'),
])
async def test_rejected_then_corrected(harness, name, args, code):
    p, registry, events, requests, responses = harness
    responses.extend([selected(call(name, args)), selected(call('check_budget_allocation', BUDGET)), final()])
    assert (await p.model_with_tools('budget', 'test', {}, Note, registry, list(TOOLS))).summary
    feedback = json.loads(model_bodies(requests)[1]['messages'][-1]['content'])
    assert feedback['ok'] is False and feedback['error_code'] == code
    assert any(e[0] == 'tool_rejected' for e in events)
    assert p.tool_calls == 2


async def test_disallowed_tool(harness):
    p, registry, events, requests, responses = harness
    result = await registry.execute('search_travel_info', SEARCH, node='budget',
                                    allowed_tools=['check_budget_allocation'])
    assert result['error_code'] == 'unknown_tool'
    assert requests == []


async def test_timeout_feedback_and_recovery(harness, monkeypatch):
    p, registry, events, requests, responses = harness
    registry.tool_timeout = .001

    async def slow(*args):
        await asyncio.sleep(1)

    monkeypatch.setattr(p, 'search', slow)
    responses.extend([selected(call('search_travel_info', SEARCH)), final()])
    assert (await p.model_with_tools('advisor', 'test', {}, Note, registry, list(TOOLS))).summary
    assert json.loads(model_bodies(requests)[1]['messages'][-1]['content'])['error_code'] == 'timeout'
    assert any(e[0] == 'tool_error' and e[1]['error_code'] == 'timeout' for e in events)


@pytest.mark.parametrize('rounds,limit,batch,expected_calls', [(4, 1, 3, 3), (1, 6, 1, 1), (2, 6, 1, 2), (4, 0, 1, 0)])
async def test_bounded_loop(harness, rounds, limit, batch, expected_calls):
    p, registry, events, requests, responses = harness
    count = min(rounds, (limit + batch - 1) // batch)
    responses.extend([selected(*(call('check_budget_allocation', BUDGET, f'b{i}') for i in range(batch)))] * count)
    responses.append(final())
    await p.model_with_tools('budget', 'test', {}, Note, registry, list(TOOLS), rounds, limit)
    bodies = model_bodies(requests)
    assert len(bodies) == count + 1
    assert 'tools' not in bodies[-1] and 'tool_choice' not in bodies[-1]
    assert p.tool_calls == expected_calls
    assert any(e[0] == 'tool_quota_exceeded' for e in events)
    if batch > limit:
        feedback = [json.loads(m['content']) for m in bodies[-1]['messages'] if m['role'] == 'tool']
        assert sum(r['ok'] for r in feedback) == limit
        assert all(r.get('error_code') == 'quota_exceeded' for r in feedback[limit:])


async def test_executor_enforces_node_quota(harness):
    p, registry, events, requests, responses = harness
    first = await registry.execute('check_budget_allocation', BUDGET, node='budget', max_tool_calls=1)
    second = await registry.execute('check_budget_allocation', BUDGET, node='budget', max_tool_calls=1)
    assert first['ok'] and second['error_code'] == 'quota_exceeded'
    assert p.tool_calls == 2


async def test_search_quota_and_cached_search(harness):
    p, registry, events, requests, responses = harness
    p.searches = 12
    result = await registry.execute('search_travel_info', SEARCH, node='advisor')
    assert result['error_code'] == 'quota_exceeded'
    p.cache[SEARCH['query']] = [{'title': 'cached'}]
    assert (await registry.execute('search_travel_info', SEARCH, node='advisor'))['ok']
    assert p.searches == 12 and not requests


@pytest.mark.parametrize('with_tools', [False, True])
@pytest.mark.parametrize('success', [False, True])
async def test_one_json_correction(harness, with_tools, success):
    p, registry, events, requests, responses = harness
    responses.extend([final({}), final() if success else final({})])
    if with_tools:
        action = p.model_with_tools('advisor', 'test', {}, Note, registry, list(TOOLS))
    else:
        action = p.model('advisor', 'test', {}, Note)
    if success:
        assert (await action).summary == '完成'
    else:
        with pytest.raises(ProviderError, match='结构'):
            await action
    assert p.calls == 2
    bodies = model_bodies(requests)
    assert 'summary' in bodies[-1]['messages'][-1]['content']
    assert 'tools' not in bodies[-1]


async def test_weather_cache_concurrent_and_isolated(harness):
    p, registry, events, requests, responses = harness
    start, end = date(2026, 12, 10), date(2026, 12, 11)
    first, second = await asyncio.gather(p.weather('杭州', start, end), p.weather('杭州', start, end))
    first['days'].clear()
    assert len(second['days']) == 2
    assert len((await p.weather('杭州', start, end))['days']) == 2
    assert len([r for r in requests if r.url.host == 'api.open-meteo.com']) == 1
    assert len([r for r in requests if r.url.host == 'geocoding-api.open-meteo.com']) == 1
    assert len(p.sources) == 1
    assert any(e[0] == 'tool_cached' for e in events)
    await p.weather('成都', start, end)
    await p.weather('杭州', start, start)
    assert len([r for r in requests if r.url.host == 'api.open-meteo.com']) == 3


async def test_budget_decimal_and_overage(harness):
    p, registry, events, requests, responses = harness
    result = await registry.execute('check_budget_allocation', {**BUDGET, 'budget_total': .3,
                                    'daily_costs': [.1, .2]}, node='budget')
    assert result['data']['budget_difference'] == 0
    assert not result['data']['over_budget']
    result = await registry.execute('check_budget_allocation', {**BUDGET, 'budget_total': 200}, node='budget')
    assert result['data']['over_budget'] and result['data']['budget_difference'] == -100.3
    assert not requests


async def test_live_workflow_timeout_finishes(harness, tmp_path, monkeypatch):
    p, _, events, requests, responses = harness
    p.settings.database_path = str(tmp_path / 'workflow.sqlite')
    req = TravelRequest(**WEATHER, mode='live', budget_total=1000)
    store = Store(p.settings.database_path)
    task = store.create(req, 'tools', 10)
    workflow = Workflow(task.id, req, store, p.settings)
    await workflow.providers.close()
    workflow.providers = p
    p.emit = workflow.emit
    workflow.tools = ToolRegistry(p, tool_timeout=.001)
    async def slow(*args):
        await asyncio.sleep(1)
    monkeypatch.setattr(p, 'search', slow)
    responses.extend([selected(call('search_travel_info', SEARCH)), final(),
                      selected(call('check_budget_allocation', BUDGET)), final(),
                      final(workflow.demo_plan().model_dump(mode='json'))])
    await workflow.run()
    saved = store.get(task.id)
    assert saved.status == 'partial', saved.error
    assert saved.stats['tool_calls'] == 2
    assert any(e['type'] == 'tool_error' and e['data'].get('error_code') == 'timeout'
               for e in store.events(task.id))
