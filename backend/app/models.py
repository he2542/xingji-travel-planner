from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Literal
from pydantic import BaseModel, Field, HttpUrl, StrictBool, field_validator, model_validator, ConfigDict
from .auth import normalize_email, validate_password


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EmailRequest(BaseModel, extra='forbid'):
    email: str = Field(min_length=3, max_length=254)

    _email = field_validator('email')(normalize_email)


class SendCodeRequest(EmailRequest):
    purpose: Literal['register', 'login']

    @field_validator('email')
    @classmethod
    def single_recipient(cls, email: str) -> str:
        # send_message derives the SMTP envelope from the To header.
        if not email.isprintable() or any(char in email for char in '(),:;<>[]"\\'):
            raise ValueError('邮箱格式不正确')
        return email


class SendCodeResponse(BaseModel):
    ok: bool = True
    cooldown_seconds: int
    expires_in_seconds: int
    dev_code: str | None = Field(default=None, repr=False)


class CodeLoginRequest(EmailRequest):
    model_config = ConfigDict(str_strip_whitespace=True)
    verification_code: str = Field(min_length=6, max_length=12, repr=False)


class LoginRequest(EmailRequest):
    password: str = Field(min_length=1, max_length=128, repr=False)


class RegisterRequest(LoginRequest):
    password: str = Field(min_length=8, max_length=128, repr=False)
    username: str = Field(min_length=1, max_length=40)
    invite_code: str = Field(default='', max_length=128, repr=False)
    verification_code: str = Field(default='', max_length=12, repr=False)

    _password = field_validator('password')(validate_password)

    @field_validator('username')
    @classmethod
    def non_blank_username(cls, value: str) -> str:
        cleaned = value.strip()
        if not 1 <= len(cleaned) <= 40:
            raise ValueError('名字须为 1–40 个字符且不能全为空白')
        return cleaned


class ActivateLiveRequest(BaseModel, extra='forbid'):
    invite_code: str = Field(min_length=1, max_length=128, repr=False)


class UserView(BaseModel, extra='forbid'):
    id: str = Field(min_length=1, max_length=64)
    email: str = Field(min_length=3, max_length=254)
    username: str = Field(min_length=1, max_length=40)
    role: Literal['user', 'admin']
    can_live: bool
    is_active: bool
    created_at: str = Field(min_length=1, max_length=64)


class AuthSessionView(BaseModel, extra='forbid'):
    authenticated: bool
    user: UserView | None = None


class AdminUserView(UserView):
    task_count: int = Field(ge=0)
    live_today_count: int = Field(ge=0)


class AdminUserPage(BaseModel, extra='forbid'):
    items: list[AdminUserView]
    total: int = Field(ge=0)


class AdminUserUpdateRequest(BaseModel, extra='forbid'):
    can_live: StrictBool | None = None
    is_active: StrictBool | None = None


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


TIP_DESCRIPTION = '面向游客的常规旅行建议，包括预约、穿搭、交通提醒和费用估算口径说明（如不含往返大交通）。'
WARNING_DESCRIPTION = '仅记录外部关键资料缺失、工具调用失败、关键信息无法核实或约束无法满足的问题。资料齐全且无缺项时必须返回空列表 []。'


class Note(BaseModel):
    summary: str = Field(min_length=1, max_length=6000)
    suggestions: list[str] = Field(default_factory=list, max_length=20, description=TIP_DESCRIPTION)
    source_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list, description=WARNING_DESCRIPTION)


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
    local_tips: list[str] = Field(default_factory=list, description=TIP_DESCRIPTION)
    warnings: list[str] = Field(default_factory=list, description=WARNING_DESCRIPTION)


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
        actual = sum((Decimal(str(a.cost)) for a in day.activities), Decimal(0))
        diff = actual - Decimal(str(day.estimated_cost))
        if abs(diff) > Decimal('0.02'):
            errors.append(f'{day.date} 费用加总不一致：活动之和 ¥{actual:g} ≠ 填报 estimated_cost ¥{day.estimated_cost:g}（差额 {diff:+g}）')
    actual_total = sum(Decimal(str(d.estimated_cost)) for d in plan.days)
    reported_total = Decimal(str(plan.total_cost))
    if actual_total != reported_total and abs(diff := actual_total - reported_total) > Decimal('0.02'):
        errors.append(f'总费用加总不一致：每日之和 ¥{actual_total:g} ≠ 填报 total_cost ¥{plan.total_cost:g}（差额 {diff:+g}）')
    over = Decimal(str(plan.total_cost)) - Decimal(str(request.budget_total))
    if over > 0:
        errors.append(f'总费用 ¥{plan.total_cost:g} 超过用户预算 ¥{request.budget_total:g}（超出 ¥{over:g}）')
    return list(dict.fromkeys(errors))
