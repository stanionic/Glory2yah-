"""
Bank Blueprint - Loans and Investments
"""
from flask import Blueprint, render_template, request, redirect, url_for, flash, current_app
from flask_login import login_required, current_user
from app import db
from app.models.bank import LoanProduct, Loan, LoanRepayment, InvestmentProduct, Investment
from app.models.user_gkach import UserGkach
from app.services.gkach_service import GkachService
from app.services import bank_service
from app.services.bank_service import BankError
from app.utils.validators import ValidationError
from datetime import datetime, timedelta
import uuid

bank_bp = Blueprint('bank', __name__, url_prefix='/bank')


@bank_bp.route('/')
@login_required
def dashboard():
    """Bank dashboard"""
    # Get user's Gkach balance
    gkach_balance = GkachService.get_balance(current_user.whatsapp)

    # Get active loans
    active_loans = Loan.query.filter_by(
        user_id=current_user.id,
        status='active'
    ).all()

    # Get active investments
    active_investments = Investment.query.filter_by(
        user_id=current_user.id,
        status='active'
    ).all()

    # Calculate total loan due
    total_loan_due = sum(loan.total_due for loan in active_loans)

    # Calculate total invested
    total_invested = sum(inv.amount for inv in active_investments)

    return render_template(
        'bank_dashboard.html',
        gkach_balance=gkach_balance,
        active_loans=active_loans,
        active_investments=active_investments,
        total_loan_due=total_loan_due,
        total_invested=total_invested
    )


@bank_bp.route('/loans')
@login_required
def loan_list():
    """List loan products and user's loans"""
    loan_products = LoanProduct.query.filter_by(is_active=True).all()
    user_loans = Loan.query.filter_by(user_id=current_user.id).order_by(Loan.created_at.desc()).all()
    return render_template('loan_list.html', loan_products=loan_products, user_loans=user_loans)


@bank_bp.route('/loans/apply/<int:product_id>', methods=['GET', 'POST'])
@login_required
def loan_apply(product_id):
    """Apply for a loan"""
    product = LoanProduct.query.get_or_404(product_id)

    if request.method == 'POST':
        try:
            loan = bank_service.apply_loan(current_user, product, request.form.get('amount'),
                                           request.form.get('purpose', ''))
        except BankError as e:
            flash(str(e), 'error')
            return redirect(url_for('bank.loan_apply', product_id=product_id))

        # A loan stays 'pending' until an admin approves (and credits) it.
        try:
            from app.services.admin_approval_alerts import alert_loan_request
            alert_loan_request(loan, product, current_user)
        except Exception as _alert_err:
            current_app.logger.warning('loan approval alert failed: %s', _alert_err)

        flash('Demann prè ou anrejistre! Admin ap revize li.', 'success')
        return redirect(url_for('bank.loan_list'))

    return render_template('loan_apply.html', product=product)


@bank_bp.route('/loans/repay/<loan_id>', methods=['POST'])
@login_required
def loan_repay(loan_id):
    """Repay a loan (atomic: debit + repayment record + status in one commit)"""
    try:
        paid = bank_service.repay_loan(current_user, loan_id, request.form.get('amount'))
        flash(f'Peyman {paid} Gkach reyisi!', 'success')
    except BankError as e:
        flash(str(e), 'error')
    except Exception as e:
        current_app.logger.error('loan_repay failed: %s', e)
        flash('Erè nan peyman. Pa gen lajan ki retire.', 'error')
    return redirect(url_for('bank.dashboard'))


@bank_bp.route('/investments')
@login_required
def investment_products():
    """List investment products"""
    products = InvestmentProduct.query.filter_by(is_active=True).all()
    return render_template('investment_products.html', products=products)


@bank_bp.route('/investments/my')
@login_required
def my_investments():
    """List user's investments"""
    investments = Investment.query.filter_by(user_id=current_user.id).order_by(Investment.started_at.desc()).all()
    return render_template('my_investments.html', investments=investments, now=datetime.utcnow())


