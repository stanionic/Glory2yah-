"""Konferans room window: title / subtitle / scrolling text (ticker) / PNG frame - owner-editable, live, safe."""
import glob
import io
import os
import re
import struct
import sys
import uuid
import zlib
from datetime import datetime

import pytest
from sqlalchemy import inspect

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'konf-ticker-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PIL import Image

from app import create_app, db, limiter, socketio
from app.models.konferans import KonferansRoom
from app.models.user import User


@pytest.fixture()
def app():
    a = create_app('testing')
    a.config['WTF_CSRF_ENABLED'] = False
    prev = limiter.enabled
    limiter.enabled = False
    created = []
    a._created_rooms = created
    yield a
    limiter.enabled = prev
    folder = os.path.join(a.static_folder, 'uploads', 'konferans', 'frames')
    for rid in created:
        for f in glob.glob(os.path.join(folder, rid + '-*.png')):
            os.remove(f)
    with a.app_context():
        db.session.remove()
        db.drop_all()


def _user(admin=False):
    u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='t' + uuid.uuid4().hex[:9], name='Pasteur Marc',
             auth_provider='whatsapp', is_active=True, is_admin=admin)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    return u


@pytest.fixture()
def world(app):
    with app.app_context():
        owner, guest, admin = _user(), _user(), _user(admin=True)
        rid, code = 'room-' + uuid.uuid4().hex[:10], uuid.uuid4().hex[:6].upper()
        db.session.add(KonferansRoom(room_id=rid, room_code=code, room_name='Culte du dimanche', creator_name='Pasteur Marc',
                                     user_id=owner.id, creator_whatsapp=owner.whatsapp, started_at=datetime.utcnow(), is_active=True))
        db.session.commit()
        ids = dict(owner=owner.id, guest=guest.id, admin=admin.id)
    app._created_rooms.append(rid)
    return rid, code, ids


def _client(app, uid):
    c = app.test_client()
    with c.session_transaction() as s:
        s['_user_id'] = str(uid)
        s['_fresh'] = True
    return c


def _post(c, rid, **body):
    return c.post(f'/konferans/api/room/{rid}/display', json=body)


def _png(w=400, h=225, border=(201, 162, 39, 255), extra=b'', text=False):
    im = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    px = im.load()
    for x in range(w):
        for y in range(h):
            if x < 12 or y < 12 or x >= w - 12 or y >= h - 12:
                px[x, y] = border
    buf = io.BytesIO()
    if text:
        from PIL.PngImagePlugin import PngInfo
        info = PngInfo(); info.add_text('Comment', 'SECRET-METADATA')
        im.save(buf, 'PNG', pnginfo=info)
    else:
        im.save(buf, 'PNG')
    return buf.getvalue() + extra


def _upload(c, rid, data, name='cadre.png'):
    return c.post(f'/konferans/api/room/{rid}/frame', data={'frame': (io.BytesIO(data), name)}, content_type='multipart/form-data')


# ------------------------------------------------------------------ subtitle + scrolling text
def test_owner_sets_subtitle_and_ticker_and_they_are_persisted(app, world):
    rid, code, ids = world
    r = _post(_client(app, ids['owner']), rid, subtitle='Etid byblik - Jan 3:16', ticker_text='Byenvini! Priyè 9è pi.')
    assert r.status_code == 200 and r.get_json()['success'] is True
    with app.app_context():
        room = KonferansRoom.query.filter_by(room_id=rid).one()
        assert room.room_subtitle == 'Etid byblik - Jan 3:16' and room.ticker_text == 'Byenvini! Priyè 9è pi.'


def test_only_the_owner_or_an_admin_can_change_the_texts(app, world):
    rid, code, ids = world
    assert _post(_client(app, ids['guest']), rid, subtitle='x', ticker_text='y').status_code == 403
    assert app.test_client().post(f'/konferans/api/room/{rid}/display', json={}).status_code in (302, 401)
    assert _post(_client(app, ids['admin']), rid, subtitle='ok', ticker_text='ok').status_code == 200
    assert _post(_client(app, ids['owner']), 'room-does-not-exist', subtitle='x').status_code == 404


