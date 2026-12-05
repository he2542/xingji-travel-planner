"""Offline deterministic orchestration experiment. No model/provider imports."""
from copy import deepcopy
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
LIMITS = {'calls': 12, 'tool_timeout': 8, 'retries': 1, 'deadline': 50, 'repairs': 1, 'handoff_seconds': 2}
REQUEST = {'destination': '杭州（合成场景）', 'dates': ['2026-12-10'], 'people': 2,
           'preference': '优先博物馆，允许以公园替代；必去要求由各任务指定'}


def closed(case, clock):
    return case.get('closure_at') is not None and clock >= case['closure_at']


def oracle(case, tool, clock):
    if tool in ('catalogue', 'availability'):
        return {'museum_open': not closed(case, clock), 'museum_total': 220, 'park_total': 0,
                'source': 'fixture://attractions', 'observed_at': clock}
    if tool == 'hotel':
        return {'hotel_total': 300, 'meals_transport_total': 120, 'source': 'fixture://costs'}
    return {'forecast': '合成阴天；携带雨具', 'source': 'fixture://weather'}


def propose(case, evidence):
    # Same bounded planner for both schedulers. Candidate preference order is explicit.
    if 'hotel' not in evidence or 'catalogue' not in evidence:
        return {'status': 'failed', 'reason': '必要工具未返回，停止生成'}
    base = evidence['hotel']['hotel_total'] + evidence['hotel']['meals_transport_total']
    info = evidence.get('availability', evidence['catalogue'])
    choices = ['museum'] if case.get('must_museum') else ['museum', 'park']
    for place in choices:
        if place == 'museum' and not info['museum_open']:
            continue
        total = base + info[f'{place}_total']
        if total <= case['budget']:
            return {'status': 'completed', 'days': [{'date': REQUEST['dates'][0], 'activities': [
                {'place': place, 'start': 9, 'end': 12, 'cost': info[f'{place}_total']}]}],
                'hotel': evidence['hotel']['hotel_total'], 'meals_transport': evidence['hotel']['meals_transport_total'],
                'total': total, 'weather': evidence.get('weather'),
                'missing': [] if 'weather' in evidence else ['天气资料未取得']}
    return {'status': 'infeasible', 'reason': '预算与必选活动不能同时满足', 'minimum_total': base + (220 if case.get('must_museum') else 0)}


def grade(case, plan, clock):
    """Independent truth-based grader; never trusts reported total or agent verdict."""
    if plan.get('status') != 'completed':
        min_cost = 640 if case.get('must_museum') else 420
        impossible = case['budget'] < min_cost or (case.get('must_museum') and closed(case, clock))
        return {'checks': {}, 'valid_plan': False,
                'correct_infeasible': plan.get('status') == 'infeasible' and impossible,
                'errors': [plan.get('reason', '没有有效计划')]}
    days = plan.get('days', [])
    activities = [a for d in days for a in d.get('activities', [])]
    known = all(a.get('place') in ('museum', 'park') for a in activities)
    truth_total = 420 + sum(220 if a.get('place') == 'museum' else 0 for a in activities)
    checks = {
        '总时限': clock <= LIMITS['deadline'],
        '日期覆盖': sorted(d.get('date') for d in days) == REQUEST['dates'],
        '每日活动': bool(days) and all(d.get('activities') for d in days),
        '时间不冲突': all(0 <= a['start'] < a['end'] <= 24 for a in activities) and all(
            a['end'] <= b['start'] for d in days for a, b in zip(sorted(d['activities'], key=lambda x:x['start']), sorted(d['activities'], key=lambda x:x['start'])[1:])),
        '景点营业': known and all(a['place'] != 'museum' or not closed(case, clock) for a in activities),
        '费用加总': known and plan.get('hotel') == 300 and plan.get('meals_transport') == 120 and
                     all(a.get('cost') == (220 if a['place'] == 'museum' else 0) for a in activities) and plan.get('total') == truth_total,
        '全体预算': truth_total <= case['budget'],
        '必选偏好': not case.get('must_museum') or any(a['place'] == 'museum' for a in activities),
    }
    return {'checks': checks, 'valid_plan': all(checks.values()), 'correct_infeasible': False,
            'errors': [name for name, passed in checks.items() if not passed]}


