"""Tests — SÈVIS YO admin CRUD and public catalog.

Covers:
  * idempotent seeding of the 13 historical services
  * broken /GlorYah_IA link fixed to /gloryah-ia in defaults and templates
  * admin-only access (anonymous + non-admin redirected)
  * admin dashboard shows the whole catalog with edit links
  * full CRUD from /admin/services: create, list, edit, toggle, delete
  * validation: bad key, duplicate key, unsafe href, long icon, bad order
"""
import os

import pytest

from app import create_app, db
from app.models.service_catalog import ServiceItem
from app.models.user import User
from app.services import service_catalog as svc

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
IDS = {}


@pytest.fixture(scope='module')
def app():
    application = create_app('testing')
    application.config.update(
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        TESTING=True,
    )
    with application.app_context():
        db.create_all()
        admin = User(name='Admin SVC', whatsapp='+50942000001',
                     pseudo='+50900000101', email='adminsvc@test.local',
                     is_admin=True, is_active=True)
        admin.set_password('TestPass123!')
        user = User(name='User SVC', whatsapp='+50942000002',
                    pseudo='+50900000102', email='usersvc@test.local',
                    is_admin=False, is_active=True)
        user.set_password('TestPass123!')
        db.session.add_all([admin, user])
        db.session.commit()
        IDS['admin'] = admin.id
        IDS['user'] = user.id
    yield application
    with application.app_context():
        db.session.remove()
        db.engine.dispose()


@pytest.fixture(autouse=True)
def clean_catalog(app):
    """Every test starts from the freshly seeded 13 default services."""
    with app.app_context():
        ServiceItem.query.delete()
        db.session.commit()
        svc.seed_service_items()
    yield


@pytest.fixture()
def client(app):
    return app.test_client()


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


def _admin(client):
    _login(client, IDS['admin'])


VALID = {
    'key': 'test_svc',
    'name': 'Sèvis Tès',
    'icon': '🧪',
    'href': '/test-svc',
    'description': 'Yon sèvis pou tès',
    'sort_order': '150',
    'is_active': 'on',
}


# 1. Seed + defaults ---------------------------------------------------------
def test_defaults_seed_13_and_fix_gloryah_link(app):
    with app.app_context():
        rows = ServiceItem.query.order_by(ServiceItem.sort_order).all()
        assert len(rows) == 13
        keys = {r.key for r in rows}
        assert {'gadematch', 'gkach', 'fet', 'konferans', 'events',
                'ecole_biblique', 'dok', 'gloryah_ia', 'bank', 'gforms',
                'jere_biznis', 'mennenm', 'wifi'} == keys
        ia = ServiceItem.query.filter_by(key='gloryah_ia').one()
        assert ia.href == '/gloryah-ia'
        # Idempotent: re-seeding a populated catalog adds nothing.
        assert svc.seed_service_items() == 0
        assert ServiceItem.query.count() == 13


def test_defaults_have_no_broken_gloryah_link():
    assert all(d['href'] != '/GlorYah_IA' for d in svc.DEFAULT_SERVICES)
    menu = svc.get_services_menu()
    assert any(m['href'] == '/gloryah-ia' and m['name'] == 'GlorYah IA'
               for m in menu)
    assert all('/GlorYah_IA' not in m['href'] for m in menu)


def test_base_template_uses_admin_dashboard_not_login():
    with open(os.path.join(_ROOT, 'templates', 'base.html'),
              encoding='utf-8') as fh:
        html = fh.read()
    assert '/GlorYah_IA' not in html
    assert "/gloryah-ia" in html
    assert "url_for('admin.dashboard')" in html
    assert "'href': '/admin/login'" not in html


# 2. Access control ----------------------------------------------------------
def test_anonymous_is_redirected(client):
    r = client.get('/admin/services/', follow_redirects=False)
    assert r.status_code == 302
    assert '/auth/login' in r.headers['Location']
    r = client.post('/admin/services/new', data=VALID)
    assert r.status_code == 302
    assert '/auth/login' in r.headers['Location']


def test_non_admin_is_not_allowed(client):
    _login(client, IDS['user'])
    for path in ('/admin/services/', '/admin/services/new', '/admin/'):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 302
        assert '/admin/services' not in r.headers['Location']
    # No mutation happened.
    with client.application.app_context():
        assert ServiceItem.query.filter_by(key='test_svc').first() is None


# 3. Dashboard visibility ----------------------------------------------------
def test_admin_dashboard_lists_all_services(app, client):
    _admin(client)
    r = client.get('/admin/')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'adminServicesSection' in html
    assert 'Jere Sèvis yo' in html
    for name in ('GADE TV', 'GKach', 'Fèt', 'Konferans', 'Evènman',
                 'Lekòl Biblik', 'Dòk GlorYah', 'GlorYah IA', 'Bank G2Y',
                 'G-Forms', 'Jere Biznis', 'Mennenm', 'Wi-Fi Zone'):
        assert name in html, f'{name!r} missing from admin dashboard'
    assert '/admin/services/new' in html
    with app.app_context():
        first = ServiceItem.query.order_by(ServiceItem.sort_order).first()
        assert f'/admin/services/{first.id}/edit' in html


