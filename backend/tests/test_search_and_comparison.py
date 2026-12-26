import json
import sys
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.models import Activity, DayPlan, Note, PlanResult, TravelRequest, validate_plan
from app.providers import Providers
from app.storage import Store
from app.workflow import Workflow

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.run_full_comparison import run_full_comparison


SECRET = 'comparison-offline-secret'
BOCHA_SECRET = 'offline-bocha-key'
SNIPPET = '旅行资料与场馆参观信息。' * 48


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_path=str(tmp_path / 'business.sqlite3'),
                    openai_api_key=SECRET, openai_base_url='https://model.test/v1',
                    openai_model='mock-travel', bocha_api_key='')


def test_exact_arithmetic_feedback():
    request = TravelRequest(destination='杭州', start_date='2026-12-05', end_date='2026-12-05',
                            budget_total=0.35)
    plan = PlanResult(summary='杭州', total_cost=0.4, days=[
        DayPlan(date=request.start_date, title='第一天', estimated_cost=0.35, activities=[
            Activity(title='参观', start='09:00', end='10:00', cost=0.1),
            Activity(title='餐饮', start='10:00', end='11:00', cost=0.2),
        ])
    ])
    assert validate_plan(plan, request, []) == [
        '2026-12-05 费用加总不一致：活动之和 ¥0.3 ≠ 填报 estimated_cost ¥0.35（差额 -0.05）',
        '总费用加总不一致：每日之和 ¥0.35 ≠ 填报 total_cost ¥0.4（差额 -0.05）',
        '总费用 ¥0.4 超过用户预算 ¥0.35（超出 ¥0.05）',
    ]
    plan.days[0].estimated_cost, plan.total_cost = 0.32, 0.34
    assert validate_plan(plan, request, []) == []


async def test_parse_fenced_json_without_retry(settings):
    def unexpected(*args):
        pytest.fail('Valid fenced JSON should not trigger a correction')

    p = Providers(settings, False, unexpected)
    literal = '内容中的 ```json 和 ``` 保持原样'
    try:
        p._completion = unexpected
        result = await p._parse_result('advisor', {}, {'content':
            ' \r\n```json\r\n' + json.dumps({'summary': literal}) + '\r\n```\r\n'}, Note)
        assert result.summary == literal
        assert p.calls == 0
    finally:
        await p.close()


async def test_bocha_preferred(settings, monkeypatch):
    settings.bocha_api_key = BOCHA_SECRET
    requests = []
    items = [{'name': f'景点{i}', 'url': f'https://example.com/{i}', 'snippet': f'摘要{i}'}
             for i in range(6)]
    items[0]['summary'] = '优先使用总结'

    def respond(request):
        requests.append(request)
        assert request.method == 'POST' and str(request.url) == 'https://api.bochaai.com/v1/web-search'
        assert request.headers['Authorization'] == f'Bearer {BOCHA_SECRET}'
        assert request.headers['Content-Type'] == 'application/json'
        assert json.loads(request.content) == {'query': '成都', 'summary': True, 'count': 5}
        assert request.extensions['timeout']['read'] == 15
        return httpx.Response(200, json={'code': 200, 'data': {'webPages': {'value': items}}})

    configure_transport(monkeypatch, respond)
    p = Providers(settings, False, lambda *args: None)
    try:
        results = await p.search('advisor', '成都')
        assert len(requests) == 1
        assert results == [s.model_dump(mode='json') for s in p.sources]
        assert [(s['title'], s['url'], s['snippet'], s['kind']) for s in results] == [
            (item['name'], item['url'], item.get('summary') or item['snippet'], 'search')
            for item in items[:5]
        ]
    finally:
        await p.close()


async def test_clean_redacts_both_keys(settings):
    settings.bocha_api_key = BOCHA_SECRET
    p = Providers(settings, False, lambda *args: None)
    try:
        assert p.clean({'keys': [SECRET, f'Bearer {BOCHA_SECRET}']}) == {
            'keys': ['[REDACTED]', 'Bearer [REDACTED]']}
    finally:
        await p.close()


