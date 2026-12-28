import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    tool_timeout_seconds: float
    retry_max_attempts: int
    retry_base_delay_seconds: float
    retry_max_delay_seconds: float
    rate_limit_per_minute: int
    rate_limit_window_seconds: float
    lease_margin_seconds: float = 2.5
    sweep_interval_seconds: float = 1.0


def load_settings() -> Settings:
    settings = Settings(
        database_url=os.environ["DATABASE_URL"],
        tool_timeout_seconds=float(os.environ.get("TOOL_TIMEOUT_SECONDS", "5")),
        # Attempts in total, so 3 means the first try plus two retries.
        retry_max_attempts=int(os.environ.get("RETRY_MAX_ATTEMPTS", "3")),
        retry_base_delay_seconds=float(os.environ.get("RETRY_BASE_DELAY_SECONDS", "0.25")),
        retry_max_delay_seconds=float(os.environ.get("RETRY_MAX_DELAY_SECONDS", "5")),
        rate_limit_per_minute=int(os.environ.get("RATE_LIMIT_PER_MINUTE", "10")),
        # 60 in normal use. The tests shorten it so they don't have to wait a minute.
        rate_limit_window_seconds=float(os.environ.get("RATE_LIMIT_WINDOW_SECONDS", "60")),
        # A call's lease lasts this much longer than the attempt or wait it covers.
        lease_margin_seconds=float(os.environ.get("LEASE_MARGIN_SECONDS", "2.5")),
        # How often the gateway looks for running calls whose lease has expired.
        sweep_interval_seconds=float(os.environ.get("SWEEP_INTERVAL_SECONDS", "1")),
    )
    if settings.lease_margin_seconds <= 0 or settings.sweep_interval_seconds <= 0:
        raise ValueError("LEASE_MARGIN_SECONDS and SWEEP_INTERVAL_SECONDS must be greater than 0")
    # A limit of 0 would make the limiter admit every call, so refuse to start with one.
    if settings.rate_limit_per_minute < 1:
        raise ValueError("RATE_LIMIT_PER_MINUTE must be at least 1")
    if settings.rate_limit_window_seconds <= 0:
        raise ValueError("RATE_LIMIT_WINDOW_SECONDS must be greater than 0")
    if settings.retry_max_attempts < 1:
        raise ValueError("RETRY_MAX_ATTEMPTS must be at least 1")
    if settings.retry_base_delay_seconds < 0 or settings.retry_max_delay_seconds < 0:
        raise ValueError("retry delays must not be negative")
    return settings
