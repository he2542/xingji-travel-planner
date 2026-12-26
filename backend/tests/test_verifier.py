import json
from contextlib import nullcontext
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.config import Settings
from app.models import Activity, DayPlan, PlanResult, Source, TaskMemory, TravelRequest, validate_plan
from app.observability import Observability
from app.storage import Store
from app.verifier import (PlanPatch, apply_plan_patch, deterministic_fix, format_violations,
                          select_patch_dates, verify_plan)
from app.workflow import Workflow


@pytest.fixture
def trip():
    return TravelRequest(destination='成都', start_date='2026-12-10', end_date='2026-12-11')


@pytest.fixture
def plan(trip):
    return PlanResult(summary='成都两日游', total_cost=0, days=[
        DayPlan(date=date, title=title, estimated_cost=0, activities=[
            Activity(title=title, start='09:00', end='11:00', cost=0)
        ])
        for date, title in [(trip.start_date, '人民公园'), (trip.end_date, '宽窄巷子慢逛')]
    ])


@pytest.fixture
def source():
    return Source(id='s1', title='景区公告', url='https://example.com/ticket',
                  fetched_at='2026-12-01', snippet='门票：110元')


def test_base_rules_preserve_messages_and_order(plan, trip):
    trip.budget_total = 0.35
    day = plan.days[0]
    plan.days.pop()
    day.activities[0].cost = 0.1
    day.activities.append(Activity(title='午餐', start='10:00', end='12:00',
                                   cost=0.2, source_ids=['unknown']))
    day.estimated_cost = 0.35
    plan.total_cost = 0.4
    issues = verify_plan(plan, trip, [])
    assert [(v.code, v.path, v.repair_strategy) for v in issues] == [
        ('DATE_COVERAGE', 'days', 'llm_patch'),
        ('TIME_OVERLAP', 'days[0].activities[1]', 'llm_patch'),
        ('UNKNOWN_SOURCE', 'days[0].activities[1]', 'llm_patch'),
        ('DAY_COST_MISMATCH', 'days[0].estimated_cost', 'deterministic'),
        ('TOTAL_COST_MISMATCH', 'total_cost', 'deterministic'),
        ('BUDGET_EXCEEDED', 'total_cost', 'llm_patch'),
    ]
    assert all(v.severity == 'error' for v in issues)
    assert verify_plan(plan, trip, [], v2_rules=False) == issues
    assert (issues[1].day_index, issues[1].activity_index) == (0, 1)
    assert issues[2].actual == ['unknown']
    assert (issues[3].expected, issues[3].actual) == (0.3, 0.35)
    assert validate_plan(plan, trip, []) == format_violations(issues) == [
        '行程须完整、按顺序覆盖每个旅行日期',
        '2026-12-10 活动时间重叠或结束早于开始',
        '活动引用了不存在的来源',
        '2026-12-10 费用加总不一致：活动之和 ¥0.3 ≠ 填报 estimated_cost ¥0.35（差额 -0.05）',
        '总费用加总不一致：每日之和 ¥0.35 ≠ 填报 total_cost ¥0.4（差额 -0.05）',
        '总费用 ¥0.4 超过用户预算 ¥0.35（超出 ¥0.05）',
    ]


def test_two_cent_tolerance(plan, trip):
    plan.days[0].estimated_cost = 0.02
    plan.total_cost = 0.04
    trip.budget_total = 0.04
    assert validate_plan(plan, trip, []) == []
    assert deterministic_fix(plan) == (plan, [])


def test_only_error_messages_are_deduplicated(plan, trip):
    for day in plan.days:
        day.activities[0].source_ids = ['unknown']
    plan.days[0].activities[0].end = '09:00'
    time, first, second = verify_plan(plan, trip, [])
    assert time.code == 'TIME_OVERLAP'
    assert first.path != second.path
    warning = time.model_copy(update={'severity': 'warning'})
    assert format_violations([warning, first, second]) == ['活动引用了不存在的来源']


def test_search_coverage(plan, trip, source):
    assert not verify_plan(plan, trip, [source])
    trip.mode = 'live'
    weather = source.model_copy(update={'id': 'w', 'kind': 'weather'})
    assert not verify_plan(plan, trip, [])
    assert not verify_plan(plan, trip, [weather])
    issue, = verify_plan(plan, trip, [source])
    assert (issue.code, issue.repair_strategy) == ('EMPTY_SOURCES', 'llm_patch')
    plan.days[0].activities[0].source_ids = ['w']
    assert verify_plan(plan, trip, [weather, source]) == [issue]
    plan.days[1].activities[0].source_ids = ['s1']
    assert not verify_plan(plan, trip, [weather, source])


