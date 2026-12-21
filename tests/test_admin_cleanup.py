"""Admin space: the QR login and the promo video are gone, and the rest of the admin keeps working."""
import os
import sys
import uuid

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'admin-cleanup-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.user import User


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    prev = limiter.enabled
    limiter.enabled = False
    yield a
    limiter.enabled = prev
    with a.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture()
def admin(app):
    with app.app_context():
        u = User(whatsapp='+5093' + str(uuid.uuid4().int)[:7], pseudo='adm' + uuid.uuid4().hex[:8], name='Admin',
                 auth_provider='whatsapp', is_active=True, is_admin=True)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        uid = u.id
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c


@pytest.mark.parametrize('path', ['/admin/qr', '/admin/qr.png'])
def test_qr_pages_no_longer_exist(admin, path):
    assert admin.get(path).status_code == 404


def test_demo_video_upload_route_no_longer_exists(admin):
    assert admin.post('/admin/demo-video/update').status_code in (404, 405)


def test_admin_dashboard_still_renders_without_qr_or_video_sections(admin):
    r = admin.get('/admin/')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    for gone in ('admin_qr', 'QR Koneksyon Admin', 'Videyo Pwomos', 'demo-video', 'shareToFacebook', 'demo_video'):
        assert gone not in html, gone


def test_admin_login_page_works_and_ignores_a_qr_token(app):
    c = app.test_client()
    r = c.get('/admin/login?qra=anything')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'QR Credentials' not in html and 'Se connecter maintenant (QR)' not in html
    assert 'value="anything"' not in html


def test_admin_code_has_no_qr_or_demo_video_leftovers():
    src = open(os.path.join(ROOT, 'app', 'routes', 'admin.py'), encoding='utf-8').read()
    for gone in ('_qra_', 'admin_qr_', 'update_demo_video', '_make_admin_qr_png_bytes'):
        assert gone not in src, gone
    assert not os.path.exists(os.path.join(ROOT, 'templates', 'admin_qr.html'))
