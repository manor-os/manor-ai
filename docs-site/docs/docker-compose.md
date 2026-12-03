---
sidebar_position: 5
title: Docker Compose
---

# Docker Compose

The Compose stack is the fastest way to run a production-like Manor AI instance
on one host.

## Core Services

These start on a plain `docker compose up`:

| Service | Role |
| --- | --- |
| `manor-web` | React frontend served by Nginx on port `18080`; proxies API requests. |
| `manor-api`, `manor-chat` | Application API and chat API. |
| `manor-migration` | One-shot database bootstrap and migrations; exits with code 0 on success. |
| `manor-beat` | Enqueues periodic jobs. |
| `manor-worker`, `manor-worker-room` | Consume interactive and recovery work, and room agent runs, respectively. |
| `manor-worker-control`, `manor-worker-heavy` | Consume control-plane tasks and long-running work, respectively. |
| `postgres` | PostgreSQL 16 with pgvector (`pgvector/pgvector:pg16`). |
| `redis` | Cache, Celery broker, rate-limit backend, and JuiceFS metadata. |
| `minio` | S3-compatible object storage. |
| `juicefs-init` | Initializes entity filesystem storage on first boot; runtime services mount it. |
| `ollama` + `ollama-init` | Local embedding runtime. `ollama-init` preloads `mxbai-embed-large` on first boot so document RAG works out of the box; without the model, embedding calls fail and search degrades to text-only. |
| `manor-sandbox` | Isolated code-execution service managing per-run Docker containers. |
| `sandbox-skill-image` | Builds the base image used by sandbox child containers, so `docker compose up --build -d` needs no separate prebuild step. |
| `vault` | Local secret-encryption helper (Vault transit) for development-style deployments. |

### Worker roles {#the-two-worker-split}

The workers share the API image, but each listens to different queues.
If jobs fire but never start, use `docker compose ps --all` to check the
consumer: `manor-worker-control` for `celery`, `manor-worker-heavy` for
`heavy` and `work`, `manor-worker-room` for `room-agents`, and `manor-worker`
for `interactive` and `recovery-v2`. `manor-beat` schedules work; it does not execute it.

### Redis database allocation

One Redis instance serves four roles on separate logical databases:

| DB | Used for |
| --- | --- |
| `/0` | Application cache, rate limits, presence (`REDIS_URL`) |
| `/1` | JuiceFS metadata (`JUICEFS_META_URL`) |
| `/2` | Celery broker |
| `/3` | Celery result backend |

If you point Manor at an external Redis, keep these separated.

## Optional Profiles

Enable extra services with `--profile <name>`:

| Profile | Services | What it adds |
| --- | --- | --- |
| `nango` | `nango-server`, `nango-postgres` | Self-hosted [Nango](integrations/nango) for 200+ SaaS OAuth integrations. |
| `wechat` | `wechat-runner` | WeChat channel bridge. After start, open `http://localhost:8801/qr.png` and scan with WeChat to pair. |
| `observability` | `jaeger` | Jaeger all-in-one for OpenTelemetry traces (enable with `OTEL_ENABLED=true`). |
| `jimeng` | `jimeng-api` | Optional Jimeng image-generation gateway. |

```bash
docker compose --profile nango up -d
```

## Common Commands

```bash
docker compose up --build -d
docker compose ps
docker compose logs --tail=100 manor-api
docker compose logs --tail=100 manor-worker
docker compose down
```

## Compose Network Conflicts

Manor reserves two addresses near the end of a private `/24` for the Caddy and
web proxies, outside the dynamic container pool. If the default
`172.30.0.0/24` overlaps another local or VPN network, change the first three
octets once in `.env`:

```bash
MANOR_DOCKER_NETWORK_PREFIX=10.50.7
```

This derives `10.50.7.0/24`, the `10.50.7.0/25` dynamic pool, and proxy
addresses `10.50.7.250` and `10.50.7.251` together. Use three decimal octets;
do not include a CIDR suffix.

## Rebuilding One Service

```bash
docker compose build manor-api
docker compose up -d
```

The API, migration service, chat API, workers and scheduler share the
`manor-api` image. Apply the rebuilt image to the stack, not just the API.

## Health Checks

Use `docker compose ps --all` to see running and one-shot services. Not
every service defines a health check. Inspect logs when a service reports
unhealthy or an initialization job exits with a nonzero code:

```bash
docker compose logs postgres --tail=100
docker compose logs redis --tail=100
docker compose logs --tail=200 manor-migration manor-api
```

The API also exposes `GET /health`, `GET /health/ready`, and
`GET /health/deep` (checks database, Redis, and storage). The control-plane
worker probes `http://api:8000/health/deep` from inside the Compose network as
part of ops monitoring.

Startup order is enforced through dependencies: `juicefs-init` and
`ollama-init` must complete before the API and workers start, so a slow first
boot (image pulls, model download) is normal.

## Persistent Data

Named volumes hold all state:

| Volume | Contents |
| --- | --- |
| `pg_data` | PostgreSQL data directory |
| `redis_data` | Redis persistence |
| `minio_data` | Object storage (uploads, JuiceFS data blocks) |
| `ollama_data` | Downloaded embedding models |
| `wechat_runner_data` | WeChat session state (profile `wechat`) |
| `nango_pg_data` | Nango's own database (profile `nango`) |

Do not delete volumes unless you intend to reset the deployment. Create
backups before upgrades — see [Backup and Restore](operations/backup-restore.md).

## Stopping Cleanly

The workers mount JuiceFS over FUSE and get a 30-second grace period on stop
to drain in-flight tasks and flush cache to MinIO. Prefer
`docker compose stop` / `docker compose down` over killing containers; a
SIGKILL mid-flush can leave a wedged FUSE mount that requires manual cleanup.
