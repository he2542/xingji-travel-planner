"""离线评估函数。只读取量表和源码，不导入或执行工作流。"""
import ast
import json
import math
import random
from collections import Counter, defaultdict
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from statistics import fmean

import yaml


ROOT = Path(__file__).resolve().parents[1]
DEV_CASE_IDS = frozenset({
    'chengdu-3d-indoor', 'hangzhou-2d-standard', 'beijing-3d-tight',
    'xian-3d-history', 'suzhou-2d-avoid-climb', 'chongqing-3d-group',
})
HOLDOUT_CASE_IDS = frozenset({
    'nanjing-3d-indoor-rain', 'shanghai-2d-tight-solo', 'xiamen-4d-relaxed', 'changsha-3d-family',
})
_CITIES = ('武汉', '广州', '深圳', '青岛', '洛阳', '昆明', '大理', '桂林', '福州', '哈尔滨', '天津', '泉州',
           '无锡', '宁波', '南昌', '大连', '济南', '合肥', '兰州', '贵阳', '沈阳', '太原', '郑州', '珠海')


def case_split(case_id: str) -> str:
    if case_id in DEV_CASE_IDS:
        return 'dev'
    return 'holdout' if case_id in HOLDOUT_CASE_IDS else 'parametric'


def generate_parametric_cases(seed: int = 42, count: int = 12) -> dict[str, tuple]:
    """每轮城市不放回抽取，增大 count 时保留已有题目的内容和顺序。"""
    if type(count) is not int or count < 0:
        raise ValueError('parametric 必须是非负整数')
    rng = random.Random(seed)
    cases = {}
    pool = []
    for i in range(1, count + 1):
        if not pool:
            pool = rng.sample(_CITIES, len(_CITIES))
        city = pool.pop()
        length, size = rng.randint(2, 4), rng.randint(1, 4)
        budget = length * size * rng.choice((300, 500, 800))
        interests = rng.sample(('美食', '历史', '博物馆', '亲子', '文艺', '夜景', '建筑'), rng.randint(1, 3))
        memory = {}
        constraint = rng.choice(('none', 'indoor', 'rain', '爬山', '酒吧'))
        if constraint in ('indoor', 'rain'):
            rainy = constraint == 'rain'
            days = rng.sample(range(length), 2 if rainy else 1)
            rule = ('雨天' if rainy else '') + '不要安排户外活动，安排室内体验'
            memory['day_constraints'] = {
                str(date(2026, 12, 28) + timedelta(days=d)): [rule] for d in sorted(days)
            }
        elif constraint != 'none':
            memory['avoid_preferences'] = [constraint]
        cases[f'param-{i:02d}'] = (city, length, size, budget, interests, memory)
    return cases


def pass_at_k(passed: int, total: int, k: int) -> float | None:
    if total < k:
        return None
    if total - passed < k:
        return 1.0
    return 1.0 - math.comb(total - passed, k) / math.comb(total, k)


def pass_pow_k(passed: int, total: int, k: int) -> float | None:
    if total < k:
        return None
    return math.comb(passed, k) / math.comb(total, k)


def compute_trajectory_metrics(rows: list[dict]) -> dict:
    """前三个比率以全部运行为分母，冗余调用占比仅统计有效运行。"""
    valid = [r for r in rows if r['valid']]
    direct = [r for r in valid if not r.get('repair_triggered')]
    clean = sum(not r.get('deterministic_fixed') for r in direct)
    lean = sum(not r.get('failed_node') and r.get('model_calls', math.inf) <= 5 for r in direct)
    excess = sum(r.get('model_calls', 0) >= 7 for r in valid)
    durations = defaultdict(list)
    for row in rows:
        for node, seconds in row.get('node_durations', {}).items():
            if seconds is not None:
                durations[node].append(seconds)
    return {
        'no_repair_valid_rate': len(direct) / len(rows) if rows else None,
        'clean_first_pass_rate': clean / len(rows) if rows else None,
        'lean_trajectory_rate': lean / len(rows) if rows else None,
        'excess_call_valid_count': excess,
        'excess_call_valid_ratio': excess / len(valid) if valid else None,
        'avg_node_durations': {node: fmean(values) for node, values in durations.items()},
    }


