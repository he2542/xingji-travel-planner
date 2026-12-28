import ast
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
import eval_metrics as metrics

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


def sample_row(**fields):
    return dict({
        'model': 'blind-test-model', 'case_id': FIRST, 'valid': True, 'status': 'completed',
        'model_calls': 5, 'repair_triggered': False, 'deterministic_fixed': False,
        'violation_codes': [], 'plan_summary': {'days': 3, 'activity_count': 6},
    }, **fields)


def test_rubric_matches_v2_and_vetoes_both_spellings():
    rubric = metrics.load_rubric()
    assert rubric['version'] == '1.0'
    rules = rubric['veto_rules']
    assert len(rules) == 10
    assert all(r['name'] and r['description'] and r['veto'] is True for r in rules)
    verifier = ast.parse((benchmark.ROOT / 'backend/app/verifier.py').read_text(encoding='utf-8'))
    hard_codes = {ast.literal_eval(call.args[0]) for call in ast.walk(verifier)
                  if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == '_issue'}
    assert {r.get('verifier_code', r['code']) for r in rules} == hard_codes
    canonical = {r['code'] for r in rules}
    assert canonical == hard_codes - {'DATE_COVERAGE', 'DAY_COST_MISMATCH'} | {'DATE_MISMATCH', 'DAILY_COST_MISMATCH'}
    for code in canonical | hard_codes:
        result = metrics.score_with_rubric(sample_row(violation_codes=[code]), rubric)
        assert result['vetoed'] and result['veto_codes'] == [code] and result['score'] == 0.0
    for row in (sample_row(valid=False), sample_row(status='failed')):
        result = metrics.score_with_rubric(row, rubric)
        assert result['vetoed'] and result['score'] == sum(result['breakdown'].values()) == 0
    partial = metrics.score_with_rubric(sample_row(status='partial'), rubric)
    assert not partial['vetoed'] and partial['score'] == 100.0


def test_rubric_scores_trajectory_from_yaml():
    rubric = metrics.load_rubric()
    clean = metrics.score_with_rubric(sample_row(), rubric)
    assert clean['score'] == 100 and not clean['vetoed']
    assert clean['breakdown'] == dict(outcome_valid=40, first_pass_clean=20, call_efficiency=20,
                                      deterministic_self_sufficiency=10, plan_richness=10)
    patch = sample_row(repair_triggered=True, patch_repair_used=True, model_calls=6, deterministic_fixed=True,
                       plan_summary={'days': 3, 'activity_count': 5})
    assert metrics.score_with_rubric(patch, rubric)['score'] == 40 + 10 + 12 + 4 + 5
    full = sample_row(repair_triggered=True, model_calls=7, plan_summary=None)
    assert metrics.score_with_rubric(full, rubric)['score'] == 40 + 5 + 10
    rubric['trajectory_dimensions']['first_pass_clean']['full'] = 3
    assert metrics.score_with_rubric(full, rubric)['score'] == 53


@pytest.mark.parametrize('passed,total,k,at,power', [
    (3, 6, 3, 19/20, 1/20), (5, 10, 5, 251/252, 1/252), (4, 5, 5, 1, 0),
    (5, 5, 5, 1, 1), (0, 5, 3, 0, 0), (2, 2, 3, None, None), (3, 4, 5, None, None),
])
def test_pass_probabilities(passed, total, k, at, power):
    assert metrics.pass_at_k(passed, total, k) == at
    assert metrics.pass_pow_k(passed, total, k) == power


def test_summary_probabilities_by_case_and_partial_runs():
    rows = [sample_row(valid=i == 0) for i in range(5)] + [sample_row(case_id=SECOND) for _ in range(5)]
    summary = benchmark.summarize_model(rows, 5)
    assert summary['pass_at_3'] == .8 and summary['pass_3'] == .5
    assert summary['pass_at_5'] == 1 and summary['pass_5'] == summary['all_pass_rate'] == .5
    assert summary['avg_rubric_score'] == 60 and summary['veto_rate'] == .4
    partial = benchmark.summarize_model(rows[:4], 5)
    assert partial['pass_at_5'] is None and partial['pass_at_3'] == .75
    assert benchmark.summarize_model(rows[:3], 3)['pass_5'] is None


