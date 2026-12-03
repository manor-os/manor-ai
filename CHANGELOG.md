# Changelog

Notable public release changes will be recorded here.

This project follows human-readable release notes for now. Versioned releases
are published from GitHub tags after the OSS export and docs checks pass.

## Unreleased

## [0.3.0]

- Workspace sites can require members to sign in. The self-hosted sign-in
  page requests a single-use pass for the site's own host.
- Chat room messages require explicit sharing before they can be used as AI
  context. Existing messages are not opted in during upgrade.
- **Upgrading from 0.2.1:** back up the database and finish active room agent
  runs before upgrading. The migration interrupts unfinished runs and
  invalidates their pending or approved tool requests; restart those runs
  under the new sharing policy. Linked OAuth accounts retain their data;
  existing links do not gain second-factor confirmation during migration.
- Paused scheduled jobs stay paused on upgrade, even if repeated platform
  failures caused the pause. Review their run history and manually enable
  only the jobs you want to run again.

## [0.2.1]

- The README and social card now describe Manor AI as a self-hosted AI
  workspace for governed agents. The screenshots show the Tasks board and the
  approval rules page, and the Simplified Chinese home page is in sync.
- Release fixes: the public web build, version checks and the public export
  boundary pass together. Cloud-only Stripe, Stickman and product-package code
  stays out of the public tree.

## [0.2.0]

- Workspaces are the main building surface: Blueprint export, install,
  upgrade and promotion, Workflows, Skills, Knowledge, and the Workspace app
  pages all go through the same REST routes.
- Workspace approval rules: a Workspace's "Needs approval" page sets the
  approval mode and rules that pause sensitive actions for a person.
- A hosted MCP endpoint and a Claude Code / Codex plugin let external coding
  agents build Workspaces through the same routes.
- Blueprint update notices and upgrades check reviewed configuration before the
  first write.
- Chat rooms, workspace memory layers, calendar publishing, and app field
  formats for percent, duration, date range, people, tags, and media.
- The public edition excludes Cloud-only product packages and their assets,
  the Stripe connector, and the platform admin routes. The build and export
  checks fail if they reappear.

## [0.1.1]

- Enforced Entity-owned BYOK for the OpenAI-compatible LLM gateway, voice,
  and media entry points. Self-hosted model calls do not use platform-managed
  provider keys or Cloud credit billing.
- Enabled stable Flows in OSS production while retaining explicit operator
  overrides. Experimental Task engines remain opt-in.
- Added portable Blueprint JSON preflight/import and simulation promotion;
  tightened upgrade provenance and starter Knowledge ownership checks.
- Preserved scoped permissions, execution budgets, approvals, and Entity
  isolation while keeping hosted catalogs and commercial packages outside
  the public distribution.
- Strengthened public release checks for clean installation, production
  builds, version metadata, and upgrades from published public migrations.
- Updated self-hosted model-key, governance, storage, backup, and upgrade
  documentation in English and Chinese.
- Updated the Compose MinIO image and health check. Back up existing data and
  review storage permissions and volume compatibility before upgrading;
  see the [upgrade guide](docs-site/docs/operations/upgrade-release.md) and
  [backup guide](docs-site/docs/operations/backup-restore.md).
- Added an OpenAI-compatible LLM gateway (`POST /api/v1/llm/chat/completions`,
  `GET /api/v1/llm/credit`) for downstream applications. Callers authenticate
  with a Manor access token or registered OAuth client credentials and an
  authorized Entity; OSS uses that Entity's configured model credentials.
- Adopted the complete Sustainable Use License 1.0 text used by n8n's
  fair-code model, replacing Manor AI's earlier abbreviated custom wording.
- Added a contributor license agreement so future contributions can be
  distributed under both fair-code and commercial licensing arrangements.
- Prepared the public Manor AI repository for source-available distribution.
- Added public docs site publishing support.
- Added release-ready README, roadmap, security, contribution, and community
  guidance.
- Kept the self-hosted Docker Compose path as the primary evaluation flow.
