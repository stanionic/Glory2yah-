"""Registration verified end to end with the REAL CSRF token: success, refusals, duplicates, abuse."""
import os
import re
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'register-flow-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.gkach_transaction import GkachTransaction
from app.models.user import User
from app.models.user_gkach import UserGkach
from app.services.gkach_service import GkachService

STRONG = 'Mango2026'


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = True            # real protection ON
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _token(client):
    page = client.get('/auth/register').get_data(as_text=True)
    m = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', page) or re.search(r'<meta name="csrf-token" content="([^"]+)"', page)
    assert m, 'no CSRF token on the registration page'
    return m.group(1)


def _wa():
    return '+5093' + str(uuid.uuid4().int)[:7]


def _post(client, **fields):
    data = {'name': 'Jean Demo', 'pseudo': 'p' + uuid.uuid4().hex[:8], 'whatsapp': _wa(), 'password': STRONG}
    data.update(fields)
    if data.pop('_no_token', False) is False:
        data['csrf_token'] = _token(client)
    return client.post('/auth/register', data=data)


def _user(app, pseudo):
    with app.app_context():
        return User.query.filter(db.func.lower(User.pseudo) == pseudo.lower()).first()


def test_csrf_is_required(app):
    c = app.test_client()
    pseudo = 'nocsrf' + uuid.uuid4().hex[:5]
    r = _post(c, pseudo=pseudo, _no_token=True)
    assert r.status_code in (302, 303, 400)
    assert _user(app, pseudo) is None, 'an account must not be created without the CSRF token'


def test_happy_path_creates_account_gkach_wallet_and_logs_in(app):
    c = app.test_client()
    pseudo, wa = 'happy' + uuid.uuid4().hex[:5], _wa()
    r = _post(c, pseudo=pseudo, whatsapp=wa, is_admin='1', phone_verified='1', gkach_balance='99999')   # forbidden extra fields
    assert r.status_code == 302 and r.headers['Location'].endswith('/')
    with app.app_context():
        u = User.query.filter_by(pseudo=pseudo).one()
        assert u.whatsapp == wa and u.is_active is True
        assert u.is_admin is False and u.phone_verified is False, 'extra form fields must never be mass-assigned'
        wallet = UserGkach.query.filter_by(user_whatsapp=wa).one()
        assert wallet.gkach_balance in (0, 50), wallet.gkach_balance              # 0, or the admin welcome bonus only
        assert u.check_password(STRONG) and u.password_hash != STRONG
        before = GkachService.get_balance(wa)
        GkachService.issue_welcome_bonus(wa)                                       # claiming again must not pay again
        assert GkachService.get_balance(wa) == before
    assert c.get('/auth/ads').status_code == 200, 'the new member must be logged in'
    assert c.get('/auth/register').status_code in (302, 303), 'a logged-in member is sent away from the signup page'


@pytest.mark.parametrize('password', ['pass123', '123456', '111111', 'abc', '', 'a' * 5])
def test_weak_passwords_are_refused(app, password):
    pseudo = 'weak' + uuid.uuid4().hex[:5]
    _post(app.test_client(), pseudo=pseudo, password=password)
    assert _user(app, pseudo) is None


def test_password_equal_to_the_identity_is_refused(app):
    """Existing, deliberate policy (see test_auth_register_login): only an EXACT match of the pseudo or the phone
    number is refused. A password that merely contains the pseudo ('myusername-2025') is allowed on purpose.
    Stricter 'must not contain' rule = open product decision, see docs/AUDIT_2026-11-30.md."""
    pseudo, wa = 'marcel' + uuid.uuid4().hex[:3], _wa()
    for pw in (pseudo, pseudo.upper(), wa.replace('+', '')):
        _post(app.test_client(), pseudo=pseudo, whatsapp=wa, password=pw)
        assert _user(app, pseudo) is None, pw


@pytest.mark.parametrize('whatsapp', ['', '+509', '+509ABC', 'abcdefgh', '+5093' + '1' * 30, "+509'; DROP TABLE users;--"])
def test_invalid_phone_numbers_are_refused(app, whatsapp):
    pseudo = 'phone' + uuid.uuid4().hex[:5]
    _post(app.test_client(), pseudo=pseudo, whatsapp=whatsapp)
    assert _user(app, pseudo) is None
    with app.app_context():
        assert User.query.count() >= 0                                              # table still there