@pytest.mark.parametrize(('bocha', 'ddg', 'wiki', 'expected_host', 'event_type'), [
    ('disabled', 'results', 'unexpected', 'example.com', 'tool_completed'),
    ('blank', 'empty', 'results', 'zh.wikivoyage.org', 'tool_completed'),
    ('disabled', 'http_error', 'results', 'zh.wikivoyage.org', 'tool_completed'),
    ('disabled', 'timeout', 'results', 'zh.wikivoyage.org', 'tool_completed'),
    ('disabled', 'timeout', 'http_error', None, 'tool_error'),
    ('disabled', 'empty', 'http_error', None, 'tool_completed'),
    ('disabled', 'http_error', 'empty', None, 'tool_completed'),
    (403, 'results', 'unexpected', 'example.com', 'tool_completed'),
    (500, 'empty', 'results', 'zh.wikivoyage.org', 'tool_completed'),
    ('bad_code', 'results', 'unexpected', 'example.com', 'tool_completed'),
    ('bad_code', 'http_error', 'http_error', None, 'tool_error'),
    ('empty', 'timeout', 'results', 'zh.wikivoyage.org', 'tool_completed'),
])
async def test_search_sources(settings, bocha, ddg, wiki, expected_host, event_type):
    requests, events = [], []
    settings.bocha_api_key = {'disabled': '', 'blank': '  '}.get(bocha, BOCHA_SECRET)

    def respond(request):
        requests.append(request)
        if request.url.host == 'api.bochaai.com':
            hits = [] if bocha == 'empty' else [{'name': '无效响应', 'url': 'https://example.com/invalid'}]
            return httpx.Response(bocha if isinstance(bocha, int) else 200, json={
                'code': 400 if bocha == 'bad_code' else 200, 'data': {'webPages': {'value': hits}}})
        assert 'Authorization' not in request.headers
        if request.url.host == 'html.duckduckgo.com':
            assert dict(request.url.params) == {'q': '成都', 'kl': 'cn-zh'}
            assert 'Mozilla/5.0 (' in request.headers['User-Agent']
            if ddg == 'results':
                return httpx.Response(200, text='<div class="result"><a class="result__a" '
                                      'href="/l/?uddg=https%3A%2F%2Fexample.com%2Fguide">指南</a>'
                                      '<div class="result__snippet">旅行资料</div></div>')
            if ddg == 'timeout':
                raise httpx.ReadTimeout('offline timeout', request=request)
            return httpx.Response(503 if ddg == 'http_error' else 200)

        assert request.url.host == 'zh.wikivoyage.org'
        assert request.url.path == '/w/api.php'
        assert request.headers['User-Agent'] == 'XingjiTravelPlanner/1.0'
        assert dict(request.url.params) == {'action': 'query', 'list': 'search', 'format': 'json',
                                           'srsearch': '成都', 'srlimit': '5'}
        assert wiki != 'unexpected'
        if wiki == 'http_error':
            return httpx.Response(503)
        hits = [{'title': '成都/旅行', 'snippet': '<span class="searchmatch">旅行</span>资料'}]
        return httpx.Response(200, json={'query': {'search': hits if wiki == 'results' else []}})

    p = Providers(settings, False, lambda *args: events.append(args))
    await p.close()
    p.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        sources = await p.search('advisor', '成都')
        hosts = ['api.bochaai.com'] if bocha not in ('disabled', 'blank') else []
        hosts.append('html.duckduckgo.com')
        if ddg != 'results':
            hosts.append('zh.wikivoyage.org')
        assert [r.url.host for r in requests] == hosts
        assert [e[0] for e in events] == ['tool_started', event_type]
        assert p.searches == 1
        if expected_host:
            source, = sources
            assert httpx.URL(source['url']).host == expected_host
            assert source['url'].endswith('/%E6%88%90%E9%83%BD/%E6%97%85%E8%A1%8C' if ddg != 'results' else '/guide')
            assert source['snippet'] == '旅行资料' and source['kind'] == 'search'
            assert source == p.sources[0].model_dump(mode='json')
        else:
            assert sources == p.sources == []
        if event_type == 'tool_completed':
            assert await p.search('advisor', '成都') == sources
            assert events[-1][0] == 'tool_cached' and p.searches == 1
        else:
            assert '成都' not in p.cache
    finally:
        await p.close()


