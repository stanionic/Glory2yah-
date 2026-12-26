"""HTML pages of the Wi-Fi zone (the 'Sèvis' menu entry points here).

The zone is the seller's console: status, router enrollment, packages,
vouchers, portal branding, payments and subscription renewal. Every action goes
through the same already-tested services as the JSON API. Nothing sensitive is
rendered: no purchase tickets, voucher hashes or private keys. Voucher codes and
the enrollment token are shown exactly once, on the POST response, with
``Cache-Control: no-store``.
"""
import math
import uuid
from datetime import timedelta

from flask import (Blueprint, current_app, flash, make_response, redirect,
                   render_template, request, url_for)
from flask_login import current_user, login_required

from app import db, limiter
from app.services.gkach_service import GkachService
from app.wifi import gateway_service as gs
from app.wifi import subscription_service as ss
from app.wifi import vendor_service as vs
from app.wifi import voucher_service as vsv
from app.wifi.models import (GATEWAY_ENROLLED, GATEWAY_REVOKED, WifiGateway, WifiPackage,
                             WifiPortalConfig, WifiPurchase, WifiVendor, WifiVoucher)
from app.wifi.policy import get_policy
from app.wifi.tenancy import get_owned

wifi_ui_bp = Blueprint('wifi_ui', __name__, url_prefix='/wifi')

ONLINE_WINDOW = timedelta(minutes=5)       # ~10 missed 30-second heartbeats
_STATE_LABEL = {'TRIAL': 'ESSAI', 'SUBSCRIBED': 'ABONNÉ', 'GRACE': 'GRÂCE', 'EXPIRED': 'EXPIRÉ',
                'NO_PLAN': 'SANS PLAN', 'SUSPENDED': 'SUSPENDU', 'PENDING': 'ANN ANTANT'}


def ago(dt, now=None):
    """Short Kreyòl 'time since' text; None -> 'jamè'."""
    if dt is None:
        return 'jamè'
    secs = max(0, int(((now or vs.utcnow()) - dt).total_seconds()))
    if secs < 60:
        return 'kounye a'
    if secs < 3600:
        return f'{secs // 60} minit'
    if secs < 86400:
        return f'{secs // 3600} èdtan'
    return f'{secs // 86400} jou'


def gateway_status(gw, now=None):
    if gw.status != GATEWAY_ENROLLED:
        return gw.status                                   # SUSPENDED / REVOKED
    seen = gw.last_seen_at
    return 'ONLINE' if seen and ((now or vs.utcnow()) - seen) <= ONLINE_WINDOW else 'OFFLINE'


def _portal_view(vendor):
    cfg = WifiPortalConfig.query.filter_by(vendor_id=vendor.id).first()
    if cfg is not None:
        return vsv.portal_dict(cfg)
    return {'brand_name': vendor.business_name[:60], 'brand_color': '#0b6b3a',
            'welcome_text': '', 'voucher_enabled': True, 'free_access_enabled': False,
            'free_package_id': None, 'free_cooldown_hours': 24}


def _vendor_context(user, vendor):
    now = vs.utcnow()
    access = ss.access_state(vendor)
    until = ss.effective_until(vendor)
    days_left = None if until is None else max(0, math.ceil((until - now).total_seconds() / 86400))
    gateways = WifiGateway.query.filter_by(vendor_id=vendor.id).order_by(WifiGateway.id).all()
    counts = {st: n for st, n in db.session.query(WifiVoucher.status, db.func.count()).filter_by(
        vendor_id=vendor.id).group_by(WifiVoucher.status)}
    totals = {k: 0 for k in ('HELD', 'SETTLED', 'REFUNDED', 'CONFLICT')}
    for st, amt in db.session.query(WifiPurchase.status, db.func.coalesce(
            db.func.sum(WifiPurchase.amount_gkach), 0)).filter_by(vendor_id=vendor.id).group_by(
            WifiPurchase.status):
        totals[st] = int(amt)
    packages = WifiPackage.query.filter_by(vendor_id=vendor.id).order_by(WifiPackage.id).all()
    return {
        'vendor': vendor, 'state': access['state'], 'state_label': _STATE_LABEL.get(access['state'], access['state']),
        'can_sell': access['can_sell'], 'days_left': days_left,
        'next_billing': until, 'trial': vs.trial_status(vendor),
        'balance': GkachService.get_balance(user.whatsapp),
        'price': get_policy('subscription_price_gkach'),
        'period_days': get_policy('subscription_period_days'),
        'renewal_window_days': get_policy('renewal_window_days'),
        'gateways': [{'id': g.id, 'name': g.name, 'uid': g.gateway_uid,
                      'status': gateway_status(g, now), 'seen': ago(g.last_seen_at, now)}
                     for g in gateways],
        'routers': gs.router_summary(vendor.id),
        'packages': packages, 'free_packages': [p for p in packages if p.is_active and p.price_gkach == 0],
        'portal': _portal_view(vendor),
        'voucher_counts': {k: counts.get(k, 0) for k in ('UNUSED', 'REDEEMED', 'REVOKED')},
        'payments': WifiPurchase.query.filter_by(vendor_id=vendor.id).order_by(
            WifiPurchase.id.desc()).limit(10).all(),
        'payment_totals': totals, 'renew_key': uuid.uuid4().hex,
    }


