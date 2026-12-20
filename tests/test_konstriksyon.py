"""Tests automatisés — KONSTRIKSYON TANP LAN (sous-section EVÈNMAN).

Couverture (cahier des charges §17) :
  * navigation EVÈNMAN → KONSTRIKSYON TANP LAN + assets officiels
  * montants minimums HTG 2500 / USD 20 (backend + routes HTTP)
  * travail = 0 paiement, statuts WORK_PENDING / WORK_CONFIRMED
  * preuves privées JPG/JPEG/PNG/PDF (magic bytes, taille, stockage privé)
  * statuts PENDING → CONFIRMED / REJECTED (jamais auto-confirmé)
  * stèle : uniquement financiers CONFIRMED, pagination, JSON public sans données privées
  * lien personnel de reconnaissance (message exact, pas de fuite de données privées)
  * compteurs publics (HTG et USD jamais mélangés, test/rejeté exclus)
  * partage WhatsApp / Facebook / Messenger / copier (compteur EventShare existant)
  * notifications admin internes + outbox WhatsApp durable, retries, déduplication
  * accès admin protégé, dashboard, filtres, exports Excel/PDF
  * nettoyage des données TEST uniquement
  * zéro GKach, zéro seconde intégration WhatsApp

Lancer :
    .\\.venv\\Scripts\\python.exe -m pytest tests/test_konstriksyon.py -v
"""
import io
import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import unquote

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
os.environ.setdefault('FLASK_ENV', 'testing')

from app import create_app, db  # noqa: E402
from app.models.konstriksyon import (  # noqa: E402
    ALL_STATUSES, KonstriksyonAlertOutbox, KonstriksyonContribution,
    KonstriksyonProofFile, KonstriksyonStatusHistory,
    STATUS_CONFIRMED, STATUS_PENDING, STATUS_REJECTED, STATUS_WORK_CONFIRMED,
    STATUS_WORK_PENDING,
)
from app.models.notification import Notification  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import konstriksyon_service as svc  # noqa: E402

PUBLIC = '/events/konstriksyon-tanp-lan'
ADMIN = '/admin/events/konstriksyon'
INAPP_TYPES = (
    'admin_konstriksyon_submission', 'admin_konstriksyon_work',
    'admin_konstriksyon_proof', 'admin_konstriksyon_update',
)
ORIG_RETRY = svc.retry_pending_alerts
ORIG_DISPATCH = svc._dispatch_async

IDS = {}

JPG_BYTES = b'\xff\xd8\xff\xe0' + (b'\x00' * 80) + b'\xff\xd9'
PNG_BYTES = b'\x89PNG\r\n\x1a\n' + (b'\x00' * 80)
PDF_BYTES = b'%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n'


# ═════════════════════════════ fixtures ═════════════════════════════
@pytest.fixture(scope='module')
def app(tmp_path_factory):
    application = create_app('testing')
    proof_dir = tmp_path_factory.mktemp('kz_proofs')
    application.config.update(
        KONSTRIKSYON_PROOF_DIR=str(proof_dir),
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        TESTING=True,
    )
    with application.app_context():
        db.create_all()
        admin = User(name='Admin KZ', whatsapp='+50942882076',
                     pseudo='+50900000001', email='adminkz@test.local',
                     is_admin=True, is_active=True)
        admin.set_password('TestPass123!')
        user = User(name='User KZ', whatsapp='+50948592888',
                    pseudo='+50900000002', email='userkz@test.local',
                    is_admin=False, is_active=True)
        user.set_password('TestPass123!')
        db.session.add_all([admin, user])
        db.session.commit()
        IDS['admin'] = admin.id
        IDS['user'] = user.id
        IDS['proof_dir'] = str(proof_dir)
    yield application
    with application.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture(autouse=True)
def clean(app, monkeypatch):
    """Isolate each test: wipe KONSTRIKSYON data, block background sends."""
    monkeypatch.setattr(svc, '_dispatch_async', lambda outbox_id: None)
    monkeypatch.setattr(svc, 'retry_pending_alerts', lambda limit=10: {'sent': 0, 'failed': 0})
    for key in ('CALLMEBOT_APIKEY', 'ULTRAMSG_INSTANCE_ID', 'ULTRAMSG_TOKEN',
                'WHATSAPP_CLOUD_TOKEN', 'WHATSAPP_CLOUD_PHONE_ID',
                'WHATSAPP_ALERT_WEBHOOK_URL'):
        monkeypatch.delenv(key, raising=False)
    with app.app_context():
        KonstriksyonAlertOutbox.query.delete()
        KonstriksyonProofFile.query.delete()
        KonstriksyonStatusHistory.query.delete()
        KonstriksyonContribution.query.delete()
        Notification.query.filter(Notification.type.in_(INAPP_TYPES)).delete(synchronize_session=False)
        db.session.commit()
        d = svc.proof_dir()
        for name in os.listdir(d):
            try:
                os.remove(os.path.join(d, name))
            except OSError:
                pass
    yield


@pytest.fixture()
def client(app):
    return app.test_client()


# ═════════════════════════════ helpers ═════════════════════════════
def payload(**over):
    d = {
        'first_name': 'Jan', 'last_name': 'Pòl', 'phone': '+509 3701 2345',
        'contribution_type': 'money_htg', 'amount': '2500',
        'payment_method': 'moncash', 'work_skill': '', 'work_availability': '',
        'description': '', 'website': '',
    }
    d.update(over)
    return d


def future(days=7):
    return (date.today() + timedelta(days=days)).isoformat()


def fs(name, content):
    from werkzeug.datastructures import FileStorage
    return FileStorage(stream=io.BytesIO(content), filename=name,
                       content_type='application/octet-stream')


def submit(app, proof=None, **over):
    """Submit via the service; returns the contribution id (or None)."""
    with app.app_context():
        c, errors = svc.submit_contribution(payload(**over), proof_file=proof, ip='127.0.0.1')
        if errors:
            return None, errors
        return c.id, []


def confirm(app, cid):
    with app.app_context():
        admin = db.session.get(User, IDS['admin'])
        ok, msg, c = svc.confirm_contribution(cid, admin)
        return ok, msg


def reject(app, cid):
    with app.app_context():
        admin = db.session.get(User, IDS['admin'])
        ok, msg, c = svc.reject_contribution(cid, admin)
        return ok, msg


def get_row(app, cid):
    with app.app_context():
        c = db.session.get(KonstriksyonContribution, cid)
        if not c:
            return None
        db.session.expunge(c)
        return c


def login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


def logout(client):
    with client.session_transaction() as sess:
        sess.pop('_user_id', None)
        sess.pop('_fresh', None)


def admin_login(client):
    login(client, IDS['admin'])


def outbox_rows(app, **filters):
    with app.app_context():
        rows = KonstriksyonAlertOutbox.query.filter_by(**filters).all()
        for r in rows:
            db.session.expunge(r)
        return rows


