"""Advertiser performance: reach, referral clicks, orders, conversions, revenue; owner/admin only."""
import os
import sys
import uuid
from datetime import datetime

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'ad-performance-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.ad_interactions import AdComment
from app.models.ad_reward_event import AdRewardEvent
from app.models.delivery import Delivery
from app.models.delivery_item import DeliveryItem
from app.models.user import User
from app.services.ad_performance_service import ad_performance, owner_summary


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
    u = User(whatsapp=_wa(), pseudo='a' + uuid.uuid4().hex[:10], name='A', auth_provider='whatsapp',
             is_active=True, is_admin=admin)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    return u


def _ad(owner_wa, views=200, shares=7):
    ad = Ad(ad_id=str(uuid.uuid4()), user_whatsapp=owner_wa, title='Sapat', description='d',
            ad_type='sell', price_gkach=100, quantity=50, publish_fee_gkach=1000,
            admin_status='approved', payment_status='verified',
            view_count=views, like_count=12, share_count=shares)
    db.session.add(ad)
    db.session.commit()
    return ad


def _delivery(ad, seller, status, qty=1, price=100, with_items=True):
    d = Delivery(delivery_id=str(uuid.uuid4()), ad_id=ad.ad_id, buyer_whatsapp=_wa(), seller_whatsapp=seller,
                 total_price=qty * price + 10, delivery_cost=10, status=status,
                 delivered_at=datetime.utcnow() if status == 'completed' else None)
    db.session.add(d)
    db.session.flush()
    if with_items:
        db.session.add(DeliveryItem(delivery_id=d.delivery_id, ad_id=ad.ad_id, quantity=qty, price_gkach=price))
    db.session.commit()
    return d


def _clicks(ad, referrer, n, status='paid'):
    for _ in range(n):
        db.session.add(AdRewardEvent(ad_id=ad.ad_id, referrer_whatsapp=referrer, actor_whatsapp=_wa(),
                                     event_type='click', event_key='k' + uuid.uuid4().hex, amount=1, status=status))
    db.session.commit()


def test_funnel_numbers(app):
    with app.app_context():
        owner = _user()
        ad = _ad(owner.whatsapp)
        _clicks(ad, _wa(), 5)
        _clicks(ad, _wa(), 2, status='cancelled')                 # not counted
        _delivery(ad, owner.whatsapp, 'completed', qty=2, price=100)
        _delivery(ad, owner.whatsapp, 'completed', qty=1, price=100)
        _delivery(ad, owner.whatsapp, 'negotiating')
        _delivery(ad, owner.whatsapp, 'cancelled')
        db.session.add(AdComment(ad_id=ad.ad_id, user_id=owner.id, comment='top'))
        db.session.commit()
        p = ad_performance(ad)
        assert p['reach'] == {'views': 200, 'unique_referral_clicks': 5, 'shares': 7}
        assert p['engagement']['likes'] == 12 and p['engagement']['comments'] == 1
        f = p['funnel']
        assert (f['orders_started'], f['conversions'], f['cancelled']) == (3, 2, 1)
        assert (f['units_sold'], f['revenue_gkach']) == (3, 300)
        assert f['conversion_rate_pct'] == 1.0 and f['order_rate_pct'] == 1.5
        assert sum(p['series']['referral_clicks']) == 5 and sum(p['series']['conversions']) == 2
        assert len(p['series']['labels']) == 14


def test_legacy_delivery_without_items_and_zero_views(app):
    with app.app_context():
        owner = _user()
        ad = _ad(owner.whatsapp, views=0)
        _delivery(ad, owner.whatsapp, 'completed', qty=1, price=100, with_items=False)
        f = ad_performance(ad)['funnel']
        assert (f['conversions'], f['units_sold'], f['revenue_gkach']) == (1, 1, 100)   # total 110 - delivery 10
        assert f['conversion_rate_pct'] is None                                         # no division by zero


def test_owner_summary_only_counts_own_ads(app):
    with app.app_context():
        a, b = _user(), _user()
        ada, adb = _ad(a.whatsapp), _ad(b.whatsapp)
        _delivery(ada, a.whatsapp, 'completed')
        _delivery(adb, b.whatsapp, 'completed')
        s = owner_summary(a.whatsapp)
        assert s['totals']['ads'] == 1 and s['totals']['conversions'] == 1 and s['totals']['revenue_gkach'] == 100


def test_routes_access_control_and_page(app):
    with app.app_context():
        owner, other, admin = _user(), _user(), _user(admin=True)
        ad = _ad(owner.whatsapp)
        _delivery(ad, owner.whatsapp, 'completed')
        ad_id, oid, xid, aid = ad.ad_id, owner.id, other.id, admin.id

    def client(uid=None):
        c = app.test_client()
        if uid:
            with c.session_transaction() as s:
                s['_user_id'] = str(uid)
                s['_fresh'] = True
        return c

    url = f'/auth/ads/{ad_id}/performance.json'
    assert client().get(url).status_code == 302                    # anonymous -> login
    assert client(xid).get(url).status_code == 403                 # someone else's ad
    assert client(oid).get(url).status_code == 200
    assert client(aid).get(url).status_code == 200                 # admin
    assert client(oid).get('/auth/ads/does-not-exist/performance.json').status_code == 404
    page = client(oid).get('/auth/ads/performance')
    assert page.status_code == 200 and 'Sapat' in page.data.decode() and 'Vant konplete' in page.data.decode()