def test_services_index_lists_catalog_for_admin(client):
    _admin(client)
    r = client.get('/admin/services/')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'Jere Sèvis yo' in html
    assert 'GADE TV' in html and 'Wi-Fi Zone' in html
    assert 'Aktif' in html


# 4. CRUD --------------------------------------------------------------------
def test_create_edit_toggle_delete_flow(app, client):
    _admin(client)

    # CREATE
    r = client.post('/admin/services/new', data=VALID, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers['Location'].endswith('/admin/services/')
    with app.app_context():
        row = ServiceItem.query.filter_by(key='test_svc').one()
        sid = row.id
        assert row.name == 'Sèvis Tès'
        assert row.href == '/test-svc'
        assert row.description == 'Yon sèvis pou tès'
        assert row.sort_order == 150
        assert row.is_active is True
        assert row.updated_by == '+50900000101'
    # Public menu now includes the active service.
    with app.app_context():
        names = [m['name'] for m in svc.get_services_menu()]
        assert 'Sèvis Tès' in names

    # READ / edit form
    r = client.get(f'/admin/services/{sid}/edit')
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert 'Sèvis Tès' in html and '/test-svc' in html

    # UPDATE (rename + relink + reorder + deactivate)
    updated = dict(VALID)
    updated.update({
        'name': 'Sèvis Tès Modifye',
        'href': '/test-svc-v2',
        'sort_order': '5',
        'description': 'Mizajou',
    })
    updated.pop('is_active')
    r = client.post(f'/admin/services/{sid}/edit', data=updated,
                    follow_redirects=False)
    assert r.status_code == 302
    with app.app_context():
        row = db.session.get(ServiceItem, sid)
        assert row.name == 'Sèvis Tès Modifye'
        assert row.href == '/test-svc-v2'
        assert row.sort_order == 5
        assert row.is_active is False
    # Hidden from public menu while inactive.
    with app.app_context():
        assert 'Sèvis Tès Modifye' not in [
            m['name'] for m in svc.get_services_menu()]

    # UPDATE (invalid edit is rejected, row unchanged)
    bad = dict(updated, href='javascript:alert(1)')
    r = client.post(f'/admin/services/{sid}/edit', data=bad)
    assert r.status_code == 200
    with app.app_context():
        assert db.session.get(ServiceItem, sid).href == '/test-svc-v2'

    # TOGGLE on then off
    r = client.post(f'/admin/services/{sid}/toggle', follow_redirects=False)
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(ServiceItem, sid).is_active is True
    r = client.post(f'/admin/services/{sid}/toggle', follow_redirects=False)
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(ServiceItem, sid).is_active is False

    # DELETE
    r = client.post(f'/admin/services/{sid}/delete', follow_redirects=False)
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(ServiceItem, sid) is None
        assert ServiceItem.query.count() == 13


def test_toggle_default_secret_and_404(client):
    _admin(client)
    r = client.post('/admin/services/999999/toggle')
    assert r.status_code == 404
    r = client.post('/admin/services/999999/delete')
    assert r.status_code == 404
    r = client.get('/admin/services/999999/edit')
    assert r.status_code == 404


# 5. Validation --------------------------------------------------------------
@pytest.mark.parametrize('field,value', [
    ('key', 'TEST SVC!'),
    ('key', ''),
    ('key', 'x'),
    ('href', ''),
    ('href', 'javascript:alert(1)'),
    ('href', '//evil.example/x'),
    ('href', 'https://evil.example/x'),
    ('icon', '12345678901234567'),
    ('sort_order', 'not-a-number'),
    ('sort_order', '100000'),
])
def test_create_rejects_invalid_payload(app, client, field, value):
    _admin(client)
    data = dict(VALID, key='new_svc_bad')
    data[field] = value
    r = client.post('/admin/services/new', data=data)
    assert r.status_code == 200
    with app.app_context():
        assert ServiceItem.query.filter_by(key='new_svc_bad').first() is None
        assert ServiceItem.query.filter_by(name='Sèvis Tès').first() is None


def test_create_rejects_duplicate_key(app, client):
    _admin(client)
    r = client.post('/admin/services/new', data=dict(VALID, key='gadematch'))
    assert r.status_code == 200
    with app.app_context():
        assert ServiceItem.query.filter_by(key='gadematch').count() == 1


def test_edit_rejects_duplicate_key_but_allows_same_key(app, client):
    _admin(client)
    with app.app_context():
        row = ServiceItem.query.filter_by(key='fet').one()
        sid = row.id
    # Renaming to an existing key must fail.
    r = client.post(f'/admin/services/{sid}/edit',
                    data=dict(VALID, key='konferans', name='Fèt'))
    assert r.status_code == 200
    with app.app_context():
        assert db.session.get(ServiceItem, sid).key == 'fet'
    # Keeping its own key is allowed.
    data = dict(VALID, key='fet', name='Fèt Mizajou', href='/fet')
    r = client.post(f'/admin/services/{sid}/edit', data=data,
                    follow_redirects=False)
    assert r.status_code == 302
    with app.app_context():
        row = db.session.get(ServiceItem, sid)
        assert row.name == 'Fèt Mizajou' and row.key == 'fet'