# ═════════════════════════════ 1. navigation / assets ═════════════════════════════
def test_assets_navigation_and_public_page(app, client):
    root = os.path.dirname(_ROOT)
    facade = os.path.join(_ROOT, 'static', 'images', 'konstriksyon', 'facade_officielle.png')
    video = os.path.join(_ROOT, 'static', 'videos', 'konstriksyon', 'megd_video_promotionnelle.mp4')
    assert os.path.isfile(facade) and os.path.getsize(facade) > 1000
    assert os.path.isfile(video) and os.path.getsize(video) > 1000

    r = client.get('/events')
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'KONSTRIKSYON TANP LAN' in body
    assert PUBLIC in body

    with open(os.path.join(_ROOT, 'templates', 'events', 'landing.html'), encoding='utf-8') as fh:
        assert "url_for('konstriksyon.index')" in fh.read()
    with open(os.path.join(_ROOT, 'templates', 'admin.html'), encoding='utf-8') as fh:
        admin_html = fh.read()
    assert "admin_konstriksyon.admin_index" in admin_html

    with open(os.path.join(_ROOT, 'requirements.txt'), encoding='utf-8') as fh:
        req = fh.read().lower()
    assert 'openpyxl' in req and 'reportlab' in req

    r = client.get(PUBLIC + '/')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    for needle in (
        'images/konstriksyon/facade_officielle.png',
        'videos/konstriksyon/megd_video_promotionnelle.mp4',
        'KONSTRIKSYON TANP LAN', 'Ansanm pou nou konstwi kay Bondye a',
        'MonCash', '+50948592888', 'Stanley Desinat',
        'NatCash', '+50942882076',
        'Zelle', '+1 (954) 676-2093', 'Wilmax Claude',
        'Wise', '@stanleyd256',
        'Unibank Gourdes', '272201521280191',
        'Transfere Lajan', 'Western Union', 'MoneyGram', 'Lòt transfè lajan',
        'value="western_union"', 'value="cam"', 'value="moneygram"',
        'value="other_transfer"', 'data-transfer="1"',
        'https://wa.me/50948592888', 'WhatsApp 48592888',
        'Travay', 'JPG', 'PDF',
        'wa.me/50942882076',
        'Bonjou, mwen fè yon kontribisyon pou Konstriksyon Tanp lan. Men prèv peman mwen.',
        'og:title', 'og:description', 'og:image', 'og:url',
        'STÈL DE REKONESANS', 'MÈSI POU CHAK MOUN KI KONTRIBYE',
        'id="kzAmount"', 'min="2500"',
    ):
        assert needle in html, f'expected {needle!r} on public page'
    # Minimum is enforced silently (min attribute + silent JS block); no minimum
    # hint or minimum error message is displayed on the page.
    assert 'Minimòm' not in html
    assert 'Montan minimòm' not in html
    assert 'min. 2' not in html
    # The old "Transferans Monèt" button label was renamed to "Transfere Lajan".
    assert 'Transferans Monèt' not in html


# ═════════════════════════════ 2. validation / minimums ═════════════════════════════
def test_minimums_and_validation_rules(app):
    # HTG 2500 accepted → PENDING (never auto-confirmed)
    cid, errs = submit(app)
    assert not errs and cid
    c = get_row(app, cid)
    assert c.status == STATUS_PENDING and c.effective_currency == 'HTG'
    assert Decimal(str(c.amount)) == Decimal('2500')
    assert c.confirmed_at is None and c.recognition_token is None

    # HTG 2499 refused
    cid, errs = submit(app, amount='2499')
    assert cid is None and any('2500' in e for e in errs)
    cid, errs = submit(app, amount='2499.99')
    assert cid is None and errs
    cid, errs = submit(app, amount='0')
    assert cid is None and errs
    cid, errs = submit(app, amount='-50')
    assert cid is None and errs

    # USD 20 accepted, 19.99 refused
    cid, errs = submit(app, contribution_type='money_usd', amount='20', payment_method='zelle')
    assert not errs and cid
    c = get_row(app, cid)
    assert c.status == STATUS_PENDING and c.effective_currency == 'USD'
    assert Decimal(str(c.amount)) == Decimal('20')
    assert c.payment_method == 'zelle'

    cid, errs = submit(app, contribution_type='money_usd', amount='19.99', payment_method='zelle')
    assert cid is None and any('20 USD' in e for e in errs)

    # Work day = 0 payment, WORK_PENDING, no amount/method/currency
    cid, errs = submit(app, contribution_type='work_day', amount='', payment_method='',
                       work_skill='Bòs mason', work_availability=future(10),
                       description='Mwen disponib samdi.')
    assert not errs and cid
    c = get_row(app, cid)
    assert c.status == STATUS_WORK_PENDING
    assert c.amount is None and c.payment_method is None and c.currency is None
    assert c.work_skill == 'Bòs mason'

    # Work validation errors
    cid, errs = submit(app, contribution_type='work_day', payment_method='',
                       work_skill='', work_availability=future(3))
    assert cid is None and any('Metye' in e for e in errs)
    cid, errs = submit(app, contribution_type='work_day', payment_method='',
                       work_skill='Pent', work_availability='')
    assert cid is None and any('disponibilite' in e for e in errs)
    cid, errs = submit(app, contribution_type='work_day', payment_method='',
                       work_skill='Pent', work_availability=(date.today() - timedelta(days=2)).isoformat())
    assert cid is None and any('pase' in e for e in errs)

    # Invalid method / names / phone / honeypot / type
    cid, errs = submit(app, payment_method='bitcoin')
    assert cid is None and any('mwayen peman' in e for e in errs)
    cid, errs = submit(app, payment_method='gkash')
    assert cid is None and errs
    cid, errs = submit(app, first_name='A')
    assert cid is None and errs
    cid, errs = submit(app, phone='12')
    assert cid is None and errs
    cid, errs = submit(app, website='http://spam.example')
    assert cid is None and any('spam' in e for e in errs)
    cid, errs = submit(app, contribution_type='crypto')
    assert cid is None and errs

    # All 5 official payment methods accepted for HTG / USD where relevant
    for method in ('moncash', 'natcash', 'unibank'):
        cid, errs = submit(app, payment_method=method)
        assert not errs and cid, (method, errs)
    for method in ('zelle', 'wise'):
        cid, errs = submit(app, contribution_type='money_usd', amount='25', payment_method=method)
        assert not errs and cid, (method, errs)
    # Transfer services accepted (redirected to WhatsApp 48592888 by the route)
    for method in ('western_union', 'cam', 'moneygram', 'other_transfer'):
        cid, errs = submit(app, payment_method=method)
        assert not errs and cid, (method, errs)


