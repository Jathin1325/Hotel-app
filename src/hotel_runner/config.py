"""Environment-backed runtime configuration for the hotel runner."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv

DEFAULT_BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw.strip())


def _get_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return float(raw.strip())


@dataclass(slots=True)
class RunnerConfig:
    """Validated settings loaded from environment / .env file."""

    api_key: str = ""
    base_url: str = DEFAULT_BASE_URL

    # Strict <= 5 req/sec rate limit (default 5 per 1.05s for clock jitter margin).
    rate_limit_max_requests: int = 5
    rate_limit_window_seconds: float = 1.05
    request_timeout_seconds: float = 15.0
    max_retries: int = 5
    retry_base_delay_seconds: float = 0.5
    retry_max_delay_seconds: float = 15.0

    # Loop cadence & refresh windows
    poll_interval_seconds: float = 0.8
    bookings_refresh_minutes: int = 60
    rooms_refresh_minutes: int = 30
    max_event_pages_per_tick: int = 10

    # Operational policy
    assign_lead_minutes: int = 120
    allow_repair_while_occupied: bool = True
    relocate_on_safety_message: bool = False
    max_cleaners: int = 2
    max_repairers: int = 1
    clean_duration_minutes: int = 30
    repair_duration_minutes: int = 45
    arrival_wait_minutes: int = 30
    clean_sla_minutes: int = 240
    repair_sla_minutes: int = 120
    message_sla_minutes: int = 120
    safety_message_sla_minutes: int = 30

    # Mid-day overrides & local control API
    overrides_path: Path = field(default_factory=lambda: Path("overrides.json"))
    control_host: str = "127.0.0.1"
    control_port: int = 8765
    control_token: Optional[str] = None

    # Observability
    log_dir: Path = field(default_factory=lambda: Path("logs"))
    use_tui: bool = True

    # Optional LLM reply assistant hook
    llm_api_key: Optional[str] = None
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4o-mini"
    llm_timeout_seconds: float = 8.0

    @classmethod
    def from_env(cls, env_file: str | Path | None = None, *, require_api_key: bool = True) -> "RunnerConfig":
        load_dotenv(dotenv_path=env_file, override=False)

        api_key = os.getenv("HOTEL_API_KEY", "").strip()
        if require_api_key and not api_key:
            raise ValueError(
                "Missing HOTEL_API_KEY. Set it in your environment or a local .env file "
                "(see .env.example)."
            )

        llm_key = os.getenv("LLM_API_KEY", "").strip() or os.getenv("OPENAI_API_KEY", "").strip() or None
        control_token = os.getenv("CONTROL_TOKEN", "").strip() or None

        return cls(
            api_key=api_key,
            base_url=os.getenv("HOTEL_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/"),
            rate_limit_max_requests=_get_int("RATE_LIMIT_MAX_REQUESTS", 5),
            rate_limit_window_seconds=_get_float("RATE_LIMIT_WINDOW_SECONDS", 1.05),
            request_timeout_seconds=_get_float("REQUEST_TIMEOUT_SECONDS", 15.0),
            max_retries=_get_int("MAX_RETRIES", 5),
            poll_interval_seconds=_get_float("POLL_INTERVAL_SECONDS", 0.8),
            bookings_refresh_minutes=_get_int("BOOKINGS_REFRESH_MINUTES", 60),
            rooms_refresh_minutes=_get_int("ROOMS_REFRESH_MINUTES", 30),
            assign_lead_minutes=_get_int("ASSIGN_LEAD_MINUTES", 120),
            allow_repair_while_occupied=_get_bool("ALLOW_REPAIR_WHILE_OCCUPIED", True),
            relocate_on_safety_message=_get_bool("RELOCATE_ON_SAFETY_MESSAGE", False),
            overrides_path=Path(os.getenv("OVERRIDES_PATH", "overrides.json")),
            control_host=os.getenv("CONTROL_HOST", "127.0.0.1").strip(),
            control_port=_get_int("CONTROL_PORT", 8765),
            control_token=control_token,
            log_dir=Path(os.getenv("LOG_DIR", "logs")),
            use_tui=_get_bool("USE_TUI", True),
            llm_api_key=llm_key,
            llm_base_url=os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/"),
            llm_model=os.getenv("LLM_MODEL", "gpt-4o-mini").strip(),
            llm_timeout_seconds=_get_float("LLM_TIMEOUT_SECONDS", 8.0),
        )

    def masked_api_key(self) -> str:
        if not self.api_key:
            return "<unset>"
        if len(self.api_key) <= 6:
            return "***"
        return f"{self.api_key[:3]}...{self.api_key[-3:]}"
