import asyncio
import json
import time
import operator
from copy import deepcopy
from datetime import timedelta
from typing import TypedDict, Annotated
from langgraph.graph import StateGraph, START, END
from .models import TravelRequest, Note, PlanResult, DayPlan, Activity, now
from .verifier import (PlanPatch, apply_plan_patch, deterministic_fix, format_violations,
                       select_patch_dates, verify_plan)
from .observability import Observability
from .providers import Providers, ProviderError
from .tools import ToolRegistry
from .context import (build_advisor_context, build_budget_context,
                      build_itinerary_context, build_patch_repair_context, build_repair_context)


NODES = [
    {'id': 'brief', 'label': '需求整理', 'description': '确认日期、人数、预算口径和旅行偏好', 'dependencies': []},
    {'id': 'advisor', 'label': '旅行顾问', 'description': '检索目的地与当地资料，形成候选体验', 'dependencies': ['brief']},
    {'id': 'weather', 'label': '天气分析', 'description': '查询旅行日期内的天气与缺项', 'dependencies': ['brief']},
    {'id': 'budget', 'label': '预算分析', 'description': '结合候选体验，按全体出行人员估算费用', 'dependencies': ['advisor', 'weather']},
    {'id': 'itinerary', 'label': '行程编排', 'description': '综合偏好、天气和预算生成每日行程', 'dependencies': ['budget']},
    {'id': 'validate', 'label': '规则校验', 'description': '检查日期覆盖、时间冲突、来源及费用加总', 'dependencies': ['itinerary']},
    {'id': 'repair', 'label': '行程修订', 'description': '针对规则校验发现的问题修订一次', 'dependencies': ['validate']},
]


def tip_instructions(field: str) -> str:
    return (f'常规出行建议、预约提醒、穿搭保暖、交通提示和预算估算口径（如不含往返大交通）写入 {field}。'
            '仅在工具调用失败、未检索到关键资料、关键信息无法核实或无法满足约束时写入 warnings。'
            '资料齐全且无缺项时 warnings 必须为 []。')


def merge(a, b):
    return {**a, **b}


class State(TypedDict, total=False):
    outputs: Annotated[dict, merge]
    result: dict
    errors: list[str]
    violations: list[dict]
    repaired: bool
    checks: int