def test_trajectory_and_split_denominators():
    holdout = 'nanjing-3d-indoor-rain'
    rows = [sample_row(node_durations={'advisor': 1}), sample_row(deterministic_fixed=True),
            sample_row(case_id=holdout, failed_node='advisor', node_durations={'advisor': 3}),
            sample_row(case_id=holdout, model_calls=7, repair_triggered=True, node_durations={'repair': 4}),
            sample_row(case_id='param-01', valid=False, model_calls=8)]
    assert metrics.compute_trajectory_metrics(rows) == dict(
        no_repair_valid_rate=.6, clean_first_pass_rate=.4, lean_trajectory_rate=.4, excess_call_valid_count=1,
        excess_call_valid_ratio=.25, avg_node_durations={'advisor': 2, 'repair': 4})
    assert metrics.compute_trajectory_metrics([rows[-1]])['excess_call_valid_ratio'] is None
    assert metrics.compute_split_metrics(rows) == {
        'dev': dict(total_runs=2, valid_runs=2, pass_at_1=1),
        'holdout': dict(total_runs=2, valid_runs=2, pass_at_1=1),
        'parametric': dict(total_runs=1, valid_runs=0, pass_at_1=0),
    }


def test_parametric_cases_are_disjoint_and_reproducible():
    assert metrics.DEV_CASE_IDS == benchmark.CASES.keys()
    assert metrics.HOLDOUT_CASE_IDS == benchmark.BENCHMARK_CASES.keys() - benchmark.CASES.keys()
    cases = metrics.generate_parametric_cases()
    assert cases == metrics.generate_parametric_cases(42, 12) != metrics.generate_parametric_cases(43, 12)
    assert list(cases) == [f'param-{i:02d}' for i in range(1, 13)]
    cities = {case[0] for case in cases.values()}
    assert len(cities) == 12 and cities.isdisjoint(case[0] for case in benchmark.BENCHMARK_CASES.values())
    assert len(metrics.generate_parametric_cases(count=50)) == 50
    assert metrics.generate_parametric_cases(count=0) == {}
    for case_id, (_, length, size, budget, interests, memory) in cases.items():
        assert metrics.case_split(case_id) == 'parametric'
        assert 2 <= length <= 4 and 1 <= size <= 4 and interests
        assert budget / length / size in (300, 500, 800)
        assert set(memory.get('day_constraints', {})) <= {
            str(benchmark.START + benchmark.timedelta(days=i)) for i in range(length)}
    with pytest.raises(ValueError, match='离线'):
        benchmark.experiment_cases('live', None, True, 1, 42)


def test_snapshot_includes_expanded_tips_and_system_without_executing(tmp_path):
    snapshot = metrics.capture_prompt_snapshot()
    assert snapshot == metrics.capture_prompt_snapshot(benchmark.ROOT)
    assert len(snapshot['prompt_sha256']) == 64 and int(snapshot['prompt_sha256'], 16)
    prompts = snapshot['prompts']
    assert set(prompts) == {'advisor', 'budget', 'itinerary', 'repair_patch', 'repair_full', 'system'}
    assert '旅行顾问' in prompts['advisor'] and 'suggestions' in prompts['budget']
    assert '行程编排师' in prompts['itinerary'] and 'local_tips' in prompts['itinerary']
    assert 'target_dates' in prompts['repair_patch'] and 'total_cost' in prompts['repair_full']
    assert '只返回 JSON' in prompts['system']
    app = tmp_path / 'backend/app'
    app.mkdir(parents=True)
    for name in ('workflow.py', 'providers.py'):
        src = (benchmark.ROOT / 'backend/app' / name).read_text(encoding='utf-8')
        (app / name).write_text(src + '\nraise RuntimeError()\n', encoding='utf-8')
    assert metrics.capture_prompt_snapshot(tmp_path) == snapshot
    for name, text in [('workflow.py', '常规出行建议'), ('providers.py', '只返回 JSON')]:
        path = app / name
        original = path.read_text(encoding='utf-8')
        path.write_text(original.replace(text, '新指令'), encoding='utf-8')
        assert metrics.capture_prompt_snapshot(tmp_path)['prompt_sha256'] != snapshot['prompt_sha256']
        path.write_text(original, encoding='utf-8')