async def test_uncompressed_itinerary_keeps_full_payload(settings):
    store = Store(settings.database_path)
    request = TravelRequest(destination='成都', start_date='2026-12-06', end_date='2026-12-06', mode='live')
    task = store.create(request, 'context-test', 10)
    outputs = {'advisor': {'summary': SNIPPET}, 'budget': {'summary': '预算'}, 'weather': {'days': []}}
    sources = [{'id': 's-1', 'title': '文化', 'snippet': SNIPPET, 'kind': 'search',
                'url': 'https://example.com/guide', 'fetched_at': '2026-12-05T00:00:00Z'}]
    for compressed in (False, True):
        workflow = Workflow(task.id, request, store, settings, compress_context=compressed)
        workflow.providers.restore_snapshot({'sources': sources})

        async def model(node, instruction, context, schema):
            if compressed:
                assert len(context['sources'][0]['snippet']) == 160
                assert 'constraints' in context
            else:
                assert context['request'] == request.model_dump(mode='json')
                assert context['outputs'] == outputs and context['sources'] == sources
            return schema.model_validate(plan_for(request.model_dump(mode='json')))

        workflow.providers.model = model
        try:
            await workflow.itinerary({'outputs': outputs})
        finally:
            await workflow.providers.close()
    raw, compressed = store.events(task.id)[-2:]
    assert raw['data']['selected_chars'] == raw['data']['raw_chars']
    assert compressed['data']['selected_chars'] < raw['data']['selected_chars']


def plan_for(request, source_ids=None):
    start, end = (date.fromisoformat(request[k]) for k in ('start_date', 'end_date'))
    sids = list(source_ids or [])
    return {'summary': SECRET, 'total_cost': (end - start).days + 1, 'days': [
        {'date': str(start + timedelta(days=i)), 'title': '参观', 'estimated_cost': 1,
         'activities': [{'title': f'室内文化场馆{i + 1}', 'start': '09:00', 'end': '10:00', 'cost': 1,
                         'source_ids': sids}]}
        for i in range((end - start).days + 1)
    ]}


def configure_transport(monkeypatch, respond):
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: client(**kw, transport=httpx.MockTransport(respond)))


@pytest.mark.parametrize(('schema', 'tips'), [(Note, 'suggestions'), (PlanResult, 'local_tips')])
def test_tip_and_warning_descriptions(schema, tips):
    fields = schema.model_json_schema()['properties']
    assert all(word in fields[tips]['description'] for word in ('预约', '穿搭', '交通', '估算'))
    assert all(word in fields['warnings']['description'] for word in ('缺失', '失败', '无法核实', '[]'))


