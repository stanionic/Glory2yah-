"""Verified-clicker switch and the read-only fraud anomaly report."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'fraud-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.batch import Batch
from app.models.batch_click import BatchClick
from app.models.user import User
from app.services.fraud_service import suspicious_referrers
from app.services.gkach_service import GkachService


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config.update(GKACH_CLICKS_REQUIRED=1, GKACH_REWARD_AMOUNT=10, GKACH_MAX_CLICKS_PER_IP=999,
                    GKACH_MAX_CLICKS_PER_DEVICE=999, GKACH_MAX_CLICKS_PER_HOUR=0,
                    GKACH_REWARD_BUDGET_PCT=0)
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _wa():
    return '+5094' + str(uuid.uuid4().int)[:7]


def _user(verified=False, age_hours=100, admin=False):
    u = User(whatsapp=_wa(), pseudo='u' + uuid.uuid4().hex[:10], name='T', auth_provider='whatsapp',
             is_active=True, is_admin=admin, phone_verified=verified)
    u.set_password('Str0ng-Passw0rd!')
    u.created_at = datetime.utcnow() - timedelta(hours=age_hours)
    db.session.add(u)
    db.session.commit()
    return u


def _batch():
    b = Batch(batch_id=str(uuid.uuid4()))
    db.session.add(b)
    db.session.commit()
    return b.batch_id


def test_switch_off_keeps_current_behaviour(app):
    with app.app_context():
        bid, ref, clicker = _batch(), _wa(), _user(verified=False)
        assert GkachService.track_batch_click(bid, ref, clicker_whatsapp=clicker.whatsapp) is True
        assert GkachService.get_balance(ref) == 10


def test_switch_on_refuses_unverified_and_accepts_verified(app):
    with app.app_context():
        app.config['GKACH_REQUIRE_VERIFIED_CLICKER'] = 1
        bid, ref = _batch(), _wa()
        assert GkachService.track_batch_click(bid, ref, clicker_whatsapp=_user(verified=False).whatsapp) is False
        assert GkachService.track_batch_click(bid, ref, clicker_whatsapp=_wa()) is False   # unknown account
        assert GkachService.get_balance(ref) == 0
        assert GkachService.track_batch_click(bid, ref, clicker_whatsapp=_user(verified=True).whatsapp) is True
        assert GkachService.get_balance(ref) == 10


def _seed_clicks(bid, ref, users, spread_minutes):
    now = datetime.utcnow()
    for i, u in enumerate(users):
        db.session.add(BatchClick(batch_id=bid, referrer_whatsapp=ref, clicker_whatsapp=u.whatsapp,
                                  clicker_ip=f'10.0.0.{i}', clicker_device=f'd{i}',
                                  created_at=now - timedelta(minutes=i * spread_minutes)))
    db.session.commit()


def test_report_flags_new_accounts_and_bursts_but_not_organic_traffic(app):
    with app.app_context():
        bid = _batch()
        bad, good = _wa(), _wa()
        _seed_clicks(bid, bad, [_user(age_hours=1) for _ in range(12)], spread_minutes=0)      # new + burst
        _seed_clicks(bid, good, [_user(age_hours=500) for _ in range(12)], spread_minutes=60)  # old + spread
        rows = suspicious_referrers(min_clicks=10)
        refs = {r['referrer']: r for r in rows}
        assert good not in refs
        assert set(refs[bad]['flags']) == {'mostly_new_accounts', 'burst'}
        assert refs[bad]['clicks'] == 12


def test_report_endpoint_is_admin_only(app):
    with app.app_context():
        admin, member = _user(admin=True), _user()
        aid, mid = admin.id, member.id

    def client(uid):
        c = app.test_client()
        if uid:
            with c.session_transaction() as s:
                s['_user_id'] = str(uid)
                s['_fresh'] = True
        return c

    assert client(None).get('/admin/fraud/suspicious-referrers').status_code == 302
    assert client(mid).get('/admin/fraud/suspicious-referrers').status_code == 302
    r = client(aid).get('/admin/fraud/suspicious-referrers?days=3')
    assert r.status_code == 200 and r.get_json()['days'] == 3
