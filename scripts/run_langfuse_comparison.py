"""配对运行 V1/V2。默认模拟模型与天气，只有显式开启 Langfuse 才上报追踪。"""
import argparse
import asyncio
import json
import sys
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'backend'))

from app.config import Settings
from app.models import Activity, DayPlan, PlanResult, Source, TaskMemory, TravelRequest
from app.observability import Observability
from app.providers import Providers
from app.storage import Store
from app.verifier import PlanPatch, verify_plan
from app.workflow import Workflow


BASE = ROOT / 'outputs/verifier-comparison'
START = date(2026, 12, 28)
CASES = {
    'chengdu-3d-indoor': ('成都', 3, 2, 3600, ['文化'], {'day_constraints': {
        '2026-12-29': ['不要安排户外活动，安排室内体验']}}),
    'hangzhou-2d-standard': ('杭州', 2, 2, 2600, ['美食', '文化'], {}),
    'beijing-3d-tight': ('北京', 3, 2, 2200, ['文化', '历史'], {}),
    'xian-3d-history': ('西安', 3, 2, 3000, ['历史', '博物馆'], {}),
    'suzhou-2d-avoid-climb': ('苏州', 2, 2, 2400, ['园林'], {'avoid_preferences': ['爬山']}),
    'chongqing-3d-group': ('重庆', 3, 3, 3600, ['美食', '夜景'], {}),
}
TITLES = {
    '成都': ['金沙遗址博物馆', '成都博物馆室内参观', '武侯祠'],
    '杭州': ['西湖游船', '杭帮菜博物馆'],
    '北京': ['故宫博物院', '国家博物馆', '天坛公园'],
    '西安': ['陕西历史博物馆', '秦始皇帝陵博物院', '西安碑林博物馆'],
    '苏州': ['拙政园', '苏州博物馆'],
    '重庆': ['三峡博物馆', '洪崖洞夜景', '山城火锅体验'],
}


def offline_transport(city):
    # 从正确行程反推故障初稿，两个版本收到完全相同的输入。
    days = []
    for i, title in enumerate(TITLES[city]):
        cost = 220 if city == '西安' and i == 1 else 120
        activity = Activity(title=title, start='09:00', end='11:00', cost=cost, source_ids=['s1'])
        days.append(DayPlan(date=START + timedelta(days=i), title=title,
                            activities=[activity], estimated_cost=cost))
    correct = PlanResult(summary=city, days=days, total_cost=sum(d.estimated_cost for d in days))
    draft = correct.model_copy(deep=True)
    day = draft.days[1]
    item = day.activities[0]
    if city == '杭州':
        draft.total_cost += 90
    elif city == '重庆':
        day.estimated_cost += 60
        item.source_ids.append('s1')
    elif city == '西安':
        item.description = '免费参观，门票0元'
        draft.total_cost -= item.cost
        item.cost = day.estimated_cost = 0
    else:
        item.title = day.title = {'成都': '宽窄巷子慢逛', '北京': '故宫博物院', '苏州': '天平山爬山'}[city]

    def respond(request):
        if request.url.host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 104}]})
        if request.url.host == 'api.open-meteo.com':
            return httpx.Response(200, json={'daily': {'time': [str(d.date) for d in days]}})
        assert request.url.host == 'model.invalid'
        system, user = json.loads(request.content)['messages'][:2]
        context = json.loads(user['content'])
        if 'target_dates' in context:
            result = PlanPatch(days=[d for d in days if str(d.date) in context['target_dates']])
        elif 'plan' in context:
            result = correct
        elif '行程编排师' in system['content']:
            result = draft
        else:
            result = None
        content = result.model_dump_json() if result else '{"summary":"完成","source_ids":["s1"]}'
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}],
                                         'usage': {'prompt_tokens': 100, 'completion_tokens': 50}})

    return httpx.MockTransport(respond)