def test_regression_report_detects_tradeoffs_with_flat_overall_rate():
    def report(digest, first, second, cost):
        return dict(prompt_snapshot={'prompt_sha256': digest},
                    summary={'m': dict(pass_at_1=.5, pass_at_3=None, cost_per_1000_valid_cny=cost)},
                    results=[sample_row(model='m', case_id=key, valid=flag)
                             for key, flag in [(FIRST, first), (FIRST, True), (SECOND, second), ('x', False)]])

    old = report('a', False, True, 2)
    new = report('b', True, False, 1)
    diff = metrics.compare_reports(old, new)
    assert diff['prompt_changed'] and diff['unchanged_count'] == 1
    assert diff['model_deltas']['m']['pass_at_1'] == 0
    assert diff['model_deltas']['m']['pass_at_3'] is None
    assert diff['model_deltas']['m']['cost_per_1000_valid_cny'] == -1
    assert diff['improved_cases'] == [dict(model='m', case_id=FIRST, baseline=.5, candidate=1, delta=.5)]
    assert diff['regressed_cases'] == [dict(model='m', case_id=SECOND, baseline=1, candidate=0, delta=-1)]
    markdown = metrics.render_comparison_markdown(diff)
    assert FIRST in markdown and SECOND in markdown
    assert metrics.compare_reports(old, old)['prompt_changed'] is False
    del old['prompt_snapshot']
    assert metrics.compare_reports(old, new)['prompt_changed'] is None


def test_regression_skips_same_id_with_different_generated_request():
    def report(seed, valid):
        return dict(summary={'m': {'pass_at_1': float(valid)}},
                    parametric_cases=metrics.generate_parametric_cases(seed, 1),
                    results=[sample_row(case_id='param-01', model='m', valid=valid)])

    diff = metrics.compare_reports(report(42, True), report(43, False))
    assert diff['changed_case_ids'] == ['param-01']
    assert not diff['regressed_cases'] and not diff['unchanged_count']
    assert '跳过 param-01' in metrics.render_comparison_markdown(diff)


def test_blind_audit_stratified_sample_and_nested_redaction():
    rows = [sample_row(valid=i > 0, error='secret', violation_codes=['DUPLICATE_POI'],
                       plan_summary={'summary': 'blind-test-model 测试 secret DUPLICATE_POI', 'valid': True},
                       plan_detail={'days': [{'activities': [{'title': '书店', 'model': 'secret'}]}]})
            for i in range(50)]
    samples, key = metrics.blind_audit_with_key(rows, sample_size=8)
    assert samples == metrics.export_blind_audit(rows, sample_size=8)
    assert len(samples) == len(key) == len({v['row_index'] for v in key.values()}) == 8
    assert {k['judge_label'] for k in key.values()} == {True, False}
    assert samples[0]['plan_detail']['days'][0]['activities'] == [{'title': '书店'}]
    assert not any(k in json.dumps(samples) for k in (
        'model', 'valid', 'violation_codes', 'error', 'judge_label', 'secret', 'DUPLICATE_POI'))
    assert len(metrics.export_blind_audit(rows)) == 30
    second, _ = metrics.blind_audit_with_key([dict(r, run_id='other') for r in rows], sample_size=8)
    with pytest.raises(ValueError, match='编号'):
        benchmark.evaluate_audit(second, key)


def test_agreement_direction_and_kappa():
    result = metrics.compute_human_agreement([True, True, True, True, False, False],
                                             [True, True, False, False, True, False])
    assert result == dict(total=6, agreed=3, raw_agreement=.5, cohens_kappa=0,
                          tp=2, fp=2, tn=1, fn=1, precision=.5, recall=2/3)
    assert metrics.compute_human_agreement([True, True, False, False],
                                           [True, False, False, False])['cohens_kappa'] == .5
    assert metrics.compute_human_agreement([False], [False])['cohens_kappa'] == 1
    for judge, human in [([], []), ([True], []), ([True], ['false'])]:
        with pytest.raises(ValueError):
            metrics.compute_human_agreement(judge, human)


def run_cli(monkeypatch, options, *args):
    monkeypatch.setattr(benchmark, 'Settings', lambda: options['settings'])
    monkeypatch.setattr(sys, 'argv', [str(SCRIPT), *map(str, args)])
    benchmark.main()


