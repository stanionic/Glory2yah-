"""Read-only financial summary for the admin.

Keeps three things strictly apart (they are NOT the same money):

1. REVENUE  - ad publication fees whose payment proof an admin VERIFIED
              (real HTG received through MonCash/Netcash).
2. GKACH    - internal balances held by users. These are a LIABILITY
              (claims on the platform), not revenue.
3. CASH OUT - withdrawals actually paid ('completed'). Pending ones are
              reported separately and are not yet cash out.

Key health ratio: reward_cost_ratio = Gkach rewards minted (valued in HTG)
divided by verified revenue. Above 1.0 the reward engine costs more than the
ad fees pay for.
"""
from sqlalchemy import func

from app import db


# Gkach-denominated subscriptions paid to the platform (one ledger type per product).
SUBSCRIPTION_LEDGER_TYPES = ('jere_biznis_subscription', 'wifi_subscription', 'konferans_subscription')


def _rate():
    from flask import current_app
    return float(current_app.config.get('GKACH_TO_HTG_RATE', 1.2) or 1.2)


def _sum(query):
    return int(query.scalar() or 0)


def finance_summary():
    from app.models.ad import Ad
    from app.models.gkach_transaction import GkachTransaction as T
    from app.models.user_gkach import UserGkach

    rate = _rate()

    verified_fee = _sum(db.session.query(func.coalesce(func.sum(Ad.publish_fee_gkach), 0))
                        .filter(Ad.payment_status == 'verified'))
    pending_fee = _sum(db.session.query(func.coalesce(func.sum(Ad.publish_fee_gkach), 0))
                       .filter(Ad.payment_status == 'pending'))
    verified_ads = db.session.query(Ad).filter(Ad.payment_status == 'verified').count()

    circulation = _sum(db.session.query(func.coalesce(func.sum(UserGkach.gkach_balance), 0)))

    def tx_sum(tx_type, status):
        return _sum(db.session.query(func.coalesce(func.sum(T.amount), 0))
                    .filter(T.transaction_type == tx_type, T.status == status))

    rewards = tx_sum('reward', 'completed')
    withdrawn = tx_sum('withdrawal', 'completed')
    withdraw_pending = tx_sum('withdrawal', 'pending')

    sub_gkach = _sum(db.session.query(func.coalesce(func.sum(T.amount), 0)).filter(
        T.transaction_type.in_(SUBSCRIPTION_LEDGER_TYPES),
        T.status == 'completed'))
    revenue_htg = round(verified_fee * rate, 2)
    rewards_htg = round(rewards * rate, 2)
    cash_out_htg = round(withdrawn * rate, 2)

    from app.models.bank import Investment, Loan, LoanRepayment
    active_loans = Loan.query.filter(Loan.status.in_(['active', 'defaulted'])).all()
    repaid_by_loan = dict(db.session.query(LoanRepayment.loan_id, func.coalesce(func.sum(LoanRepayment.amount), 0))
                          .group_by(LoanRepayment.loan_id).all())
    loans_outstanding = sum(max(0, l.total_due - int(repaid_by_loan.get(l.loan_id, 0))) for l in active_loans)
    loans_disbursed = _sum(db.session.query(func.coalesce(func.sum(Loan.amount), 0))
                           .filter(Loan.status.in_(['active', 'defaulted', 'completed'])))
    invest_liability = _sum(db.session.query(func.coalesce(func.sum(Investment.amount + Investment.expected_return), 0))
                            .filter(Investment.status == 'active'))

    return {
        'bank': {
            'loans_disbursed_gkach': loans_disbursed,
            'loans_outstanding_gkach': loans_outstanding,
            'investment_liability_gkach': invest_liability,
            'note': 'Loans are receivables (Gkach to be burned on repayment); investments are Gkach owed to members at maturity. Neither is revenue.',
        },
        'rate_htg_per_gkach': rate,
        'revenue': {
            'verified_ads': verified_ads,
            'verified_htg': revenue_htg,
            'pending_verification_htg': round(pending_fee * rate, 2),
        },
        'gkach_liability': {
            'in_circulation_gkach': circulation,
            'upper_bound_htg_if_all_redeemed': round(circulation * rate, 2),
        },
        'subscriptions_in_gkach': {
            'gkach': sub_gkach,
            'htg_value': round(sub_gkach * rate, 2),
            'note': 'Platform income denominated in Gkach (Jere Biznis + WiFi vendors + Konferans). Not cash.',
        },
        'rewards': {
            'minted_gkach': rewards,
            'minted_htg': rewards_htg,
        },
        'cash_out': {
            'paid_htg': cash_out_htg,
            'pending_requests_htg': round(withdraw_pending * rate, 2),
        },
        'kpi': {
            'net_cash_before_opex_htg': round(revenue_htg - cash_out_htg, 2),
            'reward_cost_ratio': round(rewards_htg / revenue_htg, 4) if revenue_htg else None,
        },
    }


def daily_series(days=30):
    """Per-day series for the admin charts (UTC dates, oldest first).

    NOTE revenue_htg is dated by the ad's last update (`updated_at`) because the
    schema has no payment-verification timestamp: it is a proxy, not an accounting date.
    """
    from datetime import datetime, timedelta
    from app.models.ad import Ad
    from app.models.batch_click import BatchClick
    from app.models.gkach_transaction import GkachTransaction as T
    from app.models.user import User

    days = max(1, min(int(days), 365))
    today = datetime.utcnow().date()
    start = today - timedelta(days=days - 1)
    since = datetime.combine(start, datetime.min.time())
    labels = [(start + timedelta(days=i)).isoformat() for i in range(days)]
    rate = _rate()

    def grouped(col, value, *filters):
        d = func.date(col)
        q = db.session.query(d, value).filter(col >= since, *filters).group_by(d)
        return {str(k)[:10]: float(v or 0) for k, v in q.all()}

    rev = grouped(Ad.updated_at, func.coalesce(func.sum(Ad.publish_fee_gkach), 0), Ad.payment_status == 'verified')
    rew = grouped(T.created_at, func.coalesce(func.sum(T.amount), 0),
                  T.transaction_type == 'reward', T.status == 'completed')
    wd = grouped(T.created_at, func.coalesce(func.sum(T.amount), 0),
                 T.transaction_type == 'withdrawal', T.status == 'completed')
    usr = grouped(User.created_at, func.count(User.id))
    clk = grouped(BatchClick.created_at, func.count(BatchClick.id))

    def series(m, mult=1.0):
        return [round(m.get(d, 0.0) * mult, 2) for d in labels]

    return {
        'labels': labels,
        'revenue_htg': series(rev, rate),
        'rewards_htg': series(rew, rate),
        'withdrawals_htg': series(wd, rate),
        'new_users': series(usr),
        'unique_clicks': series(clk),
    }
