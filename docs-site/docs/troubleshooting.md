---
sidebar_position: 12
title: Troubleshooting
---

# Troubleshooting

Start with all services, including those that have exited. Some services have no health check.

```bash
docker compose ps --all
```

Expect `juicefs-init`, `ollama-init` and `manor-migration` to exit with code 0.
For any other exit code, check that service first with `docker compose logs <service>`.

## The Web App Does Not Load

```bash
docker compose ps
docker compose logs --tail=100 manor-web manor-api
```

Confirm the web app is available at `http://localhost:18080`. If `web` is up
but the page errors, check the browser console for failing `/api` calls — the
web container proxies `/api` to the API container.

## Login Fails

Check:

- API logs (`docker compose logs --tail=200 manor-api`).
- `JWT_SECRET_KEY` is set and unchanged since sessions were issued (rotating
  it invalidates all sessions).
- Database migrations completed (they run on API startup — look for Alembic
  lines in the API log).
- On a fresh installation, register your own account first. The example
  password policy rejects the legacy demo password.

## API Cannot Connect to Database

Check `DATABASE_URL`, `DATABASE_URL_SYNC`, and PostgreSQL health:

```bash
docker compose logs postgres --tail=100
docker compose exec postgres pg_isready -U manor
```

If the API log shows pool-timeout errors under load instead, revisit the
connection-sizing note in [Configuration](configuration#database).

## Worker Jobs / Scheduled Jobs Do Not Run

```bash
docker compose logs redis --tail=100
docker compose logs --tail=200 manor-beat manor-worker-control manor-worker-heavy manor-worker manor-worker-room
```

Check `manor-beat` if no periodic jobs fire and `manor-worker-control` if
they are not dispatched. Check `manor-worker-heavy` if long steps are queued
but do not start. If chat replies or interactive runs stall, check
`manor-worker`. For room agents, check `manor-worker-room`.
See [Worker roles](./docker-compose.md#the-two-worker-split) for the queue mapping.

## Agent Answers But Search Finds Nothing

Knowledge search depends on the embedding runtime:

```bash
docker compose logs ollama --tail=50
docker compose logs ollama-init --tail=50
```

`ollama-init` must have completed its one-time `mxbai-embed-large` download.
Until it does, RAG degrades to text-only matching. First boot on a slow
connection can take several minutes.

## File or Knowledge Uploads Fail

Check MinIO and JuiceFS:

```bash
docker compose logs minio --tail=100
docker compose logs juicefs-init --tail=100
docker compose logs --tail=200 manor-api
```

`juicefs-init` must have exited successfully; the API and workers mount the
filesystem at `/mnt/manor`. A wedged FUSE mount after an unclean stop shows
up as I/O errors in API/worker logs — restart the affected containers.

## Webhooks / Channel Messages Never Arrive

- `PUBLIC_BASE_URL` must be a URL the provider's servers can actually reach
  (HTTPS in production). For local testing use a tunnel and update it.
- Telegram: with a non-HTTPS `PUBLIC_BASE_URL`, `TELEGRAM_MODE=auto` falls
  back to polling — check API logs for the poller instead of a webhook.
- Meta/Discord/Twilio webhooks fail silently on signature mismatch — confirm
  the app secrets in `.env` match the provider console.

## Stale Frontend After an Upgrade

If the UI errors right after a deploy, the browser may hold a stale bundle.
Hard-refresh (`Cmd+Shift+R` / `Ctrl+Shift+R`). Self-hosted operators should
confirm the `web` image was actually rebuilt
(`docker compose up --build -d manor-web`).

## Emergency: Deployment Overloaded

Set `DEGRADED_MODE=true` and restart the API to shed expensive routes
(streaming chat, sandbox, media generation, large uploads) while keeping
login and reads alive — see
[Configuration](configuration#degraded-mode).

## Docusaurus Docs Build Fails

From the repository root:

```bash
cd docs-site
npm ci
npm run build
```

Broken links fail the build. Fix the link or update `sidebars.js`.
