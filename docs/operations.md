# 部署、配置与恢复

## 运行架构

- 默认使用 `docker-compose.yml` 启动前后端容器：前端仅绑定 `127.0.0.1:18130`，后端仅在 Compose 内部网络提供服务。
- 生产站点在 `/travel/` 提供 HTTPS，工作台允许匿名浏览，应用通过同源 Cookie 识别账号。外层网关转发到本机前端，保留路径前缀，前端代理再转发 API。

## 账号初始化、权限与限流配置

### 初次启动与历史归属

在受保护的环境文件中配置以下变量，示例中的占位符须替换。首次开放注册前完成初始化，确认两个邮箱的归属，并使用不同的强密码。

```dotenv
ALLOWED_ORIGINS=https://your-domain.example
INITIAL_USER_EMAIL=owner@example.test
INITIAL_USER_PASSWORD=<initial-user-secret>
INITIAL_USER_NAME=历史档案持有人
ADMIN_EMAIL=admin@example.test
ADMIN_PASSWORD=<admin-secret>
ADMIN_NAME=管理员
LIVE_INVITE_CODE=<invite-secret>
COOKIE_SECURE=true
SESSION_TTL_DAYS=14
TRUST_PROXY_HEADERS=true
LIVE_DAILY_LIMIT=20
RATE_LIMIT_ENABLED=true
AUTH_RATE_LIMIT=15
WRITE_RATE_LIMIT=20
EXPORT_RATE_LIMIT=15
READ_RATE_LIMIT=120
MAX_SSE_PER_USER=4
MAX_REQUEST_BYTES=65536
```

- 邮箱和密码成对生效，密码为 8–128 个字符。启动时创建缺失账号，两类初始化账号都开通真实生成。已有同邮箱账号沿用原密码和昵称，`ADMIN_*` 会将其提升为管理员并重新启用。核验后移除两组初始化变量并重建应用，避免重启覆盖后台调整的权限。
- 数据库升级至 v4 后，`user_id` 为空的历史任务归初始用户。仅当 `INITIAL_USER_EMAIL` 留空时才回退到初始化管理员。没有有效接收人时历史任务保留为未分配，补齐配置后重启。已有归属的任务保持原主。管理员可管理账号和查看计数，旅程内容仍按所有者隔离。
- `LIVE_INVITE_CODE` 留空关闭邀请码。普通用户默认使用演示，可在注册时填写邀请码或登录后激活。管理员也可在「用户管理」开关真实生成和账号状态。禁用会删除该账号的会话，重新启用后需再次登录。换码或清空邀请码保留已开通的权限。
- `COOKIE_SECURE=true` 用于 HTTPS。会话 Cookie 带 HttpOnly 和 SameSite=Lax，默认有效期 14 天。本地 HTTP 调试保留 `COOKIE_SECURE=false`。允许来源填完整的协议、主机和可选端口，多个来源用逗号分隔，省略路径。
- 只有在应用入口限制为可信代理、边缘网关覆盖客户端转发头后，才设置 `TRUST_PROXY_HEADERS=true`。应用优先取 `X-Real-IP`，其次取 `X-Forwarded-For` 首项。前置 CDN 时先限定可信节点并还原访问者地址，否则共享出口会合并计数。

### 邮箱验证码

默认不启用邮箱验证码。后端读取到非空的 `SMTP_HOST`、`SMTP_USERNAME` 和 `SMTP_PASSWORD` 后，注册需验证邮箱，登录可选择密码或验证码。修改环境变量后重启后端，使用 Compose 时重建后端容器。检查 `GET /travel/api/v1/readiness` 的 `email_code_enabled` 和 `email_code_cooldown_seconds`，再用测试邮箱确认收信和登录。

在受保护的后端环境文件中填写服务商提供的 SMTP 主机、登录账号和 SMTP 密码或授权码。`SMTP_FROM` 为服务商允许的发件地址，留空时使用 `SMTP_USERNAME`。

```dotenv
SMTP_HOST=smtp.example.com
SMTP_PORT=465
SMTP_USERNAME=noreply@example.com
SMTP_PASSWORD=<smtp-secret>
SMTP_FROM=noreply@example.com
SMTP_USE_SSL=true
EMAIL_CODE_DEV_ECHO=false
```

QQ、163 或企业邮箱需先开通 SMTP，按服务商提供的端口选择连接方式。使用 SSL/TLS 直连时，常用上例的 `SMTP_PORT=465` 和 `SMTP_USE_SSL=true`。使用 STARTTLS 时，设置 `SMTP_PORT=587` 和 `SMTP_USE_SSL=false`，后端会在登录前升级到 TLS。

