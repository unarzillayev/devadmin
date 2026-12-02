from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.requests import Request

    from devadmin.adapters.base import Adapter


@dataclass
class AdminConfig:
    adapter: "Adapter"
    user_model: str
    login_field: str
    password_field: str
    verify_password: Callable[[str, str], bool]
    secret_key: str
    access_flag: str = "is_superuser"
    title: str = "devadmin"
    allowed_ips: list[str] = field(default_factory=list)
    client_ip: "Callable[[Request], str] | None" = None
    login_rate_limiter: "Callable[[Request, str], Awaitable[bool]] | None" = None
    admin_modules: list[str] = field(default_factory=list)
    read_only_models: list[str] = field(default_factory=list)
    exclude_models: list[str] = field(default_factory=list)
    groups: dict[str, list[str]] | None = None
    sensitive_patterns: tuple[str, ...] = ("password", "secret", "token", "hash")
    session_seconds: int = 28800
    secure_cookies: bool = True
    exact_count_threshold: int = 100_000
    max_cascade_rows: int = 1000
    startup: Callable[[], Awaitable[None]] | None = None
    shutdown: Callable[[], Awaitable[None]] | None = None
    max_export_rows: int = 100_000
    timezone: str = "UTC"
