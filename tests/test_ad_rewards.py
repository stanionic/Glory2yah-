"""Per-AD sharing rewards: click, share, viral re-share, purchase.

A connected user shares ONE ad with a signed link and earns when that ad is
clicked, shared onward, or bought. These tests pin down:

  * one reward per unique (ad, sharer, clicker) and no self-rewards;
  * own-share and viral re-share daily caps;
  * signed/expiring tokens and attribution;
  * purchase rewards stay PENDING until delivery completion, then settle once;
  * cancellation voids a pending purchase reward;
  * every paid event creates a real-time notification for the sharer.
"""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'ad-reward-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.ad_attribution import AdAttribution
from app.models.ad_reward_event import AdRewardEvent
from app.models.notification import Notification
from app.models.user import User
from app.services.ad_reward_service import AdRewardService
from app.services.delivery_service import DeliveryService
from app.services.gkach_service import GkachService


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
    user = User(
        whatsapp=_wa(),
        pseudo='u' + uuid.uuid4().hex[:10],
        name='Tester',
        auth_provider='whatsapp',
        is_active=True,
        is_admin=admin,
    )
    user.set_password('Str0ng-Passw0rd!')
    db.session.add(user)
    db.session.commit()
    return user


def _ad(owner_wa):
    ad = Ad(
        ad_id=str(uuid.uuid4()),
        user_whatsapp=owner_wa,
        title='Telephone pataje',
        description='ok',
        ad_type='sell',
        price_gkach=100,
        quantity=5,
        admin_status='approved',
        payment_status='approved',
    )
    db.session.add(ad)
    db.session.commit()
    return ad.ad_id


def _balance(wa):
    return GkachService.get_balance(wa)


def _client(app, user):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    return client


def _notifications(user, notification_type=None):
    query = Notification.query.filter_by(recipient_id=user.id)
    if notification_type:
        query = query.filter_by(type=notification_type)
    return query.all()


@pytest.fixture()
def world(app):
    with app.app_context():
        seller = _user()
        sharer = _user()
        clicker = _user()
        buyer = _user()
        ad = _ad(seller.whatsapp)
        yield {
            'app': app,
            'seller': seller,
            'sharer': sharer,
            'clicker': clicker,
            'buyer': buyer,
            'ad': ad,
        }


# ───────────────────────────────── clicks ─────────────────────────────────
def test_click_pays_sharer_once_and_rejects_self(world):
    sharer = world['sharer']
    clicker = world['clicker']
    ad = world['ad']
    click_reward = int(world['app'].config['GKACH_AD_CLICK_REWARD'])

    assert AdRewardService.track_click(
        ad, sharer.whatsapp, clicker.whatsapp,
        clicker_ip='203.0.113.10', clicker_device='device-a') is True
    assert _balance(sharer.whatsapp) == click_reward

    # The same visitor clicking again is not a second reward.
    assert AdRewardService.track_click(
        ad, sharer.whatsapp, clicker.whatsapp,
        clicker_ip='203.0.113.10', clicker_device='device-a') is False
    assert _balance(sharer.whatsapp) == click_reward

    # A sharer cannot earn from their own click.
    assert AdRewardService.track_click(
        ad, sharer.whatsapp, sharer.whatsapp,
        clicker_ip='203.0.113.11', clicker_device='device-b') is False
    assert _balance(sharer.whatsapp) == click_reward

    events = AdRewardEvent.query.filter_by(
        ad_id=ad, event_type='click').all()
    assert len(events) == 1
    assert events[0].status == 'paid'

    assert _notifications(sharer, 'ad_reward_click'), \
        'the sharer must be notified in real time about a click'


def test_click_respects_per_ip_and_per_device_caps(world):
    sharer = world['sharer']
    ad = world['ad']
    max_ip = int(world['app'].config['GKACH_MAX_CLICKS_PER_IP'])

    # Fresh visitors from the same IP: only max_ip clicks are paid.
    for _ in range(max_ip + 2):
        visitor = _user()
        AdRewardService.track_click(
            ad, sharer.whatsapp, visitor.whatsapp,
            clicker_ip='198.51.100.7',
            clicker_device='dev-' + uuid.uuid4().hex)

    paid = AdRewardEvent.query.filter_by(
        ad_id=ad, event_type='click', status='paid').count()
    assert paid == max_ip