| 变量及默认值 | 作用 |
| --- | --- |
| `EMAIL_CODE_TTL_SECONDS=600` | 验证码有效期为 10 分钟。同一邮箱、同一用途重新发码后，旧码失效 |
| `EMAIL_CODE_COOLDOWN_SECONDS=60` | 同一邮箱、同一用途两次发码的最短间隔，单位为秒。注册与登录分别计时 |
| `EMAIL_CODE_MAX_ATTEMPTS=5` | 单个验证码允许的错误次数，达到上限后需重新获取 |
| `EMAIL_CODE_RATE_LIMIT=6` | 启用请求限流时，每个 IP 每 60 秒最多请求发码 6 次 |
| `EMAIL_CODE_DAILY_LIMIT=20` | 每个邮箱按 UTC 自然日计算的发码上限，注册与登录共享 |
| `EMAIL_CODE_DEV_ECHO=false` | 仅限本地无 SMTP 调试。开启后，接口通过 `dev_code` 返回验证码，弹窗直接显示 |

**生产环境严禁开启 `EMAIL_CODE_DEV_ECHO=true`。** SMTP 配置缺失时，开启回显会让请求者直接取得验证码，无需访问收件箱即可登录。

### 应用层限额

| 变量及默认值 | 计数范围 |
| --- | --- |
| `AUTH_RATE_LIMIT=15` | 每 IP 每 60 秒，登录、注册和激活共享 |
| `WRITE_RATE_LIMIT=20` | 每账号每 60 秒，创建、重试、续跑、更正和需求解析共享 |
| `READ_RATE_LIMIT=120` | 每 IP 每 60 秒，覆盖全部 v1 GET，包括导出和 SSE 建连 |
| `EXPORT_RATE_LIMIT=15` | 每 IP 与账号组合每 60 秒，导出额外计数 |
| `MAX_SSE_PER_USER=4` | 账号、IP 分别检查同时打开的事件流 |
| `LIVE_DAILY_LIMIT=20` | 普通账号按 UTC 自然日统计新建真实任务，含失败任务和新建重试。到限后也会阻止真实任务续跑、更正。管理员免每日额度，仍需真实生成权限 |

`RATE_LIMIT_ENABLED` 控制进程内的请求频率限制。SSE 并发、每日任务额度及请求体大小独立生效。频率超限时按 429 的 `Retry-After` 等待。每日额度耗尽时等到下个 UTC 日或使用演示。真实需求解析受写入频率限制，未计入每日新建任务数。

### 从外层 HTTP Basic Auth 切换

1. 保留外层认证，暂停写入并等待队列清空，备份环境文件、网关配置、镜像与 SQLite 一致性快照。记录原任务数。
2. 配置初始化账号、同源地址和代理头，部署匹配的前后端。通过原外层认证进入工作台，核验管理员、历史归属及计数。用独立浏览器会话检查普通用户只能查看自己的旅程，跨账号读取返回 404。
3. 确认网关仅向可信上游转发并通过配置检查。在覆盖 `/travel`、`/travel/`、静态资源和 API 的位置移除 Basic 认证，继承上层认证时显式设置 `auth_basic off;`。检查是否有更具体的 location 仍会发起认证挑战。保留其他站点的认证策略。用 `nginx -t` 或 `openresty -t` 检查后平滑重载。
4. 用全新会话验证无 Basic 弹窗、工作台可见、`GET /travel/api/v1/auth/me` 返回 `authenticated=false`、匿名读取任务列表返回 401。验证登录、演示创建、SSE、导出和退出。检查 Cookie 的 Secure 属性和 429 日志。归属异常时先恢复外层认证并暂停写入，再按回退步骤处理。

### OpenResty / Nginx 网关防护模板

