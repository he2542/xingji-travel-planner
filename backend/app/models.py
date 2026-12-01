from datetime import date, datetime, timezone
from typing import Literal
from pydantic import BaseModel, Field, HttpUrl, model_validator, ConfigDict


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class TravelRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    destination: str = Field(min_length=1, max_length=80)
    start_date: date
    end_date: date
    group_size: int = Field(default=2, ge=1, le=20)
    budget_total: float = Field(default=3000, gt=0, le=10_000_000)
    currency: Literal['CNY'] = 'CNY'
    interests: list[str] = Field(default_factory=list, max_length=12)
    dietary_restrictions: str = Field(default='', max_length=300)
    activity_level: Literal['轻松', '适中', '紧凑'] = '适中'
    transportation_preference: str = Field(default='公共交通', max_length=80)
    accommodation_preference: str = Field(default='舒适酒店', max_length=80)
    special_requirements: str = Field(default='', max_length=1000)
    mode: Literal['demo', 'live'] = 'demo'

    @model_validator(mode='after')
    def validate_dates(self):
        if not 1 <= (self.end_date - self.start_date).days + 1 <= 30:
            raise ValueError('行程日期须按顺序填写，长度为 1–30 天')
        if any(len(s) > 60 for s in self.interests):
            raise ValueError('兴趣标签最多 60 字')
        return self


DayConstraint = dict[str, list[str]]


class CorrectionRecord(BaseModel):
    version: int
    message: str
    changes: dict
    invalidated_nodes: list[str]
    preserved_nodes: list[str]
    created_at: str


class TaskMemory(BaseModel):
    version: int = 0
    day_constraints: DayConstraint = Field(default_factory=dict)
    avoid_preferences: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    history: list[CorrectionRecord] = Field(default_factory=list)


class TaskCorrectionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    message: str = Field(default='', max_length=2000)
    patch: dict = Field(default_factory=dict)

    @model_validator(mode='after')
    def nonempty(self):
        if not self.message and not self.patch:
            raise ValueError('未识别出可应用的任务更正内容')
        return self


class Source(BaseModel):
    id: str
    title: str
    url: HttpUrl
    fetched_at: str
    kind: Literal['search', 'weather', 'demo'] = 'search'
    snippet: str = ''


class Note(BaseModel):
    summary: str = Field(min_length=1, max_length=6000)
    suggestions: list[str] = Field(default_factory=list, max_length=20)
    source_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class Activity(BaseModel):
    title: str = Field(min_length=1, max_length=160)
    start: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    end: str = Field(pattern=r'^([01]\d|2[0-3]):[0-5]\d$')
    description: str = Field(default='', max_length=1200)
    cost: float = Field(ge=0, le=10_000_000, description='本次出行全体人数的估算费用，CNY')
    source_ids: list[str] = Field(default_factory=list)


class DayPlan(BaseModel):
    date: date
    title: str
    activities: list[Activity] = Field(min_length=1, max_length=12)
    estimated_cost: float = Field(ge=0)
    node_id: str = 'itinerary'


class PlanResult(BaseModel):
    summary: str
    days: list[DayPlan] = Field(min_length=1, max_length=30)
    total_cost: float = Field(ge=0)
    currency: Literal['CNY'] = 'CNY'
    budget_note: str = '费用为全体出行人员的估算，非实时报价；活动费用包含当日住宿、餐饮及交通。'
    local_tips: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class ParseRequest(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    mode: Literal['demo', 'live'] = 'demo'


class ParseResponse(BaseModel):
    extracted: dict
    missing: list[str]
    message: str


class Event(BaseModel):
    seq: int
    task_id: str
    node_id: str | None
    attempt: int
    type: str
    timestamp: str
    data: dict


class TaskView(BaseModel):
    id: str
    status: str
    created_at: str
    updated_at: str
    request: TravelRequest
    result: PlanResult | None = None
    nodes: dict
    sources: list[Source]
    stats: dict
    error: str | None = None
    parent_id: str | None = None


class TaskPage(BaseModel):
    items: list[TaskView]
    total: int


class TaskSummary(BaseModel):
    id: str
    status: str
    created_at: str
    request: TravelRequest


class TaskSummaryPage(BaseModel):
    items: list[TaskSummary]
    total: int


class EventPage(BaseModel):
    items: list[Event]
    next_after: int


class NodeDefinition(BaseModel):
    id: str
    label: str
    description: str
    dependencies: list[str]


class WorkflowView(BaseModel):
    nodes: list[NodeDefinition]


TERMINAL = {'completed', 'partial', 'failed'}


def validate_plan(plan: PlanResult, request: TravelRequest, sources: list[Source]) -> list[str]:
    from datetime import timedelta
    errors = []
    expected = [request.start_date + timedelta(days=i) for i in range((request.end_date-request.start_date).days+1)]
    if [d.date for d in plan.days] != expected:
        errors.append('行程须完整、按顺序覆盖每个旅行日期')
    known = {s.id for s in sources}
    for day in plan.days:
        last = '00:00'
        for a in day.activities:
            if a.start >= a.end or a.start < last:
                errors.append(f'{day.date} 活动时间重叠或结束早于开始')
            last = a.end
            if not set(a.source_ids) <= known:
                errors.append('活动引用了不存在的来源')
        if abs(sum(a.cost for a in day.activities) - day.estimated_cost) > .02:
            errors.append(f'{day.date} 费用加总不一致')
    if abs(sum(d.estimated_cost for d in plan.days) - plan.total_cost) > .02:
        errors.append('总费用加总不一致')
    if plan.total_cost > request.budget_total:
        errors.append('总费用超过用户预算')
    return list(dict.fromkeys(errors))
