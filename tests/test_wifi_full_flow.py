"""End-to-end: seller console -> router agent -> buyer pays -> portal delivers.

This is the "does a seller actually sell internet access?" test. It uses the REAL
Flask app, the REAL gateway agent and the REAL portal engine, wired together with
the same in-process transport the other Wi-Fi tests use. Nothing is mocked except
the router's access controller and the network itself.
"""
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'uwz-tests-secret')
os.environ.setdefault('WTF_CSRF_ENABLED', 'False')

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p_ in (ROOT, os.path.join(ROOT, 'tests')):
    if p_ not in sys.path:
        sys.path.insert(0, p_)

from app import create_app, db
from app.wifi.models import WifiGateway, WifiPackage, WifiPurchase
from gateway_agent import __main__ as cli
from gateway_agent.agent import GatewayAgent
from gateway_agent.portal import firewall
from test_wifi_gateway import _login
from test_wifi_offline_e2e import IP1, MAC1, World
from test_wifi_portal import call
from test_wifi_purchases import PORTAL, _buyer, bal


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    with a.app_context():
        from app.wifi.policy import set_policy
        set_policy('gkach_sales_enabled', 1)     # legacy Gkach-purchase path is under test here
        db.session.commit()
    yield a
    with a.app_context():
        db.session.remove()
        db.drop_all()


# --------------------------------- CLI wiring -------------------------------
def _args(tmp_path, **over):
    base = dict(command='run', data_dir=str(tmp_path / 'gw'), cloud_url='https://cloud.test',
                insecure_http=True, portal_url=None, portal_host='0.0.0.0', portal_port=8080,
                access='none', interval=30)
    base.update(over)
    return SimpleNamespace(**base)


def test_cli_builds_an_agent_with_the_lan_portal_url(tmp_path):
    agent = cli.build_agent(_args(tmp_path, portal_url='http://192.168.1.1:8080/'))
    assert agent.portal_url == 'http://192.168.1.1:8080'       # trailing slash normalised


def test_cli_derives_the_portal_url_when_it_is_not_given(tmp_path):
    agent = cli.build_agent(_args(tmp_path, portal_host='192.168.1.1', portal_port=9090))
    assert agent.portal_url == 'http://192.168.1.1:9090'
    # 0.0.0.0 means "listen everywhere": the registered URL must be a real LAN address.
    auto = cli.build_agent(_args(tmp_path / 'auto'))
    assert auto.portal_url.startswith('http://') and ':8080' in auto.portal_url
    assert '0.0.0.0' not in auto.portal_url


def test_a_run_registers_the_portal_so_paid_purchases_are_possible(app, tmp_path):
    w = World(app, tmp_path)
    w.agent.portal_url = PORTAL
    assert w.agent.run_once()['authorized']
    with app.app_context():
        assert WifiGateway.query.one().portal_url == PORTAL


# ------------------------------ full happy path -----------------------------
def _vendor_whatsapp(app, vid):
    with app.app_context():
        from app.wifi.models import WifiVendor
        return db.session.get(WifiVendor, vid).user.whatsapp


