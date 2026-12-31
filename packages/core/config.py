"""Manor AI configuration — loaded from environment variables."""
from __future__ import annotations

import os
from functools import lru_cache

# The insecure built-in JWT signing key. Because it ships in the source, any
# deployment left on this value has forgeable auth tokens. App startup refuses
# to boot on it in cloud mode and warns loudly in OSS mode (see
# enforce_jwt_secret_policy, run by the API and the Celery worker).
INSECURE_DEFAULT_JWT_SECRET = "dev-secret-change-in-production-32-bytes"
_INSECURE_JWT_SECRET_PLACEHOLDERS = frozenset({
    INSECURE_DEFAULT_JWT_SECRET,
    "change-this-to-a-random-string",
    "replace-with-openssl-rand-hex-32",
    "replace-with-a-strong-random-secret",
    "replace-me",
    "dev-secret-change-in-production",
})


def is_insecure_jwt_secret(value: str) -> bool:
    """Return true for empty, short, or shipped JWT signing secrets."""
    return (
        not value
        or len(value.encode("utf-8")) < 32
        or value in _INSECURE_JWT_SECRET_PLACEHOLDERS
    )


INSECURE_JWT_SECRET_CLOUD_ERROR = (
    "JWT_SECRET_KEY is empty, too short, or a shipped placeholder; "
    "refusing to start in cloud mode. Set at least 32 random bytes."
)


def enforce_jwt_secret_policy(settings: "Settings", logger) -> None:
    """Refuse an insecure JWT_SECRET_KEY in cloud mode; warn in OSS mode.

    Every process that signs or verifies with JWT_SECRET_KEY (the API and the
    Celery worker) must run this at startup. A worker left on the placeholder
    while the API has a real secret signs Workflow approval continuations the
    API then rejects, stranding the run.
    """
    if not is_insecure_jwt_secret(settings.JWT_SECRET_KEY):
        return
    if settings.DEPLOYMENT_MODE.strip().lower() == "cloud":
        raise RuntimeError(INSECURE_JWT_SECRET_CLOUD_ERROR)
    logger.warning(
        "SECURITY: JWT_SECRET_KEY is empty, too short, or a shipped "
        "placeholder — tokens are forgeable. Set at least 32 random bytes before "
        "exposing this instance."
    )


def _env_bool(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).lower() in ("1", "true", "yes", "on")


