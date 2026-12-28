import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.config import Settings
from app.providers import ProviderError, Providers


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/run_model_benchmark.py'
spec = importlib.util.spec_from_file_location('run_model_benchmark', SCRIPT)
benchmark = importlib.util.module_from_spec(spec)
spec.loader.exec_module(benchmark)
SECRETS = ('model-private-key', 'search-private-key', 'pk-benchmark-test', 'sk-benchmark-test')
FIRST, SECOND, *_ = benchmark.BENCHMARK_CASES


@pytest.fixture(autouse=True)
def options(tmp_path, monkeypatch):
    def deny_network(*args, **kwargs):
        pytest.fail('离线测试禁止访问真实网络')

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', deny_network)
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', deny_network)
    db = tmp_path / 'business.sqlite3'
    db.write_bytes(b'unchanged')
    settings = Settings(database_path=str(db), openai_api_key=SECRETS[0], bocha_api_key=SECRETS[1],
                        langfuse_enabled=True, langfuse_public_key=SECRETS[2], langfuse_secret_key=SECRETS[3])
    yield dict(settings=settings, output=tmp_path / 'report.json', db_dir=tmp_path / 'dbs',
               evidence_path=tmp_path / 'evidence.json')
    assert db.read_bytes() == b'unchanged'


@pytest.mark.parametrize('args', [{}, {'confirm_paid': False}, {'confirm_paid': 1}])
async def test_paid_gate(options, args):
    with pytest.raises(ValueError, match='--confirm-paid'):
        await benchmark.run_model_benchmark(**options, mode='live', **args)
    assert not options['db_dir'].exists()


@pytest.mark.parametrize('field', ['output', 'db_dir', 'evidence_path'])
@pytest.mark.parametrize('suffix', ['', '-wal'])
async def test_business_db_protected(options, field, suffix):
    options[field] = Path(options['settings'].database_path + suffix)
    with pytest.raises(ValueError, match='业务数据库'):
        await benchmark.run_model_benchmark(**options)


@pytest.mark.parametrize('args', [
    {'limit': 0}, {'limit': 11}, {'repeats': 0}, {'concurrency': -1}, {'models': ()},
    {'models': ['no-price']}, {'budget_cap': float('nan')}, {'pricing': {'offline-fast': {'input': -1}}},
])
async def test_invalid_options(options, args):
    with pytest.raises(ValueError):
        await benchmark.run_model_benchmark(**options, **args)
    assert not options['evidence_path'].exists()


def test_summary():
    rows = [dict(case_id=FIRST, valid=i < 5, duration_sec=i, model_calls=i, input_tokens=100,
                 output_tokens=50, cost_cny=.01, repair_triggered=i >= 4, deterministic_fixed=i == 2,
                 patch_repair_used=i == 4, failed_node='repair' if i == 5 else None,
                 violation_codes=['DUPLICATE_POI'] if i == 5 else []) for i in (1, 5, 3, 4, 2)]
    s = benchmark.summarize_model(rows, 5)
    assert (s['total_runs'], s['unique_cases'], s['valid_runs']) == (5, 1, 4)
    assert (s['pass_at_1'], s['pass_3'], s['all_pass_rate']) == (.8, .4, 0)
    assert s['latency_mean_sec'] == s['latency_p50_sec'] == 3
    assert s['latency_p95_sec'] == pytest.approx(4.8)
    assert s['latency_max_sec'] == 5
    assert (s['avg_model_calls'], s['total_input_tokens'], s['total_output_tokens']) == (3, 500, 250)
    assert (s['repair_rate'], s['deterministic_fix_rate'], s['patch_repair_rate']) == (.4, .2, .2)
    assert s['total_cost_cny'] == .05
    assert s['cost_per_1000_runs_cny'] == 10
    assert s['cost_per_1000_valid_cny'] == 12.5
    assert s['failed_nodes'] == {'repair': 1}
    assert s['violation_counts'] == {'DUPLICATE_POI': 1}
    partial = benchmark.summarize_model(rows + [dict(rows[0], case_id=SECOND)], 5)
    assert partial['pass_3'] == .4 and partial['all_pass_rate'] == .5
    failed = benchmark.summarize_model([rows[1]], 3)
    assert failed['cost_per_1000_valid_cny'] is failed['pass_3'] is None
    assert benchmark.summarize_model([], 3)['latency_p50_sec'] is None


