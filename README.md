<p align="center">
  <img src="./docs-site/static/img/content.png" width="750" alt="Manor AI logo" style="max-width: 100%" />
</p>

<h1 align="center">Manor AI</h1>

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  A workspace platform for agents, tasks, tools, and knowledge.
</p>

<p align="center">
  The public repository contains the self-hosted application and its supporting services. Choose the hosted Manor Cloud path, or run the repository locally with Docker Compose.
</p>

<p align="center">
  <a href="https://app.manorai.xyz/workspaces/new"><strong>Try Manor Cloud</strong></a>
  ·
  <a href="#5-minute-quickstart"><strong>Run locally with Docker Compose</strong></a>
  ·
  <a href="https://manor-os.github.io/docs/manor-ai/quickstart"><strong>Local quickstart</strong></a>
</p>

<p align="center">
  Explore the code, browse <a href="https://github.com/manor-os/manor-ai/issues">open issues</a>, or suggest your own improvement.
  See <a href="CONTRIBUTING.md">Contributing</a> for development setup and contribution guidance.
</p>

<p align="center">
  <a href="https://manor-os.github.io/docs/manor-ai/quickstart"><strong>5-minute Quickstart</strong></a>
  ·
  <a href="https://github.com/manor-os/manor-ai/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22"><strong>Good first issues</strong></a>
  ·
  <a href="https://manor-os.github.io/docs/manor-ai/"><strong>Docs</strong></a>
  ·
  <a href="https://github.com/manor-os/manor-ai"><strong>GitHub</strong></a>
  ·
  <a href="https://x.com/CalvinLin173676"><strong>Twitter</strong></a>
  ·
  <a href="https://manorai.xyz/"><strong>Website</strong></a>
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

## Why Manor AI

Most AI products stop at chat. Real teams need an operating layer around AI:
shared context, durable tasks, scoped tools, approvals, audit trails, and a way
to keep sensitive data inside infrastructure they control.

Manor AI is built for that layer: the product surface where model choice,
workspace memory, tasks, permissions, and human review all meet.

### Own the runtime, not just the chat box

Manor AI brings the core surfaces of an AI workspace into one runtime: chat,
documents, agents, goals, workflows, reports, integrations, settings, and the
infrastructure around them. Self-host the app, database, files, agent runtime,
and integration surfaces; bring your own model keys instead of handing your
workspace to a hosted black box. Model provider keys are configured in your
deployment, and operational data stays inside your infrastructure.

### Turn prompts into accountable work

Agents operate through goals, tasks, workspace context, tool permissions, and
human approval gates. Important automation leaves durable status, evidence, and
review points instead of disappearing into a one-off chat transcript. Goals
break work into linked execution steps that teams can inspect and improve.

### Make governance part of the product

Approval gates, scoped tools, audit logs, workspace permissions, and runtime
signals make automation inspectable before it touches critical workflows. Rules
are visible to operators and mapped to enforcement patterns in the runtime.

## How Manor AI works

Manor AI is organized around a workspace. A workspace is the boundary where
people, agents, documents, tasks, goals, tools, credentials, and governance
rules come together.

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

| Concept | What it means in Manor AI |
| --- | --- |
| Workspace | The operating boundary for people, agents, documents, tasks, knowledge, credentials, and audit history. |
| Agent | A reusable AI worker with instructions, model preferences, tool bindings, skills, and governance rules. |
| Goal / task | Durable work objects that turn prompts into trackable execution, evidence, comments, approvals, and status. |
| Knowledge | Uploaded documents and extracted text indexed for workspace retrieval with PostgreSQL and pgvector. |
| Tools / skills | Bounded capabilities and instruction packages that define what an agent can do and how it should do it. |
| HITL governance | Approval and deny policies that pause sensitive actions before agents affect external systems or critical data. |
| Integrations | Webhooks, OAuth/Nango connectors, API keys, and external callbacks for connecting Manor AI to your stack. |

## Core capabilities

| Capability | What you get |
| --- | --- |
| AI workspace | Chat, goals, tasks, documents, knowledge, reports, agents, and settings in one self-hosted UI. |
| Agent runtime | Tool-calling loop, model routing, skills, workspace context, task execution, and evidence logs. |
| BYOK model access | Provider keys are configured in your deployment; Manor AI does not require a hosted model proxy. |
| Governance | Human approval gates, scoped tools, workspace permissions, runtime signals, and audit-friendly task history. |
| Knowledge and files | Document uploads, generated artifacts, pgvector-backed retrieval, MinIO object storage, and entity filesystem support. |
| Integrations | Webhooks, OAuth provider configuration, optional Nango, API keys, MCP server catalog, and connector surfaces. |
| Operations | Docker Compose stack, health checks, backup guidance, sandbox isolation, configuration docs, and upgrade notes. |
| Extensibility | Add skills, tools, integrations, workers, model providers, and API clients without changing the core workspace model. |