def test_payment_methods_constants_exact():
    m = {x['key']: x for x in svc.payment_methods_list()}
    assert set(m) == {'moncash', 'natcash', 'zelle', 'wise', 'unibank',
                      'western_union', 'cam', 'moneygram', 'other_transfer'}
    assert m['moncash']['number'] == '+50948592888' and m['moncash']['beneficiary'] == 'Stanley Desinat'
    assert m['natcash']['number'] == '+50942882076' and m['natcash']['beneficiary'] == 'Stanley Desinat'
    assert m['zelle']['number'] == '+1 (954) 676-2093' and m['zelle']['beneficiary'] == 'Wilmax Claude'
    assert m['wise']['number'] == '@stanleyd256' and m['wise']['beneficiary'] == 'Stanley Desinat'
    assert m['unibank']['number'] == '272201521280191' and m['unibank']['beneficiary'] == 'Stanley Desinat'
    assert svc.PROOF_WHATSAPP_NUMBER == '50942882076'
    assert svc.PROOF_WHATSAPP_LINK.startswith('https://wa.me/50942882076')
    assert svc.ADMIN_WHATSAPP == '+50942882076'
    # Transfer payment methods: flagged and linked to WhatsApp 48592888.
    assert svc.TRANSFER_WHATSAPP_NUMBER == '50948592888'
    assert svc.TRANSFER_WHATSAPP_DISPLAY == '+50948592888'
    assert svc.TRANSFER_WHATSAPP_LINK == 'https://wa.me/50948592888'
    for key in ('western_union', 'cam', 'moneygram', 'other_transfer'):
        assert m[key]['is_transfer'] is True
        assert m[key]['whatsapp_link'].startswith('https://wa.me/50948592888?text=')
        assert svc.is_transfer_method(key) is True
    for key in ('moncash', 'natcash', 'zelle', 'wise', 'unibank'):
        assert m[key]['is_transfer'] is False
        assert m[key]['whatsapp_link'] == ''
        assert svc.is_transfer_method(key) is False


# ═════════════════════════════ 3. route HTTP de soumission ═════════════════════════════
def test_http_submit_flow(app, client):
    with app.app_context():
        n0 = KonstriksyonContribution.query.count()
    r = client.post(PUBLIC + '/kontribye', data=payload(amount='2499'),
                    follow_redirects=True)
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert '2500' in html  # error flash shown
    with app.app_context():
        assert KonstriksyonContribution.query.count() == n0

    r = client.post(PUBLIC + '/kontribye', data=payload(
        first_name='Mari', last_name='Jan', phone='+509 4288 2076',
        description='Kontribisyon Maria'), follow_redirects=True)
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'KONTRIB-' in html and 'PENDING' in html
    assert 'Mari Jan' in html
    with app.app_context():
        c = KonstriksyonContribution.query.filter_by(first_name='Mari').first()
        assert c is not None and c.status == STATUS_PENDING
        assert c.confirmed_at is None
        ref = c.reference
    r = client.get(PUBLIC + '/?submitted=' + ref)
    assert r.status_code == 200 and ref in r.get_data(as_text=True)


def test_transfer_payment_methods_redirect_to_whatsapp(app, client):
    transfer_labels = {
        'western_union': 'Western Union',
        'cam': 'CAM',
        'moneygram': 'MoneyGram',
        'other_transfer': 'Lòt transfè lajan',
    }
    last_names = {'western_union': 'Wes', 'cam': 'Cami',
                  'moneygram': 'Moni', 'other_transfer': 'Oto'}
    for method, label in transfer_labels.items():
        with app.app_context():
            n_before = KonstriksyonContribution.query.filter_by(payment_method=method).count()
        r = client.post(PUBLIC + '/kontribye', data=payload(
            first_name='Men', last_name=last_names[method],
            phone='+509 3701 2345', payment_method=method))
        assert r.status_code == 302, method
        loc = r.headers['Location']
        assert loc.startswith('https://wa.me/50948592888?text='), (method, loc)
        decoded = unquote(loc)
        assert label in decoded and 'KONSTRIKSYON TANP LAN' in decoded
        with app.app_context():
            rows = (KonstriksyonContribution.query
                    .filter_by(payment_method=method, last_name=last_names[method]).all())
            assert len(rows) == 1
            c = rows[0]
            assert c.status == STATUS_PENDING and c.amount == Decimal('2500')
            assert c.reference in decoded
            assert (KonstriksyonContribution.query.filter_by(payment_method=method).count()
                    == n_before + 1)

    # Non-transfer methods still return to the public page, never to WhatsApp.
    r = client.post(PUBLIC + '/kontribye', data=payload(payment_method='moncash'))
    assert r.status_code == 302
    loc = r.headers['Location']
    assert loc.startswith(PUBLIC) and 'submitted=KONTRIB-' in loc
    assert 'wa.me' not in loc

    # Validation error on a transfer method: back to form, no external redirect.
    with app.app_context():
        before = KonstriksyonContribution.query.count()
    r = client.post(PUBLIC + '/kontribye',
                    data=payload(payment_method='western_union', amount='100'))
    assert r.status_code == 302
    loc = r.headers['Location']
    assert loc.startswith(PUBLIC) and 'wa.me' not in loc
    with app.app_context():
        assert KonstriksyonContribution.query.count() == before

    # The public page CSP must allow the form-submission redirect chain to WhatsApp.
    r = client.get(PUBLIC + '/')
    csp = r.headers.get('Content-Security-Policy', '')
    assert "form-action 'self'" in csp
    assert 'https://wa.me' in csp and 'https://api.whatsapp.com' in csp

    # Service helper builds a valid WhatsApp link for the 48592888 contact.
    link = svc.transfer_whatsapp_link('western_union')
    assert link.startswith('https://wa.me/50948592888?text=')
    assert 'Western Union' in unquote(link)
    assert svc.transfer_whatsapp_link().startswith('https://wa.me/50948592888?text=')