def _admin_context():
    now = vs.utcnow()
    by_status = {st: n for st, n in db.session.query(WifiVendor.status, db.func.count()).group_by(
        WifiVendor.status)}
    gws = WifiGateway.query.all()
    return {'vendors_total': sum(by_status.values()), 'vendors_active': by_status.get('ACTIVE', 0),
            'vendors_suspended': by_status.get('SUSPENDED', 0), 'gateways_total': len(gws),
            'gateways_online': sum(gateway_status(g, now) == 'ONLINE' for g in gws)}


def build_zone_context(user):
    ctx = {'authenticated': bool(user), 'vendor': None, 'purchases': [], 'admin': None,
           'trial_days': get_policy('trial_days'), 'price': get_policy('subscription_price_gkach'),
           'period_days': get_policy('subscription_period_days'),
           'renewal_window_days': get_policy('renewal_window_days')}
    if not user:
        return ctx
    vendor = WifiVendor.query.filter_by(user_id=user.id).first()
    if vendor is not None:
        ctx.update(_vendor_context(user, vendor))
    ctx['purchases'] = WifiPurchase.query.filter_by(buyer_user_id=user.id).order_by(
        WifiPurchase.id.desc()).limit(10).all()
    if getattr(user, 'is_admin', False):
        ctx['admin'] = _admin_context()
    return ctx


def _zone_response(**extra):
    """Render the zone with no-store headers (it shows balances and may show a
    freshly issued, one-time enrollment token or voucher batch)."""
    user = current_user if current_user.is_authenticated else None
    ctx = build_zone_context(user)
    ctx.update(extra)
    resp = make_response(render_template('wifi/zone.html', **ctx))
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    return resp


def _redirect_zone():
    return redirect(url_for('wifi_ui.zone'))


def _current_vendor():
    vendor = WifiVendor.query.filter_by(user_id=current_user.id).first()
    if vendor is None:
        flash('Ou poko vandè Wi-Fi.', 'error')
    return vendor


def _int(name, lo, hi, required=True):
    raw = (request.form.get(name) or '').strip()
    if not raw:
        if required:
            raise ValueError(f'{name} obligatwa')
        return None
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f'{name} dwe yon nonm antye')
    if not (lo <= value <= hi):
        raise ValueError(f'{name} dwe ant {lo} ak {hi}')
    return value


def _package_form():
    return {
        'name': (request.form.get('name') or '').strip(),
        'price_gkach': _int('price_gkach', 0, 1_000_000),
        'duration_minutes': _int('duration_minutes', 1, 525_600),
        'data_mb': _int('data_mb', 1, 10_000_000, required=False),
        'down_kbps': _int('down_kbps', 64, 1_000_000, required=False),
        'up_kbps': _int('up_kbps', 64, 1_000_000, required=False),
        'max_devices': _int('max_devices', 1, 10),
        'voucher_valid_days': _int('voucher_valid_days', 1, 365),
        'is_active': request.form.get('is_active') == 'on',
    }


@wifi_ui_bp.get('/zone')
def zone():
    return _zone_response()


@wifi_ui_bp.post('/zone/gateway-token')
@login_required
@limiter.limit('10 per hour', methods=['POST'])
def zone_gateway_token():
    """Let a signed-in seller add a router by issuing a one-time enrollment token.

    This is the only way to 'enter a router' in the system: the router runs the
    gateway agent, enrolls itself with this token, and from then on the cloud
    only manages the seller (status, packages, vouchers, payments). Customer
    traffic never passes through Glory2YahPub.
    """
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    try:
        token, expires = gs.create_enrollment_token(
            vendor, request.form.get('name'), actor_user_id=current_user.id,
            ip=request.remote_addr)
    except gs.GatewayError as e:
        db.session.rollback()
        flash(str(e), 'error')
        return _redirect_zone()
    cloud_url = (current_app.config.get('SITE_URL') or request.url_root).rstrip('/')
    return _zone_response(new_token=token, token_expires=expires, cloud_url=cloud_url)


@wifi_ui_bp.post('/zone/register')
@login_required
def zone_register():
    try:
        v = vs.register_vendor(current_user, request.form.get('business_name'), ip=request.remote_addr)
        trial = vs.trial_status(v)
        flash('Byenveni! Kont vandè ou kreye.' + (
            f" Ou gen {get_policy('trial_days')} jou gratis." if trial['state'] == 'ACTIVE' else ''),
            'success')
    except vs.VendorError as e:
        db.session.rollback()
        flash(str(e), 'error')
    return _redirect_zone()


