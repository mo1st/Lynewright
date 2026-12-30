"""Environment-backed Lynewright configuration."""
from __future__ import annotations

import os
import logging
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
WORKSPACE_DIR = BACKEND_DIR.parent
_OPEN_POLICY_WARNED = False


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _integer(name: str, default: int, *, minimum: int = 0) -> int:
    try:
        return max(minimum, int(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default


def _number(name: str, default: float, *, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(os.getenv(name, str(default)).strip()))
    except ValueError:
        return default


def _numbers(name: str, default: tuple[float, ...]) -> tuple[float, ...]:
    """A comma separated list of numbers; the default when one of them cannot be read."""
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        return tuple(max(0.0, float(item)) for item in _split_csv(raw))
    except ValueError:
        return default


def _boolean(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    environment: str
    database_path: Path
    packages_dir: Path
    packages_host_dir: str
    cors_origins: list[str]
    admin_token: str
    bootstrap_admin_email: str
    bootstrap_admin_password: str
    session_ttl_hours: int
    login_rate_limit_per_ip: int
    login_rate_limit_per_account: int
    public_url: str
    redis_url: str
    worker_count: int
    rate_limit_max_keys: int
    ai_allow_private_base_url: bool
    disable_background_schedulers: bool
    runtime_worker_enabled: bool
    runtime_worker_mode: str
    runtime_worker_poll_seconds: float
    runtime_worker_idle_poll_max_seconds: float
    runtime_worker_idle_poll_multiplier: float
    runtime_job_lease_seconds: int
    runtime_worker_heartbeat_seconds: int
    runtime_completed_job_retention_days: int
    runtime_cancelled_job_retention_days: int
    runtime_failed_job_retention_days: int
    runtime_worker_retention_days: int
    runtime_recovery_interval_seconds: int
    runtime_worker_error_backoff_initial_seconds: float
    runtime_worker_error_backoff_max_seconds: float
    runtime_worker_restart_backoff_initial_seconds: float
    runtime_worker_restart_backoff_max_seconds: float
    runtime_worker_stable_period_seconds: int
    runtime_worker_max_restarts_per_hour: int
    runtime_supervisor_max_restarts_per_hour: int
    runtime_supervisor_generation_health_enabled: bool
    runtime_supervisor_task_watcher_enabled: bool
    runtime_instance_health_enabled: bool
    runtime_worker_health_coalescing_enabled: bool
    runtime_worker_shutdown_timeout_seconds: int
    operator_automation_enabled: bool
    operator_automation_tick_seconds: float
    operator_automation_reservation_grace_seconds: float
    background_loop_restart_backoff_initial_seconds: float
    background_loop_restart_backoff_max_seconds: float
    background_loop_stale_after_ticks: float
    operator_dispatch_enabled: bool
    operator_objectives_per_tick: int
    operator_interactions_per_tick: int
    operator_max_tenants_per_tick: int
    interaction_link_token_ttl_seconds: int
    interaction_action_ttl_seconds: int
    interaction_webhook_max_body_bytes: int
    media_upload_https_max_bytes: int
    media_upload_project_quota_bytes: int
    media_upload_tenant_quota_bytes: int
    media_upload_grant_ttl_seconds: int
    media_upload_https_sessions_per_project: int
    media_upload_https_idle_seconds: int
    media_upload_min_free_bytes: int
    telegram_enabled: bool
    telegram_api_base_url: str
    application_version: str
    feature_flags: dict[str, bool]
    catalogue_url: str = ""
    catalogue_keys: list[str] = field(default_factory=list)
    catalogue_internal_endpoint_ref: str = ""
    catalogue_allow_dev_key: bool = False
    catalogue_file_max_bytes: int = 1_048_576
    catalogue_wheel_max_bytes: int = 100 * 1024 * 1024
    install_policy: str = "confirm"
    # Whether people who do not administer the server may create workspaces of their own.
    users_create_workspaces: bool = False
    # Line waits: pacing and limit of async status checks, and human decision stages.
    line_poll_interval_seconds: float = 2.0
    line_poll_interval_max_seconds: float = 30.0
    line_poll_interval_multiplier: float = 1.5
    line_async_max_wait_seconds: float = 21600.0
    # A step refused because the executor is full waits in line: recheck interval and limit.
    line_busy_recheck_seconds: float = 20.0
    line_busy_max_wait_seconds: float = 7200.0
    # Pauses before the first, second, ... automatic try of a failed step; the last one repeats.
    line_auto_retry_delays_seconds: tuple[float, ...] = (60.0, 600.0, 1800.0, 3600.0)
    # After the first one, no automatic try starts later than this after the step began (0 = no limit).
    line_auto_retry_max_seconds: float = 10800.0
    line_gate_remind_after_seconds: float = 21600.0
    line_gate_remind_limit: int = 1
    # One reminder this long before an unanswered decision runs out (0 = no such reminder).
    line_gate_remind_before_expiry_seconds: float = 3600.0
    line_ask_publish_platforms: bool = True
    line_gate_expires_after_seconds: float = 0.0
    line_gate_delivery_grace_seconds: float = 120.0
    line_gate_delivery_retry_limit: int = 12
    line_gate_delivery_retry_initial_seconds: float = 60.0
    line_gate_delivery_retry_max_seconds: float = 900.0
    line_gate_delivery_retry_multiplier: float = 2.0
    line_gate_fail_when_undelivered: bool = True
    line_gate_sweep_limit: int = 200
    # A failure message that did not reach the chat is sent again until it is this old (0 = never again).
    failure_message_max_age_seconds: float = 86400.0
    # Health shows "degraded" for failures no older than this; older ones stay in the totals only.
    health_failure_window_hours: float = 24.0
    # Failures older than this stay in Runs but leave the overview; 0 keeps them all.
    overview_failure_days: int = 30
    # Worker claim waits and change wake-up (seconds unless named otherwise).
    worker_claim_wait_max_seconds: float = 25.0
    worker_claim_max_waiters: int = 64
    worker_last_seen_refresh_seconds: float = 10.0
    work_watch_interval_seconds: float = 0.1
    relay_result_fallback_poll_seconds: float = 0.5
    # Corrections made by an assistant: the longest answer (text and picture together) and the longest
    # text of one answer, in characters, and how long the links to pictures work.
    correction_answer_max_chars: int = 140_000
    correction_text_max_chars: int = 25_000
    correction_link_seconds: int = 3600
    # Sign-in: the ceiling for one account over all addresses together, and the notice for a new address.
    login_rate_limit_per_account_total: int = 60
    sign_in_notice_enabled: bool = True
    sign_in_address_memory_days: int = 90
    # AI apps that registered themselves: how many may exist, and when a never-connected one is removed.
    mcp_max_registered_apps: int = 1000
    mcp_unused_app_days: int = 7
    # Data from outside: the largest picture that is decoded and the largest answer read from a social platform.
    image_max_pixels: int = 40_000_000
    social_response_max_bytes: int = 10_000_000

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"


def get_settings() -> Settings:
    global _OPEN_POLICY_WARNED
    environment = os.getenv("LYNEWRIGHT_ENV", "development").strip() or "development"
    install_policy = os.getenv("LYNEWRIGHT_INSTALL_POLICY", "confirm").strip().lower() or "confirm"
    if install_policy not in {"catalogue-only", "confirm", "open"}:
        raise RuntimeError(
            "LYNEWRIGHT_INSTALL_POLICY must be one of: catalogue-only, confirm, open."
        )
    if install_policy == "open" and not _OPEN_POLICY_WARNED:
        logging.getLogger("lynewright.install_policy").warning(
            "LYNEWRIGHT_INSTALL_POLICY=open disables outside-install confirmation; this is for development only."
        )
        _OPEN_POLICY_WARNED = True
    database_path = Path(os.getenv(
        "LYNEWRIGHT_DB_PATH", str(BACKEND_DIR / "data" / "lynewright.sqlite3"),
    ))
    packages_dir = Path(os.getenv("LYNEWRIGHT_PACKAGES_DIR", str(database_path.parent / "packages"))).expanduser()
    if not packages_dir.is_absolute():
        raise RuntimeError("LYNEWRIGHT_PACKAGES_DIR must be an absolute path.")
    origins = _split_csv(os.getenv("LYNEWRIGHT_CORS_ORIGINS", "*")) or ["*"]
    if environment.lower() == "production" and "*" in origins:
        raise RuntimeError("LYNEWRIGHT_CORS_ORIGINS='*' is not allowed in production.")
    return Settings(
        environment=environment,
        database_path=database_path,
        packages_dir=packages_dir,
        packages_host_dir=os.getenv("LYNEWRIGHT_PACKAGES_HOST_DIR", "").strip(),
        cors_origins=origins,
        admin_token=os.getenv("LYNEWRIGHT_ADMIN_TOKEN", "").strip(),
        bootstrap_admin_email=os.getenv("LYNEWRIGHT_BOOTSTRAP_EMAIL", "").strip(),
        bootstrap_admin_password=os.getenv("LYNEWRIGHT_BOOTSTRAP_PASSWORD", ""),
        session_ttl_hours=_integer("LYNEWRIGHT_SESSION_TTL_HOURS", 720, minimum=1),
        login_rate_limit_per_ip=_integer("LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_IP", 30, minimum=1),
        login_rate_limit_per_account=_integer("LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_ACCOUNT", 10, minimum=1),
        public_url=os.getenv("LYNEWRIGHT_PUBLIC_URL", "http://127.0.0.1:8000").strip(),
        redis_url=os.getenv("LYNEWRIGHT_REDIS_URL", "").strip(),
        worker_count=_integer("LYNEWRIGHT_WORKER_COUNT", 1, minimum=1),
        rate_limit_max_keys=_integer("LYNEWRIGHT_RATE_LIMIT_MAX_KEYS", 10000, minimum=100),
        ai_allow_private_base_url=_boolean("LYNEWRIGHT_AI_ALLOW_PRIVATE_BASE_URL", False),
        disable_background_schedulers=_boolean("LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS", False),
        runtime_worker_enabled=_boolean("LYNEWRIGHT_RUNTIME_WORKER_ENABLED", True),
        runtime_worker_mode=os.getenv("LYNEWRIGHT_RUNTIME_WORKER_MODE", "embedded").strip() or "embedded",
        runtime_worker_poll_seconds=_number("LYNEWRIGHT_RUNTIME_WORKER_POLL_SECONDS", 1.0, minimum=0.1),
        runtime_worker_idle_poll_max_seconds=_number("LYNEWRIGHT_RUNTIME_WORKER_IDLE_POLL_MAX_SECONDS", 5.0, minimum=0.1),
        runtime_worker_idle_poll_multiplier=_number("LYNEWRIGHT_RUNTIME_WORKER_IDLE_POLL_MULTIPLIER", 2.0, minimum=1.0),
        runtime_job_lease_seconds=_integer("LYNEWRIGHT_RUNTIME_JOB_LEASE_SECONDS", 60, minimum=1),
        runtime_worker_heartbeat_seconds=_integer("LYNEWRIGHT_RUNTIME_WORKER_HEARTBEAT_SECONDS", 10, minimum=1),
        runtime_completed_job_retention_days=_integer("LYNEWRIGHT_RUNTIME_COMPLETED_JOB_RETENTION_DAYS", 14, minimum=1),
        runtime_cancelled_job_retention_days=_integer("LYNEWRIGHT_RUNTIME_CANCELLED_JOB_RETENTION_DAYS", 7, minimum=1),
        runtime_failed_job_retention_days=_integer("LYNEWRIGHT_RUNTIME_FAILED_JOB_RETENTION_DAYS", 30, minimum=1),
        runtime_worker_retention_days=_integer("LYNEWRIGHT_RUNTIME_WORKER_RETENTION_DAYS", 14, minimum=1),
        runtime_recovery_interval_seconds=_integer("LYNEWRIGHT_RUNTIME_RECOVERY_INTERVAL_SECONDS", 30, minimum=1),
        runtime_worker_error_backoff_initial_seconds=_number("LYNEWRIGHT_RUNTIME_WORKER_ERROR_BACKOFF_INITIAL_SECONDS", 1.0, minimum=0.1),
        runtime_worker_error_backoff_max_seconds=_number("LYNEWRIGHT_RUNTIME_WORKER_ERROR_BACKOFF_MAX_SECONDS", 30.0, minimum=1.0),
        runtime_worker_restart_backoff_initial_seconds=_number("LYNEWRIGHT_RUNTIME_WORKER_RESTART_BACKOFF_INITIAL_SECONDS", 1.0, minimum=0.1),
        runtime_worker_restart_backoff_max_seconds=_number("LYNEWRIGHT_RUNTIME_WORKER_RESTART_BACKOFF_MAX_SECONDS", 30.0, minimum=1.0),
        runtime_worker_stable_period_seconds=_integer("LYNEWRIGHT_RUNTIME_WORKER_STABLE_PERIOD_SECONDS", 60, minimum=1),
        runtime_worker_max_restarts_per_hour=_integer("LYNEWRIGHT_RUNTIME_WORKER_MAX_RESTARTS_PER_HOUR", 10, minimum=1),
        runtime_supervisor_max_restarts_per_hour=_integer("LYNEWRIGHT_RUNTIME_SUPERVISOR_MAX_RESTARTS_PER_HOUR", 10, minimum=1),
        runtime_supervisor_generation_health_enabled=_boolean("LYNEWRIGHT_RUNTIME_SUPERVISOR_GENERATION_HEALTH_ENABLED", True),
        runtime_supervisor_task_watcher_enabled=_boolean("LYNEWRIGHT_RUNTIME_SUPERVISOR_TASK_WATCHER_ENABLED", True),
        runtime_instance_health_enabled=_boolean("LYNEWRIGHT_RUNTIME_INSTANCE_HEALTH_ENABLED", True),
        runtime_worker_health_coalescing_enabled=_boolean("LYNEWRIGHT_RUNTIME_WORKER_HEALTH_COALESCING_ENABLED", True),
        runtime_worker_shutdown_timeout_seconds=_integer("LYNEWRIGHT_RUNTIME_WORKER_SHUTDOWN_TIMEOUT_SECONDS", 10, minimum=1),
        operator_automation_enabled=_boolean("LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED", True),
        operator_automation_tick_seconds=_number("LYNEWRIGHT_OPERATOR_AUTOMATION_TICK_SECONDS", 15.0, minimum=5.0),
        operator_automation_reservation_grace_seconds=_number("LYNEWRIGHT_OPERATOR_AUTOMATION_RESERVATION_GRACE_SECONDS", 120.0, minimum=10.0),
        background_loop_restart_backoff_initial_seconds=_number("LYNEWRIGHT_BACKGROUND_LOOP_RESTART_BACKOFF_INITIAL_SECONDS", 1.0, minimum=0.1),
        background_loop_restart_backoff_max_seconds=_number("LYNEWRIGHT_BACKGROUND_LOOP_RESTART_BACKOFF_MAX_SECONDS", 60.0, minimum=1.0),
        background_loop_stale_after_ticks=_number("LYNEWRIGHT_BACKGROUND_LOOP_STALE_AFTER_TICKS", 8.0, minimum=2.0),
        operator_dispatch_enabled=_boolean("LYNEWRIGHT_OPERATOR_DISPATCH_ENABLED", True),
        operator_objectives_per_tick=_integer("LYNEWRIGHT_OPERATOR_OBJECTIVES_PER_TICK", 4, minimum=1),
        operator_interactions_per_tick=_integer("LYNEWRIGHT_OPERATOR_INTERACTIONS_PER_TICK", 4, minimum=1),
        operator_max_tenants_per_tick=_integer("LYNEWRIGHT_OPERATOR_MAX_TENANTS_PER_TICK", 100, minimum=1),
        interaction_link_token_ttl_seconds=_integer("LYNEWRIGHT_INTERACTION_LINK_TOKEN_TTL_SECONDS", 3600, minimum=60),
        interaction_action_ttl_seconds=_integer("LYNEWRIGHT_INTERACTION_ACTION_TTL_SECONDS", 900, minimum=60),
        interaction_webhook_max_body_bytes=_integer("LYNEWRIGHT_INTERACTION_WEBHOOK_MAX_BODY_BYTES", 262144, minimum=1024),
        media_upload_https_max_bytes=_integer("LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_MAX_BYTES", 100_000_000, minimum=1),
        media_upload_project_quota_bytes=_integer("LYNEWRIGHT_MEDIA_UPLOAD_PROJECT_QUOTA_BYTES", 64_000_000, minimum=1),
        media_upload_tenant_quota_bytes=_integer("LYNEWRIGHT_MEDIA_UPLOAD_TENANT_QUOTA_BYTES", 256_000_000, minimum=1),
        media_upload_grant_ttl_seconds=_integer("LYNEWRIGHT_MEDIA_UPLOAD_GRANT_TTL_SECONDS", 900, minimum=1),
        media_upload_https_sessions_per_project=_integer("LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_SESSIONS_PER_PROJECT", 8, minimum=1),
        media_upload_https_idle_seconds=_integer("LYNEWRIGHT_MEDIA_UPLOAD_HTTPS_IDLE_SECONDS", 3600, minimum=60),
        media_upload_min_free_bytes=_integer("LYNEWRIGHT_MEDIA_UPLOAD_MIN_FREE_BYTES", 100_000_000, minimum=0),
        telegram_enabled=_boolean("LYNEWRIGHT_TELEGRAM_ENABLED", True),
        telegram_api_base_url=os.getenv("LYNEWRIGHT_TELEGRAM_API_BASE_URL", "https://api.telegram.org").strip(),
        application_version=os.getenv("LYNEWRIGHT_APPLICATION_VERSION", "development").strip() or "development",
        feature_flags={},
        catalogue_url=os.getenv("LYNEWRIGHT_CATALOGUE_URL", "").strip(),
        catalogue_keys=_split_csv(os.getenv("LYNEWRIGHT_CATALOGUE_KEYS", "")),
        catalogue_internal_endpoint_ref=os.getenv("LYNEWRIGHT_CATALOGUE_INTERNAL_ENDPOINT_REF", "").strip(),
        catalogue_allow_dev_key=_boolean("LYNEWRIGHT_CATALOGUE_ALLOW_DEV_KEY", False),
        catalogue_file_max_bytes=min(_integer("LYNEWRIGHT_CATALOGUE_FILE_MAX_BYTES", 1_048_576, minimum=1), 1_048_576),
        catalogue_wheel_max_bytes=min(_integer("LYNEWRIGHT_CATALOGUE_WHEEL_MAX_BYTES", 100 * 1024 * 1024, minimum=1), 100 * 1024 * 1024),
        install_policy=install_policy,
        users_create_workspaces=_boolean("LYNEWRIGHT_USERS_CREATE_WORKSPACES"),
        line_poll_interval_seconds=_number("LYNEWRIGHT_LINE_POLL_INTERVAL_SECONDS", 2.0),
        line_poll_interval_max_seconds=_number("LYNEWRIGHT_LINE_POLL_INTERVAL_MAX_SECONDS", 30.0),
        line_poll_interval_multiplier=_number("LYNEWRIGHT_LINE_POLL_INTERVAL_MULTIPLIER", 1.5, minimum=1.0),
        line_async_max_wait_seconds=_number("LYNEWRIGHT_LINE_ASYNC_MAX_WAIT_SECONDS", 21600.0),
        line_busy_recheck_seconds=_number("LYNEWRIGHT_LINE_BUSY_RECHECK_SECONDS", 20.0, minimum=1.0),
        line_busy_max_wait_seconds=_number("LYNEWRIGHT_LINE_BUSY_MAX_WAIT_SECONDS", 7200.0),
        line_auto_retry_delays_seconds=_numbers(
            "LYNEWRIGHT_LINE_AUTO_RETRY_DELAYS_SECONDS", (60.0, 600.0, 1800.0, 3600.0)),
        line_auto_retry_max_seconds=_number("LYNEWRIGHT_LINE_AUTO_RETRY_MAX_SECONDS", 10800.0),
        line_gate_remind_after_seconds=_number("LYNEWRIGHT_LINE_GATE_REMIND_AFTER_SECONDS", 21600.0),
        line_gate_remind_limit=_integer("LYNEWRIGHT_LINE_GATE_REMIND_LIMIT", 1),
        line_gate_remind_before_expiry_seconds=min(
            _number("LYNEWRIGHT_LINE_GATE_REMIND_BEFORE_EXPIRY_MINUTES", 60.0), 7 * 24 * 60.0) * 60.0,
        line_ask_publish_platforms=_boolean("LYNEWRIGHT_LINE_ASK_PUBLISH_PLATFORMS", True),
        line_gate_expires_after_seconds=_number("LYNEWRIGHT_LINE_GATE_EXPIRES_AFTER_SECONDS", 0.0),
        line_gate_delivery_grace_seconds=_number("LYNEWRIGHT_LINE_GATE_DELIVERY_GRACE_SECONDS", 120.0),
        line_gate_delivery_retry_limit=_integer("LYNEWRIGHT_LINE_GATE_DELIVERY_RETRY_LIMIT", 12),
        line_gate_delivery_retry_initial_seconds=_number("LYNEWRIGHT_LINE_GATE_DELIVERY_RETRY_INITIAL_SECONDS", 60.0),
        line_gate_delivery_retry_max_seconds=_number("LYNEWRIGHT_LINE_GATE_DELIVERY_RETRY_MAX_SECONDS", 900.0),
        line_gate_delivery_retry_multiplier=_number("LYNEWRIGHT_LINE_GATE_DELIVERY_RETRY_MULTIPLIER", 2.0, minimum=1.0),
        line_gate_fail_when_undelivered=_boolean("LYNEWRIGHT_LINE_GATE_FAIL_WHEN_UNDELIVERED", True),
        line_gate_sweep_limit=_integer("LYNEWRIGHT_LINE_GATE_SWEEP_LIMIT", 200, minimum=1),
        failure_message_max_age_seconds=min(
            _number("LYNEWRIGHT_FAILURE_MESSAGE_MAX_AGE_SECONDS", 86400.0), 7 * 86400.0),
        health_failure_window_hours=min(
            _number("LYNEWRIGHT_HEALTH_FAILURE_WINDOW_HOURS", 24.0, minimum=1.0), 90 * 24.0),
        overview_failure_days=min(_integer("LYNEWRIGHT_OVERVIEW_FAILURE_DAYS", 30), 3650),
        worker_claim_wait_max_seconds=_number("LYNEWRIGHT_WORKER_CLAIM_WAIT_MAX_SECONDS", 25.0, minimum=0.0),
        worker_claim_max_waiters=_integer("LYNEWRIGHT_WORKER_CLAIM_MAX_WAITERS", 64, minimum=0),
        worker_last_seen_refresh_seconds=_number("LYNEWRIGHT_WORKER_LAST_SEEN_REFRESH_SECONDS", 10.0, minimum=0.0),
        work_watch_interval_seconds=_number("LYNEWRIGHT_WORK_WATCH_INTERVAL_SECONDS", 0.1, minimum=0.02),
        relay_result_fallback_poll_seconds=_number("LYNEWRIGHT_RELAY_RESULT_FALLBACK_POLL_SECONDS", 0.5, minimum=0.05),
        correction_answer_max_chars=_integer("LYNEWRIGHT_CORRECTION_ANSWER_MAX_CHARS", 140_000, minimum=10_000),
        correction_text_max_chars=_integer("LYNEWRIGHT_CORRECTION_TEXT_MAX_CHARS", 25_000, minimum=8_000),
        correction_link_seconds=_integer("LYNEWRIGHT_CORRECTION_LINK_SECONDS", 3600, minimum=60),
        login_rate_limit_per_account_total=_integer("LYNEWRIGHT_LOGIN_RATE_LIMIT_PER_ACCOUNT_TOTAL", 60, minimum=1),
        sign_in_notice_enabled=_boolean("LYNEWRIGHT_SIGN_IN_NOTICE_ENABLED", True),
        sign_in_address_memory_days=min(_integer("LYNEWRIGHT_SIGN_IN_ADDRESS_MEMORY_DAYS", 90, minimum=1), 3650),
        mcp_max_registered_apps=min(_integer("LYNEWRIGHT_MCP_MAX_REGISTERED_APPS", 1000, minimum=10), 100_000),
        mcp_unused_app_days=min(_integer("LYNEWRIGHT_MCP_UNUSED_APP_DAYS", 7, minimum=1), 365),
        image_max_pixels=min(_integer("LYNEWRIGHT_IMAGE_MAX_PIXELS", 40_000_000, minimum=1_000_000), 100_000_000),
        social_response_max_bytes=min(
            _integer("LYNEWRIGHT_SOCIAL_RESPONSE_MAX_BYTES", 10_000_000, minimum=65_536), 100_000_000,
        ),
    )


def feature_enabled(name: str) -> bool:
    return bool(get_settings().feature_flags.get(name))
