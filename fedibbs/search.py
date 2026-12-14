"""Full-text search of threads (title and opening post) and replies, with SQLite FTS5.

The index (`search_index`, made by migration 0005) holds the plain text of every thread and
reply that isn't deleted. ORM events below keep it up to date whenever a Thread or Post is
added, edited, deleted or removed, whichever code path does it. Searches also check the
`deleted` flags, so anything changed with a bulk UPDATE (which skips ORM events) still can't
show up once it's deleted.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

from .content import html_to_text
from .models import Post, Thread

TABLE = "search_index"
MAX_TERMS = 12


def is_search_table(name: str) -> bool:
    """The FTS table and the shadow tables SQLite keeps for it (not in the models)."""
    return name == TABLE or name.startswith(TABLE + "_")


# ---- keeping the index up to date -------------------------------------------------------------


def _kind(item) -> str:
    return "t" if isinstance(item, Thread) else "p"


def _remove(conn, kind: str, item_id: int) -> None:
    conn.execute(text(f"DELETE FROM {TABLE} WHERE kind = :k AND item_id = :i"), {"k": kind, "i": item_id})


def _add(conn, item) -> None:
    is_thread = isinstance(item, Thread)
    conn.execute(
        text(f"INSERT INTO {TABLE} (kind, item_id, thread_id, title, body) VALUES (:k, :i, :t, :title, :body)"),
        {"k": _kind(item), "i": item.id, "t": item.id if is_thread else item.thread_id,
         "title": item.title if is_thread else "", "body": html_to_text(item.content_html or "")})


def _reindex(conn, item) -> None:
    _remove(conn, _kind(item), item.id)
    if not item.deleted:
        _add(conn, item)


_WATCHED = {Thread: ("title", "content_html", "deleted"), Post: ("content_html", "deleted")}


def _after_insert(mapper, conn, item) -> None:
    if not item.deleted:
        _add(conn, item)


def _after_update(mapper, conn, item) -> None:
    state = inspect(item)
    if any(state.attrs[name].history.has_changes() for name in _WATCHED[type(item)]):
        _reindex(conn, item)


def _after_delete(mapper, conn, item) -> None:
    _remove(conn, _kind(item), item.id)
    if isinstance(item, Thread):
        conn.execute(text(f"DELETE FROM {TABLE} WHERE thread_id = :t"), {"t": item.id})


for _model in _WATCHED:
    event.listen(_model, "after_insert", _after_insert)
    event.listen(_model, "after_update", _after_update)
    event.listen(_model, "after_delete", _after_delete)


def rebuild(conn) -> int:
    """Index every thread and reply from scratch. Returns how many were indexed."""
    conn.execute(text(f"DELETE FROM {TABLE}"))
    rows = conn.execute(text("SELECT id, title, content_html FROM threads WHERE deleted = 0")).all()
    rows_p = conn.execute(text("SELECT id, thread_id, content_html FROM posts WHERE deleted = 0")).all()
    insert = text(f"INSERT INTO {TABLE} (kind, item_id, thread_id, title, body) "
                  "VALUES (:k, :i, :t, :title, :body)")
    if rows:
        conn.execute(insert, [{"k": "t", "i": r[0], "t": r[0], "title": r[1], "body": html_to_text(r[2] or "")}
                              for r in rows])
    if rows_p:
        conn.execute(insert, [{"k": "p", "i": r[0], "t": r[1], "title": "", "body": html_to_text(r[2] or "")}
                              for r in rows_p])
    return len(rows) + len(rows_p)


# ---- searching ------------------------------------------------------------------------------

_TERM_RE = re.compile(r'"([^"]*)"|(\S+)')
_WORD_RE = re.compile(r"[\w']+", re.UNICODE)


def match_query(q: str) -> str | None:
    """Turn what someone typed into an FTS5 query: every word must appear (in any form the
    stemmer treats as the same word, e.g. "reply" finds "replies"), "quoted phrases" must
    appear together. Everything else is dropped, so typing can't cause a query syntax error.
    None if there's nothing to search for."""
    parts = []
    for phrase, word in _TERM_RE.findall(q or ""):
        words = _WORD_RE.findall(phrase if phrase else word)
        words = [w.replace('"', "") for w in words if w.strip("'")]
        if words:
            parts.append('"' + " ".join(words) + '"')
        if len(parts) >= MAX_TERMS:
            break
    return " ".join(parts) or None