@pytest.mark.parametrize('case', ['complete', 'no_results', 'search_error', 'warning', 'invalid_plan'])
async def test_live_workflow_warning_status(settings, monkeypatch, case):
    settings.bocha_api_key = BOCHA_SECRET
    req = TravelRequest(destination='成都', start_date='2026-12-05', end_date='2026-12-05', mode='live')
    store = Store(settings.database_path)
    task = store.create(req, case, 10)
    missing = case in ('no_results', 'search_error')
    tips = ['提前预约，注意保暖', '估算不含往返大交通']
    warning = '无法核实场馆开放时间'

    def respond(request):
        host = request.url.host
        if host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 104}]})
        if host == 'api.open-meteo.com':
            return httpx.Response(200, json={'daily': {'time': [str(req.start_date)]}})
        if case == 'search_error':
            return httpx.Response(503)
        if host == 'api.bochaai.com':
            hits = [] if missing else [{'name': '旅行指南', 'url': 'https://example.com/guide'}]
            return httpx.Response(200, json={'code': 200, 'data': {'webPages': {'value': hits}}})
        if host == 'html.duckduckgo.com':
            return httpx.Response(200, text='')
        assert host == 'zh.wikivoyage.org'
        return httpx.Response(200, json={'query': {'search': []}})

    async def completion(node, body):
        instruction = body['messages'][0]['content'].splitlines()[0]
        field = 'suggestions' if node in ('advisor', 'budget') else 'local_tips'
        assert field in instruction and 'warnings' in instruction and '[]' in instruction
        if node == 'advisor' and len(body['messages']) == 2:
            return {'tool_calls': [{'id': 's1', 'type': 'function', 'function': {
                'name': 'search_travel_info', 'arguments': json.dumps({'query': '成都旅行'})}}]}
        if node in ('advisor', 'budget'):
            result = {'summary': '旅行建议', 'suggestions': tips, 'warnings': []}
        else:
            context = json.loads(body['messages'][1]['content'])
            sids = [s['id'] for s in context.get('sources', []) if s.get('kind') == 'search'][:1]
            result = plan_for(req.model_dump(mode='json'), sids)
            result.update(local_tips=tips, warnings=[warning] if case == 'warning' else [])
            if case == 'invalid_plan':
                result['days'][0]['activities'][0]['end'] = '09:00'
        return {'content': json.dumps(result)}

    configure_transport(monkeypatch, respond)
    workflow = Workflow(task.id, req, store, settings)
    workflow.providers._completion = completion
    await workflow.run()
    saved = store.get(task.id)
    assert saved.stats['search_calls'] == 1
    assert saved.nodes['weather']['status'] == 'completed'
    if case == 'invalid_plan':
        assert saved.nodes['validate']['status'] == 'partial'
        assert saved.nodes['validate']['output']['errors']
        assert saved.nodes['validate']['attempt'] == 2
        assert saved.status == 'failed' and '行程校验未通过' in saved.error
        return
    expected = ['没有取得在线检索资料，建议待核对'] if missing else []
    assert saved.nodes['advisor']['output']['warnings'] == expected
    assert saved.nodes['budget']['output']['suggestions'] == tips
    assert saved.result.local_tips == tips
    assert saved.result.warnings == ([warning] if case == 'warning' else expected)
    assert saved.status == ('completed' if case == 'complete' else 'partial')
    for node in ('brief', 'advisor', 'weather', 'budget', 'itinerary', 'validate'):
        partial = (missing and node == 'advisor') or (case == 'warning' and node == 'itinerary')
        assert saved.nodes[node]['status'] == ('partial' if partial else 'completed')


async def test_all_experiments_demo(tmp_path, settings, monkeypatch):
    def forbid(request):
        pytest.fail(f'Demo sent a network request to {request.url.host}')

    configure_transport(monkeypatch, forbid)
    business = Path(settings.database_path)
    business.write_bytes(b'unchanged')
    db_dir, report_path = tmp_path / 'dbs', tmp_path / 'report.json'
    db_dir.mkdir()
    (db_dir / 'comparison-context.sqlite3').write_bytes(b'stale')
    (db_dir / 'keep.txt').write_text('unrelated')
    historical = tmp_path / 'old.json'
    kwargs = dict(settings=settings, mode='demo', db_dir=db_dir, output=report_path, step1_baseline=historical)
    first = (await run_full_comparison(**kwargs))['experiments']
    assert first['baseline']['comparison'] is None
    assert first['baseline']['summary']['valid_plan_rate'] == 1
    assert [r['input_tokens'] for r in first['baseline']['cases']] == [0, 0, 0]
    historical.write_text(json.dumps({
        'mode': 'demo', 'summary': {'total_duration_sec': first['baseline']['summary']['duration_sec']},
        'cases': first['baseline']['cases'],
    }), encoding='utf-8')
    report = await run_full_comparison(**kwargs)
    results = report['experiments']
    assert set(results) == {'baseline', 'context', 'recovery', 'correction'}
    diff = results['baseline']['comparison']
    assert diff['comparable'] and len(diff['cases']) == 3
    assert diff['summary']['valid_plan_rate']['delta'] == 0
    assert diff['summary']['input_tokens']['change_pct'] is None
    assert results['context']['replay']['same_sources']
    assert not results['context']['replay']['comparable']  # Demo has no live model context.
    recovery = results['recovery']
    assert recovery['resumed']['valid_plan'] and recovery['zero_external_repeats']
    assert recovery['resumed']['skipped_nodes'] == ['brief', 'advisor', 'weather', 'budget']
    correction = results['correction']
    first, second = correction['corrections']
    assert first['task_id'] == second['task_id'] == correction['initial']['task_id']
    assert first['valid_plan'] and first['group_size_is_three'] and first['skipped_nodes'] == ['advisor', 'weather']
    assert second['valid_plan'] and second['group_size_is_three'] and second['memory_version'] == 2
    assert second['skipped_nodes'] == ['advisor', 'weather', 'budget']
    assert second['day_constraint_evidence']['constraint_in_workflow']
    assert second['day_constraint_evidence']['explicit_indoor_titles']
    assert correction['final_full']['valid_plan'] and correction['final_full']['skipped_nodes'] == []
    assert json.loads(report_path.read_text(encoding='utf-8')) == report
    assert SECRET not in report_path.read_text(encoding='utf-8')
    assert business.read_bytes() == b'unchanged' and (db_dir / 'keep.txt').read_text() == 'unrelated'
    assert len(list(db_dir.glob('comparison-*.sqlite3'))) == 4
    with pytest.raises(ValueError, match='业务数据库'):
        await run_full_comparison(**{**kwargs, 'output': business})