@wifi_ui_bp.post('/zone/renew')
@login_required
def zone_renew():
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    try:
        out = ss.renew_subscription(vendor, request.form.get('key'), ip=request.remote_addr,
                                    actor_user_id=current_user.id)
        flash(f"Abònman renouvle: {out['amount_gkach']} GKach. Aktif jiska {out['period_end'][:10]}.",
              'success')
    except ss.InsufficientFunds:
        flash('Balans GKach ou pa sifi pou renouvle abònman an.', 'error')
    except ss.SubscriptionError as e:
        flash(str(e), 'error')
    return _redirect_zone()


# ------------------------------- packages -----------------------------------
@wifi_ui_bp.post('/zone/packages')
@login_required
def zone_package_create():
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    try:
        vsv.create_package(vendor, _package_form(), current_user.id)
        flash('Fòfè a kreye.', 'success')
    except (ValueError, vsv.VoucherError) as e:
        db.session.rollback()
        flash(str(e), 'error')
    return _redirect_zone()


@wifi_ui_bp.post('/zone/packages/<int:package_id>/update')
@login_required
def zone_package_update(package_id):
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    pkg = get_owned(WifiPackage, package_id, vendor.id)
    try:
        vsv.update_package(pkg, _package_form(), current_user.id)
        flash('Fòfè a mete ajou.', 'success')
    except (ValueError, vsv.VoucherError) as e:
        db.session.rollback()
        flash(str(e), 'error')
    return _redirect_zone()


@wifi_ui_bp.post('/zone/packages/<int:package_id>/toggle')
@login_required
def zone_package_toggle(package_id):
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    pkg = get_owned(WifiPackage, package_id, vendor.id)
    try:
        vsv.update_package(pkg, {'is_active': not pkg.is_active}, current_user.id)
        flash('Fòfè a aktive.' if pkg.is_active else 'Fòfè a dezaktive.', 'success')
    except vsv.VoucherError as e:
        db.session.rollback()
        flash(str(e), 'error')
    return _redirect_zone()


# ------------------------------- portal -------------------------------------
@wifi_ui_bp.post('/zone/portal')
@login_required
def zone_portal_update():
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    data = {
        'brand_name': request.form.get('brand_name'),
        'brand_color': request.form.get('brand_color'),
        'welcome_text': request.form.get('welcome_text'),
        'voucher_enabled': request.form.get('voucher_enabled') == 'on',
        'free_access_enabled': request.form.get('free_access_enabled') == 'on',
        'free_package_id': _int('free_package_id', 1, 10 ** 9, required=False),
        'free_cooldown_hours': _int('free_cooldown_hours', 1, 720, required=False),
    }
    data['free_cooldown_hours'] = data['free_cooldown_hours'] or 24
    try:
        vsv.update_portal(vendor, data, current_user.id)
        flash('Pòtay la mete ajou.', 'success')
    except (ValueError, vsv.VoucherError) as e:
        db.session.rollback()
        flash(str(e), 'error')
    return _redirect_zone()


# ------------------------------- vouchers -----------------------------------
@wifi_ui_bp.post('/zone/vouchers')
@login_required
@limiter.limit('60 per hour', methods=['POST'])
def zone_voucher_generate():
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    try:
        pid = _int('package_id', 1, 10 ** 9)
        gid = _int('gateway_id', 1, 10 ** 9)
        count = _int('count', 1, 500)
        days = _int('expires_in_days', 1, 365, required=False)
        pkg = get_owned(WifiPackage, pid, vendor.id)
        gw = get_owned(WifiGateway, gid, vendor.id)
        batch, codes, expires = vsv.generate_vouchers(
            vendor, pkg, gw, count, days, request.form.get('label'), current_user.id,
            request.remote_addr)
    except (ValueError, vsv.VoucherError) as e:
        db.session.rollback()
        flash(str(e), 'error')
        return _redirect_zone()
    return _zone_response(new_codes=codes, voucher_batch=batch, voucher_expires=expires)


@wifi_ui_bp.post('/zone/gateway/<int:gateway_id>/revoke')
@login_required
def zone_gateway_revoke(gateway_id):
    vendor = _current_vendor()
    if vendor is None:
        return _redirect_zone()
    gw = get_owned(WifiGateway, gateway_id, vendor.id)
    gw.status = GATEWAY_REVOKED
    vs.audit('gateway.revoked', gw.vendor_id, current_user.id, gw.gateway_uid,
             request.remote_addr)
    db.session.commit()
    flash('Pòtay la revoke.', 'success')
    return _redirect_zone()
