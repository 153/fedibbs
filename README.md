# fedibbs

A forum server that federates over ActivityPub. A server hosts **users** and **subforums**.
Subforums contain **threads**, and threads consist of **posts** by users, either local or from
other servers.

The flagship server is **[fedibbs.net](https://fedibbs.net)**: try fedibbs there, or follow its forums
from your own server.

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

- Accounts (the first registered user becomes instance admin), profiles, Markdown posts (CommonMark, as Lemmy and Mbin render it; sanitized)
- Passwords: users change theirs in Settings. Admins can make a one-time **reset link** for anyone who
  has forgotten theirs (Admin › Users › Reset link, or `python -m fedibbs reset-link <username>`)
  and send it to them. A link works once, for 72 hours; making a new one cancels the old one. Only a
  hash of it is stored. Changing a password either way logs the account out on every other device.
- Deleting your account (Settings › Delete your account, confirmed with your password and your
  username): your profile, picture, signature, password, drafts, bookmarks, follows and notifications
  go, you're logged out everywhere, and other servers get a `Delete` of the account. You choose
  whether your threads, replies and private messages go too or stay under your name; the `Delete`
  says which with `removeData` (Lemmy honours it; Mastodon removes posts either way). The name stays
  taken. The only admin can't delete their account until someone else is an admin. When an account
  on another server is deleted with `removeData: false`, its posts stay here too.
- Wrong passwords are limited: 5 tries per account and 20 in all per IP address, per 15 minutes
  (counted in memory, so a restart clears them)
- Subforums, paginated threads, replies with quoting of the parent post, edit and delete
- Deleting subforums (admins only, from the subforum's moderation page): a deleted subforum and all
  its threads disappear for everyone but admins (pages answer 410 Gone, and it leaves the front page,
  search, recent activity, Unread, profiles, feeds and `/api/directory`); it takes no new threads,
  replies or follows, here or from other servers; and its followers are sent a `Delete` of the Group,
  as Lemmy does. Admins can restore it (an `Undo` of that `Delete` goes out) from its page or the
  Admin page. Ticking **Delete permanently** (and typing the subforum's name) also erases its
  threads, replies, attachments, followers, moderators, bans and reports for good; that can't be
  undone. Either way the name stays taken, because other servers have cached it as that Group's id.
  Deletions and restores are in the moderation log.
- Categories: admins group this server's subforums under headings on the front page and set their
  order (Admin › Categories). Subforums without a category come last, under "Other". Categories
  stay on this server; other servers don't see them.
- Subforums inside subforums: a subforum can sit inside another (up to 4 levels deep). It's listed
  under its parent on the front page and at the top of the parent's page, and its breadcrumbs show
  the way down. Moderators put a new subforum inside one they moderate when creating it ("New
  subforum here" on its page), or move one from its moderation page; only the parent's moderators
  can take it out again. Admins arrange everything from Admin › Categories. Other servers don't
  see the nesting: to them each is a community of its own. If a parent is deleted, its subforums
  show on the front page until it's restored.
- Thread tags: tags belong to one subforum each. Its moderators offer up to 20 (Question,
  Review…), each with a colour, and can require one on new threads. Or they let members add tags:
  then the tag field takes any name, suggesting the subforum's tags as you type, and a new one joins
  the list (up to 100; moderators can still rename, recolour or delete them). A tag can be for
  moderators only (Announcement, Solved): only they can put it on a thread or take it off, and others
  don't see it offered. A thread's tag is shown before its title and links to the subforum's threads
  with that tag; the author or a moderator can change it while writing, editing or from the thread
  page. Tags stay on this server (other servers see the plain title), and a moved thread loses its tag.
- Merging and splitting threads: a moderator can merge a thread into another one (its opening post
  becomes a reply there, everything in date order), and split chosen replies, or all from one on,
  into a new thread, here or in another subforum they moderate. Old addresses lead to where the posts
  are now. A thread with a poll can't be merged into another.
- Crossposting: "Crosspost" on a thread starts a thread about it in another subforum, here or on
  another server, with its text filled in and a link back. Each shows where else it was posted.
  Threads in subforums kept on this server can't be crossposted.
- A subforum's own look: moderators can give it a logo (other servers see it as the community's
  icon) and CSS for its page and threads. The CSS can't reach the rest of the site, load anything
  (`url()`, `@import`, fonts) or cover the page's header and footer. Readers can turn it off in
  Settings, and an admin for the whole site (`subforum_css = false`).
- Moderators from other servers: a subforum's moderators can add `user@other.server`, who then
  moderates from there: deleting and restoring posts, locking, pinning and banning. They get its
  reports too, without the reporter's name. Everything is in the moderation log. Settings, the list
  of moderators, tags, approvals, moving, merging and splitting are only done here. It works the
  other way too: someone here who moderates a community elsewhere gets the moderation tools for it.
- User groups: admins make groups (Staff, Trusted, Supporters…) in Admin › Groups, each with a
  colour, and add members by name. A group can show as a badge beside its members' names on posts
  and profiles. A subforum's moderators can let only some groups start threads, or reply; moderators
  can always post, and people on other servers can't be in groups, so such a limit shuts them out.
- Subforums kept on this server: an admin chooses who can read each subforum, when creating it or
  on its moderation page: anyone (it federates, the default), anyone but only here (not sent to
  other servers), logged-in members only, or members of some groups only. Moderators and admins can
  always read. One that isn't public doesn't federate at all: other servers can't look it up, follow
  it or post in it, nothing about it is sent out, and it's left out of `/api/directory`. A subforum
  inside one that isn't public is kept here too, and only those who can read every subforum above
  it can read it. Readers who can't read one don't see it, its threads or its files anywhere (front
  page, search, profiles, Unread, bookmarks, notifications, the moderation log); guests are asked
  to log in where members can read. Members-only and group subforums have no Atom feed. Anything
  sent to other servers while a subforum was public stays there.
- Edit history: when a thread or reply is edited (here, or on its home server), the version it
  replaces is kept. The "edited" marker links to the earlier versions for the author, moderators and
  admins, or for everyone if the admin turns on `edit_history_public`.
- Polls: a new thread can have a poll (its title is the question) with 2 to 10 options, one or several
  choices, and an optional closing time. Results show after you vote (or with "Show results"); you can
  change or remove your vote on this server's polls until they close.
- Bare web addresses in posts become links.
- Writing: a toolbar over every text box (bold, italic, underline in BBCode, strikethrough, link,
  image, quote, code, spoiler, bulleted and numbered lists, YouTube video, and in Markdown
  headings and horizontal rules; Ctrl+B, Ctrl+I and Ctrl+K) that writes Markdown or BBCode to
  suit the chosen format, and a chooser of smilies and Unicode emoji. Typing `:)`, `:D`, `;)`, `:P`,
  `:(`, `<3`, `:lol:`, `:roll:` and the like shows a smilie (not in code or links). Other servers get
  them as Mastodon-style custom emoji (`:grin:` plus an `Emoji` tag), so Mastodon and Misskey show the
  pictures and others show the text.
- A preview above the text box shows the post as it will look, rendered by the server, and
  updates as you type. Untick "View live preview of post" (the browser remembers it) and a Preview
  button next to Post updates it only when you press it.
- Typing `@` and a few letters suggests people to mention: those in the thread first, then this
  server's users, then people elsewhere it knows. Arrows and Enter or Tab pick one.
- Drafts save themselves every few seconds once what you've written is over 50 characters (they
  won't overwrite an older draft you haven't loaded).
- Long lists (a subforum's threads, Unread, profiles, search, notifications, bookmarks) load the
  next page as you scroll to the end, or with **Load more**; untick "automatically" to load only on
  request. The page links and address keep up, so reloading keeps your place. Threads themselves are
  read a page at a time, unless you turn on scrolling through them in Settings. Pictures in posts and
  avatars load only as they come near the screen. Without scripts the page links work as before.
- Attachments: a thread or reply can have several files (4 by default, `max_attachments`). Pick them
  with the file button, paste images into the text box, or drop files onto it; each chosen file can be
  taken off before posting, and editing removes or adds files one at a time. Images show as a grid.
- Private messages: between two people or a group (up to 20), here or on other servers. Write
  `name@server` to reach someone elsewhere, and separate several names with commas. Each person keeps
  their own copy: deleting a conversation hides it from you only, until someone writes in it again.
  For conversations between people on this server, you see when the others have read your messages.
- Link previews: a card under a post shows the title, description and image of its first outside
  link (not links in quotes, mentions, or YouTube links, which get a player). The server fetches the
  page in the background, through the same guard that keeps federation away from private addresses,
  reading at most 512 KB of it, and keeps a shrunk, re-encoded copy of the image (up to 5 MB
  fetched), so readers' browsers never contact the linked site. Each address is fetched once and
  shared by every post linking it; previews refresh after 30 days. Admins can turn them off
  (Site settings › Posting).
- Likes on other users' posts; each author's likes received are shown on their profile and under
  their avatar in threads, along with when they joined
- Unread tracking: threads with posts you haven't read stand out in lists (with a **New** link to the
  first unread post), subforums with unread threads are marked on the front page, and **Unread** lists
  them all. Pages you view mark their posts read; "Mark all read" works per subforum or everywhere.
  Posts older than 30 days always count as read.
- Full-text search of thread titles, opening posts and replies (SQLite FTS5): every word must match, in
  any form the English stemmer treats as the same ("reply" finds "replies"); "quoted phrases" match
  together. Filter by subforum or author, sort by best match or newest. Results show the matching text.
- Bookmarks: save any thread or reply with its **Bookmark** button; **Bookmarks** in the header lists
  them, newest first. Bookmarks are private and stay on this server.
- Ignoring users: **Ignore** on someone's profile hides their threads from your lists, Unread and
  search, collapses their replies in threads (one click shows them), and stops their notifications
  and private messages to you. They aren't told. Moderators and admins here can't be ignored.
  Settings lists the people you ignore.
- Themes: Light, Dark, Paper (warm, serif), Terminal and Amber (phosphor screens, monospace) and
  High contrast, or Automatic, which follows the device's light or dark setting. The sun/moon button
  in the header switches between light and dark; the footer lists them all, and Settings shows a
  preview of each. Saved on the account, or in a cookie for visitors. `default_theme` sets what
  visitors see first. A theme is one block of colour variables in `static/style.css`, listed in `themes.py`.
- Accent colour: readers can swap their theme's accent (links, buttons, highlights) for one of eight
  presets or any colour, in Settings or from the footer. The server serves it as a small stylesheet
  (`/accent/<hex>.css`) that keeps the hue but lightens or darkens it per theme so links keep at least
  4.5:1 contrast (7:1 on High contrast).
- Languages: the interface is in English, French, German and Indonesian (all but the English are drafts
  that a fluent speaker should still check). Readers get their browser's language, or pick one in the footer or in Settings, which is
  saved on the account (a cookie for visitors); `language` sets what everyone else sees. Posts aren't
  translated, and the Admin pages, the moderation log's reasons and the command line are English only.
- Site accent colour: admins set `accent` in Admin › Site settings. It replaces the orange-red of
  the Automatic, Light and Dark themes (made readable the same way; the other themes keep their own
  colours) and colours the ring logo by the site's name and the browser-tab icon, which the server
  draws in that colour (`/icon/<hex>.svg`, `/icon/<hex>-32.png`, `/icon/<hex>-180.png` and
  `/favicon.ico`). A reader's own accent still wins over it.
- Remote forums on the front page: an admin can show any remote forum on the front page (**Show on
  the front page** on its page), in a "From other servers" table that guests see too. Showing one
  follows it from the admin's account if nobody here does yet, so its threads keep arriving.
- **Follow all** (admins, on a server's Discover page): follows every forum the directory lists for
  that server from the admin's account, the 200 most followed if there are more, NSFW ones only if
  ticked. It runs in the background, one forum every half second; the page shows how far it's got.
- Discover page (`/discover`, linked from the front page): forums on other servers, fedibbs servers
  first, then Lemmy, PieFed, Mbin and others. Servers are found in what already federates here (the
  domains of remote users and subforums), in the lists other fedibbs servers share, or added by an
  admin (Admin › Network directory). About
  once a day each one is crawled: NodeInfo says what it runs, then its own listing gives up to 50 of
  its forums (fedibbs `/api/directory`, Lemmy `/api/v3/community/list`, PieFed
  `/api/alpha/community/list`, Mbin `/api/magazines`). A server may only list its own forums;
  blocked domains are never crawled or shown; servers that fail are retried less and less often (up
  to every 16 days). Admins can feature or hide servers and forums. **Browse here** opens a forum's
  copy on this server, fetching it and its recent threads if it isn't here yet. Visitors who aren't
  logged in can do that too, 10 times an hour per address (60 for an account); pasting any other
  address into search still needs a login. Admins can turn crawling off (Site settings › Crawl the
  network).
- Shared server lists: each fedibbs server passes on the servers it lists (`peers` in
  `/api/directory`: crawled, approved, not hidden or blocked). A server learned that way waits in
  Admin › Network directory until an admin approves it or turns it down; until then nothing is
  fetched from it and it isn't listed or passed on. Turned-down servers stay hidden even if another
  list names them again. A waiting server that federates with this one directly needs no approval.
  Admins can skip approval altogether (Site settings › Approve servers shared by other fedibbs
  servers, on by default). At most 100 new servers are taken from one list per crawl.
- NSFW: a subforum can be marked NSFW when it's created or later by its moderators, and a thread
  when it's started; every thread in an NSFW subforum is NSFW. Both are federated as `sensitive`
  (on the Group and on the Page), and remote ones are read the same way. NSFW subforums and threads
  are left out of the discover page, subforum thread lists (which say how many are hidden), recent
  activity, search, profiles, Unread and Atom feeds, and open behind a notice, unless the reader has
  said they're 18 or older and want to see them: a checkbox when signing up, in Settings, or on the
  notice, subforum and discover pages (for visitors, until they close the browser). Moderators of a
  subforum and a thread's author always see it.
  A thread's author can add or remove its NSFW mark later (**Mark NSFW** / **Remove NSFW mark** on
  the thread), and so can admins, for any thread. An admin's mark can't be removed by the author, and
  an admin's decision either way outlasts updates from a remote thread's own server. Nobody can remove
  the mark from a thread in an NSFW subforum. Admins' changes go in the moderation log; changes to
  this server's threads are sent out as an update from the author.
- Federation:
  - WebFinger and NodeInfo
  - HTTP Signatures for incoming and outgoing requests; GET requests are signed by an instance actor.
    Incoming requests may use HTTP Message Signatures (RFC 9421) instead, as Mastodon has begun to
  - Follow / Accept / Undo
  - Create / Update / Delete
  - Like / Undo(Like), sent to the subforum like Lemmy's votes
  - Polls the way Mastodon does them: a thread with a poll goes out as a `Page` (Lemmy accepts
    nothing else) carrying Mastodon's `oneOf`/`anyOf`, `votersCount` and `endTime`, with the options
    also listed in the text and a link to vote here, for servers that don't show polls (Lemmy).
    Votes from other servers arrive as Notes named after the option and are counted, not shown as
    replies. Polls from other servers (including Mastodon's `Question`) can be voted on here: the vote
    is sent to the poll's author and can't be changed. Their counts are fetched again when someone
    views the thread, at most every 10 minutes.
  - Private messages: to Mastodon and most servers as a direct `Note`, addressed and mentioned to
    everyone in the conversation and nobody else, in reply to the message before it and with a shared
    `context`, so they thread there. Lemmy (and servers like it, recognised by Lemmy's JSON-LD context
    or by having sent a `ChatMessage`) only has one-to-one `ChatMessage`s, so its users can't join a
    group conversation. Incoming messages of either kind land in the conversation they reply to, else
    the one with that `context`, else the one with exactly those people. Edits (`Update`) and deletes
    from their sender apply here. Anything addressed to particular people but not the public is never
    shown as a public post: a direct reply to a thread becomes a private message, and a followers-only
    reply is dropped.
  - Flag (reports): sent to a remote subforum like Lemmy does; received from Lemmy (about posts in
    our subforums) and Mastodon (about posts here or about local accounts)
  - Announce relay
  - For followers on Mastodon and other servers without groups, the subforum also boosts each new
    thread, as Lemmy's communities do. Mastodon shows it as a title and a link. Replies aren't
    boosted: they go to the people they answer or mention, and to followers' servers that run Pleroma
    or Akkoma, which read a thread's replies only once. Edits and deletions of threads go to everyone
    following. A server's software is looked up when it first follows something here.
  - Backfill of a remote subforum's outbox when you follow it
  - Backfill of a remote thread's earlier comments when someone opens it, from its `replies`
    collection (fedibbs lists every thread's replies in the thread itself and at `/t/<id>/replies`) or, for Lemmy posts,
    Lemmy's comment list API. Each comment is still fetched from its own server. Up to 300 per
    thread, checked again at most every 12 hours, without notifications.
  - A persistent delivery queue with exponential backoff
- Moderation:
  - Per-subforum moderators: lock/unlock, pin/unpin, delete with reason, ban/unban (optionally
    deleting everything they posted there; "Ban author" under a post does the same), "only mods can
    start threads". A ban lasts until it's lifted or for a set time (a day, three days, a week, a
    month); it ends by itself.
  - Bulk moderation: the checklist icon by a subforum's or thread's heading (moderators only)
    opens a toolbar and a checkbox on each thread or reply; the browser remembers whether it's open.
    In a subforum's list, moderators lock, unlock, pin, unpin, move, tag, untag or delete the ticked
    threads together; in a thread, they delete the ticked replies, approve the held ones or ban their
    authors from the subforum (up to 200 at once). Each goes through the same steps as doing it one
    at a time, so each federates and is logged.
  - Moving a thread (with its replies and reports) to another subforum on this server, by someone
    who moderates both. Other servers see the old subforum `Delete` it and the new one announce it,
    and fedibbs servers move their copy.
  - Every moderation action federates: `Lock`, `Add`/`Remove` on `featured`, `Delete`, `Block`
    (a ban that ends carries both `expires`, read by Lemmy 0.18-0.19, and `endTime`, read by Lemmy
    1.0; incoming ones are honoured too, including `removeData`, which removes the user's posts there)
  - Site-wide bans from Lemmy: a server banning one of its own users suspends them here too (until
    the ban ends), and with `removeData` removes their posts. A server banning someone from elsewhere
    only removes their posts in that server's communities, as Lemmy does.
  - Instance admins: suspend users (no logging in or posting; optionally deleting all their
    threads and replies too, though communities on other servers keep their copies of posts by people
    from elsewhere) or silence them (they can read but not post, reply, message or create subforums), either until lifted or for a set time; limit
    other servers, either blocking them (federation stops in both directions) or holding their new
    posts for approval (federation carries on; an approved post from a server held in one of our
    subforums is then announced to its followers); grant admin, inspect and retry failed deliveries
  - **Slow mode** (a subforum's moderation page), for when a crowd turns up: each person can post
    there only once every 30 seconds to an hour. Moderators aren't limited; people on other servers
    who post again too soon have their posts held for approval. A notice says it's on.
  - **Banned addresses** (Admin page): an IP address or range (up to /16, or /48 for IPv6), until
    lifted or for a set time. People there can still read, but can't sign up, log in or post. The
    users table shows each local account's last address (hover for the one it signed up from). An
    admin can't ban their own address. Behind a reverse proxy, set `proxy_headers` so the real
    addresses are seen.
  - **Guest page limit** against scrapers: visitors who aren't logged in get a "slow down" page
    (HTTP 429 with `Retry-After`) past `guest_page_views` page views a minute, counted per network
    (IPv4 /24, IPv6 /64) so rotating addresses within one network doesn't get around it. Members,
    federation, images, static files, feeds and the login pages are never counted.
  - Public moderation log at `/modlog`
  - Private moderator notes about any user, local or remote ("warned about spam on 3 May"), on their
    profile. Only admins and moderators see them, and the reports queue shows how many each reported
    user has. A note can be deleted by whoever wrote it or by an admin.
  - Reports: anyone logged in can report a post (with a reason). Moderators get a **Reports** count
    in the header and a queue at `/reports` (their own subforums; admins see everything, including
    reports about accounts from other servers) where they can delete the post, mark the report
    resolved, or dismiss it. Deleting reported content any other way resolves its reports too.
    Reports stay private: they're not in the public moderation log.
  - Posts waiting for approval: new threads and replies can be held in the reports queue until a
    moderator approves (or rejects) them. Until then only the author and moderators see them, and
    nothing is sent to other servers. Admins choose what's held in Site settings › Moderation:
    - **Blocked words**: posts containing one are refused (the author is told which word).
    - **Words that hold a post**: posts containing one are held. An edit that adds one is reported
      to the queue instead.
    - **A new account's first posts**: the first N posts of each new local account are held.
    - **Seconds between posts**: a flood limit.
    - **New members** (until `new_member_posts` of their posts, 5 by default, are published): a post with more than
      `new_member_max_links` links (2) is held, and so is one that's more than their
      `new_member_burst`th (5) in ten minutes. The report says why. `0` turns each off.

    Blocked words apply to private messages too (held words don't, as messages have no queue).
    Authors are notified when a moderator approves or rejects their held post.

    Words match whole words, ignoring case; `spam*` also matches "spammer". Moderators and admins
    are exempt from all of these. Posts from other servers can't be refused, so in our own
    subforums ones containing a blocked or held word are held.
- Safety: CSRF tokens, scrypt password hashes, a strict CSP, SSRF protection on remote fetches,
  inbox size limits, origin checks on fetched objects, activity de-duplication

## Running

Requires Python 3.11+.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
.venv/bin/python -m fedibbs serve --port 8000
```

On Windows the interpreter is `.venv\Scripts\python` instead of `.venv/bin/python`.

Open http://localhost:8000 and register. The first account becomes the admin.

### Configuration

Copy `config.example.toml` to `config.toml` in the directory you run fedibbs from, and edit it.
Everything is optional; missing keys use the defaults below. `config.toml` is git-ignored because
it holds your secret.

Admins can change the site, posting and page-size settings from **Admin › Site settings**. That writes
them into `config.toml` (keeping its other lines and comments) and applies them without a restart, so
the file stays the one place settings live. The server must be able to write `config.toml` for this.
The server settings (`base_url`, `host`, `port`, `db`, `secret`, `proxy_headers`, `allow_private`,
`delivery`) are shown there but can only be changed in the file, followed by a restart. A setting given
as an environment variable (`FEDIBBS_<KEY>`) wins over the file and is locked in the admin panel.

| Key | Default | Meaning |
|---|---|---|
| `host` | `127.0.0.1` | Listen address. `0.0.0.0` listens on all interfaces (e.g. to test from another machine). |
| `port` | `8000` | Listen port |
| `base_url` | `http://localhost:8000` | Public URL. **Federation requires a real HTTPS domain.** Don't change it after federating. |
| `secret` | random per start | Cookie-signing secret. **Set it in production**, or every restart logs everyone out. |
| `db` | `fedibbs.db` | SQLite file |
| `name` | `fedibbs` | Instance name |
| `accent` | `"#e2653f"` | Accent colour of the Automatic, Light and Dark themes, the logo and the browser-tab icon |
| `language` | `en` | Language for readers who haven't picked one and whose browser asks for none there is: `en`, `de`, `fr` or `id` |
| `open_signups` | `true` | `false` closes registration |
| `subforum_css` | `true` | `false` turns off moderators' own CSS for their subforums |
| `captcha` | `true` | Sign-up asks for the characters in a distorted image (built in; no outside service) |
| `guest_page_views` | `60` | Page views a minute for visitors who aren't logged in, per IPv4 /24 or IPv6 /64; `0` turns the limit off. Needs `proxy_headers` behind a reverse proxy |
| `login_days` | `0` | Log people out after this many days without a visit; `0` keeps them logged in until they log out |
| `upload_types` | `["jpg", "jpeg", "png", "gif", "webp"]` | File types allowed as attachments. Images are checked and their metadata is removed; other types are download-only. `[]` turns attachments off |
| `upload_max_mb` | `2` | Largest upload (attachments and avatars), in megabytes; `0` turns uploads off |
| `max_attachments` | `4` | Files per thread or reply (1-10). Lemmy shows only the first |
| `threads_per_page` | `10` | Threads per page of a subforum |
| `posts_per_page` | `10` | Posts per page of a thread (the opening post counts as the first on page 1) |
| `profile_posts_per_page` | `10` | Posts per page of a user's profile |
| `messages_per_page` | `20` | Messages per page of a private conversation |
| `notifications_per_page` | `50` | Notifications per page |
| `signature_max_length` | `500` | Longest signature in characters; `0` turns signatures off (and hides existing ones) |
| `proxy_headers` | `false` | Trust `X-Forwarded-*` from a reverse proxy |
| `allow_private` | `false` | `true` allows HTTP and private/loopback addresses for federation (local testing only) |
| `delivery` | `true` | Run the outgoing delivery worker in-process |

Each key can also be set with an environment variable named `FEDIBBS_<KEY>` (e.g. `FEDIBBS_BASE_URL`),
which overrides the file. `FEDIBBS_CONFIG` points at a config file somewhere else. The `serve`
command's `--host`, `--port` and `--proxy-headers` flags override both.

### Production

Put it behind a TLS-terminating reverse proxy (Caddy, nginx) on its own domain, with this in `config.toml`:

```toml
host = "127.0.0.1"
port = 8000
base_url = "https://forum.example.com"
secret = "<long random string>"
proxy_headers = true
```

Then run `python -m fedibbs serve`.

Run a **single** server process. The delivery worker and SQLite assume one process.

`proxy_headers = true` matters for the guest page limit too. Without it every request seems to come
from the proxy's address; fedibbs then can't tell visitors apart, so it logs a warning and leaves
the limit off. With it, a network that reaches the limit is logged once a minute with its user agent.

nginx refuses request bodies over 1 MB by default, which blocks larger attachments. `upload_max_mb`
limits each file, but all of a post's files arrive in one request, so set `client_max_body_size` to
`upload_max_mb` × `max_attachments` plus about 1 MB for the rest of the form: `client_max_body_size 9m;`
for the defaults (2 MB × 4 + 1), or `33m` for 8 MB files. Caddy has no such limit by default.

Other commands:

- `python -m fedibbs init-db`: create the database, or upgrade it (the server also does this when it starts)
- `python -m fedibbs make-admin <username>`
- `python -m fedibbs reset-link <username>`: print a password reset link, e.g. when the only admin is locked out

### Running as a systemd service

This starts fedibbs at boot and restarts it if it crashes. It assumes the code is in `/opt/fedibbs`,
with `config.toml` and the database beside it. Give fedibbs a user of its own, which must be able to
write to that directory:

```sh
sudo useradd --system --home-dir /opt/fedibbs --shell /usr/sbin/nologin fedibbs
sudo chown -R fedibbs:fedibbs /opt/fedibbs
sudo chmod 600 /opt/fedibbs/config.toml
```

Make the virtual environment with a Python that user can reach, such as the system's. One from pyenv
lives in somebody's home directory, where the service can't start it (`status=203/EXEC`):

```sh
cd /opt/fedibbs
sudo -u fedibbs /usr/bin/python3 -m venv .venv
sudo -u fedibbs .venv/bin/python -m pip install --no-cache-dir -e .
```

Create `/etc/systemd/system/fedibbs.service`. fedibbs looks for `config.toml` and the database in
`WorkingDirectory`; if that's wrong, it starts a new, empty forum.

```ini
[Unit]
Description=fedibbs forum
After=network-online.target
Wants=network-online.target

[Service]
User=fedibbs
Group=fedibbs
WorkingDirectory=/opt/fedibbs
ExecStart=/opt/fedibbs/.venv/bin/python -m fedibbs serve
Restart=on-failure
RestartSec=5
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full

[Install]
WantedBy=multi-user.target
```

Stop any copy that's already running, then start the service:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now fedibbs
systemctl status fedibbs
```

`sudo journalctl -u fedibbs -n 50` shows its log. If the proxy answers "502 Bad Gateway", fedibbs isn't
running or isn't on the port the proxy uses, and the log usually says why. Run the other commands as the
same user, from `/opt/fedibbs`: `sudo -u fedibbs .venv/bin/python -m fedibbs reset-link <username>`.

### Upgrading

Stop the server, update the code (`git pull`, then `pip install -e .` again in case the dependencies
changed), and start it. If the new version changes the database, the server first copies it next to
itself (`fedibbs.db.backup-<date>-<time>`) and then upgrades it. Keep the backup until you're happy
with the new version: to go back, stop the server, replace `fedibbs.db` with the backup and run the
older code. The server refuses to start on a database that a newer version has already upgraded.

With the systemd service above:

```sh
cd /opt/fedibbs
sudo systemctl stop fedibbs
sudo -u fedibbs git pull
sudo -u fedibbs .venv/bin/python -m pip install --no-cache-dir -e .
sudo systemctl start fedibbs
```

Databases from before fedibbs used migrations are upgraded the same way.

### Moving to a new address

Users, subforums and posts store the address they were created under (`base_url`), so data made
while testing on `http://localhost:8000` keeps showing `@localhost:8000` after you set a real
`base_url`. To move it: stop the server, set the new `base_url` in `config.toml`, then run, from the
directory you run the server from:

```sh
python -m fedibbs change-url http://localhost:8000 --dry-run   # show what would change
python -m fedibbs change-url http://localhost:8000             # back up the database, then rewrite it
```

Only do this for an address no other server has seen. Servers that already federated with the old
address keep their copies under it.

## Tests

```sh
.venv/bin/python -m pytest -q
```

`tests/test_migrations.py` checks that the migrations build exactly the schema in `models.py`, so a
model change without a migration fails the tests.

`tests/test_federation.py` starts **two real fedibbs servers** on random local ports. They talk to
each other over signed HTTP. The test checks discovery, follow/accept, backfill, replies in both
directions, posting a thread to a remote subforum, edits and their history, holding a server's
posts for approval, moving a thread, and federated lock, pin, delete and ban.

## Translating

Each language is one gettext file, `fedibbs/translations/<code>/messages.po`, which any text editor or
a program like Poedit can open. To start a new one, say Spanish:

```sh
.venv/bin/python -m fedibbs translations --add es
```

Fill in the `msgstr` lines, keeping `%(name)s` parts and HTML tags as they are, and restart the server.
There's nothing to compile. Texts left empty show in English, so a partial translation is fine.

In the code, text for readers is English and goes through `_("…")`, or `ngettext("%(num)s reply",
"%(num)s replies", n)` for counts; `N_("…")` marks a label that `tr()` translates where it's shown.
After changing any, run `python -m fedibbs translations` to update the files; the tests fail until you do.
What's kept or sent to other servers (moderation log reasons, reports) stays English.

## Changing the database

Every change to `models.py` that changes the schema needs a migration:

```sh
.venv/bin/python -m fedibbs new-migration "add bookmarks"
```

This compares the models with a scratch database built from the existing migrations (your own
database isn't touched) and writes `fedibbs/migrations/versions/NNNN_add_bookmarks.py`. Read it
before committing: it can't tell a
rename from a drop and an add, it doesn't move data, and a new column that can't be empty needs a
`server_default` for the rows already there. `--empty` writes a blank migration for data changes.
SQLite can't change most columns in place, so migrations use Alembic's batch mode, which rebuilds the
table; fedibbs turns foreign keys off while migrations run so rebuilding a table doesn't delete the
rows that point at it. Don't edit a migration once it has been released; add another.

## Layout

```
fedibbs/
  app.py            FastAPI app, middleware, error pages
  config.py         settings from config.toml / environment
  models.py         SQLAlchemy models (users, subforums, threads, posts, bans, deliveries, …)
  db.py             engine, sessions, running migrations
  migrations/       Alembic migrations (versions/0001_baseline.py, 0002_…, …)
  services.py       domain logic + permission checks (used by the web UI)
  content.py        Markdown rendering, HTML sanitizing
  search.py         full-text search index (FTS5), kept up to date by ORM events
  revisions.py      edit history, saved by ORM events
  ratelimit.py      counting wrong passwords, discover-page fetches and guest page views
  discovery.py      the network directory: finding and crawling other servers
  filters.py        blocked and held word matching
  previews.py       link previews: choosing the link, fetching, image thumbnails
  i18n.py           the interface in other languages
  translate.py      updating the translation files from the code
  translations/     one messages.po per language
  themes.py         the colour themes readers can pick (their colours are in static/style.css)
  brand.py          the ring icon (favicon, SVG and PNG) in the site's accent colour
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

The smilies in `fedibbs/static/smilies/` were drawn for fedibbs by `fedibbs/smilies.py`
(`python -m fedibbs make-smilies` redraws them), so they're public domain too. phpBB's smilies
weren't used: they're under the GPL, which crediting alone doesn't satisfy and which would conflict
with the Unlicense. The emoji chooser inserts Unicode characters, which each reader's own system
draws.

## Known limitations / next steps

- A subforum needs at least one moderator with an account here, and only its moderators here can
  add others: an `Add` to the list of moderators from another server is ignored.
- Likes only, no downvotes (an incoming `Dislike` is ignored). A user's "likes received" counts only the
  likes this server has seen, so a remote user's total can be lower here than on their home server.
- Attachments are stored in the database, which suits small files (the default limit is 2 MB).
- Search uses an English stemmer, so other languages match exact words only.
- Report outcomes: Lemmy 1.0 sends `Resolve` when its moderators handle a report we sent, which
  marks it resolved here. Older Lemmy versions and other servers don't say, so those reports stay open
  here until someone closes them.
- Lifting a Lemmy site ban lifts the suspension here even if an admin here had also suspended the
  user.
- Polls: Lemmy has none, so Lemmy users see a poll's options as a list and vote here, which needs
  an account here. Counts on other servers update when they fetch the thread again. Options can't be
  edited after posting, and drafts don't keep a poll.
- Attachments: Lemmy shows only a post's first attachment (as its link or image). Drafts don't keep files.
- Private messages: local messages can't be edited or deleted after sending. Leaving a group
  conversation only hides it; people can't be added to one after it starts (except by a remote member
  writing to more people). Servers that keep their own copies of messages sent there don't hear that
  you deleted a conversation here. Read receipts aren't federated, so "read" only shows for
  conversations with people on this server.
- Signatures are published as a `signature` property (HTML, namespace `https://github.com/153/fedibbs/ns#`)
  on the user's actor, so other fedibbs servers show them. Lemmy, Mastodon and others ignore it.
- No account migration (`Move`) yet. A deleted account's attachments in posts it keeps stay, and
  servers that were offline when it was deleted aren't told again.
- Banned addresses only cover what this server sees; anyone can change address, so they're a speed
  bump, not a wall.
- Merges and splits aren't sent out, since Lemmy and other servers have nothing like them: they keep
  showing the threads as they were. New replies there still land in the right thread here.
- Lemmy and others will see a moved thread as deleted from one community and announced by another;
  they may not show it in the new one.
- Discover page: only fedibbs servers share server lists; nothing is learned from Lemmy's, Mbin's
  or Mastodon's lists of the servers they federate with.
- Atom feeds of NSFW subforums and their threads are only served to a browser that's opted in to
  NSFW content. Feed readers don't send the login cookie, so they can't follow those feeds.
- SQLite is fine for a small to medium instance. Moving to Postgres means changing the engine URL;
  the migrations are Alembic's, but they have only been run on SQLite.
- No email yet, so there is no "forgot password" link on the login page: an admin makes reset links.
- Tested in both directions against real Lemmy (0.19.22), Mastodon (5.0.2) and Mbin (1.11.2)
  servers on a private network, not yet against other software. Two things Lemmy doesn't do: its own
  communities don't accept pins from moderators on other servers (one made here shows only here), and
  it sends reports only to the community's and the author's servers, so someone here who moderates a
  Lemmy community doesn't get the reports its users make.
- Reports passed on to moderators on other servers come from an account called `reports.bot`, not
  from whoever made them.
