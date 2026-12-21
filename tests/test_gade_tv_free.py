"""GADE TV stays free: no Gkach balance is ever required, whatever the admin setting."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'gade-tv-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db
from app.models.admin_settings import AdminSettings
from app.models.user import User


@pytest.fixture()
def app():
    a = create_app('testing')
    yield a
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _poor_user(app):
    with app.app_context():
        u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='p' + uuid.uuid4().hex[:10],
                 name='P', auth_provider='whatsapp', is_active=True)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        return u.id


def _enable_gkach_notice(app):
    with app.app_context():
        AdminSettings.set_setting('enable_gkach_notice', True)
        AdminSettings.set_setting('gkach_required_amount', 1000)
        AdminSettings.set_setting('gkach_target_date', '2099-01-01')


def _client(app, uid=None):
    c = app.test_client()
    if uid:
        with c.session_transaction() as s:
            s['_user_id'] = str(uid)
            s['_fresh'] = True
    return c


@pytest.mark.parametrize('path', ['/tv', '/gadematch'])
def test_logged_in_user_with_zero_gkach_watches_free_even_if_notice_enabled(app, path):
    _enable_gkach_notice(app)
    assert app.config['GADE_TV_FREE'] is True
    assert _client(app, _poor_user(app)).get(path).status_code == 200


@pytest.mark.parametrize('path', ['/tv', '/gadematch'])
def test_guest_can_preview_then_needs_a_free_account(app, path):
    assert _client(app).get(path).status_code == 200
    c = _client(app)
    with c.session_transaction() as s:
        s['gadematch_start'] = (datetime.now() - timedelta(minutes=90)).isoformat()
    r = c.get(path)
    assert r.status_code == 302 and '/auth/login' in r.headers['Location']


def test_owner_can_still_opt_back_into_the_gkach_gate(app):
    _enable_gkach_notice(app)
    app.config['GADE_TV_FREE'] = False
    r = _client(app, _poor_user(app)).get('/tv')
    assert r.status_code == 302                       # legacy gate only when GADE_TV_FREE=0
