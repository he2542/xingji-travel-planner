import importlib.util
import json
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.storage import Store
from app.workflow import Workflow


ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location('run_live_baseline', ROOT / 'scripts/run_live_baseline.py')
baseline = importlib.util.module_from_spec(spec)
spec.loader.exec_module(baseline)
SECRET = 'baseline-test-secret'
SUMMARY_FIELDS = {
    'total', 'completed', 'partial', 'failed', 'valid_plans', 'repair_count', 'tool_errors',
    'total_model_calls', 'total_search_calls', 'total_input_tokens', 'total_output_tokens',
    'total_duration_sec', 'avg_duration_sec',
}
CASE_FIELDS = {
    'status', 'valid_plan', 'validate_errors', 'repaired', 'node_statuses', 'node_durations',
    'tool_failures', 'warnings', 'error', 'stats', 'duration_sec',
}


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, openai_api_key=SECRET, openai_model='offline-test-model',
                    openai_base_url='https://model.test/v1',
                    database_path=str(tmp_path / 'business.sqlite3'))


def plan_for(request, source_ids=None):
    start, end = date.fromisoformat(request['start_date']), date.fromisoformat(request['end_date'])
    sids = list(source_ids or [])
    days = [
        {'date': str(start + timedelta(days=i)), 'title': '文化体验', 'estimated_cost': 100,
         'activities': [{'title': f'室内文化场所{i + 1}', 'start': '14:00', 'end': '16:00', 'cost': 100,
                         'source_ids': sids}]}
        for i in range((end - start).days + 1)
    ]
    return {'summary': '固定离线响应', 'days': days, 'total_cost': 100 * len(days)}


