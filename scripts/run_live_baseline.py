"""固定任务的串行生成验收；相对路径以仓库根目录为基准。

valid_plan 表示后端规则校验通过；偏好与事实质量仍需人工复核。
token 总量在有模型调用但用量缺失时为 null，demo 无调用时为 0。
指定的独立数据库每次运行重建，保留节点和事件供复核。
"""
import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.config import Settings
from app.models import PlanResult, TravelRequest, validate_plan
from app.storage import Store
from app.workflow import Workflow


def project_path(value):
    path = Path(value)
    return (path if path.is_absolute() else ROOT / path).resolve()


def load_cases(path, case_ids, mode):
    cases = json.loads(path.read_text(encoding='utf-8'))
    ids = [case['id'] for case in cases]
    if not cases or len(ids) != len(set(ids)):
        raise ValueError('任务集不能为空，任务 ID 必须唯一')
    selected = set(case_ids.split(',')) if case_ids else set(ids)
    if selected - set(ids):
        raise ValueError('指定的任务 ID 不在任务集中')
    return [(case['id'], TravelRequest.model_validate({**case['request'], 'mode': mode}))
            for case in cases if case['id'] in selected]


def case_report(case_id, task, events, duration):
    # 失败任务也可能已有行程；按事件顺序取最后一次编排或修订结果。
    raw_plan = task.result
    if raw_plan is None:
        candidates = [e['data']['output'] for e in events
                      if e['type'] == 'node_completed' and e['node_id'] in ('itinerary', 'repair')]
        raw_plan = PlanResult.model_validate(candidates[-1]) if candidates else None
    errors = validate_plan(raw_plan, task.request, task.sources) if raw_plan else ['未生成行程']
    durations = {}
    warnings = []
    for event in events:
        data, node = event['data'], event['node_id']
        if event['type'] == 'node_completed':
            durations[node] = durations.get(node, 0) + data['duration']
            if isinstance(data.get('output'), dict):
                warnings.extend(data['output'].get('warnings', []))
        if event['type'] == 'task_completed':
            warnings.extend(data.get('warnings', []))
    for node, value in task.nodes.items():
        if value['status'] == 'failed':
            durations[node] = durations.get(node, 0) + value.get('duration', 0)
    if raw_plan:
        warnings.extend(raw_plan.warnings)
    return {
        'id': case_id, 'task_id': task.id,
        'request': task.request.model_dump(mode='json'),
        'status': task.status, 'valid_plan': not errors, 'validate_errors': errors,
        'repaired': any(e['type'] == 'node_started' and e['node_id'] == 'repair' for e in events),
        'node_statuses': {k: v['status'] for k, v in task.nodes.items()},
        'node_durations': {k: round(v, 3) for k, v in durations.items()},
        'tool_failures': [{'node_id': e['node_id'], **e['data']} for e in events if e['type'] == 'tool_error'],
        'warnings': list(dict.fromkeys(warnings)), 'error': task.error,
        'stats': task.stats, 'duration_sec': round(duration, 3),
    }


def summarize(cases, duration):
    summary = {'total': len(cases),
               **{status: sum(c['status'] == status for c in cases)
                  for status in ('completed', 'partial', 'failed')},
               'valid_plans': sum(c['valid_plan'] for c in cases),
               'repair_count': sum(c['repaired'] for c in cases),
               'tool_errors': sum(len(c['tool_failures']) for c in cases)}
    for metric in ('model_calls', 'search_calls', 'input_tokens', 'output_tokens'):
        values = [c['stats'].get(metric) for c in cases]
        unknown = any(v is None and c['stats'].get('model_calls', 0) > 0
                      for c, v in zip(cases, values))
        summary['total_' + metric] = None if unknown else sum(v or 0 for v in values)
    summary['total_duration_sec'] = round(duration, 3)
    summary['avg_duration_sec'] = round(sum(c['duration_sec'] for c in cases) / len(cases), 3)
    return summary


def redact(value, secret):
    if isinstance(value, str):
        return value.replace(secret, '[REDACTED]') if secret else value
    if isinstance(value, list):
        return [redact(v, secret) for v in value]
    if isinstance(value, dict):
        return {redact(k, secret): redact(v, secret) for k, v in value.items()}
    return value


async def run_live_baseline(*, cases=ROOT / 'evaluations/live_cases.json', case_ids=None,
                            mode='live', output=ROOT / 'outputs/live-baseline/baseline.json',
                            db=ROOT / 'outputs/live-baseline/baseline.sqlite3', settings=None):
    if mode not in ('live', 'demo'):
        raise ValueError('模式必须为 live 或 demo')
    settings = settings or Settings()
    cases_path, output, db = map(project_path, (cases, output, db))
    requests = load_cases(cases_path, case_ids, mode)
    protected = {project_path(settings.database_path), project_path('data/travel.sqlite3')}
    if db in protected or output in protected or len({cases_path, output, db}) != 3:
        raise ValueError('输入、报告与独立数据库路径须分离，不能使用业务数据库')
    if mode == 'live' and not settings.ready:
        raise ValueError('真实模式需要配置模型')
    settings = settings.model_copy(update={'database_path': str(db)})
    for suffix in ('', '-wal', '-shm'):
        Path(str(db) + suffix).unlink(missing_ok=True)
    store = Store(str(db))
    started = time.monotonic()
    results = []
    for case_id, request in requests:
        case_started = time.monotonic()
        task = store.create(request, case_id, settings.queue_limit)
        await Workflow(task.id, request, store, settings).run()
        events, after = [], 0
        while page := store.events(task.id, after=after):
            events.extend(page)
            after = page[-1]['seq']
        results.append(case_report(case_id, store.get(task.id), events, time.monotonic() - case_started))
    report = redact({
        'generated_at': datetime.now(timezone.utc).isoformat(), 'mode': mode,
        'model': settings.openai_model if mode == 'live' else None,
        'summary': summarize(results, time.monotonic() - started), 'cases': results,
    }, settings.openai_api_key)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--cases', default='evaluations/live_cases.json')
    parser.add_argument('--case-ids', help='逗号分隔的任务 ID 子集')
    parser.add_argument('--mode', choices=('live', 'demo'), default='live')
    parser.add_argument('--output', default='outputs/live-baseline/baseline.json')
    parser.add_argument('--db', default='outputs/live-baseline/baseline.sqlite3')
    args = parser.parse_args(argv)
    try:
        report = asyncio.run(run_live_baseline(**vars(args)))
    except Exception:
        print('验收未完成，请检查任务集、模型配置和独立输出路径。', file=sys.stderr)
        return 2
    print('任务                 状态        有效行程  修订  工具错误  耗时(秒)')
    for case in report['cases']:
        print(f"{case['id']:<20} {case['status']:<10} {'是' if case['valid_plan'] else '否'}"
              f"        {int(case['repaired'])}     {len(case['tool_failures'])}       {case['duration_sec']:.3f}")
    s = report['summary']
    print(f"总计 {s['total']}：完成 {s['completed']}，部分完成 {s['partial']}，失败 {s['failed']}；"
          f"有效行程 {s['valid_plans']}；总耗时 {s['total_duration_sec']:.3f} 秒，均耗时 {s['avg_duration_sec']:.3f} 秒")
    return 1 if s['failed'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
