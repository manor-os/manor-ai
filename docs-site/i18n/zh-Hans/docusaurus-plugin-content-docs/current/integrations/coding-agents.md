---
title: 在编码工具里搭建
---

# 在编码工具里搭建

你可以在 Claude Code 或 Codex 里搭建和修改 Manor AI 的工作区。编码工具以你的身份登录 Manor AI，使用你在当前团队里的角色：你在 Manor AI 里能做什么，它就只能做什么。

Manor 插件给编码工具带来两样东西：

- **技能**：教它怎样搭建、管理版本、测试和交付一个工作区。
- **连接**：连到 Manor AI 的 MCP 端点，地址是 `<你的 Manor 地址>/api/v1/mcp`。

:::note
插件自带的连接名叫 `manor`，登录的是 Manor Cloud（`https://app.manorai.xyz`）。如果你运行的是自己部署的 Manor AI，请先安装插件以获得技能，再按[连接到你自己的实例](#connect-to-your-own-instance)添加一个指向自己实例的连接。否则编码工具会搭建到 Manor Cloud，而不是你的实例。
:::

## Claude Code {#claude-code}

在终端里运行：

```bash
claude plugin marketplace add manor-os/manor-os
```

```bash
claude plugin install manor@manor
```

然后在 Claude Code 里输入 `/mcp`，选择 **manor** 登录。浏览器会打开 Manor AI 的授权页面，你可以在那里选择完整访问或只读访问。

## Codex {#codex}

在终端里运行：

```bash
codex plugin marketplace add manor-os/manor-os
```

然后在 Codex 里输入 `/plugins`，安装 **Manor**。Codex 第一次用到这个连接时，会打开浏览器让你登录。

## 连接到你自己的实例 {#connect-to-your-own-instance}

装好插件后，用一个单独的名字添加你自己的实例。把 `https://manor.example.com` 换成你打开 Manor AI 时用的地址。

Claude Code：

```bash
claude mcp add --transport http manor-self-hosted https://manor.example.com/api/v1/mcp
```

然后输入 `/mcp`，选择 **manor-self-hosted** 登录。

Codex：

```bash
codex mcp add manor-self-hosted --url https://manor.example.com/api/v1/mcp
```

```bash
codex mcp login manor-self-hosted
```

要让登录正常工作，服务器需要把 `APP_URL` 设为它的公开地址，并把 `/.well-known/oauth-authorization-server` 和 `/.well-known/oauth-protected-resource*` 转发给 API。随附的 nginx 配置已经这样做了。

## 检查连接 {#check-the-connection}

让编码工具运行 `whoami` 工具。它会返回你的账号、团队和角色。如果团队不是你预期的那个，说明编码工具登录的 Manor AI 和你打开的不是同一个。

## 访问密钥 {#access-keys}

在无法用浏览器登录的地方（例如 CI），到**设置 → 安全 → 已连接的应用和 Agent**创建一个访问密钥，并以 `Authorization: Bearer manor_pat_…` 请求头发送。密钥只能访问 MCP 端点，权限是创建时选定的；撤销、过期或你在所有设备上退出登录后，它就失效。

给自动部署用的密钥，创建时在**可用范围**里选一个工作区。这把密钥只能在这个工作区里工作：它的数据库、服务、演练、工作流和知识库。它看不到别的工作区、团队成员和账单，不能把工作区导出成方案包，也不能删除工作区；你一旦不再能修改这个工作区，它就失效。

## 从代码仓库部署 {#deploying-from-a-repository}

把工作区的方案包文件放在代码仓库里，让 CI 用一把只限这个工作区的密钥来部署。任务先用 `create_upload` 上传文件，再调用 `deploy_workspace`，第一次加上 `adopt: true`。这一次调用会把文件发布为工作区的下一个版本，并把工作区更新过去，你在 Manor AI 里自己做的修改会保留。

写入任何东西之前，数据库表结构的变更和工作区服务的新版本，都会先在一份数据副本上试一遍：跑服务的验收用例，再重放最近的真实只读请求。只要有一步失败，工作区就保持原样，调用返回的错误会写明是哪一步失败。

在拉取请求上，用 `check_only: true` 调用 `deploy_workspace`。它不发布、不改动任何东西，只报告这个文件会成为哪个版本，并在副本上跑同样的试验。

Manor 插件自带一套现成的 GitHub Actions 配置：一个工作流文件和一个不需要任何依赖的 Python 小脚本。让你的编码工具把它们加到工作区方案包文件旁边，再在仓库的 Actions 设置里添加变量 `MANOR_URL`、`MANOR_WORKSPACE_ID` 和密钥 `MANOR_ACCESS_KEY`。之后每个拉取请求都会跑检查，每次推送到 `main` 都会部署。Manor 没有应用这个文件时，任务会失败，任务摘要里写明是哪一步失败。

## 开发者视图 {#developer-view}

开发者视图会给你管理的工作区加上**开发**一栏，显示最近的运行（失败的会带上原因），以及每个自动化最近 30 天的表现。

在**设置 → 开发者**里打开它。你第一次让编码工具登录，或第一次创建访问密钥时，Manor AI 也会替你打开。如果你自己把它关掉，它就一直保持关闭。

开发者视图只改变你看到的内容，不改变任何人能做什么。