def test_live_demo_exemption_requires_all_titles(plan, trip, source):
    trip.mode = 'live'
    plan.days[0].activities[0].title = '慢行（演示）'
    assert verify_plan(plan, trip, [source])[0].code == 'EMPTY_SOURCES'
    plan.days[1].activities[0].title = '慢行（演示）'
    assert not verify_plan(plan, trip, [source])


@pytest.mark.parametrize('rule', ['不要户外', '避开户外', '安排室内', '不要安排户外活动，安排室内体验'])
def test_second_day_indoor_only(plan, trip, rule):
    memory = TaskMemory(day_constraints={'2026-12-11': [rule]})
    issue, = verify_plan(plan, trip, [], memory)
    assert issue.code == 'MEMORY_CONSTRAINT_VIOLATION'
    assert (issue.day_index, issue.activity_index, issue.repair_strategy) == (1, 0, 'llm_patch')
    assert '2026-12-11' in issue.message and '宽窄巷子慢逛' in issue.message
    assert validate_plan(plan, trip, [], memory) == [issue.message]
    activity = plan.days[1].activities[0]
    activity.title = '成都博物馆室内参观'
    activity.description = '位于天府广场附近'
    assert not verify_plan(plan, trip, [], memory)


def test_negative_indoor_request_allows_outdoors(plan, trip):
    memory = TaskMemory(day_constraints={'2026-12-11': ['不要安排室内活动']})
    assert not verify_plan(plan, trip, [], memory)


@pytest.mark.parametrize('text, blocked', [
    ('青城山爬山', True), ('避开爬山选择索道', False), ('不含爬山', False),
    ('远离爬山路线', False), ('上午避开爬山，下午爬山', True),
])
def test_avoid_preferences(plan, trip, text, blocked):
    memory = TaskMemory(avoid_preferences=['', '山', ' 爬山 '])
    plan.days[1].activities[0].description = text
    codes = [v.code for v in verify_plan(plan, trip, [], memory)]
    assert codes == (['MEMORY_CONSTRAINT_VIOLATION'] if blocked else [])


@pytest.mark.parametrize('first, second', [
    ('故宫博物院', '故宫博物院'), ('参观故宫博物院', '故宫 博物院游览'), ('宽窄巷子', '宽窄巷子慢逛'),
])
def test_duplicate_poi(plan, trip, first, second):
    plan.days[0].activities[0].title = first
    plan.days[1].activities[0].title = second
    issue, = verify_plan(plan, trip, [])
    assert (issue.code, issue.path) == ('DUPLICATE_POI', 'days[1].activities[0]')
    assert issue.repair_strategy == 'llm_patch'
    assert '2026-12-10' in issue.message and '2026-12-11' in issue.message


@pytest.mark.parametrize('title', ['晚餐与休息', '入住酒店', '高铁站接送', '自由活动', '城市漫步（演示）'])
def test_routine_entries_can_repeat(plan, trip, title):
    for day in plan.days:
        day.activities[0].title = title
    assert not verify_plan(plan, trip, [])


@pytest.mark.parametrize('claim', ['免费参观', '免票', '门票0元'])
def test_price_conflict_requires_cited_paid_ticket(plan, trip, source, claim):
    activity = plan.days[0].activities[0]
    activity.description = claim
    assert not verify_plan(plan, trip, [source])
    activity.source_ids = [source.id]
    issue, = verify_plan(plan, trip, [source])
    assert (issue.code, issue.repair_strategy) == ('SOURCE_PRICE_CONFLICT', 'llm_patch')
    assert '110' in issue.message and source.id in issue.message
    source.snippet = '免费开放，原门票：110元'
    assert not verify_plan(plan, trip, [source])
    source.snippet = '票价 ￥110'
    for description in ('票价110元', '非免费参观'):
        activity.description = description
        assert not verify_plan(plan, trip, [source])
    activity.description = claim
    activity.cost = plan.days[0].estimated_cost = plan.total_cost = 110
    assert not verify_plan(plan, trip, [source])


