"""The discover page (/discover): forums on other servers, and the NSFW show/hide switch."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..i18n import _, ngettext
from .. import discovery, services
from ..ap.fetch import FetchError, domain_policy, get_subforum
from ..ap.inbox import start_backfill
from ..db import get_db
from ..models import DirectoryCommunity, KnownInstance, Subforum, User
from .deps import current_user, flash, render, require_user, sf_path, show_nsfw, verify_csrf

router = APIRouter()

PREVIEW = 6   # forums shown per server on /discover; the server's own page lists them all
SOFTWARE_FILTERS = {"fedibbs": "fedibbs", "lemmy": "Lemmy", "piefed": "PieFed", "mbin": "Mbin", "other": "Other"}
KNOWN_SOFTWARE = {"fedibbs", "lemmy", "piefed", "mbin"}


def redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


def _safe_next(url: str, default: str = "/discover") -> str:
    return url if url.startswith("/") and not url.startswith("//") and "\\" not in url else default


def _local_copies(db: Session, communities) -> dict[str, Subforum]:
    """Subforums we already hold for these directory entries, by ap_id."""
    ids = [c.ap_id for c in communities]
    if not ids:
        return {}
    return {sf.ap_id: sf for sf in db.scalars(select(Subforum).where(Subforum.ap_id.in_(ids)))}


def _sections(db: Session, request: Request, user: User | None, q: str, software: str, preview: int | None):
    is_admin = bool(user and user.is_admin)
    nsfw = show_nsfw(request, user)
    q = q.strip()
    rows = []
    for inst in discovery.listed_instances(db, include_hidden=False):
        kind = inst.software if inst.software in KNOWN_SOFTWARE else "other"
        if software and software != kind:
            continue
        found = discovery.visible_communities(inst, nsfw, include_hidden=is_admin, q=q)
        name_match = q and q.lower() in f"{inst.domain} {inst.name or ''} {inst.description or ''}".lower()
        if q and not found and not name_match:
            continue
        if not q and not found and inst.status != "ok":
            continue
        if name_match and not found:
            found = discovery.visible_communities(inst, nsfw, include_hidden=is_admin)
        rows.append({"inst": inst, "kind": kind, "communities": found,
                     "shown": found if preview is None else found[:preview]})
    rows.sort(key=lambda r: (not r["inst"].featured, -sum(c.subscribers or 0 for c in r["communities"]),
                             r["inst"].domain))
    return rows


@router.get("/discover")
def discover_page(request: Request, q: str = "", software: str = "", db: Session = Depends(get_db),
                  user: User | None = Depends(current_user)):
    software = software if software in SOFTWARE_FILTERS else ""
    rows = _sections(db, request, user, q, software, PREVIEW)
    nsfw = show_nsfw(request, user)
    featured = [] if q or software else [
        c for c in db.scalars(select(DirectoryCommunity).where(DirectoryCommunity.featured.is_(True),
                                                               DirectoryCommunity.hidden.is_(False)))
        if (nsfw or not c.nsfw) and not c.instance.hidden and domain_policy(db, c.instance.domain) != "block"]
    shown = [c for r in rows for c in r["shown"]] + featured
    return render(request, "discover.html", user, rows=rows, featured=featured, q=q, software=software,
                  filters=SOFTWARE_FILTERS, copies=_local_copies(db, shown), single=None)


def listed_server(db: Session, domain: str | None, user: User | None) -> KnownInstance | None:
    """The directory's entry for `domain`, if this reader can see its page (/discover/<domain>)."""
    inst = db.scalar(select(KnownInstance).where(KnownInstance.domain == (domain or "").lower()))
    is_admin = bool(user and user.is_admin)
    if inst is None or ((inst.hidden or inst.pending) and not is_admin) or domain_policy(db, inst.domain) == "block":
        return None
    return inst


