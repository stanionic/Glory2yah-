"""Read-only anomaly report on batch clicks (never blocks or credits anything)."""
from datetime import datetime, timedelta

from app import db

NEW_ACCOUNT_HOURS = 24
BURST_WINDOW_MIN = 10


def _max_in_window(times, minutes):
    times = sorted(times)
    best, j = 0, 0
    for i, t in enumerate(times):
        while t - times[j] > timedelta(minutes=minutes):
            j += 1
        best = max(best, i - j + 1)
    return best


def suspicious_referrers(days=7, min_clicks=10, limit=50):
    """Referrers whose unique clicks look abnormal. Flags:
    - mostly_new_accounts: >=80% of clickers registered <24h before clicking
    - burst: >=70% of their clicks fall inside one 10-minute window
    """
    from app.models.batch_click import BatchClick
    from app.models.user import User

    since = datetime.utcnow() - timedelta(days=days)
    clicks = (db.session.query(BatchClick)
              .filter(BatchClick.created_at >= since)
              .order_by(BatchClick.created_at.desc()).limit(20000).all())
    users = {u.whatsapp: u for u in User.query.filter(
        User.whatsapp.in_({c.clicker_whatsapp for c in clicks})).all()} if clicks else {}

    groups = {}
    for c in clicks:
        groups.setdefault((c.batch_id, c.referrer_whatsapp), []).append(c)

    out = []
    for (batch_id, ref), cs in groups.items():
        n = len(cs)
        if n < min_clicks:
            continue
        new = sum(1 for c in cs
                  if users.get(c.clicker_whatsapp) and users[c.clicker_whatsapp].created_at
                  and users[c.clicker_whatsapp].created_at >= c.created_at - timedelta(hours=NEW_ACCOUNT_HOURS))
        unverified = sum(1 for c in cs
                         if not (users.get(c.clicker_whatsapp) and users[c.clicker_whatsapp].phone_verified))
        burst = _max_in_window([c.created_at for c in cs], BURST_WINDOW_MIN)
        flags = []
        if new / n >= 0.8:
            flags.append('mostly_new_accounts')
        if burst / n >= 0.7:
            flags.append('burst')
        if flags:
            out.append({
                'batch_id': batch_id, 'referrer': ref, 'clicks': n,
                'new_account_share': round(new / n, 2),
                'unverified_share': round(unverified / n, 2),
                'max_clicks_in_10min': burst,
                'distinct_ips': len({c.clicker_ip for c in cs if c.clicker_ip}),
                'distinct_devices': len({c.clicker_device for c in cs if c.clicker_device}),
                'flags': flags,
            })
    out.sort(key=lambda r: (len(r['flags']), r['clicks']), reverse=True)
    return out[:limit]