def test_seller_creates_a_package_a_buyer_pays_and_the_router_delivers(app, tmp_path):
    w = World(app, tmp_path)
    w.agent.portal_url = PORTAL
    assert w.agent.run_once()['authorized']
    seller = _login(app, w.uid)

    # 1. the seller creates an offer in the console (same validation as the JSON API)
    r = seller.post('/wifi/zone/packages', follow_redirects=True, data={
        'name': 'Deux Appareils', 'price_gkach': '75', 'duration_minutes': '30',
        'max_devices': '2', 'data_mb': '', 'down_kbps': '', 'up_kbps': '',
        'voucher_valid_days': '30', 'is_active': 'on'})
    assert r.status_code == 200 and 'Fòfè a kreye' in r.data.decode()
    with app.app_context():
        pkg = WifiPackage.query.filter_by(vendor_id=w.vid, name='Deux Appareils').one()
        pid = pkg.id
        assert (pkg.price_gkach, pkg.max_devices, pkg.duration_minutes) == (75, 2, 30)
    assert 'Deux Appareils' in seller.get('/wifi/zone').data.decode()

    # 2. a buyer buys it with GKach
    bid, bwa = _buyer(app, 500)
    tag = w.agent.engine.tag_for(MAC1)
    r = _login(app, bid).post('/wifi/customer/purchase',
                             json={'gateway_uid': w.agent.store.get('gateway_uid'),
                                   'package_id': pid, 'device_tag': tag},
                             headers={'Idempotency-Key': uuid.uuid4().hex})
    assert r.status_code == 201
    purchase = r.json['purchase']
    ticket = purchase['ticket']
    assert (purchase['status'], purchase['amount_gkach']) == ('HELD', 75)
    assert bal(app, bwa) == 425                                  # money is held, not delivered yet

    # 3. the ticket itself carries the package limits (the router enforces them offline)
    payload = w.agent.engine._verify_ticket(ticket, w.agent.store.get('cloud_public_key'))
    assert payload['pk'] == {'n': 'Deux Appareils', 'dur': 30, 'mb': None,
                             'dn': None, 'up': None, 'md': 2}

    # 4. the buyer's browser hands the ticket to the router, which authorizes the device
    s, _, page = call(w.portal, 'POST', '/ticket', 'ticket=' + ticket, ip=IP1)
    assert s == 200 and 'Ou konekte' in page
    verb, mac, ip, grant = w.access.calls[-1]
    assert (verb, mac, ip) == ('authorize', MAC1, IP1)
    assert (grant['package'], grant['max_devices'], grant['source']) == ('Deux Appareils', 2, 'purchase')
    assert 1790 <= grant['seconds_remaining'] <= 1800

    # 5. the seller is not paid until the router reports the delivery
    vendor_wa = _vendor_whatsapp(app, w.vid)
    assert bal(app, vendor_wa) == 0
    assert w.agent.run_once()['synced'] == 1
    assert bal(app, vendor_wa) == 75
    with app.app_context():
        assert WifiPurchase.query.one().status == 'SETTLED'
    assert '75 Gkach' in seller.get('/wifi/zone').data.decode()

    # 6. when the package time is over the router cuts the device off, and the
    #    cloud learns about it on the next sync.
    w.offset = 30 * 60 + 1
    assert w.agent.maintain(w.access) == [MAC1]
    assert ('deauthorize', MAC1) in w.access.calls
    assert w.agent.run_once()['pending'] == 0


def test_voucher_sale_from_the_console_works_through_the_portal(app, tmp_path):
    """The second money path: buyer pays cash, the seller prints a code."""
    w = World(app, tmp_path)
    w.agent.portal_url = PORTAL
    assert w.agent.run_once()['authorized']
    r = _login(app, w.uid).post('/wifi/zone/vouchers', data={
        'package_id': str(w.pid), 'gateway_id': str(w.gid), 'count': '2'})
    assert r.status_code == 200
    html = r.data.decode()
    import re
    codes = re.findall(r'<code>([A-Z2-9-]{12,14})</code>', html)
    assert len(codes) == 2 and 'Kòd yo pare' in html
    assert w.agent.run_once()['online'] is True                 # pull the new codes/portal policy
    s, _, page = call(w.portal, 'POST', '/redeem', 'code=' + codes[0], ip=IP1)
    assert s == 200 and 'Ou konekte' in page
    assert w.access.calls[-1][0] == 'authorize'


# ------------------------------ firewall bundle -----------------------------
def test_firewall_bundle_pre_authorises_only_the_portal_and_the_cloud():
    files = firewall.render_bundle('http://192.168.1.1:8080', 'https://cloud.test',
                                   cloud_ip='203.0.113.9')
    assert set(files) == {'nodogsplash.conf', 'firewall.user', 'uwz-portal.service', 'INSTALL.md'}
    conf = files['nodogsplash.conf']
    assert 'FasRemoteIP 192.168.1.1' in conf and 'FasPort 8080' in conf
    assert 'GatewayInterface br-lan' in conf
    # the unpaid buyer can only reach DNS, the local portal and the cloud
    assert 'FirewallRule allow tcp port 443 to 203.0.113.9' in conf
    post_auth = conf.split('FirewallRuleSet authenticated-users {')[1].split('}')[0]
    assert 'FirewallRule allow all' in post_auth
    assert 'python3 -m gateway_agent serve' in files['uwz-portal.service']
    assert '--portal-url http://192.168.1.1:8080' in files['uwz-portal.service']
    assert 'enroll' in files['INSTALL.md'] and 'serve' in files['INSTALL.md']


def test_firewall_command_writes_the_bundle(tmp_path):
    out = tmp_path / 'etc'
    rc = cli.main(['firewall', '--cloud-url', 'https://cloud.test',
                   '--portal-url', 'http://192.168.1.1:8080',
                   '--cloud-ip', '203.0.113.9', '--out-dir', str(out)])
    assert rc == 0
    assert sorted(os.listdir(out)) == ['INSTALL.md', 'firewall.user', 'nodogsplash.conf',
                                       'uwz-portal.service']
    assert 'FasRemoteIP 192.168.1.1' in (out / 'nodogsplash.conf').read_text(encoding='utf-8')