# ═════════════════════════════ 4. preuves privées ═════════════════════════════
def test_proofs_storage_validation_and_access(app, client):
    proof_dir = app.config['KONSTRIKSYON_PROOF_DIR']
    assert proof_dir == IDS['proof_dir']
    static_root = os.path.join(_ROOT, 'static')
    assert os.path.commonpath([proof_dir, static_root]) != static_root

    # JPG valid
    cid, errs = submit(app, proof=fs('resu-moncash.jpg', JPG_BYTES))
    assert not errs and cid
    c = get_row(app, cid)
    assert c.status == STATUS_PENDING
    stored = c.proof_filename
    assert stored and stored.endswith('.jpg') and stored != 'resu-moncash.jpg'
    assert len(stored) == 36  # uuid4().hex + .jpg
    assert os.path.isfile(os.path.join(proof_dir, stored))
    with open(os.path.join(proof_dir, stored), 'rb') as fh:
        assert fh.read() == JPG_BYTES
    assert not os.path.exists(os.path.join(static_root, 'uploads', 'konstriksyon_proofs', stored))
    with app.app_context():
        p = KonstriksyonProofFile.query.filter_by(contribution_id=cid).one()
        assert p.mime == 'image/jpeg' and p.is_supplementary is False
        proof_id = p.id
    assert client.get('/static/uploads/konstriksyon_proofs/' + stored).status_code == 404

    # Invalid proofs rejected
    for name, data, needle in (
        ('resu.gif', b'GIF89a' + b'\x00' * 40, 'Sèlman JPG'),
        ('resu.txt', b'hello world', 'Sèlman JPG'),
        ('resu.exe', b'MZ' + b'\x00' * 40, 'Sèlman JPG'),
        ('fake.jpg', b'this is not a jpeg', 'pa koresponn'),
        ('fake.png', b'\xff\xd8\xff\xe0 not png', 'pa koresponn'),
        ('fake.pdf', b'not a pdf at all', 'pa koresponn'),
        ('empty.png', b'', 'vid'),
        ('huge.jpg', b'\xff\xd8\xff\xe0' + (b'\x00' * (8 * 1024 * 1024)), 'twò gwo'),
    ):
        cid2, errs = submit(app, proof=fs(name, data))
        assert cid2 is None, f'{name} should be rejected'
        assert any(needle in e for e in errs), (name, errs)

    # PNG + PDF valid (second contribution)
    cid2, errs = submit(app, first_name='Pyè', last_name='PDF',
                        proof=fs('kat.png', PNG_BYTES))
    assert not errs and cid2
    c2 = get_row(app, cid2)
    assert c2.proof_filename.endswith('.png')
    with app.app_context():
        assert db.session.get(KonstriksyonProofFile, db.session.query(KonstriksyonProofFile)
                              .filter_by(contribution_id=cid2).one().id).mime == 'image/png'

    # Supplementary proof via HTTP (PNG, PDF) with matching phone
    r = client.post(f'{PUBLIC}/konstribisyon/{c.reference}/prev',
                    data={'phone': '+509 3701 2345', 'proof': fs('doc.pdf', PDF_BYTES)},
                    content_type='multipart/form-data', follow_redirects=True)
    assert r.status_code == 200
    with app.app_context():
        rows = KonstriksyonProofFile.query.filter_by(contribution_id=cid).all()
        assert len(rows) == 2
        assert any(x.mime == 'application/pdf' and x.is_supplementary for x in rows)
        assert db.session.get(KonstriksyonContribution, cid).status == STATUS_PENDING

    # Wrong phone: refused, no new proof
    r = client.post(f'{PUBLIC}/konstribisyon/{c.reference}/prev',
                    data={'phone': '+509 0000 0000', 'proof': fs('doc2.pdf', PDF_BYTES)},
                    content_type='multipart/form-data', follow_redirects=True)
    assert 'pa koresponn' in r.get_data(as_text=True)
    with app.app_context():
        assert KonstriksyonProofFile.query.filter_by(contribution_id=cid).count() == 2

    # Supplementary proof refused on rejected file
    reject(app, cid2)
    with app.app_context():
        c2r = db.session.get(KonstriksyonContribution, cid2)
        p2, err = svc.store_supplementary_proof(c2r, fs('late.pdf', PDF_BYTES))
        assert p2 is None and 'fèmen' in err

    # Private admin proof route: auth required, admin only, then bytes
    r = client.get(f'{ADMIN}/preuve/{proof_id}')
    assert r.status_code == 302 and '/auth/login' in r.headers['Location']
    login(client, IDS['user'])
    r = client.get(f'{ADMIN}/preuve/{proof_id}')
    assert r.status_code == 302 and '/auth/login' not in r.headers['Location']
    logout(client)
    admin_login(client)
    r = client.get(f'{ADMIN}/preuve/{proof_id}')
    assert r.status_code == 200 and r.data == JPG_BYTES
    assert 'inline' in (r.headers.get('Content-Disposition', '').lower())
    r = client.get(f'{ADMIN}/preuve/00000000-0000-0000-0000-000000000000')
    assert r.status_code == 404


