"""Runtime configuration.

Settings come from a `config.toml` file in the directory you start fedibbs from
(see `config.example.toml`). Use FEDIBBS_CONFIG to point at a different file.
Each setting can also be given as an environment variable, FEDIBBS_<KEY IN CAPITALS>,
which wins over the file.

Every setting is described once, in OPTIONS below. Settings marked `live` can be
changed from the admin panel (/admin/settings): the change is written back to
config.toml, keeping the file's other lines and comments, and applies at once.
The rest (addresses, database, secret, ...) need an edit of config.toml and a restart.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .i18n import languages
from .themes import THEMES

CONFIG_PATH = Path(os.environ.get("FEDIBBS_CONFIG", "config.toml"))
UNLIMITED_LOGIN_SECONDS = 10 * 365 * 24 * 3600   # "until you log out"; renewed on every visit


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Option:
    key: str                 # name in config.toml
    attr: str                # attribute on `settings`
    kind: str                # str | url | bool | int | mb | extensions | words | choice | colour
    default: Any
    label: str
    help: str = ""
    group: str = "Server"
    live: bool = False       # editable in the admin panel, applies without a restart
    low: int | float | None = None
    high: int | float | None = None
    secret: bool = False     # never shown
    choices: tuple = ()      # kind "choice": (value, label) pairs

    @property
    def env_name(self) -> str:
        return "FEDIBBS_" + self.key.upper()

    def from_env(self) -> bool:
        return bool(os.environ.get(self.env_name))

    def parse(self, value: Any) -> Any:
        """Turn a value from the file, the environment or a form into the setting's value.
        Raises ConfigError with a message meant for people."""
        if self.kind == "bool":
            if isinstance(value, bool):
                return value
            text = str(value).strip().lower()
            if text in ("1", "true", "yes", "on"):
                return True
            if text in ("0", "false", "no", "off", ""):
                return False
            raise ConfigError(f"{self.key} must be true or false.")
        if self.kind in ("int", "mb"):
            try:
                number = int(value) if self.kind == "int" else float(value)
            except (TypeError, ValueError):
                what = "a whole number" if self.kind == "int" else "a number of megabytes"
                raise ConfigError(f"{self.key} must be {what}, not {value!r}.") from None
            if number != number:  # NaN
                raise ConfigError(f"{self.key} must be a number.")
            if self.low is not None:
                number = max(number, self.low)
            if self.high is not None:
                number = min(number, self.high)
            if self.kind == "mb" and number == int(number):
                number = int(number)
            return number
        if self.kind == "extensions":
            if isinstance(value, str):
                value = value.split(",")
            if not isinstance(value, list):
                raise ConfigError(f'{self.key} must be a list of file extensions, like ["jpg", "png"].')
            exts = [str(v).strip().lower().lstrip(".") for v in value]
            bad = [e for e in exts if e and not re.fullmatch(r"[a-z0-9]{1,10}", e)]
            if bad:
                raise ConfigError(f"{self.key}: {bad[0]!r} isn't a file extension.")
            return list(dict.fromkeys(e for e in exts if e))
        if self.kind == "words":
            if isinstance(value, str):
                value = value.splitlines()
            if not isinstance(value, list):
                raise ConfigError(f'{self.key} must be a list of words, like ["spam", "buy now"].')
            words = [" ".join(str(v).split()).lower() for v in value]
            bad = [w for w in words if len(w) > 100 or w.strip("*") == "" and w]
            if bad:
                raise ConfigError(f"{self.key}: {bad[0][:40]!r} isn't a usable word or phrase.")
            return list(dict.fromkeys(w for w in words if w))
        text = str(value).strip()
        if self.kind == "colour":
            from .themes import valid_accent
            colour = valid_accent(text)
            if colour is None:
                raise ConfigError(f"{self.key} must be a colour like #e2653f.")
            return colour
        if self.kind == "choice":
            if text not in (v for v, _ in self.choices):
                raise ConfigError(f"{self.key} must be one of: {', '.join(v for v, _ in self.choices)}.")
            return text
        if self.kind == "url":
            text = text.rstrip("/")
            if not re.fullmatch(r"https?://[^/\s]+", text):
                raise ConfigError(f"{self.key} must be an address like https://forum.example.com.")
        if self.kind == "str" and self.high is not None and len(text) > self.high:
            raise ConfigError(f"{self.key} can be at most {self.high} characters.")
        return text

    def to_toml(self, value: Any) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return repr(value)
        if isinstance(value, list):
            return "[" + ", ".join(json.dumps(str(v)) for v in value) + "]"
        return json.dumps(str(value))   # a TOML basic string

    def display(self, value: Any) -> str:
        """The value as typed into a form field."""
        if isinstance(value, list):
            return ("\n" if self.kind == "words" else ", ").join(value)
        if self.kind == "colour" and value:
            return "#" + str(value)
        return "" if value is None else str(value)


OPTIONS: list[Option] = [
    # -- the site (editable in the admin panel) --
    Option("name", "instance_name", "str", "fedibbs", "Site name", "Shown in the header and page titles.",
           group="Site", live=True, high=100),
    Option("open_signups", "open_signups", "bool", True, "Open sign-ups",
           "Anyone can create an account. Turn off to close registration.", group="Site", live=True),
    Option("captcha", "captcha", "bool", True, "Sign-up captcha",
           "New accounts must type the characters from an image (stops most bots).", group="Site", live=True),
    Option("default_theme", "default_theme", "choice", "auto", "Default theme",
           "What visitors see until they pick a theme of their own. Automatic follows their device's light or dark setting.",
           group="Site", live=True, choices=tuple((k, name) for k, name, _ in THEMES)),
    Option("language", "default_language", "choice", "en", "Default language",
           "For visitors whose browser asks for a language there's no translation for. Everyone can pick another.",
           group="Site", live=True, choices=tuple(languages().items())),
    Option("accent", "site_accent", "colour", "e2653f", "Accent colour",
           "Links, buttons and highlights in the Automatic, Light and Dark themes, and the logo and the browser-tab "
           "icon. It's darkened or lightened where needed so links stay readable. Readers can still pick their own.",
           group="Site", live=True),
    Option("subforum_css", "subforum_css", "bool", True, "Subforums can have their own CSS",
           "Moderators can restyle their subforum's pages (below the site's header). It can't load anything from "
           "elsewhere. Off: every subforum looks like the rest of the site; what they wrote is kept.",
           group="Site", live=True),
    Option("login_days", "login_days", "int", 0, "Stay logged in for (days)",
           "0 = until the person logs out. Otherwise they're logged out this many days after their last visit.",
           group="Site", live=True, low=0, high=3650),
    Option("discovery", "discovery", "bool", True, "Crawl the network for the discover page",
           "Now and then, ask the servers this one federates with what software they run and which forums "
           "they host, for /discover. Off: the page lists only what's already here.", group="Site", live=True),
    Option("peer_approval", "peer_approval", "bool", True, "Approve servers shared by other fedibbs servers",
           "fedibbs servers pass on the servers they know. On: each new one waits in Admin › Network directory "
           "until an admin approves it. Off: they're added and crawled straight away.", group="Site", live=True),
    Option("guest_page_views", "guest_page_views", "int", 60, "Page views a minute for visitors who aren't logged in",
           "Counted per network (an IPv4 /24 or IPv6 /64), to slow scrapers; past it they're asked to wait "
           "a moment. Logged-in members, federation, images and feeds aren't counted. 0 turns it off. "
           "Behind a reverse proxy this needs proxy_headers.", group="Site", live=True, low=0, high=100000),
    # -- posting --
    Option("upload_types", "upload_types", "extensions", ["jpg", "jpeg", "png", "gif", "webp"],
           "Attachment file types", "Comma-separated extensions, e.g. jpg, png, pdf. Leave empty to turn "
           "attachments off. Non-image types are offered as downloads only.", group="Posting", live=True),
    Option("upload_max_mb", "upload_max_mb", "mb", 2, "Largest upload (MB)",
           "Per file, for attachments and avatars. 0 turns both off. A post's files arrive in one request, so "
           "behind nginx set client_max_body_size to this × attachments per post, plus 1 MB.",
           group="Posting", live=True, low=0, high=100),
    Option("max_attachments", "max_attachments", "int", 4, "Attachments per post",
           "How many files a thread or reply can have. Lemmy shows only the first.",
           group="Posting", live=True, low=1, high=10),
    Option("signature_max_length", "signature_max_length", "int", 500, "Longest signature (characters)",
           "0 turns signatures off and hides existing ones.", group="Posting", live=True, low=0, high=5000),
    Option("edit_history_public", "edit_history_public", "bool", False, "Anyone can see edit history",
           "Off: earlier versions of an edited post are shown only to its author, moderators and admins.",
           group="Posting", live=True),
    Option("link_previews", "link_previews", "bool", True, "Link previews",
           "Show a card with the title, description and image of the first link in a post. The server fetches "
           "the page (and shrinks and keeps a copy of its image), so readers' browsers never contact the "
           "linked site.", group="Posting", live=True),
    # -- moderation --
    Option("blocked_words", "blocked_words", "words", [], "Blocked words",
           "One word or phrase per line. Posts containing one are refused. Matches whole words, ignoring case; "
           "end with * to match the start of a word (spam* matches spammer). Moderators are exempt.",
           group="Moderation", live=True),
    Option("held_words", "held_words", "words", [], "Words that hold a post for approval",
           "Same format. New threads and replies containing one wait in the reports queue until a moderator "
           "approves them; an edit that adds one is reported there instead.", group="Moderation", live=True),
    Option("new_account_held_posts", "new_account_held_posts", "int", 0, "Hold a new account's first posts",
           "This many of each new account's first posts wait for a moderator's approval. 0 turns it off.",
           group="Moderation", live=True, low=0, high=50),
    Option("post_interval_seconds", "post_interval_seconds", "int", 0, "Seconds between posts",
           "How long someone must wait after posting before they can post again. 0 turns it off. "
           "Moderators are exempt.", group="Moderation", live=True, low=0, high=3600),
    Option("new_member_posts", "new_member_posts", "int", 5, "Posts before someone stops being a new member",
           "Until this many of their posts are approved, the two limits below apply to someone with an "
           "account here. 0 turns both off.", group="Moderation", live=True, low=0, high=100),
    Option("new_member_max_links", "new_member_max_links", "int", 2, "Links allowed in a new member's post",
           "A new member's post with more links than this waits for a moderator's approval. "
           "0 turns it off.", group="Moderation", live=True, low=0, high=100),
    Option("new_member_burst", "new_member_burst", "int", 5, "Posts a new member can make in 10 minutes",
           "Posts beyond this wait for a moderator's approval. 0 turns it off.",
           group="Moderation", live=True, low=0, high=100),
    # -- page sizes --
    Option("threads_per_page", "threads_per_page", "int", 10, "Threads per page", "In a subforum.",
           group="Page sizes", live=True, low=1, high=200),
    Option("posts_per_page", "posts_per_page", "int", 10, "Posts per page",
           "In a thread; the opening post counts as the first on page 1.", group="Page sizes", live=True,
           low=2, high=200),
    Option("profile_posts_per_page", "profile_posts_per_page", "int", 10, "Profile posts per page",
           group="Page sizes", live=True, low=1, high=200),
    Option("messages_per_page", "messages_per_page", "int", 20, "Private messages per page",
           group="Page sizes", live=True, low=1, high=500),
    Option("notifications_per_page", "notifications_per_page", "int", 50, "Notifications per page",
           group="Page sizes", live=True, low=1, high=500),
    # -- server (config.toml + restart) --
    Option("base_url", "base_url", "url", "http://localhost:8000", "Public address",
           "Links and federation IDs are built from it. Use `fedibbs change-url` to move."),
    Option("host", "host", "str", "127.0.0.1", "Listen address"),
    Option("port", "port", "int", 8000, "Port", low=1, high=65535),
    Option("db", "db_path", "str", "fedibbs.db", "Database file"),
    Option("secret", "secret", "str", "", "Cookie secret", secret=True),
    Option("proxy_headers", "proxy_headers", "bool", False, "Trust reverse-proxy headers"),
    Option("allow_private", "allow_private", "bool", False, "Allow private addresses (testing only)"),
    Option("delivery", "run_delivery", "bool", True, "Run the delivery worker"),
]
OPTIONS_BY_KEY = {o.key: o for o in OPTIONS}


def _load_file(path: Path | None = None) -> dict:
    path = path or CONFIG_PATH
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        raise SystemExit(f"fedibbs: cannot read {path}: {e}") from None


def _read(opt: Option, file: dict) -> Any:
    env = os.environ.get(opt.env_name)
    raw = env if env else file.get(opt.key, opt.default)
    try:
        return opt.parse(raw)
    except ConfigError as e:
        source = opt.env_name if env else str(CONFIG_PATH)
        raise SystemExit(f"fedibbs: {source}: {e}") from None


class Settings:
    """Current settings. Read them as attributes: settings.threads_per_page, ..."""

    def __init__(self, file: dict | None = None):
        self.load(_load_file() if file is None else file)

    def load(self, file: dict, live_only: bool = False) -> None:
        for opt in OPTIONS:
            if live_only and not opt.live:
                continue
            setattr(self, opt.attr, _read(opt, file))
        if not live_only and not self.secret:
            self.secret = secrets.token_hex(32)

    @property
    def upload_max_bytes(self) -> int:
        return int(self.upload_max_mb * 1024 * 1024)

    @property
    def uploads_enabled(self) -> bool:
        return bool(self.upload_types) and self.upload_max_bytes > 0

    @property
    def session_max_age(self) -> int:
        return self.login_days * 86400 if self.login_days else UNLIMITED_LOGIN_SECONDS

    @property
    def domain(self) -> str:
        """Host (with port, if non-default) used in handles: user@domain."""
        return urlsplit(self.base_url).netloc

    @property
    def secure_cookies(self) -> bool:
        return self.base_url.startswith("https://")


settings = Settings()


# ---- saving changes from the admin panel ------------------------------------------------

_KEY_LINE = re.compile(r"^(?P<indent>[ \t]*)(?P<key>[A-Za-z0-9_-]+)[ \t]*=[ \t]*(?P<rest>.*)$")
_TABLE_LINE = re.compile(r"^[ \t]*\[")


def _value_end(lines: list[str], i: int, rest: str) -> tuple[int, str]:
    """Where a top-level value starting with `rest` (on line i) ends: (last line index, trailing text)."""
    if rest.startswith(('"""', "'''")):
        raise ConfigError("config.toml uses a multi-line string here; edit that line by hand.")
    if rest.startswith('"'):
        j, escaped = 1, False
        while j < len(rest):
            ch = rest[j]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                return i, rest[j + 1:]
            j += 1
        raise ConfigError("config.toml has an unfinished string.")
    if rest.startswith("'"):
        j = rest.find("'", 1)
        if j < 0:
            raise ConfigError("config.toml has an unfinished string.")
        return i, rest[j + 1:]
    if rest.startswith("["):
        depth, in_str, k, text = 0, None, i, rest
        while True:
            j = 0
            while j < len(text):
                ch = text[j]
                if in_str:
                    if ch == "\\" and in_str == '"':
                        j += 1
                    elif ch == in_str:
                        in_str = None
                elif ch in "\"'":
                    in_str = ch
                elif ch == "#":
                    break
                elif ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                    if depth == 0:
                        return k, text[j + 1:]
                j += 1
            k += 1
            if k >= len(lines):
                raise ConfigError("config.toml has an unfinished list.")
            text = lines[k]
    m = re.match(r"[^#]*?(?=[ \t]*(#|$))", rest)
    return i, rest[m.end():] if m else ""


