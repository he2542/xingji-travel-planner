"""固定 V2 工作流，用同一份搜索和天气证据比较模型质量、延迟与费用。"""
import argparse
import asyncio
import json
import math
import sys
from collections import Counter
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_langfuse_comparison import CASES, ROOT, START, TITLES, safe_path

from app.config import Settings
from app.models import Activity, DayPlan, PlanResult, Source, TaskMemory, TravelRequest
from app.observability import Observability
from app.providers import Providers
from app.storage import Store
from app.verifier import PlanPatch, verify_plan
from app.workflow import Workflow


BASE = ROOT / 'outputs/model-benchmark'
BENCHMARK_CASES = {
    **CASES,
    'nanjing-3d-indoor-rain': ('南京', 3, 2, 2800, ['历史', '美食'], {'day_constraints': {
        '2026-12-28': ['雨天不要安排户外活动，安排室内体验'],
        '2026-12-30': ['不要安排户外活动，安排室内体验']}}),
    'shanghai-2d-tight-solo': ('上海', 2, 1, 1200, ['文化', '城市漫步'], {}),
    'xiamen-4d-relaxed': ('厦门', 4, 2, 4800, ['海景', '文艺', '美食'], {'avoid_preferences': ['爬山']}),
    'changsha-3d-family': ('长沙', 3, 4, 4200, ['亲子', '美食', '博物馆'], {'avoid_preferences': ['酒吧', '辣']}),
}
OFFLINE_TITLES = {
    **TITLES,
    '南京': ['南京博物院', '秦淮小吃体验', '六朝博物馆'],
    '上海': ['上海博物馆', '外滩漫步'],
    '厦门': ['鼓浪屿', '沙坡尾艺术区', '环岛路看海', '闽南风味体验'],
    '长沙': ['湖南博物院', '科技馆亲子体验', '湘绣体验'],
}
DEFAULT_MODELS = {'offline': ('offline-fast', 'offline-strong'), 'live': ('qwen-flash', 'qwen-plus')}
DEFAULT_PRICING = {
    'qwen-flash': {'input': 0.15, 'output': 1.50},
    'qwen-plus': {'input': 0.80, 'output': 2.00},
    'qwen-max': {'input': 2.40, 'output': 9.60},
    'offline-fast': {'input': 0.15, 'output': 1.50},
    'offline-strong': {'input': 0.80, 'output': 2.00},
}


def evidence_queries(city):
    return {'research': f'{city} 景点开放与门票', 'budget': f'{city} 交通住宿与餐饮攻略'}


def offline_snapshot(city, length):
    queries = [*evidence_queries(city).values(), f'{city} 旅行建议']
    sources = [Source(id=f's{i}', title=query, url=f'https://example.org/trip/{i}',
                      fetched_at=str(START), snippet='门票：110元' if city == '西安' and i == 1 else query)
               for i, query in enumerate(queries, 1)]
    sources.append(Source(id='w1', kind='weather', title='Open-Meteo 模拟天气',
                          url='https://api.open-meteo.com/v1/forecast', fetched_at=str(START)))
    dates = [str(START + timedelta(days=i)) for i in range(length)]
    weather = {'source_ids': ['w1'], 'warnings': [], 'days': [
        {'time': d, 'temperature_2m_max': 12, 'temperature_2m_min': 5,
         'precipitation_probability_max': 90 if city == '南京' and i in (0, 2) else 20}
        for i, d in enumerate(dates)]}
    data = [s.model_dump(mode='json') for s in sources]
    return {'sources': data, 'search_cache': {q: [data[i]] for i, q in enumerate(queries)},
            'weather_cache': {f'{city}|{START}|{dates[-1]}': weather}}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


async def collect_evidence_snapshots(settings, case_ids, *, offline=True, evidence_path=None) -> dict[str, dict]:
    path = safe_path(evidence_path, settings) if evidence_path else None
    snapshots = json.loads(path.read_text(encoding='utf-8')) if path and path.exists() else {}
    mode = 'offline' if offline else 'live'
    case_ids = list(dict.fromkeys(case_ids))
    for case_id in case_ids:
        if case_id in snapshots and snapshots[case_id].get('mode', mode) != mode:
            raise ValueError('请为离线模拟和在线采集使用不同的证据文件')
    for case_id in case_ids:
        if case_id in snapshots:
            continue
        city, length, *_ = BENCHMARK_CASES[case_id]
        provider = Providers(settings, demo=offline, emit=lambda *args: None)
        try:
            if offline:
                snapshot = offline_snapshot(city, length)
            else:
                for node, query in evidence_queries(city).items():
                    await provider.search(node, query)
                await provider.weather(city, START, START + timedelta(days=length - 1))
                snapshot = provider.export_snapshot()
            snapshots[case_id] = provider.clean(dict(snapshot, mode=mode))
            if path:
                write_json(path, provider.clean(snapshots))
        finally:
            await provider.close()
    return {case_id: snapshots[case_id] for case_id in case_ids}