async def test_validate_evaluator_output(plan, trip, source):
    store, client, span = Mock(), Mock(), Mock()
    store.get_memory.return_value = TaskMemory(day_constraints={'2026-12-11': ['不要户外']})
    client.start_as_current_observation.return_value = nullcontext(span)
    trip.mode = 'live'
    workflow = Workflow('test', trip, store, Settings(_env_file=None), observability=Observability(client))
    workflow.providers.sources = [source]
    for day in plan.days:
        day.activities[0].source_ids = ['missing']
    try:
        state = {'result': plan.model_dump(mode='json'), 'checks': 1}
        update = await workflow.node('validate', workflow.validate, state)
    finally:
        await workflow.providers.client.aclose()

    output = update['outputs']['validate']
    assert update['checks'] == 2
    assert output['summary'] == '发现需要修订的问题'
    assert output['errors'] == update['errors'] == validate_plan(plan, trip, [source], workflow.memory)
    assert output['violations'] == update['violations']
    assert [v['code'] for v in output['violations']] == [
        'UNKNOWN_SOURCE', 'UNKNOWN_SOURCE', 'EMPTY_SOURCES', 'MEMORY_CONSTRAINT_VIOLATION',
    ]
    assert output['violation_codes'] == ['EMPTY_SOURCES', 'MEMORY_CONSTRAINT_VIOLATION', 'UNKNOWN_SOURCE']
    fields = client.start_as_current_observation.call_args.kwargs
    assert (fields['name'], fields['as_type']) == ('node:validate', 'evaluator')
    assert span.update.call_args.kwargs['output'] == output


def test_deterministic_fix_is_pure_and_idempotent(plan):
    day = plan.days[0]
    day.activities[0].source_ids = ['s2', '', 's1', '  ', 's2']
    day.activities[0].cost = 0.1
    day.activities.append(Activity(title='午餐', start='12:00', end='13:00', cost=0.2))
    original = plan.model_copy(deep=True)
    fixed, fixes = deterministic_fix(plan)
    assert plan == original
    assert fixed.days[0].activities[0].source_ids == ['s2', 's1']
    assert fixed.days[0].estimated_cost == fixed.total_cost == 0.3
    assert fixes == [
        {'code': 'DUPLICATE_SOURCE_ID', 'path': 'days[0].activities[0].source_ids',
         'before': ['s2', '', 's1', '  ', 's2'], 'after': ['s2', 's1']},
        {'code': 'DAY_COST_MISMATCH', 'path': 'days[0].estimated_cost', 'before': 0, 'after': 0.3},
        {'code': 'TOTAL_COST_MISMATCH', 'path': 'total_cost', 'before': 0, 'after': 0.3},
    ]
    assert deterministic_fix(fixed) == (fixed, [])


def test_v1_skips_extended_rules(plan, trip, source):
    trip.mode = 'live'
    memory = TaskMemory(avoid_preferences=['公园'])
    plan.days[1].activities[0].title = '人民公园'
    issues = verify_plan(plan, trip, [source], memory)
    assert {v.code for v in issues} == {'EMPTY_SOURCES', 'DUPLICATE_POI', 'MEMORY_CONSTRAINT_VIOLATION'}
    assert not verify_plan(plan, trip, [source], memory, v2_rules=False)
    activity = plan.days[0].activities[0]
    activity.description, activity.source_ids = '免费参观', [source.id]
    assert any(v.code == 'SOURCE_PRICE_CONFLICT' for v in verify_plan(plan, trip, [source]))
    assert not verify_plan(plan, trip, [source], memory, v2_rules=False)


def test_patch_restricts_dates_and_optional_fields(plan):
    first, second = plan.days
    allowed = {str(second.date)}
    extra = second.model_copy(deep=True)
    extra.date += timedelta(days=1)
    with pytest.raises(ValueError, match='范围'):
        apply_plan_patch(plan, PlanPatch(days=[extra]), allowed)
    with pytest.raises(ValueError, match='目标日期'):
        apply_plan_patch(plan, PlanPatch(days=[first]), allowed)
    with pytest.raises(ValueError, match='重复'):
        apply_plan_patch(plan, PlanPatch(days=[second, second]), allowed)
    plan.warnings, plan.local_tips = ['旧告警'], ['旧建议']
    # 模型若顺手多吐了未出错日期，应忽略非目标日期并确保原日期逐字段零改动。
    touched_first = first.model_copy(deep=True)
    touched_first.title = '被模型误改的第一天'
    patched_second = second.model_copy(deep=True)
    patched_second.activities[0].cost = 30
    patch = PlanPatch(days=[touched_first, patched_second], summary='新简介', warnings=[])
    merged = apply_plan_patch(plan, patch, allowed)
    assert merged.days[0] == first
    assert merged.total_cost == merged.days[1].estimated_cost == 30
    assert merged.summary == '新简介' and merged.warnings == [] and merged.local_tips == ['旧建议']
    assert plan.warnings == ['旧告警'] and plan.total_cost == patched_second.estimated_cost == 0


