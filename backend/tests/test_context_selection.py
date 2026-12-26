import json
from copy import deepcopy

import httpx
import pytest

from app.context import (core_constraints, build_advisor_context, build_budget_context,
                         build_itinerary_context, build_patch_repair_context, build_repair_context)
from app.memory import merge_correction, affected_nodes
from app.models import TravelRequest, TaskMemory, Source, validate_plan
from app.storage import Store
from app.workflow import Workflow
from test_checkpoint_recovery import settings


@pytest.fixture
def inputs():
    request = TravelRequest(destination='成都', start_date='2026-12-10', end_date='2026-12-11',
                            interests=['文化', '美食'], dietary_restrictions='不吃辣' * 90,
                            special_requirements='需要无障碍设施' * 100, mode='live')
    memory = TaskMemory()
    for changes in ({'group_size': 3},
                    {'day_constraints': {'2026-12-11': ['第二天别安排户外' * 100]}},
                    {'avoid_preferences': ['爬山' * 100, '夜游']}):
        request, memory = merge_correction(request, memory, changes)
        memory.version += 1
    note = {'summary': '长篇上游文本' * 800,
            'suggestions': [str(i) + '建议' * 200 for i in range(20)],
            'warnings': ['重复告警' * 50] * 20, 'source_ids': ['s7']}
    weather = {'summary': '天气描述' * 1000,
               'days': [{'time': day, 'temperature_2m_min': 10, 'temperature_2m_max': 20,
                         'precipitation_probability_max': 80, 'description': '描述' * 900}
                        for day in ('2026-12-10', '2026-12-11')],
               'warnings': note['warnings']}
    outputs = {'brief': {'preferences': request.model_dump(mode='json')},
               'advisor': deepcopy(note), 'budget': deepcopy(note), 'weather': weather}
    sources = [Source(id=f's{i}', title=f'来源{i}', kind='search',
                      url=f'https://example.test/{i}', fetched_at='2026-12-01',
                      snippet='长' * 900) for i in range(8)]
    plan = {'summary': '行程', 'total_cost': 200, 'days': [
        {'date': day, 'title': '室内文化', 'estimated_cost': 100, 'activities': [
            {'title': f'博物馆{i + 1}号馆', 'start': '09:00', 'end': '11:00', 'cost': 100,
             'source_ids': ['s7']}]}
        for i, day in enumerate(('2026-12-10', '2026-12-11'))]}
    return request, memory, outputs, sources, plan


def contexts(inputs):
    request, memory, outputs, sources, plan = inputs
    return dict(advisor=build_advisor_context(request, memory),
                budget=build_budget_context(request, memory, outputs),
                itinerary=build_itinerary_context(request, memory, outputs, sources),
                repair=build_repair_context(request, memory, plan, ['费用加总错误'], sources))


def test_patch_metrics_use_full_repair_baseline(inputs):
    request, memory, _, sources, plan = inputs
    issues = [{'code': 'TIME_OVERLAP', 'message': '活动时间重叠', 'day_index': 1}]
    _, full = build_repair_context(request, memory, plan, ['活动时间重叠'], sources)
    selected, metrics = build_patch_repair_context(request, memory, plan, issues, ['2026-12-11'], sources)
    assert metrics['raw_chars'] == full['raw_chars']
    assert metrics['selected_chars'] == len(json.dumps(selected, ensure_ascii=False, default=str))
    assert selected['violations'] == issues
    selected['target_days'][0]['activities'].clear()
    assert plan['days'][1]['activities']


@pytest.mark.parametrize('node', ['advisor', 'budget', 'itinerary', 'repair'])
def test_constraints_fidelity_and_pure_selection(inputs, node):
    before = deepcopy(inputs)
    selected, metrics = contexts(inputs)[node]
    request, memory, _, _, _ = inputs
    constraints = selected['constraints']
    expected = request.model_dump(mode='json', exclude={'mode'})
    assert all(constraints[key] == value for key, value in expected.items())
    assert constraints['days'] == 2 and constraints['group_size'] == 3
    assert constraints['memory'] == memory.model_dump(include={
        'version', 'day_constraints', 'avoid_preferences'})
    assert constraints['memory']['version'] == 3
    assert inputs == before
    assert contexts(inputs)[node] == (selected, metrics)


@pytest.mark.parametrize('node', ['budget', 'itinerary', 'repair'])
def test_role_isolation_and_compression(inputs, node):
    selected, metrics = contexts(inputs)[node]
    assert not {'brief', 'outputs', 'request'} & selected.keys()
    assert metrics['selected_chars'] == len(json.dumps(selected, ensure_ascii=False, default=str))
    assert metrics['saved_chars'] == metrics['raw_chars'] - metrics['selected_chars']
    assert metrics['saved_ratio'] >= .4
    if node == 'repair':
        assert not {'advisor', 'weather', 'budget'} & selected.keys()
        assert all(set(s) == {'id', 'title', 'kind'} for s in selected['sources'])
        assert selected['plan'] == inputs[-1]
        assert selected['errors'] == ['费用加总错误']
    else:
        assert len(selected['advisor']['summary']) <= 400
        assert len(selected['advisor']['suggestions']) <= 8
        assert max(map(len, selected['advisor']['suggestions'])) <= 120
        assert len(selected['advisor']['warnings']) == 1
        assert all(set(day) == {'time', 'temperature_2m_min', 'temperature_2m_max',
                               'precipitation_probability_max'}
                   for day in selected['weather']['days'])
    if node == 'itinerary':
        assert len(selected['sources']) <= 8
        assert 's7' in {s['id'] for s in selected['sources']}
        assert all(len(s['snippet']) <= 160 for s in selected['sources'])
        warnings = [w for key in ('advisor', 'weather', 'budget') for w in selected[key]['warnings']]
        assert len(warnings) == len(set(warnings))


