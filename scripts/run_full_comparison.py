"""Run four comparisons using the production workflow and isolated SQLite stores.

Paths are relative to the repository root. Demo metrics describe the demo
workflow. Live token counts come from model API usage events.
"""
import argparse
import asyncio
import json
import sqlite3
import sys
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .run_live_baseline import ROOT, case_report, load_cases, project_path, redact
else:
    from run_live_baseline import ROOT, case_report, load_cases, project_path, redact

import httpx

from app.config import Settings
from app.models import TaskCorrectionRequest, now
from app.service import TaskService
from app.storage import Store
from app.workflow import Workflow


CASES = ROOT / 'evaluations/live_cases.json'
EXPERIMENTS = ('baseline', 'context', 'recovery', 'correction')
SEARCH_HOSTS = {'html.duckduckgo.com', 'zh.wikivoyage.org'}
WEATHER_HOSTS = {'geocoding-api.open-meteo.com', 'api.open-meteo.com'}
USAGE = ('input_tokens', 'output_tokens')
WORK_METRICS = ('model_calls', *USAGE, 'total_tokens', 'duration_sec')
BASELINE_METRICS = ('valid_plan_rate', 'repair_count', 'search_source_count',
                    *USAGE, 'duration_sec')


def events_since(store, task_id, after=0):
    while page := store.events(task_id, after=after):
        yield from page
        after = page[-1]['seq']


def sum_known(values):
    values = list(values)
    return None if None in values else sum(values)


def stage_metrics(events, duration):
    starts = {e['data']['call']: datetime.fromisoformat(e['timestamp'])
              for e in events if e['type'] == 'model_started'}
    completions = [e for e in events if e['type'] == 'model_completed']
    complete_usage = len(completions) == len(starts)
    tokens = {k: sum_known(e['data']['usage'].get(k) for e in completions) if complete_usage else None
              for k in USAGE}
    model_seconds = sum((datetime.fromisoformat(e['timestamp']) - starts[e['data']['call']]).total_seconds()
                        for e in completions) if complete_usage else None
    external = Counter(e['data']['tool'] for e in events
                       if e['type'] == 'tool_started' and e['data']['tool'] in ('search', 'weather'))
    checks = [e['data']['output']['errors'] for e in events
              if e['type'] == 'node_completed' and e['node_id'] == 'validate']
    context = {e['node_id']: e['data'] for e in events if e['type'] == 'context_selected'}
    return {
        'model_calls': len(starts), **tokens, 'total_tokens': sum_known(tokens.values()),
        'duration_sec': round(duration, 6),
        'model_api_duration_sec': round(model_seconds, 6) if model_seconds is not None else None,
        'context_chars': sum(c['selected_chars'] for c in context.values()),
        'context_by_node': context,
        'first_pass_valid': not checks[0] if checks else None,
        'repair_count': sum(e['type'] == 'node_started' and e['node_id'] == 'repair' for e in events),
        'skipped_nodes': [e['node_id'] for e in events if e['type'] == 'node_skipped'],
        'external_tools': {tool: external[tool] for tool in ('search', 'weather')},
    }


def change(before, after):
    delta = None if before is None or after is None else round(after - before, 6)
    return {'before': before, 'after': after, 'delta': delta,
            'change_pct': round(delta / before * 100, 3) if before and delta is not None else None}


def compare(before, after, metrics):
    return {k: change(before[k], after[k]) for k in metrics}


def savings(reference, optimized):
    differences = compare(reference, optimized, WORK_METRICS)
    return {k: {'saved': -v['delta'] if v['delta'] is not None else None,
                'saved_pct': -v['change_pct'] if v['change_pct'] is not None else None}
            for k, v in differences.items()}


def describe(case_id, store, task_id, elapsed, events):
    task = store.get(task_id)
    return {**case_report(case_id, task, events, elapsed), **stage_metrics(events, elapsed),
            'search_source_count': sum(s.kind == 'search' for s in task.sources)}


async def run_stage(case_id, workflow, *, after=0, started=None):
    started = time.perf_counter() if started is None else started
    await workflow.run()
    return describe(case_id, workflow.store, workflow.task_id, time.perf_counter() - started,
                    list(events_since(workflow.store, workflow.task_id, after)))


def create_workflow(service, request, key, workflow_type=Workflow, **kwargs):
    task = service.create(request, key)
    return workflow_type(task.id, task.request, service.store, service.settings, **kwargs)