def test_text_is_cleaned_and_bounded(app, world):
    rid, code, ids = world
    d = _post(_client(app, ids['owner']), rid, subtitle='<script>alert(1)</script>Tit\n\x00second', ticker_text='A' * 900).get_json()
    assert '<' not in d['subtitle'] and '\n' not in d['subtitle'] and '\x00' not in d['subtitle']
    assert d['subtitle'].startswith('alert(1)') and len(d['ticker_text']) == 300
    d = _post(_client(app, ids['owner']), rid, subtitle='S' * 500, ticker_text='').get_json()
    assert len(d['subtitle']) == 120 and d['ticker_text'] == ''


def test_empty_values_fall_back_to_a_welcome_line(app, world):
    rid, code, ids = world
    owner = _client(app, ids['owner'])
    _post(owner, rid, subtitle='Un sous-titre', ticker_text='Un message')
    _post(owner, rid, subtitle='', ticker_text='')
    page = owner.get(f'/konferans/room/{code}').get_data(as_text=True)
    assert 'Byenvini nan Culte du dimanche' in page and code in page.split('id="roomTickerText"')[1][:400]


def test_room_page_renders_title_subtitle_and_ticker_escaped(app, world):
    rid, code, ids = world
    _post(_client(app, ids['owner']), rid, subtitle='Etid & "priyè"', ticker_text="L'Eternel est mon berger")
    page = _client(app, ids['guest']).get(f'/konferans/room/{code}').get_data(as_text=True)
    assert 'id="roomNameDisplay"' in page and 'Culte du dimanche' in page
    assert 'Etid &amp;' in page and 'class="konf-ticker"' in page and 'role="marquee"' in page
    assert "L&#39;Eternel est mon berger" in page
    assert 'id="roomDisplayForm"' not in page and 'id="roomFrameFile"' not in page, 'guests must not get the edit panel'
    owner_page = _client(app, ids['owner']).get(f'/konferans/room/{code}').get_data(as_text=True)
    assert 'id="roomDisplayForm"' in owner_page and 'id="roomFrameFile"' in owner_page


def test_text_update_is_pushed_live_to_the_room(app, world, monkeypatch):
    rid, code, ids = world
    sent = []
    monkeypatch.setattr(socketio, 'emit', lambda event, data=None, **kw: sent.append((event, data, kw)))
    _post(_client(app, ids['owner']), rid, subtitle='Live', ticker_text='Nouveau message')
    assert sent[0][0] == 'room_display' and sent[0][2].get('room') == rid
    assert sent[0][1] == {'room_id': rid, 'subtitle': 'Live', 'ticker_text': 'Nouveau message'}


def test_page_script_uses_textcontent_and_respects_reduced_motion():
    html = open(os.path.join(ROOT, 'templates', 'konferans', 'room.html'), encoding='utf-8').read()
    fn = html[html.index('function applyRoomDisplay'):html.index('function applyRoomFrame')]
    assert 'textContent' in fn and 'innerHTML' not in fn
    assert 'prefers-reduced-motion' in html and '@keyframes konfTicker' in html


def test_new_columns_exist_and_are_in_the_startup_migration(app):
    with app.app_context():
        cols = {c['name'] for c in inspect(db.engine).get_columns('konferans_rooms')}
        assert {'room_subtitle', 'ticker_text', 'frame_png'} <= cols
    src = open(os.path.join(ROOT, 'app', '__init__.py'), encoding='utf-8').read()
    assert all(f"('{c}'," in src for c in ('room_subtitle', 'ticker_text', 'frame_png'))


# ------------------------------------------------------------------ PNG frame
def test_owner_uploads_a_png_frame_stored_as_a_clean_rgba_png(app, world):
    rid, code, ids = world
    r = _upload(_client(app, ids['owner']), rid, _png())
    d = r.get_json()
    assert r.status_code == 200 and d['success'] and d['url'].startswith('/static/uploads/konferans/frames/') and d['url'].endswith('.png')
    path = os.path.join(app.static_folder, d['url'].split('/static/', 1)[1])
    assert os.path.isfile(path)
    im = Image.open(path)
    assert im.format == 'PNG' and im.mode == 'RGBA' and im.size == (400, 225)
    assert im.getpixel((200, 100))[3] == 0 and im.getpixel((3, 3)) == (201, 162, 39, 255)      # transparent centre, gold border kept
    with app.app_context():
        assert KonferansRoom.query.filter_by(room_id=rid).one().frame_png == d['url']
    served = app.test_client().get(d['url'])
    assert served.status_code == 200 and served.mimetype == 'image/png'


