"""Edit history: whenever a thread's title or text, or a reply's text, changes, the version it
replaces is saved as a Revision. Done with ORM events (like the search index), so local edits and
Updates from other servers are both covered."""

from __future__ import annotations

from sqlalchemy import event, inspect, insert

from .models import Post, Revision, Thread, utcnow


def _old(state, name):
    """The value `name` had before this flush (the current one if it didn't change)."""
    hist = state.attrs[name].history
    if hist.deleted:
        return hist.deleted[0]
    return getattr(state.object, name)


def _after_update(mapper, conn, item) -> None:
    state = inspect(item)
    watched = ("title", "content_html") if isinstance(item, Thread) else ("content_html",)
    if all(_old(state, n) == getattr(item, n) for n in watched):
        return
    is_thread = isinstance(item, Thread)
    conn.execute(insert(Revision).values(
        thread_id=item.id if is_thread else None,
        post_id=None if is_thread else item.id,
        title=_old(state, "title") if is_thread else None,
        content_html=_old(state, "content_html") or "",
        source=_old(state, "source"),
        source_format=_old(state, "source_format"),
        written_at=_old(state, "updated_at") or item.created_at,
        replaced_at=utcnow(),
    ))


for _model in (Thread, Post):
    event.listen(_model, "after_update", _after_update)
