# Travel Tools MCP

JSON-RPC 2.0 over stdio，协议版本 `2024-11-05`。每行一个 UTF-8 JSON 消息；stdout 仅输出协议响应，日志写入 stderr。传输格式见 [MCP stdio 规范](https://modelcontextprotocol.io/specification/2024-11-05/basic/transports)。

在仓库根目录启动（使用现有 Python 环境，无新增依赖）：

```powershell
cd backend
..\.venv\Scripts\python.exe -m app.mcp_server
```

默认读取项目 `.env`；`--no-env-file` 使用进程环境和默认配置。`--max-tool-calls 6` 设置单个进程会话的工具调用额度，默认 6；所有工具执行请求（含工具级拒绝）均计数。搜索继续复用原执行器的 12 次上限和缓存，单次超时读取 `TOOL_TIMEOUT`（默认 15 秒）。新会话从新额度开始。

支持 `initialize`、`notifications/initialized`（无响应）、`ping`、`tools/list`、`tools/call`。`initialize` 返回服务名 `xingji-travel-tools`、版本 `1.0.0`、`capabilities: {"tools": {}}`。客户端初始化后发送 initialized 通知。

## 输入 Schema

`tools/list` 直接输出 `app.tools.TOOLS` 各模型的完整 JSON Schema。三种输入均禁止额外字段；字符串自动去除首尾空白。

| 工具 | 字段与约束 |
| --- | --- |
| `search_travel_info` | `query`: 必填字符串，1–120 字符；`max_results`: 整数 1–5，默认 5 |
| `get_weather_forecast` | `destination`: 必填字符串，1–80 字符；`start_date`、`end_date`: 必填 `YYYY-MM-DD` 日期，升序且含首尾共 1–30 天 |
| `check_budget_allocation` | `budget_total`: 必填有限数值 >0；`group_size`: 必填整数 1–20；`days`: 必填整数 1–30；`daily_costs`: 必填有限非负数数组，长度等于 `days` |

预算与每日费用均为人民币全组总额。预算输出 `total_cost`、`per_person`、`daily_average`、`budget_difference`（余额）和 `over_budget`。

## 返回值

`tools/call` 的 `params.name` 为必填字符串，`arguments` 为对象，默认 `{}`。工具结果由现有 `ToolRegistry.execute(node='mcp')` 生成，与 Agent 共用校验、超时及额度逻辑。

```json
{"content":[{"type":"text","text":"{\"ok\":true,\"tool\":\"check_budget_allocation\",\"data\":{\"total_cost\":300.3,\"per_person\":150.15,\"daily_average\":150.15,\"budget_difference\":699.7,\"over_budget\":false}}"}],"structuredContent":{"ok":true,"tool":"check_budget_allocation","data":{"total_cost":300.3,"per_person":150.15,"daily_average":150.15,"budget_difference":699.7,"over_budget":false}},"isError":false}
```

工具错误仍是 JSON-RPC `result`：`isError: true`，`structuredContent` 与文本解码值均为 `{"ok":false,"tool":"...","error_code":"...","message":"..."}`。

| 错误码 | 含义 |
| --- | --- |
| `unknown_tool` | 工具不存在 |
| `invalid_arguments` | 工具模型校验失败（含日期和每日费用长度） |
| `timeout` | 执行器超时 |
| `quota_exceeded` | 会话工具额度或搜索额度耗尽 |
| `-32700` | JSON 解析失败 |
| `-32600` | 非法 JSON-RPC 请求对象 |
| `-32601` | 未知协议方法 |
| `-32602` | params 类型错误、缺少 name 或 arguments 非对象 |
| `-32603` | 未预期的服务端内部异常 |

搜索与天气沿用 Providers 的可用性语义：上游不可用时可返回空数据和天气警告。预算计算完全离线；搜索和天气的常规调用访问原有公开数据源。

## 独立客户端

仓库根目录 CLI（`--no-env-file` 可选）：

```powershell
.\.venv\Scripts\python.exe scripts/mcp_client_demo.py --no-env-file --list
.\.venv\Scripts\python.exe scripts/mcp_client_demo.py --no-env-file --call check_budget_allocation --args '{\"budget_total\":1000,\"group_size\":2,\"days\":2,\"daily_costs\":[100.1,200.2]}'
```

以上调用使用 Windows PowerShell 5.1 的引号转义。Bash 和 PowerShell 7.3+ 标准参数模式使用 `--args '{"budget_total":1000,"group_size":2,"days":2,"daily_costs":[100.1,200.2]}'`。

CLI 输出原始 MCP 工具 payload；退出码 0 成功、1 工具错误、2 客户端/参数错误。

Python（在 backend 下运行）：

```python
import asyncio
from app.mcp_client import MCPClient

async def main():
    async with MCPClient(timeout=30) as client:
        await client.initialize()
        await client.ping()
        print(await client.list_tools())
        response = await client.call_tool('check_budget_allocation', {
            'budget_total': 1000, 'group_size': 2, 'days': 2,
            'daily_costs': [100.1, 200.2],
        })
        print(response.is_error, response.result, response.payload)

asyncio.run(main())
```

`MCPClient(command=[...], cwd=..., env={...}, timeout=30)` 支持自定义进程命令、工作目录和环境覆盖。`list_tools()` 返回工具列表；`call_tool()` 返回 `MCPToolResult`。协议错误抛出 `MCPProtocolError`（含 `code`、`payload`），响应超时抛出 `TimeoutError`，异常退出/ID 不匹配抛出 `MCPClientError`。请求串行匹配 ID；传输失败关闭会话，上下文退出关闭 stdin、等待进程并在必要时终止。
