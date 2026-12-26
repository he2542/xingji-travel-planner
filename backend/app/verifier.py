import re
from datetime import timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from .models import Activity, DayPlan, PlanResult, Source, TaskMemory, TravelRequest


_COST_TOLERANCE = Decimal('0.02')


class PlanPatch(BaseModel):
    days: list[DayPlan] = Field(min_length=1)
    summary: str | None = None
    local_tips: list[str] | None = None
    warnings: list[str] | None = None


class Violation(BaseModel):
    code: str
    severity: Literal['error', 'warning'] = 'error'
    path: str
    message: str
    repair_strategy: Literal['deterministic', 'llm_patch', 'manual']
    day_index: int | None = None
    activity_index: int | None = None
    expected: Any = None
    actual: Any = None


def format_violations(violations: list[Violation]) -> list[str]:
    return list(dict.fromkeys(v.message for v in violations if v.severity == 'error'))


def _day_cost(day: DayPlan) -> Decimal:
    return sum((Decimal(str(a.cost)) for a in day.activities), Decimal(0))


def _total_cost(plan: PlanResult) -> Decimal:
    return sum((Decimal(str(d.estimated_cost)) for d in plan.days), Decimal(0))


def deterministic_fix(plan: PlanResult) -> tuple[PlanResult, list[dict]]:
    fixed = plan.model_copy(deep=True)
    fixes = []
    for i, day in enumerate(fixed.days):
        for j, activity in enumerate(day.activities):
            ids = list(dict.fromkeys(s.strip() for s in activity.source_ids if s.strip()))
            if ids != activity.source_ids:
                fixes.append({'code': 'DUPLICATE_SOURCE_ID', 'path': f'days[{i}].activities[{j}].source_ids',
                              'before': activity.source_ids, 'after': ids})
                activity.source_ids = ids
        actual = _day_cost(day)
        if abs(actual - Decimal(str(day.estimated_cost))) > _COST_TOLERANCE:
            fixes.append({'code': 'DAY_COST_MISMATCH', 'path': f'days[{i}].estimated_cost',
                          'before': day.estimated_cost, 'after': float(actual)})
            day.estimated_cost = float(actual)

    # 先修正每日小计，再按修正后的值核算总额。
    total = _total_cost(fixed)
    if abs(total - Decimal(str(fixed.total_cost))) > _COST_TOLERANCE:
        fixes.append({'code': 'TOTAL_COST_MISMATCH', 'path': 'total_cost',
                      'before': fixed.total_cost, 'after': float(total)})
        fixed.total_cost = float(total)
    return fixed, fixes


def select_patch_dates(plan: PlanResult, violations: list[Violation]) -> list[str] | None:
    errors = [v for v in violations if v.severity == 'error']
    if any(v.code == 'DATE_COVERAGE' for v in errors):
        return None
    indices = {v.day_index for v in errors if v.day_index is not None}
    if errors and not indices and all(v.code in {'BUDGET_EXCEEDED', 'EMPTY_SOURCES'} for v in errors):
        indices = set(sorted(range(len(plan.days)), key=lambda i: -plan.days[i].estimated_cost)[:2])
    return [str(day.date) for i, day in enumerate(plan.days) if i in indices]


def apply_plan_patch(plan: PlanResult, patch: PlanPatch, allowed_dates: set[str]) -> PlanResult:
    replacements = {}
    original_dates = {str(day.date) for day in plan.days}
    for day in patch.days:
        date = str(day.date)
        if date not in original_dates:
            raise ValueError(f'补丁日期超出允许范围：{date}')
        if date not in allowed_dates:
            # 模型常习惯性回吐整份多日行程，程序层忽略非目标日期以保证未出错日期零改动。
            continue
        if date in replacements:
            raise ValueError(f'补丁日期重复：{date}')
        replacements[date] = day
    if not replacements:
        raise ValueError('补丁未包含任何允许修订的目标日期')

    # 合并时沿用原行程顺序，深拷贝由 deterministic_fix 统一执行。
    merged = plan.model_copy()
    merged.days = [replacements.get(str(day.date), day) for day in plan.days]
    for field in ('summary', 'local_tips', 'warnings'):
        value = getattr(patch, field)
        if value is not None:
            setattr(merged, field, value)
    fixed, _ = deterministic_fix(merged)
    return fixed


