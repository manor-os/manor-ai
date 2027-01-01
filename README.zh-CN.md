<p align="center">
  <img src="./docs-site/static/img/content.png" width="750" alt="Manor AI logo" style="max-width: 100%" />
</p>

<h1 align="center">Manor AI</h1>

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

<p align="center">
  <strong>自托管 AI 工作区:受治理的 Agent、任务、工具与知识。</strong>
</p>

<p align="center">
  让 Agent 基于团队知识和受限工具执行工作,敏感操作先经人工审批,
  运营数据始终留在你自己掌控的基础设施内。
</p>

<p align="center">
  <a href="https://github.com/manor-os/manor-ai"><strong>⭐ Star Manor AI</strong></a>
  ·
  <a href="https://app.manorai.xyz/"><strong>在云端试用 Manor</strong></a>
  ·
  <a href="#5-分钟快速开始"><strong>🚀 用 Docker Compose 运行</strong></a>
  ·
  <a href="https://github.com/manor-os/manor-ai/issues/new/choose"><strong>💬 提交 Issue</strong></a>
</p>

<p align="center">
  <a href="https://manor-os.github.io/docs/manor-ai/zh-Hans/quickstart"><strong>5 分钟快速开始</strong></a>
  ·
  <a href="https://github.com/manor-os/manor-ai/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22"><strong>适合新人的 Issue</strong></a>
  ·
  <a href="https://manor-os.github.io/docs/manor-ai/zh-Hans/"><strong>中文文档</strong></a>
  ·
  <a href="https://github.com/manor-os/manor-ai"><strong>GitHub</strong></a>
  ·
  <a href="https://x.com/CalvinLin173676"><strong>Twitter</strong></a>
  ·
  <a href="https://manorai.xyz/"><strong>官网</strong></a>
</p>

<p align="center">
  <a href="LICENSE"><img alt="License" src="https://img.shields.io/badge/license-Sustainable%20Use-lightgrey"></a>
  <a href="https://github.com/manor-os/manor-ai/stargazers"><img alt="GitHub stars" src="https://img.shields.io/github/stars/manor-os/manor-ai?style=flat&logo=github"></a>
  <a href="https://github.com/manor-os/manor-ai/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22"><img alt="Good first issues" src="https://img.shields.io/github/issues/manor-os/manor-ai/good%20first%20issue?label=good%20first%20issues&color=7057ff"></a>
  <a href="https://x.com/CalvinLin173676"><img alt="Follow on X" src="https://img.shields.io/badge/X-Follow-000000?logo=x&logoColor=white"></a>
  <a href="https://manorai.xyz/"><img alt="Website" src="https://img.shields.io/badge/Website-manorai.xyz-0f766e"></a>
</p>

<div align="center">
  <video src="https://github.com/user-attachments/assets/89aac5f8-3fbb-405b-81e0-6522e8df1513" width="900" controls poster="./docs-site/static/img/social-card.png"></video>
</div>

## 为什么选择 Manor AI

大多数 AI 产品止步于聊天。真实团队需要的是围绕 AI 的运营层:共享上下文、
可持续追踪的任务、受限工具、审批流程、审计记录,以及把敏感数据留在自己
基础设施内的方式。

Manor AI 就是为这一层而生:模型选择、工作区记忆、任务、权限与人工审核在
这里汇合成一个产品界面。

### 拥有运行时,而不只是聊天框

Manor AI 把 AI 工作区的核心界面收进一个运行时:聊天、文档、Agent、目标、
工作流、报表、集成、设置,以及支撑它们的基础设施。自托管应用、数据库、
文件、Agent 运行时和集成界面;自带模型密钥,而不是把工作区交给托管黑盒。
模型提供商密钥配置在你的部署中,运营数据保留在你的基础设施内。

### 把提示词变成可追责的工作

Agent 通过目标、任务、工作区上下文、工具权限与人工审批闸口开展工作。重要
的自动化会留下持久的状态、证据与审核节点,而不是消失在一次性的聊天记录
里。目标会拆解为关联的执行步骤,团队可以检查并持续改进。

