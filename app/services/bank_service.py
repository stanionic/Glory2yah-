"""Bank (loans + investments): every money move is ONE transaction.

Rules enforced here (the routes only call these functions):
- the row concerned is locked (SELECT ... FOR UPDATE where the DB supports it) and its STATE is
  re-checked inside the lock, so a double click / two admins cannot pay twice;
- the Gkach ledger entry and the bank record are committed together (_commit=False + one commit):
  a failure after the debit rolls the debit back;
- amounts are validated integers > 0 (no 500 on bad input).
"""
from datetime import datetime, timedelta

from flask import current_app
from sqlalchemy import func

from app import db
from app.models.bank import (Investment, InvestmentProduct, Loan, LoanProduct, LoanRepayment)
from app.models.user import User
from app.services.gkach_service import GkachService
from app.utils.validators import ValidationError


class BankError(Exception):
    """A business-rule refusal whose message is safe to show to the user."""


def parse_amount(value, label='Kantite'):
    try:
        amount = int(str(value).strip())
    except (TypeError, ValueError):
        raise BankError(f'{label} dwe yon nonb antye.')
    if amount <= 0:
        raise BankError(f'{label} dwe pozitif.')
    return amount


def _locked(model, **filters):
    """Serialise concurrent requests on one row, on ANY database.

    SELECT ... FOR UPDATE is ignored by SQLite, so a double POST read the same state twice
    (measured in a real browser: a loan approved twice at the same instant was paid twice).
    Writing first fixes that portably: on SQLite the UPDATE takes the write lock until commit,
    on PostgreSQL it takes the row lock. The state is then re-read AFTER the winner committed.
    """
    q = db.session.query(model).filter_by(**filters)
    if q.update({model.id: model.id}, synchronize_session=False) == 0:
        return None
    return q.populate_existing().with_for_update().first()


# ------------------------------------------------------------------ loans
def apply_loan(user, product, amount, purpose=''):
    amount = parse_amount(amount)
    if not product.is_active:
        raise BankError('Pwodui prè sa a pa disponib ankò.')
    if amount < product.min_amount or amount > product.max_amount:
        raise BankError(f'Kantite dwe ant {product.min_amount} ak {product.max_amount} Gkach')
    max_open = int(current_app.config.get('BANK_MAX_OPEN_LOANS', 1) or 0)
    if max_open > 0:
        open_loans = Loan.query.filter(Loan.user_id == user.id,
                                       Loan.status.in_(['pending', 'active', 'defaulted'])).count()
        if open_loans >= max_open:
            raise BankError('Ou gen deja yon prè an kou oswa an atant. Fini li anvan ou mande yon lòt.')
    interest = int(amount * product.interest_rate / 100 * product.duration_days / 365)
    loan = Loan(product_id=product.id, user_id=user.id, amount=amount, interest_amount=interest,
                total_due=amount + interest, purpose=purpose, status='pending',
                due_date=datetime.utcnow() + timedelta(days=product.duration_days))
    db.session.add(loan)
    db.session.commit()
    return loan


def approve_loan(loan_id):
    """pending -> active and disburse, atomically. Anything else is refused (no re-disbursement)."""
    try:
        loan = _locked(Loan, loan_id=loan_id)
        if loan is None:
            raise BankError('Prè pa jwenn.')
        if loan.status != 'pending':
            raise BankError(f'Prè sa a pa an atant (estati: {loan.status}).')
        borrower = db.session.get(User, loan.user_id)
        if borrower is None or not borrower.whatsapp:
            raise BankError('Kont Gkach anprentè a pa jwenn.')
        loan.status = 'active'
        loan.approved_at = datetime.utcnow()
        GkachService.add_balance(borrower.whatsapp, loan.amount, f"Prè apwouve: {loan.loan_id[:8]}",
                                 'loan_disbursement', _commit=False)
        db.session.commit()
        return loan
    except Exception:
        db.session.rollback()
        raise


def reject_loan(loan_id):
    try:
        loan = _locked(Loan, loan_id=loan_id)
        if loan is None:
            raise BankError('Prè pa jwenn.')
        if loan.status != 'pending':
            raise BankError('Sèlman yon prè an atant ka rejte (li ka deja gen lajan desanble).')
        loan.status = 'rejected'
        db.session.commit()
        return loan
    except Exception:
        db.session.rollback()
        raise


def repay_loan(user, loan_id, amount):
    amount = parse_amount(amount)
    try:
        loan = _locked(Loan, loan_id=loan_id, user_id=user.id)
        if loan is None:
            raise BankError('Prè pa jwenn.')
        if loan.status not in ('active', 'defaulted'):
            raise BankError('Prè sa a pa aktif')
        paid = int(db.session.query(func.coalesce(func.sum(LoanRepayment.amount), 0))
                   .filter_by(loan_id=loan.loan_id).scalar() or 0)
        remaining = loan.total_due - paid
        if remaining <= 0:
            raise BankError('Prè sa a deja peye nèt.')
        amount = min(amount, remaining)
        try:
            GkachService.deduct_balance(user.whatsapp, amount, f"Rembousman prè {loan.loan_id[:8]}",
                                        'loan_repayment', _commit=False)
        except ValidationError as e:
            raise BankError(str(e))
        db.session.add(LoanRepayment(loan_id=loan.loan_id, amount=amount))
        if paid + amount >= loan.total_due:
            loan.status = 'completed'
            loan.repaid_at = datetime.utcnow()
        db.session.commit()
        return amount
    except Exception:
        db.session.rollback()
        raise


