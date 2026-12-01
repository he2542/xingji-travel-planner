import asyncio
import json
import os
from pathlib import Path
import sys

import httpx
import pytest

from app.config import Settings
from app.mcp_client import MCPClient, MCPClientError, MCPProtocolError
from app.mcp_server import MCPServer
from app.providers import Providers
from app.tools import TOOLS, ToolRegistry

ROOT = Path(__file__).resolve().parents[2]
COMMAND = [sys.executable, '-m', 'app.mcp_server', '--no-env-file']
BUDGET = {'budget_total': 1000, 'group_size': 2, 'days': 2, 'daily_costs': [100.1, 200.2]}
WEATHER = {'destination': '杭州', 'start_date': '2026-12-10', 'end_date': '2026-12-11'}


def message(method, params=None, ident=1):
    return {'jsonrpc': '2.0', 'id': ident, 'method': method,
            **({'params': params} if params is not None else {})}


@pytest.fixture
async def server():
    p = Providers(Settings(_env_file=None, openai_api_key=''), False, lambda *event: None)
    await p.client.aclose()

    def respond(req):
        if req.url.host == 'html.duckduckgo.com':
            return httpx.Response(200, text='<div class="result"><a class="result__a" '
                                  'href="https://example.com/guide">杭州 Guide</a></div>')
        if req.url.host == 'geocoding-api.open-meteo.com':
            return httpx.Response(200, json={'results': [{'latitude': 30, 'longitude': 120}]})
        assert req.url.host == 'api.open-meteo.com'
        return httpx.Response(200, json={'daily': {'time': ['2026-12-10', '2026-12-11'],
                                                 'temperature_2m_max': [15, 16]}})

    p.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    instance = MCPServer(p)
    yield instance
    await instance.close()
    assert p.client.is_closed


async def test_lifecycle_and_schema(server):
    assert (await server.handle_message(json.dumps(message('initialize')))) == {
        'jsonrpc': '2.0', 'id': 1, 'result': {'protocolVersion': '2024-11-05',
        'capabilities': {'tools': {}}, 'serverInfo': {'name': 'xingji-travel-tools', 'version': '1.0.0'}}}
    assert await server.handle_message({'jsonrpc': '2.0', 'method': 'notifications/initialized'}) is None
    assert (await server.handle_message(message('ping', ident='ping'))) == {
        'jsonrpc': '2.0', 'id': 'ping', 'result': {}}
    tools = (await server.handle_message(message('tools/list')))['result']['tools']
    assert {t['name'] for t in tools} == set(TOOLS)
    for tool in tools:
        model, description = TOOLS[tool['name']]
        assert tool['description'] == description
        assert tool['inputSchema'] == model.model_json_schema()


@pytest.mark.parametrize('name,args', [
    ('search_travel_info', {'query': '杭州', 'max_results': 1}),
    ('get_weather_forecast', WEATHER), ('check_budget_allocation', BUDGET)])
async def test_tool_contract_matches_agent(server, name, args):
    # Reuse provider caches to compare source IDs/timestamps as well as data fields.
    expected = await ToolRegistry(server.providers).execute(name, args, node='advisor')
    payload = (await server.handle_message(message('tools/call', {'name': name, 'arguments': args})))['result']
    assert payload == {'content': [{'type': 'text', 'text': json.dumps(expected, ensure_ascii=False)}],
                       'structuredContent': expected, 'isError': False}
    assert expected['ok']
    if name == 'check_budget_allocation':
        assert expected['data']['total_cost'] == 300.3
    else:
        assert server.providers.sources


@pytest.mark.parametrize('name,args,code', [
    ('missing', {}, 'unknown_tool'),
    ('get_weather_forecast', {**WEATHER, 'end_date': '2026-12-09'}, 'invalid_arguments'),
    ('check_budget_allocation', {**BUDGET, 'daily_costs': [10]}, 'invalid_arguments')])
async def test_tool_errors_match_agent(server, name, args, code):
    expected = await ToolRegistry(server.providers).execute(name, args, node='advisor')
    payload = (await server.handle_message(message('tools/call', {'name': name, 'arguments': args})))['result']
    assert payload['isError'] is True
    assert payload['structuredContent'] == expected
    assert json.loads(payload['content'][0]['text']) == expected
    assert expected['error_code'] == code


async def test_timeout_matches_agent(server, monkeypatch):
    async def slow(*args):
        await asyncio.sleep(1)
    monkeypatch.setattr(server.providers, 'search', slow)
    server.registry.tool_timeout = .001
    expected = await ToolRegistry(server.providers, tool_timeout=.001).execute(
        'search_travel_info', {'query': 'slow'}, node='advisor')
    payload = (await server.handle_message(message('tools/call', {
        'name': 'search_travel_info', 'arguments': {'query': 'slow'}})))['result']
    assert payload['isError'] is True
    assert payload['structuredContent'] == expected
    assert expected['error_code'] == 'timeout'


async def test_session_quota(server):
    server.max_tool_calls = 1
    request = message('tools/call', {'name': 'check_budget_allocation', 'arguments': BUDGET})
    assert not (await server.handle_message(request))['result']['isError']
    payload = (await server.handle_message(request))['result']
    direct = ToolRegistry(server.providers)
    await direct.execute('check_budget_allocation', BUDGET, node='advisor', max_tool_calls=1)
    expected = await direct.execute('check_budget_allocation', BUDGET, node='advisor', max_tool_calls=1)
    assert payload['isError'] is True
    assert payload['structuredContent'] == expected
    assert expected['error_code'] == 'quota_exceeded'