def compute_split_metrics(rows: list[dict]) -> dict:
    groups = defaultdict(list)
    for row in rows:
        groups[case_split(row['case_id'])].append(row['valid'])
    return {split: {'total_runs': len(flags), 'valid_runs': sum(flags), 'pass_at_1': fmean(flags)}
            for split, flags in groups.items()}


def load_rubric(path: Path | None = None) -> dict:
    return yaml.safe_load((path or ROOT / 'evaluations/rubric.yaml').read_text(encoding='utf-8'))


def score_with_rubric(row: dict, rubric: dict) -> dict:
    veto = {code for rule in rubric['veto_rules'] if rule['veto']
            for code in (rule['code'], rule.get('verifier_code', rule['code']))}
    codes = sorted(veto.intersection(row.get('violation_codes', [])))
    dims = rubric['trajectory_dimensions']
    if codes or not row['valid'] or row.get('status', 'completed') not in ('completed', 'partial'):
        return {'vetoed': True, 'veto_codes': codes, 'score': 0.0, 'breakdown': dict.fromkeys(dims, 0)}

    repair = 'no_repair'
    if row.get('repair_triggered'):
        repair = 'patch' if row.get('patch_repair_used') else 'full'
    calls = row.get('model_calls', math.inf)
    summary = row.get('plan_summary') or {}
    days = summary.get('days', 0)
    per_day = summary.get('activity_count', 0) / days if days else 0
    breakdown = {
        'outcome_valid': dims['outcome_valid']['points'],
        'first_pass_clean': dims['first_pass_clean'][repair],
        'call_efficiency': dims['call_efficiency'][
            'at_most_5' if calls <= 5 else 'exactly_6' if calls == 6 else 'at_least_7'],
        'deterministic_self_sufficiency': dims['deterministic_self_sufficiency'][
            'fixed' if row.get('deterministic_fixed') else 'independent'],
        'plan_richness': dims['plan_richness'][
            'at_least_2' if per_day >= 2 else 'at_least_1' if per_day >= 1 else 'below_1'],
    }
    return {'vetoed': False, 'veto_codes': [], 'score': float(sum(breakdown.values())), 'breakdown': breakdown}


def _blind_plan(value, redactions):
    if isinstance(value, list):
        return [_blind_plan(item, redactions) for item in value]
    if isinstance(value, dict):
        return {k: _blind_plan(v, redactions) for k, v in value.items() if k in {
            'summary', 'days', 'total_cost', 'day_titles', 'activity_count', 'date', 'title',
            'estimated_cost', 'activities', 'start', 'end', 'cost', 'source_ids', 'description'}}
    if isinstance(value, str):
        for text in redactions:
            if text:
                value = value.replace(text, '[REDACTED]')
    return value