## 5-minute Quickstart

```bash
git clone https://github.com/manor-os/manor-ai.git && cd manor-ai
cp .env.example .env
docker compose up --build -d
```

Open **http://localhost:18080**.

On first launch, choose **Create account** and register with your email and a
unique password of at least 12 characters.

After signing in, add your model provider keys in Settings. Manor AI is BYOK in
self-hosted deployments; provider credentials stay in your deployment.

## First workflow to try

Use the first run to verify the whole system, not just the login page:

1. Start the Docker Compose stack and sign in with your account.
2. Add a model provider key in Settings.
3. Create your first workspace, then open it to inspect its goals, tasks, documents, and rules.
4. Create or run a task so an agent uses workspace context and tools.
5. Trigger a governed action and confirm it pauses for human approval.
6. Review the resulting task status, evidence, comments, and audit trail.

<details>
<summary><strong>Optional cloud example: a decision deck that defers a rollout (fictional data)</strong></summary>

This optional example tries the Presentation Production Studio template in Manor Cloud. It is separate from the six self-hosted steps above.

1. In the [Manor marketplace](https://manorai.xyz/marketplace), choose **Presentation Production Studio**, then click **Open in Manor**. Sign in and set up a workspace when prompted.
2. Start the workflow from the workspace chat and paste the brief below.

A real run needs Office rendering support, your own illustrations or configured image generation, and available model credit or your own key. A simulation only demonstrates the flow.

```text
Create a four-slide English decision deck for the operations committee of Pinebridge, a fictional retailer. Include speaker notes for each slide, an editable deck and a matching PDF for review only. Should we roll out Warehouse A’s second barcode scan to all six warehouses next month?

Use only this fictional weekly report summary. In the four weeks before the pilot, A shipped 1,000 orders, 20 with errors and 980 on time. During the four-week pilot, A shipped 1,000 orders, 8 with errors and 940 on time. Divide both counts by all orders shipped in the respective period. Rollout requires both a shipping error rate ≤1% and an on-time shipping rate ≥97%. There is no concurrent control warehouse or record of delay causes.

Outline first, then draft: 1) Answer the rollout question and state what the committee should approve. 2) Tabulate counts, rates, percentage-point changes and thresholds for both periods. 3) Compare immediate rollout with retesting at A only. Separate observations from hypotheses. 4) If deferring, have the warehouse manager log delay causes and review the same metrics after four weeks. Resubmit for rollout only if both pass; otherwise keep the rollout on hold. Use one takeaway sentence as each slide title. Do not invent data.
```

**Expected checks (not from a live run)**

- Defer the six-warehouse rollout; approve a retest at Warehouse A only.
- Shipping errors fell 1.2 percentage points, from 2% to 0.8% (pass, threshold ≤1%). On-time shipping fell 4 points, from 98% to 94%, 3 points short of the 97% threshold (fail). Both must pass, so the rollout is deferred.
- Do not claim the scan caused the delays: there is no control warehouse and no record of delay causes. The warehouse manager logs delay causes and rechecks both thresholds after four weeks.
- Compare page order and figures across the preview and both files. Edit a title and check the notes for every slide.

**What this example is and is not**

- Pinebridge and all figures are fictional.
- The expected checks above have not been produced by an actual run.
- The four-slide sample on the [slides generation page](https://manorai.xyz/features/slides-generation) covers a different topic. It is not the output of this brief.
- Using the template without signing in has not been verified.
- A [template config with the same name](https://github.com/manor-os/manor-ai/blob/27c2cd26b8a4aa6c1734789657a63f1bdaed3e2e/packages/core/blueprints/configs/creative/creative-presentation-v1.json) exists in this repository, but running this example locally has not been verified. The [local quickstart](https://manor-os.github.io/docs/manor-ai/quickstart) covers starting, signing up and configuring models.

</details>

## What ships in the OSS self-hosted stack

| Area | Included |
| --- | --- |
| Workspace app | React + Vite web UI for chat, tasks, agents, knowledge, documents, workflows, reports, and settings. |
| API runtime | FastAPI service with auth, RBAC, audit logging, OpenAPI docs, and workspace APIs. |
| Worker runtime | Celery-backed worker for background jobs, agent execution, task runs, and integration callbacks. |
| Data services | PostgreSQL 16 with pgvector, Redis, MinIO, and optional JuiceFS-backed entity storage. |
| Agent runtime | Tool-calling loop, skills, scoped tools, HITL approvals, task runners, and goal workflows. |
| Sandbox | Isolated execution service for code-producing tools and file-generating workflows. |
| Integrations | Webhooks, OAuth provider configuration, optional Nango, API keys, MCP catalog, and connector surfaces. |
| Collaboration | CRM, Team & Clients, resource permissions and authorized same-instance customer delivery. |
| Blueprints | Portable JSON export/install, simulation and upgrades from a registered published source. |
| Docs and operations | Docusaurus docs, Docker Compose guide, configuration guide, security notes, backup/restore, and upgrade docs. |

The public OSS tree is designed for self-hosted deployments and local
evaluation. Managed hosting, private deployment automation, and commercial
cloud operations are separate from this repository. If you are extending Manor
AI, start from the OSS surfaces above: tools, skills, workers, webhooks,
OpenAPI clients, and deployment configuration.

One operator manages the self-hosted deployment; multiple users and Entities
retain their existing isolation. All AI entry points use your Entity's BYOK
configuration, not platform keys. Chrome/CLI/Remote Coding/mobile clients,
hosted marketplaces and curated commercial product packages are not included.
The existing license restrictions on third-party hosted services still apply.

## Extend Manor AI

- **Add skills** to teach agents domain-specific workflows and tool usage
  boundaries.
- **Bind tools** to agents so each worker has only the capabilities it needs.
- **Connect systems** through webhooks, OAuth provider configuration, Nango, API
  keys, and MCP servers.
- **Use the API** through the same FastAPI surface that powers the web app; see
  the [API reference](https://manor-os.github.io/docs/manor-ai/api-reference).
- **Customize deployment** with `.env`, Docker Compose profiles, storage,
  sandbox settings, and provider credentials.

## Deploy and operate

Before sharing a deployment with real users:

- Replace default secrets in `.env`.
- Use HTTPS for `APP_URL` and `PUBLIC_BASE_URL`.
- Keep PostgreSQL, Redis, MinIO, and sandbox services on private networks.
- Back up PostgreSQL and object storage together.
- Treat shell/code execution as sensitive and pair it with HITL governance.
- Start with narrow agent tool scopes, then loosen only after workflows are
  trusted.

Useful docs:

- [Quickstart](https://manor-os.github.io/docs/manor-ai/quickstart)
- [Configuration guide](https://manor-os.github.io/docs/manor-ai/configuration)
- [Docker Compose](https://manor-os.github.io/docs/manor-ai/docker-compose)
- [Architecture overview](https://manor-os.github.io/docs/manor-ai/architecture)
- [Security](https://manor-os.github.io/docs/manor-ai/security)
- [Backup and restore](https://manor-os.github.io/docs/manor-ai/operations/backup-restore)
- [Upgrades and releases](https://manor-os.github.io/docs/manor-ai/operations/upgrade-release)

## Contributing

For code changes, local development setup, tests, and style guidance, start
with [CONTRIBUTING.md](CONTRIBUTING.md) and the
[development docs](https://manor-os.github.io/docs/manor-ai/development). Keep
changes focused, add tests for behavior changes, and update documentation when
setup or user-facing behavior changes.

You are welcome to open your own issue for a bug, idea, or improvement -- not
only to pick one from the existing
[good first issues](https://github.com/manor-os/manor-ai/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22).

## Community

- Join the [Discord](https://discord.gg/De6fg5Swnw).
- Follow updates on [Twitter / X](https://x.com/CalvinLin173676).
- Visit the [Manor AI website](https://manorai.xyz/).
- Use GitHub issues for bugs and feature requests.
- Report suspected vulnerabilities privately through [SECURITY.md](SECURITY.md).

## License

[Sustainable Use License 1.0](LICENSE) -- Copyright (c) 2026 Manor AI.

Manor AI is fair-code: source-available, self-hostable, and extensible under the
Sustainable Use License 1.0. Internal business, personal, and non-commercial use
are permitted. Distribution or provision to others is permitted only free of
charge for non-commercial purposes under this license. Charging for hosted
access or otherwise providing the software commercially requires a separate
written agreement with Manor AI. Keep license and copyright notices intact and
identify modifications. Commercial consulting and support
around a customer's internal deployment are permitted. The Manor AI name and
marks are governed separately by [TRADEMARKS.md](TRADEMARKS.md).

The license text follows
[n8n's published Sustainable Use License 1.0](https://github.com/n8n-io/n8n/blob/master/LICENSE.md).