async def test_mocked_live_context_recovery_and_correction(tmp_path, settings, monkeypatch):
    calls = Counter()
    itinerary_inputs = []

    def respond(req):
        host = req.url.host
        calls[host] += 1
        if host == 'html.duckduckgo.com':
            return httpx.Response(200, text='<div class="result">'
                                  '<a class="result__a" href="https://example.com/guide">指南</a>'
                                  f'<div class="result__snippet">{SNIPPET}</div></div>')
        if host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 120}]})
        if host == 'api.open-meteo.com':
            return httpx.Response(200, json={'daily': {'time': [f'2026-12-0{i}' for i in range(5, 9)]}})
        assert host == 'model.test' and req.headers['Authorization'] == f'Bearer {SECRET}'
        body = json.loads(req.content)
        context = json.loads(body['messages'][1]['content'])
        request = context.get('constraints') or context['request']
        if 'sources' in context:
            itinerary_inputs.append(context)
            sids = [s['id'] for s in context.get('sources', []) if s.get('kind') == 'search'][:1]
            result = {'content': json.dumps(plan_for(request, sids))}
        elif any(t['function']['name'] == 'search_travel_info' for t in body.get('tools', [])) and len(body['messages']) == 2:
            result = {'content': None, 'tool_calls': [
                {'id': 'search', 'type': 'function', 'function': {'name': 'search_travel_info',
                 'arguments': json.dumps({'query': request['destination'] + ' 旅游 景点 攻略'})}},
            ]}
        else:
            result = {'content': json.dumps({'summary': SECRET, 'warnings': [SECRET]})}
        return httpx.Response(200, json={'choices': [{'message': result}], 'usage': {
            'prompt_tokens': len(body['messages'][1]['content']), 'completion_tokens': 2,
        }})

    configure_transport(monkeypatch, respond)
    report_path = tmp_path / 'report.json'
    db_dir = tmp_path / 'dbs'
    report = await run_full_comparison(settings=settings, mode='live', db_dir=db_dir, output=report_path,
                                       experiments='context,recovery,correction')
    context, recovery, correction = (report['experiments'][k] for k in ('context', 'recovery', 'correction'))
    assert context['replay']['comparable'] and context['replay']['blocked_requests'] == {}
    small, large = context['compressed'], context['uncompressed']
    assert small['first_pass_valid'] and large['first_pass_valid']
    assert small['external_tools'] == {'search': 1, 'weather': 1}
    assert large['external_tools'] == {'search': 0, 'weather': 0}
    assert small['input_tokens'] < large['input_tokens']
    assert small['context_chars'] < large['context_chars']
    snippets = [next(s['snippet'] for s in payload['sources'] if s['kind'] == 'search')
                for payload in itinerary_inputs[:2]]
    assert snippets == [SNIPPET[:160], SNIPPET]
    assert recovery['resumed']['model_calls'] == 1 and recovery['full']['model_calls'] == 4
    assert recovery['zero_external_repeats'] and recovery['savings']['total_tokens']['saved'] > 0
    assert [r['model_calls'] for r in correction['corrections']] == [2, 1]
    assert correction['final_full']['model_calls'] == 4
    assert itinerary_inputs[-1]['constraints'] == itinerary_inputs[-2]['constraints']
    assert calls['html.duckduckgo.com'] == calls['api.open-meteo.com'] == 5
    assert SECRET.encode() not in report_path.read_bytes()
    assert all(SECRET.encode() not in db.read_bytes() for db in db_dir.glob('*.sqlite3'))
