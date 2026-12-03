---
sidebar_position: 5
title: Docker Compose
---

# Docker Compose

Compose 技术栈是在单台主机上运行一个接近生产环境的 Manor AI 实例
的最快方式。

## 核心服务 {#core-services}

以下服务在直接执行 `docker compose up` 时启动：

| 服务 | 角色 |
| --- | --- |
| `manor-web` | Nginx 在端口 `18080` 提供 React 前端，并代理 API 请求。 |
| `manor-api`、`manor-chat` | 应用 API 和聊天 API。 |
| `manor-migration` | 初始化并迁移数据库；成功后以退出码 0 结束。 |
| `manor-beat` | 将定时任务放入队列。 |
| `manor-worker`、`manor-worker-room` | 分别处理交互与恢复任务、房间 Agent 任务。 |
| `manor-worker-control`、`manor-worker-heavy` | 分别处理控制平面任务和耗时任务。 |
| `postgres` | 带 pgvector 的 PostgreSQL 16（`pgvector/pgvector:pg16`）。 |
| `redis` | 缓存、Celery broker、限流后端与 JuiceFS 元数据。 |
| `minio` | 兼容 S3 的对象存储。 |
| `juicefs-init` | 首次启动时初始化实体文件系统，挂载由运行时服务完成。 |
| `ollama` + `ollama-init` | 本地 embedding 运行时。`ollama-init` 在首次启动时预加载 `mxbai-embed-large`，让文档 RAG 开箱即用；没有该模型时，embedding 调用会失败，搜索会退化为纯文本搜索。 |
| `manor-sandbox` | 隔离的代码执行服务，管理按运行分配的 Docker 容器。 |
| `sandbox-skill-image` | 构建沙箱子容器使用的基础镜像，因此 `docker compose up --build -d` 无需单独的预构建步骤。 |
| `vault` | 用于开发风格部署的本地密钥加密助手（Vault transit）。 |

### Worker 分工 {#the-two-worker-split}

各 worker 共享 API 镜像，但消费不同的队列。任务已触发却未开始时，用
`docker compose ps --all` 检查对应的消费者：`manor-worker-control` 消费 `celery`，
`manor-worker-heavy` 消费 `heavy` 和 `work`，`manor-worker-room` 消费 `room-agents`，
`manor-worker` 消费 `interactive` 和 `recovery-v2`。`manor-beat` 负责调度，不执行任务。

### Redis 数据库分配 {#redis-database-allocation}

一个 Redis 实例通过独立的逻辑数据库承担四种角色：

| DB | 用途 |
| --- | --- |
| `/0` | 应用缓存、限流、在线状态（`REDIS_URL`） |
| `/1` | JuiceFS 元数据（`JUICEFS_META_URL`） |
| `/2` | Celery broker |
| `/3` | Celery 结果后端 |

如果你将 Manor 指向外部 Redis，请保持这些数据库彼此分离。

## 可选 profile {#optional-profiles}

使用 `--profile <name>` 启用额外服务：

| Profile | 服务 | 增加的能力 |
| --- | --- | --- |
| `nango` | `nango-server`, `nango-postgres` | 自托管的 [Nango](integrations/nango)，提供 200+ SaaS OAuth 集成。 |
| `wechat` | `wechat-runner` | 微信渠道桥接。启动后打开 `http://localhost:8801/qr.png` 并用微信扫码配对。 |
| `observability` | `jaeger` | 用于 OpenTelemetry 追踪的 Jaeger all-in-one（通过 `OTEL_ENABLED=true` 启用）。 |
| `jimeng` | `jimeng-api` | 可选的即梦（Jimeng）图像生成网关。 |

```bash
docker compose --profile nango up -d
```

## 常用命令 {#common-commands}

```bash
docker compose up --build -d
docker compose ps
docker compose logs --tail=100 manor-api
docker compose logs --tail=100 manor-worker
docker compose down
```

## Compose 网络冲突 {#compose-network-conflicts}

Manor 会在一个私有 `/24` 网络接近末尾的位置为 Caddy 和 Web 代理保留两个
地址，并将它们排除在容器动态地址池之外。如果默认的 `172.30.0.0/24` 与
其他本地网络或 VPN 网络重叠，请在 `.env` 中一次性修改前三个八位组：

```bash
MANOR_DOCKER_NETWORK_PREFIX=10.50.7
```

该设置会同时派生出 `10.50.7.0/24`、`10.50.7.0/25` 动态地址池，以及代理
地址 `10.50.7.250` 和 `10.50.7.251`。请使用三个十进制八位组，不要附加
CIDR 后缀。

## 重建单个服务 {#rebuilding-one-service}

```bash
docker compose build manor-api
docker compose up -d
```

应用 API、迁移服务、聊天 API、各 worker 和调度器共享 `manor-api` 镜像。
重建后要在整套服务上应用新镜像，而不只是重启 API。

## 健康检查 {#health-checks}

先用 `docker compose ps --all` 查看运行中和一次性服务。并非每个服务都定义了
健康检查。服务不健康或初始化任务以非零码退出时，查看相关日志：

```bash
docker compose logs postgres --tail=100
docker compose logs redis --tail=100
docker compose logs --tail=200 manor-migration manor-api
```

API 还暴露了 `GET /health`、`GET /health/ready` 和
`GET /health/deep`（检查数据库、Redis 和存储）。控制平面
worker 会在 Compose 网络内部探测 `http://api:8000/health/deep`，作为
运维监控的一部分。

启动顺序通过依赖关系强制执行：`juicefs-init` 和
`ollama-init` 必须在 API 和 worker 启动前完成，因此首次
启动较慢（镜像拉取、模型下载）是正常现象。

## 持久化数据 {#persistent-data}

命名卷保存所有状态：

| 卷 | 内容 |
| --- | --- |
| `pg_data` | PostgreSQL 数据目录 |
| `redis_data` | Redis 持久化数据 |
| `minio_data` | 对象存储（上传文件、JuiceFS 数据块） |
| `ollama_data` | 已下载的 embedding 模型 |
| `wechat_runner_data` | 微信会话状态（profile `wechat`） |
| `nango_pg_data` | Nango 自己的数据库（profile `nango`） |

除非你打算重置部署，否则不要删除卷。升级前请
先创建备份——参见[备份与恢复](operations/backup-restore.md)。

## 干净地停止 {#stopping-cleanly}

worker 通过 FUSE 挂载 JuiceFS，停止时有 30 秒的宽限期，
用于排空进行中的任务并将缓存刷写到 MinIO。请优先使用
`docker compose stop` / `docker compose down`，而不是直接杀掉容器；在
刷写过程中收到 SIGKILL 可能会留下卡死的 FUSE 挂载，需要手动清理。