def run(case, strategy, seed, handoff_seconds=2):
    if strategy not in ('single', 'multi'):
        raise ValueError('Unknown strategy')
    started = perf_counter()
    events, evidence = [], {}
    clock, calls, attempts, had_fault = 0, 0, {}, False
    plan = None

    def emit(kind, node, start, end, data):
        events.append({'type': kind, 'node': node, 'start': start, 'end': end, 'data': deepcopy(data),
                       'state': {'evidence': deepcopy(evidence), 'plan': deepcopy(plan)}})

    def tool(name, start):
        nonlocal calls, had_fault
        attempts[name] = attempts.get(name, 0) + 1
        attempt = attempts[name]
        if calls >= LIMITS['calls']:
            emit('quota', name, start, start, {'reason': '调用额度用尽'})
            return start, None
        calls += 1
        # Perturbations are keyed to scenario/tool/attempt, never to strategy or call order.
        jitter = int(sha256(f'{case["id"]}:{seed}:{name}:{attempt}'.encode()).hexdigest()[:4], 16) % 3 * .25
        normal_duration = (1 if name == 'availability' else case['latency']) + jitter
        timeout = (name == case.get('timeout_tool') and attempt <= case.get('timeout_attempts', 0)) or normal_duration > LIMITS['tool_timeout']
        duration = LIMITS['tool_timeout'] if timeout else normal_duration
        end = min(start + duration, LIMITS['deadline'])
        if timeout or start + duration > LIMITS['deadline']:
            had_fault = True
            emit('timeout', name, start, end, {'attempt': attempt, 'input': {'destination': REQUEST['destination']}, 'error': '工具超时', 'retry_allowed': attempt <= LIMITS['retries']})
            return end, None
        value = oracle(case, name, end)
        emit('tool_result', name, start, end, {'attempt': attempt, 'input': {'destination': REQUEST['destination']}, 'output': value})
        return end, value

    emit('request', '需求', 0, 0, {'request': REQUEST, 'case': case, 'limits': {**LIMITS, 'handoff_seconds': handoff_seconds}})
    names = ['catalogue', 'hotel', 'weather']
    batches = [[n] for n in names] if strategy == 'single' else [names[:2], names[2:]]
    if strategy == 'multi':
        emit('handoff', '调度', 0, handoff_seconds, {'agents': ['景点', '住宿费用', '天气'], 'max_parallel': 2})
        clock = handoff_seconds
    for batch in batches:
        batch_start, completions = clock, []
        for name in batch:
            end, value = tool(name, batch_start)
            if value is None and end < LIMITS['deadline']:
                end, value = tool(name, end)
            completions.append((end, name, value))
        for end, name, value in sorted(completions):
            if value is not None:
                evidence[name] = value
            emit('merge', name, end, end, {'available': value is not None})
        clock = max(end for end, _, _ in completions)
    if strategy == 'multi':
        emit('handoff', '汇合', clock, clock + handoff_seconds, {'evidence_keys': sorted(evidence)})
        clock += handoff_seconds
    plan = propose(case, evidence)
    emit('proposal', '编排', clock, clock, {'output': plan})
    if plan['status'] == 'completed':
        clock, fresh = tool('availability', clock)
        if fresh is None and clock < LIMITS['deadline']:
            clock, fresh = tool('availability', clock)
        if fresh is not None:
            evidence['availability'] = fresh
        judged = grade(case, plan, clock)
        emit('validation', '规则校验', clock, clock, judged)
        if not judged['valid_plan'] and fresh is not None:
            had_fault = True
            plan = propose(case, evidence)
            emit('repair', '修订', clock, clock, {'output': plan, 'cause': judged['errors'], 'attempt': 1})
    judged = grade(case, plan, clock)
    timeout_seen = any(e['type'] == 'timeout' for e in events)
    fault = had_fault or timeout_seen
    judged.update({'simulated_seconds': clock, 'tool_calls': calls,
                   'fault_observed': fault, 'recovered': (judged['valid_plan'] or judged['correct_infeasible']) if fault else None,
                   'deadline_ok': clock <= LIMITS['deadline']})
    emit('final', '交付', clock, clock, {'plan': plan, 'metrics': judged})
    events.sort(key=lambda e:(e['end'], e['start']))
    for seq, event in enumerate(events, 1):
        event['seq'] = seq
        event['id'] = f'{case["id"]}:{seed}:{strategy}:{seq}'
    # Reconstruct snapshots in completion order, including concurrent tool results.
    snapshot = {'evidence': {}, 'plan': None}
    for event in events:
        if event['type'] == 'tool_result':
            snapshot['evidence'][event['node']] = event['data']['output']
        if event['type'] in ('proposal', 'repair'):
            snapshot['plan'] = event['data']['output']
        if event['type'] == 'final':
            snapshot['plan'] = event['data']['plan']
        event['state'] = deepcopy(snapshot)
    return {'strategy': strategy, 'seed': seed, 'metrics': judged, 'plan': plan, 'events': events,
            'engine_wall_ms': round((perf_counter() - started) * 1000, 3)}