def test_cli_offline_parametric_save_plans_and_evaluate(options, monkeypatch, tmp_path, capsys):
    audit = tmp_path / 'blind.json'
    args = ['--output', options['output'], '--repeats', 1, '--models', 'offline-strong',
            '--parametric', 3, '--save-plans', '--export-audit', audit, '--seed']
    run_cli(monkeypatch, options, *args, 42)
    report = benchmark.read_json(options['output'])
    assert len(benchmark.BENCHMARK_CASES) == 10 and len(report['results']) == 13
    assert report['rubric_version'] == '1.0' and report['prompt_snapshot'] == metrics.capture_prompt_snapshot()
    assert report['seed'] == 42 and len(report['parametric_cases']) == 3
    for row in report['results']:
        assert row['valid'] and row['rubric']['score'] == 95
        assert row['split'] == metrics.case_split(row['case_id'])
        detail = row['plan_detail']
        assert len(detail['days']) == row['plan_summary']['days']
        assert set(detail) == {'summary', 'total_cost', 'days'}
        for day in detail['days']:
            assert set(day) == {'date', 'title', 'activities', 'estimated_cost'}
            assert set(day['activities'][0]) == {'title', 'start', 'end', 'cost', 'source_ids', 'description'}
    assert all(item in report['markdown'] for item in (
        'Pass@3 | Pass^3', 'Rubric 均分', '高效轨迹率', '## Dev 调优集 vs Holdout 留出集',
        '## 过程轨迹 vs 最终结果', report['prompt_snapshot']['prompt_sha256'][:12]))
    samples = benchmark.read_json(audit)
    key = Path(str(audit) + '.key.json')
    assert len(samples) == len(benchmark.read_json(key)) == 13
    assert all('plan_detail' in sample for sample in samples)
    assert all(k not in audit.read_text(encoding='utf-8') for k in ('model', 'valid', 'violation_codes', 'error'))
    capsys.readouterr()
    for item in samples:
        item['human_label'] = True
    samples[0]['human_label'] = False
    benchmark.write_json(audit, samples[::-1])
    run_cli(monkeypatch, options, '--evaluate-audit', audit, '--audit-key', key)
    result = json.loads(capsys.readouterr().out)
    assert result['raw_agreement'] == 12 / 13 and result['fp'] == 1
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, options, *args, 43, '--resume')
    assert '参数题' in capsys.readouterr().err


def test_cli_rescore_legacy_without_model_and_compare(options, monkeypatch, tmp_path, capsys):
    source = tmp_path / 'legacy.json'
    markdown = tmp_path / 'rescored.md'
    audit = tmp_path / 'blind.json'
    rows = [sample_row(valid=i != 2, status='failed' if i == 2 else 'completed',
                       repeat=i, duration_sec=1, input_tokens=10, output_tokens=20, cost_cny=.01)
            for i in range(1, 4)]
    benchmark.write_json(source, dict(mode='live', results=rows, summary={rows[0]['model']: {'pass_at_1': 2/3}}))
    original = source.read_bytes()
    monkeypatch.setattr(benchmark, 'run_model_benchmark', Mock(side_effect=AssertionError('禁止重跑')))
    run_cli(monkeypatch, options, '--rescore', source, '--compare-baseline', source,
            '--markdown', markdown, '--output', options['output'], '--export-audit', audit)
    assert source.read_bytes() == original
    report = benchmark.read_json(options['output'])
    assert report['prompt_snapshot']['prompt_sha256'] is None and report['rubric_version'] == '1.0'
    assert all(r['split'] == 'dev' and 'rubric' in r and 'plan_detail' not in r for r in report['results'])
    summary = report['summary'][rows[0]['model']]
    assert summary['pass_at_3'] == 1 and summary['pass_3'] == 0
    assert summary['avg_rubric_score'] == 200 / 3 and summary['veto_rate'] == 1 / 3
    assert markdown.read_text(encoding='utf-8') == report['markdown']
    assert '提示词回归对比' in capsys.readouterr().out
    assert len(benchmark.read_json(audit)) == 3 and Path(str(audit) + '.key.json').exists()
    assert not options['output'].with_suffix('.jsonl').exists()
    assert benchmark.rescore_report(report) == report
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, options, '--rescore', source, '--export-audit', options['settings'].database_path)
    with pytest.raises(SystemExit):
        run_cli(monkeypatch, options, '--rescore', source, '--export-audit', source)
    assert source.read_bytes() == original