@pytest.mark.parametrize('pseudo', ['bad pseudo!', '<script>alert(1)</script>', "x' OR '1'='1", 'a' * 80])
def test_invalid_pseudos_are_refused_or_neutralised(app, pseudo):
    c = app.test_client()
    _post(c, pseudo=pseudo)
    with app.app_context():
        for u in User.query.all():
            assert u.pseudo == pseudo or re.fullmatch(r'[A-Za-z0-9_\-]{3,32}', u.pseudo) or u.pseudo.startswith('StanD'), u.pseudo
        assert User.query.filter_by(pseudo=pseudo).first() is None


def test_duplicate_pseudo_is_refused_case_insensitively(app):
    c1, c2 = app.test_client(), app.test_client()
    base = 'Dup' + uuid.uuid4().hex[:5]
    assert _post(c1, pseudo=base).status_code == 302
    r = _post(c2, pseudo=base.lower())
    assert r.status_code == 302 and '/auth/register' in r.headers['Location']
    with app.app_context():
        assert User.query.filter(db.func.lower(User.pseudo) == base.lower()).count() == 1


def test_duplicate_phone_number_sends_the_person_to_login(app):
    wa = _wa()
    assert _post(app.test_client(), whatsapp=wa).status_code == 302
    r = _post(app.test_client(), whatsapp=wa)
    assert r.status_code == 302 and '/auth/login' in r.headers['Location'] and 'last_identifier' in r.headers['Location']
    with app.app_context():
        assert User.query.filter_by(whatsapp=wa).count() == 1


def test_oversized_name_and_bio_do_not_crash_or_overflow(app):
    c = app.test_client()
    pseudo = 'long' + uuid.uuid4().hex[:5]
    r = _post(c, pseudo=pseudo, name='N' * 400)
    assert r.status_code in (302, 303)                                              # never a 500
    assert _user(app, pseudo) is None, 'a name longer than the 100-char column must be refused with a message'
    r = _post(c, pseudo=pseudo, bio='B' * 5000)
    assert _user(app, pseudo) is None
    ok = _post(c, pseudo=pseudo, name='N' * 100, bio='B' * 500)                     # exactly at the limits is fine
    assert ok.status_code == 302 and _user(app, pseudo) is not None


def test_script_in_the_name_is_never_rendered_raw(app):
    c = app.test_client()
    pseudo = 'xss' + uuid.uuid4().hex[:5]
    payload = '<script>alert("x")</script><img src=x onerror=alert(1)>'
    assert _post(c, pseudo=pseudo, name=payload).status_code == 302
    for path in ('/', '/auth/profile'):
        html = c.get(path, follow_redirects=True).get_data(as_text=True)
        assert '<script>alert("x")</script>' not in html and 'onerror=alert(1)>' not in html, path


def test_signup_rate_limit_is_declared_on_the_route():
    """The limiter is disabled under TESTING, so check the declaration; the real behaviour (HTTP 429 on the
    11th attempt) is verified against a running server by tests/browser/verify_signup_rate_limit.py."""
    import ast
    tree = ast.parse(open(os.path.join(ROOT, 'app', 'routes', 'auth.py'), encoding='utf-8').read())
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == 'register')
    decos = [ast.unparse(d) for d in fn.decorator_list]
    # submissions only (methods=['POST']) and configurable; default 10 per hour
    assert any('limiter.limit' in d and "'POST'" in d and 'REGISTER_RATE_LIMIT' in d and '10 per hour' in d for d in decos), decos
    assert create_app('testing').config['REGISTER_RATE_LIMIT'] == '10 per hour'


def test_general_rate_limit_is_realistic_for_normal_browsing():
    """Measured: one home page view = 16 requests. The old '50 per hour' default blocked a person after ~3 page views."""
    import re as _re
    cfg = create_app('testing').config['RATELIMIT_DEFAULT']
    per_hour = int(_re.search(r'(\d+)\s+per\s+hour', cfg).group(1))
    assert per_hour >= 600, cfg
