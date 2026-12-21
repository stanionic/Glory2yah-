"""Global policy: defaults in code, overridable by Super Admin in wifi_settings."""
from app import db
from app.wifi.models import WifiSetting

DEFAULTS = {
    'trial_days': 3,
    'subscription_price_gkach': 1000,
    'subscription_period_days': 30,
    'offline_grace_days': 3,
    'vendor_approval_required': 0,
    'renewal_window_days': 7,     # renewal allowed when <= N days remain
    'trial_warning_hours': 24,    # warn the vendor this long before trial ends
    'max_gateways_per_vendor': 3,
    'enrollment_token_minutes': 15,
    'ticket_valid_minutes': 30,          # a paid ticket must be redeemed within this
    'purchase_refund_grace_hours': 72,   # unredeemed purchases are refunded after expiry + grace
    # 0 (default): customers pay the VENDOR DIRECTLY (cash/MonCash...) and redeem a voucher
    # code; the platform never pays a vendor in Gkach. 1: legacy Gkach purchase + vendor settlement.
    'gkach_sales_enabled': 0,
}

# (min, max) per policy key. An admin typo must not be able to disable selling
# (0-minute tickets, 0 gateways) or grant a 10-year trial.
BOUNDS = {
    'trial_days': (0, 365),
    'subscription_price_gkach': (0, 1_000_000),
    'subscription_period_days': (1, 365),
    'offline_grace_days': (0, 30),      # the router license refuses more than 30
    'vendor_approval_required': (0, 1),
    'renewal_window_days': (0, 90),
    'trial_warning_hours': (0, 720),
    'max_gateways_per_vendor': (1, 50),
    'enrollment_token_minutes': (1, 1440),
    'ticket_valid_minutes': (1, 1440),
    'purchase_refund_grace_hours': (0, 720),
    'gkach_sales_enabled': (0, 1),
}


def get_policy(key):
    default = DEFAULTS[key]
    row = WifiSetting.query.filter_by(key=key).first()
    if row is None:
        return default
    try:
        return int(row.value)
    except (TypeError, ValueError):
        return default


def set_policy(key, value):
    if key not in DEFAULTS:
        raise KeyError(key)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise ValueError(f'{key} must be an integer')
    lo, hi = BOUNDS[key]
    if not (lo <= value <= hi):
        raise ValueError(f'{key} must be between {lo} and {hi}')
    row = WifiSetting.query.filter_by(key=key).first()
    if row is None:
        row = WifiSetting(key=key, value=str(value))
        db.session.add(row)
    else:
        row.value = str(value)
    return value
