---
sidebar_position: 11
title: Development
---

# Development

## Setup

```bash
cp .env.example .env
uv sync --locked --extra dev --python 3.12
cd apps/web
npm ci
cd ../..
./scripts/dev.sh infra
./scripts/dev.sh init
```

Run services:

```bash
./scripts/dev.sh api
./scripts/dev.sh web
./scripts/dev.sh worker
```

## Tests

```bash
make test
make test-smoke
make test-regression
make test-e2e
make test-all
```

- `make test` runs the default selection, `not e2e and not manual and not slow and not network and not docker and not cloud`.
- `make test-smoke` selects `oss_smoke`. This is the required `python-smoke` check in CI.
- `make test-regression` selects `oss_smoke or oss_regression` for broader coverage.

## Frontend

```bash
cd apps/web
npm ci
npm run dev
npm run build
```

## Style

Python is checked with Ruff. TypeScript uses strict mode.

```bash
make lint
make format
```

## Contributions

See `CONTRIBUTING.md` in the repository root. Keep changes focused, add tests
for behavior changes, and update docs when setup or user-facing behavior
changes.
