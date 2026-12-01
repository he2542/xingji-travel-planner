"""Deterministic corrections and dependency-aware task memory merging."""
import re
from datetime import date, timedelta

from pydantic import ConfigDict, create_model

from .models import TravelRequest, TaskMemory


NODE_ORDER = ['brief', 'advisor', 'weather', 'budget', 'itinerary', 'repair']
REQUEST_FIELDS = set(TravelRequest.model_fields) - {'mode', 'currency'}
MEMORY_FIELDS = {'day_constraints', 'avoid_preferences'}
ALLOWED_FIELDS = REQUEST_FIELDS | MEMORY_FIELDS
CorrectionPatch = create_model(
    'CorrectionPatch', __config__=ConfigDict(extra='forbid', strict=True),
    **{key: (TravelRequest.model_fields[key].annotation | None, None) for key in REQUEST_FIELDS},
    day_constraints=(dict[str, list[str]] | None, None),
    avoid_preferences=(list[str] | None, None),
)


def affected_nodes(changed_fields: set[str]) -> list[str]:
    nodes = set()
    for field in changed_fields:
        if field not in ALLOWED_FIELDS:
            raise ValueError(f'不支持的更正字段：{field}')
        nodes.update(('brief', 'itinerary', 'repair'))
        if field in {'destination', 'start_date', 'end_date', 'interests', 'group_size',
                     'budget_total', 'accommodation_preference', 'transportation_preference'}:
            nodes.add('budget')
        if field in {'destination', 'interests'}:
            nodes.add('advisor')
        if field in {'destination', 'start_date', 'end_date'}:
            nodes.add('weather')
    return [node for node in NODE_ORDER if node in nodes]


def _number(text):
    if text.isdigit():
        return int(text)
    digits = {c: i for i, c in enumerate('零一二三四五六七八九')}
    digits['两'] = 2
    if '十' in text:
        left, right = text.split('十')
        return digits.get(left, 1) * 10 + digits.get(right, 0)
    return digits[text]


def _parse(message, request):
    changes, spans = {}, []
    number = r'[0-9零一二两三四五六七八九十]+'

    def matched(pattern, skip_overlaps=False):
        for match in re.finditer(pattern, message):
            if skip_overlaps and any(match.start() < end and match.end() > start for start, end in spans):
                continue
            spans.append(match.span())
            yield match

    for m in matched(rf'(?:人数\s*)?(?:改成|调整为|改为)?\s*({number})\s*个?[人位]'):
        changes['group_size'] = _number(m[1])
    for m in matched(r'预算\s*(?:改成|提高到|调整为|改为|降低到)?\s*(\d+(?:\.\d+)?)\s*元?'):
        changes['budget_total'] = float(m[1])
    for m in matched(rf'第\s*({number})\s*天\s*([^，。；,;]+)'):
        n = _number(m[1])
        if not 1 <= n <= (request.end_date-request.start_date).days + 1:
            raise ValueError(f'第{n}天超出行程日期范围')
        constraint = m[2].strip()
        if re.search(r'(?:别|不要|不|避开).*户外|室内', constraint):
            constraint = '不要安排户外活动，安排室内体验'
        elif '轻松' in constraint:
            constraint = '轻松一点，减少活动强度并预留休息时间'
        changes.setdefault('day_constraints', {}).setdefault(
            str(request.start_date + timedelta(days=n-1)), []).append(constraint)
    for field, pattern in [
        ('dietary_restrictions', r'(?:不吃辣|不吃海鲜|素食|清真|海鲜过敏|不吃肉)'),
        ('activity_level', r'(?:活动强度\s*)?(?:改成|调整为|改为)?\s*(轻松|适中|紧凑)(?:一点)?'),
        ('transportation_preference', r'(?:交通\s*)?(?:改成|调整为|改为|坐|乘坐)?\s*(公共交通|自驾|包车|地铁|出租车|高铁)'),
        ('accommodation_preference', r'(?:住宿\s*)?(?:改成|调整为|改为|住)?\s*(舒适酒店|经济酒店|五星级酒店|民宿|青旅)'),
    ]:
        values = [m[m.lastindex] if m.lastindex else m[0] for m in matched(pattern, skip_overlaps=True)]
        if values:
            changes[field] = '、'.join(values) if field == 'dietary_restrictions' else values[-1]
    residual = list(message)
    for start, end in spans:
        residual[start:end] = ' ' * (end-start)
    return changes, ''.join(residual).strip(' ，。；,;和并且请再也')


def parse_correction_message(message: str, request: TravelRequest) -> dict:
    return _parse(message, request)[0]


async def extract_changes(correction, request, settings):
    unknown = correction.patch.keys() - ALLOWED_FIELDS
    if unknown:
        raise ValueError('不支持的更正字段：' + ', '.join(sorted(unknown)))
    changes, residual = _parse(correction.message, request)
    if residual and request.mode == 'live' and settings.ready:
        from .providers import Providers
        provider = Providers(settings, False, lambda *args: None)
        try:
            body = provider._model_body(
                '提取用户更正，只返回明确变更的合法字段。day_constraints 使用具体日期。',
                {'message': correction.message, 'request': request.model_dump(mode='json'),
                 'extracted': changes}, CorrectionPatch)
            result = await provider._completion('correction', body)
            extra = CorrectionPatch.model_validate_json(result.get('content') or '')
            changes = {**extra.model_dump(mode='json', exclude_none=True), **changes}
        finally:
            await provider.close()
    changes.update(correction.patch)
    if not changes:
        raise ValueError('未识别出可应用的任务更正内容')
    unknown = changes.keys() - ALLOWED_FIELDS
    if unknown:
        raise ValueError('不支持的更正字段：' + ', '.join(sorted(unknown)))
    return changes


def merge_correction(request: TravelRequest, memory: TaskMemory, changes: dict):
    new_request = TravelRequest.model_validate({**request.model_dump(mode='json'),
                                               **{k: v for k, v in changes.items() if k in REQUEST_FIELDS}})
    new_memory = memory.model_copy(deep=True)
    if 'day_constraints' in changes:
        constraints = changes['day_constraints']
        if not isinstance(constraints, dict):
            raise ValueError('day_constraints 必须为日期到约束列表的映射')
        for key, values in constraints.items():
            try:
                day = date.fromisoformat(key)
            except (TypeError, ValueError):
                raise ValueError(f'无效的约束日期：{key}') from None
            if str(day) != key or not new_request.start_date <= day <= new_request.end_date:
                raise ValueError(f'约束日期 {key} 超出行程日期范围')
            _merge_list(new_memory.day_constraints.setdefault(key, []), values)
    if 'avoid_preferences' in changes:
        _merge_list(new_memory.avoid_preferences, changes['avoid_preferences'])
    return new_request, new_memory


def _merge_list(target, values):
    if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
        raise ValueError('约束必须为非空字符串列表')
    target.extend(v for v in values if v not in target)