@router.get("/discover/{domain}")
def discover_server(request: Request, domain: str, q: str = "", db: Session = Depends(get_db),
                    user: User | None = Depends(current_user)):
    inst = listed_server(db, domain, user)
    is_admin = bool(user and user.is_admin)
    if inst is None:
        raise HTTPException(404, _("This server isn't in the directory."))
    communities = discovery.visible_communities(inst, show_nsfw(request, user), include_hidden=is_admin, q=q)
    kind = inst.software if inst.software in KNOWN_SOFTWARE else "other"
    rows = [{"inst": inst, "kind": kind, "communities": communities, "shown": communities}]
    follow_all = None
    if is_admin:
        from .. import follow_all as fa
        follow_all = {"status": fa.status(inst.domain), "count": len(_followable(inst, False)),
                      "nsfw": len(_followable(inst, True)) - len(_followable(inst, False)), "max": fa.MAX_FORUMS}
    return render(request, "discover.html", user, rows=rows, featured=[], q=q, software="",
                  filters=SOFTWARE_FILTERS, copies=_local_copies(db, communities), single=inst,
                  follow_all=follow_all)


def _followable(inst: KnownInstance, nsfw: bool) -> list[DirectoryCommunity]:
    """A server's listed forums, most followed first (the order "Follow all" takes them in)."""
    return [c for c in discovery.visible_communities(inst, nsfw) if not c.hidden]


@router.post("/discover/{domain}/follow-all", dependencies=[Depends(verify_csrf)])
def follow_all_forums(request: Request, domain: str, nsfw: bool = Form(False), db: Session = Depends(get_db),
                      user: User = Depends(require_user)):
    """Admins: follow every forum the directory lists for this server (in the background)."""
    from .. import follow_all as fa
    services.require_admin(user)
    inst = listed_server(db, domain, user)
    if inst is None:
        raise HTTPException(404, _("This server isn't in the directory."))
    picked = sorted(_followable(inst, nsfw), key=lambda c: (-(c.subscribers or 0), -(c.posts or 0), c.name))
    picked = picked[:fa.MAX_FORUMS]
    if not picked:
        flash(request, _("There are no forums to follow on this server."), "error")
    elif fa.start(user.id, inst.domain, [c.id for c in picked]):
        flash(request, ngettext("Following %(num)s forum on %(domain)s.", "Following %(num)s forums on %(domain)s.",
                                len(picked), domain=inst.domain) + " "
              + _("It takes a moment for each: reload this page to see how far it's got."))
    else:
        flash(request, _("Already following forums on %(domain)s: wait for that to finish.", domain=inst.domain), "error")
    return redirect(f"/discover/{inst.domain}")