### 让治理成为产品的一部分

审批闸口、受限工具、审计日志、工作区权限与运行时信号,使自动化在触及关键
流程之前就可被审视。规则对运营者可见,并映射为运行时中的强制模式。

## Manor AI 如何工作

Manor AI 围绕工作区组织。工作区是人、Agent、文档、任务、目标、工具、凭据
与治理规则汇合的边界。

```text
Browser workspace
  |
  v
React web app
  |
  v
FastAPI control plane  <----> PostgreSQL + pgvector
  |                       |   Redis
  |                       |   MinIO / JuiceFS
  v
Worker runtime
  |
  +-- Agent task execution
  +-- Skills and scoped tools
  +-- Sandbox service
  +-- Webhooks / OAuth / Nango integrations
  +-- Human approval checkpoints
```

| 概念 | 在 Manor AI 中的含义 |
| --- | --- |
| 工作区 | 人、Agent、文档、任务、知识、凭据与审计历史的运营边界。 |
| Agent | 可复用的 AI 工作者,带指令、模型偏好、工具绑定、技能与治理规则。 |
| 目标 / 任务 | 持久的工作对象,把提示词变成可追踪的执行、证据、评论、审批与状态。 |
| 知识 | 上传的文档与抽取的文本,通过 PostgreSQL + pgvector 建立工作区检索。 |
| 工具 / 技能 | 有边界的能力与指令包,定义 Agent 能做什么、该怎么做。 |
| HITL 治理 | 审批与拒绝策略,在 Agent 影响外部系统或关键数据前暂停敏感操作。 |
| 集成 | Webhook、OAuth/Nango 连接器、API 密钥与外部回调,把 Manor AI 接入你的技术栈。 |

## 核心能力

| 能力 | 你将获得 |
| --- | --- |
| AI 工作区 | 聊天、目标、任务、文档、知识、报表、Agent 与设置,集中在一个自托管界面。 |
| Agent 运行时 | 工具调用循环、模型路由、技能、工作区上下文、任务执行与证据日志。 |
| BYOK 模型接入 | 提供商密钥配置在你的部署中;Manor AI 不要求托管模型代理。 |
| 治理 | 人工审批闸口、受限工具、工作区权限、运行时信号与便于审计的任务历史。 |
| 知识与文件 | 文档上传、生成产物、pgvector 检索、MinIO 对象存储与实体文件系统。 |
| 集成 | Webhook、OAuth 提供商配置、可选 Nango、API 密钥、MCP 服务目录与连接器界面。 |
| 运维 | Docker Compose 服务栈、健康检查、备份指南、沙箱隔离、配置文档与升级说明。 |
| 可扩展性 | 添加技能、工具、集成、worker、模型提供商与 API 客户端,无需改动核心工作区模型。 |

## 5 分钟快速开始

```bash
git clone https://github.com/manor-os/manor-ai.git && cd manor-ai
cp .env.example .env
docker compose up --build -d
```

打开 **http://localhost:18080**。

首次打开时，选择创建账号，用自己的邮箱和至少 12 个字符的独立密码注册。

登录后在设置中添加你的模型提供商密钥。自托管部署下 Manor AI 采用 BYOK
(自带密钥),模型凭据只保存在你自己的部署中。

## 第一个值得尝试的流程

用第一次运行验证整个系统,而不只是登录页:

1. 启动 Docker Compose 服务栈，用自己的账号登录。
2. 在设置中添加模型提供商密钥。
3. 创建你的第一个工作区，然后打开它，查看目标、任务、文档与规则。
4. 创建或运行一个任务,让 Agent 使用工作区上下文与工具。
5. 触发一个受治理的操作,确认它会暂停等待人工审批。
6. 查看任务的状态、证据、评论与审计记录。

<details>
<summary><strong>可选云端示例：建议暂缓推广的决策汇报（虚构数据）</strong></summary>

这是在 Manor 云端试用 Presentation Production Studio 模板的可选示例，与上面六步自托管验证相互独立。

