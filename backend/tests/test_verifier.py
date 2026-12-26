from contextlib import nullcontext
from unittest.mock import Mock

import pytest

from app.config import Settings
from app.models import Activity, DayPlan, PlanResult, Source, TaskMemory, TravelRequest, validate_plan
from app.observability import Observability
from app.verifier import format_violations, verify_plan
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
