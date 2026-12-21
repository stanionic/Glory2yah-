"""Admin finance summary: revenue, Gkach liability and cash out stay separate."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'finance-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.gkach_transaction import GkachTransaction
from app.models.user import User
from app.services.finance_service import finance_summary
from app.services.gkach_service import GkachService


@pytest.fixture()
def app():
    a = create_app('testing')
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
    u = User(whatsapp=_wa(), pseudo='u' + uuid.uuid4().hex[:10], name='T',
             auth_provider='whatsapp', is_active=True, is_admin=admin)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    return u


def _ad(owner, status):
    db.session.add(Ad(ad_id=str(uuid.uuid4()), user_whatsapp=owner, title='t', description='d',
                      ad_type='sell', price_gkach=10, quantity=1, publish_fee_gkach=1000,
                      admin_status='approved', payment_status=status))
    db.session.commit()


def test_numbers_are_separated_and_correct(app):
    with app.app_context():
        app.config['GKACH_TO_HTG_RATE'] = 1.2
        owner, earner = _user(), _user()
        _ad(owner.whatsapp, 'verified')
        _ad(owner.whatsapp, 'verified')
        _ad(owner.whatsapp, 'pending')          # not revenue yet
        GkachService.add_balance(earner.whatsapp, 600, 'reward', 'reward')
        GkachService.add_balance(earner.whatsapp, 100, 'welcome', 'credit')
        # a withdrawal of 500: first pending, then paid
        tx = GkachService.request_withdrawal(earner.whatsapp, 500)
        s = finance_summary()
        assert s['revenue']['verified_htg'] == 2400.0          # 2 x 1000 x 1.2
        assert s['revenue']['pending_verification_htg'] == 1200.0
        assert s['rewards']['minted_gkach'] == 600
        assert s['cash_out']['paid_htg'] == 0                   # still pending
        assert s['cash_out']['pending_requests_htg'] == 600.0   # 500 x 1.2
        assert s['gkach_liability']['in_circulation_gkach'] == 700
        assert s['kpi']['reward_cost_ratio'] == round(720.0 / 2400.0, 4)


def test_ratio_is_none_without_revenue(app):
    with app.app_context():
        assert finance_summary()['kpi']['reward_cost_ratio'] is None


def test_endpoint_is_admin_only(app):
    with app.app_context():
        admin, member = _user(admin=True), _user()
        admin_id, member_id = admin.id, member.id

    def client(uid):
        c = app.test_client()
        if uid:
            with c.session_transaction() as s:
                s['_user_id'] = str(uid)
                s['_fresh'] = True
        return c

    assert client(None).get('/admin/finance/summary').status_code == 302
    assert client(member_id).get('/admin/finance/summary').status_code == 302
    r = client(admin_id).get('/admin/finance/summary')
    assert r.status_code == 200
    assert 'revenue' in r.get_json()


def test_daily_series_and_dashboard_page(app):
    from datetime import datetime
    from app.services.finance_service import daily_series
    with app.app_context():
        app.config['GKACH_TO_HTG_RATE'] = 1.2
        owner, admin = _user(), _user(admin=True)
        _ad(owner.whatsapp, 'verified')
        GkachService.add_balance(owner.whatsapp, 50, 'reward', 'reward')
        ser = daily_series(7)
        assert len(ser['labels']) == 7 and ser['labels'][-1] == datetime.utcnow().date().isoformat()
        assert ser['revenue_htg'][-1] == 1200.0
        assert ser['rewards_htg'][-1] == 60.0
        assert ser['new_users'][-1] >= 2          # boot may add a demo account
        admin_id = admin.id
    c = app.test_client()
    assert c.get('/admin/finance').status_code == 302            # anonymous
    with c.session_transaction() as s:
        s['_user_id'] = str(admin_id)
        s['_fresh'] = True
    r = c.get('/admin/finance?days=14')
    assert r.status_code == 200
    html = r.data.decode()
    assert 'Revenus par jour' in html and '<svg' in html and 'Clics uniques par jour' in html
    assert '1,200' in html                                        # verified revenue KPI