@bank_bp.route('/investments/invest/<int:product_id>', methods=['POST'])
@login_required
def invest(product_id):
    """Make an investment (atomic)"""
    product = InvestmentProduct.query.get_or_404(product_id)
    try:
        inv = bank_service.invest(current_user, product, request.form.get('amount'),
                                  auto_renew=request.form.get('auto_renew') == 'on')
        flash(f'Envestisman {inv.amount} Gkach reyisi! Retou atann: {inv.expected_return} Gkach', 'success')
    except BankError as e:
        flash(str(e), 'error')
        return redirect(url_for('bank.investment_products'))
    except Exception as e:
        current_app.logger.error('invest failed: %s', e)
        flash('Erè nan envestisman. Pa gen lajan ki retire.', 'error')
    return redirect(url_for('bank.my_investments'))


@bank_bp.route('/investments/withdraw/<investment_id>', methods=['POST'])
@login_required
def withdraw_investment(investment_id):
    """Withdraw: full payout at maturity, early withdrawal with penalty before (single shot)"""
    try:
        r = bank_service.withdraw_investment(current_user, investment_id)
        if r['kind'] == 'matured':
            flash(f"Envestisman rive nan tèm! Ou resevwa {r['paid']} Gkach (pa gen penalite).", 'success')
        else:
            flash(f"Retrè reyisi! Ou resevwa {r['paid']} Gkach (penalite {r['penalty']} Gkach)", 'success')
    except BankError as e:
        flash(str(e), 'error')
    except Exception as e:
        current_app.logger.error('withdraw_investment failed: %s', e)
        flash('Erè nan retrè. Pa gen lajan ki deplase.', 'error')
    return redirect(url_for('bank.my_investments'))


# ==================== ADMIN ROUTES ====================

@bank_bp.route('/admin')
@login_required
def admin_bank():
    """Admin bank dashboard"""
    if not current_user.is_admin:
        flash('Aksè refize', 'error')
        return redirect(url_for('main.index'))

    pending_loans = Loan.query.filter_by(status='pending').count()
    active_loans = Loan.query.filter_by(status='active').count()
    total_investments = Investment.query.filter_by(status='active').count()
    recent_loans = Loan.query.order_by(Loan.created_at.desc()).limit(10).all()

    return render_template(
        'admin_bank.html',
        pending_loans=pending_loans,
        active_loans=active_loans,
        total_investments=total_investments,
        recent_loans=recent_loans
    )


@bank_bp.route('/admin/loans/approve/<loan_id>', methods=['POST'])
@login_required
def admin_approve_loan(loan_id):
    """Approve a loan: pending -> active + disbursement in ONE transaction (never twice)."""
    if not current_user.is_admin:
        flash('Aksè refize', 'error')
        return redirect(url_for('main.index'))
    try:
        loan = bank_service.approve_loan(loan_id)
        flash(f'Prè {loan.loan_id[:8]} apwouve!', 'success')
    except BankError as e:
        flash(str(e), 'error')
    except Exception as e:
        current_app.logger.error('approve_loan failed: %s', e)
        flash('Erè pandan apwobasyon. Pa gen lajan ki voye.', 'error')
    return redirect(url_for('bank.admin_bank'))


@bank_bp.route('/admin/loans/reject/<loan_id>', methods=['POST'])
@login_required
def admin_reject_loan(loan_id):
    """Reject a pending loan (a disbursed loan can no longer be rejected)."""
    if not current_user.is_admin:
        flash('Aksè refize', 'error')
        return redirect(url_for('main.index'))
    try:
        loan = bank_service.reject_loan(loan_id)
        flash(f'Prè {loan.loan_id[:8]} rejte', 'success')
    except BankError as e:
        flash(str(e), 'error')
    return redirect(url_for('bank.admin_bank'))
