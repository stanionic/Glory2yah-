"""MENNEN M: real-mode payment/escrow invariants, refunds, ratings and TTL."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'mennem-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.mennem_driver import MennemDriver
from app.models.mennem_trip import MennemTrip
from app.models.user import User
from app.models.user_gkach import UserGkach
from app.services.gkach_service import GkachService
import mennem.app as mennem_app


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


def _wa(prefix='+5094'):
    return prefix + str(uuid.uuid4().int)[:7]


def _user(wa=None, balance=0, admin=False):
    wa = wa or _wa()
    u = User(whatsapp=wa, pseudo='m' + uuid.uuid4().hex[:10], name='Test',
             auth_provider='whatsapp', is_active=True, is_admin=admin)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    if balance:
        GkachService.add_balance(wa, balance)
    return u


def _driver(wa, **over):
    kw = dict(name='Chofè Test', whatsapp=wa, address='Delmas 33', city='Delmas',
              base_fare=150, rating=5.0, trips_count=0, is_active=True,
              is_verified=True)
    kw.update(over)
    d = MennemDriver(**kw)
    db.session.add(d)
    db.session.commit()
    return d


def _balance(wa):
    account = UserGkach.query.filter_by(user_whatsapp=wa).first()
    return int(account.gkach_balance) if account else 0


class _AsUser:
    """Flask test client bound to one user, resetting Flask-Login's g cache."""

    def __init__(self, app, uid):
        self._c = app.test_client()
        with self._c.session_transaction() as s:
            s['_user_id'] = str(uid)
            s['_fresh'] = True

    def _fresh_identity(self):
        from flask import g
        g.pop('_login_user', None)

    def get(self, *a, **k):
        self._fresh_identity()
        return self._c.get(*a, **k)

    def post(self, *a, **k):
        self._fresh_identity()
        return self._c.post(*a, **k)


def _setup_world(app, monkeypatch, passenger_balance=1000, real=True):
    monkeypatch.setattr(mennem_app, 'MENNEM_DEMO_MODE', not real)
    passenger = _user(balance=passenger_balance)
    driver_user = _user()
    driver = _driver(driver_user.whatsapp)
    return {
        'passenger': passenger,
        'passenger_client': _AsUser(app, passenger.id),
        'driver_user': driver_user,
        'driver_client': _AsUser(app, driver_user.id),
        'driver': driver,
    }


def _book(world, price=300, from_loc='Port-au-Prince', to_loc='Delmas'):
    r = world['passenger_client'].post(
        f"/mennenm/book/{world['driver'].id}/{from_loc}/{to_loc}",
        data={'price': str(price)},
    )
    assert r.status_code == 302
    trip = MennemTrip.query.order_by(MennemTrip.id.desc()).first()
    assert trip is not None
    return trip


def _to_paid(app, world, monkeypatch, agreed=400):
    trip = _book(world, price=300)
    world['driver_client'].post(
        f"/mennenm/trip/{trip.id}/counter", data={'price': str(agreed)})
    world['passenger_client'].post(f"/mennenm/trip/{trip.id}/accept")
    r = world['passenger_client'].post(f"/mennenm/trip/{trip.id}/pay")
    assert r.status_code == 302
    db.session.expire_all()
    return db.session.get(MennemTrip, trip.id)


def test_real_payment_escrow_commission_and_no_double_pay_or_payout(app, monkeypatch):
    monkeypatch.setenv('PLATFORM_GKACH_WHATSAPP', '+50937111111')
    with app.app_context():
        world = _setup_world(app, monkeypatch, passenger_balance=1000, real=True)
        pwa = world['passenger'].whatsapp
        dwa = world['driver_user'].whatsapp

        trip = _to_paid(app, world, monkeypatch, agreed=400)
        assert trip.status == 'paid'
        assert _balance(pwa) == 600
        assert _balance(dwa) == 0

        # Re-submitting pay must not charge again.
        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/pay")
        db.session.expire_all()
        assert _balance(pwa) == 600
        assert db.session.get(MennemTrip, trip.id).status == 'paid'

        # Completing releases 400 - 2% = 392 to the driver and 8 to platform.
        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/complete")
        db.session.expire_all()
        assert db.session.get(MennemTrip, trip.id).status == 'completed'
        assert _balance(pwa) == 600
        assert _balance(dwa) == 392
        assert _balance('+50937111111') == 8
        assert _balance(pwa) + _balance(dwa) + _balance('+50937111111') == 1000

        # Second complete must not pay the driver twice.
        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/complete")
        db.session.expire_all()
        assert _balance(dwa) == 392
        assert _balance('+50937111111') == 8
        assert db.session.get(MennemTrip, trip.id).status == 'completed'