def reuse_evidence(provider, snapshot):
    # 仅复用工具证据。不同检索词也只访问本题已有资料，避免二次联网取样。
    provider.restore_snapshot({k: snapshot[k] for k in ('sources', 'search_cache', 'weather_cache')})
    if provider.cache:
        search = provider.search
        pool = [s for s in snapshot['sources'] if s['kind'] == 'search']

        async def replay(node, query):
            provider.cache.setdefault(query, pool)
            return await search(node, query)

        provider.search = replay
    if provider.weather_cache:
        weather = provider.weather

        async def replay_weather(destination, start, end, node='weather'):
            if (destination, start, end) not in provider.weather_cache:
                return {'days': [], 'source_ids': [], 'warnings': ['配对资料未覆盖该地点或日期']}
            return await weather(destination, start, end, node=node)

        provider.weather = replay_weather


async def run_one(settings, obs, case_id, variant, run_id, offline, snapshot):
    city, length, size, budget, interests, memory = CASES[case_id]
    trip = TravelRequest(destination=city, start_date=START, end_date=START + timedelta(days=length - 1),
                         group_size=size, budget_total=budget, interests=interests, mode='live')
    store = Store(settings.database_path)
    task = store.create(trip, variant, 10)
    flow = Workflow(task.id, trip, store, settings, observability=obs, enable_v2_verifier=variant == 'v2',
                    trace_tags=[f'exp:{run_id}', f'variant:{variant}', f'case:{case_id}'])
    flow.memory = TaskMemory(version=int(bool(memory)), **memory)
    provider = flow.providers
    if offline:
        await provider.client.aclose()
        provider.client = httpx.AsyncClient(transport=offline_transport(city), trust_env=False)
        provider.sources = [Source(id='s1', title=city + '参观指南', url='https://example.org/trip',
                                   fetched_at=str(START), snippet='门票：110元' if city == '西安' else '开放信息')]
    elif snapshot:
        reuse_evidence(provider, snapshot)
    start = monotonic()
    await flow.run()
    duration = round(monotonic() - start, 4)
    saved = store.get(task.id)
    # 失败也留在分母中，若校验拒绝交付则复查最后一次候选行程。
    plan = saved.result
    if plan is None and flow.checkpoint_state.get('result'):
        plan = PlanResult.model_validate(flow.checkpoint_state['result'])
    issues = verify_plan(plan, trip, provider.sources, flow.memory, v2_rules=True) if plan else []
    codes = sorted({v.code for v in issues if v.severity == 'error'})
    return {
        'case_id': case_id, 'variant': variant, 'status': saved.status, 'error': saved.error,
        'self_reported_valid': saved.result is not None,
        'independent_valid': saved.result is not None and not codes,
        'independent_violation_codes': codes, 'repair_triggered': 'repair' in flow.attempts,
        'deterministic_fixed': bool(flow.deterministic_fixes), 'patch_repair_used': flow.patch_repair_used,
        'duration_sec': duration, 'repair_duration_sec': saved.nodes.get('repair', {}).get('duration') or 0,
        **provider.stats(),
    }, provider.export_snapshot()


def summarize(rows):
    def total(field):
        values = [row[field] for row in rows]
        return None if None in values else round(sum(values), 4)

    return {
        'total_cases': len(rows),
        'self_reported_valid_rate': total('self_reported_valid') / len(rows),
        'independent_valid_rate': total('independent_valid') / len(rows),
        **{k + '_count': total(k) for k in ('repair_triggered', 'deterministic_fixed', 'patch_repair_used')},
        **{'total_' + k: total(k) for k in ('model_calls', 'input_tokens', 'output_tokens', 'duration_sec')},
        'repair_duration_sec': total('repair_duration_sec'),
    }


def safe_path(path, settings):
    path = Path(path).resolve()
    for db in (Path(settings.database_path).resolve(), ROOT / 'data/travel.sqlite3'):
        protected = {db, *(Path(str(db) + suffix) for suffix in ('-wal', '-shm', '-journal'))}
        if path in protected or (path.exists() and db.exists() and path.samefile(db)):
            raise ValueError('实验路径不得指向业务数据库')
    return path


