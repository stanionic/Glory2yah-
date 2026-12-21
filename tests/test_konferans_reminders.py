"""Konferans plan expiry reminders: 7/3/1 days before, once when expired, never twice."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'konf-reminders-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db
from app.models.konferans import KonferansSubscription
from app.models.user import User
from app.services.gkach_service import GkachService
from konferans.reminders import send_expiry_reminders

NOW = datetime(2026, 12, 1, 12, 0)


@pytest.fixture()
def app():
    a = create_app('testing')
    yield a
    with a.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def outbox(monkeypatch):
    sent = []
    from app.services import notification_hub
    monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(lambda **kw: sent.append(kw)))
    return sent


def _sub(trial_end=None, expiration=None, balance=0):
    wa = '+5094' + str(uuid.uuid4().int)[:7]
    u = User(whatsapp=wa, pseudo='q' + uuid.uuid4().hex[:10], name='Q', auth_provider='whatsapp', is_active=True)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    if balance:
        GkachService.add_balance(wa, balance, 'seed', 'credit')
    db.session.add(KonferansSubscription(
        user_id=u.id, status='TRIAL', monthly_price_gkach=500, trial_start=NOW - timedelta(days=30),
        trial_end=trial_end or (NOW - timedelta(days=1)), expiration=expiration))
    db.session.commit()
    return u.id


def test_paid_plan_reminders_fire_once_per_threshold(app, outbox):
    with app.app_context():
        uid = _sub(expiration=NOW + timedelta(days=6, hours=12))
        assert send_expiry_reminders(NOW) == 1
        assert 'dans 7 jours' in outbox[-1]['title'] and 'abonnement' in outbox[-1]['title']
        assert outbox[-1]['recipient_id'] == uid
        assert send_expiry_reminders(NOW + timedelta(hours=1)) == 0
        assert send_expiry_reminders(NOW + timedelta(days=4)) == 1 and 'dans 3 jours' in outbox[-1]['title']
        assert send_expiry_reminders(NOW + timedelta(days=5, hours=12)) == 1 and 'dans 1 jour' in outbox[-1]['title']
        assert len(outbox) == 3


def test_late_first_run_sends_only_the_tightest(app, outbox):
    with app.app_context():
        _sub(expiration=NOW + timedelta(hours=10))
        assert send_expiry_reminders(NOW) == 1 and 'dans 1 jour' in outbox[-1]['title']
        assert send_expiry_reminders(NOW + timedelta(hours=3)) == 0


def test_expired_message_mentions_45_minutes_and_low_balance_then_silence(app, outbox):
    with app.app_context():
        _sub(trial_end=NOW - timedelta(days=2), balance=100)
        assert send_expiry_reminders(NOW) == 1
        assert 'a expiré' in outbox[-1]['title'] and '45 minutes' in outbox[-1]['message']
        assert 'insuffisant' in outbox[-1]['message']
        assert send_expiry_reminders(NOW + timedelta(days=3)) == 0
        assert send_expiry_reminders(NOW + timedelta(days=40)) == 0


def test_renewal_rearms_and_failed_notification_is_retried(app, monkeypatch, outbox):
    with app.app_context():
        uid = _sub(expiration=NOW + timedelta(days=2))
        assert send_expiry_reminders(NOW) == 1
        sub = KonferansSubscription.query.filter_by(user_id=uid).one()
        sub.expiration = NOW + timedelta(days=32)
        db.session.commit()
        assert send_expiry_reminders(NOW + timedelta(days=1)) == 0
        assert send_expiry_reminders(NOW + timedelta(days=26)) == 1       # new period -> new reminder
        _sub(expiration=NOW + timedelta(days=2))
        from app.services import notification_hub
        monkeypatch.setattr(notification_hub.NotificationHub, 'create',
                            staticmethod(lambda **kw: (_ for _ in ()).throw(RuntimeError('hub down'))))
        assert send_expiry_reminders(NOW) == 0                              # swallowed, not recorded
        monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(lambda **kw: outbox.append(kw)))
        assert send_expiry_reminders(NOW) == 1                              # retried


def test_hourly_job_runs_konferans_reminders(app, outbox):
    with app.app_context():
        _sub(expiration=NOW + timedelta(days=2))
        from app.wifi.jobs import run_all
        report = run_all(NOW)
        assert report.get('konferans_expiry_reminders') == 1
        assert 'konferans_expiry_reminders_error' not in report