def test_complete_without_platform_account_pays_full_fare_to_driver(app, monkeypatch):
    monkeypatch.delenv('PLATFORM_GKACH_WHATSAPP', raising=False)
    monkeypatch.setitem(app.config, 'ADMIN_WHATSAPP', None)
    with app.app_context():
        world = _setup_world(app, monkeypatch, passenger_balance=1000, real=True)
        pwa = world['passenger'].whatsapp
        dwa = world['driver_user'].whatsapp
        trip = _to_paid(app, world, monkeypatch, agreed=400)

        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/complete")
        db.session.expire_all()
        assert db.session.get(MennemTrip, trip.id).status == 'completed'
        # No valid platform account: commission is not silently discarded,
        # the driver receives the full fare and money stays conserved.
        assert _balance(pwa) == 600
        assert _balance(dwa) == 400
        assert _balance(pwa) + _balance(dwa) == 1000


def test_cancel_paid_trip_refunds_once_even_if_demo_flag_changed(app, monkeypatch):
    with app.app_context():
        world = _setup_world(app, monkeypatch, passenger_balance=1000, real=True)
        pwa = world['passenger'].whatsapp
        trip = _to_paid(app, world, monkeypatch, agreed=400)
        assert _balance(pwa) == 600
        assert world['driver'].trips_count == 1

        # Real payment happened; toggling the env flag later must not turn a
        # paid trip into a non-refundable one.
        monkeypatch.setattr(mennem_app, 'MENNEM_DEMO_MODE', True)
        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/cancel")
        db.session.expire_all()
        assert db.session.get(MennemTrip, trip.id).status == 'cancelled'
        assert _balance(pwa) == 1000
        assert db.session.get(MennemDriver, world['driver'].id).trips_count == 0

        # Second cancel must not refund again.
        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/cancel")
        db.session.expire_all()
        assert _balance(pwa) == 1000


def test_rating_uses_only_actual_ratings_not_trips_count(app, monkeypatch):
    with app.app_context():
        world = _setup_world(app, monkeypatch, passenger_balance=1000, real=True)
        trip = _to_paid(app, world, monkeypatch, agreed=200)
        world['passenger_client'].post(f"/mennenm/trip/{trip.id}/complete")
        driver = db.session.get(MennemDriver, world['driver'].id)
        # Simulate a busy driver with 10 paid/completed trips but only one rating.
        driver.trips_count = 10
        db.session.commit()

        world['passenger_client'].post(
            f"/mennenm/trip/{trip.id}/rate", data={'rating': '2'})
        db.session.expire_all()
        driver = db.session.get(MennemDriver, world['driver'].id)
        assert driver.rating == 2.0

        # Rating a second time is refused and does not change the average.
        world['passenger_client'].post(
            f"/mennenm/trip/{trip.id}/rate", data={'rating': '5'})
        db.session.expire_all()
        driver = db.session.get(MennemDriver, world['driver'].id)
        assert driver.rating == 2.0


def test_negotiation_ttl_uses_last_activity_not_creation(app, monkeypatch):
    with app.app_context():
        world = _setup_world(app, monkeypatch)
        now = datetime.utcnow()
        old = now - timedelta(hours=48)
        recent = now - timedelta(hours=2)

        stale = MennemTrip(
            from_location='Port-au-Prince', to_location='Delmas',
            price_gkach=0, driver_id=world['driver'].id,
            driver_name=world['driver'].name,
            driver_phone=world['driver'].whatsapp,
            passenger_id=world['passenger'].id,
            passenger_whatsapp=world['passenger'].whatsapp,
            proposed_price=200, status='negotiating',
            created_at=old, updated_at=old,
        )
        active = MennemTrip(
            from_location='Port-au-Prince', to_location='Carrefour',
            price_gkach=0, driver_id=world['driver'].id,
            driver_name=world['driver'].name,
            driver_phone=world['driver'].whatsapp,
            passenger_id=world['passenger'].id,
            passenger_whatsapp=world['passenger'].whatsapp,
            proposed_price=250, status='negotiating',
            created_at=old, updated_at=recent,
        )
        db.session.add_all([stale, active])
        db.session.commit()

        expired = mennem_app._expire_stale_negotiations()
        assert expired == 1
        db.session.expire_all()
        assert db.session.get(MennemTrip, stale.id).status == 'cancelled'
        assert db.session.get(MennemTrip, active.id).status == 'negotiating'


def test_driver_cannot_book_own_listing(app, monkeypatch):
    with app.app_context():
        world = _setup_world(app, monkeypatch)
        r = world['driver_client'].post(
            f"/mennenm/book/{world['driver'].id}/Port-au-Prince/Delmas",
            data={'price': '300'},
        )
        assert r.status_code == 302
        assert MennemTrip.query.count() == 0