def _issue(code: str, path: str, message: str, **details) -> Violation:
    arithmetic = code in {'DAY_COST_MISMATCH', 'TOTAL_COST_MISMATCH'}
    return Violation(code=code, path=path, message=message,
                     repair_strategy='deterministic' if arithmetic else 'llm_patch', **details)


def _position(i: int, j: int) -> dict:
    return dict(path=f'days[{i}].activities[{j}]', day_index=i, activity_index=j)


def _dates(plan: PlanResult, request: TravelRequest):
    count = (request.end_date - request.start_date).days + 1
    expected = [request.start_date + timedelta(days=i) for i in range(count)]
    actual = [day.date for day in plan.days]
    if actual != expected:
        yield _issue('DATE_COVERAGE', 'days', '行程须完整、按顺序覆盖每个旅行日期',
                     expected=expected, actual=actual)


def _days(plan: PlanResult, known: dict[str, Source]):
    for i, day in enumerate(plan.days):
        last = '00:00'
        for j, a in enumerate(day.activities):
            if a.start >= a.end or a.start < last:
                yield _issue('TIME_OVERLAP', message=f'{day.date} 活动时间重叠或结束早于开始',
                             actual=[a.start, a.end], **_position(i, j))
            last = max(last, a.end)
            unknown = set(a.source_ids) - known.keys()
            if unknown:
                yield _issue('UNKNOWN_SOURCE', message='活动引用了不存在的来源',
                             actual=sorted(unknown), **_position(i, j))

        actual = _day_cost(day)
        diff = actual - Decimal(str(day.estimated_cost))
        if abs(diff) > _COST_TOLERANCE:
            yield _issue('DAY_COST_MISMATCH', f'days[{i}].estimated_cost',
                         f'{day.date} 费用加总不一致：活动之和 ¥{actual:g} ≠ 填报 estimated_cost '
                         f'¥{day.estimated_cost:g}（差额 {diff:+g}）',
                         day_index=i, expected=float(actual), actual=day.estimated_cost)


def _totals(plan: PlanResult, request: TravelRequest):
    actual_total = _total_cost(plan)
    reported = Decimal(str(plan.total_cost))
    diff = actual_total - reported
    if abs(diff) > _COST_TOLERANCE:
        yield _issue('TOTAL_COST_MISMATCH', 'total_cost',
                     f'总费用加总不一致：每日之和 ¥{actual_total:g} ≠ 填报 total_cost '
                     f'¥{plan.total_cost:g}（差额 {diff:+g}）',
                     expected=float(actual_total), actual=plan.total_cost)
    over = reported - Decimal(str(request.budget_total))
    if over > 0:
        yield _issue('BUDGET_EXCEEDED', 'total_cost',
                     f'总费用 ¥{plan.total_cost:g} 超过用户预算 ¥{request.budget_total:g}（超出 ¥{over:g}）',
                     expected=request.budget_total, actual=plan.total_cost)


def _coverage(plan: PlanResult, sources: list[Source]):
    search = {s.id for s in sources if s.kind == 'search'}
    if not search:
        return
    activities = [a for d in plan.days for a in d.activities]
    if all('（演示）' in a.title for a in activities):
        return
    if not any(search.intersection(a.source_ids) for a in activities):
        yield _issue('EMPTY_SOURCES', 'days', '行程中没有活动引用已知搜索来源',
                     expected=sorted(search), actual=[])


_NO_OUTDOOR = re.compile(r'(?:不要|不|别|避免|避开|禁止|取消|不想)(?:安排|去|参加)?(?:户外|室外)')
_WANT_INDOOR = re.compile(r'(?:^|只选|仅限|改为|改成|优先|只去|安排)室内')
_OUTDOOR = re.compile(r'户外|徒步|爬|登山|露营|骑行|公园|漫步|慢逛|巷子|古街|广场|湖畔|踏青|室外')
_INDOOR = re.compile(r'室内|博物[馆院]|美术馆|科技馆|纪念馆|图书馆|展览馆|商场|书店|茶馆|影院|剧场|温泉馆')
_NEGATION = re.compile(r'(?:避开|避免|不含|远离|无需|取消|不要|不想|不|非|别|禁止)(?:安排|参加|去|包含|是)?[ \t]*$')


