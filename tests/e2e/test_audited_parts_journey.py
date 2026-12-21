"""End-to-end journey with REAL accounts (registered and logged in through the HTTP forms) that
exercises every part audited so far and checks that the fixes hold together.

Accounts: a seller/borrower/advertiser (A), a buyer/poor member (B), an admin.
Money assertions use balance DELTAS (a welcome bonus may exist).
"""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'e2e-journey-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.ad import Ad
from app.models.admin_settings import AdminSettings
from app.models.bank import Investment, InvestmentProduct, Loan, LoanProduct
from app.models.delivery import Delivery
from app.models.delivery_item import DeliveryItem
from app.models.user import User
from app.services.gkach_service import GkachService

STRONG = 'Mango2026'


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config.update(WTF_CSRF_ENABLED=False, GLORYAH_IA_DAILY_QUOTA=2)
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _wa():
    return '+5093' + str(uuid.uuid4().int)[:7]


def _register(app, tag, password=STRONG):
    c = app.test_client()
    pseudo, wa = f'{tag}{uuid.uuid4().hex[:6]}', _wa()
    c.post('/auth/register', data={'name': f'User {tag}', 'pseudo': pseudo, 'whatsapp': wa, 'password': password})
    return c, pseudo, wa


def _login(app, pseudo, password=STRONG):
    c = app.test_client()
    r = c.post('/auth/login', data={'identifier': pseudo, 'password': password})
    return c, r


def _bal(app, wa):
    with app.app_context():
        return GkachService.get_balance(wa)