async def run_verifier_comparison(*, settings, mode='offline', limit=None, run_id=None, db_dir=None,
                                  output=None, enable_langfuse=False, confirm_paid=False) -> dict:
    if mode == 'live' and confirm_paid is not True:
        raise ValueError('真实模型对照需显式传入 --confirm-paid 确认预算后执行')
    if mode not in ('offline', 'live') or (limit is not None and limit < 1):
        raise ValueError('模式或用例数量无效')
    output = safe_path(output or BASE / 'report.json', settings)
    db_dir = safe_path(db_dir or BASE / 'dbs', settings)
    db_dir.mkdir(parents=True, exist_ok=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    cleaner = Providers(settings, True, None)
    obs = Observability.from_settings(settings) if enable_langfuse and settings.langfuse_ready else Observability()
    try:
        run_id = cleaner.clean(run_id or uuid4().hex)
        rows = []
        with TemporaryDirectory(dir=db_dir) as folder:
            for case_id in list(CASES)[:limit]:
                snapshot = None
                for variant in ('v1', 'v2'):
                    config = settings.model_copy(update={
                        'database_path': str(Path(folder) / f'{case_id}-{variant}.sqlite3')})
                    if mode == 'offline':
                        config.openai_base_url = 'https://model.invalid/v1'
                        config.openai_api_key = config.openai_model = 'offline-mock'
                    row, snapshot = await run_one(config, obs, case_id, variant, run_id, mode == 'offline', snapshot)
                    rows.append(row)
        summary = {v: summarize([r for r in rows if r['variant'] == v]) for v in ('v1', 'v2')}
        report = dict(run_id=run_id, mode=mode, results=rows, summary=summary)
        report = cleaner.clean({**report, 'markdown': render_markdown(report)})
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        return report
    finally:
        obs.shutdown()
        await cleaner.close()


def render_markdown(report):
    labels = {
        'total_cases': '用例数', 'self_reported_valid_rate': '自检通过率',
        'independent_valid_rate': '独立裁判通过率', 'repair_triggered_count': '模型修订次数',
        'deterministic_fixed_count': '确定性自修次数', 'patch_repair_used_count': '局部补丁次数',
        'total_model_calls': '模型调用次数', 'total_input_tokens': '输入 token',
        'total_output_tokens': '输出 token', 'total_duration_sec': '总耗时（秒）',
        'repair_duration_sec': '修订耗时（秒）',
    }
    lines = [f"# V1 vs V2 配对对照（{report['mode']}）", '', '| 指标 | V1 | V2 |', '|---|---:|---:|']
    summary = report['summary']
    for key, label in labels.items():
        values = [summary[v][key] for v in ('v1', 'v2')]
        if key.endswith('_rate'):
            values = [f'{n:.1%}' for n in values]
        lines.append(f'| {label} | {values[0]} | {values[1]} |')
    if report['mode'] == 'offline':
        lines.extend(['', '离线故障样例使用模拟 token 数，耗时为本地运行时间。'])
    return '\n'.join(lines) + '\n'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=['offline', 'live'], default='offline')
    parser.add_argument('--cases', type=int, dest='limit')
    parser.add_argument('--run-id')
    parser.add_argument('--output', type=Path, default=BASE / 'report.json')
    parser.add_argument('--markdown', type=Path)
    parser.add_argument('--langfuse', action='store_true', dest='enable_langfuse')
    parser.add_argument('--confirm-paid', action='store_true')
    args = vars(parser.parse_args())
    settings = Settings()
    markdown = args.pop('markdown')
    if markdown:
        markdown = safe_path(markdown, settings)
        if markdown == args['output'].resolve():
            parser.error('Markdown 和 JSON 文件路径必须不同')
    report = asyncio.run(run_verifier_comparison(settings=settings, **args))
    table = report['markdown']
    if markdown:
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text(table, encoding='utf-8')
    print(table)


if __name__ == '__main__':
    main()