def historical_source_counts(path):
    # Older reports only stored search_calls. Match their archived database by task ID.
    db = path.with_suffix('.sqlite3')
    if not db.is_file():
        return {}
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        return {task_id: sum(s.get('kind') == 'search' for s in json.loads(sources))
                for task_id, sources in conn.execute('SELECT id, sources FROM tasks')}


def baseline_metrics(row, source_counts):
    stats = row['stats']
    return {
        'valid_plan_rate': int(row['valid_plan']),
        'repair_count': row.get('repair_count', int(row['repaired'])),
        'search_source_count': row.get('search_source_count', source_counts.get(row['task_id'])),
        **{k: row.get(k, stats.get(k) if stats.get('model_calls') else 0) for k in USAGE},
        'duration_sec': row['duration_sec'],
    }


def baseline_summary(rows, duration):
    totals = {k: sum_known(r[k] for r in rows) for k in BASELINE_METRICS}
    return {**totals, 'valid_plan_rate': totals['valid_plan_rate'] / len(rows),
            'duration_sec': duration, 'total': len(rows)}


async def run_baseline(service, requests, step1):
    start = time.perf_counter()
    results = [await run_stage(case_id, create_workflow(service, request, case_id))
               for case_id, request in requests.items()]
    elapsed = round(time.perf_counter() - start, 6)
    after = {r['id']: baseline_metrics(r, {}) for r in results}
    summary = baseline_summary(list(after.values()), elapsed)
    result = {'cases': results, 'summary': summary, 'comparison': None}
    if not step1.is_file():
        return result

    historical = json.loads(step1.read_text(encoding='utf-8-sig'))
    sources = historical_source_counts(step1)
    previous = {r['id']: r for r in historical['cases']}
    matched = [r['id'] for r in results if r['id'] in previous
               and all(previous[r['id']]['request'].get(k) == v
                       for k, v in r['request'].items() if k != 'mode')]
    before = {case_id: baseline_metrics(previous[case_id], sources) for case_id in matched}
    same_suite = len(matched) == len(previous) == len(after)
    after_model = service.settings.openai_model if results[0]['request']['mode'] == 'live' else None
    result['comparison'] = {
        'baseline_mode': historical['mode'], 'baseline_model': historical.get('model'),
        'comparable': same_suite and historical['mode'] == results[0]['request']['mode']
                      and historical.get('model') == after_model,
        'cases': {case_id: compare(before[case_id], after[case_id], BASELINE_METRICS)
                  for case_id in matched},
        'summary': compare(baseline_summary(list(before.values()), historical['summary']['total_duration_sec']),
                           summary, BASELINE_METRICS) if same_suite else None,
    }
    return result


class ContextWorkflow(Workflow):
    async def advisor(self, state):
        if self.request.mode == 'live':
            # Both arms start with the same destination guide query even if the model
            # elects to use no tools of its own.
            await self.providers.search('advisor', f'{self.request.destination} 旅游 景点 攻略')
        return await super().advisor(state)


def block_external_replay(workflow):
    blocked = Counter()

    async def guard(request):
        host = request.url.host
        if host in SEARCH_HOSTS | WEATHER_HOSTS:
            blocked['search' if host in SEARCH_HOSTS else 'weather'] += 1
            raise httpx.ConnectError('External data missing from comparison replay', request=request)

    workflow.providers.client.event_hooks['request'].append(guard)
    return blocked


def external_inputs(events):
    # Compare the actual model-visible search and weather tool responses, including
    # max_results slicing. Ignore tool call IDs and the order of independent calls.
    return Counter(json.dumps(e['data'], ensure_ascii=False, sort_keys=True)
                   for e in events if e['type'] == 'tool_completed'
                   and e['data']['tool'] in ('search_travel_info', 'get_weather_forecast'))