def evidence_digest(snapshot):
    data = {k: snapshot.get(k) for k in ('sources', 'search_cache', 'weather_cache')}
    return sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def reuse_evidence(provider, snapshot):
    # 空快照也覆盖两个方法。永远不调用原始搜索或天气实现。
    provider.restore_snapshot({k: snapshot[k] for k in ('sources', 'search_cache', 'weather_cache') if k in snapshot})
    provider.searches = provider.tool_calls = 0
    pool = [s.model_dump(mode='json') for s in provider.sources if s.kind == 'search']

    async def search(node, query):
        return deepcopy(provider.cache.get(query, pool))

    async def weather(destination, start, end, node='weather'):
        return deepcopy(provider.weather_cache.get((destination, start, end), {
            'days': [], 'source_ids': [], 'warnings': ['冻结资料未覆盖该地点或日期']}))

    provider.search = search
    provider.weather = weather


def offline_transport(city, model, repeat):
    days = []
    for i, title in enumerate(OFFLINE_TITLES[city]):
        activity = Activity(title=title, start='09:00', end='11:00', cost=120, source_ids=['s1'])
        days.append(DayPlan(date=START + timedelta(days=i), title=title,
                            activities=[activity], estimated_cost=activity.cost))
    correct = PlanResult(summary=city, days=days, total_cost=120 * len(days))
    draft = correct.model_copy(deep=True)
    if model == 'offline-fast':
        if city in ('杭州', '重庆'):
            draft.total_cost += 90
        else:
            title = {'成都': '宽窄巷子慢逛', '苏州': '天平山爬山', '长沙': '酒吧体验'}.get(city, days[0].title)
            draft.days[1].title = draft.days[1].activities[0].title = title
    # 固定故障节奏，保留部分修订失败的样本，供独立复核与成本统计。
    repaired = correct if repeat % 3 == 0 else draft

    def respond(request):
        assert request.url.host == 'model.invalid'
        system, user = json.loads(request.content)['messages'][:2]
        context = json.loads(user['content'])
        if 'target_dates' in context:
            result = PlanPatch(days=[d for d in repaired.days if str(d.date) in context['target_dates']])
        elif '行程编排师' in system['content']:
            result = draft
        elif 'plan' in context:
            result = repaired
        else:
            result = None
        content = result.model_dump_json() if result else '{"summary":"完成","source_ids":["s1"]}'
        return httpx.Response(200, json={'choices': [{'message': {'content': content}}],
                                         'usage': {'prompt_tokens': 100, 'completion_tokens': 50}})

    return httpx.MockTransport(respond)


def run_cost(stats, price):
    if stats['input_tokens'] is None or stats['output_tokens'] is None:
        return None
    return float(sum(stats[k + '_tokens'] * Decimal(str(price[k])) for k in ('input', 'output')) / 1_000_000)