def _client_address(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/discover/open", dependencies=[Depends(verify_csrf)])
def open_community(request: Request, community_id: int = Form(...), db: Session = Depends(get_db),
                   user: User | None = Depends(current_user)):
    """Open a directory entry here: our copy if we have one, otherwise fetch it (rate-limited)."""
    from ..ratelimit import discover_fetches_anon, discover_fetches_user
    c = db.get(DirectoryCommunity, community_id)
    if c is None or c.hidden or c.instance.hidden or c.instance.pending or domain_policy(db, c.instance.domain) == "block":
        raise HTTPException(404, _("That forum isn't in the directory."))
    sf = db.scalar(select(Subforum).where(Subforum.ap_id == c.ap_id))
    if sf is not None:
        return redirect(sf_path(sf))
    limiter, key = (discover_fetches_user, ("discover", user.id)) if user else \
        (discover_fetches_anon, ("discover", _client_address(request)))
    wait = limiter.retry_after(key)
    if wait:
        minutes = max(1, -(-wait // 60))
        flash(request, _("You've opened a lot of forums from other servers in a short time.") + " "
              + ngettext("Try again in %(num)s minute.", "Try again in %(num)s minutes.", minutes)
              + (" " + _("You can open more when you're logged in.") if user is None else ""), "error")
        return redirect(request.headers.get("referer") or "/discover")
    limiter.fail(key)
    try:
        sf = get_subforum(db, c.ap_id)
        db.commit()
    except FetchError as e:
        db.rollback()
        flash(request, _("Couldn't reach %(domain)s: %(problem)s", domain=c.instance.domain, problem=e), "error")
        return redirect(f"/discover/{c.instance.domain}")
    start_backfill(sf.id)       # the forum's page shows that it's running, and updates when it's done
    return redirect(sf_path(sf))


@router.post("/nsfw", dependencies=[Depends(verify_csrf)])
def set_nsfw(request: Request, show: str = Form("0"), adult: bool = Form(False), next: str = Form("/discover"),
             db: Session = Depends(get_db), user: User | None = Depends(current_user)):
    want = show == "1"
    if want and not adult:
        flash(request, _("Confirm that you're 18 or older to show NSFW content."), "error")
        return redirect(_safe_next(next))
    if user is not None:
        user.show_nsfw = want
        db.commit()
    else:
        request.session["show_nsfw"] = want
    flash(request, _("Showing NSFW content.") if want else _("NSFW content is hidden."))
    return redirect(_safe_next(next))


# ---- admin ------------------------------------------------------------------------------------------


@router.get("/admin/discover")
def admin_discover(request: Request, db: Session = Depends(get_db), user: User = Depends(require_user)):
    services.require_admin(user)
    everything = db.scalars(select(KnownInstance).order_by(KnownInstance.domain)).all()
    blocked = {i.id for i in everything if domain_policy(db, i.domain) == "block"}
    waiting = [i for i in everything if i.pending and i.id not in blocked]
    instances = [i for i in everything if not i.pending]
    return render(request, "admin_discover.html", user, instances=instances, waiting=waiting, blocked=blocked)


@router.post("/admin/discover", dependencies=[Depends(verify_csrf)])
def admin_discover_action(request: Request, action: str = Form(...), domain: str = Form(""),
                          instance_id: int | None = Form(None), community_id: int | None = Form(None),
                          next: str = Form("/admin/discover"), db: Session = Depends(get_db),
                          user: User = Depends(require_user)):
    services.require_admin(user)
    back = _safe_next(next, "/admin/discover")
    if action == "add":
        try:
            inst = discovery.add_instance(db, domain)
        except ValueError as e:
            flash(request, str(e), "error")
            return redirect(back)
        discovery.crawl_now(inst.id)
        flash(request, _("Added %(domain)s; crawling it now. Reload in a moment.", domain=inst.domain))
        return redirect(back)
    if action == "crawl_all":
        n = discovery.crawl_all_now(db)
        flash(request, ngettext("Crawling %(num)s server in the background, a few seconds each.",
                                "Crawling %(num)s servers in the background, a few seconds each.", n) + " "
              + _("Reload this page to see how it's going."))
        return redirect(back)
    if action in ("approve_all", "dismiss_all"):
        waiting = db.scalars(select(KnownInstance).where(KnownInstance.pending.is_(True))).all()
        for inst in waiting:
            (discovery.approve if action == "approve_all" else discovery.dismiss)(db, inst)
        flash(request, ngettext("Approved %(num)s server.", "Approved %(num)s servers.", len(waiting))
              + (" " + _("They'll be crawled over the next few minutes.") if waiting else "") if action == "approve_all"
              else ngettext("Turned down %(num)s server.", "Turned down %(num)s servers.", len(waiting)))
        return redirect(back)
    target = db.get(DirectoryCommunity, community_id) if community_id else \
        db.get(KnownInstance, instance_id) if instance_id else None
    if target is None:
        raise HTTPException(404)
    if action in ("approve", "dismiss") and isinstance(target, KnownInstance):
        if action == "approve":
            discovery.approve(db, target)
            discovery.crawl_now(target.id)
            flash(request, _("Approved %(domain)s; crawling it now.", domain=target.domain))
        else:
            discovery.dismiss(db, target)
            flash(request, _("Turned down %(domain)s. It won't be listed or crawled.", domain=target.domain))
        return redirect(back)
    if action == "crawl" and isinstance(target, KnownInstance):
        discovery.crawl_now(target.id)
        flash(request, _("Crawling %(domain)s. Reload in a moment.", domain=target.domain))
        return redirect(back)
    if action not in ("feature", "unfeature", "hide", "unhide"):
        raise HTTPException(400)
    if action in ("feature", "unfeature"):
        target.featured = action == "feature"
    else:
        target.hidden = action == "hide"
    db.commit()
    label = target.domain if isinstance(target, KnownInstance) else target.handle
    flash(request, {"feature": _("Featured %(name)s.", name=label), "unfeature": _("%(name)s is no longer featured.", name=label),
                    "hide": _("Hid %(name)s from the discover page.", name=label),
                    "unhide": _("%(name)s is listed again.", name=label)}[action])
    return redirect(back)
