"""Bank (loans + investments): every money move is atomic, single-shot and verifiable."""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'bank-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.bank import (Investment, InvestmentProduct, Loan, LoanProduct, LoanRepayment)
from app.models.user import User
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


def _user(admin=False, balance=0):
    u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='b' + uuid.uuid4().hex[:10], name='B',
             auth_provider='whatsapp', is_active=True, is_admin=admin)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    if balance:
        GkachService.add_balance(u.whatsapp, balance, 'seed', 'credit')
    return u.id, u.whatsapp


def _client(app, uid):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c


def _bal(app, wa):
    with app.app_context():
        return GkachService.get_balance(wa)


def _loan_product():
    p = LoanProduct(name='Mikwo', min_amount=100, max_amount=10000, interest_rate=10.0, duration_days=30, is_active=True)
    db.session.add(p)
    db.session.commit()
    return p.id


def _loan(uid, pid, status='pending', amount=1000, total=1100):
    l = Loan(product_id=pid, user_id=uid, amount=amount, interest_amount=total - amount, total_due=total,
             status=status, due_date=datetime.utcnow() + timedelta(days=30))
    db.session.add(l)
    db.session.commit()
    return l.loan_id


def _inv_product(penalty=10.0, rate=8.0, days=90):
    p = InvestmentProduct(name='Epay', min_amount=100, max_amount=None, interest_rate=rate, duration_days=days,
                          early_withdrawal_penalty=penalty, is_active=True)
    db.session.add(p)
    db.session.commit()
    return p.id


def _investment(uid, pid, amount=1000, expected=100, matures_in_days=30, auto_renew=False):
    i = Investment(product_id=pid, user_id=uid, amount=amount, expected_return=expected, status='active',
                   auto_renew=auto_renew, matures_at=datetime.utcnow() + timedelta(days=matures_in_days))
    db.session.add(i)
    db.session.commit()
    return i.investment_id


# ----------------------------------------------------------------- loans: approval
def test_approving_twice_disburses_once(app):
    with app.app_context():
        admin, _ = _user(admin=True)
        borrower, bwa = _user()
        lid = _loan(borrower, _loan_product(), amount=1000)
    c = _client(app, admin)
    c.post(f'/bank/admin/loans/approve/{lid}')
    c.post(f'/bank/admin/loans/approve/{lid}')                 # double click / second admin
    assert _bal(app, bwa) == 1000


def test_cannot_reject_a_disbursed_loan_nor_approve_a_rejected_one(app):
    with app.app_context():
        admin, _ = _user(admin=True)
        borrower, bwa = _user()
        pid = _loan_product()
        active, rejected = _loan(borrower, pid, status='pending'), _loan(borrower, pid, status='rejected')
    c = _client(app, admin)
    c.post(f'/bank/admin/loans/approve/{active}')
    c.post(f'/bank/admin/loans/reject/{active}')               # must not erase the debt
    c.post(f'/bank/admin/loans/approve/{rejected}')            # must not pay a rejected loan
    with app.app_context():
        assert Loan.query.filter_by(loan_id=active).one().status == 'active'
        assert Loan.query.filter_by(loan_id=rejected).one().status == 'rejected'
    assert _bal(app, bwa) == 1000


def test_non_admin_cannot_approve(app):
    with app.app_context():
        member, mwa = _user()
        borrower, bwa = _user()
        lid = _loan(borrower, _loan_product())
    _client(app, member).post(f'/bank/admin/loans/approve/{lid}')
    with app.app_context():
        assert Loan.query.filter_by(loan_id=lid).one().status == 'pending'
    assert _bal(app, bwa) == 0


# ----------------------------------------------------------------- loans: repayment
def test_repayment_is_atomic_when_recording_fails(app, monkeypatch):
    with app.app_context():
        borrower, bwa = _user(balance=2000)
        lid = _loan(borrower, _loan_product(), status='active')
    def boom(self, *a, **k):
        raise RuntimeError('db hiccup after the debit')
    monkeypatch.setattr(LoanRepayment, '__init__', boom)
    _client(app, borrower).post(f'/bank/loans/repay/{lid}', data={'amount': '500'})
    assert _bal(app, bwa) == 2000                               # nothing debited without a repayment row


def test_repayment_caps_at_remaining_and_completes_once(app):
    with app.app_context():
        borrower, bwa = _user(balance=5000)
        lid = _loan(borrower, _loan_product(), status='active', total=1100)
    c = _client(app, borrower)
    c.post(f'/bank/loans/repay/{lid}', data={'amount': '9999'})   # more than owed
    c.post(f'/bank/loans/repay/{lid}', data={'amount': '500'})    # loan already completed
    assert _bal(app, bwa) == 5000 - 1100
    with app.app_context():
        loan = Loan.query.filter_by(loan_id=lid).one()
        assert loan.status == 'completed' and loan.repaid_at is not None
        assert LoanRepayment.query.filter_by(loan_id=lid).count() == 1