def _snippet_html(raw: str | None) -> str:
    """The snippet with matched words in <mark>, everything else escaped."""
    return html.escape(raw or "").replace("\x02", "<mark>").replace("\x03", "</mark>")


@dataclass
class Hit:
    kind: str           # "t" (a thread's opening post) or "p" (a reply)
    thread: Thread
    item: Thread | Post
    snippet: str        # safe HTML


def search(db: Session, q: str, *, subforum_id: int | None = None, author_id: int | None = None,
           sort: str = "relevance", offset: int = 0, limit: int = 20,
           ignoring: int | None = None, hide_nsfw: bool = False,
           hidden_subforums=()) -> tuple[list[Hit], int]:
    """Threads and replies matching `q`, best matches (or newest) first. Returns (hits, total).
    `ignoring`: a user id whose ignored users' posts are left out. `hide_nsfw`: leave out NSFW threads and subforums."""
    match = match_query(q)
    if match is None:
        return [], 0
    where = [f"{TABLE} MATCH :match", "t.deleted = 0", "(s.kind = 't' OR p.deleted = 0)"]
    params: dict = {"match": match}
    if subforum_id is not None:
        where.append("t.subforum_id = :sf")
        params["sf"] = subforum_id
    if author_id is not None:
        where.append("CASE WHEN s.kind = 't' THEN t.author_id ELSE p.author_id END = :author")
        params["author"] = author_id
    where.append("t.subforum_id NOT IN (SELECT id FROM subforums WHERE deleted = 1)")
    hidden = sorted(int(i) for i in hidden_subforums)        # subforums the searcher can't read
    if hidden:
        where.append(f"t.subforum_id NOT IN ({','.join(str(i) for i in hidden)})")
    if hide_nsfw:
        where.append("t.nsfw = 0 AND t.subforum_id NOT IN (SELECT id FROM subforums WHERE nsfw = 1)")
    if ignoring is not None:
        where.append("CASE WHEN s.kind = 't' THEN t.author_id ELSE p.author_id END NOT IN "
                     "(SELECT ignored_id FROM user_ignores WHERE user_id = :me)")
        params["me"] = ignoring
    from_ = (f"FROM {TABLE} AS s JOIN threads t ON t.id = s.thread_id "
             "LEFT JOIN posts p ON s.kind = 'p' AND p.id = s.item_id WHERE " + " AND ".join(where))
    total = db.execute(text(f"SELECT count(*) {from_}"), params).scalar() or 0
    order = ("COALESCE(p.created_at, t.created_at) DESC" if sort == "new"
             else f"bm25({TABLE}, 0, 0, 0, 8.0, 1.0)")   # title matches count 8x
    rows = db.execute(text(
        f"SELECT s.kind, s.item_id, s.thread_id, "
        f"snippet({TABLE}, 4, char(2), char(3), '…', 24) {from_} ORDER BY {order} LIMIT :limit OFFSET :offset"),
        {**params, "limit": limit, "offset": offset}).all()
    threads = {t.id: t for t in db.query(Thread).filter(Thread.id.in_({r[2] for r in rows}))} if rows else {}
    post_ids = {r[1] for r in rows if r[0] == "p"}
    posts = {p.id: p for p in db.query(Post).filter(Post.id.in_(post_ids))} if post_ids else {}
    hits = []
    for kind, item_id, thread_id, snip in rows:
        thread = threads.get(thread_id)
        item = thread if kind == "t" else posts.get(item_id)
        if thread is not None and item is not None:
            hits.append(Hit(kind, thread, item, _snippet_html(snip)))
    return hits, total