async def test_offline_v2_and_resume(options, monkeypatch):
    tags = []
    run = benchmark.Workflow.run

    async def record(flow):
        assert flow.enable_v2_verifier
        tags.append(flow.trace_tags)
        await run(flow)

    monkeypatch.setattr(benchmark.Workflow, 'run', record)
    options.update(limit=2, repeats=1, concurrency=2)
    report = await benchmark.run_model_benchmark(**options, run_id='-'.join(SECRETS))
    assert len(tags) == len(report['results']) == 4
    fast, strong = report['summary']['offline-fast'], report['summary']['offline-strong']
    assert fast['pass_at_1'] == fast['repair_rate'] == fast['deterministic_fix_rate'] == .5
    assert fast['violation_counts'] == {'MEMORY_CONSTRAINT_VIOLATION': 1}
    assert strong['pass_at_1'] == 1 and strong['repair_rate'] == 0
    assert strong['avg_model_calls'] == 3
    failure = report['results'][0]
    assert failure['patch_repair_used'] and failure['status'] == 'failed' and not failure['valid']
    assert 'repair' in failure['node_durations'] and failure['failed_node'] is None
    assert failure['cost_cny'] == pytest.approx((400 * .15 + 200 * 1.5) / 1_000_000)
    assert len(failure['plan_summary']['day_titles']) == 3
    assert [f"exp:{report['run_id']}", 'model:offline-fast', f'case:{FIRST}', 'repeat:1'] in tags
    evidence = options['evidence_path']
    assert set(json.loads(evidence.read_text(encoding='utf-8'))) == {FIRST, SECOND}
    checkpoint = options['output'].with_suffix('.jsonl')
    original = checkpoint.read_bytes()
    assert len(original.splitlines()) == 4
    raw = options['output'].read_text(encoding='utf-8')
    assert json.loads(raw) == report
    assert report['markdown'] == benchmark.render_markdown(report)
    assert 'TTFT' in report['markdown'] and 'Pass^3' in report['markdown']
    assert '[REDACTED]' in report['markdown']
    assert all(secret not in raw + original.decode() + evidence.read_text(encoding='utf-8') for secret in SECRETS)

    monkeypatch.setattr(benchmark, 'offline_snapshot', Mock(side_effect=AssertionError('重复采集')))
    repeated = await benchmark.run_model_benchmark(**options, resume=True)
    assert repeated == report and checkpoint.read_bytes() == original and len(tags) == 4
    # 模拟最后一行写到一半时中断。
    checkpoint.write_bytes(original[:original.rfind(b'{')])
    resumed = await benchmark.run_model_benchmark(**options, resume=True)
    assert len(tags) == 5 and len(resumed['results']) == 4
    assert len(checkpoint.read_bytes().splitlines()) == 4
    assert resumed['total_cost_cny'] == report['total_cost_cny']


async def test_collect_only_missing_cases(options, monkeypatch):
    settings, path = options['settings'], options['evidence_path']
    search = AsyncMock(return_value=[])
    weather = AsyncMock(return_value={})
    monkeypatch.setattr(Providers, 'search', search)
    monkeypatch.setattr(Providers, 'weather', weather)
    first = await benchmark.collect_evidence_snapshots(settings, [FIRST], offline=False, evidence_path=path)
    assert search.await_count == 2 and weather.await_count == 1
    assert all('成都' in call.args[1] for call in search.await_args_list)
    both = await benchmark.collect_evidence_snapshots(settings, [FIRST, SECOND], offline=False, evidence_path=path)
    assert both[FIRST] == first[FIRST]
    assert json.loads(path.read_text(encoding='utf-8')) == both
    assert await benchmark.collect_evidence_snapshots(settings, [SECOND], offline=False, evidence_path=path) == {
        SECOND: both[SECOND]}
    assert search.await_count == 4 and weather.await_count == 2
    with pytest.raises(ValueError, match='证据文件'):
        await benchmark.collect_evidence_snapshots(settings, [FIRST], evidence_path=path)


async def test_replay_never_calls_original_methods(options, monkeypatch):
    provider = Providers(options['settings'], False, Mock())
    try:
        for name in ('search', 'weather'):
            monkeypatch.setattr(Providers, name, AsyncMock(side_effect=AssertionError('回放穿透')))
        snapshot = benchmark.offline_snapshot('成都', 3)
        snapshot['stats'] = {'calls': 5, 'input_tokens': 400, 'searches': 2, 'tool_calls': 3}
        provider.searches = provider.tool_calls = 12
        benchmark.reuse_evidence(provider, snapshot)
        assert provider.calls == provider.input_tokens == provider.searches == provider.tool_calls == 0
        for query, data in snapshot['search_cache'].items():
            assert await provider.search('research', query) == data
        result = await provider.search('advisor', '完全不同的查询')
        assert result and all(s['kind'] == 'search' for s in result)
        result.clear()
        assert await provider.search('budget', '完全不同的查询')
        start = benchmark.START
        end = start + benchmark.timedelta(days=2)
        assert len((await provider.weather('成都', start, end))['days']) == 3
        assert (await provider.weather('成都', start, start))['warnings']
        benchmark.reuse_evidence(provider, {})
        assert await provider.search('advisor', '空缓存') == []
        assert (await provider.weather('成都', start, end))['days'] == []
    finally:
        await provider.close()