def compare(a, b, field, lower=False):
    x, y = a['metrics'][field], b['metrics'][field]
    if x == y:
        return 'tie'
    return 'single' if (x < y if lower else x > y) else 'multi'


def suite():
    fixture = ROOT / 'evaluations/fixtures.json'
    data = json.loads(fixture.read_text(encoding='utf-8'))
    pairs = []
    for case in data['cases']:
        for seed in (11, 23, 47):
            a, b = (run(case, mode, seed) for mode in ('single', 'multi'))
            pairs.append({'id': f'{case["id"]}-{seed}', 'case': case, 'seed': seed, 'runs': [a, b],
                          'comparison': {'constraints': compare(a,b,'valid_plan'),
                                         'speed': compare(a,b,'simulated_seconds', True),
                                         'speed_comparable': a['metrics']['valid_plan'] and b['metrics']['valid_plan']}})
    summary = {}
    for mode in ('single', 'multi'):
        runs = [r for p in pairs for r in p['runs'] if r['strategy'] == mode]
        faults = [r for r in runs if r['metrics']['fault_observed']]
        summary[mode] = {'runs': len(runs), 'valid_plans': sum(r['metrics']['valid_plan'] for r in runs),
                         'correct_infeasible': sum(r['metrics']['correct_infeasible'] for r in runs),
                         'fault_runs': len(faults), 'recovered': sum(r['metrics']['recovered'] for r in faults),
                         'speed_wins_on_valid_pairs': sum(p['comparison']['speed_comparable'] and p['comparison']['speed'] == mode for p in pairs)}
    sensitivity = []
    for overhead in (0, 2, 4):
        counts = {'single': 0, 'multi': 0, 'tie': 0, 'comparable': 0}
        for case in data['cases']:
            for seed in (11,23,47):
                a,b = (run(case,mode,seed,overhead) for mode in ('single','multi'))
                if a['metrics']['valid_plan'] and b['metrics']['valid_plan']:
                    counts[compare(a,b,'simulated_seconds',True)] += 1
                    counts['comparable'] += 1
        sensitivity.append({'handoff_seconds':overhead, **counts})
    return {'version': data['version'], 'fixture_sha256': sha256(fixture.read_bytes()).hexdigest(),
            'engine_sha256': sha256(Path(__file__).read_bytes()).hexdigest(), 'sensitivity': sensitivity,
            'mode': 'offline-simulation', 'limits': LIMITS, 'seeds': [11,23,47], 'summary': summary, 'pairs': pairs}


