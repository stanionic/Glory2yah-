"""MARKETPLACE audit regressions: moderation on edit, live-listing checks, forms.

Pins down:
  * owner editing an approved ad sends it back to admin review (hidden from
    Mache, not purchasable) until an admin re-approves it;
  * a no-op edit does not disturb an approved listing;
  * soft-deleted / rejected / no-longer-live listings cannot be carted,
    resized in the cart, or paid for in escrow;
  * plain HTML form POST to /cart/add redirects (no raw JSON page);
  * invalid edit payloads are refused instead of silently ignored.
"""
import os
import sys
import uuid
from datetime import datetime

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'marketplace-audit-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.cart import CartItem
from app.models.delivery import Delivery
from app.models.user import User
from app.services.ad_service import AdService
from app.services.cart_service import CartService
from app.services.delivery_service import DeliveryService
from app.services.gkach_service import GkachService
from app.utils.validators import ValidationError


@pytest.fixture(autouse=True)
def _no_whatsapp(monkeypatch):
    """Admin approval alerts must never send real WhatsApp messages in tests."""
    import app.services.admin_approval_alerts as _aaa
    monkeypatch.setattr(_aaa, 'alert_admin', lambda *a, **k: None)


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


def _user(balance=0):
    wa = _wa()
    u = User(whatsapp=wa, pseudo='m' + uuid.uuid4().hex[:10], name='M',
             auth_provider='whatsapp', is_active=True)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    if balance:
        GkachService.add_balance(wa, balance)
    return u


def _ad(owner_wa, **over):
    kw = dict(ad_id=str(uuid.uuid4()), user_whatsapp=owner_wa, title='Telephone',
              description='Bon telefon ki fonksyone', ad_type='sell',
              price_gkach=100, quantity=3, admin_status='approved',
              payment_status='approved')
    kw.update(over)
    ad = Ad(**kw)
    db.session.add(ad)
    db.session.commit()
    return ad


class _AsUser:
    """Test client bound to one user, with a fresh Flask-Login identity per call."""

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


@pytest.fixture()
def world(app):
    with app.app_context():
        seller, buyer = _user(), _user(10_000)
        ad = _ad(seller.whatsapp)
        yield {'app': app, 'seller': seller, 'buyer': buyer, 'ad': ad.ad_id}


def test_owner_edit_of_approved_ad_goes_back_to_review_and_hides_from_mache(world):
    ad_id, seller = world['ad'], world['seller']
    c = _AsUser(world['app'], seller.id)

    r = c.post(f'/auth/ads/{ad_id}/edit', data={
        'title': 'Telefon scam', 'description': 'Tout bagay chanje apre apwobasyon',
        'price_gkach': '250', 'quantity': '2'})
    assert r.status_code == 302

    db.session.expire_all()
    ad = Ad.query.filter_by(ad_id=ad_id).one()
    assert ad.title == 'Telefon scam' and ad.price_gkach == 250
    assert ad.admin_status == 'under_review'
    assert ad.payment_status == 'approved'  # payment proof untouched

    # Gone from the public marketplace API while awaiting review.
    pub = world['app'].test_client().get('/mache/api/products?per_page=100').get_json()
    assert pub['success'] is True
    assert all(p['ad_id'] != ad_id for p in pub['products'])

    # Cannot be carted until an admin re-approves.
    with pytest.raises(ValidationError):
        CartService.add_to_cart(world['buyer'].id, ad_id, 1)

    AdService.approve_ad(ad_id)
    db.session.expire_all()
    pub = world['app'].test_client().get('/mache/api/products?per_page=100').get_json()
    assert any(p['ad_id'] == ad_id for p in pub['products'])
    CartService.add_to_cart(world['buyer'].id, ad_id, 1)
    assert CartItem.query.filter_by(user_id=world['buyer'].id).count() == 1