@pytest.mark.parametrize('concurrency', [1, 2])
async def test_budget_stops_dispatch_and_resume(options, concurrency, monkeypatch):
    options.update(limit=2, repeats=2, concurrency=concurrency, budget_cap=.00036)
    checkpoint = options['output'].with_suffix('.jsonl')
    original = benchmark.run_one
    started = 0

    async def record(*args):
        nonlocal started
        started += 1
        await asyncio.sleep(0)
        return await original(*args)

    monkeypatch.setattr(benchmark, 'run_one', record)
    report = await benchmark.run_model_benchmark(**options)
    assert report['budget_stopped'] and report['total_cost_cny'] >= options['budget_cap']
    assert started == len(report['results']) == len(checkpoint.read_bytes().splitlines()) == concurrency
    assert await benchmark.run_model_benchmark(**options, resume=True) == report
    assert started == concurrency


async def test_resume_rejects_changed_evidence(options):
    await benchmark.run_model_benchmark(**options, limit=1, budget_cap=.0001)
    path = options['evidence_path']
    snapshots = json.loads(path.read_text(encoding='utf-8'))
    snapshots[FIRST]['sources'][0]['snippet'] = '更换资料'
    path.write_text(json.dumps(snapshots), encoding='utf-8')
    with pytest.raises(ValueError, match='冻结证据'):
        await benchmark.run_model_benchmark(**options, limit=1, resume=True)
    assert len(options['output'].with_suffix('.jsonl').read_bytes().splitlines()) == 1


async def test_unknown_usage_stops_dispatch(options, monkeypatch):
    def no_usage(*args):
        return httpx.MockTransport(lambda request: httpx.Response(200, json={
            'choices': [{'message': {'content': '{"summary":"用量缺失"}'}}]}))

    monkeypatch.setattr(benchmark, 'offline_transport', no_usage)
    report = await benchmark.run_model_benchmark(**options, limit=1, budget_cap=1)
    assert report['budget_stopped'] and report['total_cost_cny'] is None
    assert len(report['results']) == 1 and report['results'][0]['cost_cny'] is None
    assert report['summary']['offline-fast']['cost_per_1000_runs_cny'] is None
    assert '用量缺失' in report['markdown']


async def test_transient_retry_preserves_observed_usage(options, monkeypatch):
    seen = 0
    original = benchmark.offline_transport

    def flaky(city, model, repeat):
        base = original(city, model, repeat)

        def handler(request):
            nonlocal seen
            seen += 1
            if seen == 1:
                return httpx.Response(429, json={'error': 'rate_limit'})
            return base.handle_request(request)

        return httpx.MockTransport(handler)

    monkeypatch.setattr(benchmark, 'offline_transport', flaky)
    report = await benchmark.run_model_benchmark(
        **options, limit=1, repeats=1, models=['offline-strong'], budget_cap=1)
    assert not report['budget_stopped']
    row = report['results'][0]
    assert row['valid'] and row['usage_partial'] is True
    assert row['input_tokens'] == 300 and row['output_tokens'] == 150
    assert row['cost_cny'] == pytest.approx(.00054)


async def test_failed_node_and_error_redaction(options, monkeypatch):
    monkeypatch.setattr(Providers, 'model', AsyncMock(side_effect=ProviderError(SECRETS[0])))
    report = await benchmark.run_model_benchmark(**options, limit=1, repeats=1, models=['offline-fast'])
    row = report['results'][0]
    assert row['failed_node'] == 'itinerary' and row['error'] == '[REDACTED]'
    assert not row['valid'] and row['plan_summary'] is None
    assert report['summary']['offline-fast']['failed_nodes'] == {'itinerary': 1}
    assert SECRETS[0] not in options['output'].with_suffix('.jsonl').read_text(encoding='utf-8')


def test_cli_freeze_pricing_and_markdown(options, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(benchmark, 'Settings', lambda: options['settings'])
    markdown = tmp_path / 'table.md'
    args = [str(SCRIPT), '--output', str(options['output']), '--markdown', str(markdown),
            '--evidence', str(options['evidence_path']), '--cases', '1', '--repeats', '1',
            '--models', 'offline-strong', '--run-id', SECRETS[0]]
    monkeypatch.setattr(sys, 'argv', args + ['--freeze-only', '--mode', 'live'])
    with pytest.raises(SystemExit):
        benchmark.main()
    assert '--confirm-paid' in capsys.readouterr().err
    monkeypatch.setattr(sys, 'argv', args + ['--freeze-only'])
    benchmark.main()
    assert options['evidence_path'].exists() and not options['output'].exists()
    pricing = tmp_path / 'pricing.json'
    pricing.write_text('{"offline-strong":{"input":1,"output":2}}', encoding='utf-8')
    for source in (str(pricing), pricing.read_text(encoding='utf-8')):
        monkeypatch.setattr(sys, 'argv', args + ['--pricing-json', source, '--resume'])
        benchmark.main()
        report = json.loads(options['output'].read_text(encoding='utf-8'))
        assert report['total_cost_cny'] == pytest.approx(.0006)
        assert markdown.read_text(encoding='utf-8') == report['markdown']
        assert SECRETS[0] not in report['markdown'] and '[REDACTED]' in report['markdown']
