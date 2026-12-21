"""Konferans: expiry reminders for the monthly plan (7, 3, 1 days before + once when expired).

Run from the hourly cron (app.wifi.jobs.run_all). Idempotent per (user, end date, threshold);
a failed notification is retried at the next run.
"""
from datetime import datetime

from app import db
from app.services.expiry_thresholds import plan_reminder


def _period_end(sub, now):
    status = sub.compute_status(now)
    if status == sub.STATUS_ACTIVE:
        return sub.expiration, status
    if status == sub.STATUS_TRIAL:
        return sub.trial_end, status
    ends = [d for d in (sub.expiration, sub.trial_end) if d]
    return (max(ends) if ends else None), status


def _message(days, end, price, balance, status):
    d = f"{end:%d/%m/%Y}"
    low = balance is not None and balance < price
    topup = f" Votre solde ({balance} Gkach) est insuffisant : rechargez votre portefeuille." if low else ""
    if days == 0:
        return ("Votre abonnement KONFERANS a expiré",
                f"Fin le {d}. Vos salles restent gratuites 45 minutes ; au-delà, elles sont verrouillées. "
                f"Renouvelez pour {price} Gkach/mois.{topup}")
    what = "essai gratuit" if status == "TRIAL" else "abonnement"
    unit = "jour" if days == 1 else "jours"
    return (f"Votre {what} KONFERANS se termine dans {days} {unit}",
            f"Fin le {d}. Renouvelez pour {price} Gkach/mois et gardez vos conférences sans limite de durée.{topup}")


def send_expiry_reminders(now=None):
    from app.models.konferans import KonferansReminder, KonferansSubscription
    from app.models.user import User
    from app.services.gkach_service import GkachService

    now = now or datetime.utcnow()
    sent = 0
    for sub in KonferansSubscription.query.all():
        end, status = _period_end(sub, now)
        if end is None:
            continue
        plan = plan_reminder((end - now).total_seconds() / 86400.0)
        if plan is None:
            continue
        target, crossed = plan
        key = end.date().isoformat()
        done = {r.threshold_days for r in KonferansReminder.query.filter_by(
            user_id=sub.user_id, expiry_date=key).all()}
        if target in done:
            continue
        user = db.session.get(User, sub.user_id)
        if user is None:
            continue
        price = sub.monthly_price_gkach or 500
        try:
            balance = GkachService.get_balance(user.whatsapp) if user.whatsapp else None
        except Exception:
            balance = None
        title, message = _message(target, end, price, balance, status)
        try:
            from app.services.notification_hub import NotificationHub
            NotificationHub.create(recipient_id=user.id, title=title, message=message,
                                   category="system", entity_type="konferans_subscription",
                                   entity_id=sub.id, aggregate=False, force=True)
        except Exception:
            db.session.rollback()
            continue
        for t in set(crossed) - done:
            db.session.add(KonferansReminder(user_id=sub.user_id, expiry_date=key, threshold_days=t))
        db.session.commit()
        sent += 1
    return sent
