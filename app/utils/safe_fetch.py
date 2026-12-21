"""Server-side fetching of USER-SUPPLIED URLs without letting the server be used to reach internal networks (SSRF).

Rules: http/https only; ports 80/443 only; no credentials in the URL; the host must resolve ONLY to public addresses
(IP literals included: 127.0.0.1, 10.x, 169.254.169.254, ::1, ::ffff:127.0.0.1, 0x7f000001 ... all refused); redirects are
followed manually (max 3) and EVERY hop is validated again; the body is read in a stream with a hard size cap; only HTML.
Known limit: DNS is resolved again by the HTTP client at connect time (DNS rebinding) - this closes the direct cases.
"""
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

import requests

MAX_BYTES = 512 * 1024
MAX_REDIRECTS = 3
TIMEOUT = 6
_BAD_CHARS = re.compile(r'[\s\x00-\x1f\x7f\\]')
_INTERNAL_SUFFIXES = ('.internal', '.local', '.lan', '.localdomain', '.home.arpa')
_ALLOWED_PORTS = (None, 80, 443)


class UnsafeURL(Exception):
    """The URL points somewhere a user-supplied URL must never be fetched from."""


def _is_public_ip(ip):
    if getattr(ip, 'ipv4_mapped', None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def assert_public_http_url(url, resolver=None):
    resolver = resolver or socket.getaddrinfo
    url = (url or '').strip()
    if not url or len(url) > 2048 or _BAD_CHARS.search(url):
        raise UnsafeURL('URL envalid')
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise UnsafeURL('URL envalid')
    if parts.scheme.lower() not in ('http', 'https') or not host or parts.username or parts.password:
        raise UnsafeURL('URL envalid')
    if port not in _ALLOWED_PORTS:
        raise UnsafeURL('Pò sa a pa otorize')
    host = host.rstrip('.').lower()
    if host == 'localhost' or host.endswith(_INTERNAL_SUFFIXES):
        raise UnsafeURL('Adrès entèn pa otorize')
    try:
        addrs = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            addrs = [ipaddress.ip_address(i[4][0]) for i in resolver(host, port or 80, type=socket.SOCK_STREAM)]
        except (OSError, ValueError):
            raise UnsafeURL('Adrès la pa rezoud')
    if not addrs or not all(_is_public_ip(a) for a in addrs):
        raise UnsafeURL('Adrès entèn pa otorize')
    return url


def _http_get(url, headers, timeout):
    return requests.get(url, headers=headers, timeout=timeout, allow_redirects=False, stream=True)


def fetch_html(url, resolver=None, http_get=None):
    """Return (final_url, html_bytes). Raises UnsafeURL or requests.RequestException."""
    http_get = http_get or _http_get
    headers = {'User-Agent': 'Mozilla/5.0 (compatible; Glory2YahPubLinkPreview/1.0)', 'Accept': 'text/html,application/xhtml+xml'}
    current = assert_public_http_url(url, resolver)
    for _ in range(MAX_REDIRECTS + 1):
        resp = http_get(current, headers, TIMEOUT)
        try:
            if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get('Location'):
                current = assert_public_http_url(urljoin(current, resp.headers['Location']), resolver)   # re-check EVERY hop
                continue
            resp.raise_for_status()
            ctype = (resp.headers.get('Content-Type') or '').lower()
            if 'html' not in ctype:
                raise UnsafeURL('Se pa yon paj web')
            body = b''
            for chunk in resp.iter_content(chunk_size=16384):
                body += chunk
                if len(body) >= MAX_BYTES:
                    body = body[:MAX_BYTES]
                    break
            return current, body
        finally:
            try:
                resp.close()
            except Exception:
                pass
    raise UnsafeURL('Twòp redireksyon')