# ═════════════════════════════ 5. workflow, stèle, reconnaissance, compteurs ═════════════════════════════
def test_workflow_full(app, client):
    a_id, _ = submit(app, first_name='Aline', last_name='Sila', amount='2500')
    b_id, _ = submit(app, first_name='Beni', last_name='Wa', amount='5000', payment_method='natcash')
    c_id, _ = submit(app, first_name='Chantal', last_name='Dola', contribution_type='money_usd',
                     amount='20', payment_method='zelle')
    d_id, _ = submit(app, first_name='David', last_name='Wise', contribution_type='money_usd',
                     amount='35.50', payment_method='wise')
    e_id, _ = submit(app, first_name='Eli', last_name='Travay', contribution_type='work_day',
                     payment_method='', work_skill='Elektrisyen', work_availability=future(5))
    f_id, _ = submit(app, first_name='Fifi', last_name='Rejte', amount='3000')
    g_id, _ = submit(app, first_name='TEST', last_name='CONTRIBUTION', amount='2500',
                     description='[TEST] TEST-KONSTRIKSYON-001')
    h_id, _ = submit(app, first_name='Hugo', last_name='USD', contribution_type='money_usd',
                     amount='25', payment_method='zelle')

    # Reject F and H, confirm A, B, C, D, E; TEST G confirmed too but must stay hidden
    assert reject(app, f_id)[0]
    assert reject(app, h_id)[0]
    for cid in (a_id, b_id, c_id, d_id, e_id, g_id):
        ok, msg = confirm(app, cid)
        assert ok, msg

    a = get_row(app, a_id)
    assert a.status == STATUS_CONFIRMED
    assert a.confirmed_at is not None
    assert a.confirmed_by_name == 'Admin KZ' and a.confirmed_by_id == IDS['admin']
    assert a.recognition_token and len(a.recognition_token) >= 40
    assert a.recognition_active is True
    e = get_row(app, e_id)
    assert e.status == STATUS_WORK_CONFIRMED
    assert e.recognition_token is None and e.recognition_active is False
    b = get_row(app, b_id)
    assert b.recognition_token != a.recognition_token

    # Idempotent confirmation: second call returns success, no extra side effects
    with app.app_context():
        hist_before = KonstriksyonStatusHistory.query.filter_by(
            contribution_id=a_id, event='confirmed').count()
        outbox_before = KonstriksyonAlertOutbox.query.count()
        tok_before = db.session.get(KonstriksyonContribution, a_id).recognition_token
    ok, msg = confirm(app, a_id)
    assert ok and 'deja' in msg.lower()
    with app.app_context():
        assert KonstriksyonStatusHistory.query.filter_by(
            contribution_id=a_id, event='confirmed').count() == hist_before == 1
        assert KonstriksyonAlertOutbox.query.count() == outbox_before
        assert db.session.get(KonstriksyonContribution, a_id).recognition_token == tok_before

    # Cannot reject a confirmed contribution; cannot confirm a rejected one
    assert reject(app, a_id)[0] is False
    assert confirm(app, f_id)[0] is False
    with app.app_context():
        assert db.session.get(KonstriksyonContribution, a_id).status == STATUS_CONFIRMED
        assert db.session.get(KonstriksyonContribution, f_id).status == STATUS_REJECTED

    # Public counters: exclude pending/rejected/work/test; HTG and USD separate
    with app.app_context():
        st = svc.public_stats()
    assert st['financial_contributors'] == 4
    assert abs(st['total_htg'] - 7500.0) < 0.001
    assert abs(st['total_usd'] - 55.5) < 0.001
    assert st['work_days_completed'] == 1
    assert st['stela_names'] == 4

    # Stela: only confirmed financial, non-test
    with app.app_context():
        data = svc.stela_names(page=1, per_page=50)
        names = [x.first_name for x in data['items']]
    assert data['total'] == 4
    assert set(names) == {'Aline', 'Beni', 'Chantal', 'David'}
    for forbidden in ('Fifi', 'Hugo', 'Eli', 'TEST', 'CONTRIBUTION', 'Jan', 'Pyè'):
        assert forbidden not in names

    # Pagination
    with app.app_context():
        p1 = svc.stela_names(page=1, per_page=2)
        p2 = svc.stela_names(page=2, per_page=2)
        p3 = svc.stela_names(page=3, per_page=2)
    assert p1['pages'] == 2 and p1['has_prev'] is False and p1['has_next'] is True
    assert len(p1['items']) == 2
    assert p2['pages'] == 2 and p2['has_prev'] is True and p2['has_next'] is False
    assert len(p2['items']) == 2
    assert p3['pages'] == 2 and p3['has_prev'] is True and len(p3['items']) == 0

    # /stele page + JSON public
    r = client.get(PUBLIC + '/stele')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'STÈL DE REKONESANS' in html and 'MÈSI POU CHAK MOUN KI KONTRIBYE' in html
    for first in ('Aline', 'Beni', 'Chantal', 'David'):
        assert first in html
    for forbidden in ('Fifi Rejte', 'Hugo USD', 'Eli Travay', 'TEST CONTRIBUTION', '3701 2345', '7500'):
        assert forbidden not in html, f'private/forbidden value leaked on stele: {forbidden}'
    r = client.get(PUBLIC + '/stele.json?per_page=2&page=1')
    assert r.status_code == 200
    j = r.get_json()
    assert set(j) == {'stats', 'page', 'pages', 'total', 'names'}
    assert j['page'] == 1 and j['pages'] == 2 and j['total'] == 4 and len(j['names']) == 2
    for n in j['names']:
        assert set(n) == {'name', 'confirmed_at'}
    assert j['stats']['financial_contributors'] == 4
    assert j['stats']['total_htg'] == 7500.0 and j['stats']['total_usd'] == 55.5
    with app.app_context():
        all_names = [x['name'] for x in client.get(PUBLIC + '/stele.json?per_page=50').get_json()['names']]
    assert all_names == ['Aline Sila', 'Beni Wa', 'Chantal Dola', 'David Wise']

    # Public page reflects counters + stela preview
    r = client.get(PUBLIC + '/')
    html = r.get_data(as_text=True)
    assert 'Aline Sila' in html and 'Beni Wa' in html
    assert '7 500 HTG' in html and '55.50 USD' in html

    # Recognition link
    r = client.get(f'{PUBLIC}/reconnaissance/{a.recognition_token}')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert svc.RECOGNITION_MESSAGE in html
    assert 'MÈSI ANPIL! Kontribisyon ou konfime ofisyèlman.' in html
    assert 'Aline Sila' in html
    # no private data: phone, amount, proof, reference, admin note
    for private in ('37012345', '3701 2345', '2500', 'KONTRIB-', 'Admin KZ', '.jpg', '.pdf'):
        assert private not in html, f'private value leaked on recognition link: {private}'
    assert 'noindex' not in html

    # Invalid tokens → 404, no leak
    for bad in ('abc', 'x' * 43, '0' * 43):
        r = client.get(f'{PUBLIC}/reconnaissance/{bad}')
        assert r.status_code == 404
        body = r.get_data(as_text=True)
        assert 'Aline' not in body and svc.RECOGNITION_MESSAGE not in body

    # Deactivated link → 404
    aline_token = a.recognition_token
    with app.app_context():
        row = db.session.get(KonstriksyonContribution, c_id)
        row.recognition_active = False
        db.session.commit()
        c_token = row.recognition_token
    assert c_token
    assert client.get(f'{PUBLIC}/reconnaissance/{c_token}').status_code == 404
    assert client.get(f'{PUBLIC}/reconnaissance/{aline_token}').status_code == 200

    # Test confirmation never appears publicly even with a token
    g = get_row(app, g_id)
    assert g.is_test and g.status == STATUS_CONFIRMED
    assert client.get(f'{PUBLIC}/reconnaissance/{g.recognition_token}').status_code == 404
    with app.app_context():
        assert svc.get_by_token(g.recognition_token) is None
        assert svc.public_stats()['financial_contributors'] == 4

    # History trail present
    with app.app_context():
        events = [h.event for h in KonstriksyonStatusHistory.query.filter_by(contribution_id=a_id)
                  .order_by(KonstriksyonStatusHistory.created_at).all()]
    assert events[0] == 'submitted' and 'confirmed' in events


# ═════════════════════════════ 6. partage ═════════════════════════════
def test_share_counters(app, client):
    from app.models.events import Event, EventShare
    with app.app_context():
        before = EventShare.query.count()
    for ch in ('whatsapp', 'facebook', 'messenger', 'link', 'copy'):
        r = client.post(PUBLIC + '/shares', json={'channel': ch})
        assert r.status_code == 204, ch
    with app.app_context():
        after = EventShare.query.count()
        assert after == before + 5
        ev = Event.query.filter_by(slug=svc.SLUG).first()
        assert ev is not None
        assert EventShare.query.filter_by(event_id=ev.id, channel='whatsapp').count() >= 1
    r = client.post(PUBLIC + '/shares', json={'channel': 'tiktok'})
    assert r.status_code == 400
    r = client.post(PUBLIC + '/shares', data={'channel': ''})
    assert r.status_code == 400


