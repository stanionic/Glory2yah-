"""Konferans display names: account name by default, no impersonation of the room owner."""
import os
import re
import sys
import uuid
from datetime import datetime

import pytest

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('SECRET_KEY', 'konf-names-tests-secret')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app import create_app, db, limiter
from app.models.konferans import KonferansRoom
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


def _user(name):
    u = User(whatsapp='+5094' + str(uuid.uuid4().int)[:7], pseudo='n' + uuid.uuid4().hex[:10], name=name,
             auth_provider='whatsapp', is_active=True)
    u.set_password('Str0ng-Passw0rd!')
    db.session.add(u)
    db.session.commit()
    return u


def _client(uid=None):
    from flask import current_app
    c = current_app.test_client()
    if uid:
        with c.session_transaction() as s:
            s['_user_id'] = str(uid)
            s['_fresh'] = True
    return c


def _name_in_page(client, code, query=''):
    page = client.get(f'/konferans/room/{code}{query}').get_data(as_text=True)
    m = re.search(r'const userName = ("(?:[^"\\]|\\.)*");', page)
    assert m, 'room page not served'
    import json
    return json.loads(m.group(1))


def test_names(app):
    with app.app_context():                      # data setup only: requests run OUTSIDE (Flask-Login caches the user per app context)
        owner, guest = _user('Pasteur Jean'), _user('Marie')
        rid, code = 'room-' + uuid.uuid4().hex[:8], uuid.uuid4().hex[:6].upper()
        db.session.add(KonferansRoom(room_id=rid, room_code=code, room_name='Culte', creator_name='Pasteur Jean',
                                     user_id=owner.id, creator_whatsapp=owner.whatsapp, started_at=datetime.utcnow(), is_active=True))
        db.session.commit()
        oid, gid = owner.id, guest.id

    def client(uid=None):
        c = app.test_client()
        if uid:
            with c.session_transaction() as s:
                s['_user_id'] = str(uid)
                s['_fresh'] = True
        return c

    assert _name_in_page(client(gid), code) == 'Marie'                                   # account name, not 'Envite'
    assert _name_in_page(client(oid), code) == 'Pasteur Jean'
    assert _name_in_page(client(), code) == 'Envite'                                     # anonymous keeps the default
    assert _name_in_page(client(gid), code, '?user_name=Visiteur') == 'Visiteur'         # typed name still respected
    assert _name_in_page(client(gid), code, '?user_name=Pasteur%20Jean') == 'Pasteur Jean (envite)'   # no impersonation
    assert _name_in_page(client(gid), code, '?user_name=pasteur%20jean') == 'pasteur jean (envite)'
    assert _name_in_page(client(gid), code, '?user_name=' + 'x' * 200) == 'x' * 60       # bounded


def test_room_page_shows_the_lock_window_from_the_state_not_only_from_the_transition_event(app):
    """Real-browser finding: an owner joining an already-locked room got billing_state{locked:true} but no
    billing_locked event, and the page ignored `locked`, so no pay window was shown."""
    html = open(os.path.join(ROOT, 'templates', 'konferans', 'room.html'), encoding='utf-8').read()
    handler = html[html.index("socket.on('billing_state'"):html.index("socket.on('billing_locked'")]
    assert 'st.locked' in handler and 'enforceBillingLock()' in handler


def test_room_page_rejoins_the_room_after_a_network_reconnection():
    """Real-browser finding: after a network drop the owner saw '<guest> kite sal la' and, when the network came back,
    the guest never rejoined (chat and video dead until F5). The page must re-emit 'join' on a RE-connect only."""
    html = open(os.path.join(ROOT, 'templates', 'konferans', 'room.html'), encoding='utf-8').read()
    assert html.count("socket.emit('join'") == 2, 'one in emitJoin(), one in the reconnection handler'
    handler = html[html.index("socket.on('connect'"):html.index("socket.on('chat_message'")]
    assert 'if (!hasJoined || !socketDropped) return;' in handler and "socket.emit('join'" in handler and 'peer.destroy()' in handler
    assert "socket.on('disconnect'" in html