1. 在 [Manor 模板市场](https://manorai.xyz/marketplace)选择 **Presentation Production Studio**，点击 **Open in Manor**，按提示登录并设置工作区。
2. 在工作区聊天中启动流程，粘贴下面的简报。

实际生成需 Office 渲染支持、自备插图或已配置图片生成，以及可用模型额度或自备密钥。模拟仅演示流程。

```text
请为虚构零售商「松桥」的运营委员会制作四页简体中文决策汇报，附逐页讲稿、可编辑演示文稿和对应 PDF，仅供审核。问题：下月是否把 A 仓的二次扫码推广到全部六个仓？

唯一资料是以下虚构周报。A 仓试点前四周共发货 1,000 单，错发 20 单，准时发货 980 单；试点四周共发货 1,000 单，错发 8 单，准时发货 940 单。两项指标都以当期发货总单数为分母。只有错发率≤1% 且准时发货率≥97% 才可推广。没有同期对照仓或延误原因记录。

先列大纲，再按以下顺序起草：①首页回答是否推广，写明请委员会批准什么；②用表格对比两期数量、比率、百分点变化和门槛；③比较立即推广与仅在 A 仓复测，区分观察与推测；④若暂缓，由仓储主管记录延误原因，四周后按同一口径复核，两项都达标再提请推广，否则继续暂缓。每页用一句结论作标题，不补造数据。
```

**预期检查（并非实际运行结果）**

- 暂缓六仓推广，仅批准 A 仓复测。
- 错发率从 2% 降到 0.8%，下降 1.2 个百分点，达标（门槛 ≤1%）；准时发货率从 98% 降到 94%，下降 4 个百分点，距 97% 门槛差 3 个百分点，未达标。两项须同时达标，因此暂缓推广。
- 不把延误归因于扫码：没有同期对照仓，也没有延误原因记录。由仓储主管记录延误原因，四周后复核两项门槛。
- 对照预览和两版文件的页序与数字，试改一个标题，并逐页核对讲稿。

**这个示例是什么、不是什么**

- 「松桥」及全部数字均为虚构。
- 上面的预期检查尚未经实际运行生成。
- [官网幻灯片生成页](https://manorai.xyz/features/slides-generation)上的四页样张是另一主题，不是本简报的输出。
- 未登录能否使用该模板尚未验证。
- 本仓库有[同名模板配置](https://github.com/manor-os/manor-ai/blob/27c2cd26b8a4aa6c1734789657a63f1bdaed3e2e/packages/core/blueprints/configs/creative/creative-presentation-v1.json)，但尚未验证能在本地直接复现本示例。[本地快速开始](https://manor-os.github.io/docs/manor-ai/zh-Hans/quickstart)说明如何启动、注册和配置模型。

</details>

## OSS 自托管栈包含什么

| 领域 | 包含内容 |
| --- | --- |
| 工作区应用 | React + Vite Web 界面:聊天、任务、Agent、知识、文档、工作流、报表与设置。 |
| API 运行时 | FastAPI 服务:认证、RBAC、审计日志、OpenAPI 文档与工作区 API。 |
| Worker 运行时 | 基于 Celery 的 worker:后台任务、Agent 执行、任务运行与集成回调。 |
| 数据服务 | PostgreSQL 16 + pgvector、Redis、MinIO,以及可选的 JuiceFS 实体存储。 |
| Agent 运行时 | 工具调用循环、技能、受限工具、人工审批、任务执行器与目标工作流。 |
| 沙箱 | 面向产码工具与产文件流程的隔离执行服务。 |
| 集成 | Webhook、OAuth 提供商配置、可选 Nango、API 密钥、MCP 目录与连接器界面。 |
| 协作 | CRM、Team & Clients、资源权限与经授权的同实例客户交付。 |
| 蓝图 | 可移植 JSON 导出/安装、模拟与来自已注册已发布来源的升级。 |
| 文档与运维 | Docusaurus 文档、Docker Compose 指南、配置指南、安全说明、备份/恢复与升级文档。 |

公开的 OSS 代码树面向自托管部署与本地评估。托管服务、私有部署自动化与
商业云运营不在本仓库范围内。若要扩展 Manor AI,请从上述 OSS 界面入手:
工具、技能、worker、webhook、OpenAPI 客户端与部署配置。

自托管由一个部署运营主体管理，可保留多个用户和 Entity 的现有隔离。所有 AI
入口均使用当前 Entity 的 BYOK 配置，不使用平台密钥。Chrome/CLI/Remote Coding/
原生移动客户端、托管市场和精选商业产品包不在公开分发范围；许可证对第三方
托管服务的现有限制不变。

## 扩展 Manor AI

- **添加技能**,教会 Agent 领域工作流与工具使用边界。
- **绑定工具**,让每个 Agent 只拥有它需要的能力。
- **连接系统**:webhook、OAuth 提供商配置、Nango、API 密钥与 MCP 服务。
- **使用 API**:与 Web 应用同一套 FastAPI 接口;参见
  [API 参考](https://manor-os.github.io/docs/manor-ai/zh-Hans/api-reference)。
- **定制部署**:`.env`、Docker Compose profile、存储、沙箱设置与提供商凭据。

## 部署与运维

向真实用户开放部署前:

- 替换 `.env` 中的默认密钥。
- `APP_URL` 与 `PUBLIC_BASE_URL` 使用 HTTPS。
- PostgreSQL、Redis、MinIO 与沙箱服务保持在私有网络。
- PostgreSQL 与对象存储一起备份。
- 把 shell/代码执行视为敏感能力,配合人工审批治理。
- 从最小的 Agent 工具范围开始,流程可信后再逐步放宽。

常用文档:

- [快速开始](https://manor-os.github.io/docs/manor-ai/zh-Hans/quickstart)
- [配置指南](https://manor-os.github.io/docs/manor-ai/zh-Hans/configuration)
- [Docker Compose](https://manor-os.github.io/docs/manor-ai/zh-Hans/docker-compose)
- [架构概览](https://manor-os.github.io/docs/manor-ai/zh-Hans/architecture)
- [安全](https://manor-os.github.io/docs/manor-ai/zh-Hans/security)
- [备份与恢复](https://manor-os.github.io/docs/manor-ai/zh-Hans/operations/backup-restore)
- [升级与发布](https://manor-os.github.io/docs/manor-ai/zh-Hans/operations/upgrade-release)

## 参与贡献

代码改动、本地开发环境、测试与风格规范,请从
[CONTRIBUTING.md](CONTRIBUTING.md) 和
[开发文档](https://manor-os.github.io/docs/manor-ai/zh-Hans/development)开始。
保持改动聚焦,为行为变化添加测试,并在安装方式或用户可见行为变化时同步
更新文档。

欢迎你自己提一个 Issue 来反馈 Bug、想法或改进 —— 不必只从现有的
[适合新人的 Issue](https://github.com/manor-os/manor-ai/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
里挑。

## 社区

- 加入 [Discord](https://discord.gg/De6fg5Swnw)。
- 在 [Twitter / X](https://x.com/CalvinLin173676) 关注动态。
- 访问 [Manor AI 官网](https://manorai.xyz/)。
- 通过 GitHub Issue 反馈 Bug 与功能请求。
- 疑似安全漏洞请按 [SECURITY.md](SECURITY.md) 私下报告。

## 许可证

[Sustainable Use License 1.0](LICENSE) —— Copyright (c) 2026 Manor AI。

Manor AI 是 fair-code:源码可见、可自托管、可扩展,遵循 Sustainable Use
License 1.0。允许内部业务、个人与非商业使用。按本许可证向他人分发或提供
软件,仅限免费且用于非商业目的。收费提供托管访问或以其他方式商业化提供
本软件,需与 Manor AI 另行签署书面协议。必须保留许可与版权声明,并标明
修改。围绕客户内部部署的商业咨询与支持是允许的。
Manor AI 名称与商标由 [TRADEMARKS.md](TRADEMARKS.md) 单独约束。

许可证文本沿用
[n8n 发布的 Sustainable Use License 1.0](https://github.com/n8n-io/n8n/blob/master/LICENSE.md)。
