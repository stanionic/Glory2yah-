"""Upload security: no script-capable files in the app's own origin, content checked, hardened serving."""
import io
import os
import sys
import uuid
from datetime import datetime

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'upload-security-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PIL import Image

from app import create_app, db, limiter
from app.models.konferans import KonferansRoom
from app.models.user import User

SVG_XSS = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(document.cookie)"><script>alert(1)</script></svg>'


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
def owner(app, tmp_path, monkeypatch):
    """A room owner with an active room; uploads are written under tmp_path (the handler uses os.getcwd())."""
    monkeypatch.chdir(tmp_path)
    with app.app_context():
        u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='u' + uuid.uuid4().hex[:10], name='U',
                 auth_provider='whatsapp', is_active=True)
        u.set_password('Str0ng-Passw0rd!')
        db.session.add(u)
        db.session.commit()
        rid = 'room-' + uuid.uuid4().hex[:10]
        db.session.add(KonferansRoom(room_id=rid, room_code=uuid.uuid4().hex[:8].upper(), room_name='Culte', creator_name='U',
                                     user_id=u.id, creator_whatsapp=u.whatsapp, started_at=datetime.utcnow(), is_active=True))
        db.session.commit()
        uid = u.id
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c, rid, tmp_path


def _png():
    buf = io.BytesIO()
    Image.new('RGB', (4, 4), (31, 58, 147)).save(buf, 'PNG')
    return buf.getvalue()


def _upload(c, rid, name, data):
    return c.post('/konferans/upload_media', data={'room_id': rid, 'media': (io.BytesIO(data), name)},
                  content_type='multipart/form-data')


def test_svg_with_script_is_refused(owner):
    c, rid, tmp = owner
    r = _upload(c, rid, 'logo.svg', SVG_XSS)
    assert r.status_code == 400, 'an SVG can carry JavaScript and would run in our own origin'
    assert not list((tmp / 'static' / 'uploads' / 'konferans').glob('*.svg')) if (tmp / 'static').exists() else True


def test_html_disguised_as_an_image_is_refused(owner):
    c, rid, _ = owner
    assert _upload(c, rid, 'photo.png', b'<html><script>alert(1)</script></html>').status_code == 400


def test_a_real_png_is_still_accepted(owner):
    c, rid, tmp = owner
    r = _upload(c, rid, 'photo.png', _png())
    assert r.status_code == 200 and r.get_json()['success'] is True


def test_double_extension_and_dangerous_types_are_refused(owner):
    c, rid, _ = owner
    assert _upload(c, rid, 'shell.php.png', _png()).status_code == 400
    assert _upload(c, rid, 'run.exe', b'MZ\x90\x00').status_code == 400


def test_uploaded_files_are_served_with_hardening_headers(app):
    """Existing uploads (e.g. an SVG uploaded before this fix) must not execute scripts in our origin."""
    up = os.path.join(app.static_folder, 'uploads')
    os.makedirs(up, exist_ok=True)
    name = f'zz_test_{uuid.uuid4().hex[:8]}.svg'
    path = os.path.join(up, name)
    with open(path, 'wb') as fh:
        fh.write(SVG_XSS)
    r = None
    try:
        r = app.test_client().get(f'/static/uploads/{name}')
        assert r.status_code == 200
        assert r.headers.get('X-Content-Type-Options') == 'nosniff'
        csp = r.headers.get('Content-Security-Policy', '')
        assert 'sandbox' in csp and "default-src 'none'" in csp, csp
        assert 'attachment' in r.headers.get('Content-Disposition', '')
    finally:
        # On Windows the served file stays locked until the response is closed.
        if r is not None:
            r.close()
        os.remove(path)


def test_mennem_driver_photo_content_is_checked_before_saving(app, tmp_path):
    from werkzeug.datastructures import FileStorage
    from mennem.app import _save_driver_photo
    from app.utils.validators import ValidationError
    app.config['UPLOAD_FOLDER'] = str(tmp_path)
    with app.app_context():
        with pytest.raises(ValidationError):
            _save_driver_photo(FileStorage(io.BytesIO(b'<html><script>alert(1)</script></html>'), filename='me.png'))
        assert list(tmp_path.iterdir()) == []                                 # nothing written
        name = _save_driver_photo(FileStorage(io.BytesIO(_png()), filename='me.png'))
        assert name.startswith('mennem_driver_') and (tmp_path / name).exists()


def test_konferans_room_loads_webrtc_libraries_from_our_own_server(app, owner):
    """The call must not depend on a third-party CDN (blocked/slow networks): local files first, CDN only as fallback."""
    c, rid, _ = owner
    with app.app_context():
        code = KonferansRoom.query.filter_by(room_id=rid).one().room_code
    page = c.get(f'/konferans/room/{code}').get_data(as_text=True)
    assert '/static/vendor/simplepeer-9.11.1.min.js' in page and '/static/vendor/socket.io-4.0.1.js' in page
    for name in ('simplepeer-9.11.1.min.js', 'socket.io-4.0.1.js'):
        r = c.get(f'/static/vendor/{name}')
        assert r.status_code == 200 and len(r.data) > 50000, name
