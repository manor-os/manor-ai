---
title: 升级与发布
---

# 升级与发布

把 Manor AI 的升级当作带数据库迁移的应用发布来对待：先备份、再应用、
然后验证，并始终保留回滚路径。

## 推荐流程 {#recommended-flow}

1. 阅读你要跨越的版本区间的发布说明 / `CHANGELOG.md`。
2. 将 PostgreSQL、MinIO 和 Redis `/1` 一起备份
   （[备份与恢复](backup-restore.md)）。
3. 拉取发布标签，检出已审阅的目标版本。
4. 重新构建镜像并启动服务。数据库迁移由 `manor-migration` 执行。
5. 确认 `manor-migration` 的退出码是 0，且 API 和各 worker 均在运行。

共享部署升级前，应从备份恢复到独立数据库，演练准确的已安装 revision 到候选
revision。检查会话 transcript、工作区/任务数据、凭据引用及在途 run 状态。
实验任务引擎维持默认关闭，升级不会切换既有 run 的引擎。

```bash
git fetch --tags
git checkout v0.3.0
docker compose up --build -d
docker compose ps --all
docker compose logs --tail=200 manor-migration manor-api manor-worker
```

6. 验证：登录、打开一个工作区、跑一次快速的 Agent 对话，并检查
   `GET /health/deep` 返回健康状态。

定时任务没有触发时查看 `manor-beat`，没有派发时查看 `manor-worker-control`。
耗时任务已经入队但未启动时查看 `manor-worker-heavy`。

### 从 0.2.1 升级到 0.3.0 {#paused-jobs}

升级不会重新启用已暂停的定时任务，包括因平台连续故障而被调度器暂停的任务。
升级后请查看最近的运行记录，确认故障已排除，再手动启用仍需运行的任务。
有意暂停的任务请保持原状。

## 回滚 {#rollback}

回滚的难度取决于迁移是否已经应用：

- **没有 schema 变更**：检出上一个版本并执行
  `docker compose up --build -d`。
- **schema 已变更**：恢复升级前的数据库（和对象存储）备份，然后启动
  上一个版本。不要用旧版本应用去跑新版本的 schema。

务必保留紧邻升级前的那份备份，以便数据库和对象存储能够一起恢复。

保留旧镜像/源码 revision 和匹配配置。恢复前停止执行，将 PostgreSQL、MinIO
与 JuiceFS 元数据作为同一组恢复，并在隔离环境演练。未经验证的 Alembic
downgrade 不能作为回滚保证。蓝图 JSON 是可移植配置，不是完整备份。

## 版本标签 {#version-tags}

公开发布从 Git 标签发出。发布工作流会为匹配 `v*` 的标签创建 GitHub
发布说明。在标签之间跟踪 `main` 也可行，但要把它当作滚动发布：升级前
先阅读最近的提交信息，留意包含迁移的变更。
