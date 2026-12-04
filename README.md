# fedibbs

A forum server that federates over ActivityPub. A server hosts **users** and **subforums**.
Subforums contain **threads**, and threads consist of **posts** by users, either local or from
other servers.

Federation follows the [FEP-1b12](https://codeberg.org/fediverse/fep/src/branch/main/fep/1b12/fep-1b12.md)
"group" model used by Lemmy and Mbin:

| Forum concept | ActivityPub |
|---|---|
| Subforum | `Group` actor (`/f/{name}`, handle `!name@domain`) |
| User | `Person` actor (`/u/{name}`, handle `@name@domain`) |
| Thread | `Page` (`/t/{id}`), addressed to the Group (`audience`) |
| Reply | `Note` (`/p/{id}`) with `inReplyTo` the thread or another reply |
| Distribution | The Group `Announce`s every activity to its followers |

Because of this, people on Lemmy, Mbin and other group-aware servers can follow a fedibbs subforum.
fedibbs users can also follow and post in communities hosted on those servers.

## Features

- Accounts (the first registered user becomes instance admin), profiles, Markdown posts (sanitized)
- Subforums, paginated threads, replies with quoting of the parent post, edit and delete
- Federation:
  - WebFinger and NodeInfo
  - HTTP Signatures for incoming and outgoing requests; GET requests are signed by an instance actor
  - Follow / Accept / Undo
  - Create / Update / Delete
  - Announce relay
  - Backfill of a remote subforum's outbox when you follow it
  - A persistent delivery queue with exponential backoff
- Moderation:
  - Per-subforum moderators: lock/unlock, pin/unpin, delete with reason, ban/unban (optionally
    removing the user's content), "only mods can start threads"
  - Every moderation action federates: `Lock`, `Add`/`Remove` on `featured`, `Delete`, `Block`
  - Instance admins: suspend users, block whole domains (federation stops in both directions),
    grant admin, inspect and retry failed deliveries
  - Public moderation log at `/modlog`
- Safety: CSRF tokens, scrypt password hashes, a strict CSP, SSRF protection on remote fetches,
  inbox size limits, origin checks on fetched objects, activity de-duplication

## Running

Requires Python 3.11+.

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m fedibbs serve --port 8000
```

Open http://localhost:8000 and register. The first account becomes the admin.

### Configuration (environment variables)

| Variable | Default | Meaning |
|---|---|---|
| `FEDIBBS_BASE_URL` | `http://localhost:8000` | Public URL. **Federation requires a real HTTPS domain.** Don't change it after federating. |
| `FEDIBBS_SECRET` | random per start | Cookie-signing secret. **Set it in production**, or every restart logs everyone out. |
| `FEDIBBS_DB` | `fedibbs.db` | SQLite file |
| `FEDIBBS_NAME` | `fedibbs` | Instance name |
| `FEDIBBS_OPEN_SIGNUPS` | `1` | `0` closes registration |
| `FEDIBBS_ALLOW_PRIVATE` | `0` | `1` allows HTTP and private/loopback addresses for federation (local testing only) |
| `FEDIBBS_DELIVERY` | `1` | Run the outgoing delivery worker in-process |

### Production

Put it behind a TLS-terminating reverse proxy (Caddy, nginx) on its own domain:

```powershell
$env:FEDIBBS_BASE_URL = "https://forum.example.com"
$env:FEDIBBS_SECRET = "<long random string>"
python -m fedibbs serve --host 127.0.0.1 --port 8000 --proxy-headers
```

Run a **single** server process. The delivery worker and SQLite assume one process.

Other commands: `python -m fedibbs init-db`, `python -m fedibbs make-admin <username>`.

## Tests

```powershell
.\.venv\Scripts\python -m pytest -q
```

`tests/test_federation.py` starts **two real fedibbs servers** on random local ports. They talk to
each other over signed HTTP. The test checks discovery, follow/accept, backfill, replies in both
directions, posting a thread to a remote subforum, and federated lock, pin, delete and ban.

## Layout

```
fedibbs/
  app.py            FastAPI app, middleware, error pages
  config.py         settings from environment
  models.py         SQLAlchemy models (users, subforums, threads, posts, bans, deliveries, …)
  services.py       domain logic + permission checks (used by the web UI)
  content.py        Markdown rendering, HTML sanitizing
  ap/
    signatures.py   HTTP Signatures (sign/verify)
    fetch.py        remote fetching, WebFinger, actor cache, SSRF guard, domain blocks
    serialize.py    local rows -> ActivityStreams JSON
    outbound.py     building outgoing activities
    delivery.py     persistent delivery queue + worker
    inbox.py        processing incoming activities
    routes.py       WebFinger, NodeInfo, inboxes, collections
  web/              HTML routes, sessions/CSRF, templates helpers
  templates/, static/
```

## License

Public domain, under [the Unlicense](LICENSE). Do whatever you want with it.

## Known limitations / next steps

- Subforums are moderated only by local users. Remote moderators are not supported yet.
- No votes/likes, notifications, mentions, images/uploads, or full-text search beyond titles.
- No account deletion or migration (`Move`) yet.
- SQLite is fine for a small to medium instance. Moving to Postgres means changing the engine URL
  and adding migrations (Alembic). There are no migrations yet, so schema changes currently need a
  fresh DB.
- Not yet tested against live Lemmy/Mbin/Mastodon instances. The shapes follow their
  documented formats, but real-world interop testing is the next step.
