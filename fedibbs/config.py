"""Runtime configuration.

Settings come from a `config.toml` file in the directory you start fedibbs from
(see `config.example.toml`). Use FEDIBBS_CONFIG to point at a different file.
Each setting can also be given as an environment variable, which wins over the file:

key in config.toml   environment variable    meaning
base_url             FEDIBBS_BASE_URL        Public URL of this instance, e.g. https://forum.example.com
db                   FEDIBBS_DB              SQLite file path (default: fedibbs.db)
secret               FEDIBBS_SECRET          Secret used to sign session cookies (required in production)
name                 FEDIBBS_NAME            Human-readable instance name
open_signups         FEDIBBS_OPEN_SIGNUPS    true (default) or false
allow_private        FEDIBBS_ALLOW_PRIVATE   true to allow fetching/delivering to private/loopback addresses
                                             (needed for local multi-instance testing; keep false in production)
delivery             FEDIBBS_DELIVERY        true (default) to run the background delivery worker
host                 FEDIBBS_HOST            Address `serve` listens on (default 127.0.0.1; 0.0.0.0 = all interfaces)
port                 FEDIBBS_PORT            Port `serve` listens on (default 8000)
proxy_headers        FEDIBBS_PROXY_HEADERS   true to trust X-Forwarded-* from a reverse proxy
captcha              FEDIBBS_CAPTCHA         true (default) to require an image captcha on sign-up
"""

from __future__ import annotations

import os
import secrets
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

CONFIG_PATH = Path(os.environ.get("FEDIBBS_CONFIG", "config.toml"))


def _load_file() -> dict:
    try:
        with CONFIG_PATH.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"fedibbs: cannot read {CONFIG_PATH}: {e}") from None


_file = _load_file()


def _get(key: str, default=None):
    env = os.environ.get("FEDIBBS_" + key.upper())
    if env is not None and env != "":
        return env
    return _file.get(key, default)


def _flag(key: str, default: bool) -> bool:
    value = _get(key, default)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    base_url: str = field(default_factory=lambda: str(_get("base_url", "http://localhost:8000")).rstrip("/"))
    db_path: str = field(default_factory=lambda: str(_get("db", "fedibbs.db")))
    secret: str = field(default_factory=lambda: str(_get("secret") or secrets.token_hex(32)))
    instance_name: str = field(default_factory=lambda: str(_get("name", "fedibbs")))
    open_signups: bool = field(default_factory=lambda: _flag("open_signups", True))
    allow_private: bool = field(default_factory=lambda: _flag("allow_private", False))
    run_delivery: bool = field(default_factory=lambda: _flag("delivery", True))
    host: str = field(default_factory=lambda: str(_get("host", "127.0.0.1")))
    port: int = field(default_factory=lambda: int(_get("port", 8000)))
    proxy_headers: bool = field(default_factory=lambda: _flag("proxy_headers", False))
    captcha: bool = field(default_factory=lambda: _flag("captcha", True))

    @property
    def domain(self) -> str:
        """Host (with port, if non-default) used in handles: user@domain."""
        return urlsplit(self.base_url).netloc

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")


settings = Settings()
