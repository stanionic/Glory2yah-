"""Reward dashboards only count PAID events as earned; pending stays pending."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'reward-dashboard-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.ad_reward_event import AdRewardEvent
from app.models.user import User
from app.models.user_gkach import UserGkach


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


def _wa():
    return '+5094' + str(uuid.uuid4().int)[:7]


def _user(admin=False):
    u = User(whatsapp=_wa(), pseudo='r' + uuid.uuid4().hex[:10], name='R',
             auth_provider='whatsapp', is_active=True, is_admin=admin)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    return u


def _ad(owner_wa, status='approved'):
    ad = Ad(ad_id=str(uuid.uuid4()), user_whatsapp=owner_wa, title='Pwodwi Test',
            description='ok', ad_type='sell', price_gkach=100, quantity=5,
            admin_status=status, payment_status='approved')
    db.session.add(ad)
    db.session.commit()
    return ad


def _client_id(app, user_id):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(user_id)
        s['_fresh'] = True
    return c


def _event(ad_id, ref_wa, etype, amount, status, key):
    db.session.add(AdRewardEvent(
        ad_id=ad_id, referrer_whatsapp=ref_wa, actor_whatsapp=_wa(),
        event_type=etype, event_key=key, amount=amount, status=status,
    ))


def test_dashboards_report_paid_earned_and_hide_cancelled_amounts(app):
    with app.app_context():
        sharer = _user()
        admin = _user(admin=True)
        ad = _ad(sharer.whatsapp)
        # 7 Gkach really paid (click). 123 pending (purchase). 987 cancelled
        # (checkout cancelled before delivery) must not inflate earned.
        _event(ad.ad_id, sharer.whatsapp, 'click', 7, 'paid', 'k-paid')
        _event(ad.ad_id, sharer.whatsapp, 'purchase', 123, 'pending', 'k-pend')
        _event(ad.ad_id, sharer.whatsapp, 'purchase', 987, 'cancelled', 'k-cancel')
        # Another ad with ONLY a pending purchase must still show in the
        # pending table (not silently dropped).
        ad2 = _ad(sharer.whatsapp)
        _event(ad2.ad_id, sharer.whatsapp, 'purchase', 456, 'pending', 'k-pend-only')
        db.session.commit()
        sharer_id, admin_id = sharer.id, admin.id

    # Requests run OUTSIDE the app context above: Flask-Login caches the
    # loaded user on ``g`` for the current app context, and reusing one app
    # context would keep the sharer as current_user for the admin request.
    dash = _client_id(app, sharer_id).get('/gkach/rewards/dashboard')
    assert dash.status_code == 200
    html = dash.get_data(as_text=True)
    assert '7 Gkach' in html
    assert '123 Gkach' in html and '456 Gkach' in html
    assert '987 Gkach' not in html
    assert '1117 Gkach' not in html

    adm = _client_id(app, admin_id).get('/admin/rewards')
    assert adm.status_code == 200, (adm.status_code, adm.headers.get('Location'))
    ahtml = adm.get_data(as_text=True)
    assert '<strong>7</strong> Gkach' in ahtml
    assert '123 Gkach' in ahtml and '456 Gkach' in ahtml
    assert '987 Gkach' not in ahtml
    assert '<strong>1117</strong> Gkach' not in ahtml


def test_share_reward_endpoint_rejects_unapproved_ad(app):
    with app.app_context():
        sharer = _user()
        ad = _ad(sharer.whatsapp, status='pending')
        ad_id, sharer_id, sharer_wa = ad.ad_id, sharer.id, sharer.whatsapp
        bal_before = UserGkach.query.filter_by(user_whatsapp=sharer_wa).first()
        bal_before_amount = bal_before.gkach_balance if bal_before else 0

    r = _client_id(app, sharer_id).post(
        f'/s/a/{ad_id}/share', json={'platform': 'whatsapp'})
    assert r.status_code == 400
    assert r.get_json()['success'] is False
    with app.app_context():
        assert AdRewardEvent.query.filter_by(ad_id=ad_id).count() == 0
        bal_after = UserGkach.query.filter_by(user_whatsapp=sharer_wa).first()
        assert (bal_after.gkach_balance if bal_after else 0) == bal_before_amount
