from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # ── Database ────────────────────────────────────────────────────────────────
    # Supabase Postgres connection string in prod (Project Settings → Database →
    # Connection string → URI, with the async driver). Local Postgres for dev.
    # Required, with no default: a default here is a well-known password that a
    # deployment which forgot to set this would quietly run on.
    database_url: str

    # ── Redis ───────────────────────────────────────────────────────────────────
    # Sole responsibilities: realtime pub/sub fan-out + device presence.
    # Required, and carries the Redis password in production
    # (`redis://:<REDIS_PASSWORD>@redis:6379/0`).
    redis_url: str

    # ── Supabase Auth ─────────────────────────────────────────────────────────────
    # We do NOT sign tokens — Supabase Auth issues them and we only verify.
    # Required: asymmetric (ES256/RS256) tokens are verified against this project's
    # JWKS endpoint, which is derived from this URL.
    supabase_url: str = ""  # e.g. https://<project-ref>.supabase.co
    # Legacy symmetric secret (Settings → JWT Keys). Only needed for projects
    # created before 2025-10-01, which still sign with HS256; newer projects are
    # asymmetric by default and leave this blank.
    supabase_jwt_secret: str = ""
    supabase_jwt_audience: str = "authenticated"
    # Publishable anon key (Settings -> API Keys). A public value: the backend does
    # not use it, it only hands it to the desktop app through the discovery route.
    # Unrelated to the two secrets around it, which are never returned.
    supabase_anon_key: str = ""
    # Server-only key for admin ban/delete via the Supabase Admin API (Settings →
    # API Keys): a secret key (`sb_secret_…`) or the legacy `service_role` key,
    # which Supabase deprecates at the end of 2026. Never ship to clients.
    supabase_service_role_key: str = ""

    # ── Blob storage (S3-compatible: Cloudflare R2 in prod, MinIO in dev) ─────────
    s3_endpoint_url: str = "http://localhost:9000"
    s3_bucket: str = "clipboard-blobs"
    # Required: the MinIO defaults that used to sit here are public knowledge.
    aws_access_key_id: str
    aws_secret_access_key: str
    aws_region: str = "auto"

    # ── App ─────────────────────────────────────────────────────────────────────
    # "production" unless told otherwise, so an unset variable never turns on
    # development behaviour on a real host.
    app_env: str = "production"
    # Least severe level written to the log: debug, info, warning or error.
    log_level: str = "info"
    # Log every SQL statement. Needs APP_ENV=development as well: statement logs
    # carry ciphertext and ids, and must not reach a production journal.
    sql_echo: bool = False
    app_cors_origins: str = "tauri://localhost,http://localhost:1420"
    # Origin the human-facing pages are reached at, and the base of every link
    # this service puts in front of a person (space invites, the password-reset
    # redirect). Single source, so pointing a domain at the deployment is an env
    # change rather than a code change. No trailing slash.
    public_base_url: str = "https://orangecp-api.notrover.dev"
    # Where a password-reset mail lands. The page lives on the static site, not
    # here: it needs nothing from a server, and hosting it away from the API means
    # a reset survives the API changing hostname - which is not hypothetical, it is
    # what broke it once, when the backend left Render and the old redirect was
    # left behind in Supabase's allow-list. `/reset` on this service only forwards
    # to it, for installs built before that page existed.
    reset_page_url: str = "https://orangecp.notrover.dev/reset"
    # The interactive API docs and the OpenAPI schema. Off by default, so a
    # deployment that configures nothing keeps them private: the schema is a full
    # map of the surface, including the `/internal` admin routes, and publishing
    # that buys nothing in production. Set `DOCS_ENABLED=true` locally when you
    # want the UI.
    docs_enabled: bool = False
    # Default per-user blob quota. Configurable globally here and per-user via the admin API.
    default_blob_quota_bytes: int = 52_428_800  # 50 MB

    # ── Sync limits ───────────────────────────────────────────────────────────────
    # Ceilings, not tiers: ordinary use is nowhere near any of them. They live
    # here rather than in code so they can be moved without a release.
    #
    # One row's ciphertext. 512 KB is roughly 380 KB of plaintext - longer than
    # any real copied text or note. Images are externalised to blob storage and
    # are bounded by the blob quota instead, so this does not apply to them.
    max_entry_bytes: int = 524_288
    # Rows one account may hold. Sized from a 5 MB per-account budget: a typical
    # row measures about 1.5 KB (fixed columns, base64 ciphertext, metadata, the
    # wrapped content key and five index entries), so 5 MB is ~3,400 rows and
    # this keeps headroom. It bounds bytes only at typical row sizes -
    # `max_entry_bytes` is what stops any single row being large, and 3,000 rows
    # at that ceiling would be far more than 5 MB. A byte-accurate cap needs a
    # running per-account total, which is deliberately not built.
    max_entries_per_user: int = 3_000
    # Entries one push may carry, matching the pull page default (its hard cap
    # is 500). The client pushes one entry per request, so this only ever stops
    # an abusive body.
    max_push_batch: int = 200
    # Whole request body, any route. A different question from the three above:
    # they judge a parsed row, and parsing is what this is meant to prevent -
    # without it a body is read into memory and built into models before
    # `max_entry_bytes` gets a look at it. 8 MB leaves room for several
    # max-size rows in one batch while no legitimate request comes near it;
    # the largest the client ever sends is a single row plus its envelope.
    max_request_bytes: int = 8_388_608

    # ── Tracing ───────────────────────────────────────────────────────────────────
    # Days the action log and the per-device delivery records are kept. The website's
    # security page states these, so change both together.
    trace_action_days: int = 14
    trace_delivery_days: int = 3

    # ── Admin ─────────────────────────────────────────────────────────────────────
    admin_api_key: str = ""  # Required for /internal/* admin endpoints; empty disables them (503)

    # Who may use the dashboard, as emails separated by commas. Empty lets nobody in. Each
    # one may do everything, unless the Admins screen gives them a smaller role.
    admin_emails: str = ""
    # The Cloudflare Access application in front of the dashboard: the team name (the
    # `<team>` in `<team>.cloudflareaccess.com`) and the application's AUD tag. Both are
    # needed before anyone can use the dashboard.
    cloudflare_access_team: str = ""
    cloudflare_access_aud: str = ""
    # The Docker socket proxy, for the dashboard's list of containers and images. Empty
    # turns that list off. Never the socket itself.
    docker_api_url: str = ""

    # ── Email (sharing invites only; verification/reset are handled by Supabase) ──
    email_provider: str = "brevo"  # "brevo" | "smtp"
    brevo_api_key: str = ""
    smtp_host: str = "localhost"
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    email_from: str = "Orange Copy Paste <noreply@example.com>"

    @property
    def sql_echo_enabled(self) -> bool:
        return self.app_env == "development" and self.sql_echo

    @property
    def admin_email_list(self) -> frozenset[str]:
        return frozenset(e.strip().lower() for e in self.admin_emails.split(",") if e.strip())

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.app_cors_origins.split(",") if o.strip()]


# The required fields are filled from the environment / .env by pydantic-settings,
# which a static checker cannot see; it reads this as a call missing arguments.
settings = Settings()  # ty: ignore[missing-argument]