async def test_search_quota(server):
    server.providers.searches = 12
    payload = (await server.handle_message(message('tools/call', {
        'name': 'search_travel_info', 'arguments': {'query': 'new'}})))['result']
    assert payload['isError'] is True
    assert payload['structuredContent']['error_code'] == 'quota_exceeded'


@pytest.mark.parametrize('raw,code', [
    ('{', -32700), ('{"x":NaN}', -32700), (b'\xff', -32700),
    ([], -32600), (None, -32600), ({}, -32600),
    ({'jsonrpc': '1.0', 'method': 'ping'}, -32600),
    ({**message('ping'), 'id': True}, -32600),
    (message('missing'), -32601),
    (message('tools/call'), -32602),
    (message('tools/call', {'name': 4}), -32602),
    (message('tools/call', {'name': 'x', 'arguments': []}), -32602),
    (message('tools/call', {'name': 'x', 'arguments': None}), -32602),
    ({**message('tools/call'), 'params': None}, -32602),
    (message('tools/list', []), -32602),
])
async def test_protocol_errors(server, raw, code):
    response = await server.handle_message(raw)
    assert response['error']['code'] == code
    assert response['jsonrpc'] == '2.0'
    assert server.providers.tool_calls == 0


async def test_notifications_and_default_arguments(server):
    for method in ('ping', 'missing', 'tools/call'):
        assert await server.handle_message({'jsonrpc': '2.0', 'method': method}) is None
    response = await server.handle_message(message('tools/call', {'name': 'check_budget_allocation'}))
    assert response['result']['structuredContent']['error_code'] == 'invalid_arguments'


async def test_subprocess_lifecycle_calls_and_errors():
    async with MCPClient(COMMAND, env={'OPENAI_API_KEY': ''}) as client:
        process = client.process
        assert (await client.initialize())['protocolVersion'] == '2024-11-05'
        assert await client.ping() == {}
        assert {t['name'] for t in await client.list_tools()} == set(TOOLS)
        result = await client.call_tool('check_budget_allocation', BUDGET)
        assert not result.is_error
        assert result.result == {'ok': True, 'tool': 'check_budget_allocation', 'data': {
            'total_cost': 300.3, 'per_person': 150.15, 'daily_average': 150.15,
            'budget_difference': 699.7, 'over_budget': False}}
        assert json.loads(result.payload['content'][0]['text']) == result.result
        for name, args, code in [('missing', {}, 'unknown_tool'),
                                 ('check_budget_allocation', {**BUDGET, 'daily_costs': []}, 'invalid_arguments')]:
            result = await client.call_tool(name, args)
            assert result.is_error and result.result['error_code'] == code
        with pytest.raises(MCPProtocolError) as exc:
            await client.request('missing')
        assert exc.value.code == -32601
        assert await client.ping() == {}
        assert await asyncio.gather(client.ping(), client.ping()) == [{}, {}]
    assert process.returncode == 0
    await client.close()


@pytest.mark.parametrize('behavior,error', [
    ('import sys; sys.exit(3)', MCPClientError),
    ('import time; time.sleep(10)', TimeoutError),
    ('print(\'{"jsonrpc":"2.0","id":999,"result":{}}\', flush=True)', MCPClientError),
    ('print(\'{"jsonrpc":"2.0","id":1,"error":null}\', flush=True)', MCPClientError),
    ('print("broken", flush=True)', MCPClientError)])
async def test_client_transport_failures(behavior, error):
    async with MCPClient([sys.executable, '-c', behavior], timeout=.5) as client:
        process = client.process
        with pytest.raises(error):
            await client.ping()
        assert process.returncode is not None


@pytest.mark.parametrize('args,code', [(['--list'], 0),
    (['--call', 'check_budget_allocation', '--args', json.dumps(BUDGET)], 0),
    (['--call', 'missing'], 1)])
async def test_cli(args, code):
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(ROOT / 'scripts/mcp_client_demo.py'), '--no-env-file', *args,
        cwd=ROOT, env={**os.environ, 'OPENAI_API_KEY': ''},
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
    assert process.returncode == code, stderr.decode('utf-8')
    payload = json.loads(stdout)
    assert not stderr
    if '--list' in args:
        assert {t['name'] for t in payload['tools']} == set(TOOLS)
    else:
        assert payload['isError'] == (code == 1)


async def test_raw_stdio_framing_and_notification_silence():
    process = await asyncio.create_subprocess_exec(
        *COMMAND, cwd=ROOT / 'backend', stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    messages = [b'{\n', json.dumps({'jsonrpc': '2.0', 'method': 'notifications/initialized'}).encode() + b'\n',
                json.dumps(message('ping', ident='after-notification')).encode() + b'\n']
    stdout, stderr = await asyncio.wait_for(process.communicate(b''.join(messages)), 15)
    assert process.returncode == 0 and not stderr
    responses = [json.loads(line) for line in stdout.splitlines()]
    assert len(responses) == 2
    assert responses[0]['error']['code'] == -32700
    assert responses[1] == {'jsonrpc': '2.0', 'id': 'after-notification', 'result': {}}
