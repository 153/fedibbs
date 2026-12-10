"""ActivityPub federation layer."""

AS_PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
PUBLIC_ALIASES = {AS_PUBLIC, "as:Public", "Public"}

CONTEXT = [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
        "lemmy": "https://join-lemmy.org/ns#",
        "sensitive": "as:sensitive",
        "stickied": "lemmy:stickied",
        "postingRestrictedToMods": "lemmy:postingRestrictedToMods",
        "featured": {"@id": "http://joinmastodon.org/ns#featured", "@type": "@id"},
        "toot": "http://joinmastodon.org/ns#",
        "Emoji": "toot:Emoji",
        # fedibbs extensions. `signature`: HTML a user wants shown under their posts.
        "fedibbs": "https://github.com/153/fedibbs/ns#",
        "signature": "fedibbs:signature",
    },
]

AP_CONTENT_TYPE = "application/activity+json"
LD_CONTENT_TYPE = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
ACCEPT_HEADER = f"{AP_CONTENT_TYPE}, {LD_CONTENT_TYPE}"


def wants_activitypub(accept: str | None) -> bool:
    if not accept:
        return False
    a = accept.lower()
    return "application/activity+json" in a or "application/ld+json" in a


def as_list(value) -> list:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def id_of(value) -> str | None:
    """Return the id of an object that may be inlined or referenced by URL."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        v = value.get("id")
        return v if isinstance(v, str) else None
    return None
