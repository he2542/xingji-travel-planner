# 部署、配置与恢复

## 运行架构

- 默认使用 `docker-compose.yml` 启动前后端容器：前端仅绑定 `127.0.0.1:18130`，后端仅在 Compose 内部网络提供服务。
- 生产环境建议通过反向代理（Nginx / OpenResty）在 `/travel/` 前缀下提供 HTTPS 与 HTTP Basic 认证保护，并在服务器 `.env` 中配置 `ALLOWED_ORIGINS=https://your-domain.example`。

## 更新与模型配置

1. 在本地运行测试、生成 OpenAPI 类型（`scripts/export_schema.py` + `npm run api:types`）、执行前端生产构建（`npm run build`）。
2. 如目标主机网络受限，可在本地预先准备 Linux CPython 3.12 wheels 与前端 `dist/`，配合 `docker-compose.release.yml` 离线构建镜像。
3. 在服务器部署目录的 `.env` 单独配置 `OPENAI_BASE_URL`、`OPENAI_MODEL`、`OPENAI_API_KEY` 与 `ALLOWED_ORIGINS`（权限设为 `0600`，不入库）。修改配置后执行：

```sh
docker compose up -d --force-recreate backend
```

4. 启动后可通过 `/travel/api/health` 与 `/travel/api/v1/readiness` 检查服务健康和模型配置就绪状态（`readiness` 仅检查配置项非空，不触发真实模型调用）。

## 数据备份

SQLite 使用 WAL 模式（`user_version=3`，含 `tasks`、`events`、`checkpoints`、`task_memories` 表）。请使用 SQLite backup API 生成一致性快照，不要直接复制正在写入的 WAL 文件：

```sh
docker compose exec -T backend python -c "import sqlite3; a=sqlite3.connect('/data/travel.sqlite3'); b=sqlite3.connect('/data/snapshot.sqlite3'); a.backup(b); b.close()"
```

随后通过 `docker cp` 将 `/data/snapshot.sqlite3` 拷出到受保护的备份目录。

## 回退

- 升级前建议为当前镜像打备份标签（如 `xingji-backend:backup-<timestamp>`、`xingji-frontend:backup-<timestamp>`）并导出 SQLite 一致性快照。
- 停止服务时使用 `docker compose down`（**不要加 `-v`**，避免删除持久化数据卷）。如需恢复数据库快照，先停止后端容器再替换数据文件。

## 日志与排查

- `docker compose ps` 查看容器健康状态；
- `docker compose logs --tail 100 backend` 查看后端日志；
- 当前为单进程串行队列（1 个运行中任务、最多 10 个排队），不支持多 Uvicorn worker 并发抢占队列。
