"""Travel tool schemas and execution contract shared by model and MCP callers."""
import asyncio
from datetime import date
from decimal import Decimal
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class SearchTravelInfo(ToolArguments):
    query: str = Field(min_length=1, max_length=120)
    max_results: int = Field(default=5, ge=1, le=5)


class WeatherForecast(ToolArguments):
    destination: str = Field(min_length=1, max_length=80)
    start_date: date
    end_date: date

    @model_validator(mode='after')
    def date_range(self):
        if not 1 <= (self.end_date - self.start_date).days + 1 <= 30:
            raise ValueError('date range must contain 1..30 days in ascending order')
        return self


class BudgetAllocation(ToolArguments):
    budget_total: float = Field(gt=0, allow_inf_nan=False)
    group_size: int = Field(ge=1, le=20)
    days: int = Field(ge=1, le=30)
    daily_costs: list[Annotated[float, Field(ge=0, allow_inf_nan=False)]] = Field(min_length=1, max_length=30)

    @model_validator(mode='after')
    def daily_count(self):
        if len(self.daily_costs) != self.days:
            raise ValueError('daily_costs length must equal days')
        return self


def check_budget_allocation(args: BudgetAllocation):
    """Costs are CNY totals for the whole group; budget_difference is remaining budget."""
    total = sum((Decimal(str(cost)) for cost in args.daily_costs), Decimal(0))
    remaining = Decimal(str(args.budget_total)) - total
    return {'total_cost': float(total), 'per_person': float(total / args.group_size),
            'daily_average': float(total / args.days), 'budget_difference': float(remaining),
            'over_budget': remaining < 0}


TOOLS = {
    'search_travel_info': (SearchTravelInfo, 'Search travel information with a task-specific query.'),
    'get_weather_forecast': (WeatherForecast, 'Get weather for a destination and inclusive travel dates.'),
    'check_budget_allocation': (BudgetAllocation, 'Check whole-group daily costs in CNY; return total, per-person, daily average and remaining budget.'),
}


class ToolRegistry:
    def __init__(self, providers, tool_timeout: float | None = None):
        self.providers = providers
        self.tool_timeout = tool_timeout if tool_timeout is not None else providers.settings.tool_timeout
        self.node_calls = {}

    def definitions(self, allowed_tools):
        return [{'type': 'function', 'function': {'name': name, 'description': TOOLS[name][1],
                'parameters': TOOLS[name][0].model_json_schema()}} for name in allowed_tools]

    def reject(self, name, node, code, message):
        result = {'ok': False, 'tool': name, 'error_code': code, 'message': message}
        event = ('tool_quota_exceeded' if code == 'quota_exceeded' else
                 'tool_rejected' if code in ('unknown_tool', 'invalid_arguments') else 'tool_error')
        self.providers.emit(event, result, node)
        return result

    async def execute(self, name, arguments, *, node, allowed_tools=None, max_tool_calls=6):
        """Count every execution request, including rejected calls, in task tool_calls."""
        p = self.providers
        p.tool_calls += 1
        call_index = self.node_calls.get(node, 0)
        self.node_calls[node] = call_index + 1
        with p.observability.observation(f'tool:{name}', as_type='tool', input=arguments,
                                         metadata={'node': node, 'call_index': call_index}) as obs:
            result = await self._execute(name, arguments, node, allowed_tools, call_index, max_tool_calls)
            if result['ok']:
                obs.update(output=result)
            else:
                code = result['error_code']
                level = 'WARNING' if code in ('quota_exceeded', 'unknown_tool', 'invalid_arguments') else 'ERROR'
                obs.update(output=result, level=level, status_message=result['message'])
            return result

    async def _execute(self, name, arguments, node, allowed_tools, call_index, max_tool_calls):
        p = self.providers
        if call_index >= max_tool_calls:
            return self.reject(name, node, 'quota_exceeded', 'Node tool call limit reached')
        if name not in TOOLS or (allowed_tools is not None and name not in allowed_tools):
            return self.reject(name, node, 'unknown_tool', 'Tool is not available in this node')
        try:
            args = (TOOLS[name][0].model_validate_json(arguments) if isinstance(arguments, str)
                    else TOOLS[name][0].model_validate(arguments))
        except ValidationError as exc:
            return self.reject(name, node, 'invalid_arguments', exc.json(include_input=False, include_url=False))
        if name == 'search_travel_info' and args.query not in p.cache and p.searches >= 12:
            return self.reject(name, node, 'quota_exceeded', 'Task search call limit reached')
        p.emit('tool_started', {'tool': name}, node)
        try:
            async with asyncio.timeout(self.tool_timeout):
                if name == 'search_travel_info':
                    data = (await p.search(node, args.query))[:args.max_results]
                elif name == 'get_weather_forecast':
                    data = await p.weather(args.destination, args.start_date, args.end_date, node=node)
                else:
                    data = check_budget_allocation(args)
        except (TimeoutError, httpx.TimeoutException):
            return self.reject(name, node, 'timeout', 'Tool execution timed out')
        result = {'ok': True, 'tool': name, 'data': data}
        p.emit('tool_completed', result, node)
        return result
