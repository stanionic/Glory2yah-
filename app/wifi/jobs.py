"""Scheduled maintenance for the Wi-Fi Zone (UWZ) module.

Run from a Render cron job (or by hand):

    python -m app.wifi.jobs

Every job is idempotent and safe to run repeatedly. Nothing here deletes
money records (purchases, vouchers, redemptions, ledger rows); only
bookkeeping with a bounded lifetime is pruned:

========================================  =========  ==========================
table                                     kept       why
========================================  =========  ==========================
wifi_gateway_nonces                       N days     replay window only
wifi_offline_events (processed)           N days     support / audit history
wifi_sync_logs                            N days     sync health history
wifi_gateway_enrollments (unused/expired) N days     one-time tokens
wifi_usage_records                        N days     usage statistics
========================================  =========  ==========================

Retention windows are env-overridable (``UWZ_RETENTION_<TABLE>_DAYS``) so an
operator can keep history longer without a code change.
"""
import os
from datetime import timedelta

from app import create_app, db
from app.wifi.models import (WifiGatewayEnrollment, WifiGatewayNonce,
                             WifiOfflineEvent, WifiSyncLog, WifiUsageRecord)
from app.wifi import purchase_service as psv
from app.wifi import subscription_service as ss

# (env suffix, default days)
RETENTION = {
    'NONCES': ('gateway_nonces_days', 30),
    'OFFLINE_EVENTS': ('offline_events_days', 180),
    'SYNC_LOGS': ('sync_logs_days', 90),
    'ENROLLMENTS': ('enrollment_tokens_days', 30),
    'USAGE': ('usage_records_days', 365),
}


def _days(key):
    suffix, default = RETENTION[key]
    try:
        value = int(os.environ.get(f'UWZ_RETENTION_{suffix.upper()}', default))
    except (TypeError, ValueError):
        return default
    return max(1, value)


def _cutoff(now, days):
    return now - timedelta(days=days)


def purge_nonces(now):
    cutoff = _cutoff(now, _days('NONCES'))
    n = WifiGatewayNonce.query.filter(WifiGatewayNonce.created_at < cutoff).delete(
        synchronize_session=False)
    db.session.commit()
    return n


def purge_offline_events(now):
    """Prune old *processed* events only: an unprocessed event may still need
    its business effect and must survive until a retry succeeds."""
    cutoff = _cutoff(now, _days('OFFLINE_EVENTS'))
    n = WifiOfflineEvent.query.filter(
        WifiOfflineEvent.created_at < cutoff,
        WifiOfflineEvent.processed_at.isnot(None)).delete(synchronize_session=False)
    db.session.commit()
    return n


def purge_sync_logs(now):
    cutoff = _cutoff(now, _days('SYNC_LOGS'))
    n = WifiSyncLog.query.filter(WifiSyncLog.created_at < cutoff).delete(
        synchronize_session=False)
    db.session.commit()
    return n


def purge_enrollments(now):
    """One-time tokens have no value after they expire or are used."""
    cutoff = _cutoff(now, _days('ENROLLMENTS'))
    n = WifiGatewayEnrollment.query.filter(
        WifiGatewayEnrollment.created_at < cutoff,
        db.or_(WifiGatewayEnrollment.used_at.isnot(None),
               WifiGatewayEnrollment.expires_at < now)).delete(synchronize_session=False)
    db.session.commit()
    return n


def purge_usage(now):
    cutoff = _cutoff(now, _days('USAGE'))
    n = WifiUsageRecord.query.filter(WifiUsageRecord.created_at < cutoff).delete(
        synchronize_session=False)
    db.session.commit()
    return n


def run_all(now=None):
    """Run every job; returns a report dict (printed by the cron entrypoint)."""
    from app.wifi.vendor_service import utcnow
    now = now or utcnow()
    report = {}
    # Money first: a failure here must not stop the lossless refunds below.
    try:
        report['refunded_purchases'] = psv.refund_expired_purchases(now)
    except Exception as exc:                      # pragma: no cover - defensive
        db.session.rollback()
        report['refunded_purchases_error'] = f'{type(exc).__name__}: {exc}'
    try:
        report['trial_warnings'] = ss.send_trial_warnings(now)
    except Exception as exc:                      # pragma: no cover - defensive
        db.session.rollback()
        report['trial_warnings_error'] = f'{type(exc).__name__}: {exc}'
    try:
        report['renewal_reminders'] = ss.send_renewal_reminders(now)
    except Exception as exc:                      # pragma: no cover - defensive
        db.session.rollback()
        report['renewal_reminders_error'] = f'{type(exc).__name__}: {exc}'
    try:
        from app.services.bank_service import settle_matured_investments
        report['bank_settled'] = settle_matured_investments(now)
    except Exception as exc:                      # pragma: no cover - defensive
        db.session.rollback()
        report['bank_settled_error'] = f'{type(exc).__name__}: {exc}'
    try:
        from konferans.reminders import send_expiry_reminders as _konf_reminders
        report['konferans_expiry_reminders'] = _konf_reminders(now)
    except Exception as exc:                      # pragma: no cover - defensive
        db.session.rollback()
        report['konferans_expiry_reminders_error'] = f'{type(exc).__name__}: {exc}'
    try:
        from app.services.jb_reminders import send_expiry_reminders
        report['jb_expiry_reminders'] = send_expiry_reminders(now)
    except Exception as exc:                      # pragma: no cover - defensive
        db.session.rollback()
        report['jb_expiry_reminders_error'] = f'{type(exc).__name__}: {exc}'
    for name, fn in (('purged_nonces', purge_nonces),
                     ('purged_offline_events', purge_offline_events),
                     ('purged_sync_logs', purge_sync_logs),
                     ('purged_enrollments', purge_enrollments),
                     ('purged_usage', purge_usage)):
        try:
            report[name] = fn(now)
        except Exception as exc:                  # pragma: no cover - defensive
            db.session.rollback()
            report[name + '_error'] = f'{type(exc).__name__}: {exc}'
    return report


def main():
    app = create_app(os.environ.get('FLASK_ENV', 'production'))
    with app.app_context():
        report = run_all()
        print('uwz jobs:', report, flush=True)


if __name__ == '__main__':
    main()