@pytest.fixture
def live_plan(plan, trip, source):
    trip.mode = 'live'
    plan.days[0].activities[0].source_ids = [source.id]
    return plan


@pytest.fixture
def three_days(live_plan, trip):
    trip.end_date += timedelta(days=1)
    live_plan.days.append(DayPlan(date=trip.end_date, title='古迹', estimated_cost=0, activities=[
        Activity(title='武侯祠', start='10:00', end='11:00', cost=0)]))
    live_plan.summary = '成都三日游'
    return live_plan


def test_patch_dates_prioritize_local_errors_and_require_coverage(three_days, trip, source):
    plan = three_days
    plan.days[0].activities[0].source_ids = []
    for day, cost in zip(plan.days, [10, 50, 30]):
        day.activities[0].cost = day.estimated_cost = cost
    plan.total_cost, trip.budget_total = 90, 80
    errors = verify_plan(plan, trip, [source])
    assert [v.code for v in errors] == ['BUDGET_EXCEEDED', 'EMPTY_SOURCES']
    for issue in errors:
        assert select_patch_dates(plan, [issue]) == ['2026-12-11', '2026-12-12']
    plan.days[0].activities[0].end = '09:00'
    plan.days[0].activities[0].source_ids = ['missing']
    assert select_patch_dates(plan, verify_plan(plan, trip, [source])) == ['2026-12-10']
    plan.days.pop()
    assert select_patch_dates(plan, verify_plan(plan, trip, [source])) is None


@pytest.fixture
def run_live(tmp_path, monkeypatch, trip, source):
    settings = Settings(database_path=str(tmp_path / 'repair.sqlite3'), openai_api_key='offline-key',
                        openai_base_url='https://model.test/v1')
    store = Store(settings.database_path)

    async def run(draft, revision, *, memory=None, v2=True):
        client = Mock()
        client.start_as_current_observation.return_value = nullcontext(Mock())
        propagate = Mock(return_value=nullcontext())
        monkeypatch.setattr('langfuse.propagate_attributes', propagate)
        task = store.create(trip, f'verifier-{v2}', 10)
        flow = Workflow(task.id, trip, store, settings, observability=Observability(client),
                        enable_v2_verifier=v2, trace_tags=['case:offline'])
        if memory:
            flow.memory = memory
        flow.providers.sources = [source]
        flow.providers.weather = AsyncMock(return_value={'days': []})
        # 仅替换 HTTP 响应，保留模型请求计数、结构校验和检查点写入。
        note = '{"summary":"完成"}'
        replies = [note, note, draft.model_dump_json(), revision.model_dump_json()]
        post = AsyncMock(side_effect=[
            httpx.Response(200, json={'choices': [{'message': {'content': content}}]})
            for content in replies])
        flow.providers.client.post = post
        await flow.run()
        assert propagate.call_args.kwargs['tags'] == [
            'mode:live', f'memory:v{flow.memory.version}', 'verifier:v2' if v2 else 'verifier:v1', 'case:offline']
        scores = {c.kwargs['name']: c.kwargs for c in client.score_current_trace.call_args_list}
        contexts = [json.loads(c.kwargs['json']['messages'][1]['content']) for c in post.await_args_list]
        return flow, store.get(task.id), scores, contexts

    return run


async def test_90_yuan_error_skips_one_model_call_only_in_v2(live_plan, run_live):
    day = live_plan.days[0]
    day.activities[0].cost = day.estimated_cost = live_plan.total_cost = 120
    draft = live_plan.model_copy(update={'total_cost': 210})
    v1, baseline, old_scores, old_contexts = await run_live(draft, live_plan, v2=False)
    v2, saved, scores, contexts = await run_live(draft, live_plan)
    assert baseline.status == saved.status == 'completed'
    assert v1.attempts['repair'] == 1 and 'repair' not in v2.attempts
    assert old_contexts[-1]['plan']['total_cost'] == 210
    assert old_scores['repair_triggered']['value'] == 1 and old_scores['deterministic_fixed']['value'] == 0
    assert baseline.stats['model_calls'] == len(old_contexts) == 4
    assert saved.stats['model_calls'] == len(contexts) == 3
    assert saved.result == baseline.result == live_plan
    assert v2.store.get_checkpoint(v2.task_id)['state']['result']['total_cost'] == 120
    assert saved.nodes['validate']['output']['auto_fixes'] == v2.deterministic_fixes == [
        {'code': 'TOTAL_COST_MISMATCH', 'path': 'total_cost', 'before': 210, 'after': 120}]
    assert scores['deterministic_fixed'] == dict(name='deterministic_fixed', value=1, data_type='BOOLEAN',
                                                 metadata={'fix_count': 1})
    assert scores['repair_triggered']['value'] == 0 and 'patch_repair_used' not in scores


