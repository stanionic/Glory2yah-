"""Small stdlib HTML helpers for the few server-rendered pages we cache."""
from __future__ import annotations

import html as _html
import re

_ATTR_RE = re.compile(r'([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*"([^"]*)"|'
                      r"([A-Za-z_:][-A-Za-z0-9_:.]*)\s*=\s*'([^']*)'")
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")


def _attrs(tag):
    out = {}
    for m in _ATTR_RE.finditer(tag or ""):
        name = (m.group(1) or m.group(3) or "").lower()
        value = m.group(2) if m.group(2) is not None else (m.group(4) or "")
        if name:
            out[name] = _html.unescape(value)
    return out


def strip_tags(fragment):
    """Remove tags, unescape entities and collapse whitespace."""
    text = _TAG_RE.sub(" ", fragment or "")
    text = _html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def extract_csrf_token(html):
    """Extract Flask-WTF's CSRF token from a rendered page.

    Checks ``<meta name="csrf-token" content="...">`` first (present in
    base.html on every page) and falls back to the hidden login form input.
    """
    text = html or ""
    for tag_match in re.finditer(r"<meta\b[^>]*>", text, flags=re.IGNORECASE):
        attrs = _attrs(tag_match.group(0))
        if attrs.get("name", "").lower() == "csrf-token" and attrs.get("content"):
            return attrs["content"].strip()
    for tag_match in re.finditer(r"<input\b[^>]*>", text, flags=re.IGNORECASE):
        attrs = _attrs(tag_match.group(0))
        if attrs.get("name") == "csrf_token" and attrs.get("value"):
            return attrs["value"].strip()
    return ""


def parse_mennen_trips(html):
    """Parse /mennenm/my-trips cards into plain dicts.

    Returns an empty list for the page's empty state or if the markup changes
    (the native client degrades gracefully rather than crashing).
    """
    text = html or ""
    trips = []
    pattern = re.compile(
        r'<a\b[^>]*href="[^"]*/mennenm/trip/(\d+)"[^>]*>(.*?)</a>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(text):
        trip_id = int(match.group(1))
        block = match.group(2)
        route_m = re.search(
            r'<div[^>]*class="[^"]*mn-trip-route[^"]*"[^>]*>(.*?)</div>',
            block,
            flags=re.IGNORECASE | re.DOTALL,
        )
        meta_m = re.search(
            r'<div[^>]*class="[^"]*mn-trip-meta[^"]*"[^>]*>(.*?)</div>',
            block,
            flags=re.IGNORECASE | re.DOTALL,
        )
        price_m = re.search(
            r'<div[^>]*class="[^"]*mn-trip-price[^"]*"[^>]*>(.*?)</div>',
            block,
            flags=re.IGNORECASE | re.DOTALL,
        )
        chip_m = re.search(
            r'class="[^"]*mn-chip\s+([A-Za-z0-9_-]+)[^"]*"',
            block,
            flags=re.IGNORECASE,
        )
        trips.append({
            "trip_id": trip_id,
            "route": strip_tags(route_m.group(1)) if route_m else f"Vwayaj #{trip_id}",
            "meta": strip_tags(meta_m.group(1)) if meta_m else "",
            "price": strip_tags(price_m.group(1)) if price_m else "",
            "status": (chip_m.group(1).lower() if chip_m else ""),
        })
    # The same trip id can never repeat, but guard against nested anchors.
    seen = set()
    unique = []
    for trip in trips:
        if trip["trip_id"] in seen:
            continue
        seen.add(trip["trip_id"])
        unique.append(trip)
    return unique


def parse_konferans_showcase(html):
    """Parse the public media showcase tiles from /konferans/."""
    text = html or ""
    items = []
    pattern = re.compile(
        r'<div\b[^>]*class="[^"]*konf-scroll-item[^"]*"[^>]*>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    for match in pattern.finditer(text):
        attrs = _attrs(match.group(0))
        title = (attrs.get("data-title") or "").strip()
        url = (attrs.get("data-url") or "").strip()
        if not title and not url:
            continue
        items.append({
            "type": (attrs.get("data-type") or "").strip().lower(),
            "title": title or "Medya",
            "description": (attrs.get("data-description") or "").strip(),
            "room": (attrs.get("data-room") or "").strip(),
            "url": url,
            "created": (attrs.get("data-created") or "").strip(),
            "size": (attrs.get("data-size") or "").strip(),
        })
    return items