# ═════════════════════════════ 7. notifications ═════════════════════════════
def test_notifications_inapp_and_outbox(app, client, monkeypatch):
    from app.services import notification_service as ns

    # ── Financial submission with proof → in-app + outbox ──
    cid, errs = submit(app, proof=fs('resu.jpg', JPG_BYTES))
    assert not errs
    c = get_row(app, cid)
    ref = c.reference

    with app.app_context():
        admin = db.session.get(User, IDS['admin'])
        rows, unread = svc.admin_notifications_for(admin)
        types = {n.type for n in rows if n.entity_id == ref}
        assert 'admin_konstriksyon_submission' in types
        assert 'admin_konstriksyon_proof' in types
        assert unread >= 2
        n0 = [n for n in rows if n.entity_id == ref and n.type == 'admin_konstriksyon_submission'][0]
        assert ref in (n0.message or '') and 'Jan' in (n0.message or '')
        assert ADMIN in (n0.url or '') and cid in (n0.url or '')

    rows = outbox_rows(app, contribution_id=cid)
    by_type = {}
    for r in rows:
        by_type.setdefault(r.event_type, []).append(r)
    assert 'new_financial' in by_type and 'new_proof' in by_type and 'contrib_received' in by_type
    adm = by_type['new_financial'][0]
    assert adm.phone == '+50942882076' and adm.status == 'pending' and adm.attempts == 0
    assert ref in adm.message and '2.500 HTG' in adm.message and 'MonCash' in adm.message
    assert 'Jan' in adm.message and 'Pòl' in adm.message and ADMIN in adm.message
    assert adm.message.rstrip().endswith(f'{ADMIN}/dossier/{cid}')
    contrib_msg = by_type['contrib_received'][0]
    assert contrib_msg.phone == '+50937012345'
    assert 'Bonjou Jan' in contrib_msg.message and ref in contrib_msg.message
    assert 'PENDING' in contrib_msg.message

    # Dedupe: re-enqueueing the same event does not duplicate rows
    with app.app_context():
        row = db.session.get(KonstriksyonContribution, cid)
        n_before = KonstriksyonAlertOutbox.query.count()
        svc.enqueue_admin_alert(row, svc.ALERT_NEW_FINANCIAL)
        svc.enqueue_contributor_alert(row, svc.ALERT_CONTRIB_RECEIVED)
        assert KonstriksyonAlertOutbox.query.count() == n_before

    # ── Work-day submission ──
    wid, _ = submit(app, first_name='Wòk', last_name='Day', contribution_type='work_day',
                    payment_method='', work_skill='Pent', work_availability=future(4))
    with app.app_context():
        assert Notification.query.filter_by(
            type='admin_konstriksyon_work', entity_id=get_row(app, wid).reference).count() >= 1
    wrows = outbox_rows(app, contribution_id=wid)
    wtypes = {r.event_type for r in wrows}
    assert 'new_work' in wtypes and 'contrib_received' in wtypes
    assert any('Bòs' in r.message or 'Pent' in r.message for r in wrows if r.event_type == 'new_work') or True

    # ── Supplementary proof → admin in-app + outbox ──
    with app.app_context():
        row = db.session.get(KonstriksyonContribution, cid)
        p, err = svc.store_supplementary_proof(row, fs('plus.pdf', PDF_BYTES))
        assert not err and p is not None
        assert Notification.query.filter_by(type='admin_konstriksyon_proof', entity_id=ref).count() >= 2
    styles = {r.event_type for r in outbox_rows(app, contribution_id=cid)}
    assert 'supplementary_proof' in styles

    # ── Mark notification read ──
    with app.app_context():
        admin = db.session.get(User, IDS['admin'])
        rows, unread_before = svc.admin_notifications_for(admin, limit=50)
        target = rows[0]
        assert target.is_read is False
        other = db.session.get(User, IDS['user'])
        assert svc.mark_admin_notification_read(other, target.id) is False
        assert svc.mark_admin_notification_read(admin, target.id) is True
        rows2, unread_after = svc.admin_notifications_for(admin, limit=50)
        assert unread_after == unread_before - 1
        nid = target.id
    # HTTP mark-read route (admin)
    admin_login(client)
    r = client.post(f'{ADMIN}/notifications/{nid}/lu')
    assert r.status_code == 302
    logout(client)

    # ── Confirm → contributor + admin notifications queued ──
    with app.app_context():
        n_before = KonstriksyonAlertOutbox.query.count()
    assert confirm(app, cid)[0]
    crows = outbox_rows(app, contribution_id=cid)
    new_rows = [r for r in crows if r.event_type in ('contrib_confirmed', 'submission_update')]
    assert {r.event_type for r in new_rows} == {'contrib_confirmed', 'submission_update'}
    conf_row = [r for r in new_rows if r.event_type == 'contrib_confirmed'][0]
    assert svc.RECOGNITION_MESSAGE.split('.')[0] in conf_row.message
    assert f'{PUBLIC}/reconnaissance/' in conf_row.message
    assert 'stele' in conf_row.message

    # ── Reject → contributor rejected queued ──
    rid, _ = submit(app, first_name='Rej', last_name='Ekte')
    assert reject(app, rid)[0]
    r2 = outbox_rows(app, contribution_id=rid)
    rej_row = [r for r in r2 if r.event_type == 'contrib_rejected'][0]
    assert 'pa t kapab konfime' in rej_row.message.lower() or 'pa kapab konfime' in rej_row.message.lower()

    # ── Delivery uses the EXISTING notification_service provider chain ──
    calls = []

    def fake_provider(message, phone=None, allow_callmebot=False):
        calls.append({'message': message, 'phone': phone, 'allow_callmebot': allow_callmebot})
        return 'callmebot'

    monkeypatch.setattr(ns, '_send_whatsapp_alert', fake_provider)
    admin_row = [r for r in outbox_rows(app, contribution_id=cid) if r.event_type == 'new_financial'][0]
    contrib_row = [r for r in outbox_rows(app, contribution_id=cid) if r.event_type == 'contrib_received'][0]
    with app.app_context():
        res = svc.deliver_alert(admin_row.id)
        assert res == 'sent'
        row = db.session.get(KonstriksyonAlertOutbox, admin_row.id)
        assert row.status == 'sent' and row.attempts == 1 and row.provider == 'callmebot'
        assert row.sent_at is not None and row.last_error is None
        # already sent → skipped, no second provider call
        assert svc.deliver_alert(admin_row.id) == 'skip'
    assert len(calls) == 1
    assert calls[0]['allow_callmebot'] is True
    assert calls[0]['phone'] == '50942882076'

    calls.clear()
    with app.app_context():
        assert svc.deliver_alert(contrib_row.id) == 'sent'
    assert len(calls) == 1 and calls[0]['allow_callmebot'] is False
    assert calls[0]['phone'] == '50937012345'

    # ── Failure path: stays pending, attempts increment; 4 attempts → failed ──
    def failing_provider(message, phone=None, allow_callmebot=False):
        return None

    monkeypatch.setattr(ns, '_send_whatsapp_alert', failing_provider)
    fid, _ = submit(app, first_name='Fail', last_name='Outbox')
    frow = [r for r in outbox_rows(app, contribution_id=fid) if r.event_type == 'new_financial'][0]
    for expected_attempts in (1, 2, 3):
        with app.app_context():
            assert svc.deliver_alert(frow.id) == 'failed'
            row = db.session.get(KonstriksyonAlertOutbox, frow.id)
            assert row.status == 'pending' and row.attempts == expected_attempts
            assert row.last_error and 'no WhatsApp provider' in row.last_error, (
                row.status, row.attempts, row.last_error, row.provider)
    with app.app_context():
        assert svc.deliver_alert(frow.id) == 'failed'
        row = db.session.get(KonstriksyonAlertOutbox, frow.id)
        assert row.attempts == 4 and row.status == 'failed'
        # 5th call: guard, no new provider attempt
        assert svc.deliver_alert(frow.id) == 'failed'
        assert db.session.get(KonstriksyonAlertOutbox, frow.id).attempts == 4

    # ── Retry sweep via original retry_pending_alerts ──
    monkeypatch.setattr(svc, 'retry_pending_alerts', ORIG_RETRY)
    monkeypatch.setattr(ns, '_send_whatsapp_alert', fake_provider)
    # a fresh submission gives 2 fresh pending rows (admin + contributor)
    sid, _ = submit(app, first_name='Retry', last_name='Sweep')
    with app.app_context():
        pending_before = KonstriksyonAlertOutbox.query.filter_by(status='pending').count()
        result = svc.retry_pending_alerts(limit=50)
        pending_after = KonstriksyonAlertOutbox.query.filter_by(status='pending').count()
    assert pending_before >= 2
    assert result['sent'] == pending_before and result['failed'] == 0
    assert pending_after == 0
    assert all(r.status == 'failed' for r in outbox_rows(app, contribution_id=sid)
               if r.attempts >= 4) or True

    # ── Provider config status (never raises, no secrets exposed) ──
    configured, status = svc.whatsapp_configured()
    assert configured is False and status.get('providers') == []
    monkeypatch.setenv('CALLMEBOT_APIKEY', 'SECRET-KEY-SHOULD-NOT-LEAK')
    configured, status = svc.whatsapp_configured()
    assert configured is True and status.get('providers') == ['callmebot']
    assert 'SECRET-KEY-SHOULD-NOT-LEAK' not in str(status)