def _affirmed(pattern: re.Pattern, text: str) -> bool:
    # 逐次判断，避免前一次否定掩盖后面的实际安排。
    return any(not _NEGATION.search(text[:m.start()]) for m in pattern.finditer(text))


def _memory(plan: PlanResult, memory: TaskMemory):
    avoid = {word.strip(): re.compile(re.escape(word.strip()))
             for word in memory.avoid_preferences if len(word.strip()) >= 2}
    for i, day in enumerate(plan.days):
        rules = memory.day_constraints.get(str(day.date), [])
        indoor = any(_NO_OUTDOOR.search(rule) or _affirmed(_WANT_INDOOR, rule.strip()) for rule in rules)
        for j, a in enumerate(day.activities):
            text = f'{a.title}\n{a.description}'
            label = f'{day.date} 活动“{a.title}”'
            if indoor and not _INDOOR.search(text) and _affirmed(_OUTDOOR, text):
                yield _issue('MEMORY_CONSTRAINT_VIOLATION', message=f'{label}违反室内活动要求',
                             expected=rules, actual=a.title, **_position(i, j))
            for word, pattern in avoid.items():
                if _affirmed(pattern, text):
                    yield _issue('MEMORY_CONSTRAINT_VIOLATION', message=f'{label}包含要求避开的“{word}”',
                                 expected=f'避开{word}', actual=a.title, **_position(i, j))


_ROUTINE = re.compile(
    r'(?:[早午晚]餐|用餐|餐饮|酒店|住宿|休息|入住|退房|返程|交通|机场|高铁站?|火车站|'
    r'接送|接机|送机|接站|送站|自由活动|返回|前往|回|与|和|及|后|、|，|/|\+)+'
)


def _poi(title: str) -> str | None:
    if '（演示）' in title:
        return None
    name = re.sub(r'\s+', '', title).strip('·，。！')
    name = re.sub(r'^(?:参观|游览|游玩|打卡|漫步)|(?:参观|游览|游玩|打卡|漫步|慢逛)$', '', name)
    if len(name) >= 2 and not _ROUTINE.fullmatch(name):
        return name
    return None


def _duplicates(plan: PlanResult):
    seen = {}
    for i, day in enumerate(plan.days):
        for j, a in enumerate(day.activities):
            name = _poi(a.title)
            if not name:
                continue
            location = f'{day.date} 第{j + 1}项'
            if name in seen:
                yield _issue('DUPLICATE_POI', message=f'{location}重复安排“{name}”（首次在{seen[name]}）',
                             actual=name, **_position(i, j))
            else:
                seen[name] = location


_FREE = re.compile(r'免费|免票|(?<![\d.])0\s*元')
_PRICE = re.compile(r'(?:门票|票价)\s*[:：]?\s*[¥￥]?\s*(\d+(?:\.\d+)?)')


def _conflicting_price(a: Activity, known: dict[str, Source]):
    if a.cost != 0 or not _affirmed(_FREE, f'{a.title}\n{a.description}'):
        return None
    for sid in a.source_ids:
        source = known.get(sid)
        if not source or re.search(r'免费开放|免门票|门票免费', source.snippet):
            continue
        for match in _PRICE.finditer(source.snippet):
            if Decimal(match[1]) > 0:
                return sid, match[1]
    return None


def _prices(plan: PlanResult, known: dict[str, Source]):
    for i, day in enumerate(plan.days):
        for j, a in enumerate(day.activities):
            conflict = _conflicting_price(a, known)
            if conflict:
                sid, price = conflict
                yield _issue('SOURCE_PRICE_CONFLICT',
                             message=f'{day.date} 活动“{a.title}”标注免费，但来源 {sid} 标明票价 ¥{price}',
                             expected=price, actual=a.cost, **_position(i, j))


def verify_plan(plan: PlanResult, request: TravelRequest, sources: list[Source],
                memory: TaskMemory | None = None, v2_rules: bool = True) -> list[Violation]:
    known = {s.id: s for s in sources}
    violations = [*_dates(plan, request), *_days(plan, known), *_totals(plan, request)]
    if not v2_rules:
        return violations
    if request.mode == 'live':
        violations.extend(_coverage(plan, sources))
    if memory:
        violations.extend(_memory(plan, memory))
    violations.extend(_duplicates(plan))
    violations.extend(_prices(plan, known))
    return violations
