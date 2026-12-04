"""Runtime configuration, read from environment variables.

FEDIBBS_BASE_URL       Public URL of this instance, e.g. https://forum.example.com
FEDIBBS_DB             SQLite file path (default: fedibbs.db)
FEDIBBS_SECRET         Secret used to sign session cookies (required in production)
FEDIBBS_NAME           Human-readable instance name
FEDIBBS_OPEN_SIGNUPS   "1" (default) or "0"
FEDIBBS_ALLOW_PRIVATE  "1" to allow fetching/delivering to private/loopback addresses
                       (needed for local multi-instance testing; keep "0" in production)
FEDIBBS_DELIVERY       "1" (default) to run the background delivery worker
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from urllib.parse import urlsplit


def _flag(name: str, default: str) -> bool:
    return os.environ.get(name, default).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    base_url: str = field(default_factory=lambda: os.environ.get("FEDIBBS_BASE_URL", "http://localhost:8000").rstrip("/"))
    db_path: str = field(default_factory=lambda: os.environ.get("FEDIBBS_DB", "fedibbs.db"))
    secret: str = field(default_factory=lambda: os.environ.get("FEDIBBS_SECRET") or secrets.token_hex(32))
    instance_name: str = field(default_factory=lambda: os.environ.get("FEDIBBS_NAME", "fedibbs"))
    open_signups: bool = field(default_factory=lambda: _flag("FEDIBBS_OPEN_SIGNUPS", "1"))
    allow_private: bool = field(default_factory=lambda: _flag("FEDIBBS_ALLOW_PRIVATE", "0"))
    run_delivery: bool = field(default_factory=lambda: _flag("FEDIBBS_DELIVERY", "1"))

    @property
    def domain(self) -> str:
        """Host (with port, if non-default) used in handles: user@domain."""
        return urlsplit(self.base_url).netloc

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")


settings = Settings()