async def run_context(service, request):
    case_id = 'chengdu-3d'
    first = create_workflow(service, request, 'compressed', ContextWorkflow)
    compressed = await run_stage(case_id, first)
    store = service.store
    checkpoint = store.get_checkpoint(first.task_id) or {}
    second = create_workflow(service, request, 'uncompressed', ContextWorkflow, compress_context=False)
    # Replay sources and tools only. Model calls, node outputs and usage start over.
    store.save_checkpoint(second.task_id, tool_cache=checkpoint.get('tool_cache', {}),
                          sources=checkpoint.get('sources', []))
    blocked = block_external_replay(second)
    uncompressed = await run_stage(case_id, second)
    replay = store.get_checkpoint(second.task_id) or {}
    same_sources = checkpoint.get('sources', []) == replay.get('sources', [])
    same_inputs = external_inputs(events_since(store, first.task_id)) == external_inputs(
        events_since(store, second.task_id))
    same_weather = (checkpoint.get('tool_cache', {}).get('weather_cache', {})
                    == replay.get('tool_cache', {}).get('weather_cache', {}))
    longest = max((len(s['snippet']) for s in checkpoint.get('sources', [])
                   if s['kind'] == 'search'), default=0)
    comparable = (same_sources and same_inputs and same_weather and not blocked and longest > 0
                  and all('itinerary' in stage['context_by_node'] for stage in (compressed, uncompressed)))
    return {
        'compressed': compressed, 'uncompressed': uncompressed,
        'comparison': compare(uncompressed, compressed, (*WORK_METRICS, 'model_api_duration_sec', 'context_chars')),
        'timing_note': 'Workflow duration includes external acquisition in the compressed arm and '
                       'cache replay in the uncompressed arm. Model API duration sums completed call intervals.',
        'replay': {'same_sources': same_sources, 'same_model_tool_inputs': same_inputs,
                   'same_weather_cache': same_weather, 'blocked_requests': dict(blocked),
                   'longest_search_snippet_chars': longest, 'long_snippet_exercised': longest > 160,
                   'comparable': comparable},
    }


class BudgetInterrupt(Workflow):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.budget_reached = asyncio.Event()

    async def node(self, name, action, state):
        if name == 'itinerary':
            self.budget_reached.set()
            await asyncio.Future()  # The evaluator stops the worker here.
        return await super().node(name, action, state)

    async def stop_after_budget(self):
        running = asyncio.create_task(self.run())
        reached = asyncio.create_task(self.budget_reached.wait())
        try:
            done, _ = await asyncio.wait((running, reached), return_when=asyncio.FIRST_COMPLETED)
            if running in done:
                await running
                return False
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)
            return running.cancelled()
        finally:
            reached.cancel()
            if not running.done():
                running.cancel()
            await asyncio.gather(running, reached, return_exceptions=True)


async def run_recovery(service, request):
    case_id = 'hangzhou-2d'
    full = await run_stage(case_id, create_workflow(service, request, 'full'))
    store = service.store
    worker = create_workflow(service, request, 'interrupted', BudgetInterrupt)
    started = time.perf_counter()
    interrupted = await worker.stop_after_budget()
    elapsed = time.perf_counter() - started
    task_id = worker.task_id
    events = list(events_since(store, task_id))
    prefix = describe(case_id, store, task_id, elapsed, events)
    checkpoint = store.get_checkpoint(task_id) or {}
    if not interrupted or 'budget' not in checkpoint.get('completed_nodes', []):
        return {'full': full, 'before_restart': prefix, 'resumed': None,
                'zero_external_repeats': None, 'savings': None}

    started = time.perf_counter()
    restarted = Store(store.path)
    restarted.recover()
    if restarted.get(task_id).status != 'queued':
        raise RuntimeError('预算检查点未能恢复到队列')
    resumed = await run_stage(case_id, Workflow(task_id, request, restarted, service.settings),
                              after=events[-1]['seq'], started=started)
    return {'full': full, 'before_restart': prefix, 'resumed': resumed,
            'zero_external_repeats': not any(resumed['external_tools'].values()),
            'savings': savings(full, resumed) if full['valid_plan'] and resumed['valid_plan'] else None}


def day_evidence(task, memory):
    day = task.request.start_date + timedelta(days=1)
    constraints = memory.day_constraints.get(str(day), [])
    brief_constraints = task.nodes.get('brief', {}).get('output', {}).get('day_constraints', {})
    activities = [a.title for d in task.result.days if d.date == day for a in d.activities] if task.result else []
    return {
        'date': str(day), 'constraints': constraints,
        'constraint_in_workflow': bool(constraints and brief_constraints.get(str(day)) == constraints),
        'activity_titles': activities,
        'explicit_indoor_titles': [t for t in activities if '室内' in t],
        'explicit_outdoor_titles': [t for t in activities if '户外' in t and '室内' not in t],
        'venue_review_required': task.request.mode == 'live',
    }


