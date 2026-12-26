"""Deterministic node inputs; authoritative constraints are never shortened.

Metrics compare JSON characters using the provider's serialization, against the
previous node payload. They measure initial context, excluding tool exchanges.
"""
import json
from copy import deepcopy

from .models import TravelRequest, TaskMemory


def core_constraints(request: TravelRequest, memory: TaskMemory) -> dict:
    fields = ('destination', 'start_date', 'end_date', 'group_size', 'budget_total',
              'currency', 'activity_level', 'transportation_preference',
              'accommodation_preference')
    data = request.model_dump(mode='json')
    result = {key: data[key] for key in fields}
    result['days'] = (request.end_date - request.start_date).days + 1
    for key in ('interests', 'dietary_restrictions', 'special_requirements'):
        if data[key]:
            result[key] = deepcopy(data[key])
    if memory.version > 0 or memory.day_constraints or memory.avoid_preferences:
        result['memory'] = deepcopy(memory.model_dump(include={
            'version', 'day_constraints', 'avoid_preferences'}))
    return result


def _texts(values, limit=8):
    return list(dict.fromkeys(text[:120] for text in values if text))[:limit]


def _note(note, warnings=True):
    result = {'summary': note.get('summary', '')[:400],
              'suggestions': _texts(note.get('suggestions', [])),
              'source_ids': list(dict.fromkeys(note.get('source_ids', [])))}
    if warnings:
        result['warnings'] = _texts(note.get('warnings', []))
    return result


def _weather(weather):
    keys = ('time', 'temperature_2m_min', 'temperature_2m_max',
            'precipitation_probability_max')
    return {'days': [{k: day[k] for k in keys if k in day}
                     for day in weather.get('days', [])],
            'warnings': _texts(weather.get('warnings', []))}


def _sources(sources):
    return [s.model_dump(mode='json') if hasattr(s, 'model_dump') else deepcopy(s)
            for s in sources]


def _selected_sources(sources, cited):
    # Retain every cited source. If more than eight are cited, fidelity takes
    # precedence over the usual eight-source limit.
    required = [s for s in sources if s['id'] in cited]
    chosen = required + [s for s in sources if s['id'] not in cited][:max(0, 8-len(required))]
    return [{**{k: s[k] for k in ('id', 'title', 'kind')},
             'snippet': s.get('snippet', '')[:160]} for s in chosen]


def _legacy(request, memory):
    return {'request': request.model_dump(mode='json'),
            'day_constraints': memory.day_constraints,
            'avoid_preferences': memory.avoid_preferences,
            'memory_version': memory.version}


def _measure(raw, selected):
    def chars(value):
        return len(json.dumps(value, ensure_ascii=False, default=str))
    before, after = chars(raw), chars(selected)
    return selected, {'raw_chars': before, 'selected_chars': after,
                      'saved_chars': before-after,
                      'saved_ratio': (before-after)/before if before else 0.0}


def build_advisor_context(request, memory):
    return _measure({'request': request.model_dump(mode='json')},
                    {'constraints': core_constraints(request, memory)})


def build_budget_context(request, memory, outputs):
    return _measure({**_legacy(request, memory), 'outputs': outputs}, {
        'constraints': core_constraints(request, memory),
        'advisor': _note(outputs.get('advisor', {})),
        'weather': _weather(outputs.get('weather', {}))})


def build_itinerary_context(request, memory, outputs, sources):
    sources = _sources(sources)
    advisor = _note(outputs.get('advisor', {}))
    budget = _note(outputs.get('budget', {}))
    weather = _weather(outputs.get('weather', {}))
    # Deliver warnings once, with node order determining priority.
    seen = set()
    for block in (advisor, weather, budget):
        unique = [w for w in block['warnings'] if w not in seen]
        seen.update(unique)
        block['warnings'] = unique
    cited = set(advisor['source_ids'] + budget['source_ids'] +
                outputs.get('weather', {}).get('source_ids', []))
    selected_sources = _selected_sources(sources, cited)
    known = {s['id'] for s in selected_sources}
    for block in (advisor, budget):
        block['source_ids'] = [sid for sid in block['source_ids'] if sid in known]
    return _measure({**_legacy(request, memory), 'outputs': outputs, 'sources': sources}, {
        'constraints': core_constraints(request, memory), 'advisor': advisor,
        'weather': weather, 'budget': budget, 'sources': selected_sources})


def build_repair_context(request, memory, plan, errors, sources):
    sources = _sources(sources)
    return _measure({**_legacy(request, memory), 'plan': plan, 'errors': errors,
                     'sources': sources}, {
        'constraints': core_constraints(request, memory), 'errors': deepcopy(errors),
        'plan': deepcopy(plan),
        'sources': [{k: s[k] for k in ('id', 'title', 'kind')} for s in sources]})


def build_patch_repair_context(request, memory, plan, violations, target_dates, sources):
    sources = _sources(sources)
    details = [v.model_dump(mode='json') if hasattr(v, 'model_dump') else deepcopy(v) for v in violations]
    # 原始长度沿用全量修订的错误文案，结构化信息只计入实际发送的上下文。
    errors = list(dict.fromkeys(v['message'] for v in details if v.get('severity', 'error') == 'error'))
    target_days, preserved_days = [], []
    for day in plan['days']:
        if day['date'] in target_dates:
            target_days.append(deepcopy(day))
        else:
            preserved_days.append({
                'date': day['date'], 'title': day['title'], 'estimated_cost': day['estimated_cost'],
                'activity_titles': [a['title'] for a in day['activities']],
            })
    return _measure({**_legacy(request, memory), 'plan': plan, 'errors': errors,
                     'sources': sources}, {
        'constraints': core_constraints(request, memory), 'violations': details,
        'target_dates': list(target_dates), 'target_days': target_days, 'preserved_days': preserved_days,
        'sources': [{k: s[k] for k in ('id', 'title', 'kind')} for s in sources]})
