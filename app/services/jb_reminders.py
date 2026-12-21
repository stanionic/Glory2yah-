"""Jere Biznis: expiry reminders (7, 3 and 1 day before the end, once when just expired).

Run from the hourly cron (app.wifi.jobs.run_all). Idempotent: each (user, expiry date,
threshold) is sent at most once; a renewal moves the expiry date and re-arms reminders.
A notification failure never breaks the job and is retried on the next run.
"""
from datetime import datetime, timedelta, timezone

from app import db

from app.services.expiry_thresholds import plan_reminder


def _utc(dt):
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _period_end(sub, now):
    """End of the period the user is currently in (paid or trial), else of the last one."""
    status = sub.compute_status(now)
    if status == sub.STATUS_ACTIVE:
        return _utc(sub.expiration), status
    if status == sub.STATUS_TRIAL:
        return _utc(sub.trial_end), status
    ends = [d for d in (_utc(sub.expiration), _utc(sub.trial_end)) if d]
    return (max(ends) if ends else None), status


def _message(days, end, price, balance, status, enforce, grace):
    d = f"{end:%d/%m/%Y}"
    low = balance is not None and balance < price
    topup = f" Votre solde ({balance} Gkach) est insuffisant : rechargez votre portefeuille." if low else ""
    if days == 0:
        tail = (f" Votre vitrine sera mise hors ligne {grace} jours après cette date si vous ne renouvelez pas."
                if enforce else " Renouvelez pour continuer à bénéficier de Jere Biznis.")
        return ("Votre abonnement Jere Biznis a expiré",
                f"Fin le {d}. Renouvelez ({price} Gkach/mois).{tail}{topup}")
    what = "essai gratuit" if status == "TRIAL" else "abonnement"
    unit = "jour" if days == 1 else "jours"
    return (f"Votre {what} Jere Biznis se termine dans {days} {unit}",
            f"Fin le {d}. Renouvelez pour {price} Gkach/mois et gardez votre vitrine active.{topup}")


def send_expiry_reminders(now=None):
    from flask import current_app
    from app.models.jere_biznis import JereBiznisReminder, JereBiznisSubscription
    from app.services.gkach_service import GkachService
    from app.models.user import User

    now = _utc(now) if now else datetime.now(timezone.utc)
    enforce = bool(int(current_app.config.get("JB_ENFORCE_SUBSCRIPTION", 0) or 0))
    grace = int(current_app.config.get("JB_GRACE_DAYS", 7) or 0)
    sent = 0

    for sub in JereBiznisSubscription.query.all():
        end, status = _period_end(sub, now)
        if end is None:
            continue
        plan = plan_reminder((end - now).total_seconds() / 86400.0)
        if plan is None:
            continue
        target, crossed = plan
        key = end.date().isoformat()
        done = {r.threshold_days for r in JereBiznisReminder.query.filter_by(
            user_id=sub.user_id, expiry_date=key).all()}
        if target in done:
            continue

        user = db.session.get(User, int(sub.user_id)) if str(sub.user_id).isdigit() else None
        if user is None:
            continue
        price = sub.monthly_price_gkach or 500
        try:
            balance = GkachService.get_balance(user.whatsapp) if user.whatsapp else None
        except Exception:
            balance = None
        title, message = _message(target, end, price, balance, status, enforce, grace)
        try:
            from app.services.notification_hub import NotificationHub
            NotificationHub.create(recipient_id=user.id, title=title, message=message,
                                   category="system", entity_type="jere_biznis",
                                   entity_id=sub.id, aggregate=False, force=True)
        except Exception:
            db.session.rollback()
            continue                      # not recorded -> retried at the next run
        # Mark every threshold already crossed so older ones never fire later.
        for t in set(crossed) - done:
            db.session.add(JereBiznisReminder(user_id=sub.user_id, expiry_date=key, threshold_days=t))
        db.session.commit()
        sent += 1
    return sent
