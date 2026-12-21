"""Jere Biznis expiry reminders: 7/3/1 days before the end, once when expired, never twice."""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'jb-reminders-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.jere_biznis import JereBiznisSubscription
from app.models.user import User
from app.services.gkach_service import GkachService
from app.services.jb_reminders import send_expiry_reminders

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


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
def outbox(monkeypatch):
    sent = []
    from app.services import notification_hub

    def fake_create(**kw):
        sent.append(kw)
    monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(fake_create))
    return sent


def _sub(app, trial_end=None, expiration=None, balance=0):
    with app.app_context():
        wa = '+5094' + str(uuid.uuid4().int)[:7]
        u = User(whatsapp=wa, pseudo='r' + uuid.uuid4().hex[:10], name='R', auth_provider='whatsapp', is_active=True)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        if balance:
            GkachService.add_balance(wa, balance, 'seed', 'credit')
        db.session.add(JereBiznisSubscription(
            user_id=str(u.id), status='TRIAL', monthly_price_gkach=500,
            trial_start=NOW - timedelta(days=30),
            trial_end=trial_end or (NOW - timedelta(days=1)),
            expiration=expiration))
        db.session.commit()
        return u.id


def test_trial_reminders_fire_once_per_threshold(app, outbox):
    uid = _sub(app, trial_end=NOW + timedelta(days=6, hours=12))
    with app.app_context():
        assert send_expiry_reminders(NOW) == 1
        assert 'dans 7 jours' in outbox[-1]['title'] and 'essai' in outbox[-1]['title']
        assert outbox[-1]['recipient_id'] == uid
        assert send_expiry_reminders(NOW + timedelta(hours=1)) == 0        # same threshold: no repeat
        assert send_expiry_reminders(NOW + timedelta(days=4)) == 1          # now <= 3 days
        assert 'dans 3 jours' in outbox[-1]['title']
        assert send_expiry_reminders(NOW + timedelta(days=5, hours=12)) == 1
        assert 'dans 1 jour' in outbox[-1]['title']
        assert send_expiry_reminders(NOW + timedelta(days=5, hours=13)) == 0
        assert len(outbox) == 3


def test_late_first_run_sends_only_the_tightest_reminder(app, outbox):
    _sub(app, trial_end=NOW + timedelta(hours=10))                           # job was down until now
    with app.app_context():
        assert send_expiry_reminders(NOW) == 1
        assert 'dans 1 jour' in outbox[-1]['title']
        assert send_expiry_reminders(NOW + timedelta(hours=2)) == 0          # 7 and 3 never fire afterwards


def test_paid_subscription_uses_expiration_and_renewal_rearms(app, outbox):
    uid = _sub(app, expiration=NOW + timedelta(days=2))
    with app.app_context():
        assert send_expiry_reminders(NOW) == 1
        assert 'abonnement' in outbox[-1]['title'] and 'dans 3 jours' in outbox[-1]['title']
        sub = JereBiznisSubscription.query.filter_by(user_id=str(uid)).one()
        sub.expiration = NOW + timedelta(days=30)                            # renewed
        db.session.commit()
        assert send_expiry_reminders(NOW + timedelta(days=1)) == 0
        assert send_expiry_reminders(NOW + timedelta(days=24)) == 1          # new period -> new reminder
        assert 'dans 7 jours' in outbox[-1]['title']


def test_expired_message_once_then_silence_and_low_balance_hint(app, outbox):
    _sub(app, trial_end=NOW - timedelta(days=2), balance=100)
    with app.app_context():
        assert send_expiry_reminders(NOW) == 1
        assert 'a expiré' in outbox[-1]['title'] and 'insuffisant' in outbox[-1]['message']
        assert send_expiry_reminders(NOW + timedelta(days=3)) == 0
        assert send_expiry_reminders(NOW + timedelta(days=40)) == 0          # long gone: no nagging


def test_far_away_expiry_and_notification_failure_do_not_record(app, monkeypatch):
    _sub(app, trial_end=NOW + timedelta(days=20))
    _sub(app, trial_end=NOW + timedelta(days=2))
    from app.services import notification_hub

    def boom(**kw):
        raise RuntimeError('hub down')
    monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(boom))
    with app.app_context():
        assert send_expiry_reminders(NOW) == 0                               # failure swallowed, not recorded
        monkeypatch.undo()
        sent = []
        monkeypatch.setattr(notification_hub.NotificationHub, 'create', staticmethod(lambda **kw: sent.append(kw)))
        assert send_expiry_reminders(NOW) == 1                               # retried successfully
        assert len(sent) == 1


def test_hourly_job_runs_the_reminders(app, outbox):
    _sub(app, trial_end=NOW + timedelta(days=2))
    with app.app_context():
        from app.wifi.jobs import run_all
        report = run_all(NOW)
        assert report.get('jb_expiry_reminders') == 1 and 'jb_expiry_reminders_error' not in report