@pytest.fixture(autouse=True)
def offline_http(monkeypatch):
    """所有 HTTP 请求都进入 MockTransport，未配置的请求直接使测试失败。"""
    config = {'scenario': 'forbid', 'requests': []}
    client_class = httpx.AsyncClient

    def respond(request):
        config['requests'].append(request)
        scenario = config['scenario']
        assert scenario != 'forbid', 'demo 模式不应发出 HTTP 请求'
        host = request.url.host
        if host == 'html.duckduckgo.com':
            if scenario == 'tool_error':
                return httpx.Response(503)
            return httpx.Response(200, text='<div class="result"><a class="result__a" '
                                  'href="https://example.com/guide">旅行资料</a></div>')
        if host == 'zh.wikivoyage.org':
            assert scenario == 'tool_error'
            return httpx.Response(503)
        if host == 'geocoding-api.open-meteo.com':
            if scenario == 'tool_error':
                raise httpx.ReadTimeout('offline timeout', request=request)
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 120}]})
        if host == 'api.open-meteo.com':
            return httpx.Response(200, json={'daily': {
                'time': [f'2026-12-{day:02}' for day in range(5, 9)],
                'temperature_2m_max': [15] * 4,
            }})
        assert host == 'model.test'
        assert request.headers['Authorization'] == 'Bearer ' + SECRET
        body = json.loads(request.content)
        context = json.loads(body['messages'][1]['content'])
        request_data = context['constraints']
        if isinstance(scenario, dict):
            scenario = scenario[request_data['destination']]
        if scenario == 'auth_error':
            return httpx.Response(401, json={'error': SECRET})
        if ('search_travel_info' in {t['function']['name'] for t in body.get('tools', [])}
                and not any(m['role'] == 'tool' for m in body['messages'])):
            response = {'choices': [{'message': {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'search-1', 'type': 'function', 'function': {'name': 'search_travel_info',
                 'arguments': json.dumps({'query': request_data['destination'] + ' 旅行文化'})}}
            ]}}]}
            if scenario != 'unknown_usage':
                response['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5}
            return httpx.Response(200, json=response)
        is_repair = 'plan' in context
        is_plan = 'sources' in context
        if is_plan:
            sids = [s['id'] for s in context.get('sources', []) if s.get('kind') == 'search'][:1]
            result = plan_for(request_data, sids)
            if scenario in ('invalid', 'repair', 'repair_error') and not is_repair:
                result['total_cost'] += 1
            if scenario == 'invalid' and is_repair:
                result['total_cost'] += 2
            if scenario == 'repair_error' and is_repair:
                return httpx.Response(401, json={'error': SECRET})
        else:
            result = {'summary': '离线笔记', 'warnings': [SECRET] if scenario == 'partial' else []}
        response = {'choices': [{'message': {'content': json.dumps(result, ensure_ascii=False)}}]}
        if scenario != 'unknown_usage':
            response['usage'] = {'prompt_tokens': 10, 'completion_tokens': 5}
        return httpx.Response(200, json=response)

    def client(**kwargs):
        return client_class(**kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(httpx, 'AsyncClient', client)
    return config


def assert_report(report):
    assert {'generated_at', 'mode', 'model', 'summary', 'cases'} <= report.keys()
    assert datetime.fromisoformat(report['generated_at']).tzinfo is not None
    assert SUMMARY_FIELDS <= report['summary'].keys()
    for case in report['cases']:
        assert CASE_FIELDS <= case.keys()
        assert {'model_calls', 'search_calls', 'input_tokens', 'output_tokens'} <= case['stats'].keys()
        assert case['duration_sec'] >= 0
        assert all(value >= 0 for value in case['node_durations'].values())
    serialized = json.dumps(report)
    assert SECRET not in serialized
    assert 'openai_api_key' not in serialized


def test_demo_cli_end_to_end_and_isolated_rerun(tmp_path, settings, monkeypatch, capsys, offline_http):
    monkeypatch.setattr(baseline, 'Settings', lambda: settings)
    db, output = tmp_path / 'baseline.sqlite3', tmp_path / 'baseline.json'
    business = Path(settings.database_path)
    business.write_bytes(b'preserve business database')
    args = ['--mode', 'demo', '--output', str(output), '--db', str(db)]
    assert baseline.main(args) == 0
    report = json.loads(output.read_text(encoding='utf-8'))
    assert_report(report)
    assert report['mode'] == 'demo' and report['model'] is None
    summary = report['summary']
    assert summary['total'] == summary['completed'] == summary['valid_plans'] == 3
    for field in ('partial', 'failed', 'repair_count', 'tool_errors', 'total_model_calls',
                  'total_search_calls', 'total_input_tokens', 'total_output_tokens'):
        assert summary[field] == 0
    assert [c['id'] for c in report['cases']] == ['hangzhou-2d', 'chengdu-3d', 'beijing-tight-2d']
    assert all(c['warnings'] and not c['validate_errors'] and c['error'] is None for c in report['cases'])
    requests = [c['request'] for c in report['cases']]
    assert requests[0]['transportation_preference'] == '公共交通'
    assert requests[0]['accommodation_preference'] == '舒适酒店'
    assert requests[1]['dietary_restrictions'] == '不吃辣'
    assert requests[1]['special_requirements'] == '第二天下午安排室内文化场所'
    assert requests[2]['group_size'] == 3 and requests[2]['budget_total'] == 1800
    first_ids = {c['task_id'] for c in report['cases']}
    assert baseline.main(args + ['--case-ids', 'chengdu-3d']) == 0
    rerun = json.loads(output.read_text(encoding='utf-8'))
    assert rerun['summary']['total'] == 1
    store = Store(str(db))
    assert store.listing()['total'] == 1
    assert rerun['cases'][0]['task_id'] not in first_ids
    assert business.read_bytes() == b'preserve business database'
    assert not offline_http['requests']
    terminal = capsys.readouterr()
    assert '总计 3' in terminal.out and '总计 1' in terminal.out
    assert SECRET not in terminal.out + terminal.err
    assert 'openai_api_key' not in terminal.out + terminal.err


@pytest.mark.asyncio
@pytest.mark.parametrize('scenario,status,valid,repaired,tool_errors,calls', [
        ('success', 'completed', True, False, 0, 4),
        ('partial', 'partial', True, False, 0, 4),
        ('tool_error', 'partial', True, False, 2, 4),
        ('invalid', 'failed', False, True, 0, 5),
        ('repair', 'completed', True, True, 0, 5),
        ('repair_error', 'failed', False, True, 0, 5),
    ('auth_error', 'failed', False, False, 0, 1),
        ('unknown_usage', 'completed', True, False, 0, 4),
])
async def test_live_statistics(tmp_path, settings, offline_http, scenario, status, valid, repaired,
                               tool_errors, calls):
    offline_http['scenario'] = scenario
    report = await baseline.run_live_baseline(
        mode='live', case_ids='hangzhou-2d', settings=settings,
        output=tmp_path / 'report.json', db=tmp_path / 'baseline.sqlite3')
    assert_report(report)
    assert report['mode'] == 'live' and report['model'] == 'offline-test-model'
    case, summary = report['cases'][0], report['summary']
    assert case['status'] == status and case['valid_plan'] is valid
    assert case['repaired'] is repaired
    assert len(case['tool_failures']) == summary['tool_errors'] == tool_errors
    assert summary['total'] == summary[status] == 1
    assert sum(summary[s] for s in ('completed', 'partial', 'failed')) == 1
    assert summary['valid_plans'] == int(valid) and summary['repair_count'] == int(repaired)
    assert case['stats']['model_calls'] == summary['total_model_calls'] == calls
    assert case['stats']['search_calls'] == summary['total_search_calls'] == int(scenario != 'auth_error')
    assert case['stats']['tool_calls'] == int(scenario != 'auth_error')
    known_usage = scenario != 'unknown_usage'
    successful_calls = 0 if scenario == 'auth_error' else calls - (scenario == 'repair_error')
    assert summary['total_input_tokens'] == (successful_calls * 10 if known_usage else None)
    assert summary['total_output_tokens'] == (successful_calls * 5 if known_usage else None)
    assert bool(case['validate_errors']) is not valid
    assert bool(case['error']) == (status == 'failed')
    if scenario in ('invalid', 'repair_error'):
        assert any(e.startswith('总费用加总不一致：') for e in case['validate_errors'])
    if scenario == 'repair_error':
        assert case['node_statuses']['repair'] == 'failed'
    if scenario == 'partial':
        assert '[REDACTED]' in case['warnings']
    if tool_errors:
        assert {e['tool'] for e in case['tool_failures']} == {'search', 'weather'}
    assert json.loads((tmp_path / 'report.json').read_text(encoding='utf-8')) == report


@pytest.mark.asyncio
async def test_mixed_live_summary_and_serial_execution(tmp_path, settings, offline_http, monkeypatch):
    offline_http['scenario'] = {'杭州': 'success', '成都': 'partial', '北京': 'invalid'}
    original_run = Workflow.run
    running, order = [], []

    async def tracked_run(self):
        assert not running
        running.append(self.task_id)
        order.append(self.request.destination)
        try:
            await original_run(self)
        finally:
            running.pop()

    monkeypatch.setattr(Workflow, 'run', tracked_run)
    report = await baseline.run_live_baseline(settings=settings, output=tmp_path / 'report.json',
                                               db=tmp_path / 'baseline.sqlite3')
    assert_report(report)
    assert order == ['杭州', '成都', '北京']
    summary = report['summary']
    assert (summary['completed'], summary['partial'], summary['failed']) == (1, 1, 1)
    assert summary['total'] == 3 and summary['valid_plans'] == 2
    assert summary['repair_count'] == 1 and summary['tool_errors'] == 0
    assert summary['total_model_calls'] == 13 and summary['total_search_calls'] == 3
    assert summary['total_input_tokens'] == 130 and summary['total_output_tokens'] == 65
    assert summary['avg_duration_sec'] == round(sum(c['duration_sec'] for c in report['cases']) / 3, 3)


@pytest.mark.asyncio
async def test_reject_business_database_and_unknown_case(tmp_path, settings):
    business = Path(settings.database_path)
    business.write_bytes(b'preserve')
    with pytest.raises(ValueError, match='业务数据库'):
        await baseline.run_live_baseline(mode='demo', settings=settings, db=business,
                                           output=tmp_path / 'report.json')
    with pytest.raises(ValueError, match='任务 ID'):
        await baseline.run_live_baseline(mode='demo', settings=settings, case_ids='unknown',
                                           db=business, output=tmp_path / 'report.json')
    assert business.read_bytes() == b'preserve'
