"""Social-network link preview: members only, SSRF-safe, size-capped, and it works when the dependency is installed."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'link-preview-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.user import User
from app.utils import safe_fetch

PUBLIC = [(2, 1, 6, '', ('93.184.216.34', 80))]
PRIVATE = [(2, 1, 6, '', ('10.0.0.5', 80))]


class FakeResp:
    def __init__(self, status=200, headers=None, body=b'', chunks=None):
        self.status_code, self.headers = status, headers or {'Content-Type': 'text/html; charset=utf-8'}
        self._body, self.closed = body, False

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(str(self.status_code))

    def iter_content(self, chunk_size=1):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def member(app):
    with app.app_context():
        u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='lp' + uuid.uuid4().hex[:8], name='L',
                 auth_provider='whatsapp', is_active=True)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        uid = u.id
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c


@pytest.fixture()
def no_network(monkeypatch):
    """Any real outbound HTTP call is a test failure."""
    import requests

    def boom(*a, **k):
        raise AssertionError('the server tried to make a real HTTP request')
    monkeypatch.setattr(requests, 'get', boom)
    monkeypatch.setattr(requests.Session, 'get', boom)
    monkeypatch.setattr(requests.adapters.HTTPAdapter, 'send', boom)


def test_visitors_cannot_use_the_server_as_a_fetcher(app, no_network):
    r = app.test_client().get('/api/posts/preview-url?url=https://example.com/')
    assert r.status_code in (302, 401)                                     # redirected to login, nothing fetched


@pytest.mark.parametrize('url', [
    'http://127.0.0.1/', 'http://localhost/', 'http://LOCALHOST./', 'http://169.254.169.254/latest/meta-data/',
    'http://10.0.0.5/', 'http://192.168.1.1/', 'http://172.16.0.1/', 'http://[::1]/', 'http://[::ffff:127.0.0.1]/',
    'http://0.0.0.0/', 'http://2130706433/', 'http://0x7f000001/', 'http://user:pass@example.com/',
    'http://example.com:6379/', 'http://example.com:5432/', 'ftp://example.com/', 'file:///etc/passwd',
    'javascript:alert(1)', 'http://service.internal/', 'http://db.local/', 'http://exa mple.com/'])
def test_internal_or_odd_urls_are_refused_and_nothing_is_fetched(member, no_network, url):
    r = member.get('/api/posts/preview-url', query_string={'url': url})
    assert r.status_code == 400 and r.get_json()['success'] is False


def test_a_public_name_that_resolves_to_a_private_address_is_refused(member, no_network, monkeypatch):
    monkeypatch.setattr(safe_fetch.socket, 'getaddrinfo', lambda *a, **k: PRIVATE)
    assert member.get('/api/posts/preview-url', query_string={'url': 'http://sneaky.example.com/'}).status_code == 400


def test_a_redirect_to_an_internal_address_is_blocked_at_the_hop(monkeypatch):
    monkeypatch.setattr(safe_fetch.socket, 'getaddrinfo', lambda *a, **k: PUBLIC)
    calls = []

    def http_get(url, headers, timeout):
        calls.append(url)
        return FakeResp(302, {'Location': 'http://169.254.169.254/latest/meta-data/'})
    with pytest.raises(safe_fetch.UnsafeURL):
        safe_fetch.fetch_html('http://example.com/', http_get=http_get)
    assert calls == ['http://example.com/']                                # the internal hop was never requested


def test_redirect_loops_and_non_html_and_oversized_bodies(monkeypatch):
    monkeypatch.setattr(safe_fetch.socket, 'getaddrinfo', lambda *a, **k: PUBLIC)
    with pytest.raises(safe_fetch.UnsafeURL):
        safe_fetch.fetch_html('http://example.com/', http_get=lambda u, h, t: FakeResp(302, {'Location': '/again'}))
    with pytest.raises(safe_fetch.UnsafeURL):
        safe_fetch.fetch_html('http://example.com/', http_get=lambda u, h, t: FakeResp(200, {'Content-Type': 'application/zip'}, b'PK'))
    big = b'<html><head><title>T</title></head><body>' + b'x' * (3 * safe_fetch.MAX_BYTES)
    resp = FakeResp(200, body=big)
    final, body = safe_fetch.fetch_html('http://example.com/', http_get=lambda u, h, t: resp)
    assert len(body) == safe_fetch.MAX_BYTES and resp.closed


def test_a_real_public_page_returns_clean_metadata(member, monkeypatch):
    monkeypatch.setattr(safe_fetch.socket, 'getaddrinfo', lambda *a, **k: PUBLIC)
    html = (b'<html><head><title>Fallback</title><meta property="og:title" content="Gloire a Dieu">'
            b'<meta property="og:description" content="Culte <b>de dimanche</b>">'
            b'<meta property="og:image" content="javascript:alert(1)"></head><body></body></html>')
    monkeypatch.setattr(safe_fetch, '_http_get', lambda u, h, t: FakeResp(200, body=html))
    r = member.get('/api/posts/preview-url', query_string={'url': 'https://eglise.example.com/culte'})
    d = r.get_json()
    assert r.status_code == 200 and d['success'] is True
    m = d['metadata']
    assert m['title'] == 'Gloire a Dieu' and m['site_name'] == 'eglise.example.com'
    assert m['image'] == '', 'a javascript: image URL must never be returned'
    assert '<b>' not in m['description']


def test_youtube_shortcut_still_needs_no_network(member, no_network):
    r = member.get('/api/posts/preview-url', query_string={'url': 'https://youtu.be/dQw4w9WgXcQ'})
    assert r.status_code == 200 and r.get_json()['metadata']['type'] == 'youtube'


def test_beautifulsoup_is_declared_in_requirements():
    reqs = open(os.path.join(ROOT, 'requirements.txt'), encoding='utf-8').read().lower()
    assert 'beautifulsoup4' in reqs, 'bs4 is imported by the link preview: it must be installed in production'