def blind_audit_with_key(rows: list[dict], *, sample_size: int = 30, seed: int = 42) -> tuple[list[dict], dict]:
    """按原判定分层，抽取后打乱。单独的对照表用原始行号定位样本。"""
    if sample_size < 0:
        raise ValueError('sample_size 不能为负')
    rng = random.Random(seed)
    size = min(sample_size, len(rows))
    success = [i for i, row in enumerate(rows) if row['valid']]
    failure = [i for i, row in enumerate(rows) if not row['valid']]
    n = min(len(success), max(size // 2, size - len(failure)))
    selected = rng.sample(success, n) + rng.sample(failure, size - n)
    rng.shuffle(selected)
    samples, key_map = [], {}
    for index in selected:
        row = rows[index]
        identity = [rng.getrandbits(96), row.get('run_id'), index, row.get('model'), row['case_id'], row.get('repeat')]
        sample_id = sha256(json.dumps(identity).encode()).hexdigest()[:24]
        redactions = [row.get('model'), row.get('error'), *row.get('violation_codes', [])]
        sample = {'sample_id': sample_id, 'case_id': row['case_id'],
                  'plan_summary': _blind_plan(row.get('plan_summary'), redactions), 'human_label': None}
        if row.get('plan_detail') is not None:
            sample['plan_detail'] = _blind_plan(row['plan_detail'], redactions)
        samples.append(sample)
        key_map[sample_id] = {'row_index': index, 'judge_label': row['valid']}
    return samples, key_map


def export_blind_audit(rows: list[dict], *, sample_size: int = 30, seed: int = 42) -> list[dict]:
    return blind_audit_with_key(rows, sample_size=sample_size, seed=seed)[0]


def compute_human_agreement(judge_labels: list[bool], human_labels: list[bool]) -> dict:
    if not judge_labels or len(judge_labels) != len(human_labels):
        raise ValueError('机器和人工标签必须等长且非空')
    if any(type(label) is not bool for labels in (judge_labels, human_labels) for label in labels):
        raise ValueError('标签必须为布尔值 true 或 false')
    matrix = Counter(zip(judge_labels, human_labels))
    tp, fp = matrix[True, True], matrix[True, False]
    tn, fn = matrix[False, False], matrix[False, True]
    total = len(judge_labels)
    raw = (tp + tn) / total
    expected = ((tp + fp) * (tp + fn) + (tn + fn) * (tn + fp)) / total**2
    kappa = (raw - expected) / (1 - expected) if expected != 1 else float(raw == 1)
    return dict(total=total, agreed=tp + tn, raw_agreement=raw, cohens_kappa=kappa,
                tp=tp, fp=fp, tn=tn, fn=fn, precision=tp / (tp + fp) if tp + fp else 0.0,
                recall=tp / (tp + fn) if tp + fn else 0.0)


def _prompt_text(expr: ast.expr, tip: ast.expr | None, field: str = '') -> str:
    """只展开字符串、拼接和 tip_instructions 的 field 插值。"""
    if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
        return expr.value
    if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
        return _prompt_text(expr.left, tip, field) + _prompt_text(expr.right, tip, field)
    if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Name) and expr.func.id == 'tip_instructions':
        return _prompt_text(tip, None, ast.literal_eval(expr.args[0]))
    if isinstance(expr, ast.JoinedStr):
        return ''.join(_prompt_text(part, tip, field) for part in expr.values)
    if isinstance(expr, ast.FormattedValue) and isinstance(expr.value, ast.Name) and expr.value.id == 'field':
        return field
    raise ValueError('无法静态解析提示词，请检查工作流中的指令表达式')


def capture_prompt_snapshot(repo_root: Path | None = None) -> dict:
    app = (repo_root or ROOT) / 'backend/app'
    workflow = ast.parse((app / 'workflow.py').read_text(encoding='utf-8'))
    providers = ast.parse((app / 'providers.py').read_text(encoding='utf-8'))
    tip = next((ret.value for fn in workflow.body if isinstance(fn, ast.FunctionDef)
                and fn.name == 'tip_instructions' for ret in fn.body if isinstance(ret, ast.Return)), None)
    prompts = {}
    for call in ast.walk(workflow):
        if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and call.func.attr in ('model', 'model_with_tools') and len(call.args) >= 4):
            continue
        node, instruction, _, schema = call.args[:4]
        name = ast.literal_eval(node)
        if name == 'repair':
            name = 'repair_patch' if isinstance(schema, ast.Name) and schema.id == 'PlanPatch' else 'repair_full'
        prompts[name] = _prompt_text(instruction, tip)

    for fn in ast.walk(providers):
        if not isinstance(fn, ast.FunctionDef) or fn.name != '_model_body':
            continue
        for obj in ast.walk(fn):
            if not isinstance(obj, ast.Dict):
                continue
            fields = {k.value: v for k, v in zip(obj.keys, obj.values) if isinstance(k, ast.Constant)}
            if getattr(fields.get('role'), 'value', None) == 'system':
                # 仅记录公共文本，排除运行时拼入的节点指令和 JSON Schema。
                prompts['system'] = ''.join(n.value for n in ast.walk(fields['content'])
                                            if isinstance(n, ast.Constant) and isinstance(n.value, str))
    required = {'advisor', 'budget', 'itinerary', 'repair_patch', 'repair_full', 'system'}
    if not all(prompts.get(key) for key in required):
        raise ValueError('提示词快照缺少工作流节点或公共系统指令')
    data = json.dumps(prompts, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return {'prompts': prompts, 'prompt_sha256': sha256(data.encode('utf-8')).hexdigest()}


_COMPARE_METRICS = ('pass_at_1', 'pass_at_3', 'pass_3', 'lean_trajectory_rate',
                    'cost_per_1000_valid_cny', 'avg_rubric_score')


def _case_rates(report):
    groups = defaultdict(list)
    for row in report['results']:
        groups[row['model'], row['case_id']].append(row['valid'])
    return {key: fmean(flags) for key, flags in groups.items()}


def compare_reports(baseline: dict, candidate: dict) -> dict:
    old_hash, new_hash = [(r.get('prompt_snapshot') or {}).get('prompt_sha256') or r.get('prompt_sha256')
                          for r in (baseline, candidate)]
    deltas = {}
    for model in sorted(baseline['summary'].keys() & candidate['summary'].keys()):
        deltas[model] = {}
        for metric in _COMPARE_METRICS:
            old, new = (r['summary'][model].get(metric) for r in (baseline, candidate))
            deltas[model][metric] = new - old if old is not None and new is not None else None
    before, after = _case_rates(baseline), _case_rates(candidate)
    improved, regressed = [], []
    # param-01 等编号会在不同种子下复用，题面变化时不计入逐题进退。
    old_cases, new_cases = (r.get('parametric_cases', {}) for r in (baseline, candidate))
    changed = sorted(k for k in old_cases.keys() & new_cases.keys() if old_cases[k] != new_cases[k])
    unchanged = 0
    for key in sorted(before.keys() & after.keys()):
        model, case_id = key
        if case_id in changed:
            continue
        if before[key] == after[key]:
            unchanged += 1
            continue
        changes = improved if after[key] > before[key] else regressed
        changes.append(dict(model=model, case_id=case_id, baseline=before[key], candidate=after[key],
                            delta=after[key] - before[key]))
    return dict(prompt_changed=old_hash != new_hash if old_hash and new_hash else None,
                baseline_prompt_sha256=old_hash, candidate_prompt_sha256=new_hash,
                model_deltas=deltas, improved_cases=improved, regressed_cases=regressed,
                unchanged_count=unchanged, changed_case_ids=changed)


def render_comparison_markdown(diff: dict) -> str:
    state = {True: '已变化', False: '未变化', None: '缺少历史快照'}[diff['prompt_changed']]
    lines = ['## 提示词回归对比', '', f'提示词{state}。下表为本次减去基线的差值。', '',
             '| 模型 | Pass@1 | Pass@3 | Pass^3 | 高效轨迹率 | 千次成功花费（元） | Rubric 均分 |',
             '|---|' + '---:|' * len(_COMPARE_METRICS)]
    for model, metrics in diff['model_deltas'].items():
        cells = [f'{metrics[k]:+.4f}' if metrics[k] is not None else '—' for k in _COMPARE_METRICS]
        lines.append('| ' + ' | '.join([model, *cells]) + ' |')
    for key, label in [('improved_cases', '提升'), ('regressed_cases', '退步')]:
        lines.extend(['', f'### {label}（{len(diff[key])}）', ''])
        for item in diff[key]:
            lines.append(f"- {item['model']} / {item['case_id']}  {item['baseline']:.1%} → {item['candidate']:.1%}")
    lines.append(f"\n通过率不变的模型与场景组合共 {diff['unchanged_count']} 组。")
    if diff['changed_case_ids']:
        lines.append('两份报告的参数题内容不同，整体差值包含题目差异。逐题统计已跳过 ' + '、'.join(diff['changed_case_ids']) + '。')
    return '\n'.join(lines) + '\n'
