"""Independent asynchronous MCP stdio client; transport uses only the standard library."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys


class MCPClientError(RuntimeError):
    """Subprocess, framing, or response validation failure."""


class MCPProtocolError(MCPClientError):
    def __init__(self, payload):
        self.payload = payload
        self.code = payload['error']['code']
        super().__init__(f"JSON-RPC error {self.code}: {payload['error']['message']}")


@dataclass(frozen=True)
class MCPToolResult:
    is_error: bool
    result: dict
    payload: dict


class MCPClient:
    def __init__(self, command=None, *, cwd=None, env=None, timeout=30):
        if timeout <= 0:
            raise ValueError('timeout must be positive')
        self.command = list(command) if command is not None else [sys.executable, '-m', 'app.mcp_server']
        self.cwd = cwd if cwd is not None else Path(__file__).resolve().parents[1]
        self.env = {**os.environ, **(env or {})}
        self.timeout = timeout
        self.process = None
        self._stderr_task = None
        self._lock = asyncio.Lock()
        self._ident = 0

    async def __aenter__(self):
        if self.process is not None:
            raise MCPClientError('Client is already open')
        self.process = await asyncio.create_subprocess_exec(
            *self.command, cwd=self.cwd, env=self.env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        self._stderr_task = asyncio.create_task(self._drain_stderr())
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def _drain_stderr(self):
        while await self.process.stderr.read(4096):
            pass

    async def _send(self, message):
        if self.process is None or self.process.returncode is not None:
            raise MCPClientError('MCP subprocess is not running')
        self.process.stdin.write((json.dumps(message, ensure_ascii=False, allow_nan=False) + '\n').encode('utf-8'))
        await self.process.stdin.drain()

    async def request(self, method, params=None):
        async with self._lock:
            self._ident += 1
            ident = self._ident
            try:
                async with asyncio.timeout(self.timeout):
                    await self._send({'jsonrpc': '2.0', 'id': ident, 'method': method,
                                      **({'params': params} if params is not None else {})})
                    while True:
                        line = await self.process.stdout.readline()
                        if not line:
                            raise MCPClientError('MCP subprocess exited before responding')
                        try:
                            payload = json.loads(line)
                        except (ValueError, UnicodeDecodeError) as exc:
                            raise MCPClientError('Invalid JSON response') from exc
                        if not isinstance(payload, dict) or payload.get('jsonrpc') != '2.0':
                            raise MCPClientError('Invalid JSON-RPC response')
                        if 'id' not in payload and isinstance(payload.get('method'), str):
                            continue
                        if type(payload.get('id')) is not int or payload['id'] != ident:
                            raise MCPClientError('JSON-RPC response ID mismatch')
                        if ('result' in payload) == ('error' in payload):
                            raise MCPClientError('Response must contain result or error')
                        if 'error' in payload:
                            error = payload['error']
                            if (not isinstance(error, dict) or type(error.get('code')) is not int
                                    or not isinstance(error.get('message'), str)):
                                raise MCPClientError('Invalid JSON-RPC error')
                            raise MCPProtocolError(payload)
                        return payload['result']
            except MCPProtocolError:
                raise
            except asyncio.CancelledError:
                await self.close()
                raise
            except (TimeoutError, MCPClientError, OSError, ValueError):
                # End the session so a late reply cannot be mistaken for another request.
                await self.close()
                raise

    async def initialize(self):
        result = await self.request('initialize', {'protocolVersion': '2024-11-05', 'capabilities': {},
                                                  'clientInfo': {'name': 'xingji-mcp-client', 'version': '1.0.0'}})
        async with self._lock:
            await self._send({'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        return result

    async def ping(self):
        return await self.request('ping')

    async def list_tools(self):
        return (await self.request('tools/list'))['tools']

    async def call_tool(self, name: str, arguments: dict):
        payload = await self.request('tools/call', {'name': name, 'arguments': arguments})
        value = payload.get('structuredContent')
        if value is None:
            value = json.loads(payload['content'][0]['text'])
        if not isinstance(value, dict):
            raise MCPClientError('Tool result must be an object')
        return MCPToolResult(is_error=payload.get('isError', False), result=value, payload=payload)

    async def close(self):
        process = self.process
        if process is None:
            return
        if process.stdin:
            process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), min(self.timeout, 2))
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), 2)
            except TimeoutError:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        if self._stderr_task:
            await self._stderr_task
        self.process = None
