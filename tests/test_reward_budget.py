"""Batch click rewards are capped at GKACH_REWARD_BUDGET_PCT % of the batch's ad fees."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'reward-budget-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.batch import Batch
from app.models.batch_ad import BatchAd
from app.models.batch_click import BatchClick
from app.services.gkach_service import GkachService


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config.update(GKACH_CLICKS_REQUIRED=1, GKACH_REWARD_AMOUNT=10,
                    GKACH_MAX_CLICKS_PER_IP=999, GKACH_MAX_CLICKS_PER_DEVICE=999,
                    GKACH_MAX_CLICKS_PER_HOUR=0)
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _wa():
    return '+5094' + str(uuid.uuid4().int)[:7]


def _batch(with_ad=True, fee=1000):
    b = Batch(batch_id=str(uuid.uuid4()))
    db.session.add(b)
    if with_ad:
        ad = Ad(ad_id=str(uuid.uuid4()), user_whatsapp=_wa(), title='t', description='d',
                ad_type='sell', price_gkach=10, quantity=1, publish_fee_gkach=fee,
                admin_status='approved', payment_status='verified')
        db.session.add(ad)
        db.session.flush()
        db.session.add(BatchAd(batch_id=b.batch_id, ad_id=ad.ad_id, position=0))
    db.session.commit()
    return b.batch_id


def _click(batch_id, referrer):
    return GkachService.track_batch_click(batch_id, referrer, clicker_whatsapp=_wa())


def test_rewards_stop_at_budget_but_clicks_are_still_recorded(app):
    with app.app_context():
        bid, ref = _batch(fee=1000), _wa()        # budget = 40% of 1000 = 400 Gkach = 40 rewards
        for _ in range(45):
            assert _click(bid, ref) is True
        assert GkachService.get_balance(ref) == 400
        assert BatchClick.query.filter_by(batch_id=bid).count() == 45
        assert db.session.query(Batch).filter_by(batch_id=bid).one().click_rewards == 400


def test_budget_scales_with_number_of_ads_in_the_batch(app):
    with app.app_context():
        bid, ref = _batch(fee=1000), _wa()
        extra = Ad(ad_id=str(uuid.uuid4()), user_whatsapp=_wa(), title='t2', description='d',
                   ad_type='sell', price_gkach=10, quantity=1, publish_fee_gkach=1000,
                   admin_status='approved', payment_status='verified')
        db.session.add(extra)
        db.session.flush()
        db.session.add(BatchAd(batch_id=bid, ad_id=extra.ad_id, position=1))
        db.session.commit()                         # 2 ads -> budget 800
        for _ in range(100):
            _click(bid, ref)
        assert GkachService.get_balance(ref) == 800


def test_cap_can_be_disabled(app):
    with app.app_context():
        app.config['GKACH_REWARD_BUDGET_PCT'] = 0
        bid, ref = _batch(fee=1000), _wa()
        for _ in range(45):
            _click(bid, ref)
        assert GkachService.get_balance(ref) == 450


def test_batch_without_ads_keeps_previous_behaviour(app):
    with app.app_context():
        bid, ref = _batch(with_ad=False), _wa()
        for _ in range(5):
            _click(bid, ref)
        assert GkachService.get_balance(ref) == 50


def test_velocity_guard_rejects_bursts_and_recovers_after_an_hour(app):
    from datetime import datetime, timedelta
    with app.app_context():
        app.config['GKACH_MAX_CLICKS_PER_HOUR'] = 5
        bid, ref = _batch(fee=100000), _wa()
        results = [_click(bid, ref) for _ in range(8)]
        assert results == [True] * 5 + [False] * 3
        assert BatchClick.query.filter_by(batch_id=bid).count() == 5
        assert GkachService.get_balance(ref) == 50          # only the 5 accepted clicks paid
        for c in BatchClick.query.filter_by(batch_id=bid).all():
            c.created_at = datetime.utcnow() - timedelta(hours=2)
        db.session.commit()
        assert _click(bid, ref) is True                     # window rolled over
