"""Revocable sessions: a copied session/remember cookie must stop working after logout, password change, block."""
import os
import re
import sys
import uuid

import pytest
from sqlalchemy import text

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'session-revocation-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.auth_session import AuthSession
from app.models.user import User

PW = 'Mango2026'


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = True
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _token(c, path):
    h = c.get(path).get_data(as_text=True)
    return (re.search(r'name="csrf_token"[^>]*value="([^"]+)"', h) or re.search(r'<meta name="csrf-token" content="([^"]+)"', h)).group(1)


def _signup(app, admin=False):
    c = app.test_client()
    pseudo = 'rv' + uuid.uuid4().hex[:8]
    c.post('/auth/register', data={'name': 'R', 'pseudo': pseudo, 'whatsapp': '+5093' + str(uuid.uuid4().int)[:7],
                                   'password': PW, 'csrf_token': _token(c, '/auth/register')})
    if admin:
        with app.app_context():
            User.query.filter_by(pseudo=pseudo).one().is_admin = True
            db.session.commit()
    return pseudo


def _login(app, pseudo, password=PW):
    c = app.test_client()
    c.post('/auth/login', data={'identifier': pseudo, 'password': password, 'csrf_token': _token(c, '/auth/login')})
    return c


def _authed(c):
    return c.get('/auth/ads', follow_redirects=False).status_code == 200


def _cookies(c):
    return {ck.name: ck.value for ck in c._cookies.values()} if hasattr(c, '_cookies') else {}


def _replay(app, cookies, names):
    r = app.test_client()
    for n in names:
        r.set_cookie(n, cookies[n])
    return r


def _cookie_jar(c):
    jar = {}
    for ck in c._cookies.values() if isinstance(c._cookies, dict) else c._cookies:
        jar[ck.key] = ck.value
    return jar


def test_login_creates_a_revocable_session_and_a_composite_cookie_identity(app):
    pseudo = _signup(app)
    c = _login(app, pseudo)
    assert _authed(c)
    with app.app_context():
        user = User.query.filter_by(pseudo=pseudo).one()
        rows = AuthSession.query.filter_by(user_id=user.id).all()
        assert len(rows) >= 1 and all(r.revoked_at is None for r in rows)
    with c.session_transaction() as s:
        assert '.' in str(s['_user_id']), 'the session must carry <id>.<sid>, not the bare id'


def test_logout_kills_session_and_remember_cookies_even_when_replayed(app):
    pseudo = _signup(app)
    c = _login(app, pseudo)
    jar = _cookie_jar(c)
    assert 'glory2yah_session' in jar and 'glory2yah_remember' in jar
    c.get('/auth/logout')
    assert not _authed(c)
    for names in (['glory2yah_session'], ['glory2yah_remember'], list(jar)):
        assert not _authed(_replay(app, jar, names)), f'replay of {names} must be refused after logout'


def test_logout_on_one_device_keeps_the_other_device_logged_in(app):
    pseudo = _signup(app)
    phone, laptop = _login(app, pseudo), _login(app, pseudo)
    phone.get('/auth/logout')
    assert not _authed(phone) and _authed(laptop)


def test_password_change_cuts_every_other_device_but_not_the_current_one(app):
    pseudo = _signup(app)
    phone, laptop = _login(app, pseudo), _login(app, pseudo)
    laptop_jar = _cookie_jar(laptop)
    r = phone.post('/auth/profile/change-password', data={'current_password': PW, 'new_password': 'Banane2027!x',
                                                          'csrf_token': _token(phone, '/auth/ads')})
    assert r.status_code == 200 and r.get_json()['success'] is True, r.get_data(as_text=True)[:200]
    assert _authed(phone), 'the device that changed the password stays logged in'
    assert not _authed(laptop) and not _authed(_replay(app, laptop_jar, list(laptop_jar))), 'other devices are cut'


def test_admin_block_ends_the_sessions_already_open(app):
    victim = _signup(app)
    admin = _signup(app, admin=True)
    c = _login(app, victim)
    jar = _cookie_jar(c)
    assert _authed(c)
    a = _login(app, admin)
    with app.app_context():
        uid = User.query.filter_by(pseudo=victim).one().id
    a.post(f'/admin/users/{uid}/toggle', data={'csrf_token': _token(a, '/auth/ads')})
    with app.app_context():
        assert User.query.get(uid).is_active is False
    assert not _authed(c) and not _authed(_replay(app, jar, list(jar))), 'a blocked account must lose its open sessions'


def test_legacy_cookies_are_accepted_by_default_and_refused_when_the_switch_is_off(app):
    pseudo = _signup(app)
    with app.app_context():
        uid = User.query.filter_by(pseudo=pseudo).one().id

    def legacy_client():
        c = app.test_client()
        with c.session_transaction() as s:
            s['_user_id'] = str(uid)          # bare id = a cookie issued before this change
            s['_fresh'] = True
        return c
    assert _authed(legacy_client())            # smooth rollout: existing users are not logged out
    app.config['AUTH_ACCEPT_LEGACY_COOKIES'] = False
    assert not _authed(legacy_client()), 'with the switch off, old/stolen bare-id cookies stop working'


def test_a_forged_or_unknown_session_id_is_refused(app):
    pseudo = _signup(app)
    with app.app_context():
        uid = User.query.filter_by(pseudo=pseudo).one().id
    for bad in (f'{uid}.not-a-real-sid', f'{uid}.', 'abc.def', f'{uid + 999}.x'):
        c = app.test_client()
        with c.session_transaction() as s:
            s['_user_id'] = bad
            s['_fresh'] = True
        assert not _authed(c), bad


def test_deleting_a_user_with_sessions_is_not_blocked_by_foreign_keys(app):
    """PostgreSQL enforces FKs: the new auth_sessions table must cascade, or account deletion would fail."""
    pseudo = _signup(app)
    with app.app_context():
        user = User.query.filter_by(pseudo=pseudo).one()
        db.session.execute(text('PRAGMA foreign_keys=ON'))
        assert AuthSession.query.filter_by(user_id=user.id).count() >= 1
        db.session.delete(user)
        db.session.commit()
        assert AuthSession.query.filter_by(user_id=user.id).count() == 0
