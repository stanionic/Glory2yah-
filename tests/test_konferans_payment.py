"""Konferans monthly subscription payment: per-user idempotency, atomicity, stacking."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'konf-payment-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.konferans import KonferansPayment, KonferansSubscription
from app.models.user import User
from app.services.gkach_service import GkachService

PAY = '/konferans/api/subscription/pay'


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


def _member(app, balance=5000):
    with app.app_context():
        wa = '+5094' + str(uuid.uuid4().int)[:7]
        u = User(whatsapp=wa, pseudo='k' + uuid.uuid4().hex[:10], name='K', auth_provider='whatsapp', is_active=True)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        if balance:
            GkachService.add_balance(wa, balance, 'seed', 'credit')
        return u.id, wa


def _client(app, uid):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c


def _bal(app, wa):
    with app.app_context():
        return GkachService.get_balance(wa)


def test_replay_by_same_user_charges_once(app):
    uid, wa = _member(app)
    c = _client(app, uid)
    r1 = c.post(PAY, json={'months': 1, 'idempotency_key': 'konf-key-0001'})
    r2 = c.post(PAY, json={'months': 1, 'idempotency_key': 'konf-key-0001'})
    assert r1.status_code == 201 and r2.get_json()['already_processed'] is True
    assert _bal(app, wa) == 4500


def test_idempotency_keys_are_scoped_per_user(app):
    a_id, a_wa = _member(app)
    b_id, b_wa = _member(app)
    ra = _client(app, a_id).post(PAY, json={'months': 1, 'idempotency_key': 'shared-konf-key'})
    rb = _client(app, b_id).post(PAY, json={'months': 2, 'idempotency_key': 'shared-konf-key'})
    assert ra.status_code == 201
    assert rb.status_code == 201 and not rb.get_json().get('already_processed')     # B really pays
    assert _bal(app, a_wa) == 4500 and _bal(app, b_wa) == 4000
    with app.app_context():
        assert KonferansPayment.query.count() == 2


def test_the_exact_key_format_minted_by_the_room_page_works_and_stays_idempotent(app):
    """REGRESSION found in a real browser: the room page sends 'konf-<36-char room id>-<ms>-<random>' (~70 chars);
    a 64-char cap rejected EVERY payment made from the UI."""
    import uuid as _u
    uid, wa = _member(app)
    key = f"konf-{_u.uuid4()}-1796000000000-{_u.uuid4().hex[:11]}"
    assert len(key) > 64
    c = _client(app, uid)
    r1 = c.post(PAY, json={'months': 1, 'idempotency_key': key})
    r2 = c.post(PAY, json={'months': 1, 'idempotency_key': key})             # same intent, retried
    assert r1.status_code == 201, r1.get_json()
    assert r2.get_json().get('already_processed') is True
    assert _bal(app, wa) == 4500                                             # charged once


def test_absurdly_long_idempotency_keys_are_still_refused(app):
    uid, wa = _member(app)
    r = _client(app, uid).post(PAY, json={'months': 1, 'idempotency_key': 'x' * 300})
    assert r.status_code == 400 and _bal(app, wa) == 5000


def test_two_payments_with_different_keys_stack_and_both_are_charged(app):
    uid, wa = _member(app)
    c = _client(app, uid)
    assert c.post(PAY, json={'months': 1, 'idempotency_key': 'stack-key-0001'}).status_code == 201
    assert c.post(PAY, json={'months': 1, 'idempotency_key': 'stack-key-0002'}).status_code == 201
    assert _bal(app, wa) == 4000
    with app.app_context():
        sub = KonferansSubscription.query.filter_by(user_id=uid).one()
        assert sub.expiration - datetime.utcnow() > timedelta(days=59)             # 2 months stacked


def test_failure_after_the_debit_never_loses_money(app, monkeypatch):
    uid, wa = _member(app)
    import konferans.subscription as sub

    def boom(*a, **k):
        raise RuntimeError('simulated failure after the debit')
    monkeypatch.setattr(sub, '_add_months', boom)
    app.config['PROPAGATE_EXCEPTIONS'] = False
    r = _client(app, uid).post(PAY, json={'months': 1, 'idempotency_key': 'konf-key-0009'})
    assert r.status_code == 500
    assert _bal(app, wa) == 5000
    with app.app_context():
        assert KonferansPayment.query.count() == 0


def test_insufficient_balance_changes_nothing(app):
    uid, wa = _member(app, balance=100)
    r = _client(app, uid).post(PAY, json={'months': 1, 'idempotency_key': 'konf-key-0010'})
    assert r.status_code == 402 and _bal(app, wa) == 100


def test_legacy_request_without_key_and_a_long_room_id_still_pays_once(app):
    uid, wa = _member(app)
    c = _client(app, uid)
    body = {'months': 1, 'room_id': 'r' * 100}
    r1 = c.post(PAY, json=body)
    r2 = c.post(PAY, json=body)                  # double-submit inside the 2-minute window
    assert r1.status_code == 201
    assert r2.get_json().get('already_processed') is True
    assert _bal(app, wa) == 4500


def test_finance_summary_counts_konferans_subscriptions_too(app):
    from app.services.finance_service import finance_summary
    uid, _ = _member(app)
    assert _client(app, uid).post(PAY, json={'months': 2, 'idempotency_key': 'konf-fin-0001'}).status_code == 201
    with app.app_context():
        app.config['GKACH_TO_HTG_RATE'] = 1.2
        s = finance_summary()['subscriptions_in_gkach']
        assert s['gkach'] == 1000 and s['htg_value'] == 1200.0