以下起始值按单 IP 区分认证、写入、导出和常规请求。将第一段放入 `http`，用第二段替换现有 HTTPS 站点对应的代理位置。模板使用 Compose 默认的本机回环端口。对照 [请求限速模块](https://nginx.org/en/docs/http/ngx_http_limit_req_module.html)、[并发限制模块](https://nginx.org/en/docs/http/ngx_http_limit_conn_module.html) 和 [map 模块](https://nginx.org/en/docs/http/ngx_http_map_module.html) 核对部署版本。空键跳过计数，每次请求只命中一个频率区。

```nginx
# http
map "$request_method:$uri" $travel_class {
    ~^POST:/travel/api/v1/auth/                  auth;
    ~^GET:/travel/api/v1/tasks/[^/]+/export/?$   export;
    ~^(POST|PATCH|PUT|DELETE):/travel/api/       write;
    default                                      general;
}
map $travel_class $travel_auth_ip    { default ""; auth    $binary_remote_addr; }
map $travel_class $travel_write_ip   { default ""; write   $binary_remote_addr; }
map $travel_class $travel_export_ip  { default ""; export  $binary_remote_addr; }
map $travel_class $travel_general_ip { default ""; general $binary_remote_addr; }

limit_req_zone $travel_auth_ip    zone=travel_auth:10m    rate=15r/m;
limit_req_zone $travel_write_ip   zone=travel_write:10m   rate=2r/s;
limit_req_zone $travel_export_ip  zone=travel_export:10m  rate=15r/m;
limit_req_zone $travel_general_ip zone=travel_general:10m rate=8r/s;
limit_conn_zone $binary_remote_addr zone=travel_clients:10m;
```

```nginx
# HTTPS server
location = /travel { return 301 /travel/; }
location ^~ /travel/ {
    auth_basic off;
    client_max_body_size 128k;
    limit_req_status 429;
    limit_conn_status 429;
    limit_conn travel_clients 20;
    limit_req zone=travel_auth    burst=5  nodelay;
    limit_req zone=travel_write   burst=8  nodelay;
    limit_req zone=travel_export  burst=4  nodelay;
    limit_req zone=travel_general burst=30 nodelay;

    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;
    proxy_read_timeout 660s;
    proxy_pass http://127.0.0.1:18130;
}
```

网关先拦截高频抓取、突发请求和过多连接，常规区还覆盖静态资源。根据冷启动资源数、共享 IP 和长连接情况调整突发量与并发数。应用继续按账号校验身份、归属、权限和用量。外层请求体上限为 128 KiB，仓库内前端代理为 32 KiB，应用默认 64 KiB，经过三层时有效上限为 32 KiB。大规模分布式流量可能在到达网关前耗尽带宽，需要配合上游 DDoS 清洗或 CDN 防护。

## 更新与模型配置

1. 在本地运行测试、生成 OpenAPI 类型（`scripts/export_schema.py` + `npm run api:types`）、执行前端生产构建（`npm run build`）。
2. 如目标主机网络受限，可在本地预先准备 Linux CPython 3.12 wheels 与前端 `dist/`，配合 `docker-compose.release.yml` 离线构建镜像。
3. 在服务器部署目录的 `.env` 单独配置 `OPENAI_BASE_URL`、`OPENAI_MODEL`、`OPENAI_API_KEY` 与 `ALLOWED_ORIGINS`（权限设为 `0600`，不入库）。修改配置后执行：

```sh
docker compose up -d --force-recreate backend
```

4. 启动后可通过 `/travel/api/health` 与 `/travel/api/v1/readiness` 检查服务健康和模型配置就绪状态（`readiness` 仅检查配置项非空，不触发真实模型调用）。

## Langfuse 可观测配置（可选）

在后端设置以下环境变量，重启服务后运行一次演示任务，在 Langfuse 中查找 `xingji.travel_workflow`。

| 环境变量 | 配置说明 |
| --- | --- |
| `LANGFUSE_ENABLED` | 默认 `false`，设为 `true` 启用 |
| `LANGFUSE_PUBLIC_KEY` | Langfuse 项目公钥 |
| `LANGFUSE_SECRET_KEY` | 同一项目的密钥，仅在后端配置 |
| `LANGFUSE_BASE_URL` | 默认使用 Langfuse Cloud（`https://cloud.langfuse.com`），自托管时填实例根地址 |
| `LANGFUSE_ENVIRONMENT` | 环境标签，默认 `development` |
| `LANGFUSE_TIMEOUT` | SDK 请求超时秒数，默认 `5` |

未启用或缺少任一密钥时自动进入 No-op 模式，不加载 SDK，网络上报开销为零。
上报前按敏感字段和已配置的密钥值双层脱敏。SDK 初始化或上报失败时记录告警，行程生成照常进行。

工作流结束时自动向当前 Trace 写入以下评分。保留检查点的中断只标记错误，跳过评分。

- `plan_valid`（BOOLEAN）表示行程是否通过校验并交付，带警告的交付也计为成功。
- `repair_triggered`（BOOLEAN）表示是否触发修订。
- `warnings_count`（NUMERIC）记录交付结果中去重后的警告数，失败时省略。
- `context_saved_ratio`（NUMERIC）为各节点累计节省字符数除以累计原始字符数，保留四位小数。原始字符总数为零时省略。

## 数据备份

SQLite 使用 WAL 模式（`user_version=4`，含 `tasks`、`events`、`checkpoints`、`task_memories`、`users`、`sessions` 表）。请使用 SQLite backup API 生成一致性快照，不要直接复制正在写入的 WAL 文件：

```sh
docker compose exec -T backend python -c "import sqlite3; a=sqlite3.connect('/data/travel.sqlite3'); b=sqlite3.connect('/data/snapshot.sqlite3'); a.backup(b); b.close()"
```

随后通过 `docker cp` 将 `/data/snapshot.sqlite3` 拷出到受保护的备份目录。

## 回退

- 升级前建议为当前镜像打备份标签（如 `<backend-image>:backup-<timestamp>`、`<frontend-image>:backup-<timestamp>`）并导出 SQLite 一致性快照。
- 停止服务时使用 `docker compose down`（**不要加 `-v`**，避免删除持久化数据卷）。如需恢复数据库快照，先停止后端并保留当前库及 WAL 文件。将匹配旧版本的一致性快照恢复到干净目录，避免混用不同版本的 WAL。恢复旧镜像前重新启用外层认证，核对快照时间之后的新增数据。

## 日志与排查

- `docker compose ps` 查看容器健康状态；
- `docker compose logs --tail 100 backend` 查看后端日志；
- 当前为单进程串行队列（1 个运行中任务、最多 10 个排队），不支持多 Uvicorn worker 并发抢占队列。
