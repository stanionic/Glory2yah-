"""GLORYAH IA + external OpenAI-compatible LLM (FreeLLMAPI or any): quotas, budget, fallback, privacy."""
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'gloryah-llm-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.gloryah_ia_usage import GloryahIAUsage
from app.models.user import User

SECRET = 'sk-test-super-secret'


class _Upstream:
    mode = 'ok'            # ok | 503 | slow | garbage
    seen = []


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        _Upstream.seen.append({'body': body, 'auth': self.headers.get('Authorization')})
        if _Upstream.mode == 'slow':
            time.sleep(3)
        if _Upstream.mode == '503':
            self.send_response(503); self.end_headers(); self.wfile.write(b'{}'); return
        payload = b'not json' if _Upstream.mode == 'garbage' else json.dumps({
            'choices': [{'message': {'content': 'Bonjou! Mwen se GlorYah IA.'}}],
            'usage': {'total_tokens': 42}}).encode()
        self.send_response(200); self.send_header('Content-Type', 'application/json'); self.end_headers()
        self.wfile.write(payload)


@pytest.fixture(scope='module')
def upstream():
    srv = HTTPServer(('127.0.0.1', 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{srv.server_port}/v1'
    srv.shutdown()


@pytest.fixture()
def app(upstream):
    _Upstream.mode, _Upstream.seen = 'ok', []
    a = create_app('testing')
    a.config.update(WTF_CSRF_ENABLED=False, LLM_BASE_URL=upstream, LLM_API_KEY=SECRET, LLM_TIMEOUT=1.5,
                    GLORYAH_IA_DAILY_QUOTA=3, GLORYAH_IA_MONTHLY_TOKEN_BUDGET=0)
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _member(app, admin=False):
    with app.app_context():
        u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='g' + uuid.uuid4().hex[:10], name='G',
                 auth_provider='whatsapp', is_active=True, is_admin=admin)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        c = app.test_client()
        uid, wa, pseudo = u.id, u.whatsapp, u.pseudo
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c, uid, wa, pseudo


def _ask(c, text='Bonjou, kijan ou ye?'):
    return c.post('/gloryah-ia/chat', json={'prompt': text, 'mode': 'chat'})


def test_uses_the_external_model_and_records_tokens(app):
    c, uid, *_ = _member(app)
    r = _ask(c)
    d = r.get_json()
    assert r.status_code == 200 and d['source'] == 'llm' and 'GlorYah' in d['response'] and d['remaining'] == 2
    with app.app_context():
        row = GloryahIAUsage.query.filter_by(user_id=uid).one()
        assert (row.requests, row.tokens) == (1, 42)


def test_privacy_only_the_prompt_is_sent_and_the_key_never_comes_back(app):
    c, uid, wa, pseudo = _member(app)
    r = _ask(c, 'Kisa Glory2YahPub ye?')
    sent = _Upstream.seen[-1]
    blob = json.dumps(sent['body'])
    assert sent['auth'] == f'Bearer {SECRET}'
    assert wa not in blob and pseudo not in blob and str(uid) not in sent['body'].get('user', '')
    assert [m['role'] for m in sent['body']['messages']] == ['system', 'user']
    assert SECRET not in r.get_data(as_text=True)


def test_daily_quota_returns_429_and_admin_is_unlimited(app):
    c, *_ = _member(app)
    assert [_ask(c).status_code for _ in range(3)] == [200, 200, 200]
    r = _ask(c)
    assert r.status_code == 429 and r.get_json()['quota_exceeded'] is True
    admin, *_ = _member(app, admin=True)
    assert all(_ask(admin).status_code == 200 for _ in range(5))


@pytest.mark.parametrize('mode', ['503', 'garbage', 'slow'])
def test_falls_back_to_the_local_engine_and_does_not_burn_quota(app, mode):
    _Upstream.mode = mode
    c, uid, *_ = _member(app)
    r = _ask(c)
    d = r.get_json()
    assert r.status_code == 200 and d['source'] == 'fallback' and d['response']
    with app.app_context():
        row = GloryahIAUsage.query.filter_by(user_id=uid).first()
        assert row is None or row.requests == 0                    # failed external call is refunded


def test_monthly_token_budget_switches_to_the_local_engine(app):
    app.config['GLORYAH_IA_MONTHLY_TOKEN_BUDGET'] = 50
    c, *_ = _member(app)
    assert _ask(c).get_json()['source'] == 'llm'                   # 42 tokens used (< 50)
    assert _ask(c).get_json()['source'] == 'llm'                   # 84 >= 50 after this call
    d = _ask(c).get_json()
    assert d['source'] == 'fallback'                               # budget spent: no more external calls
    assert len(_Upstream.seen) == 2


def test_not_configured_means_the_old_behaviour(app):
    app.config.update(LLM_BASE_URL='', LLM_API_KEY='')
    c, *_ = _member(app)
    d = _ask(c).get_json()
    assert d['source'] == 'fallback' and _Upstream.seen == []


def test_validation_and_login_still_enforced(app):
    c, *_ = _member(app)
    assert c.post('/gloryah-ia/chat', json={'prompt': ''}).status_code == 400
    assert c.post('/gloryah-ia/chat', json={'prompt': 'x' * 6000}).status_code == 400
    assert app.test_client().post('/gloryah-ia/chat', json={'prompt': 'a'}).status_code in (302, 401)


def test_chat_works_with_csrf_protection_on_like_in_production(app):
    """Found in a real browser: the chat fetch sent no CSRF token, so every message got an HTML 400
    and the page showed 'JSON.parse: unexpected character'."""
    import re
    app.config['WTF_CSRF_ENABLED'] = True
    c, *_ = _member(app)
    page = c.get('/gloryah-ia/').get_data(as_text=True)
    m = re.search(r"'X-CSRFToken':\s*'([^']+)'", page)
    assert m, 'the chat page must send the CSRF token with its fetch call'
    no_token = c.post('/gloryah-ia/chat', json={'prompt': 'Bonjou', 'mode': 'chat'})
    assert not (no_token.is_json and no_token.get_json().get('success'))  # CSRF really enforced (redirect/400, never an answer)
    ok = c.post('/gloryah-ia/chat', json={'prompt': 'Bonjou', 'mode': 'chat'}, headers={'X-CSRFToken': m.group(1)})
    assert ok.status_code == 200 and ok.get_json()['success'] is True
    assert 'parseError' in page                                           # non-JSON replies no longer show a JSON.parse error


def test_csrf_fetch_guard_is_on_every_base_layout(app):
    """Systemic fix: GLORYAH IA, DOK, marketplace like/cart and saved carts used fetch() POST without a token."""
    app.config['WTF_CSRF_ENABLED'] = True
    c, *_ = _member(app)
    for path in ('/gloryah-ia/', '/dok/', '/'):          # base.html, standalone DOK page, home
        r = c.get(path, follow_redirects=True)
        assert r.status_code == 200, path
        assert 'csrfFetchGuard' in r.get_data(as_text=True), f'{path} must ship the CSRF fetch guard'