# ───────────────────────────────── tokens ─────────────────────────────────
def test_referral_token_is_signed_and_ad_bound(world):
    sharer = world['sharer']
    ad = world['ad']

    token = AdRewardService.create_token(ad, sharer.id)
    assert AdRewardService.read_token(token, ad) == str(sharer.id)
    assert AdRewardService.read_token(token + 'tampered', ad) is None
    assert AdRewardService.read_token(token, str(uuid.uuid4())) is None
    assert AdRewardService.read_token('', ad) is None
    assert AdRewardService.read_token(None, ad) is None

    with world['app'].test_request_context('/'):
        share_url = AdRewardService.share_url(ad, sharer.id, external=False)
        external_url = AdRewardService.share_url(ad, sharer.id, external=True)
    assert f'/ad/{ad}' in share_url
    assert 'ref=' in share_url
    assert external_url.startswith('http')
    assert 'ref=' in external_url


# ───────────────────────────────── shares ─────────────────────────────────
def test_own_share_is_capped_per_day(world):
    sharer = world['sharer']
    ad = world['ad']
    cap = int(world['app'].config['GKACH_AD_MAX_SHARES_PER_DAY'])
    share_reward = int(world['app'].config['GKACH_AD_SHARE_REWARD'])

    platforms = ['whatsapp', 'facebook', 'copy', 'telegram', 'other']
    rewarded = 0
    for platform in platforms:
        result = AdRewardService.track_share(ad, sharer.whatsapp, platform=platform)
        rewarded += 1 if result['own_rewarded'] else 0

    assert rewarded == min(cap, len(platforms))
    assert _balance(sharer.whatsapp) == rewarded * share_reward
    assert _notifications(sharer, 'ad_reward_share')

    # Repeating an already-rewarded platform never pays twice.
    again = AdRewardService.track_share(ad, sharer.whatsapp, platform='whatsapp')
    assert again['own_rewarded'] is False


def test_viral_reshare_pays_the_original_sharer(world):
    sharer = world['sharer']
    visitor = world['clicker']
    ad = world['ad']
    share_reward = int(world['app'].config['GKACH_AD_SHARE_REWARD'])

    before = _balance(sharer.whatsapp)
    result = AdRewardService.track_share(
        ad, visitor.whatsapp, platform='whatsapp',
        source_referrer_whatsapp=sharer.whatsapp)

    assert result['own_rewarded'] is True
    assert result['reshare_rewarded'] is True
    assert _balance(sharer.whatsapp) == before + share_reward

    reshare = AdRewardEvent.query.filter_by(
        ad_id=ad, event_type='reshare',
        referrer_whatsapp=sharer.whatsapp).one()
    assert reshare.actor_whatsapp == visitor.whatsapp
    assert _notifications(sharer, 'ad_reward_reshare')


# ─────────────────────────── purchase + settlement ────────────────────────
def _delivery_for(world, quantity=2):
    buyer = world['buyer']
    seller = world['seller']
    ad = world['ad']
    delivery = DeliveryService.create_delivery(
        buyer.whatsapp,
        seller.whatsapp,
        cart_items=[{
            'ad_id': ad,
            'quantity': quantity,
            'price_gkach': 100,
        }],
        total_price=100 * quantity,
        delivery_address='Test',
    )
    return delivery.delivery_id


def test_purchase_reward_is_pending_until_completion(world):
    sharer = world['sharer']
    buyer = world['buyer']
    ad = world['ad']
    fixed = int(world['app'].config['GKACH_AD_PURCHASE_REWARD'])
    pct = int(world['app'].config['GKACH_AD_PURCHASE_PCT'])

    assert AdRewardService.set_attribution(ad, buyer.whatsapp, sharer.whatsapp)
    delivery_id = _delivery_for(world, quantity=2)

    event = AdRewardEvent.query.filter_by(
        delivery_id=delivery_id, event_type='purchase').one()
    expected = fixed + int(round(200 * pct / 100.0))
    assert event.status == 'pending'
    assert event.amount == expected
    assert event.referrer_whatsapp == sharer.whatsapp
    assert _balance(sharer.whatsapp) == 0, 'nothing is paid before completion'

    DeliveryService.update_status(delivery_id, 'awaiting_delivery')
    DeliveryService.mark_completed(delivery_id)

    db.session.refresh(event)
    assert event.status == 'paid'
    assert _balance(sharer.whatsapp) == expected
    assert _notifications(sharer, 'ad_reward_purchase')

    # Completing twice is impossible, and a re-settle pays nothing extra.
    AdRewardService.settle_delivery_rewards(delivery_id)
    db.session.commit()
    assert _balance(sharer.whatsapp) == expected


