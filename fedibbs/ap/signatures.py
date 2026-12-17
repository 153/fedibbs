"""HTTP Signatures (draft-cavage-http-signatures-12), as used across the fediverse, and checking
their successor, HTTP Message Signatures (RFC 9421), which Mastodon has begun to send."""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from typing import Callable, Mapping
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from ..config import settings

MAX_CLOCK_SKEW_SECONDS = 12 * 3600


class SignatureError(Exception):
    pass


def digest_header(body: bytes) -> str:
    return "SHA-256=" + base64.b64encode(hashlib.sha256(body).digest()).decode()


def _request_target(method: str, url: str) -> str:
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return f"{method.lower()} {path}"


def sign_request(
    method: str,
    url: str,
    key_id: str,
    private_pem: str,
    body: bytes | None = None,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return the headers (Host, Date, [Digest], Signature) to attach to a request."""
    headers: dict[str, str] = dict(extra_headers or {})
    headers["Host"] = urlsplit(url).netloc
    headers["Date"] = format_datetime(datetime.now(timezone.utc), usegmt=True)
    signed = ["(request-target)", "host", "date"]
    if body is not None:
        headers["Digest"] = digest_header(body)
        signed.append("digest")
        if "Content-Type" in headers:
            signed.append("content-type")

    lower = {k.lower(): v for k, v in headers.items()}
    lines = []
    for h in signed:
        if h == "(request-target)":
            lines.append(f"(request-target): {_request_target(method, url)}")
        else:
            lines.append(f"{h}: {lower[h]}")
    signing_string = "\n".join(lines).encode()

    key = serialization.load_pem_private_key(private_pem.encode(), password=None)
    sig = key.sign(signing_string, padding.PKCS1v15(), hashes.SHA256())
    headers["Signature"] = (
        f'keyId="{key_id}",algorithm="rsa-sha256",'
        f'headers="{" ".join(signed)}",'
        f'signature="{base64.b64encode(sig).decode()}"'
    )
    return headers


_PARAM_RE = re.compile(r'(\w+)="([^"]*)"')


def parse_signature_header(value: str) -> dict[str, str]:
    params = dict(_PARAM_RE.findall(value))
    if "keyId" not in params or "signature" not in params:
        raise SignatureError("malformed Signature header")
    return params


def verify_request(
    method: str,
    path_and_query: str,
    headers: Mapping[str, str],
    body: bytes | None,
    get_public_key: Callable[[str, bool], str | None],
) -> str:
    """Verify an incoming request's signature.

    `headers` must be case-insensitive (Starlette's Headers is).
    `get_public_key(key_id, refresh)` returns the PEM for key_id; it is called a
    second time with refresh=True if the first verification fails (key rotation).
    Returns the verified keyId.
    """
    sig_header = headers.get("signature")
    if not sig_header:
        raise SignatureError("missing Signature header")
    if headers.get("signature-input"):
        return _verify_message_signature(method, path_and_query, headers, body, get_public_key)
    params = parse_signature_header(sig_header)
    key_id = params["keyId"]
    signed_headers = params.get("headers", "date").lower().split()

    if body is not None and len(body) > 0:
        if "digest" not in signed_headers:
            raise SignatureError("Digest header not signed")
        digest = headers.get("digest", "")
        expected = digest_header(body)
        if not any(d.strip() == expected for d in digest.split(",")):
            raise SignatureError("Digest mismatch")

    now = datetime.now(timezone.utc)
    if "date" in signed_headers:
        try:
            date = parsedate_to_datetime(headers.get("date", ""))
        except (TypeError, ValueError):
            raise SignatureError("bad Date header")
        if abs((now - date).total_seconds()) > MAX_CLOCK_SKEW_SECONDS:
            raise SignatureError("Date outside allowed window")
    elif "(created)" not in signed_headers:
        raise SignatureError("neither date nor (created) is signed")

    lines = []
    for h in signed_headers:
        if h == "(request-target)":
            lines.append(f"(request-target): {method.lower()} {path_and_query}")
        elif h == "(created)":
            created = params.get("created")
            if not created or abs(now.timestamp() - int(created)) > MAX_CLOCK_SKEW_SECONDS:
                raise SignatureError("bad (created)")
            lines.append(f"(created): {created}")
        elif h == "(expires)":
            expires = params.get("expires")
            if not expires or int(float(expires)) < now.timestamp():
                raise SignatureError("signature expired")
            lines.append(f"(expires): {expires}")
        else:
            value = headers.get(h)
            if value is None:
                raise SignatureError(f"signed header missing: {h}")
            lines.append(f"{h}: {value}")
    signing_string = "\n".join(lines).encode()

    try:
        signature = base64.b64decode(params["signature"])
    except ValueError:
        raise SignatureError("signature is not base64")

    return _check(key_id, signature, signing_string, get_public_key)


# ---- RFC 9421 ------------------------------------------------------------------

_ITEM = r'"[^"]*"'
_SIG_PARAM = r';\s*[a-z*][a-z0-9_.*-]*(?:=(?:"[^"]*"|[^;,\s"]+))?'
_INPUT_RE = re.compile(rf'(?:^|,)\s*([a-z*][a-z0-9_.*-]*)=(\(\s*((?:{_ITEM}\s*)*)\)((?:{_SIG_PARAM})*))')
_SIG_PARAM_RE = re.compile(r';\s*([a-z*][a-z0-9_.*-]*)=(?:"([^"]*)"|([^;,\s"]+))')
_SIG_RE = re.compile(r'(?:^|,)\s*([a-z*][a-z0-9_.*-]*)=:([A-Za-z0-9+/=]*):')


def _verify_message_signature(method: str, path_and_query: str, headers: Mapping[str, str], body: bytes | None,
                              get_public_key: Callable[[str, bool], str | None]) -> str:
    """The one signature on a request, made with an RSA key (what actors here are known to have)."""
    signatures = dict(_SIG_RE.findall(headers["signature"]))
    found = [m for m in _INPUT_RE.finditer(headers["signature-input"]) if m[1] in signatures]
    if not found:
        raise SignatureError("malformed Signature-Input header")
    label, signature_params, items, raw_params = found[0].groups()
    components = re.findall(r'"([^"]*)"', items)
    params = {k: quoted or bare for k, quoted, bare in _SIG_PARAM_RE.findall(raw_params)}
    key_id = params.get("keyid")
    if not key_id:
        raise SignatureError("signature has no keyid")
    if params.get("alg", "rsa-v1_5-sha256") != "rsa-v1_5-sha256":
        raise SignatureError(f"unsupported signature algorithm: {params['alg']}")

    now = datetime.now(timezone.utc).timestamp()
    try:
        created, expires = int(params["created"]), int(params.get("expires", "0"))
    except (KeyError, ValueError):
        raise SignatureError("signature has no valid creation time")
    if abs(now - created) > MAX_CLOCK_SKEW_SECONDS or (expires and expires < now):
        raise SignatureError("signature expired")

    if "@method" not in components or not {"@target-uri", "@path", "@request-target"} & set(components):
        raise SignatureError("the request's method and address aren't signed")
    if "@target-uri" not in components and not {"@authority", "host"} & set(components):
        raise SignatureError("the request's host isn't signed")
    if body:
        if "content-digest" not in components:
            raise SignatureError("Content-Digest header not signed")
        expected = f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"
        if not any(d.strip() == expected for d in headers.get("content-digest", "").split(",")):
            raise SignatureError("Content-Digest mismatch")

    base = urlsplit(settings.base_url)
    path, _, query = path_and_query.partition("?")
    derived = {"@method": method.upper(), "@target-uri": f"{base.scheme}://{base.netloc}{path_and_query}",
               "@authority": base.netloc.lower(), "@scheme": base.scheme, "@path": path, "@query": f"?{query}",
               "@request-target": path_and_query}
    lines = []
    for c in components:
        value = derived.get(c) if c.startswith("@") else headers.get(c)
        if value is None:
            raise SignatureError(f"signed component missing: {c}")
        lines.append(f'"{c}": {value.strip()}')
    lines.append(f'"@signature-params": {signature_params}')
    try:
        signature = base64.b64decode(signatures[label])
    except ValueError:
        raise SignatureError("signature is not base64")
    return _check(key_id, signature, "\n".join(lines).encode(), get_public_key)


def _check(key_id: str, signature: bytes, signing_string: bytes,
           get_public_key: Callable[[str, bool], str | None]) -> str:
    for refresh in (False, True):
        pem = get_public_key(key_id, refresh)
        if not pem:
            continue
        try:
            pub = serialization.load_pem_public_key(pem.encode())
            pub.verify(signature, signing_string, padding.PKCS1v15(), hashes.SHA256())
            return key_id
        except (InvalidSignature, ValueError, TypeError):
            continue
    raise SignatureError("signature verification failed")