# ------------------------------------------------------------ investments
def _expected_return(amount, product):
    return int(amount * product.interest_rate / 100 * product.duration_days / 365)


def invest(user, product, amount, auto_renew=False):
    amount = parse_amount(amount)
    if not product.is_active:
        raise BankError('Pwodui envestisman sa a pa disponib ankò.')
    if amount < product.min_amount:
        raise BankError(f'Kantite minimòm se {product.min_amount} Gkach')
    if product.max_amount and amount > product.max_amount:
        raise BankError(f'Kantite maksimòm se {product.max_amount} Gkach')
    try:
        try:
            GkachService.deduct_balance(user.whatsapp, amount, f"Envestisman: {product.name}",
                                        'investment', _commit=False)
        except ValidationError as e:
            raise BankError(str(e))
        inv = Investment(product_id=product.id, user_id=user.id, amount=amount,
                         expected_return=_expected_return(amount, product), auto_renew=auto_renew,
                         status='active', matures_at=datetime.utcnow() + timedelta(days=product.duration_days))
        db.session.add(inv)
        db.session.commit()
        return inv
    except Exception:
        db.session.rollback()
        raise


def withdraw_investment(user, investment_id, now=None):
    """Matured -> principal + return, no penalty. Early -> principal minus penalty. Single shot."""
    now = now or datetime.utcnow()
    try:
        inv = _locked(Investment, investment_id=investment_id, user_id=user.id)
        if inv is None:
            raise BankError('Envestisman pa jwenn.')
        if inv.status != 'active':
            raise BankError('Envestisman sa a pa aktif')
        if inv.matures_at <= now:
            paid, penalty, kind = inv.amount + inv.expected_return, 0, 'matured'
            inv.status = 'completed'
            desc, ttype = f"Envestisman rive nan tèm {inv.investment_id[:8]}", 'investment_maturity'
        else:
            penalty = int(inv.amount * inv.product.early_withdrawal_penalty / 100)
            paid, kind = inv.amount - penalty, 'early'
            inv.status = 'withdrawn_early'
            desc = f"Retrè envestisman {inv.investment_id[:8]} (penalite {penalty} Gkach)"
            ttype = 'investment_withdrawal'
        inv.withdrawn_at = now
        GkachService.add_balance(user.whatsapp, paid, desc, ttype, _commit=False)
        db.session.commit()
        return {'kind': kind, 'paid': paid, 'penalty': penalty}
    except Exception:
        db.session.rollback()
        raise


def settle_matured_investments(now=None):
    """Hourly job: pay (or auto-renew) every active investment that reached maturity. Idempotent."""
    now = now or datetime.utcnow()
    ids = [r[0] for r in db.session.query(Investment.investment_id).filter(
        Investment.status == 'active', Investment.matures_at <= now).all()]
    settled = 0
    for iid in ids:
        try:
            inv = _locked(Investment, investment_id=iid)
            if inv is None or inv.status != 'active' or inv.matures_at > now:
                db.session.rollback()
                continue
            user = db.session.get(User, inv.user_id)
            if user is None or not user.whatsapp:
                db.session.rollback()
                continue
            total = inv.amount + inv.expected_return
            product = inv.product
            inv.status = 'completed'
            inv.withdrawn_at = now
            GkachService.add_balance(user.whatsapp, total, f"Envestisman rive nan tèm {inv.investment_id[:8]}",
                                     'investment_maturity', _commit=False)
            renewed = False
            if (inv.auto_renew and product is not None and product.is_active
                    and total >= (product.min_amount or 0)
                    and not (product.max_amount and total > product.max_amount)):
                GkachService.deduct_balance(user.whatsapp, total, f"Renouvèlman otomatik: {product.name}",
                                            'investment', _commit=False)
                db.session.add(Investment(product_id=product.id, user_id=user.id, amount=total,
                                          expected_return=_expected_return(total, product), auto_renew=True,
                                          status='active', matures_at=now + timedelta(days=product.duration_days)))
                renewed = True
            db.session.commit()
            settled += 1
            try:
                from app.services.notification_hub import NotificationHub
                NotificationHub.create(
                    recipient_id=user.id, title='Envestisman ou rive nan tèm',
                    message=(f'{total} Gkach renouvle otomatikman.' if renewed else f'{total} Gkach antre nan balans ou.'),
                    category='system', entity_type='investment', entity_id=inv.id, aggregate=False, force=True)
            except Exception:
                db.session.rollback()
        except Exception as e:                                  # one bad row never blocks the others
            db.session.rollback()
            current_app.logger.error('bank settlement failed for %s: %s', iid, e)
    return settled
