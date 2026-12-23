from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Repo-root .env, resolved from this file's location so it is found
# regardless of the process's working directory (backend/ for local
# pytest/uvicorn, repo root for tooling run from there). Docker containers
# get real env vars injected directly and never rely on this file existing.
_REPO_ROOT_ENV = Path(__file__).resolve().parents[3] / ".env"

# Domains reserved for documentation (RFC 2606): no real person owns an address there.
_RESERVED_EXAMPLE_DOMAINS = frozenset({"example.com", "example.org", "example.net"})


def _split_origins(value: str | list[str]) -> list[str]:
    if isinstance(value, list):
        return value
    return [origin.strip() for origin in value.split(",") if origin.strip()]


# Every long-lived Redis client: a stalled Redis must fail fast (each caller treats
# a RedisError as unavailable) instead of hanging a worker (I-90).
REDIS_SOCKET_TIMEOUT_SECONDS = 5.0


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(_REPO_ROOT_ENV, ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: Literal["local", "test", "staging", "production"] = "local"
    app_name: str = "Email Outreach Platform"
    api_title: str = "Email Outreach API"
    api_version: str = "0.1.0"

    database_url: str = Field(default="", min_length=1)
    redis_url: str = Field(default="", min_length=1)
    backend_cors_origins: str = (
        "http://localhost:3000,http://127.0.0.1:3000"
    )

    platform_operator_emails: str = "operator@example.com,admin@example.com"
    platform_operator_key: str = ""

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "text"] = "json"
    service_name: str = "backend"

    # 0 = keep no idle connections (NullPool); see app/db/session.py.
    db_pool_size: int = Field(default=3, ge=0, le=50)
    db_max_overflow: int = Field(default=3, ge=0, le=50)
    # How long a request waits for a free pooled connection before failing. Long
    # enough to ride out a burst (page load + polling), short enough to fail
    # before the client gives up.
    db_pool_timeout_seconds: int = Field(default=15, ge=1, le=60)
    # Upper bound on opening a NEW connection (the pooler can accept the TCP
    # connection and then stall); without it one bad connect blocks a request.
    db_connect_timeout_seconds: int = Field(default=10, ge=1, le=60)
    db_statement_timeout_ms: int = Field(default=5_000, ge=100, le=60_000)
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=10)

    # The sending limit every mailbox starts with (docs/adr/0019): this many
    # messages per rolling 24 hours, at least this many seconds apart. People with
    # the mailboxes.manage permission can change it per mailbox. Migration 0038
    # backfilled the same values for mailboxes that already existed.
    mailbox_default_daily_cap: int = Field(default=50, ge=1, le=500)
    mailbox_default_min_spacing_seconds: int = Field(default=60, ge=0, le=3600)

    scheduler_enabled: bool = True
    scheduler_poll_seconds: float = Field(default=5.0, gt=0, le=300)
    scheduler_batch_size: int = Field(default=50, ge=1, le=1000)
    # The most messages the scheduler keeps claimed (QUEUED, waiting for a send
    # worker) at once. Claims expire after scheduler_claim_lease_seconds, so
    # claiming faster than the workers send only creates expired claims and
    # duplicate tasks. See docs/architecture/SCHEDULER.md.
    scheduler_max_outstanding_claims: int = Field(default=200, ge=1, le=10_000)
    scheduler_claim_lease_seconds: int = Field(default=300, ge=10, le=3600)
    outbox_publish_batch_size: int = Field(default=50, ge=1, le=1000)
    outbox_lease_seconds: int = Field(default=60, ge=5, le=600)
    outbox_max_attempts: int = Field(default=10, ge=1, le=100)

    # Follow-up progression (email step N>1 after a Wait). Off by default so that
    # deploying it never starts sending step 2 for campaigns that are already
    # running; enable it deliberately. See docs/adr/0009.
    sequence_progression_enabled: bool = False
    sequence_progression_interval_seconds: float = Field(default=30.0, gt=0, le=3600)
    sequence_progression_campaigns_per_run: int = Field(default=200, ge=1, le=5000)
    sequence_progression_batch_size: int = Field(default=100, ge=1, le=1000)

    # Hyper-personalized campaigns (docs/adr/0011-0013). Off by default: nothing
    # generates, fetches or calls the model until this is enabled deliberately.
    # Enabling it is the operator's assertion that lead data (never email,
    # phone or LinkedIn) may be sent to the model provider as a subprocessor.
    personalization_enabled: bool = False
    # The personalization worker and (ADR-0016) the API process hold the key for
    # interactive AI drafting; it never appears in task payloads, logs or
    # database rows.
    personalization_openai_api_key: SecretStr = SecretStr("")
    personalization_openai_base_url: str = "https://api.openai.com/v1"
    # No baked-in default model: it must be chosen explicitly.
    personalization_model: str = ""
    personalization_request_timeout_seconds: float = Field(default=60.0, gt=0, le=300)
    personalization_max_output_tokens: int = Field(default=1200, ge=100, le=8000)
    # Interactive authoring calls made from the API process (ADR-0016): company
    # analysis and reference-email drafting. The deadline bounds one model call;
    # a request may make a few (see personalization_draft_deadline_seconds).
    personalization_draft_timeout_seconds: float = Field(default=45.0, gt=0, le=120)
    personalization_draft_max_output_tokens: int = Field(
        default=4000, ge=500, le=16_000
    )
    personalization_analysis_max_output_tokens: int = Field(
        default=1500, ge=300, le=8000
    )
    # Hard ceiling on one whole drafting request, across its attempts.
    personalization_draft_deadline_seconds: float = Field(default=60.0, gt=0, le=180)
    # Overall ceiling for fetching and reading a company website.
    personalization_analysis_fetch_deadline_seconds: float = Field(
        default=20.0, gt=0, le=60
    )
    # Generate this long before a message's intended due time.
    personalization_lead_time_seconds: int = Field(default=3600, ge=0, le=86_400)
    personalization_max_attempts: int = Field(default=3, ge=1, le=10)
    personalization_max_transient_errors: int = Field(default=8, ge=1, le=50)
    personalization_lease_seconds: int = Field(default=300, ge=30, le=3600)
    personalization_dispatch_interval_seconds: float = Field(
        default=10.0, gt=0, le=3600
    )
    personalization_campaigns_per_run: int = Field(default=100, ge=1, le=5000)
    personalization_chunk_size: int = Field(default=10, ge=1, le=200)
    # Fewer usable facts than this means "thin context": the reference template
    # is sent with ordinary variable substitution instead of a generated email.
    personalization_min_facts: int = Field(default=2, ge=0, le=20)
    personalization_website_research_enabled: bool = True
    # Global requests-per-minute ceiling for model calls, and per-workspace daily
    # caps. Separate from send rate limiting: they never consume send capacity.
    personalization_rpm: int = Field(default=60, ge=1, le=100_000)
    personalization_daily_generation_cap: int = Field(
        default=2_000, ge=1, le=10_000_000
    )
    personalization_daily_preview_cap: int = Field(default=100, ge=1, le=100_000)
    personalization_daily_fetch_cap: int = Field(default=2_000, ge=1, le=10_000_000)
    personalization_preview_ttl_hours: int = Field(default=168, ge=1, le=720)

    # Phase 10: while false, the email.send Celery task keeps the Phase 9
    # placeholder behavior (validates the payload, never calls a provider).
    # Lets the sending-worker/rate-limiter modules land and be tested
    # end-to-end before any environment is allowed to perform a real send.
    sending_worker_enabled: bool = False
    rate_controller_reconcile_poll_seconds: float = Field(default=5.0, gt=0, le=300)

    # Reply Sync & Campaign Safety settings (Phase 13)
    reply_sync_enabled: bool = True
    reply_sync_interval_seconds: int = Field(default=300, ge=30, le=3600)
    reply_sync_lease_seconds: int = Field(default=120, ge=30, le=1800)
    reply_sync_max_pages_per_run: int = Field(default=10, ge=1, le=100)
    reply_sync_poll_seconds: float = Field(default=10.0, gt=0, le=300)
    # How far back the first full sync of a mailbox looks for replies.
    reply_sync_initial_horizon_days: int = Field(default=30, ge=1, le=365)
    # Upper bound of the exponential backoff applied after consecutive failures.
    reply_sync_max_backoff_seconds: int = Field(default=3600, ge=60, le=86_400)

    # Inline images decoded at once per API process (modules/campaigns/
    # inline_images.py, ADR-0028). Each decode can briefly use ~230 MB, so the
    # default is one; a request that waits 20 s for a slot gets 503 image_busy.
    image_decode_slots: int = Field(default=1, ge=1, le=8)

    # Automatic bounce hold (modules/safety/evaluator.py). A mailbox whose 7-day
    # bounce rate is above SAFETY_AUTO_HOLD_BOUNCE_RATE (a fraction: 0.05 = 5%),
    # once it has sent at least SAFETY_AUTO_HOLD_MIN_SENT, is held. Disabled: no
    # automatic bounce holds are placed (one INFO log per mailbox that would be).
    safety_auto_hold_enabled: bool = True
    safety_auto_hold_bounce_rate: float = Field(default=0.05, ge=0.01, le=0.5)
    safety_auto_hold_min_sent: int = Field(default=20, ge=1, le=10_000)

    # ADR-0027 D5: Google does not document that Gmail removes the Bcc header from
    # delivered copies. Set false if the owner's check shows it does not: BCC is
    # then refused for Gmail mailboxes (preflight, test dialog, and dropped at send).
    gmail_bcc_allowed: bool = True

    # Platform transactional email (ADR-0022). Every value is optional so a deploy
    # without them keeps working: anything other than a complete "resend" setup
    # behaves as "not configured" (one startup warning, never a refusal to start).
    transactional_email_provider: str = "none"  # none | resend
    resend_api_key: SecretStr = SecretStr("")
    transactional_email_from: str = ""  # e.g. "Outly <invites@notify.example.com>"
    transactional_email_reply_to: str = ""
    # ADR-0022 D10: invitations (create + resend) per workspace per rolling 24 h.
    invitations_daily_limit_per_workspace: int = 20

    # Campaign → Google Sheets sync (ADR-0024). Base64 of the service account's JSON
    # key. Empty or invalid = the feature reports "not configured"; never a startup
    # failure. Never logged or returned (only its client_email is shown).
    google_sheets_service_account_json: SecretStr = SecretStr("")
    sheets_sync_interval_seconds: int = Field(default=900, ge=60, le=86_400)

    # Open tracking. The pixel is only injected when all three are set, so an
    # unconfigured environment can never send a broken or unsigned tracking URL.
    open_tracking_enabled: bool = False
    # Public origin that serves /api/v1/t/o/... (same origin as the app).
    tracking_base_url: str = ""
    tracking_signing_key: str = ""
    # A pixel fetch sooner than this after sending is a delivery-time scanner or
    # prefetch, not a person reading the email, and is not counted as an open.
    open_tracking_min_delay_seconds: int = Field(default=60, ge=0, le=3600)

    # Mandatory unsubscribe (docs/adr/0019). Every campaign email carries a signed
    # one-click unsubscribe link, so campaign mail is never sent unless both are set.
    # UNSUBSCRIBE_BASE_URL is this app's public origin (the link is
    # {base}/api/v1/unsubscribe/{token}); generate the key with `openssl rand -hex 32`
    # and do not rotate it: links already sent in emails would stop working.
    unsubscribe_base_url: str = ""
    unsubscribe_signing_key: str = ""

    # Shared secrets for the provider webhooks. When unset the endpoint is
    # disabled (503) instead of accepting unauthenticated events.
    event_webhook_secret: str = ""
    gmail_webhook_secret: str = ""
    microsoft_webhook_client_state: str = ""

    supabase_url: str = Field(default="", min_length=1)
    supabase_jwt_secret: str = ""
    supabase_jwt_audience: str = "authenticated"
    supabase_service_role_key: str = ""
    supabase_storage_bucket: str = "imports"
    # Private bucket for sequence-step attachments and inline images.
    supabase_attachments_bucket: str = "email-attachments"

    import_max_file_bytes: int = Field(default=10_000_000, ge=1)
    import_max_rows: int = Field(default=50_000, ge=1)
    import_max_columns: int = Field(default=50, ge=1)
    import_max_field_chars: int = Field(default=4_000, ge=1)
    import_batch_size: int = Field(default=500, ge=1)
    import_preview_row_limit: int = Field(default=20, ge=1)
    # Region assumed for lead phone numbers typed without a +country code.
    # Mirrored in frontend/lib/lead-fields.ts (DEFAULT_PHONE_REGION).
    leads_default_phone_region: str = Field(default="IN", pattern=r"^[A-Z]{2}$")
    import_lease_ttl_seconds: int = Field(default=120, ge=1)
    import_recovery_poll_seconds: float = Field(default=30.0, gt=0)

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = "http://localhost:8000/api/v1/mailboxes/connect/gmail/callback"

    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""
    microsoft_redirect_uri: str = (
        "http://localhost:8000/api/v1/mailboxes/connect/microsoft/callback"
    )
    # "common" supports both work/school (Azure AD) and personal Microsoft
    # accounts. Restrict to "organizations" or a specific tenant GUID only
    # if the product intentionally narrows supported account types.
    microsoft_tenant: str = "common"

    mailbox_encryption_key: str = ""
    mailbox_encryption_key_id: str = "v1"
    frontend_base_url: str = "http://localhost:3000"

    smtp_dns_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    smtp_connect_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    smtp_command_timeout_seconds: float = Field(default=15.0, gt=0, le=60)

    @field_validator("log_level", mode="before")
    @classmethod
    def uppercase_log_level(cls, value: str) -> str:
        return value.upper()

    @field_validator("database_url", mode="after")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        """Force the psycopg (v3) driver, the only Postgres driver this
        project depends on. Supabase's dashboard copies connection strings as
        plain postgresql:// / postgres://, which SQLAlchemy otherwise resolves
        to the psycopg2 driver by default and which is not installed here.
        """
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value[len("postgresql://") :]
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value[len("postgres://") :]
        return value

    @model_validator(mode="after")
    def validate_cors(self) -> Settings:
        if not self.cors_origins:
            raise ValueError("At least one CORS origin is required")
        if self.app_env == "production" and "*" in self.cors_origins:
            raise ValueError("Wildcard CORS origins are not allowed in production")
        return self

    @model_validator(mode="after")
    def validate_unsubscribe_when_sending(self) -> Settings:
        # A production deployment that sends campaign mail must be able to put a
        # working unsubscribe link in every email. Failing at startup is louder,
        # and safer, than discovering it as deferred sends during a campaign.
        if self.app_env == "production" and self.sending_worker_enabled:
            parsed = urlparse(self.unsubscribe_base_url)
            if not (
                self.unsubscribe_signing_key
                and parsed.scheme in ("http", "https")
                and parsed.netloc
            ):
                raise ValueError(
                    "SENDING_WORKER_ENABLED requires UNSUBSCRIBE_BASE_URL (an "
                    "http(s) origin) and UNSUBSCRIBE_SIGNING_KEY in production"
                )
        return self

    @property
    def placeholder_operator_emails(self) -> list[str]:
        """Operator addresses that are the shipped placeholders (or any reserved
        example.* domain). Anyone able to register such an address would become a
        platform operator, so it must never be live."""
        return [
            email
            for email in (
                e.strip().lower() for e in self.platform_operator_emails.split(",")
            )
            if email and email.rpartition("@")[2] in _RESERVED_EXAMPLE_DOMAINS
        ]

    @model_validator(mode="after")
    def validate_operators_when_sending(self) -> Settings:
        # Checked when a production deployment turns sending on (the go-live
        # moment), not on every production start, so a deployment that is not
        # sending yet is not taken down by it.
        if self.app_env == "production" and self.sending_worker_enabled:
            placeholders = self.placeholder_operator_emails
            if placeholders:
                raise ValueError(
                    "PLATFORM_OPERATOR_EMAILS still holds placeholder address(es) "
                    f"({', '.join(placeholders)}); set it to your own operator "
                    "address(es) before enabling sending in production"
                )
        return self

    @model_validator(mode="after")
    def validate_personalization(self) -> Settings:
        # The key is checked where it is used: at personalization worker start
        # (require_personalization_worker_ready) and when an AI drafting request
        # arrives in the API (personalization_drafting_ready), so an API without
        # the key still serves everything else.
        if self.personalization_enabled and not self.personalization_model.strip():
            raise ValueError("PERSONALIZATION_ENABLED requires PERSONALIZATION_MODEL")
        return self

    def require_personalization_worker_ready(self) -> None:
        """Called at personalization worker start: refuse to run without the key."""
        if not self.personalization_enabled:
            return
        if not self.personalization_openai_api_key.get_secret_value():
            raise RuntimeError(
                "PERSONALIZATION_ENABLED requires PERSONALIZATION_OPENAI_API_KEY "
                "in the personalization worker environment"
            )

    @property
    def personalization_drafting_ready(self) -> bool:
        """Whether this process may make interactive AI drafting calls (ADR-0016)."""
        return bool(
            self.personalization_enabled
            and self.personalization_model.strip()
            and self.personalization_openai_api_key.get_secret_value()
        )

    @property
    def cors_origins(self) -> list[str]:
        return _split_origins(self.backend_cors_origins)

    @property
    def microsoft_authority(self) -> str:
        return f"https://login.microsoftonline.com/{self.microsoft_tenant}"

    @property
    def supabase_jwt_issuer(self) -> str:
        return f"{self.supabase_url.rstrip('/')}/auth/v1"

    @property
    def supabase_jwks_url(self) -> str:
        return f"{self.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"

    @classmethod
    def current(cls) -> Settings:
        return get_settings()


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