async def run_one(settings, obs, case_id, model, repeat, run_id, offline, snapshot, price):
    city, length, size, budget, interests, memory = BENCHMARK_CASES[case_id]
    trip = TravelRequest(destination=city, start_date=START, end_date=START + timedelta(days=length - 1),
                         group_size=size, budget_total=budget, interests=interests, mode='live')
    store = Store(settings.database_path)
    task = store.create(trip, uuid4().hex, 10)
    flow = Workflow(task.id, trip, store, settings, observability=obs, enable_v2_verifier=True,
                    trace_tags=[f'exp:{run_id}', f'model:{model}', f'case:{case_id}', f'repeat:{repeat}'])
    flow.memory = TaskMemory(version=int(bool(memory)), **memory)
    provider = flow.providers
    if offline:
        await provider.client.aclose()
        provider.client = httpx.AsyncClient(transport=offline_transport(city, model, repeat), trust_env=False)
    reuse_evidence(provider, snapshot)
    start = monotonic()
    await flow.run()
    duration = round(monotonic() - start, 6)
    saved = store.get(task.id)
    plan = saved.result
    if plan is None and flow.checkpoint_state.get('result'):
        plan = PlanResult.model_validate(flow.checkpoint_state['result'])
    issues = verify_plan(plan, trip, provider.sources, flow.memory, v2_rules=True) if plan else []
    codes = sorted({v.code for v in issues if v.severity == 'error'})
    stats = provider.stats()
    usage_partial = False
    if (stats['input_tokens'] is None or stats['output_tokens'] is None) and (
            provider.input_tokens > 0 or provider.output_tokens > 0):
        # 瞬时网络重试后将已成功调用的观测 Token 保留，避免单次抖动中断整批预算统计。
        stats = {**stats, 'input_tokens': provider.input_tokens, 'output_tokens': provider.output_tokens}
        usage_partial = True
    # saved.nodes 只保留最后一次校验，按事件累计多次校验的耗时。
    durations = Counter()
    for event in store.events(task.id):
        if event['type'] == 'node_completed':
            durations[event['node_id']] += event['data']['duration']
    failed = [k for k, v in saved.nodes.items() if v['status'] == 'failed']
    for node in failed:
        durations[node] += saved.nodes[node].get('duration') or 0
    return {
        'case_id': case_id, 'model': model, 'repeat': repeat, 'status': saved.status, 'error': saved.error,
        'failed_node': next(iter(failed), None), 'valid': saved.result is not None and not codes,
        'self_reported_valid': saved.result is not None, 'violation_codes': codes,
        'repair_triggered': 'repair' in flow.attempts, 'deterministic_fixed': bool(flow.deterministic_fixes),
        'patch_repair_used': flow.patch_repair_used, 'duration_sec': duration, 'node_durations': dict(durations),
        **stats, 'usage_partial': usage_partial, 'cost_cny': run_cost(stats, price),
        'plan_summary': {'summary': plan.summary[:200], 'days': len(plan.days), 'total_cost': plan.total_cost,
                         'day_titles': [d.title for d in plan.days],
                         'activity_count': sum(len(d.activities) for d in plan.days)} if plan else None,
    }


def total(rows, field):
    values = [r[field] for r in rows]
    if None in values:
        return None
    if field == 'cost_cny':
        return float(sum(Decimal(str(v)) for v in values))
    return sum(values)


def summarize_model(rows, repeats):
    n = len(rows)
    counts = Counter(r['case_id'] for r in rows)
    passed = Counter(r['case_id'] for r in rows if r['valid'])
    valid = passed.total()
    pass_3 = [math.comb(passed[k], 3) / math.comb(m, 3) for k, m in counts.items() if repeats >= 3 and m >= 3]
    times = sorted(r['duration_sec'] for r in rows)
    cost = total(rows, 'cost_cny')

    def percentile(p):
        if not times:
            return None
        pos = (n - 1) * p
        lo, hi = math.floor(pos), math.ceil(pos)
        return times[lo] + (times[hi] - times[lo]) * (pos - lo)

    def rate(key):
        return sum(bool(r.get(key)) for r in rows) / n if n else None

    return {
        'total_runs': n, 'unique_cases': len(counts), 'valid_runs': valid, 'pass_at_1': rate('valid'),
        'pass_3': fmean(pass_3) if pass_3 else None,
        'all_pass_rate': fmean(passed[k] == m for k, m in counts.items()) if counts else None,
        'latency_mean_sec': fmean(times) if n else None, 'latency_p50_sec': percentile(.5),
        'latency_p95_sec': percentile(.95), 'latency_max_sec': max(times, default=None),
        'avg_model_calls': total(rows, 'model_calls') / n if n else None,
        'total_input_tokens': total(rows, 'input_tokens'), 'total_output_tokens': total(rows, 'output_tokens'),
        'repair_rate': rate('repair_triggered'), 'deterministic_fix_rate': rate('deterministic_fixed'),
        'patch_repair_rate': rate('patch_repair_used'), 'total_cost_cny': cost,
        'cost_per_1000_runs_cny': cost / n * 1000 if n and cost is not None else None,
        'cost_per_1000_valid_cny': cost / valid * 1000 if valid and cost is not None else None,
        'failed_nodes': dict(Counter(r['failed_node'] for r in rows if r.get('failed_node'))),
        'violation_counts': dict(Counter(code for r in rows for code in r.get('violation_codes', []))),
    }


