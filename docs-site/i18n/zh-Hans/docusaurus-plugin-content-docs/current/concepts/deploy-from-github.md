---
sidebar_position: 8
title: 从 GitHub 部署
---

# 从 GitHub 仓库部署工作区

工作区可以像服务器跟随部署分支那样跟随一个 GitHub 仓库：仓库只需关联一次，之后每次推送到该分支，工作区都会自动更新。开发者通过向仓库提交来修改工作区，不需要上传文件，也不需要点更新。

## 仓库里放什么 {#what-goes-in-the-repository}

仓库里放工作区的[蓝图](./blueprints.md)，以下任意一种形式都可以：

| 形式 | 说明 |
| --- | --- |
| `manor.json` 源码目录 | 蓝图拆成每个 Agent、技能、工作流和定时任务各一个文件，提示词是 Markdown。最适合评审和对比改动。 |
| `blueprint.json` | 导出的单个蓝图文件。 |
| `*.manor` | 蓝图包，里面带着起始文件。 |

从现有工作区导出其中任意一种，提交到仓库即可。文件可以放在仓库根目录，也可以放在 `blueprint/` 这样的子目录里。

同一目录下如果有 `Dockerfile`（或一个普通的 Node、Python 应用），在提供独立服务器的部署环境里，它会被构建并发布成工作区自己的服务器。只有蓝图的仓库不需要 `Dockerfile`。

仓库里不需要放任何访问密钥、秘密或工作流文件。

## 关联仓库 {#link-the-repository}

打开工作区，进入**开发 › 代码仓库**。

1. 在“设置 › 集成”里**连接 GitHub**。Manor 用你的连接读取私有仓库，并设置推送通知。
2. **贴上仓库链接**，例如 `https://github.com/acme/store-ops`。也可以贴某个分支或目录的链接：`https://github.com/acme/store-ops/tree/release/blueprint`。Manor 会读取最新提交，并显示找到了什么。
3. **关联并部署。** Manor 把这个提交安装到工作区，并在 GitHub 上给仓库加一个推送 Webhook。

之后只管推送。每次推送到关联的分支，几秒内就会部署，页面会随部署进度更新。

公开仓库不连接 GitHub 也能关联，但这时 Manor 没法自己添加 Webhook，见[无法添加 Webhook 时](#when-the-webhook-cannot-be-added)。

## 一次部署做什么 {#what-a-deploy-does}

每次部署走相同的步骤，部署记录里可以看到：

1. 从 GitHub **读取**提交。
2. 提交里有服务器时，**构建并发布服务器**。
3. 把蓝图**发布**为工作区的下一个版本。
4. 把工作区**更新**到这个版本。仓库里的改动会被应用，直接在工作区里做的修改会保留。

部署在应用前会先预演。任何一步失败，工作区都保持原样，部署记录会写明停在哪一步和原因。修好仓库后再推送，或者点**重试**。

部署进行中到达的推送不会丢：当前部署结束后，会立即部署其中最新的一个。

## 切回之前的部署 {#go-back-to-an-earlier-deploy}

部署记录里每个成功的部署都有**切回**按钮。它把工作区恢复到那次部署的蓝图版本（以及服务器版本），不需要重新构建。工作区会停在那里，直到下一次推送被部署。

## 关闭自动部署 {#turn-automatic-deploys-off}

关闭**推送后自动部署**开关后，推送不再触发部署。关联仍然保留，点**立即部署**仍可按需部署分支的最新提交。

## 无法添加 Webhook 时 {#when-the-webhook-cannot-be-added}

Manor 用关联人的 GitHub 连接添加 Webhook。加不了时，关联和首次部署照常成功，页面会说明原因：

| 原因 | 怎么办 |
| --- | --- |
| 你还没有连接 GitHub | 连接后点**再试一次**。 |
| 你的 GitHub 账号不是仓库管理员 | 请仓库管理员连接 GitHub 后点**再试一次**，或者手动添加 Webhook。 |
| 仓库在 GitHub 上已归档 | 归档的仓库只读：加不了 Webhook，也不会有新提交。用**立即部署**部署现有内容，或者解除关联后换一个仓库。 |
| GitHub 访问不到这个 Manor 的地址 | 常见于本机安装。用**立即部署**来部署，或者给安装环境配置一个公网 HTTPS 地址（`APP_URL`）。 |
| 暂时连不上 GitHub | 点**再试一次**。 |

手动添加时，在 GitHub 上打开仓库，进入 **Settings › Webhooks › Add webhook**，填入页面上显示的 Payload URL 和 Secret。Content type 选 `application/json`，事件选 **Just the push event**。Manor 只接受用这个密钥签名的通知。

## 解除关联 {#unlink}

**解除关联**后不再从仓库部署，GitHub 上的 Webhook 也会被删除。已经部署到工作区的内容保持不变，部署记录也会保留。

## 私有仓库 {#private-repositories}

私有仓库通过某个人的 GitHub 连接读取：你检查、关联或手动部署时用你的连接，推送触发的部署用关联人的连接。令牌只在读取时使用，不会随关联保存。如果这个连接被移除，下一次部署会停在第一步并提示重新连接 GitHub，工作区保持不变。

## 通过编码 Agent {#from-a-coding-agent}

Claude Code 和 Codex 的 Manor 插件把同样的操作提供为工具，在仓库里工作的 Agent 可以替你关联：`inspect_workspace_repository`、`link_workspace_repository`、`get_workspace_repository`、`deploy_workspace_repository`、`rollback_workspace_repository`、`set_workspace_repository_auto` 和 `unlink_workspace_repository`。见[编码 Agent](../integrations/coding-agents.md)。
