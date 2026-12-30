# Prebuilt container images

On every `v*` tag, the `Publish Images` workflow (`.github/workflows/publish-images.yml`)
builds the repository's own images from their existing Dockerfiles and pushes them to
GitHub Container Registry. Each image gets the version tag (for example `v0.4.0`) and,
for non-prerelease tags, `latest`.

| Image | Dockerfile | Compose service |
|---|---|---|
| `ghcr.io/manor-os/manor-api` | `docker/Dockerfile.api` | `manor-api` (and the workers that reuse it) |
| `ghcr.io/manor-os/manor-web` | `docker/Dockerfile.web` | `manor-web` |
| `ghcr.io/manor-os/manor-sandbox` | `docker/Dockerfile.sandbox-service` | `manor-sandbox` |
| `ghcr.io/manor-os/manor-sandbox-skill` | `docker/Dockerfile.sandbox` | runtime image the sandbox starts (`SANDBOX_IMAGE`) |

Images are built for `linux/amd64`. The workflow uses only the built-in `GITHUB_TOKEN`
with `packages: write`; no extra secrets are needed. On pull requests that touch the
workflow or these Dockerfiles it builds the images without pushing them.

## Using the published images (optional)

Building from source with `docker compose up --build` keeps working. To use the published
images instead, add a `docker-compose.override.yml` next to `docker-compose.yml`:

```yaml
services:
  manor-api:
    image: ghcr.io/manor-os/manor-api:${MANOR_VERSION:-latest}
    pull_policy: always
  manor-web:
    image: ghcr.io/manor-os/manor-web:${MANOR_VERSION:-latest}
    pull_policy: always
  manor-sandbox:
    image: ghcr.io/manor-os/manor-sandbox:${MANOR_VERSION:-latest}
    pull_policy: always
```

Then run `docker compose pull && docker compose up -d` (without `--build`).

## First publish

New GHCR packages start as private. After the first tagged run, a `manor-os` org admin
should set each package's visibility to public under the org's Packages settings so
anyone can pull it without logging in.