def test_cancelled_delivery_voids_pending_purchase_reward(world):
    sharer = world['sharer']
    buyer = world['buyer']
    ad = world['ad']

    assert AdRewardService.set_attribution(ad, buyer.whatsapp, sharer.whatsapp)
    delivery_id = _delivery_for(world, quantity=1)

    event = AdRewardEvent.query.filter_by(
        delivery_id=delivery_id, event_type='purchase').one()
    assert event.status == 'pending'

    DeliveryService.cancel_delivery(delivery_id, buyer.whatsapp)

    db.session.refresh(event)
    assert event.status == 'cancelled'
    assert _balance(sharer.whatsapp) == 0


def test_self_attribution_never_creates_a_purchase_reward(world):
    buyer = world['buyer']
    ad = world['ad']

    assert AdRewardService.set_attribution(ad, buyer.whatsapp, buyer.whatsapp) is None
    assert AdAttribution.query.filter_by(
        visitor_whatsapp=buyer.whatsapp, ad_id=ad).count() == 0

    delivery_id = _delivery_for(world, quantity=1)
    assert AdRewardEvent.query.filter_by(
        delivery_id=delivery_id, event_type='purchase').count() == 0


def test_queueing_purchase_rewards_is_idempotent(world):
    sharer = world['sharer']
    buyer = world['buyer']
    ad = world['ad']
    AdRewardService.set_attribution(ad, buyer.whatsapp, sharer.whatsapp)

    delivery_id = _delivery_for(world, quantity=1)
    items = [{'ad_id': ad, 'quantity': 1, 'price_gkach': 100}]
    AdRewardService.queue_purchase_rewards(delivery_id, buyer.whatsapp, items)
    db.session.commit()

    assert AdRewardEvent.query.filter_by(
        delivery_id=delivery_id, event_type='purchase').count() == 1


# ───────────────────────────── HTTP wiring ────────────────────────────────
def test_share_endpoint_returns_signed_link_and_pays_once(world):
    sharer = world['sharer']
    ad = world['ad']
    client = _client(world['app'], sharer)

    first = client.post(
        f'/s/a/{ad}/share',
        json={'platform': 'whatsapp'},
    )
    assert first.status_code == 200
    data = first.get_json()
    assert data['success'] is True
    assert 'ref=' in data['share_url']
    assert data['own_rewarded'] is True

    second = client.post(
        f'/s/a/{ad}/share',
        json={'platform': 'whatsapp'},
    )
    assert second.status_code == 200
    assert second.get_json()['own_rewarded'] is False


def test_view_ad_with_ref_pays_click_and_sets_attribution(world):
    sharer = world['sharer']
    clicker = world['clicker']
    ad = world['ad']
    click_reward = int(world['app'].config['GKACH_AD_CLICK_REWARD'])

    token = AdRewardService.create_token(ad, sharer.id)
    client = _client(world['app'], clicker)
    response = client.get(f'/ad/{ad}?ref={token}')

    assert response.status_code == 200
    assert _balance(sharer.whatsapp) == click_reward

    attribution = AdAttribution.query.filter_by(
        visitor_whatsapp=clicker.whatsapp, ad_id=ad).one()
    assert attribution.referrer_whatsapp == sharer.whatsapp
    assert b'Pataje' in response.data


def test_forged_ref_never_pays_or_attributes(world):
    sharer = world['sharer']
    clicker = world['clicker']
    ad = world['ad']

    client = _client(world['app'], clicker)
    response = client.get(f'/ad/{ad}?ref=forged-token')

    assert response.status_code == 200
    assert _balance(sharer.whatsapp) == 0
    assert AdAttribution.query.filter_by(
        visitor_whatsapp=clicker.whatsapp, ad_id=ad).count() == 0


# ───────────────────────────── dashboard pages ────────────────────────────
def test_rewards_dashboard_renders_per_ad_section(world):
    sharer = world['sharer']
    clicker = world['clicker']
    ad = world['ad']

    AdRewardService.track_click(
        ad, sharer.whatsapp, clicker.whatsapp,
        clicker_ip='203.0.113.30', clicker_device='dash-device')

    client = _client(world['app'], sharer)
    response = client.get('/gkach/rewards/dashboard')

    assert response.status_code == 200
    assert 'Rekonpans pa AD'.encode() in response.data


def test_admin_rewards_renders_per_ad_section(world):
    admin = _user(admin=True)
    sharer = world['sharer']
    clicker = world['clicker']
    ad = world['ad']

    AdRewardService.track_click(
        ad, sharer.whatsapp, clicker.whatsapp,
        clicker_ip='203.0.113.31', clicker_device='admin-device')

    client = _client(world['app'], admin)
    response = client.get('/admin/rewards')

    assert response.status_code == 200
    assert 'Rekonpans pa AD'.encode() in response.data