class Workflow:
    def __init__(self, task_id, request: TravelRequest, store, settings, compress_context: bool = True,
                 observability=None, user_id=None, enable_v2_verifier: bool = True,
                 trace_tags: list[str] | None = None):
        self.task_id, self.request, self.store, self.settings = task_id, request, store, settings
        self.observability = Observability() if observability is None else observability
        self.user_id = user_id
        self.memory = self.store.get_memory(self.task_id)
        self.compress_context = compress_context
        self.enable_v2_verifier = enable_v2_verifier
        self.trace_tags = trace_tags
        self.deterministic_fixes: list[dict] = []
        self.patch_repair_used = False
        self.repair_rolled_back = False
        self.context_raw_chars = 0
        self.context_selected_chars = 0
        self.attempts = {}
        self.started = time.monotonic()
        self.completed_nodes = set()
        self.checkpoint_state = {'outputs': {}, 'repaired': False, 'checks': 0}
        self.providers = Providers(settings, request.mode == 'demo', self.emit, observability=self.observability)
        self.tools = ToolRegistry(self.providers)

    def emit(self, kind, data, node=None, **kwargs):
        if hasattr(self, 'providers'):
            data = self.providers.clean(data)
            if kind == 'tool_completed':
                kwargs.update(checkpoint=self.checkpoint(), sources=self.providers.export_snapshot()['sources'],
                              stats=self.providers.stats())
        self.store.emit(self.task_id, kind, data, node, self.attempts.get(node, 1), **kwargs)

    def checkpoint(self):
        snapshot = self.providers.export_snapshot()
        return {'state': self.providers.clean(self.checkpoint_state),
                'completed_nodes': sorted(self.completed_nodes), 'sources': snapshot['sources'],
                'tool_cache': {k: snapshot[k] for k in ('search_cache', 'weather_cache') if snapshot[k]},
                'stats': snapshot['stats']}

    async def node(self, name, action, state):
        as_type = {'brief': 'span', 'weather': 'span', 'validate': 'evaluator'}.get(name, 'agent')
        if name != 'validate' and name in self.completed_nodes:
            with self.observability.observation(f'node:{name}', as_type=as_type,
                                                metadata={'skipped': True, 'checkpoint_reused': True}) as obs:
                obs.update(output={'skipped': True})
            self.emit('node_skipped', {'completed_nodes': sorted(self.completed_nodes)}, name)
            update = {'outputs': {name: deepcopy(self.checkpoint_state['outputs'][name])}}
            if name in ('itinerary', 'repair'):
                update['result'] = deepcopy(self.checkpoint_state['result'])
            if name == 'repair':
                update['repaired'] = True
            return update
        self.attempts[name] = self.attempts.get(name, 0) + 1
        start = time.monotonic()
        input_summary = {'destination': self.request.destination, 'date_range': f'{self.request.start_date} — {self.request.end_date}',
                         'group_size': self.request.group_size, 'budget_total': self.request.budget_total,
                         'available_outputs': list(state.get('outputs', {}))}
        label = next(n['label'] for n in NODES if n['id'] == name)
        self.emit('node_started', {'label': label, 'input': input_summary}, name,
                  node_patch={'status': 'running', 'started_at': now(), 'input': input_summary})
        try:
            with self.observability.observation(
                f'node:{name}', as_type=as_type, input=input_summary,
                metadata={'node': name, 'label': label, 'attempt': self.attempts[name]},
            ) as obs:
                update = await action(state)
                output = update.get('outputs', {}).get(name, update.get('result', {'errors': update.get('errors', [])}))
                output = self.providers.clean(output)
                warnings = output.get('warnings', []) if isinstance(output, dict) else []
                state_name = 'partial' if warnings or update.get('errors') else 'completed'
                duration = round(time.monotonic() - start, 3)
                obs.update(output=output, metadata={'status': state_name, 'duration': duration})
            # Merge into the shared snapshot: advisor/weather receive sibling-free graph states.
            self.checkpoint_state.update({k: deepcopy(v) for k, v in update.items() if k != 'outputs'})
            self.checkpoint_state['outputs'].update(deepcopy(update.get('outputs', {})))
            if name != 'validate':
                self.completed_nodes.add(name)
            self.emit('node_completed', {'output': output, 'duration': duration, 'status': state_name}, name,
                      node_patch={'status': state_name, 'output': output, 'duration': duration, 'finished_at': now()},
                      checkpoint=self.checkpoint(), sources=self.providers.export_snapshot()['sources'],
                      stats=self.providers.stats())
            return update
        except BaseException as e:
            if isinstance(e, asyncio.CancelledError) and self.store.get_checkpoint(self.task_id):
                raise
            message = str(e) if isinstance(e, ProviderError) else ('任务已停止' if isinstance(e, asyncio.CancelledError) else '节点执行失败，请查看服务日志或重试')
            self.emit('node_failed', {'error': message}, name, node_patch={'status': 'failed', 'error': message,
                      'duration': round(time.monotonic()-start, 3), 'finished_at': now()})
            raise

    def memory_context(self):
        return {'day_constraints': self.memory.day_constraints,
                'avoid_preferences': self.memory.avoid_preferences,
                'memory_version': self.memory.version}

    def select_context(self, node, builder, raw, *args):
        if self.compress_context:
            context, metrics = builder(self.request, self.memory, *args)
        else:
            context = {'request': self.request.model_dump(mode='json'), **self.memory_context(), **raw}
            chars = len(json.dumps(context, ensure_ascii=False, default=str))
            metrics = {'raw_chars': chars, 'selected_chars': chars, 'saved_ratio': 0}
        self._record_context(node, metrics)
        return context

    def _record_context(self, node, metrics):
        self.context_raw_chars += metrics['raw_chars']
        self.context_selected_chars += metrics['selected_chars']
        self.emit('context_selected', {k: metrics[k] for k in
                  ('raw_chars', 'selected_chars', 'saved_ratio')}, node)

    async def brief(self, state):
        return {'outputs': {'brief': {'summary': f'{self.request.destination}，{(self.request.end_date-self.request.start_date).days+1} 天，{self.request.group_size} 人，预算 ¥{self.request.budget_total:g}（全体总额）',
                                     'preferences': self.request.model_dump(mode='json'), **self.memory_context()}}}

    async def advisor(self, state):
        if self.request.mode == 'demo':
            self.emit('tool_demo', {'tool': '目的地资料', 'message': '使用固定演示样例，没有发起在线检索'}, 'advisor')
            note = Note(summary='以城市慢行、文化体验和本地餐饮组织一条轻松的旅行路线。',
                        suggestions=['上午安排户外慢行，下午保留文化体验', '预留休息时间与跨区域交通时间'],
                        warnings=['演示样例用于体验协作流程，地点、费用均为示意'])
        else:
            note = await self.providers.model_with_tools(
                'advisor', '你是旅行顾问。根据目的地、兴趣、日期自主选择工具和检索词，获取候选体验和当地注意事项。'
                '按需查询天气。不编造价格和营业时间。source_ids 只可使用工具返回的资料 ID。' + tip_instructions('suggestions'),
                self.select_context('advisor', build_advisor_context, {}), Note,
                self.tools, ['search_travel_info', 'get_weather_forecast'])
            known = {s.id for s in self.providers.sources}
            note.source_ids = [s for s in note.source_ids if s in known]
            if not any(s.kind == 'search' for s in self.providers.sources):
                note.warnings.append('没有取得在线检索资料，建议待核对')
        return {'outputs': {'advisor': note.model_dump(mode='json')}}

    async def weather(self, state):
        if self.request.mode == 'demo':
            self.emit('tool_demo', {'tool': '天气', 'message': '演示模式未请求天气服务'}, 'weather')
            output = {'summary': '演示天气节点：展示资料缺项如何传递给行程编排。', 'days': [],
                      'source_ids': [], 'warnings': ['演示模式不提供真实天气预报']}
        else:
            output = await self.providers.weather(self.request.destination, self.request.start_date, self.request.end_date)
            output['summary'] = f'取得 {len(output["days"])} 天预报；只使用旅行日期范围内的数据。'
        return {'outputs': {'weather': output}}

    async def budget(self, state):
        if self.request.mode == 'demo':
            result = Note(summary=f'预算口径为 {self.request.group_size} 人全程总额 ¥{self.request.budget_total:g}，演示行程使用约 80%，保留弹性。',
                          suggestions=['住宿、餐饮和交通计入活动估算', '全部费用统一使用人民币'], warnings=['费用为演示估算'])
        else:
            result = await self.providers.model_with_tools(
                'budget', '你是预算分析师。费用全部使用 CNY，统一为全体人数全行程总额。根据候选体验分配交通、住宿、餐饮、活动预算，保留弹性。'
                '可调用 check_budget_allocation 核对每日分配、总价和预算差额。区分估算与来源中的价格，不编造实时报价。'
                + tip_instructions('suggestions'),
                self.select_context('budget', build_budget_context, {'outputs': state['outputs']}, state['outputs']),
                Note, self.tools, ['check_budget_allocation'])
        return {'outputs': {'budget': result.model_dump(mode='json')}}

    def demo_plan(self):
        days = []
        count = (self.request.end_date-self.request.start_date).days+1
        daily = round(self.request.budget_total*.8/count, 2)
        for i in range(count):
            costs = [round(daily*.2, 2), round(daily*.3, 2)]
            costs.append(round(daily-sum(costs), 2))
            activities = [Activity(title=f'{self.request.destination} · 城市慢行（演示）', start='09:00', end='11:30',
                                   description='沿途观察城市空间，预留步行与休息时间。此为流程样例。', cost=costs[0]),
                          Activity(title='文化体验与当地风味（演示）', start='13:30', end='16:30',
                                   description='根据兴趣选择一个文化主题，示例费用包括餐饮与交通。', cost=costs[1]),
                          Activity(title='晚餐、休息与住宿（演示）', start='18:00', end='21:00',
                                   description='结束当日行程，示例费用包含全体人员的当晚住宿。', cost=costs[2])]
            constraints = self.memory.day_constraints.get(str(self.request.start_date+timedelta(days=i)), [])
            constraints = constraints + ['避开' + preference for preference in self.memory.avoid_preferences]
            if any('室内' in text or ('户外' in text and any(w in text for w in ('不', '别', '避开'))) for text in constraints):
                activities[0].title = f'{self.request.destination} · 室内文化场馆体验（演示）'
                activities[0].description = '遵循用户更正：' + '；'.join(constraints)
            days.append(DayPlan(date=self.request.start_date+timedelta(days=i), title=f'第 {i+1} 天 · 慢下来探索', activities=activities, estimated_cost=daily))
        return PlanResult(summary=f'{self.request.destination}的 {count} 天协作规划演示。可点击行程追溯到编排节点，再回放完整过程。',
                          days=days, total_cost=round(daily*count, 2), local_tips=['每天留出弹性时间', '出发前核对场馆开放情况'],
                          warnings=['演示行程由固定样例生成，未调用模型或在线工具，所有安排与费用为示意'])

    async def itinerary(self, state):
        if self.request.mode == 'demo':
            result = self.demo_plan()
        else:
            sources = [source.model_dump(mode='json') for source in self.providers.sources]
            result = await self.providers.model(
                'itinerary', '你是行程编排师。完整覆盖用户旅行日期，每天活动按时间排序且不重叠，尊重饮食、活动强度、交通、住宿和特殊要求。'
                '活动 cost 为全体人员费用，包含餐饮交通住宿，每日 estimated_cost=当天活动 cost 之和，total_cost=每日之和，不超过总预算。'
                'source_ids 只能使用提供的来源，未知信息标明估算。' + tip_instructions('local_tips'),
                self.select_context('itinerary', build_itinerary_context,
                                    {'outputs': state['outputs'], 'sources': sources}, state['outputs'], sources),
                PlanResult)
        return {'result': result.model_dump(mode='json'), 'outputs': {'itinerary': result.model_dump(mode='json')}}

    def _verify(self, plan):
        return verify_plan(plan, self.request, self.providers.sources, memory=self.memory,
                           v2_rules=self.enable_v2_verifier)

    async def validate(self, state):
        plan = PlanResult.model_validate(state['result'])
        fixes = []
        if self.enable_v2_verifier:
            plan, fixes = deterministic_fix(plan)
        violations = self._verify(plan)
        errors = format_violations(violations)
        details = [v.model_dump(mode='json') for v in violations]
        output = {'summary': '校验通过' if not errors else '发现需要修订的问题',
                  'errors': errors, 'violations': details,
                  'violation_codes': sorted({v.code for v in violations})}
        update = {'errors': errors, 'violations': details, 'checks': state.get('checks', 0) + 1,
                  'outputs': {'validate': output}}
        if fixes:
            self.deterministic_fixes.extend(fixes)
            output['auto_fixes'] = fixes
            update['result'] = plan.model_dump(mode='json')
        return update

    async def repair(self, state):
        sources = [source.model_dump(mode='json') for source in self.providers.sources]
        current = PlanResult.model_validate(state['result'])
        before = self._verify(current) if self.enable_v2_verifier else []
        targets = select_patch_dates(current, before) if self.enable_v2_verifier else None
        # 单日行程和所有日期均需修改时，沿用完整行程契约。
        if targets and len(targets) < len(current.days):
            context, metrics = build_patch_repair_context(
                self.request, self.memory, state['result'], before, targets, sources)
            self._record_context('repair', metrics)
            self.patch_repair_used = True
            patch = await self.providers.model(
                'repair', '根据 violations 仅修订 target_dates 中的日期，每个目标日期返回一份完整日程。'
                '保留其他日期，避免与 preserved_days 重复安排景点。仅引用给定来源 ID。'
                '每日 estimated_cost 为活动费用之和，计入保留日期后全体总费用不得超过预算（CNY）。'
                '全局字段无需修改时省略。' + tip_instructions('local_tips'), context, PlanPatch)
            try:
                result = apply_plan_patch(current, patch, set(targets))
            except ValueError as exc:
                raise ProviderError(str(exc)) from exc
        else:
            result = await self.providers.model(
                'repair', '修订旅行行程，仅修复给定规则错误，保留符合偏好的安排。根据错误列表中的精确数值差额逐日核对 '
                'sum(activity.cost) == day.estimated_cost，再核对 sum(day.estimated_cost) == total_cost <= budget_total。'
                '返回完整结构化行程，所有费用为 CNY 全体总额。' + tip_instructions('local_tips'),
                self.select_context('repair', build_repair_context,
                                    {'plan': state['result'], 'errors': state['errors'], 'sources': sources},
                                    state['result'], state['errors'], sources), PlanResult)
            if self.enable_v2_verifier:
                result, _ = deterministic_fix(result)

        if self.enable_v2_verifier:
            # 按结构化错误计数，避免同文案的多处违规被合并。
            previous = sum(v.severity == 'error' for v in before)
            if sum(v.severity == 'error' for v in self._verify(result)) > previous:
                result = current
                self.repair_rolled_back = True
        data = result.model_dump(mode='json')
        output = {**data, 'rolled_back': True} if self.repair_rolled_back else data
        return {'result': data, 'repaired': True, 'outputs': {'repair': output}}

    def graph(self):
        graph = StateGraph(State)
        for definition in NODES:
            name = definition['id']
            action = getattr(self, name)
            async def execute(state, _name=name, _action=action):
                return await self.node(_name, _action, state)
            graph.add_node(name, execute)
        graph.add_edge(START, 'brief')
        graph.add_edge('brief', 'advisor')
        graph.add_edge('brief', 'weather')
        graph.add_edge(['advisor', 'weather'], 'budget')
        graph.add_edge('budget', 'itinerary')
        graph.add_edge('itinerary', 'validate')
        graph.add_conditional_edges('validate', lambda s: 'repair' if s['errors'] and not s.get('repaired') else END,
                                    {'repair': 'repair', END: END})
        graph.add_edge('repair', 'validate')
        return graph.compile()

    async def run(self):
        try:
            checkpoint = self.store.get_checkpoint(self.task_id)
            with self.observability.trace(
                'xingji.travel_workflow', user_id=self.user_id, session_id=self.task_id,
                tags=[f'mode:{self.request.mode}', f'memory:v{self.memory.version}',
                      f'verifier:{"v2" if self.enable_v2_verifier else "v1"}', *(self.trace_tags or [])],
                metadata={'destination': self.request.destination, 'group_size': self.request.group_size,
                          'budget_total': self.request.budget_total, 'resumed': bool(checkpoint)},
                input=self.request.model_dump(mode='json') if self.observability.enabled else None,
            ) as trace_handle:
                await self._run(checkpoint, trace_handle)
        finally:
            self.observability.flush()
            await self.providers.close()

    def _record_scores(self, *, plan_valid: bool, repaired: bool, warnings_count: int | None = None):
        score = self.observability.score_current_trace
        score('plan_valid', value=1 if plan_valid else 0, data_type='BOOLEAN')
        score('repair_triggered', value=1 if repaired else 0, data_type='BOOLEAN')
        score('deterministic_fixed', value=1 if self.deterministic_fixes else 0, data_type='BOOLEAN',
              metadata={'fix_count': len(self.deterministic_fixes)})
        if repaired:
            score('patch_repair_used', value=1 if self.patch_repair_used else 0, data_type='BOOLEAN')
        if warnings_count is not None:
            score('warnings_count', value=warnings_count, data_type='NUMERIC')
        if self.context_raw_chars > 0:
            raw, selected = self.context_raw_chars, self.context_selected_chars
            score('context_saved_ratio', value=round((raw - selected) / raw, 4), data_type='NUMERIC',
                  metadata={'raw_chars': raw, 'selected_chars': selected})

    async def _run(self, checkpoint, trace_handle):
        try:
            if checkpoint:
                self.providers.restore_snapshot({**checkpoint['tool_cache'], 'sources': checkpoint['sources'],
                                                 'stats': checkpoint['stats']})
                self.checkpoint_state.update(deepcopy(checkpoint['state']))
                self.completed_nodes = set(checkpoint['completed_nodes'])
                self.emit('task_resumed', {'completed_nodes': sorted(self.completed_nodes)})
            self.emit('task_started', {'status': 'running'}, status='running')
            async with asyncio.timeout(self.settings.task_timeout):
                final = await self.graph().ainvoke(deepcopy(self.checkpoint_state), {'recursion_limit': 20, 'max_concurrency': 2})
                if final['errors']:
                    raise ProviderError('行程校验未通过：' + '；'.join(final['errors']))
                # 补丁可显式清空行程告警，避免把初稿的旧告警再次合入。
                warnings = [w for node, o in final['outputs'].items()
                            if not (self.patch_repair_used and node == 'itinerary')
                            for w in o.get('warnings', [])]
                result = PlanResult.model_validate(final['result'])
                result.warnings = list(dict.fromkeys(result.warnings + warnings))
                status = 'partial' if self.request.mode == 'live' and warnings else 'completed'
                final_stats = {**self.providers.stats(), 'duration': round(time.monotonic()-self.started, 3)}
                self.emit('task_completed', {'status': status, 'warnings': result.warnings}, status=status,
                          result=self.providers.clean(result.model_dump(mode='json')),
                          sources=self.providers.clean([s.model_dump(mode='json') for s in self.providers.sources]),
                          stats=final_stats)
                trace_handle.update(output={'status': status, 'total_cost': result.total_cost, 'days': len(result.days),
                                            'warnings_count': len(result.warnings)}, metadata={'stats': final_stats})
                self._record_scores(plan_valid=True, repaired=bool(final.get('repaired')),
                                    warnings_count=len(result.warnings))
        except asyncio.CancelledError:
            # 保留可恢复任务的检查点，仅标记本次执行中断。
            self.fail('服务停止导致任务中断，可手动重试', trace_handle, interrupted=True)
            raise
        except TimeoutError:
            self.fail('任务执行达到总时限，已停止等待；可手动重试', trace_handle)
        except Exception as e:
            self.fail(str(e) if isinstance(e, ProviderError) else '任务执行异常，请重试或检查服务日志', trace_handle)

    def fail(self, message, trace_handle=None, interrupted=False):
        if trace_handle is not None:
            trace_handle.update(level='ERROR', status_message=message, output={'status': 'failed', 'error': message})
        if interrupted and self.store.get_checkpoint(self.task_id):
            return
        if trace_handle is not None:
            self._record_scores(plan_valid=False, repaired='repair' in self.attempts, warnings_count=None)
        self.emit('task_failed', {'status': 'failed', 'error': message}, status='failed', error=message,
                  sources=self.providers.clean([s.model_dump(mode='json') for s in self.providers.sources]),
                  stats={**self.providers.stats(), 'duration': round(time.monotonic()-self.started, 3)})