def render_markdown(report):
    def fmt(value, spec='.4f'):
        return format(value, spec) if value is not None else '—'

    summary = report['summary']
    lines = [f"# V2 多模型选型（{report['mode']}）", '', f"实验 {report['run_id']}，共 {len(report['results'])} 次运行。"]
    if report['mode'] == 'offline':
        lines.append('离线模拟使用固定故障与模拟 Token，耗时为本地工作流运行时间，费用为估算值。')
    if report['budget_stopped']:
        reason = '模型用量缺失' if report['total_cost_cny'] is None else '累计费用达到预算上限'
        lines.append(f'{reason}，已停止派发。统计包含停发前已启动并完成的任务。')
    lines += ['', '| 模型 | 通过率 | Pass^3 | P50 秒 | P95 秒 | Max 秒 | 平均调用 | 千次任务花费（元） | 千次成功花费（元） |',
              '|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for model, s in summary.items():
        cells = [model, fmt(s['pass_at_1'], '.1%'), fmt(s['pass_3'], '.1%'),
                 *(fmt(s[f'latency_{key}_sec']) for key in ('p50', 'p95', 'max')),
                 fmt(s['avg_model_calls'], '.2f'), fmt(s['cost_per_1000_runs_cny']), fmt(s['cost_per_1000_valid_cny'])]
        lines.append('| ' + ' | '.join(cells) + ' |')
    lines += ['', '非流式调用，无 TTFT。耗时不含证据采集，分位数按 (n−1)×p 线性插值。',
              'Pass^3 为每题 C(通过数, 3) / C(运行数, 3) 的均值，仅计运行至少三次的题。千次成功花费计入失败与修订。',
              '', '## 场景通过数 / 运行数', '', '| 场景 | ' + ' | '.join(summary) + ' |', '|---|' + '---:|' * len(summary)]
    counts = Counter((r['case_id'], r['model']) for r in report['results'])
    passed = Counter((r['case_id'], r['model']) for r in report['results'] if r['valid'])
    for case_id in report['case_ids']:
        cells = [f'{passed[case_id, m]}/{counts[case_id, m]}' if counts[case_id, m] else '—' for m in summary]
        lines.append('| ' + ' | '.join([case_id, *cells]) + ' |')
    lines += ['', '## 失败节点与违规码', '', '| 模型 | 失败节点（次数） | 违规码（次数） |', '|---|---|---|']
    for model, s in summary.items():
        cells = ['、'.join(f'{k}（{v}）' for k, v in s[key].items()) or '—'
                 for key in ('failed_nodes', 'violation_counts')]
        lines.append('| ' + ' | '.join([model, *cells]) + ' |')
    lines += ['', '## 模型单价（元 / 百万 Token）', '', '默认采用中国内地北京地域非思考模式单价。下表列出本次计价，'
              '仅计模型 Token。用量缺失时相关费用显示为 —。', '', '| 模型 | 输入 | 输出 |', '|---|---:|---:|']
    for model, price in report['pricing'].items():
        lines.append(f"| {model} | {price['input']} | {price['output']} |")
    return '\n'.join(lines) + '\n'


def select_cases(mode, limit, confirm_paid):
    if mode == 'live' and confirm_paid is not True:
        raise ValueError('真实模型对照需显式传入 --confirm-paid 确认预算后执行')
    if mode not in DEFAULT_MODELS:
        raise ValueError('模式无效')
    if limit is not None and (type(limit) is not int or not 1 <= limit <= len(BENCHMARK_CASES)):
        raise ValueError('用例数量无效')
    return list(BENCHMARK_CASES)[:limit]


def resolve_pricing(models, pricing):
    if pricing is None:
        pricing = {}
    if not isinstance(pricing, dict):
        raise ValueError('价格表须为 JSON 对象')
    prices = {}
    for model in models:
        override = pricing.get(model, {})
        if not isinstance(override, dict):
            raise ValueError('模型价格须为 JSON 对象')
        price = {**DEFAULT_PRICING.get(model, {}), **override}
        if set(price) != {'input', 'output'} or any(
                type(v) not in (float, int) or not math.isfinite(v) or v < 0 for v in price.values()):
            raise ValueError('每个模型均须提供非负且有限的 input 和 output 单价')
        prices[model] = price
    return prices


def output_paths(settings, mode, output, evidence_path, markdown=None):
    output = safe_path(output or BASE / mode / 'report.json', settings)
    checkpoint = safe_path(output.with_suffix('.jsonl'), settings)
    evidence = safe_path(evidence_path or output.with_suffix('.evidence.json'), settings)
    paths = [output, checkpoint, evidence]
    if markdown:
        paths.append(safe_path(markdown, settings))
    for i, path in enumerate(paths):
        if path in paths[:i] or any(path.exists() and p.exists() and path.samefile(p) for p in paths[:i]):
            raise ValueError('报告、检查点、证据和 Markdown 文件路径必须不同')
    return output, checkpoint, evidence


def read_checkpoint(path):
    # 中断可能留下半行。只容忍文件末尾未换行的残片，正文损坏直接报错。
    rows = {}
    with path.open('rb+') as stream:
        while line := stream.readline():
            try:
                row = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if line.endswith(b'\n') or not line.startswith(b'{'):
                    raise
                stream.truncate(stream.tell() - len(line))
                break
            key = (row['case_id'], row['model'], row['repeat'])
            if key in rows:
                raise ValueError('检查点中存在重复样本')
            rows[key] = row
            if not line.endswith(b'\n'):
                stream.write(b'\n')
    return rows


async def run_model_benchmark(settings, mode='offline', models=DEFAULT_MODELS['offline'], limit=None,
                              repeats=3, concurrency=1, run_id=None, db_dir=None, output=None,
                              evidence_path=None, pricing=None, budget_cap=None, enable_langfuse=False,
                              confirm_paid=False, resume=False) -> dict:
    case_ids = select_cases(mode, limit, confirm_paid)
    if any(type(v) is not int or v < 1 for v in (repeats, concurrency)):
        raise ValueError('repeats 和 concurrency 必须为正整数')
    if not models or isinstance(models, str) or any(not isinstance(m, str) or not m.strip() for m in models):
        raise ValueError('models 必须包含有效模型名')
    if len(set(models)) != len(models):
        raise ValueError('models 不得重复')
    if budget_cap is not None and (not math.isfinite(budget_cap) or budget_cap < 0):
        raise ValueError('budget_cap 必须为有限非负数')
    prices = resolve_pricing(models, pricing)
    output, checkpoint, evidence = output_paths(settings, mode, output, evidence_path)
    db_dir = safe_path(db_dir or output.parent / 'dbs', settings)
    if db_dir in (output, checkpoint, evidence):
        raise ValueError('数据库目录不能与实验文件同名')
    jobs = [(case, model, i) for case in case_ids for i in range(1, repeats + 1) for model in models]
    done = read_checkpoint(checkpoint) if resume and checkpoint.exists() else {}
    cleaner = Providers(settings, True, None)
    obs = Observability.from_settings(settings) if enable_langfuse and settings.langfuse_ready else Observability()
    try:
        previous = next(iter(done.values()), {})
        run_id = cleaner.clean(run_id or previous.get('run_id') or uuid4().hex)
        if not done.keys() <= set(jobs) or any(
                r['mode'] != mode or r['run_id'] != run_id or r['price'] != prices[r['model']] for r in done.values()):
            raise ValueError('检查点与本次实验的样本范围、模式、标识或单价不匹配')
        pending = [key for key in jobs if key not in done]
        offline = mode == 'offline'
        semaphore = asyncio.Semaphore(concurrency)
        cap = Decimal(str(budget_cap)) if budget_cap is not None else None
        spent = Decimal(0)
        snapshots = {}
        digests = {}

        def account(cost):
            nonlocal spent
            spent = spent + Decimal(str(cost)) if spent is not None and cost is not None else None

        for row in done.values():
            account(row['cost_cny'])

        def budget_stopped():
            return cap is not None and (spent is None or spent >= cap)

        async def execute(case_id, model, repeat):
            try:
                config = settings.model_copy(update={
                    'openai_model': model, 'database_path': str(Path(folder) / f'{uuid4().hex}.sqlite3')})
                if offline:
                    config.openai_base_url = 'https://model.invalid/v1'
                    config.openai_api_key = 'offline-mock'
                row = await run_one(config, obs, case_id, model, repeat, run_id, offline,
                                    snapshots[case_id], prices[model])
                row = cleaner.clean(dict(row, run_id=run_id, mode=mode, price=prices[model],
                                         evidence_sha256=digests[case_id]))
                # 同一事件循环中先落盘和计费，再释放下一个派发名额。
                stream.write(json.dumps(row, ensure_ascii=False) + '\n')
                stream.flush()
                done[case_id, model, repeat] = row
                account(row['cost_cny'])
            finally:
                semaphore.release()

        output.parent.mkdir(parents=True, exist_ok=True)
        db_dir.mkdir(parents=True, exist_ok=True)
        if pending and not budget_stopped():
            needed = {key[0] for key in pending}
            # 续跑同一题的其他模型或轮次前先校验原始证据，避免重新采样污染配对。
            if done:
                existing = json.loads(evidence.read_text(encoding='utf-8')) if evidence.exists() else {}
                for row in done.values():
                    case = row['case_id']
                    if case in needed and evidence_digest(existing.get(case, {})) != row['evidence_sha256']:
                        raise ValueError('续跑所需的冻结证据已缺失或发生变化')
            snapshots = await collect_evidence_snapshots(settings, [k[0] for k in pending],
                                                         offline=offline, evidence_path=evidence)
            digests = {k: evidence_digest(v) for k, v in snapshots.items()}
        with TemporaryDirectory(dir=db_dir) as folder, checkpoint.open('a' if resume else 'w', encoding='utf-8') as stream:
            async with asyncio.TaskGroup() as group:
                for key in pending:
                    await semaphore.acquire()
                    if budget_stopped():
                        semaphore.release()
                        break
                    group.create_task(execute(*key))

        rows = [done[key] for key in jobs if key in done]
        summary = {m: summarize_model([r for r in rows if r['model'] == m], repeats) for m in models}
        report = dict(run_id=run_id, mode=mode, case_ids=case_ids, models=list(models), repeats=repeats,
                      concurrency=concurrency, pricing=prices, budget_cap=budget_cap, budget_stopped=budget_stopped(),
                      total_cost_cny=float(spent) if spent is not None else None, results=rows, summary=summary)
        report = cleaner.clean({**report, 'markdown': render_markdown(report)})
        write_json(output, report)
        return report
    finally:
        obs.shutdown()
        await cleaner.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=DEFAULT_MODELS, default='offline')
    parser.add_argument('--models', help='逗号分隔的模型名称')
    parser.add_argument('--cases', type=int, dest='limit')
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--concurrency', type=int, default=2)
    parser.add_argument('--run-id')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--markdown', type=Path)
    parser.add_argument('--evidence', type=Path, dest='evidence_path')
    parser.add_argument('--pricing-json', help='价格表 JSON 字符串或文件路径')
    parser.add_argument('--budget-cap', type=float, help='累计费用达到此金额（元）后停止派发，已启动任务继续完成')
    parser.add_argument('--langfuse', action='store_true', dest='enable_langfuse')
    parser.add_argument('--confirm-paid', action='store_true')
    parser.add_argument('--resume', action='store_true')
    parser.add_argument('--freeze-only', action='store_true')
    args = vars(parser.parse_args())
    settings = Settings()
    mode = args['mode']
    markdown = args.pop('markdown')
    try:
        case_ids = select_cases(mode, args['limit'], args['confirm_paid'])
        _, _, evidence = output_paths(settings, mode, args['output'], args['evidence_path'], markdown)
        if args.pop('freeze_only'):
            asyncio.run(collect_evidence_snapshots(settings, case_ids, offline=mode == 'offline', evidence_path=evidence))
            print(f'已冻结 {len(case_ids)} 个场景的证据')
            return
        models = args['models']
        args['models'] = DEFAULT_MODELS[mode] if models is None else [m.strip() for m in models.split(',')]
        raw = args.pop('pricing_json')
        if raw is not None:
            args['pricing'] = json.loads(raw if raw.lstrip().startswith('{') else Path(raw).read_text(encoding='utf-8'))
        report = asyncio.run(run_model_benchmark(settings, **args))
    except ValueError as exc:
        parser.error(str(exc))
    if markdown:
        markdown.parent.mkdir(parents=True, exist_ok=True)
        markdown.write_text(report['markdown'], encoding='utf-8')
    print(report['markdown'])


if __name__ == '__main__':
    main()
