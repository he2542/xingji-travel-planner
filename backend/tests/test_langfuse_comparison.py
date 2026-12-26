import importlib.util
import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from app.config import Settings
from app.providers import Providers


SCRIPT = Path(__file__).resolve().parents[2] / 'scripts/run_langfuse_comparison.py'
spec = importlib.util.spec_from_file_location('run_langfuse_comparison', SCRIPT)
comparison = importlib.util.module_from_spec(spec)
spec.loader.exec_module(comparison)
pytestmark = pytest.mark.asyncio
SECRETS = ('model-private-key', 'search-private-key', 'pk-comparison-test', 'sk-comparison-test')


@pytest.fixture
def options(tmp_path, monkeypatch):
    async def deny_network(*args, **kwargs):
        pytest.fail('离线测试禁止访问真实网络')

    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', deny_network)
    db = tmp_path / 'business.sqlite3'
    db.write_bytes(b'unchanged')
    settings = Settings(database_path=str(db), openai_api_key=SECRETS[0], bocha_api_key=SECRETS[1],
                        langfuse_enabled=True, langfuse_public_key=SECRETS[2], langfuse_secret_key=SECRETS[3])
    yield dict(settings=settings, output=tmp_path / 'report.json', db_dir=tmp_path / 'dbs')
    assert db.read_bytes() == b'unchanged'


@pytest.mark.parametrize('confirmation', [{}, {'confirm_paid': False}, {'confirm_paid': 1}])
async def test_paid_gate(options, confirmation):
    with pytest.raises(ValueError, match='真实模型对照需显式传入 --confirm-paid 确认预算后执行'):
        await comparison.run_verifier_comparison(mode='live', **options, **confirmation)
    assert not options['db_dir'].exists()


@pytest.mark.parametrize('field', ['output', 'db_dir'])
async def test_business_db_protected(options, field):
    options[field] = Path(options['settings'].database_path)
    with pytest.raises(ValueError, match='业务数据库'):
        await comparison.run_verifier_comparison(**options)


async def test_paired_offline_verdicts(options):
    report = await comparison.run_verifier_comparison(mode='offline', run_id='-'.join(SECRETS), **options)
    v1, v2 = report['summary']['v1'], report['summary']['v2']
    assert v1['total_cases'] == v2['total_cases'] == 6
    assert v1['self_reported_valid_rate'] == v2['self_reported_valid_rate'] == 1
    assert v1['independent_valid_rate'] == 2 / 6
    assert v2['independent_valid_rate'] == 1.0
    assert v2['deterministic_fixed_count'] >= 2
    assert v2['patch_repair_used_count'] >= 1
    rows = {(r['case_id'], r['variant']): r for r in report['results']}
    assert len(rows) == len(report['results']) == 12
    for case in ('hangzhou-2d-standard', 'chongqing-3d-group'):
        old, new = rows[case, 'v1'], rows[case, 'v2']
        assert old['repair_triggered'] and new['repair_triggered'] is False
        assert new['deterministic_fixed'] and new['repair_duration_sec'] == 0
        assert old['model_calls'] == new['model_calls'] + 1
    for case, code in {
        'chengdu-3d-indoor': 'MEMORY_CONSTRAINT_VIOLATION',
        'beijing-3d-tight': 'DUPLICATE_POI',
        'xian-3d-history': 'SOURCE_PRICE_CONFLICT',
        'suzhou-2d-avoid-climb': 'MEMORY_CONSTRAINT_VIOLATION',
    }.items():
        old, new = rows[case, 'v1'], rows[case, 'v2']
        assert old['independent_violation_codes'] == [code]
        assert not old['repair_triggered']
        assert new['patch_repair_used'] and new['independent_violation_codes'] == []
    for summary in (v1, v2):
        assert summary['total_input_tokens'] == 100 * summary['total_model_calls']
        assert summary['total_output_tokens'] == 50 * summary['total_model_calls']
        assert summary['total_duration_sec'] >= summary['repair_duration_sec'] >= 0

    raw = options['output'].read_text(encoding='utf-8')
    assert json.loads(raw) == report
    markdown = comparison.render_markdown(report)
    assert markdown == report['markdown']
    assert '| 指标 | V1 | V2 |' in markdown
    assert '| 独立裁判通过率 | 33.3% | 100.0% |' in markdown
    assert '[REDACTED]' in raw
    assert all(secret not in raw + markdown for secret in SECRETS)


async def test_langfuse_tags_and_scores(options, monkeypatch):
    client = Mock()
    client.start_as_current_observation.return_value = nullcontext(Mock())
    propagate = Mock(return_value=nullcontext())
    monkeypatch.setattr('langfuse.Langfuse', Mock(return_value=client))
    monkeypatch.setattr('langfuse.propagate_attributes', propagate)
    await comparison.run_verifier_comparison(**options, limit=2, run_id='paired', enable_langfuse=True)
    tags = [set(call.kwargs['tags']) for call in propagate.call_args_list]
    assert len(tags) == 4
    for case in ('chengdu-3d-indoor', 'hangzhou-2d-standard'):
        for variant in ('v1', 'v2'):
            assert any({'exp:paired', f'case:{case}', f'variant:{variant}'} <= trace for trace in tags)
    scores = {(call.kwargs['name'], call.kwargs['value']) for call in client.score_current_trace.call_args_list}
    assert {('deterministic_fixed', 1), ('patch_repair_used', 1)} <= scores
    client.shutdown.assert_called_once()


async def test_only_evidence_is_reused(options):
    provider = Providers(options['settings'], False, Mock())
    try:
        snapshot = {'sources': [], 'search_cache': {'同题': []}, 'weather_cache': {
            '成都|2026-12-28|2026-12-28': {'days': [], 'source_ids': []}},
            'stats': {'calls': 4, 'input_tokens': 400, 'searches': 1}}
        comparison.reuse_evidence(provider, snapshot)
        assert await provider.search('advisor', '同题') == []
        assert await provider.search('advisor', '不同措辞') == []
        assert await provider.weather('成都', comparison.START, comparison.START) == {'days': [], 'source_ids': []}
        missing = await provider.weather('北京', comparison.START, comparison.START)
        assert missing['days'] == [] and missing['warnings']
        assert provider.calls == provider.input_tokens == provider.searches == 0
    finally:
        await provider.close()