def test_empty_optional_constraints_and_memory():
    request = TravelRequest(destination='杭州', start_date='2026-12-10', end_date='2026-12-10')
    constraints = core_constraints(request, TaskMemory())
    assert not {'interests', 'dietary_restrictions', 'special_requirements', 'memory'} & constraints.keys()
    assert constraints['days'] == 1
    assert set(build_advisor_context(request, TaskMemory())[0]) == {'constraints'}
    for memory in (TaskMemory(version=1), TaskMemory(day_constraints={'day': ['完整']}),
                   TaskMemory(avoid_preferences=['避开'])):
        assert core_constraints(request, memory)['memory'] == memory.model_dump(
            include={'version', 'day_constraints', 'avoid_preferences'})


def test_citations_prioritized_over_uncited_sources(inputs):
    request, memory, outputs, sources, _ = inputs
    sources += [sources[0].model_copy(update={'id': f's{i}'}) for i in range(8, 12)]
    outputs['advisor']['source_ids'] = ['s11', 's9', 'unknown']
    selected, _ = build_itinerary_context(request, memory, outputs, sources)
    assert len(selected['sources']) == 8
    assert {'s11', 's9', 's7'} <= {s['id'] for s in selected['sources']}
    assert 'unknown' not in selected['advisor']['source_ids']
    outputs['advisor']['source_ids'] = [s.id for s in sources]
    selected, _ = build_itinerary_context(request, memory, outputs, sources)
    assert len(selected['sources']) == 12  # Preserve all citations if they exceed the normal cap.


@pytest.mark.parametrize('repair_failure', [False, True])
async def test_live_wire_context_repair_and_corrections(settings, monkeypatch, inputs, repair_failure):
    request, _, outputs, sources, plan = inputs
    captured = []
    client_class = httpx.AsyncClient

    def respond(req):
        if req.url.host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': []})
        assert req.url.host == 'model.test'
        body = json.loads(req.content)
        context = json.loads(body['messages'][1]['content'])
        node = ('advisor' if 'search_travel_info' in {t['function']['name'] for t in body.get('tools', [])}
                else 'repair' if 'plan' in context else 'itinerary' if 'sources' in context else 'budget')
        captured.append((node, context))
        assert 'constraints' in context and not {'outputs', 'brief', 'request'} & context.keys()
        if node in ('advisor', 'budget'):
            result = outputs[node]
        else:
            assert {s['id'] for s in context['sources']} == {s.id for s in sources}
            assert context['constraints']['dietary_restrictions'] == request.dietary_restrictions
            assert context['constraints']['special_requirements'] == request.special_requirements
            result = deepcopy(plan)
            if node == 'itinerary' or repair_failure:
                for day in result['days']:
                    day['activities'][0]['end'] = '09:00'
            if node == 'repair':
                assert all(set(s) == {'id', 'title', 'kind'} for s in context['sources'])
                assert context['errors']
        return httpx.Response(200, json={'choices': [{'message': {
            'content': json.dumps(result, ensure_ascii=False)}}]})

    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client_class(
        **kw, transport=httpx.MockTransport(respond)))
    store = Store(settings.database_path)
    task = store.create(request, 'context', 10)

    async def run():
        flow = Workflow(task.id, store.get(task.id).request, store, settings)
        flow.providers.sources = deepcopy(sources)
        await flow.run()
        view = store.get(task.id)
        assert view.status == ('failed' if repair_failure else 'partial'), view.error
        if not repair_failure:
            assert not validate_plan(view.result, view.request, view.sources)
        events = [e for e in store.events(task.id, limit=1000) if e['type'] == 'context_selected']
        assert events
        for event in events:
            assert set(event['data']) == {'raw_chars', 'selected_chars', 'saved_ratio'}
        return events

    events = await run()
    assert {e['node_id'] for e in events} == {'advisor', 'budget', 'itinerary', 'repair'}
    for patch in ({'group_size': 3}, {'day_constraints': {'2026-12-11': ['第二天别安排户外']}},
                  {'avoid_preferences': ['爬山', '夜游']}):
        updated, memory = merge_correction(store.get(task.id).request, store.get_memory(task.id), patch)
        store.apply_correction(task.id, updated, memory, affected_nodes(set(patch)), patch, '')
        start = len(captured)
        await run()
        for node, context in captured[start:]:
            assert context['constraints']['group_size'] == 3
            assert context['constraints']['memory'] == store.get_memory(task.id).model_dump(
                include={'version', 'day_constraints', 'avoid_preferences'})
        assert captured[start:]