def main():
    report = suite()
    target = ROOT / 'frontend/src/evaluation/report.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    rows = []
    for mode, label in [('single','单 Agent'), ('multi','多 Agent')]:
        s = report['summary'][mode]
        rows.append(f'| {label} | {s["valid_plans"]}/{s["runs"]} | {s["correct_infeasible"]}/{s["runs"]} | {s["recovered"]}/{s["fault_runs"]} | {s["speed_wins_on_valid_pairs"]} |')
    examples = []
    for id in ['simple-11','slow-tools-11','closure-11','impossible-11','timeout-always-11']:
        p = next(p for p in report['pairs'] if p['id'] == id)
        a,b = p['runs']
        examples.append(f'- [`{id}`](http://127.0.0.1:5173/travel/lab?pair={id})（{p["case"]["name"]}）：单 Agent {a["metrics"]["simulated_seconds"]} 模拟秒，多 Agent {b["metrics"]["simulated_seconds"]} 模拟秒；状态 {a["plan"]["status"]}/{b["plan"]["status"]}。回放定位 request → tool_result/timeout → validation/repair → final。')
    blog = '''# 单 Agent 什么时候更快？一次可回放的模拟对照

这次在行迹的本地实验室运行了一个配对实验：9 个合成旅行任务，每个任务用 3 个固定种子扰动工具延迟，两种策略共 54 次执行。没有调用模型、搜索或付费接口。这里的 Agent 是确定性规划策略；测到的是调度、校验与恢复机制，不是语言模型的旅行知识。

单 Agent 依次查询景点、住宿费用、天气；多 Agent 由三个专业角色查询，最多两路并行，分派与汇合各花 2 模拟秒。它们共用选点函数、合成费用真值表、闭馆时间、调用额度和重试规则。多 Agent 没有额外工具预算，单 Agent 也没有被移除修订能力。结果由独立评分器核对日期、时间冲突、营业状态、费用、预算与必选偏好。共享规划器使本实验聚焦调度，不引入专业角色推理能力的差别。

## 实际运行结果（模拟数据）

| 策略 | 有效计划 | 正确报告无解 | 观测故障后恢复 | 双方有效时更快的配对数 |
|---|---:|---:|---:|---:|
''' + '\n'.join(rows) + '''

“正确报告无解”与“交付有效计划”分别统计。持续住宿超时会阻止计划交付，安全停止不计作恢复成功。没有故障的任务不进入恢复分母。速度只在双方都提供有效计划时比较；页面同时保留失败执行的时间供排查。

## 可以点开的反例

''' + '\n'.join(examples) + '''

## 协作开销会改变胜负

分派与汇合开销是模拟输入，不是测出的模型延迟。保持任务和种子不变，另做 0、2、4 秒敏感性复算：

| 每次分派/汇合开销 | 单 Agent 更快 | 多 Agent 更快 | 平局 | 双方有效配对 |
|---|---:|---:|---:|---:|
''' + '\n'.join(f'| {s["handoff_seconds"]} | {s["single"]} | {s["multi"]} | {s["tie"]} | {s["comparable"]} |' for s in report['sensitivity']) + '''

默认统计只对应 2 秒配置，不能用这组模拟胜率推断真实部署中的速度排名。敏感性结果不混入上方 54 次主实验的分母。

轻量任务中，节约的并行时间不足以抵消分派、汇合开销，单 Agent 更快。这是对“多 Agent 必然更快”的反例。慢查询任务体现并行的收益。闭馆案例必须查看校验与修订事件，不能仅凭流程显示完成就认为约束得到满足；不可解预算案例应解释冲突而不是编造便宜门票。持续超时则展示两种策略共有的失败边界。

## 怎样复算

项目根目录运行 `.venv/Scripts/python.exe evaluations/engine.py`，然后运行本地前端，在 `/travel/lab` 查看配对数据、逐事件输入输出与历史状态。固定 fixture SHA256 保存在 `frontend/src/evaluation/report.json`。回放读取该静态文件，不重新执行工具；生产构建不注册实验路由。生成器重新运行会更新墙钟耗时字段，模拟结果和事件保持可复现。

本组样本是专门设计的故障集，三个种子只是延迟敏感性检查，不是独立真实用户样本。模拟秒来自声明的工具时延与协作开销；引擎墙钟毫秒另列，二者都不代表真实模型响应速度。真实模型选工具、提取参数及跨 Agent 信息传递的能力，需在后续独立实验中检验。

方法参考：[OpenAI Evaluation best practices](https://developers.openai.com/api/docs/guides/evaluation-best-practices)。采用明确任务与指标、边界案例、可执行评分和步骤级检查；架构选择由评测结果决定。
'''
    (ROOT / 'docs/blog').mkdir(exist_ok=True)
    (ROOT / 'docs/blog/single-vs-multi-agent.md').write_text(blog, encoding='utf-8')
    print(json.dumps({'summary':report['summary'], 'report':str(target)}, ensure_ascii=False))


if __name__ == '__main__':
    main()