def test_noop_edit_keeps_approved_listing_live(world):
    ad_id, seller = world['ad'], world['seller']
    c = _AsUser(world['app'], seller.id)
    c.post(f'/auth/ads/{ad_id}/edit', data={
        'title': 'Telephone', 'description': 'Bon telefon ki fonksyone',
        'price_gkach': '100', 'quantity': '3'})
    assert Ad.query.filter_by(ad_id=ad_id).one().admin_status == 'approved'


def test_invalid_edit_values_are_refused_not_silently_ignored(world):
    ad_id = world['ad']
    with pytest.raises(ValidationError):
        AdService.update_ad(ad_id, world['seller'].whatsapp, title='ab')
    with pytest.raises(ValidationError):
        AdService.update_ad(ad_id, world['seller'].whatsapp, description='kout')
    with pytest.raises(ValidationError):
        AdService.update_ad(ad_id, world['seller'].whatsapp, price_gkach=0)
    # Nothing changed, listing still approved.
    ad = Ad.query.filter_by(ad_id=ad_id).one()
    assert ad.title == 'Telephone' and ad.admin_status == 'approved'


def test_plain_form_add_to_cart_redirects_instead_of_showing_json(world):
    c = _AsUser(world['app'], world['buyer'].id)
    r = c.post(f"/cart/add/{world['ad']}", data={'quantity': '2'})
    assert r.status_code == 302
    assert r.headers['Location'].endswith('/cart/')
    assert CartItem.query.filter_by(user_id=world['buyer'].id).one().quantity == 2


def test_soft_deleted_ad_cannot_be_carted_or_resized(world):
    ad_id, buyer = world['ad'], world['buyer']
    CartService.add_to_cart(buyer.id, ad_id, 1)
    item = CartItem.query.filter_by(user_id=buyer.id).one()
    Ad.query.filter_by(ad_id=ad_id).update({'deleted_at': datetime.utcnow()})
    db.session.commit()

    with pytest.raises(ValidationError):
        CartService.add_to_cart(buyer.id, ad_id, 1)
    with pytest.raises(ValidationError):
        CartService.update_quantity(buyer.id, item.id, 2)
    assert db.session.get(CartItem, item.id).quantity == 1


def test_listing_rejected_after_negotiation_cannot_be_paid_in_escrow(world):
    ad_id, buyer = world['ad'], world['buyer']
    CartService.add_to_cart(buyer.id, ad_id, 1)
    d = DeliveryService.create_delivery(
        buyer.whatsapp, world['seller'].whatsapp, total_price=100,
        cart_items=[{'ad_id': ad_id, 'quantity': 1, 'price_gkach': 100}])
    DeliveryService.set_delivery_cost(d.delivery_id, 0)

    # Admin rejects the listing while the buyer is looking at the confirm page.
    AdService.reject_ad(ad_id, 'fo')
    before = GkachService.get_balance(buyer.whatsapp)
    with pytest.raises(ValidationError):
        DeliveryService.confirm_delivery(d.delivery_id, buyer.whatsapp)
    db.session.expire_all()
    assert GkachService.get_balance(buyer.whatsapp) == before
    assert db.session.get(Delivery, d.delivery_id).status == 'awaiting_buyer_confirmation'
    assert Ad.query.filter_by(ad_id=ad_id).one().quantity == 3


def test_soft_deleted_ad_cannot_be_paid_in_escrow(world):
    ad_id, buyer = world['ad'], world['buyer']
    d = DeliveryService.create_delivery(
        buyer.whatsapp, world['seller'].whatsapp, total_price=100,
        cart_items=[{'ad_id': ad_id, 'quantity': 1, 'price_gkach': 100}])
    DeliveryService.set_delivery_cost(d.delivery_id, 0)
    Ad.query.filter_by(ad_id=ad_id).update({'deleted_at': datetime.utcnow()})
    db.session.commit()

    before = GkachService.get_balance(buyer.whatsapp)
    with pytest.raises(ValidationError):
        DeliveryService.confirm_delivery(d.delivery_id, buyer.whatsapp)
    db.session.expire_all()
    assert GkachService.get_balance(buyer.whatsapp) == before
    assert db.session.get(Delivery, d.delivery_id).status == 'awaiting_buyer_confirmation'
