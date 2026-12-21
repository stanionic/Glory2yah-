"""Jere Biznis subscription payment: atomic, idempotent per user, server-side ids."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'jb-payment-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.gkach_transaction import GkachTransaction
from app.models.jere_biznis import JereBiznisPayment, JereBiznisSubscription
from app.models.user import User
from app.services.gkach_service import GkachService

PAY = '/jere-biznis/api/subscription/pay'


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
        u = User(whatsapp=wa, pseudo='m' + uuid.uuid4().hex[:10], name='M',
                 auth_provider='whatsapp', is_active=True)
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


def test_payment_charges_once_extends_and_replay_is_free(app):
    uid, wa = _member(app)
    c = _client(app, uid)
    r1 = c.post(PAY, json={'months': 1, 'idempotency_key': 'key-aaaa-0001'})
    r2 = c.post(PAY, json={'months': 1, 'idempotency_key': 'key-aaaa-0001'})
    assert r1.status_code == 201 and r2.get_json()['status'] == 'already_processed'
    assert _bal(app, wa) == 4500
    with app.app_context():
        assert JereBiznisSubscription.query.filter_by(user_id=str(uid)).one().status == 'ACTIVE'
        assert JereBiznisPayment.query.count() == 1


def test_failure_after_the_debit_never_loses_money(app, monkeypatch):
    uid, wa = _member(app)
    import app.routes.jere_biznis as jb

    def boom(*a, **k):
        raise RuntimeError('simulated failure after the debit')
    monkeypatch.setattr(jb, '_add_months', boom)
    app.config['PROPAGATE_EXCEPTIONS'] = False
    r = _client(app, uid).post(PAY, json={'months': 1, 'idempotency_key': 'key-aaaa-0002'})
    assert r.status_code == 500
    assert _bal(app, wa) == 5000                      # debit rolled back with the failure
    with app.app_context():
        assert JereBiznisPayment.query.count() == 0


def test_idempotency_keys_are_scoped_per_user(app):
    a_id, a_wa = _member(app)
    b_id, b_wa = _member(app)
    ra = _client(app, a_id).post(PAY, json={'months': 1, 'idempotency_key': 'shared-key-01'})
    rb = _client(app, b_id).post(PAY, json={'months': 2, 'idempotency_key': 'shared-key-01'})
    assert ra.status_code == 201
    assert rb.status_code == 201 and rb.get_json().get('status') == 'success'    # B really pays
    assert rb.get_json().get('transaction_id') != ra.get_json().get('transaction_id')
    assert _bal(app, a_wa) == 4500 and _bal(app, b_wa) == 4000


def test_client_supplied_transaction_id_is_ignored_and_ledger_is_linked(app):
    a_id, _ = _member(app)
    b_id, b_wa = _member(app)
    ra = _client(app, a_id).post(PAY, json={'months': 1, 'idempotency_key': 'key-aaaa-0004'})
    taken = ra.get_json()['transaction_id']
    rb = _client(app, b_id).post(PAY, json={'months': 1, 'idempotency_key': 'key-bbbb-0004',
                                            'wallet_transaction_id': taken})
    assert rb.status_code == 201
    assert rb.get_json()['transaction_id'] != taken
    assert _bal(app, b_wa) == 4500
    with app.app_context():
        led = GkachTransaction.query.filter_by(user_whatsapp=b_wa, transaction_type='jere_biznis_subscription').one()
        assert JereBiznisPayment.query.filter_by(user_id=str(b_id)).one().transaction_id == led.transaction_id


def test_insufficient_balance_changes_nothing(app):
    uid, wa = _member(app, balance=100)
    r = _client(app, uid).post(PAY, json={'months': 1, 'idempotency_key': 'key-aaaa-0005'})
    assert r.status_code == 400
    assert _bal(app, wa) == 100
    with app.app_context():
        assert JereBiznisPayment.query.count() == 0


# ---------------------------- subscription enforcement ----------------------------
def _vitrine(c, name='Lekol Espwa'):
    return c.post('/jere-biznis/api/landing-pages', json={
        'business_name': name, 'business_type': 'school', 'description': 'x', 'phone': '+50900000000', 'address': 'PAP'})


def _age_subscription(app, uid, days):
    from datetime import datetime, timedelta, timezone
    with app.app_context():
        sub = JereBiznisSubscription.query.filter_by(user_id=str(uid)).one()
        past = datetime.now(timezone.utc) - timedelta(days=days)
        sub.trial_start = past - timedelta(days=30)
        sub.trial_end = past
        sub.expiration = None
        sub.status = 'EXPIRED'
        db.session.commit()


def test_enforcement_is_off_by_default_so_nothing_changes(app):
    uid, _ = _member(app)
    c = _client(app, uid)
    slug = _vitrine(c).get_json()['slug']
    _age_subscription(app, uid, days=200)
    assert app.test_client().get(f'/jere-biznis/site/{slug}').status_code == 200
    assert _vitrine(c, 'Autre').status_code == 201


def test_lapsed_vitrine_goes_offline_and_locks_edits_until_paid(app):
    app.config.update(JB_ENFORCE_SUBSCRIPTION=1, JB_GRACE_DAYS=7)
    uid, wa = _member(app)
    c = _client(app, uid)
    made = _vitrine(c).get_json()
    slug, pid = made['slug'], made['id']
    _age_subscription(app, uid, days=3)                       # inside the 7-day grace
    assert app.test_client().get(f'/jere-biznis/site/{slug}').status_code == 200
    _age_subscription(app, uid, days=10)                      # grace over
    assert app.test_client().get(f'/jere-biznis/site/{slug}').status_code == 404
    assert c.put(f'/jere-biznis/api/landing-pages/{pid}', json={'business_name': 'X', 'business_type': 'school'}).status_code == 402
    assert _vitrine(c, 'Nouvo').status_code == 402
    assert c.patch(f'/jere-biznis/api/landing-pages/{pid}', json={'published': True}).status_code == 402
    assert c.patch(f'/jere-biznis/api/landing-pages/{pid}', json={'published': False}).status_code == 200
    assert c.get('/jere-biznis/api/landing-pages').status_code == 200          # data still readable
    # paying restores everything immediately
    assert c.post(PAY, json={'months': 1, 'idempotency_key': 'renew-key-0001'}).status_code == 201
    assert c.patch(f'/jere-biznis/api/landing-pages/{pid}', json={'published': True}).status_code == 200
    assert app.test_client().get(f'/jere-biznis/site/{slug}').status_code == 200
    assert c.put(f'/jere-biznis/api/landing-pages/{pid}', json={'business_name': 'X', 'business_type': 'school'}).status_code == 200


def test_finance_summary_reports_gkach_subscriptions_separately(app):
    from app.services.finance_service import finance_summary
    uid, _ = _member(app)
    assert _client(app, uid).post(PAY, json={'months': 2, 'idempotency_key': 'fin-key-0001'}).status_code == 201
    with app.app_context():
        app.config['GKACH_TO_HTG_RATE'] = 1.2
        s = finance_summary()
        assert s['subscriptions_in_gkach']['gkach'] == 1000
        assert s['subscriptions_in_gkach']['htg_value'] == 1200.0
        assert s['revenue']['verified_htg'] == 0                  # not mixed with cash revenue


def test_long_idempotency_keys_are_accepted_and_idempotent(app):
    uid, wa = _member(app)
    c = _client(app, uid)
    key = 'jb-' + 'k' * 120
    assert c.post(PAY, json={'months': 1, 'idempotency_key': key}).status_code == 201
    assert c.post(PAY, json={'months': 1, 'idempotency_key': key}).get_json()['status'] == 'already_processed'
    assert _bal(app, wa) == 4500
    assert c.post(PAY, json={'months': 1, 'idempotency_key': 'z' * 300}).status_code == 400