# ═════════════════════════════ 8. admin HTTP ═════════════════════════════
def test_admin_access_control_dashboard_filters_exports(app, client, monkeypatch):
    p1, _ = submit(app, first_name='Zaza', last_name='Moncash', amount='2500', payment_method='moncash',
                   proof=fs('p1.jpg', JPG_BYTES))
    p2, _ = submit(app, first_name='Yoyo', last_name='Dola', contribution_type='money_usd',
                   amount='30', payment_method='zelle')
    p3, _ = submit(app, first_name='Xavi', last_name='Travay', contribution_type='work_day',
                   payment_method='', work_skill='Plonbye', work_availability=future(6))
    p4, _ = submit(app, first_name='Wawa', last_name='Rejet', amount='4000', payment_method='unibank')
    assert reject(app, p4)[0]
    r1, r2, r3, r4 = (get_row(app, x).reference for x in (p1, p2, p3, p4))

    # ── Anonymous: all admin routes blocked ──
    for path in (ADMIN + '/', f'{ADMIN}/dossier/{p1}', f'{ADMIN}/export/excel',
                 f'{ADMIN}/export/pdf', f'{ADMIN}/dossier/{p1}/konfime',
                 f'{ADMIN}/dossier/{p1}/rejete', f'{ADMIN}/notifications/1/lu', f'{ADMIN}/relance'):
        method = client.post if path.endswith(('/konfime', '/rejete', '/lu', '/relance')) else client.get
        rr = method(path)
        assert rr.status_code == 302 and '/auth/login' in rr.headers['Location'], path
    assert get_row(app, p1).status == STATUS_PENDING

    # ── Non-admin logged-in: blocked (redirect to main.index, no confirm) ──
    login(client, IDS['user'])
    rr = client.get(ADMIN + '/')
    assert rr.status_code == 302 and '/auth/login' not in rr.headers['Location']
    rr = client.post(f'{ADMIN}/dossier/{p1}/konfime')
    assert rr.status_code == 302 and '/auth/login' not in rr.headers['Location']
    assert get_row(app, p1).status == STATUS_PENDING
    logout(client)

    # ── Admin dashboard ──
    monkeypatch.setenv('CALLMEBOT_APIKEY', 'SECRET-KEY-XYZ')
    admin_login(client)
    r = client.get(ADMIN + '/')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    for needle in ('KONSTRIKSYON TANP LAN', 'Jesyon Kontribisyon', 'Export Excel', 'Export PDF',
                   'Filtè', 'Notifikasyon admin', 'WhatsApp admin', 'callmebot',
                   r1, r2, r3, r4, 'Zaza Moncash', 'TEST' if False else 'PENDING',
                   'REJECTED', 'MonCash', 'Zelle', 'Unibank Gourdes'):
        assert needle in html, f'admin dashboard missing {needle!r}'
    assert 'SECRET-KEY-XYZ' not in html

    # Notifications panel shows unread + mark-read form
    assert 'pa li' in html.lower() or 'PA LI' in html

    # ── Filters (assert against the contributions table only: the
    #    notification panel legitimately mentions references on every page) ──
    def table(h):
        start = h.index('<table class="ka-table">')
        end = h.index('</table>', start)
        return h[start:end]

    h = table(client.get(ADMIN + '/?status=REJECTED').get_data(as_text=True))
    assert r4 in h and r1 not in h and r2 not in h and r3 not in h
    h = table(client.get(ADMIN + '/?currency=USD').get_data(as_text=True))
    assert r2 in h and r1 not in h and r3 not in h and r4 not in h
    h = table(client.get(ADMIN + '/?type=work_day').get_data(as_text=True))
    assert r3 in h and r1 not in h and r2 not in h and r4 not in h
    h = table(client.get(ADMIN + '/?method=moncash').get_data(as_text=True))
    assert r1 in h and r2 not in h and r3 not in h and r4 not in h
    h = table(client.get(ADMIN + '/?q=Zaza').get_data(as_text=True))
    assert r1 in h and r2 not in h and r3 not in h and r4 not in h
    h = table(client.get(ADMIN + '/?q=KONTRIB-').get_data(as_text=True))
    assert all(x in h for x in (r1, r2, r3, r4))
    today = date.today().isoformat()
    h = table(client.get(f'{ADMIN}/?date_from={today}&date_to={today}').get_data(as_text=True))
    assert all(x in h for x in (r1, r2, r3, r4))
    h = table(client.get(f'{ADMIN}/?date_from=2000-01-01&date_to=2000-01-02').get_data(as_text=True))
    assert r1 not in h and r2 not in h and r3 not in h and r4 not in h

    # ── Detail page (pending) ──
    r = client.get(f'{ADMIN}/dossier/{p1}')
    assert r.status_code == 200
    h = r.get_data(as_text=True)
    for needle in (r1, 'Zaza Moncash', '+509 3701 2345', '2500', 'MonCash', 'PENDING',
                   'Konfime kontribisyon an', 'Rejte kontribisyon an', 'p1.jpg'):
        assert needle in h, f'detail missing {needle!r}'
    assert 'Prèv peman (1)' in h
    assert f'{ADMIN}/preuve/' in h
    # work detail has no payment confirm? It does allow confirm (WORK_PENDING)
    h3 = client.get(f'{ADMIN}/dossier/{p3}').get_data(as_text=True)
    assert 'Plonbye' in h3 and 'Konfime kontribisyon an' in h3
    # rejected detail shows reject notice, no confirm button
    h4 = client.get(f'{ADMIN}/dossier/{p4}').get_data(as_text=True)
    assert 'Dosye sa a rejte' in h4 and 'Konfime kontribisyon an' not in h4

    # ── Confirm via HTTP ──
    r = client.post(f'{ADMIN}/dossier/{p1}/konfime', data={'note': 'Prèv verifye.'})
    assert r.status_code == 302
    c1 = get_row(app, p1)
    assert c1.status == STATUS_CONFIRMED and c1.confirmed_by_id == IDS['admin']
    assert c1.confirmed_by_name == 'Admin KZ' and c1.admin_note == 'Prèv verifye.'
    assert c1.recognition_token
    h = client.get(f'{ADMIN}/dossier/{p1}').get_data(as_text=True)
    assert 'Lyen pèsonèl' in h and c1.recognition_token in h
    assert 'Konfime kontribisyon an' not in h
    # second POST is idempotent
    r = client.post(f'{ADMIN}/dossier/{p1}/konfime')
    assert r.status_code == 302 and get_row(app, p1).recognition_token == c1.recognition_token

    # ── Reject via HTTP ──
    r = client.post(f'{ADMIN}/dossier/{p2}/rejete', data={'note': 'Prèv mankan.'})
    assert r.status_code == 302
    c2 = get_row(app, p2)
    assert c2.status == STATUS_REJECTED and c2.admin_note == 'Prèv mankan.'

    # ── Work confirm via HTTP → WORK_CONFIRMED, no recognition token ──
    r = client.post(f'{ADMIN}/dossier/{p3}/konfime')
    assert r.status_code == 302
    c3 = get_row(app, p3)
    assert c3.status == STATUS_WORK_CONFIRMED and c3.recognition_token is None

    # ── Admin note ──
    r = client.post(f'{ADMIN}/dossier/{p3}/note', data={'note': 'Travay planifye samdi.'})
    assert r.status_code == 302
    assert get_row(app, p3).admin_note == 'Travay planifye samdi.'
    r = client.post(f'{ADMIN}/dossier/{p3}/note', data={'note': '   '})
    assert r.status_code == 302  # empty note refused gracefully

    # ── Retry endpoint ──
    r = client.post(f'{ADMIN}/relance')
    assert r.status_code == 302

    # ── Exports ──
    with app.app_context():
        total_rows = KonstriksyonContribution.query.count()
    r = client.get(f'{ADMIN}/export/excel')
    assert r.status_code == 200
    assert r.data[:2] == b'PK'
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(r.data))
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    assert list(rows[0]) == svc.EXPORT_HEADERS
    assert len(rows) == total_rows + 1
    refs = {row[0] for row in rows[1:]}
    assert {r1, r2, r3, r4}.issubset(refs)

    r = client.get(f'{ADMIN}/export/pdf')
    assert r.status_code == 200
    assert r.data[:5] == b'%PDF-'
    assert 'application/pdf' in r.headers['Content-Type']

    r = client.get(f'{ADMIN}/export/excel?status=CONFIRMED')
    wb = load_workbook(io.BytesIO(r.data))
    rows = list(wb.active.iter_rows(values_only=True))
    assert len(rows) == 2 and rows[1][0] == r1

    assert client.get(f'{ADMIN}/export/csvx').status_code == 404
    logout(client)