# ----------------------------------------------------------------- loans: application
def test_non_numeric_amounts_do_not_crash(app):
    with app.app_context():
        member, _ = _user(balance=500)
        lp, ip = _loan_product(), _inv_product()
    c = _client(app, member)
    assert c.post(f'/bank/loans/apply/{lp}', data={'amount': 'abc'}).status_code in (302, 400)
    assert c.post(f'/bank/investments/invest/{ip}', data={'amount': ''}).status_code in (302, 400)


def test_only_one_open_loan_per_member_by_default(app):
    with app.app_context():
        member, _ = _user()
        pid = _loan_product()
    c = _client(app, member)
    c.post(f'/bank/loans/apply/{pid}', data={'amount': '500', 'purpose': 'a'})
    c.post(f'/bank/loans/apply/{pid}', data={'amount': '500', 'purpose': 'b'})
    with app.app_context():
        assert Loan.query.filter_by(user_id=member).count() == 1


# ----------------------------------------------------------------- investments
def test_invest_is_atomic_when_recording_fails(app, monkeypatch):
    with app.app_context():
        member, mwa = _user(balance=2000)
        pid = _inv_product()
    def boom(self, *a, **k):
        raise RuntimeError('db hiccup after the debit')
    monkeypatch.setattr(Investment, '__init__', boom)
    _client(app, member).post(f'/bank/investments/invest/{pid}', data={'amount': '1000'})
    assert _bal(app, mwa) == 2000


def test_early_withdrawal_pays_principal_minus_penalty_once(app):
    with app.app_context():
        member, mwa = _user()
        iid = _investment(member, _inv_product(penalty=10.0), amount=1000, matures_in_days=30)
    c = _client(app, member)
    c.post(f'/bank/investments/withdraw/{iid}')
    c.post(f'/bank/investments/withdraw/{iid}')                # double click
    assert _bal(app, mwa) == 900


def test_withdrawing_a_matured_investment_pays_principal_plus_return_without_penalty(app):
    with app.app_context():
        member, mwa = _user()
        iid = _investment(member, _inv_product(penalty=10.0), amount=1000, expected=100, matures_in_days=-1)
    _client(app, member).post(f'/bank/investments/withdraw/{iid}')
    assert _bal(app, mwa) == 1100
    with app.app_context():
        assert Investment.query.filter_by(investment_id=iid).one().status == 'completed'


def test_settlement_job_pays_matured_once_and_leaves_the_rest(app):
    from app.services.bank_service import settle_matured_investments
    with app.app_context():
        a, awa = _user()
        b, bwa = _user()
        pid = _inv_product()
        done = _investment(a, pid, amount=1000, expected=100, matures_in_days=-2)
        _investment(b, pid, amount=500, expected=50, matures_in_days=10)
        assert settle_matured_investments() == 1
        assert settle_matured_investments() == 0               # idempotent
        assert GkachService.get_balance(awa) == 1100 and GkachService.get_balance(bwa) == 0
        assert Investment.query.filter_by(investment_id=done).one().status == 'completed'


def test_auto_renew_rolls_principal_plus_return_into_a_new_investment(app):
    from app.services.bank_service import settle_matured_investments
    with app.app_context():
        a, awa = _user()
        pid = _inv_product(rate=8.0, days=90)
        _investment(a, pid, amount=1000, expected=100, matures_in_days=-1, auto_renew=True)
        assert settle_matured_investments() == 1
        assert GkachService.get_balance(awa) == 0              # rolled over, not paid out
        new = Investment.query.filter_by(user_id=a, status='active').one()
        assert new.amount == 1100 and new.auto_renew is True and new.matures_at > datetime.utcnow()
        assert Investment.query.filter_by(user_id=a, status='completed').count() == 1


def test_finance_summary_reports_bank_exposure(app):
    from app.services.finance_service import finance_summary
    with app.app_context():
        member, _ = _user()
        _loan(member, _loan_product(), status='active', amount=1000, total=1100)
        _investment(member, _inv_product(), amount=500, expected=40)
        b = finance_summary()['bank']
        assert b['loans_outstanding_gkach'] == 1100
        assert b['investment_liability_gkach'] == 540


def test_investments_page_offers_the_right_button(app):
    with app.app_context():
        member, _ = _user()
        pid = _inv_product(penalty=10.0)
        _investment(member, pid, amount=1000, expected=100, matures_in_days=-1)   # matured
        _investment(member, pid, amount=500, expected=40, matures_in_days=30)     # still running
    html = _client(app, member).get('/bank/investments/my').get_data(as_text=True)
    assert 'Reklame 1100 Gk' in html and 'Pa gen penalite' in html                # matured: full payout, no penalty
    assert html.count('Retranche (bonè)') == 1                                    # only the running one is "early"