class Settings:
    # API process/runtime controls. OSS keeps one API process by default; cloud
    # deployments can raise these through compose/env overlays.
    API_WORKERS: int
    API_LIMIT_CONCURRENCY: int
    API_BACKLOG: int
    API_TIMEOUT_KEEP_ALIVE: int

    # Database
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL", "postgresql+asyncpg://manor:manor_secret@localhost:5434/manor"
    )
    DATABASE_URL_SYNC: str = os.getenv(
        "DATABASE_URL_SYNC", "postgresql://manor:manor_secret@localhost:5434/manor"
    )
    DATABASE_DIRECT_URL: str
    DATABASE_DIRECT_URL_SYNC: str
    DATABASE_ECHO: bool = os.getenv("DATABASE_ECHO", "false").lower() == "true"
    DATABASE_POOL_MODE: str
    DATABASE_POOL_SIZE: int
    DATABASE_MAX_OVERFLOW: int
    DATABASE_POOL_TIMEOUT: int
    DATABASE_POOL_RECYCLE: int
    DATABASE_ADMISSION_ENABLED: bool
    DATABASE_ADMISSION_LIMIT: int
    DATABASE_MAX_WAITERS: int
    DATABASE_ADMISSION_TIMEOUT: float
    DATABASE_HOLD_WARN_SECONDS: float
    DATABASE_STATEMENT_TIMEOUT_MS: int
    DATABASE_LOCK_TIMEOUT_MS: int
    DATABASE_IDLE_TRANSACTION_TIMEOUT_MS: int

    # Redis
    REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6389/0")
    REDIS_RATE_LIMIT_ENABLED: bool

    # Emergency load shedding. Disabled by default so OSS behavior does not
    # change unless an operator deliberately flips the switch.
    DEGRADED_MODE: bool
    DEGRADED_DISABLE_CHAT_STREAM: bool
    DEGRADED_DISABLE_SANDBOX: bool
    DEGRADED_DISABLE_MEDIA_GENERATION: bool
    DEGRADED_DISABLE_LARGE_UPLOADS: bool

    # Auth
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", INSECURE_DEFAULT_JWT_SECRET)
    JWT_ALGORITHM: str = os.getenv("JWT_ALGORITHM", "HS256")
    JWT_EXPIRE_MINUTES: int = int(os.getenv("JWT_EXPIRE_MINUTES", "1440"))
    # Google sign-in redirect URIs accepted on /auth/oauth/google, in addition
    # to {APP_URL}/oauth/callback (comma-separated, exact match). For a web dev
    # server on another origin, e.g. http://localhost:5213/oauth/callback.
    GOOGLE_OAUTH_REDIRECT_URIS: str = os.getenv("GOOGLE_OAUTH_REDIRECT_URIS", "")

    # LLM
    LLM_MODEL: str = os.getenv("LLM_MODEL", "anthropic/claude-sonnet-4")

    # Embedding
    EMBEDDING_API_KEY: str = os.getenv("EMBEDDING_API_KEY", "")
    EMBEDDING_BASE_URL: str = os.getenv("EMBEDDING_BASE_URL", "http://localhost:11434/v1")
    EMBEDDING_MODEL: str = os.getenv("EMBEDDING_MODEL", "mxbai-embed-large")
    EMBEDDING_DIMENSIONS: int = int(os.getenv("EMBEDDING_DIMENSIONS", "1024"))

    # Live dashboard market data
    FINNHUB_API_KEY: str = os.getenv("FINNHUB_API_KEY", "")

    # Storage
    MANOR_FS_ENABLED: bool = os.getenv("MANOR_FS_ENABLED", "false").lower() in ("true", "1")
    MANOR_FS_ROOT: str = os.getenv("MANOR_FS_ROOT", "/mnt/manor")
    MANOR_MAX_UPLOAD_MB: int = int(os.getenv("MANOR_MAX_UPLOAD_MB", "500"))
    # Total size of the files attached to one chat message. They travel inside
    # the chat request and are read into memory, so this must stay below the
    # configured proxy body limit of the chat routes,
    # with room for the rest of the form. Larger files belong in Knowledge,
    # which has its own upload route.
    MANOR_CHAT_MAX_ATTACHMENT_MB: int = int(os.getenv("MANOR_CHAT_MAX_ATTACHMENT_MB", "30"))
    MANOR_CHAT_UPLOAD_CLEANUP_ENABLED: bool = os.getenv("MANOR_CHAT_UPLOAD_CLEANUP_ENABLED", "true").lower() in ("true", "1")
    MANOR_CHAT_UPLOAD_RETENTION_DAYS: int = int(os.getenv("MANOR_CHAT_UPLOAD_RETENTION_DAYS", "30"))
    # Files in Knowledge scratch directories (tmp/, temp/, sandbox output) are
    # deleted once they have not been modified for this many days.
    MANOR_KNOWLEDGE_TEMP_CLEANUP_ENABLED: bool = os.getenv("MANOR_KNOWLEDGE_TEMP_CLEANUP_ENABLED", "true").lower() in ("true", "1")
    MANOR_KNOWLEDGE_TEMP_RETENTION_DAYS: int = int(os.getenv("MANOR_KNOWLEDGE_TEMP_RETENTION_DAYS", "7"))
    # Work files that media tools register in Knowledge (loudness passes,
    # narration timelines, QA frames) are permanently deleted once they are
    # this old and nothing refers to them. At most LIMIT per team per run.
    MANOR_WORK_ARTIFACT_CLEANUP_ENABLED: bool = os.getenv("MANOR_WORK_ARTIFACT_CLEANUP_ENABLED", "true").lower() in ("true", "1")
    MANOR_WORK_ARTIFACT_RETENTION_DAYS: int = int(os.getenv("MANOR_WORK_ARTIFACT_RETENTION_DAYS", "14"))
    # Set to count and log what would be deleted without deleting anything.
    MANOR_WORK_ARTIFACT_CLEANUP_DRY_RUN: bool = os.getenv("MANOR_WORK_ARTIFACT_CLEANUP_DRY_RUN", "false").lower() in ("true", "1")
    MANOR_WORK_ARTIFACT_CLEANUP_LIMIT: int = int(os.getenv("MANOR_WORK_ARTIFACT_CLEANUP_LIMIT", "500"))
    # A Knowledge file larger than this travels as parts of this size, one
    # request each. Keep it below the smallest request body a proxy in front
    # of the API accepts (the default ingress allows 32 MiB, Cloudflare 100).
    MANOR_UPLOAD_PART_MB: int = int(os.getenv("MANOR_UPLOAD_PART_MB", "16"))
    # Temporary product switch: disable AI file-operation HITL approval cards.
    # Set MANOR_AI_FILE_HITL_ENABLED=true to restore per-file approval prompts.
    MANOR_AI_FILE_HITL_ENABLED: bool = os.getenv("MANOR_AI_FILE_HITL_ENABLED", "false").lower() in ("true", "1")
    # Recall's per-turn prefetch; the recall action works either way.
    RECALL_PREFETCH_ENABLED: bool = os.getenv("RECALL_PREFETCH_ENABLED", "true").lower() in ("true", "1")

    # MinIO (object storage for skill files and other workspace assets)
    MINIO_ENDPOINT: str = os.getenv("MINIO_ENDPOINT", "")
    MINIO_ACCESS_KEY: str = os.getenv("MINIO_ACCESS_KEY", "")
    MINIO_SECRET_KEY: str = os.getenv("MINIO_SECRET_KEY", "")
    MINIO_BUCKET: str = os.getenv("MINIO_BUCKET", "manor")
    MINIO_SKILL_PREFIX: str = os.getenv("MINIO_SKILL_PREFIX", "skills")

    # Sandbox Service — external Docker-based skill execution sandbox.
    # The fallback is where docker-compose.yml publishes manor-sandbox on the
    # host (127.0.0.1:8110). Port 8000 is the local API itself
    # (./scripts/dev.sh api), so defaulting there sent sandbox calls back to
    # the API: /health answered 200 and every sandbox request got a 404.
    SANDBOX_SERVICE_URL: str = os.getenv("SANDBOX_SERVICE_URL", "http://localhost:8110")
    SANDBOX_API_TOKEN: str = os.getenv("SANDBOX_API_TOKEN", "")
    SANDBOX_COORDINATION_MODE: str = os.getenv("SANDBOX_COORDINATION_MODE", "local").lower()
    SANDBOX_RUNNERS_JSON: str = os.getenv("SANDBOX_RUNNERS_JSON", "")
    # Runners added to SANDBOX_RUNNERS_JSON (or the SANDBOX_SERVICE_URL runner),
    # e.g. hosts on another cloud reached at https://<ip>/<service> over mTLS
    # (SANDBOX_RUNNER_TLS_CA / _CLIENT_CERT / _CLIENT_KEY, see sandbox_sdk/tls.py).
    SANDBOX_EXTRA_RUNNERS_JSON: str = os.getenv("SANDBOX_EXTRA_RUNNERS_JSON", "")
    # Positive values cap observed runner capacity; zero leaves it uncapped.
    SANDBOX_RUNNER_ACTIVE_LIMIT: int = int(
        os.getenv("SANDBOX_RUNNER_ACTIVE_LIMIT", "5")
    )
    SANDBOX_RUNNER_EXECUTING_LIMIT: int = int(
        os.getenv("SANDBOX_RUNNER_EXECUTING_LIMIT", "2")
    )
    SANDBOX_QUEUE_MAX_PENDING: int = int(os.getenv("SANDBOX_QUEUE_MAX_PENDING", "100"))
    # How many of one user's tickets may be in allocation at once. Enforced
    # when the scheduler claims, not at admission: a user's further tickets
    # stay queued (costing a row, not a worker slot) and other users' tickets
    # are claimed ahead of them.
    SANDBOX_QUEUE_MAX_PENDING_PER_USER: int = int(
        os.getenv("SANDBOX_QUEUE_MAX_PENDING_PER_USER", "3")
    )
    SANDBOX_QUEUE_MAX_WAIT_SECONDS: int = int(
        os.getenv("SANDBOX_QUEUE_MAX_WAIT_SECONDS", "300")
    )
    SANDBOX_QUEUE_POLL_SECONDS: int = int(os.getenv("SANDBOX_QUEUE_POLL_SECONDS", "5"))
    # How long a command may wait for one of its (shared) sandbox's execution
    # slots in the runner's fair FIFO before it is answered "not started". A
    # durable run parks meanwhile (waiting_resource / sandbox_exec_slot); a
    # task worker or delegate waits in-process for at most this long.
    SANDBOX_EXEC_QUEUE_WAIT_SECONDS: int = int(
        os.getenv("SANDBOX_EXEC_QUEUE_WAIT_SECONDS", "600")
    )
    SANDBOX_RUNNER_HEALTH_INTERVAL_SECONDS: int = int(
        os.getenv("SANDBOX_RUNNER_HEALTH_INTERVAL_SECONDS", "15")
    )
    SANDBOX_ALLOCATION_LEASE_SECONDS: int = int(
        os.getenv("SANDBOX_ALLOCATION_LEASE_SECONDS", "240")
    )
    # Base URL the in-sandbox ``manor`` CLI uses to reach this API
    # (``/api/v1/sandbox-cli``). Sandboxes run on the runner's bridge network,
    # so this must be reachable from inside a sandbox container: the public
    # APP_URL on cloud runners, a VPC/LB URL when one exists, or
    # http://host.docker.internal:<port> for a local runner. Empty falls back
    # to CLI_PUBLIC_API_URL, then APP_URL.
    SANDBOX_CLI_API_URL: str = os.getenv("SANDBOX_CLI_API_URL", "")
    # Bash stages the Knowledge files a command names into the agent's
    # sandbox before running it; these bound one command's staging.
    BASH_SANDBOX_STAGE_MAX_BYTES: int = int(
        os.getenv("BASH_SANDBOX_STAGE_MAX_BYTES", str(64 * 1024 * 1024))
    )
    BASH_SANDBOX_STAGE_MAX_FILES: int = int(
        os.getenv("BASH_SANDBOX_STAGE_MAX_FILES", "2000")
    )
    # App self-check: a read that fails on a designer's page sends it back, instead of warning.
    WORKSPACE_APP_SELF_CHECK_BLOCKS: bool = _env_bool("WORKSPACE_APP_SELF_CHECK_BLOCKS")
    # App screenshot check (workspace_page_shot): each designer candidate is drawn in a sandbox and looked at.
    WORKSPACE_APP_PAGE_SHOT: bool = _env_bool("WORKSPACE_APP_PAGE_SHOT", "true")
    # Where the page bundle (apps/web ``vite.shot.config.ts``) was built to; empty: apps/web/dist-shot.
    APP_PAGE_SHOT_BUNDLE_DIR: str = os.getenv("APP_PAGE_SHOT_BUNDLE_DIR", "")


    # Workspace services (packages/core/services/workspace_service_runner.py):
    # a Workspace's own backend code, run on runners of this pool. Empty = off.
    # With WORKSPACE_SERVICE_CHANNELS (the default) each service runs with no
    # network and reaches only its database and its declared domains through
    # runner-served channels (sandbox-service/sandbox/channels.py); a runner
    # that cannot do that is refused, never used with a network. The runner's
    # SANDBOX_CHANNEL_DATABASE must be the Workspace data database
    # (WORKSPACE_DATA_DATABASE_URL), never the platform's. Off = the older
    # networked container, which needs a pool whose network reaches only that
    # database; its address as those containers see it is
    # WORKSPACE_SERVICE_DATABASE_HOST ("host:port").
    WORKSPACE_SERVICE_RUNNER_POOL: str = os.getenv("WORKSPACE_SERVICE_RUNNER_POOL", "").strip()
    WORKSPACE_SERVICE_CHANNELS: bool = os.getenv("WORKSPACE_SERVICE_CHANNELS", "true").lower() not in ("0", "false", "no")
    # Independent code servers (packages/core/services/workspace_server_builds.py):
    # builds run on runners of this pool, configured as builders
    # (SANDBOX_BUILDER_ENABLED), never on the pool that runs customers'
    # services. Empty = off. Images are named <repo>/<entity>/<workspace>:<build>.
    WORKSPACE_SERVER_BUILD_POOL: str = os.getenv("WORKSPACE_SERVER_BUILD_POOL", "").strip()
    WORKSPACE_SERVER_IMAGE_REPO: str = os.getenv("WORKSPACE_SERVER_IMAGE_REPO", "manor-servers").strip()
    WORKSPACE_SERVER_BUILD_TIMEOUT_SECONDS: int = int(os.getenv("WORKSPACE_SERVER_BUILD_TIMEOUT_SECONDS", "1500"))
    # The largest source a build takes (GitHub's archive of one commit, or a
    # code project packed); streamed to the build machine, never held whole.
    WORKSPACE_SERVER_SOURCE_MAX_MB: int = int(os.getenv("WORKSPACE_SERVER_SOURCE_MAX_MB", "200"))
    # Where public GitHub repositories are read without an account (services/github_public.py):
    # git's own protocol for branches and commits, and the archive host for a commit's files.
    # Neither counts against GitHub's hourly API limit. Overridden only to test against a local copy.
    GITHUB_GIT_URL: str = os.getenv("GITHUB_GIT_URL", "https://github.com").rstrip("/")
    GITHUB_CODELOAD_URL: str = os.getenv("GITHUB_CODELOAD_URL", "https://codeload.github.com").rstrip("/")
    GITHUB_API_URL: str = os.getenv("GITHUB_API_URL", "https://api.github.com").rstrip("/")
    # A Workspace in one folder of a larger repository: the whole archive downloaded to take that folder from
    # may be up to this size; the folder itself stays within WORKSPACE_SERVER_SOURCE_MAX_MB.
    WORKSPACE_REPOSITORY_ARCHIVE_MAX_MB: int = int(os.getenv("WORKSPACE_REPOSITORY_ARCHIVE_MAX_MB", "1000"))
    WORKSPACE_SERVICE_DATABASE_HOST: str = os.getenv("WORKSPACE_SERVICE_DATABASE_HOST", "").strip()
    WORKSPACE_SERVICE_MEMORY: str = os.getenv("WORKSPACE_SERVICE_MEMORY", "256m")
    WORKSPACE_SERVICE_CPUS: str = os.getenv("WORKSPACE_SERVICE_CPUS", "0.5")

    # Deployment
    DEPLOYMENT_MODE: str = os.getenv("DEPLOYMENT_MODE", "oss")  # oss | cloud
    # Optional HTTPS provider fallback for IP-derived registration defaults.
    GEO_IP_API_KEY: str
    MANOR_SERVICE_ROLE: str = os.getenv("MANOR_SERVICE_ROLE", "api")
    MANOR_AUTOSCALING_METRICS_ENABLED: bool = _env_bool(
        "MANOR_AUTOSCALING_METRICS_ENABLED"
    )
    MANOR_RUNTIME_EXECUTION_MODE: str = os.getenv(
        "MANOR_RUNTIME_EXECUTION_MODE", "inline"
    ).lower()
    RUNTIME_EVENT_STREAM_TTL_SECONDS: int = int(
        os.getenv("RUNTIME_EVENT_STREAM_TTL_SECONDS", "3600")
    )
    RUNTIME_EVENT_STREAM_MAX_EVENTS: int = int(
        os.getenv("RUNTIME_EVENT_STREAM_MAX_EVENTS", "2000")
    )
    APP_URL: str = os.getenv("APP_URL", "")
    CLI_PUBLIC_API_URL: str = os.getenv("CLI_PUBLIC_API_URL", "")

    # Public base domain for published static sites, e.g. "sites.manorai.xyz".
    # Each site is served at {slug}.{MANOR_SITES_DOMAIN}; the domain is also the
    # CNAME target for user-owned custom domains. Empty disables site hosting.
    MANOR_SITES_DOMAIN: str = os.getenv("MANOR_SITES_DOMAIN", "")
    # How visitors reach {slug}.{MANOR_SITES_DOMAIN}. Production serves it over
    # https on the default port; local development without a TLS proxy uses
    # e.g. scheme "http" and the web dev server's port ("5213"). Host routing
    # ignores the port, so these only shape the published address.
    MANOR_SITES_PUBLIC_SCHEME: str = os.getenv("MANOR_SITES_PUBLIC_SCHEME", "https")
    MANOR_SITES_PUBLIC_PORT: str = os.getenv("MANOR_SITES_PUBLIC_PORT", "")
    # Requests one visitor (by address) may send a site that serves a
    # Workspace's server, per minute; 0 = no limit.
    SITE_SERVER_REQUESTS_PER_MINUTE: int = int(os.getenv("SITE_SERVER_REQUESTS_PER_MINUTE", "600"))

    # Public base URL — used to construct channel webhook URLs (Telegram,
    # WhatsApp, WeChat, …). Must be an https endpoint reachable from the
    # provider's servers. Overridden per-deployment via env var.
    PUBLIC_BASE_URL: str = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000")

    # Telegram inbound mode: "webhook" | "polling" | "auto".
    # - webhook  → the integration bridge calls setWebhook on save; requires
    #              an HTTPS PUBLIC_BASE_URL reachable from Telegram.
    # - polling  → a background asyncio task inside the API calls
    #              getUpdates per bot. No public URL needed.
    # - auto     → webhook when PUBLIC_BASE_URL is HTTPS, else polling.
    TELEGRAM_MODE: str = os.getenv("TELEGRAM_MODE", "auto").lower()

    # ── Credential vault ──
    # Backend: "vault" (HashiCorp Vault Transit) | "dev" (local Fernet,
    # not for production) | "legacy" (no encryption — passthrough JSONB,
    # only useful for in-place upgrades before the vault is online).
    CREDENTIAL_BACKEND: str = os.getenv("CREDENTIAL_BACKEND", "vault").lower()
    VAULT_ADDR: str = os.getenv("VAULT_ADDR", "http://localhost:8210")
    VAULT_TOKEN: str = os.getenv("VAULT_TOKEN", "")
    VAULT_TRANSIT_KEY: str = os.getenv("VAULT_TRANSIT_KEY", "manor-keys")
    # Dev backend key — base64 32-byte Fernet key. Auto-generated on first
    # boot when missing (with a loud warning).
    DEV_CREDENTIAL_KEY: str = os.getenv("DEV_CREDENTIAL_KEY", "")

    def __init__(self) -> None:
        self.GEO_IP_API_KEY = os.getenv("GEO_IP_API_KEY", "").strip()
        self.API_WORKERS = int(os.getenv("API_WORKERS", "1"))
        self.API_LIMIT_CONCURRENCY = int(os.getenv("API_LIMIT_CONCURRENCY", "120"))
        self.API_BACKLOG = int(os.getenv("API_BACKLOG", "256"))
        self.API_TIMEOUT_KEEP_ALIVE = int(os.getenv("API_TIMEOUT_KEEP_ALIVE", "5"))
        self.DATABASE_URL = os.getenv("DATABASE_URL", self.DATABASE_URL)
        self.DATABASE_URL_SYNC = os.getenv("DATABASE_URL_SYNC", self.DATABASE_URL_SYNC)
        self.DATABASE_DIRECT_URL = os.getenv("DATABASE_DIRECT_URL", self.DATABASE_URL)
        self.DATABASE_DIRECT_URL_SYNC = os.getenv(
            "DATABASE_DIRECT_URL_SYNC", self.DATABASE_URL_SYNC
        )
        self.DATABASE_POOL_MODE = os.getenv("DATABASE_POOL_MODE", "sqlalchemy").strip().lower()
        self.DATABASE_POOL_SIZE = int(os.getenv("DATABASE_POOL_SIZE", "5"))
        self.DATABASE_MAX_OVERFLOW = int(os.getenv("DATABASE_MAX_OVERFLOW", "2"))
        self.DATABASE_POOL_TIMEOUT = int(os.getenv("DATABASE_POOL_TIMEOUT", "10"))
        self.DATABASE_POOL_RECYCLE = int(os.getenv("DATABASE_POOL_RECYCLE", "1800"))
        admission_enabled = os.getenv("DATABASE_ADMISSION_ENABLED", "true").strip().lower()
        if admission_enabled not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("DATABASE_ADMISSION_ENABLED must be a boolean")
        self.DATABASE_ADMISSION_ENABLED = admission_enabled in {"1", "true", "yes", "on"}
        self.DATABASE_ADMISSION_LIMIT = int(os.getenv("DATABASE_ADMISSION_LIMIT", "0"))
        self.DATABASE_MAX_WAITERS = int(os.getenv("DATABASE_MAX_WAITERS", "14"))
        self.DATABASE_ADMISSION_TIMEOUT = float(os.getenv("DATABASE_ADMISSION_TIMEOUT", "2"))
        self.DATABASE_HOLD_WARN_SECONDS = float(os.getenv("DATABASE_HOLD_WARN_SECONDS", "5"))
        self.DATABASE_STATEMENT_TIMEOUT_MS = int(os.getenv("DATABASE_STATEMENT_TIMEOUT_MS", "0"))
        self.DATABASE_LOCK_TIMEOUT_MS = int(os.getenv("DATABASE_LOCK_TIMEOUT_MS", "0"))
        self.DATABASE_IDLE_TRANSACTION_TIMEOUT_MS = int(os.getenv("DATABASE_IDLE_TRANSACTION_TIMEOUT_MS", "0"))
        self.REDIS_RATE_LIMIT_ENABLED = _env_bool("REDIS_RATE_LIMIT_ENABLED")
        self.DEGRADED_MODE = _env_bool("DEGRADED_MODE")
        self.DEGRADED_DISABLE_CHAT_STREAM = _env_bool("DEGRADED_DISABLE_CHAT_STREAM", "true")
        self.DEGRADED_DISABLE_SANDBOX = _env_bool("DEGRADED_DISABLE_SANDBOX", "true")
        self.DEGRADED_DISABLE_MEDIA_GENERATION = _env_bool("DEGRADED_DISABLE_MEDIA_GENERATION", "true")
        self.DEGRADED_DISABLE_LARGE_UPLOADS = _env_bool("DEGRADED_DISABLE_LARGE_UPLOADS", "true")
        # Signed display-media URLs served by the DB-free manor-media origin
        # (docs/design/document-media-delivery-zh.md). Off by default; local
        # and OSS deployments keep the per-file API paths.
        self.MEDIA_SIGNED_URLS_ENABLED = _env_bool("MEDIA_SIGNED_URLS_ENABLED")
        # "kid=secret[,kid=secret]": the first key signs, every listed key
        # verifies (rotation). Never the JWT secret.
        self.MEDIA_URL_SIGNING_KEYS = os.getenv("MEDIA_URL_SIGNING_KEYS", "")


@lru_cache()
def get_settings() -> Settings:
    return Settings()