async def test_underreported_cost_exposes_real_budget_error(live_plan, trip, run_live):
    trip.budget_total = 100
    draft = live_plan.model_copy(deep=True)
    draft.days[0].activities[0].cost = 150
    draft.days[0].estimated_cost = draft.total_cost = 60
    live_plan.days[0].activities[0].cost = 80
    flow, saved, scores, contexts = await run_live(draft, live_plan)
    assert flow.attempts['repair'] == 1 and not flow.patch_repair_used
    assert contexts[-1]['plan']['total_cost'] == 150
    assert len(contexts[-1]['errors']) == 1 and '超过用户预算' in contexts[-1]['errors'][0]
    assert scores['repair_triggered']['value'] == 1 and scores['patch_repair_used']['value'] == 0
    assert saved.status == 'completed' and saved.result.total_cost == saved.result.days[0].estimated_cost == 80


async def test_patch_only_sends_and_replaces_second_day(three_days, run_live):
    memory = TaskMemory(version=1, day_constraints={'2026-12-11': ['只去室内']})
    three_days.warnings = ['初稿无法满足室内要求']
    replacement = three_days.days[1].model_copy(deep=True)
    replacement.activities[0].title = '成都博物馆'
    replacement.activities[0].cost = replacement.estimated_cost = 20
    patch = PlanPatch(days=[replacement], warnings=[])
    flow, saved, scores, contexts = await run_live(three_days, patch, memory=memory)
    assert saved.status == 'completed' and saved.result.warnings == []
    assert flow.patch_repair_used and not flow.repair_rolled_back
    context = contexts[-1]
    assert 'plan' not in context and context['target_dates'] == ['2026-12-11']
    assert context['target_days'] == [three_days.days[1].model_dump(mode='json')]
    assert context['preserved_days'] == [
        dict(date=str(day.date), title=day.title, estimated_cost=day.estimated_cost,
             activity_titles=[a.title for a in day.activities]) for day in three_days.days[::2]]
    assert context['constraints']['memory']['day_constraints'] == memory.day_constraints
    assert context['sources'] == [{'id': 's1', 'title': '景区公告', 'kind': 'search'}]
    assert [v['code'] for v in context['violations']] == ['MEMORY_CONSTRAINT_VIOLATION']
    assert saved.result.days == [three_days.days[0], replacement, three_days.days[2]]
    assert saved.result.total_cost == 20 and saved.nodes['validate']['output']['violations'] == []
    assert scores['patch_repair_used'] == dict(name='patch_repair_used', value=1, data_type='BOOLEAN')


@pytest.mark.parametrize('local', [True, False])
async def test_worse_repair_rolls_back(three_days, run_live, local):
    draft = three_days
    if local:
        draft.days[1].activities[0].end = '09:00'
        revision = PlanPatch(days=[draft.days[1].model_copy(deep=True)])
    else:
        revision = draft.model_copy(deep=True)
        draft.days.pop()
    # 两条同文案的未知引用仍是两处错误。
    day = revision.days[0]
    day.activities[0].end = '11:00'
    day.activities[0].source_ids = ['missing']
    day.activities.append(Activity(title='午餐', start='12:00', end='13:00', cost=0, source_ids=['missing']))
    flow, saved, scores, _ = await run_live(draft, revision)
    assert saved.status == 'failed' and flow.repair_rolled_back
    assert flow.patch_repair_used is local and scores['patch_repair_used']['value'] == int(local)
    assert saved.nodes['repair']['output']['rolled_back'] is True
    assert flow.store.get_checkpoint(flow.task_id)['state']['result'] == draft.model_dump(mode='json')
    assert saved.nodes['validate']['output']['violation_codes'] == ['TIME_OVERLAP' if local else 'DATE_COVERAGE']