def test_only_owner_or_admin_may_set_the_frame(app, world):
    rid, code, ids = world
    assert _upload(_client(app, ids['guest']), rid, _png()).status_code == 403
    assert app.test_client().post(f'/konferans/api/room/{rid}/frame', data={}).status_code in (302, 401)
    assert _upload(_client(app, ids['admin']), rid, _png()).status_code == 200
    assert _client(app, ids['guest']).post(f'/konferans/api/room/{rid}/frame/remove').status_code == 403


def test_disguised_or_oversized_files_are_refused_and_nothing_is_written(app, world):
    rid, code, ids = world
    owner = _client(app, ids['owner'])
    jpeg = io.BytesIO(); Image.new('RGB', (300, 200), (255, 0, 0)).save(jpeg, 'JPEG')
    bad = {
        'html named png': (b'<html><script>alert(1)</script></html>', 'a.png'),
        'jpeg named png': (jpeg.getvalue(), 'a.png'),
        'svg': (b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>', 'a.svg'),
        'double extension': (_png(), 'a.php.png'),
        'too small': (_png(60, 30), 'a.png'),
        'too wide': (_png(4100, 120), 'a.png'),
        'empty': (b'', 'a.png'),
    }
    for label, (data, name) in bad.items():
        assert _upload(owner, rid, data, name).status_code == 400, label
    noise = Image.frombytes('RGB', (1000, 900), os.urandom(1000 * 900 * 3))
    big = io.BytesIO(); noise.save(big, 'PNG')
    assert len(big.getvalue()) > 2 * 1024 * 1024 and _upload(owner, rid, big.getvalue()).status_code == 400
    with app.app_context():
        assert KonferansRoom.query.filter_by(room_id=rid).one().frame_png is None
    folder = os.path.join(app.static_folder, 'uploads', 'konferans', 'frames')
    assert not glob.glob(os.path.join(folder, rid + '-*.png'))


def test_metadata_and_trailing_payloads_are_stripped_by_re_encoding(app, world):
    rid, code, ids = world
    data = _png(text=True, extra=b'<script>alert("pwned")</script>')
    assert b'SECRET-METADATA' in data and b'<script>' in data
    d = _upload(_client(app, ids['owner']), rid, data).get_json()
    stored = open(os.path.join(app.static_folder, d['url'].split('/static/', 1)[1]), 'rb').read()
    assert b'SECRET-METADATA' not in stored and b'<script>' not in stored and b'pwned' not in stored


def test_replacing_and_removing_the_frame_cleans_the_old_files_and_pushes_live(app, world, monkeypatch):
    rid, code, ids = world
    sent = []
    monkeypatch.setattr(socketio, 'emit', lambda event, data=None, **kw: sent.append((event, data, kw)))
    owner = _client(app, ids['owner'])
    first = _upload(owner, rid, _png()).get_json()['url']
    second = _upload(owner, rid, _png(500, 281, (31, 58, 147, 255))).get_json()['url']
    p1, p2 = (os.path.join(app.static_folder, u.split('/static/', 1)[1]) for u in (first, second))
    assert not os.path.exists(p1) and os.path.exists(p2), 'the previous frame file must be deleted'
    r = owner.post(f'/konferans/api/room/{rid}/frame/remove')
    assert r.get_json() == {'success': True, 'url': ''} and not os.path.exists(p2)
    with app.app_context():
        assert KonferansRoom.query.filter_by(room_id=rid).one().frame_png is None
    events = [(e, d['url']) for e, d, kw in sent if e == 'room_frame' and kw.get('room') == rid]
    assert events == [('room_frame', first), ('room_frame', second), ('room_frame', '')]


def test_everyone_gets_the_overlay_on_the_video_area_and_only_the_owner_gets_the_controls(app, world):
    rid, code, ids = world
    guest = _client(app, ids['guest'])
    page = guest.get(f'/konferans/room/{code}').get_data(as_text=True)
    assert 'id="roomFrameOverlay"' in page and re.search(r'id="roomFrameOverlay"[^>]*\bhidden\b', page)   # no frame yet: hidden
    url = _upload(_client(app, ids['owner']), rid, _png()).get_json()['url']
    page = guest.get(f'/konferans/room/{code}').get_data(as_text=True)
    assert f'src="{url}"' in page and not re.search(r'id="roomFrameOverlay"[^>]*\bhidden\b', page)
    assert 'id="roomFrameWrap"' in page and 'pointer-events: none' in page
    assert 'id="roomFrameFile"' not in page
    assert 'id="roomFrameFile"' in _client(app, ids['owner']).get(f'/konferans/room/{code}').get_data(as_text=True)