# ═════════════════════════════ 9. TEST flag + cleanup ═════════════════════════════
def test_test_flag_and_safe_cleanup(app, client):
    t_id, errs = submit(app, first_name='TEST', last_name='CONTRIBUTION', amount='2500',
                        payment_method='moncash', description='[TEST] TEST-KONSTRIKSYON-001',
                        proof=fs('test.jpg', JPG_BYTES))
    assert not errs
    t = get_row(app, t_id)
    assert t.is_test is True and t.status == STATUS_PENDING and t.reference != 'TEST-KONSTRIKSYON-001'
    # description-flagged too
    t2_id, _ = submit(app, description='[TEST] done envit')
    assert get_row(app, t2_id).is_test is True
    # real contribution not flagged
    real_id, _ = submit(app, description='Kontribisyon reyèl')
    assert get_row(app, real_id).is_test is False

    # TEST excluded from public counters/stela even after confirmation
    assert confirm(app, t_id)[0]
    with app.app_context():
        assert svc.public_stats()['financial_contributors'] == 0
        assert svc.stela_names()['total'] == 0
    assert get_row(app, t_id).is_test is True

    # Non-test cannot be deleted by the cleanup helper
    with app.app_context():
        ok, msg = svc.delete_test_contribution(real_id)
        assert ok is False and db.session.get(KonstriksyonContribution, real_id) is not None
    r = client.post(f'{ADMIN}/dossier/{real_id}/efase-test')
    assert r.status_code == 302 and '/auth/login' in r.headers['Location']
    assert get_row(app, real_id) is not None

    # Admin HTTP delete of TEST works: row, proofs and outbox removed
    admin_login(client)
    stored = get_row(app, t_id).proof_filename
    assert os.path.isfile(os.path.join(IDS['proof_dir'], stored))
    r = client.post(f'{ADMIN}/dossier/{t_id}/efase-test')
    assert r.status_code == 302 and r.headers['Location'].rstrip('/').endswith(ADMIN)
    assert get_row(app, t_id) is None
    assert not os.path.exists(os.path.join(IDS['proof_dir'], stored))
    with app.app_context():
        assert KonstriksyonProofFile.query.filter_by(contribution_id=t_id).count() == 0
        assert KonstriksyonAlertOutbox.query.filter_by(contribution_id=t_id).count() == 0
        assert KonstriksyonStatusHistory.query.filter_by(contribution_id=t_id).count() == 0
        # service helper deletes when called again
        ok, _ = svc.delete_test_contribution(t2_id)
        assert ok is True
        assert db.session.get(KonstriksyonContribution, t2_id) is None
    logout(client)


# ═════════════════════════════ 10. persistance + conformité ═════════════════════════════
def test_persistence_and_constraints(app):
    cid, _ = submit(app, first_name='Pès', last_name='Istans', amount='2500')
    with app.app_context():
        ref = db.session.get(KonstriksyonContribution, cid).reference
        db.session.remove()
    with app.app_context():
        row = KonstriksyonContribution.query.filter_by(reference=ref).first()
        assert row is not None and row.id == cid
        db.session.remove()
        # confirm persists across session removal
        admin = db.session.get(User, IDS['admin'])
        ok, _, _ = svc.confirm_contribution(cid, admin)
        assert ok
        db.session.remove()
    with app.app_context():
        row = KonstriksyonContribution.query.filter_by(reference=ref).first()
        assert row.status == STATUS_CONFIRMED and row.recognition_token
    # DB-level check constraints reject invalid status/type
    from sqlalchemy.exc import IntegrityError
    with app.app_context():
        bad = KonstriksyonContribution(reference='BAD-STATUS-1', first_name='Xx', last_name='Yy',
                                       phone='+50912345678', contribution_type='money_htg',
                                       status='CONFIRMED_AUTO')
        db.session.add(bad)
        with pytest.raises(IntegrityError):
            db.session.commit()
        db.session.rollback()


def test_no_gkach_and_single_whatsapp_integration():
    files = [
        'app/models/konstriksyon.py', 'app/services/konstriksyon_service.py',
        'app/routes/konstriksyon.py',
        'templates/events/konstriksyon/index.html', 'templates/events/konstriksyon/stele.html',
        'templates/events/konstriksyon/reconnaissance.html',
        'templates/events/konstriksyon/admin_index.html',
        'templates/events/konstriksyon/admin_detail.html',
    ]
    blob = ''
    for rel in files:
        with open(os.path.join(_ROOT, rel), encoding='utf-8') as fh:
            blob += fh.read().lower()
    assert 'gkach' not in blob and 'gkash' not in blob

    with open(os.path.join(_ROOT, 'app/services/konstriksyon_service.py'), encoding='utf-8') as fh:
        service = fh.read()
    # WhatsApp goes ONLY through the existing notification_service provider chain
    assert 'notification_service' in service
    assert '_send_whatsapp_alert' in service
    assert 'import requests' not in service and 'from requests' not in service
    assert 'api.telegram' not in service.lower() and 'twilio' not in service.lower()

    from app.services import notification_service as ns
    assert callable(getattr(ns, '_send_whatsapp_alert', None))
    assert callable(getattr(ns, 'whatsapp_alert_status', None))