def test_every_audited_part_with_real_accounts(app):
    # ---------------------------------------------------------------- accounts (real forms)
    weak_client, weak_pseudo, _ = _register(app, 'weak', password='pass123')
    with app.app_context():
        assert User.query.filter_by(pseudo=weak_pseudo).first() is None, 'old hint password must be refused'

    _, a_pseudo, a_wa = _register(app, 'sell')
    _, b_pseudo, b_wa = _register(app, 'buy')
    _, adm_pseudo, adm_wa = _register(app, 'adm')
    with app.app_context():
        for p in (a_pseudo, b_pseudo, adm_pseudo):
            assert User.query.filter_by(pseudo=p).first() is not None, f'signup failed for {p}'
        User.query.filter_by(pseudo=adm_pseudo).one().is_admin = True
        db.session.commit()
        a_id = User.query.filter_by(pseudo=a_pseudo).one().id
        b_id = User.query.filter_by(pseudo=b_pseudo).one().id
        GkachService.add_balance(a_wa, 6000, 'e2e top-up', 'credit')

    a, r = _login(app, a_pseudo)
    b, _ = _login(app, b_pseudo)
    adm, _ = _login(app, adm_pseudo)
    assert a.get('/auth/ads').status_code == 200, 'seller must be logged in through the real login form'
    assert adm.get('/admin/finance').status_code == 200, 'admin must be logged in'

    # ---------------------------------------------------------------- GADE TV stays free
    with app.app_context():
        AdminSettings.set_setting('enable_gkach_notice', True)
        AdminSettings.set_setting('gkach_required_amount', 1000)
        AdminSettings.set_setting('gkach_target_date', '2099-01-01')
    assert b.get('/tv').status_code == 200 and b.get('/gadematch').status_code == 200, 'GADE TV must be free'

    # ---------------------------------------------------------------- ads: performance + access control
    with app.app_context():
        ad = Ad(ad_id=str(uuid.uuid4()), user_whatsapp=a_wa, title='Sapat E2E', description='d', ad_type='sell',
                price_gkach=100, quantity=10, publish_fee_gkach=1000, admin_status='approved',
                payment_status='verified', view_count=100)
        db.session.add(ad)
        db.session.commit()
        d = Delivery(delivery_id=str(uuid.uuid4()), ad_id=ad.ad_id, buyer_whatsapp=b_wa, seller_whatsapp=a_wa,
                     total_price=210, delivery_cost=10, status='completed', delivered_at=datetime.utcnow())
        db.session.add(d)
        db.session.flush()
        db.session.add(DeliveryItem(delivery_id=d.delivery_id, ad_id=ad.ad_id, quantity=2, price_gkach=100))
        db.session.commit()
        ad_id = ad.ad_id
    perf = a.get(f'/auth/ads/{ad_id}/performance.json')
    assert perf.status_code == 200 and perf.get_json()['funnel']['revenue_gkach'] == 200
    assert b.get(f'/auth/ads/{ad_id}/performance.json').status_code == 403, "B must not read A's ad stats"
    assert 'Sapat E2E' in a.get('/auth/ads/performance').get_data(as_text=True)

    # ---------------------------------------------------------------- admin finance: admin only, separated numbers
    assert b.get('/admin/finance').status_code == 302 and b.get('/admin/finance/summary').status_code == 302
    summary = adm.get('/admin/finance/summary').get_json()
    assert summary['revenue']['verified_htg'] == 1200.0          # 1 verified ad x 1000 Gkach x 1.2
    assert 'bank' in summary and 'subscriptions_in_gkach' in summary

    # ---------------------------------------------------------------- Jere Biznis: atomic, per-user keys
    JB = '/jere-biznis/api/subscription/pay'
    before = _bal(app, a_wa)
    r1 = a.post(JB, json={'months': 1, 'idempotency_key': 'e2e-shared-key'})
    r2 = a.post(JB, json={'months': 1, 'idempotency_key': 'e2e-shared-key'})
    assert r1.status_code == 201 and r2.get_json()['status'] == 'already_processed'
    assert _bal(app, a_wa) == before - 500, 'a replayed payment must not be charged twice'

    # ---------------------------------------------------------------- Konferans: same key from two users = two real payments
    with app.app_context():
        GkachService.add_balance(b_wa, 2000, 'e2e top-up', 'credit')
    KP = '/konferans/api/subscription/pay'
    a_before, b_before = _bal(app, a_wa), _bal(app, b_wa)
    assert a.post(KP, json={'months': 1, 'idempotency_key': 'e2e-konf-key'}).status_code == 201
    rb = b.post(KP, json={'months': 1, 'idempotency_key': 'e2e-konf-key'})
    assert rb.status_code == 201 and not rb.get_json().get('already_processed'), "B's payment must not be swallowed by A's key"
    assert _bal(app, a_wa) == a_before - 500 and _bal(app, b_wa) == b_before - 500

    # ---------------------------------------------------------------- bank: disburse once, repay, no re-disbursement
    with app.app_context():
        lp = LoanProduct(name='E2E', min_amount=100, max_amount=5000, interest_rate=10.0, duration_days=30, is_active=True)
        db.session.add(lp)
        db.session.commit()
        lp_id = lp.id
    a_before = _bal(app, a_wa)
    a.post(f'/bank/loans/apply/{lp_id}', data={'amount': '1000', 'purpose': 'stock'})
    a.post(f'/bank/loans/apply/{lp_id}', data={'amount': '1000', 'purpose': 'again'})
    with app.app_context():
        loans = Loan.query.filter_by(user_id=a_id).all()
        assert len(loans) == 1, 'only one open loan per member'
        loan_id, total_due = loans[0].loan_id, loans[0].total_due
    assert b.post(f'/bank/admin/loans/approve/{loan_id}').status_code == 302          # non-admin: refused
    adm.post(f'/bank/admin/loans/approve/{loan_id}')
    adm.post(f'/bank/admin/loans/approve/{loan_id}')                                   # double click
    assert _bal(app, a_wa) == a_before + 1000, 'loan must be disbursed exactly once'
    adm.post(f'/bank/admin/loans/reject/{loan_id}')                                    # cannot erase a disbursed loan
    a.post(f'/bank/loans/repay/{loan_id}', data={'amount': str(total_due * 5)})        # over-payment is capped
    assert _bal(app, a_wa) == a_before + 1000 - total_due
    with app.app_context():
        assert Loan.query.filter_by(loan_id=loan_id).one().status == 'completed'

    # ---------------------------------------------------------------- bank: investment matured pays without penalty
    with app.app_context():
        ip = InvestmentProduct(name='E2E-Inv', min_amount=100, interest_rate=8.0, duration_days=90,
                               early_withdrawal_penalty=10.0, is_active=True)
        db.session.add(ip)
        db.session.commit()
        inv = Investment(product_id=ip.id, user_id=b_id, amount=1000, expected_return=100, status='active',
                         matures_at=datetime.utcnow() - timedelta(days=1))
        db.session.add(inv)
        db.session.commit()
        inv_id = inv.investment_id
    b_before = _bal(app, b_wa)
    b.post(f'/bank/investments/withdraw/{inv_id}')
    b.post(f'/bank/investments/withdraw/{inv_id}')
    assert _bal(app, b_wa) == b_before + 1100, 'matured: principal + return, paid once, no penalty'

    # ---------------------------------------------------------------- GLORYAH IA: quota-aware, never crashes
    r = a.post('/gloryah-ia/chat', json={'prompt': 'Bonjou', 'mode': 'chat'})
    assert r.status_code == 200 and r.get_json()['source'] == 'fallback'               # no external LLM configured

    # ---------------------------------------------------------------- WiFi: vendors are not paid in Gkach
    from app.wifi.policy import DEFAULTS
    assert DEFAULTS['gkach_sales_enabled'] == 0

    # ---------------------------------------------------------------- hourly job runs every reminder/settlement step
    with app.app_context():
        from app.wifi.jobs import run_all
        report = run_all(datetime.utcnow())
        errors = {k: v for k, v in report.items() if k.endswith('_error')}
        assert not errors, errors

    # ---------------------------------------------------------------- the dashboard now shows the activity
    summary = adm.get('/admin/finance/summary').get_json()
    assert summary['subscriptions_in_gkach']['gkach'] >= 1500        # 1 Jere Biznis + 2 Konferans payments
    assert summary['bank']['loans_disbursed_gkach'] == 1000
