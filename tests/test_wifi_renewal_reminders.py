"""WiFi vendors: reminders before the PAID subscription ends (trial has its own warning)."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'uwz-renewal-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db
from app.models.user import User
from app.services.gkach_service import GkachService
from app.wifi import subscription_service as ss
from app.wifi import vendor_service as vs
from app.wifi.models import WifiSubscription, WifiTrial, WifiVendor

NOW = datetime(2026, 12, 1, 12, 0)


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    yield a
    with a.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def ctx(app):
    with app.app_context():
        yield app
        db.session.rollback()


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    from app.services import notification_hub
    monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(lambda **kw: sent.append(kw)))
    return sent


def _vendor(balance=0, paid_until=None):
    wa = '+5094' + str(uuid.uuid4().int)[:7]
    u = User(whatsapp=wa, pseudo='w' + uuid.uuid4().hex[:10], name='W', auth_provider='whatsapp', is_active=True)
    u.set_password('StrongPass123!')
    db.session.add(u)
    db.session.commit()
    if balance:
        GkachService.add_balance(wa, balance)
    v = vs.register_vendor(u, 'Test Net')
    if paid_until is not None:
        trial = WifiTrial.query.filter_by(vendor_id=v.id).first()
        if trial:
            trial.expires_at = paid_until - timedelta(days=40)   # the trial came first, long before
        db.session.add(WifiSubscription(vendor_id=v.id, period_start=paid_until - timedelta(days=30),
                                        period_end=paid_until, amount_gkach=1000))
        db.session.commit()
    return u, v


def test_reminders_fire_once_per_threshold_for_a_paid_vendor(ctx, outbox):
    u, v = _vendor(balance=5000, paid_until=NOW + timedelta(days=6, hours=12))
    assert ss.send_renewal_reminders(NOW) == 1
    assert 'dans 7 jours' in outbox[-1]['title'] and outbox[-1]['recipient_id'] == u.id
    assert ss.send_renewal_reminders(NOW + timedelta(hours=1)) == 0
    assert ss.send_renewal_reminders(NOW + timedelta(days=4)) == 1 and 'dans 3 jours' in outbox[-1]['title']
    assert ss.send_renewal_reminders(NOW + timedelta(days=5, hours=12)) == 1 and 'dans 1 jour' in outbox[-1]['title']
    assert len(outbox) == 3


def test_trial_only_vendor_gets_no_renewal_reminder(ctx, outbox):
    _vendor(balance=5000)                         # registered, trial only, never paid
    assert ss.send_renewal_reminders(NOW) == 0 and not outbox


def test_expired_message_mentions_grace_and_low_balance_then_silence(ctx, outbox):
    _vendor(balance=100, paid_until=NOW - timedelta(days=1))
    assert ss.send_renewal_reminders(NOW) == 1
    assert 'a expiré' in outbox[-1]['title'] and 'grâce' in outbox[-1]['message'] and 'insuffisant' in outbox[-1]['message']
    assert ss.send_renewal_reminders(NOW + timedelta(days=3)) == 0
    assert ss.send_renewal_reminders(NOW + timedelta(days=60)) == 0


def test_renewal_rearms_and_notification_failure_is_retried(ctx, monkeypatch, outbox):
    u, v = _vendor(balance=5000, paid_until=NOW + timedelta(days=2))
    assert ss.send_renewal_reminders(NOW) == 1
    db.session.add(WifiSubscription(vendor_id=v.id, period_start=NOW + timedelta(days=2),
                                    period_end=NOW + timedelta(days=32), amount_gkach=1000))
    db.session.commit()
    assert ss.send_renewal_reminders(NOW + timedelta(days=1)) == 0
    assert ss.send_renewal_reminders(NOW + timedelta(days=26)) == 1       # new period -> new reminder
    from app.services import notification_hub
    u2, v2 = _vendor(balance=5000, paid_until=NOW + timedelta(days=2))

    def boom(**kw):
        raise RuntimeError('hub down')
    monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(boom))
    assert ss.send_renewal_reminders(NOW) == 0                             # swallowed, not recorded
    monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(lambda **kw: outbox.append(kw)))
    assert ss.send_renewal_reminders(NOW) == 1                             # retried


def test_hourly_job_runs_renewal_reminders(ctx, outbox):
    _vendor(balance=5000, paid_until=NOW + timedelta(days=2))
    from app.wifi.jobs import run_all
    report = run_all(NOW)
    assert report.get('renewal_reminders') == 1 and 'renewal_reminders_error' not in report
