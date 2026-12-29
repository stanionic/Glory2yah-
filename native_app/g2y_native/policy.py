"""Which mutations may be queued offline (mirrors static/js/g2y-offline.js).

The web PWA queues "safe" mutations in IndexedDB while offline.  The native
client is deliberately stricter: only an explicit allow-list of non-money,
non-auth actions may be queued.  Everything else requires a live connection
and raises :class:`LiveConnectionRequired` instead of being auto-queued.
"""
from __future__ import annotations

import re
import secrets

SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
MUTATING_METHODS = ("POST", "PUT", "PATCH", "DELETE")

OP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,72}$")

# Explicit allow-list: patterns are matched against the path ONLY (no query).
QUEUEABLE_RULES = (
    re.compile(r"^/cart/add/[A-Za-z0-9_-]+$"),
    re.compile(r"^/cart/update/\d+$"),
    re.compile(r"^/cart/remove/\d+$"),
    re.compile(r"^/api/notifications/\d+/read$"),
    re.compile(r"^/api/notifications/read-all$"),
    re.compile(r"^/api/ads/[A-Za-z0-9_-]+/like$"),
)

# Money movements, auth/OTP, admin: never queued, never cached as GET either.
MONEY_SEGMENTS = frozenset({
    "pay", "payment", "payments", "checkout", "withdraw", "withdrawals",
    "transfer", "transfers", "renew", "renewal", "purchase", "buy",
    "subscribe", "send", "tip", "donate",
})

NEVER_QUEUE_PREFIXES = (
    "/auth/", "/admin", "/socket.io", "/callmebot", "/pwa/api",
    "/api/auth/",
)
NEVER_QUEUE_SUBSTRINGS = ("/otp", "/verify", "/session", "/socket.io")
NEVER_CACHE_PREFIXES = ("/auth/", "/admin", "/socket.io", "/pwa/api")


def make_op_id():
    """Generate an idempotency id accepted by the server ledger."""
    return "op_" + secrets.token_urlsafe(18)


def path_only(path):
    """Return the normalized path component (query/fragment stripped)."""
    raw = (path or "").strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        # Absolute URLs are not accepted for API calls; classify conservatively.
        raw = "/" + raw.split("://", 1)[1].split("/", 1)[-1]
    raw = raw.split("#", 1)[0].split("?", 1)[0]
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw


def is_never_cache_get(path):
    p = path_only(path)
    return any(p.startswith(prefix) for prefix in NEVER_CACHE_PREFIXES) or p in (
        "/sw.js",
        "/checkout",
    )


def is_never_queue(method, path):
    """True for sensitive/non-idempotent mutations that must stay live."""
    method = (method or "").upper()
    if method in SAFE_METHODS:
        return False
    p = path_only(path)
    if any(p.startswith(prefix) for prefix in NEVER_QUEUE_PREFIXES):
        return True
    if p == "/auth":
        return True
    if any(part in p for part in NEVER_QUEUE_SUBSTRINGS):
        return True
    segments = [seg.lower() for seg in p.split("/") if seg]
    if any(seg in MONEY_SEGMENTS for seg in segments):
        return True
    return False


def is_queueable_mutation(method, path):
    """Only allow-listed, non-sensitive mutations may be stored in the outbox."""
    method = (method or "").upper()
    if method not in MUTATING_METHODS:
        return False
    # Every allow-listed Flask endpoint is POST-only; queueing e.g. a PUT or
    # DELETE to the same path would replay into a 405 Method Not Allowed.
    if method != "POST":
        return False
    if is_never_queue(method, path):
        return False
    p = path_only(path)
    return any(rule.match(p) for rule in QUEUEABLE_RULES)


def requires_live_connection(method, path):
    """True when an offline attempt must be refused instead of queued."""
    method = (method or "").upper()
    if method in SAFE_METHODS:
        return False
    return not is_queueable_mutation(method, path)