async def run_correction(service, request):
    case_id = 'chengdu-3d'
    store = service.store
    workflow = create_workflow(service, request, 'initial')
    task_id = workflow.task_id
    initial = await run_stage(case_id, workflow)
    revisions = []
    for message in ('改成三个人', '第二天别安排户外'):
        after = list(events_since(store, task_id))[-1]['seq']
        started = time.perf_counter()
        task = await service.correct(task_id, TaskCorrectionRequest(message=message))
        metrics = await run_stage(case_id, Workflow(task_id, task.request, store, service.settings),
                                  after=after, started=started)
        task = store.get(task_id)
        memory = store.get_memory(task_id)
        revisions.append({**metrics, 'message': message, 'group_size_is_three': task.request.group_size == 3,
                          'memory_version': memory.version, 'day_constraint_evidence': day_evidence(task, memory)})

    fresh = create_workflow(service, task.request, 'final_full')
    # Seed the same authored constraints in the clean task without copying any
    # computed node, external data, usage, or correction history.
    seed = memory.model_copy(update={'history': []})
    with store.connection() as db:
        db.execute('INSERT INTO task_memories(task_id, memory, updated_at) VALUES (?, ?, ?)',
                   (fresh.task_id, seed.model_dump_json(), now()))
    fresh.memory = store.get_memory(fresh.task_id)
    full = await run_stage(case_id, fresh)
    full['day_constraint_evidence'] = day_evidence(store.get(fresh.task_id), fresh.memory)
    cumulative = {k: sum_known(r[k] for r in revisions) for k in WORK_METRICS}
    return {'initial': initial, 'corrections': revisions, 'final_full': full,
            'cumulative_corrections': cumulative,
            'savings': savings(full, cumulative) if full['valid_plan'] and
                       all(r['valid_plan'] for r in revisions) else None}


def sqlite_paths(path):
    return {Path(str(path) + suffix) for suffix in ('', '-wal', '-shm', '-journal')}


async def run_full_comparison(*, mode='live', experiments=','.join(EXPERIMENTS),
                              output='outputs/live-comparison/comparison-report.json',
                              db_dir='outputs/live-comparison/dbs',
                              step1_baseline='outputs/live-baseline/step1-baseline.json', settings=None):
    selected = tuple(part.strip() for part in experiments.split(','))
    if len(set(selected)) != len(selected) or set(selected) - set(EXPERIMENTS):
        raise ValueError('实验名称必须唯一且来自 baseline,context,recovery,correction')
    if mode not in ('live', 'demo'):
        raise ValueError('模式必须为 live 或 demo')
    settings = settings or Settings(_env_file=None if mode == 'demo' else ROOT / '.env')
    if mode == 'live' and not settings.ready:
        raise ValueError('真实模式需要配置模型')
    output, db_dir, step1 = map(project_path, (output, db_dir, step1_baseline))
    databases = {name: db_dir / f'comparison-{name}.sqlite3' for name in EXPERIMENTS}
    artifacts = set().union(*(sqlite_paths(path) for path in databases.values()))
    protected = {CASES, step1, ROOT / '.env'}
    for path in (project_path(settings.database_path), project_path('data/travel.sqlite3'),
                 project_path('backend/data/travel.sqlite3'),
                 step1.with_suffix('.sqlite3')):
        protected.update(sqlite_paths(path))
    if output in protected | artifacts or artifacts & protected or any(
            p.is_symlink() or p.is_dir() for p in artifacts):
        raise ValueError('报告和独立实验数据库须与输入文件及业务数据库分离')
    requests = dict(load_cases(CASES, None, mode))
    # Reset only the four owned databases and their SQLite sidecars.
    for artifact in artifacts:
        artifact.unlink(missing_ok=True)

    runners = {
        'baseline': (run_baseline, (requests, step1)),
        'context': (run_context, (requests['chengdu-3d'],)),
        'recovery': (run_recovery, (requests['hangzhou-2d'],)),
        'correction': (run_correction, (requests['chengdu-3d'],)),
    }
    results = {}
    for name in selected:
        path = str(databases[name])
        service = TaskService(Store(path), settings.model_copy(update={'database_path': path}))
        runner, args = runners[name]
        results[name] = await runner(service, *args)
    report = redact({'generated_at': datetime.now(timezone.utc).isoformat(), 'mode': mode,
                     'model': settings.openai_model if mode == 'live' else None,
                     'experiments': results}, settings.openai_api_key)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('live', 'demo'), default='live')
    parser.add_argument('--experiments', default=','.join(EXPERIMENTS))
    parser.add_argument('--output', default='outputs/live-comparison/comparison-report.json')
    parser.add_argument('--db-dir', default='outputs/live-comparison/dbs')
    parser.add_argument('--step1-baseline', default='outputs/live-baseline/step1-baseline.json')
    args = parser.parse_args(argv)
    try:
        asyncio.run(run_full_comparison(**vars(args)))
    except Exception:
        print('对照报告未完成，请检查模型配置、基线格式和独立输出路径。', file=sys.stderr)
        return 2
    print('已生成对照报告。')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
