"""Launch a travel MCP subprocess and list or call its tools."""
import argparse
import asyncio
import json
from pathlib import Path
import sys

BACKEND = Path(__file__).resolve().parents[1] / 'backend'
sys.path.insert(0, str(BACKEND))

from app.mcp_client import MCPClient


async def run(args):
    command = [sys.executable, '-m', 'app.mcp_server']
    if args.no_env_file:
        command.append('--no-env-file')
    async with MCPClient(command, cwd=BACKEND) as client:
        await client.initialize()
        if args.list:
            print(json.dumps({'tools': await client.list_tools()}, ensure_ascii=False))
        else:
            value = await client.call_tool(args.call, args.args)
            print(json.dumps(value.payload, ensure_ascii=False))
            return int(value.is_error)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--list', action='store_true')
    action.add_argument('--call', metavar='TOOL')
    parser.add_argument('--args', type=json.loads, default={}, metavar='JSON')
    parser.add_argument('--no-env-file', action='store_true')
    args = parser.parse_args()
    if not isinstance(args.args, dict):
        parser.error('--args must be a JSON object')
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        return asyncio.run(run(args))
    except (RuntimeError, OSError, TimeoutError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
