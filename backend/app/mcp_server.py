"""Travel tools over newline-delimited JSON-RPC 2.0 on stdio."""
import argparse
import asyncio
import json
import logging
import sys

from .config import Settings
from .providers import Providers
from .tools import TOOLS, ToolRegistry


class MCPServer:
    def __init__(self, providers, *, max_tool_calls=6):
        self.providers = providers
        self.registry = ToolRegistry(providers)
        self.max_tool_calls = max_tool_calls

    @staticmethod
    def error(ident, code, message):
        return {'jsonrpc': '2.0', 'id': ident, 'error': {'code': code, 'message': message}}

    async def handle_message(self, raw_or_dict):
        try:
            message = (json.loads(raw_or_dict, parse_constant=self._invalid_constant)
                       if isinstance(raw_or_dict, (str, bytes)) else raw_or_dict)
        except (ValueError, UnicodeDecodeError):
            return self.error(None, -32700, 'Parse error')
        if (not isinstance(message, dict) or message.get('jsonrpc') != '2.0'
                or not isinstance(message.get('method'), str)
                or ('id' in message and (type(message['id']) not in (str, int) and message['id'] is not None))):
            return self.error(None, -32600, 'Invalid Request')
        notification = 'id' not in message
        ident = message.get('id')
        method = message['method']
        params = message.get('params', {})
        if not isinstance(params, dict):
            return None if notification else self.error(ident, -32602, 'Invalid params')
        if method == 'notifications/initialized':
            return None if notification else self.error(ident, -32600, 'Invalid Request')
        if method == 'initialize':
            result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'xingji-travel-tools', 'version': '1.0.0'}}
        elif method == 'ping':
            result = {}
        elif method == 'tools/list':
            result = {'tools': [{'name': name, 'description': desc, 'inputSchema': model.model_json_schema()}
                                for name, (model, desc) in TOOLS.items()]}
        elif method == 'tools/call':
            if not isinstance(params.get('name'), str) or not isinstance(params.get('arguments', {}), dict):
                return None if notification else self.error(ident, -32602, 'Invalid params')
            # Tool execution is a request: notifications never consume quotas or perform I/O.
            if notification:
                return None
            try:
                value = await self.registry.execute(params['name'], params.get('arguments', {}),
                                                    node='mcp', max_tool_calls=self.max_tool_calls)
                result = {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}],
                          'structuredContent': value, 'isError': not value['ok']}
            except Exception:
                logging.exception('MCP tool execution failed')
                return self.error(ident, -32603, 'Internal error')
        else:
            return None if notification else self.error(ident, -32601, 'Method not found')
        return None if notification else {'jsonrpc': '2.0', 'id': ident, 'result': result}

    @staticmethod
    def _invalid_constant(value):
        raise ValueError('Invalid JSON constant')

    async def close(self):
        await self.providers.close()


async def serve(*, no_env_file=False, max_tool_calls=6):
    settings = Settings(_env_file=None) if no_env_file else Settings()
    server = MCPServer(Providers(settings, False, lambda *event: None), max_tool_calls=max_tool_calls)
    try:
        while raw := await asyncio.to_thread(sys.stdin.buffer.readline):
            response = await server.handle_message(raw)
            if response is not None:
                sys.stdout.buffer.write((json.dumps(response, ensure_ascii=False) + '\n').encode('utf-8'))
                sys.stdout.buffer.flush()
    finally:
        await server.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--no-env-file', action='store_true', help='Use environment/defaults without reading .env')
    parser.add_argument('--max-tool-calls', type=int, default=6, help='Call quota for this stdio session')
    args = parser.parse_args()
    if args.max_tool_calls < 0:
        parser.error('--max-tool-calls must be nonnegative')
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    asyncio.run(serve(no_env_file=args.no_env_file, max_tool_calls=args.max_tool_calls))


if __name__ == '__main__':
    main()
