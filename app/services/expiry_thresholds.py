"""Shared rule for expiry reminders (Jere Biznis, WiFi vendors)."""

THRESHOLDS = (7, 3, 1)
EXPIRED_WINDOW_DAYS = 14          # the "just expired" reminder is only sent within this window


def plan_reminder(remaining_days, thresholds=THRESHOLDS, expired_window=EXPIRED_WINDOW_DAYS):
    """Return (target, crossed) or None.

    target  = the single reminder to send now (the tightest threshold crossed; 0 = just expired).
    crossed = every threshold already crossed; ALL are recorded so older ones never fire later
              (a late first run sends one reminder, not three).
    """
    if remaining_days > max(thresholds):
        return None
    if remaining_days > 0:
        crossed = [t for t in thresholds if remaining_days <= t]
    elif -remaining_days <= expired_window:
        crossed = [0]
    else:
        return None
    return min(crossed), crossed
