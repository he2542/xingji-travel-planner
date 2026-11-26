# 部署、配置与恢复

## 运行位置

服务器应用：`/opt/travel-planner`，Compose 项目名 `travel-planner`。前端端口仅监听 `127.0.0.1:18130`，后端仅在 Compose 网络可达。公网入口为 `https://your-domain.example/travel/`，整个前缀由 OpenResty Basic 认证保护。密码哈希文件位于站点的 `travel/access.htpasswd`，不要公开该文件。


## 更新与模型配置

1. 在本地运行测试、生成 OpenAPI 类型、执行前端构建。
2. 执行 `scripts/package.py`，通过现有 SSH 密钥上传源码包。
3. 发布包采用本机生成的前端 dist 和 Linux CPython 3.12 wheels，执行 `scripts/package.py --release` 打包。wheels 对应锁定依赖，发布时一并保存 SHA256 清单。`scripts/deploy_remote.py` 在服务器以 root 执行，先备份站点配置和已有部署资料，再通过 `docker-compose.release.yml` 离线安装应用依赖、健康检查、接入路由；基础镜像仍需 Docker Registry。部署回执在服务器 `outputs/deployment.json`。
4. 使用独立 `/opt/travel-planner/.env` 配置模型地址、模型名与密钥。配置完成后在应用目录执行 `sudo docker compose up -d --force-recreate backend`。就绪接口只返回是否已配置，不测试真实连通性；还须手动完成一次真实规划验证。

本轮先上线演示模式，真实模型未配置。演示没有网络资料与真实费用，演示通过仅确认应用交互、工作流、存储与事件链路。

## 数据备份

使用 SQLite backup API 生成一致性快照：

```sh
cd /opt/travel-planner
sudo docker compose exec -T backend python -c "import sqlite3; a=sqlite3.connect('/data/travel.sqlite3'); b=sqlite3.connect('/data/snapshot.sqlite3'); a.backup(b); b.close()"
```

从后端容器复制 `/data/snapshot.sqlite3` 到受保护的备份目录。数据库包含用户的目的地、日期、偏好和历史结果，按个人资料保存。

## 回退

部署前备份目录为 `/var/backups/travel-planner/<UTC时间>`，实际路径见部署回执。

- 首次上线回退：恢复其中的 `travel.conf` 到 `/etc/nginx/conf.d/`，在 OpenResty 容器执行 `nginx -t`，通过后 `nginx -s reload`，再于应用目录执行 `docker compose down`。不要添加 `-v`，保留数据库卷。
- 后续升级回退：使用备份目录记录的镜像，或 `xingji-backend:backup-<时间>`、`xingji-frontend:backup-<时间>`，恢复原 Compose 与站点配置，再启动并核验。数据结构变化时先停后端，保留当前数据副本，再从一致性快照恢复数据库；不要在运行中覆盖 SQLite/WAL 文件。
- 只增加或移除本项目 `/travel/` include；博客根路由和 `/robot/` 的既有访问策略独立维护。

## 日志与排查

`docker compose ps` 查看健康状态；`docker compose logs --tail 100 backend` 查看接口日志。执行事件保存在数据库中，可通过 UI 节点与时间轴核对。失败任务手动重试会创建关联的新任务，真实模式可能再次消耗模型额度。当前一个运行任务、十个等待任务，适合个人使用；不支持多个 Uvicorn worker 或多副本并发抢占队列。