def updated_text(text: str, changes: dict[str, Any]) -> str:
    """config.toml text with the top-level `changes` (key -> value) set, keeping everything else."""
    lines = text.splitlines()
    remaining = dict(changes)
    out: list[str] = []
    i, in_table = 0, False
    while i < len(lines):
        line = lines[i]
        if _TABLE_LINE.match(line) and not line.lstrip().startswith("#"):
            in_table = True
        m = None if in_table else _KEY_LINE.match(line)
        if m and m.group("key") in remaining:
            key = m.group("key")
            end, tail = _value_end(lines, i, m.group("rest"))
            comment = tail.strip()
            new = f"{m.group('indent')}{key} = {OPTIONS_BY_KEY[key].to_toml(remaining.pop(key))}"
            out.append(new + (f"  {comment}" if comment.startswith("#") else ""))
            i = end + 1
            continue
        out.append(line)
        i += 1
    if remaining:
        added = ["", "# Set from the admin panel"] + \
                [f"{k} = {OPTIONS_BY_KEY[k].to_toml(v)}" for k, v in remaining.items()]
        # Top-level keys must come before any [table].
        first_table = next((n for n, ln in enumerate(out)
                            if _TABLE_LINE.match(ln) and not ln.lstrip().startswith("#")), None)
        if first_table is None:
            out.extend(added)
        else:
            out[first_table:first_table] = added + [""]
    return "\n".join(out) + "\n"


def save_settings(changes: dict[str, Any], path: Path | None = None) -> None:
    """Write live settings to config.toml (atomically) and apply them now.

    `changes` maps config keys to already-parsed values.
    """
    path = path or CONFIG_PATH
    for key in changes:
        opt = OPTIONS_BY_KEY.get(key)
        if opt is None or not opt.live:
            raise ConfigError(f"{key} can't be changed from the admin panel.")
        if opt.from_env():
            raise ConfigError(f"{key} is set by the {opt.env_name} environment variable.")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        text = "# fedibbs configuration (see config.example.toml for every option)\n"
    new_text = updated_text(text, changes)
    try:
        parsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"The change would make config.toml invalid ({e}); nothing was saved.") from None
    for key, value in changes.items():
        if OPTIONS_BY_KEY[key].parse(parsed.get(key)) != value:
            raise ConfigError(f"Couldn't update {key} in config.toml safely; edit it by hand.")
    directory = path.resolve().parent
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".toml", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(new_text)
        os.replace(tmp, path)
    except OSError as e:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
        raise ConfigError(f"Couldn't write {path}: {e.strerror or e}") from None
    settings.load(parsed, live_only=True)
