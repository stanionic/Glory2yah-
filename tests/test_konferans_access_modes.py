"""KONFERANS room access modes: open by link or protected by a separate code."""

import os
import uuid
from datetime import datetime

# Importing app creates its compatibility entrypoint. Keep tests isolated from
# local development/production databases and Redis-backed Socket.IO managers.
os.environ['FLASK_ENV'] = 'testing'
os.environ['REDIS_URL'] = 'redis://localhost:6379/0'

import flask_socketio
import pytest
from sqlalchemy import create_engine, text
from werkzeug.security import check_password_hash, generate_password_hash

from app import _migrate_konferans_access_mode, create_app, db, socketio
from app.models import KonferansRoom, User
from konferans import routes as konferans_routes


ACCESS_CODE = 'classroom-42'
ROOM_PAGE_MARKER = 'id="videoContainer"'


@pytest.fixture(scope='module')
def app():
    application = create_app('testing')
    yield application
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture(autouse=True)
def clean_runtime_state():
    yield
    for state in (
        konferans_routes.active_rooms,
        konferans_routes.room_participants,
        konferans_routes.room_socket_users,
        konferans_routes.room_waiting,
        konferans_routes.room_admitted,
        konferans_routes.room_banned,
    ):
        for room_id in list(state):
            if room_id.startswith('access-test-'):
                state.pop(room_id, None)


def _user(app, admin=False):
    with app.app_context():
        user = User(
            whatsapp='+5094' + str(uuid.uuid4().int)[:7],
            pseudo='a' + uuid.uuid4().hex[:10],
            name='Access Test User',
            auth_provider='whatsapp',
            is_active=True,
            is_admin=admin,
        )
        user.set_password('Str0ng-Passw0rd!')
        db.session.add(user)
        db.session.commit()
        return user.id


def _login(app, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
    return client


def _room(app, owner_id=None, access_mode='open', access_code=None, room_id=None):
    room_id = room_id or 'access-test-' + uuid.uuid4().hex[:12]
    password = generate_password_hash(access_code) if access_code else None
    with app.app_context():
        room = KonferansRoom(
            room_id=room_id,
            room_code=uuid.uuid4().hex[:8].upper(),
            room_name='Access Test Room',
            creator_name='Access Test User',
            user_id=owner_id,
            access_mode=access_mode,
            password=password,
            is_active=True,
            started_at=datetime.utcnow(),
        )
        db.session.add(room)
        db.session.commit()
        return {'room_id': room.room_id, 'room_code': room.room_code}


def _create_room(client, room_name, access_mode='open', password=None):
    payload = {'room_name': room_name, 'access_mode': access_mode}
    if password is not None:
        payload['password'] = password
    return client.post('/konferans/create_room', json=payload)


def _socket_client(app, client):
    return socketio.test_client(app, flask_test_client=client)


def _socket_sid(client):
    return socketio.server.manager.sid_from_eio_sid(client.eio_sid, '/')


def _record_socket_emits(monkeypatch):
    sent = []

    def fake_emit(event, *args, **kwargs):
        sent.append((event, args, kwargs))

    monkeypatch.setattr(flask_socketio, 'emit', fake_emit)
    return sent


def test_access_mode_migration_backfills_legacy_rows_once():
    engine = create_engine('sqlite:///:memory:')
    with engine.begin() as connection:
        connection.execute(text(
            'CREATE TABLE konferans_rooms ('
            'id INTEGER PRIMARY KEY, password VARCHAR(255))'
        ))
        connection.execute(text(
            'INSERT INTO konferans_rooms (id, password) VALUES '
            '(1, :protected), (2, NULL)'
        ), {'protected': generate_password_hash(ACCESS_CODE)})

    assert _migrate_konferans_access_mode(engine) is True
    with engine.connect() as connection:
        rows = connection.execute(text(
            'SELECT id, access_mode FROM konferans_rooms ORDER BY id'
        )).all()
    assert rows == [(1, 'code'), (2, 'open')]

    # A later boot must not overwrite an owner's explicit mode choice.
    with engine.begin() as connection:
        connection.execute(text(
            'UPDATE konferans_rooms SET access_mode = :mode WHERE id = 1'
        ), {'mode': 'open'})
    assert _migrate_konferans_access_mode(engine) is False
    with engine.connect() as connection:
        assert connection.execute(text(
            'SELECT access_mode FROM konferans_rooms WHERE id = 1'
        )).scalar_one() == 'open'
    engine.dispose()


def test_room_requires_code_handles_legacy_and_fails_closed():
    legacy = KonferansRoom(access_mode=None, password=generate_password_hash(ACCESS_CODE))
    assert konferans_routes._room_requires_code(legacy) is True

    open_room = KonferansRoom(access_mode='open', password=generate_password_hash(ACCESS_CODE))
    assert konferans_routes._room_requires_code(open_room) is False

    missing_hash = KonferansRoom(access_mode='code', password=None)
    assert konferans_routes._room_requires_code(missing_hash) is True


def test_create_open_room_ignores_submitted_code(app):
    owner_id = _user(app)
    client = _login(app, owner_id)
    response = _create_room(client, 'Open ' + uuid.uuid4().hex[:8], 'open', ACCESS_CODE)

    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    assert data['access_mode'] == 'open'
    assert data['requires_code'] is False
    assert ACCESS_CODE not in response.get_data(as_text=True)
    with app.app_context():
        room = KonferansRoom.query.filter_by(room_id=data['room_id']).one()
        assert room.access_mode == 'open'
        assert room.password is None


def test_create_protected_room_stores_only_hash(app):
    owner_id = _user(app)
    client = _login(app, owner_id)
    response = _create_room(client, 'Protected ' + uuid.uuid4().hex[:8], 'code', ACCESS_CODE)

    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    assert data['access_mode'] == 'code'
    assert data['requires_code'] is True
    assert ACCESS_CODE not in response.get_data(as_text=True)
    assert ACCESS_CODE not in data['join_link']
    with app.app_context():
        room = KonferansRoom.query.filter_by(room_id=data['room_id']).one()
        assert room.password != ACCESS_CODE
        assert check_password_hash(room.password, ACCESS_CODE)


@pytest.mark.parametrize('access_code', [None, '', 'short', 'x' * 129])
def test_create_protected_room_rejects_invalid_code_length(app, access_code):
    owner_id = _user(app)
    client = _login(app, owner_id)
    room_name = 'Invalid code ' + uuid.uuid4().hex[:8]
    response = _create_room(client, room_name, 'code', access_code)

    assert response.status_code == 400
    with app.app_context():
        assert KonferansRoom.query.filter_by(room_name=room_name).first() is None


@pytest.mark.parametrize('access_mode', ['public', 'password', 'invite-only', 123])
def test_create_room_rejects_invalid_access_mode(app, access_mode):
    owner_id = _user(app)
    client = _login(app, owner_id)
    room_name = 'Invalid mode ' + uuid.uuid4().hex[:8]
    response = _create_room(client, room_name, access_mode)

    assert response.status_code == 400
    with app.app_context():
        assert KonferansRoom.query.filter_by(room_name=room_name).first() is None


def test_create_room_defaults_to_open_for_legacy_payload(app):
    owner_id = _user(app)
    client = _login(app, owner_id)
    response = client.post('/konferans/create_room', json={
        'room_name': 'Default open ' + uuid.uuid4().hex[:8],
    })

    assert response.status_code == 200
    assert response.get_json()['access_mode'] == 'open'
    assert response.get_json()['requires_code'] is False


def test_check_room_reports_access_mode(app):
    open_room = _room(app)
    protected_room = _room(app, access_mode='code', access_code=ACCESS_CODE)
    client = app.test_client()

    open_data = client.get(f"/konferans/check_room/{open_room['room_code']}").get_json()
    protected_data = client.get(f"/konferans/check_room/{protected_room['room_code']}").get_json()

    assert open_data == {
        'exists': True, 'access_mode': 'open', 'requires_code': False, 'has_password': False,
        'scheduled_at': None, 'schedule_status': 'live',
    }
    assert protected_data == {
        'exists': True, 'access_mode': 'code', 'requires_code': True, 'has_password': True,
        'scheduled_at': None, 'schedule_status': 'live',
    }


def test_protected_room_direct_link_gate_and_session_flag(app):
    room = _room(app, access_mode='code', access_code=ACCESS_CODE)
    client = app.test_client()
    url = f"/konferans/room/{room['room_code']}?user_name=Guest"

    gated = client.get(url)
    assert gated.status_code == 200
    assert 'name="password"' in gated.get_data(as_text=True)
    assert 'Kòd Aksè Sal la' in gated.get_data(as_text=True)
    assert ROOM_PAGE_MARKER not in gated.get_data(as_text=True)

    wrong = client.post(url, data={'password': 'wrong-code', 'user_name': 'Guest'})
    assert wrong.status_code == 403
    assert 'Kòd aksè sa pa kòrèk.' in wrong.get_data(as_text=True)
    assert ROOM_PAGE_MARKER not in wrong.get_data(as_text=True)

    accepted = client.post(url, data={'password': ACCESS_CODE, 'user_name': 'Guest'})
    assert accepted.status_code == 200
    assert ROOM_PAGE_MARKER in accepted.get_data(as_text=True)
    with client.session_transaction() as session:
        assert session[f"konf_pw_ok_{room['room_id']}"] is True
    assert ROOM_PAGE_MARKER in client.get(url).get_data(as_text=True)


def test_code_room_without_hash_fails_closed(app):
    room = _room(app, access_mode='code')
    client = app.test_client()
    url = f"/konferans/room/{room['room_code']}"

    assert 'name="password"' in client.get(url).get_data(as_text=True)
    rejected = client.post(url, data={'password': ACCESS_CODE})
    assert rejected.status_code == 403
    assert ROOM_PAGE_MARKER not in rejected.get_data(as_text=True)


def test_open_room_direct_link_never_shows_gate(app):
    room = _room(app, access_mode='open')
    client = app.test_client()
    url = f"/konferans/room/{room['room_code']}"

    response = client.get(url)
    assert response.status_code == 200
    assert ROOM_PAGE_MARKER in response.get_data(as_text=True)
    assert 'Sal Pwoteje' not in response.get_data(as_text=True)
    assert client.post(url, data={'password': ACCESS_CODE}).status_code == 200


def test_join_room_enforces_code_and_remembers_validation(app):
    room = _room(app, access_mode='code', access_code=ACCESS_CODE)
    client = app.test_client()
    payload = {'room_code': room['room_code'], 'user_name': 'Guest'}

    assert client.post('/konferans/join_room', json=payload).status_code == 403
    assert client.post('/konferans/join_room', json={**payload, 'password': 'wrong'}).status_code == 403

    accepted = client.post('/konferans/join_room', json={**payload, 'password': ACCESS_CODE})
    assert accepted.status_code == 200
    assert accepted.get_json()['access_mode'] == 'code'
    assert accepted.get_json()['requires_code'] is True
    with client.session_transaction() as session:
        assert session[f"konf_pw_ok_{room['room_id']}"] is True
    assert client.post('/konferans/join_room', json=payload).status_code == 200


def test_join_room_open_mode_ignores_code(app):
    room = _room(app, access_mode='open')
    client = app.test_client()
    response = client.post('/konferans/join_room', json={
        'room_code': room['room_code'], 'user_name': 'Guest', 'password': 'not-needed',
    })

    assert response.status_code == 200
    assert response.get_json()['access_mode'] == 'open'
    assert response.get_json()['requires_code'] is False


@pytest.mark.parametrize('role', ['owner', 'admin'])
def test_owner_and_admin_bypass_join_code(app, role):
    owner_id = _user(app)
    room = _room(app, owner_id=owner_id, access_mode='code', access_code=ACCESS_CODE)
    user_id = owner_id if role == 'owner' else _user(app, admin=True)
    response = _login(app, user_id).post('/konferans/join_room', json={
        'room_code': room['room_code'], 'user_name': role.title(),
    })

    assert response.status_code == 200
    assert response.get_json()['requires_code'] is True


def test_socket_join_rejects_protected_room_without_session_flag(app, monkeypatch):
    room = _room(app, access_mode='code', access_code=ACCESS_CODE)
    sent = _record_socket_emits(monkeypatch)
    client = _socket_client(app, app.test_client())
    try:
        client.emit('join', {'room_id': room['room_id'], 'user_name': 'Guest'})
        sid = _socket_sid(client)
        assert sid not in konferans_routes.room_participants.get(room['room_id'], {})
        assert any(
            event == 'join_error' and kwargs.get('room') == sid
            for event, _args, kwargs in sent
        )
    finally:
        client.disconnect()


def test_socket_join_accepts_open_room(app, monkeypatch):
    room = _room(app, access_mode='open')
    _record_socket_emits(monkeypatch)
    client = _socket_client(app, app.test_client())
    try:
        client.emit('join', {'room_id': room['room_id'], 'user_name': 'Guest'})
        sid = _socket_sid(client)
        assert konferans_routes.room_participants[room['room_id']][sid] == 'Guest'
    finally:
        client.disconnect()


def test_socket_join_accepts_validated_session_and_owner_bypass(app, monkeypatch):
    room = _room(app, access_mode='code', access_code=ACCESS_CODE)
    _record_socket_emits(monkeypatch)

    guest = app.test_client()
    with guest.session_transaction() as session:
        session[f"konf_pw_ok_{room['room_id']}"] = True
    guest_socket = _socket_client(app, guest)
    try:
        guest_socket.emit('join', {'room_id': room['room_id'], 'user_name': 'Guest'})
        assert _socket_sid(guest_socket) in konferans_routes.room_participants[room['room_id']]
    finally:
        guest_socket.disconnect()

        owner_id = _user(app)
        with app.app_context():
            stored_room = KonferansRoom.query.filter_by(room_id=room['room_id']).one()
            stored_room.user_id = owner_id
            db.session.commit()
        owner_socket = _socket_client(app, _login(app, owner_id))
        try:
            owner_socket.emit('join', {'room_id': room['room_id'], 'user_name': 'Owner'})
            assert _socket_sid(owner_socket) in konferans_routes.room_participants[room['room_id']]
        finally:
            owner_socket.disconnect()


def test_waiting_room_and_lock_still_apply_after_access_code(app, monkeypatch):
    protected_room = _room(app, access_mode='code', access_code=ACCESS_CODE)
    sent = _record_socket_emits(monkeypatch)
    guest = app.test_client()
    with guest.session_transaction() as session:
        session[f"konf_pw_ok_{protected_room['room_id']}"] = True
    konferans_routes.active_rooms[protected_room['room_id']] = {
        'participants': [], 'waiting_room': True, 'room_locked': True,
    }
    waiting_socket = _socket_client(app, guest)
    try:
        waiting_socket.emit('join', {'room_id': protected_room['room_id'], 'user_name': 'Waiting Guest'})
        sid = _socket_sid(waiting_socket)
        assert sid not in konferans_routes.room_participants.get(protected_room['room_id'], {})
        assert any(
            event == 'admission_required' and kwargs.get('room') == sid
            for event, _args, kwargs in sent
        )
    finally:
        waiting_socket.disconnect()

    locked_room = _room(app, access_mode='open')
    konferans_routes.active_rooms[locked_room['room_id']] = {
        'participants': ['Existing Guest'], 'waiting_room': False, 'room_locked': True,
    }
    locked_socket = _socket_client(app, app.test_client())
    try:
        locked_socket.emit('join', {'room_id': locked_room['room_id'], 'user_name': 'Locked Guest'})
        sid = _socket_sid(locked_socket)
        assert sid not in konferans_routes.room_participants.get(locked_room['room_id'], {})
        assert any(
            event == 'join_error' and kwargs.get('room') == sid
            for event, _args, kwargs in sent
        )
    finally:
        locked_socket.disconnect()


def test_invite_exposes_mode_but_never_plaintext_access_code(app):
    owner_id = _user(app)
    protected_room = _room(app, owner_id=owner_id, access_mode='code', access_code=ACCESS_CODE)
    open_room = _room(app, owner_id=owner_id, access_mode='open')
    client = _login(app, owner_id)

    protected = client.get(f"/konferans/api/invite/{protected_room['room_id']}")
    assert protected.status_code == 200
    protected_data = protected.get_json()
    assert protected_data['access_mode'] == 'code'
    assert protected_data['requires_code'] is True
    assert protected_data['room_link'] == protected_data['join_link']
    assert ACCESS_CODE not in protected.get_data(as_text=True)
    assert 'Kòd aksè' in protected_data['share_text']

    opened = client.get(f"/konferans/api/invite/{open_room['room_id']}")
    assert opened.status_code == 200
    assert opened.get_json()['access_mode'] == 'open'
    assert opened.get_json()['requires_code'] is False
    assert 'sèlman' in opened.get_json()['share_text']


def test_creation_page_exposes_explicit_access_mode_selector(app):
    client = _login(app, _user(app))
    response = client.get('/konferans/')
    html = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="create_access_mode" value="open" checked' in html
    assert 'name="create_access_mode" value="code"' in html
    assert 'id="create_access_code_group" hidden' in html
    assert 'id="create_password"' in html


def test_owner_share_panel_shows_access_code_field_only_when_protected(app):
    owner_id = _user(app)
    protected_room = _room(app, owner_id=owner_id, access_mode='code', access_code=ACCESS_CODE)
    open_room = _room(app, owner_id=owner_id, access_mode='open')
    client = _login(app, owner_id)

    protected = client.get(f"/konferans/room/{protected_room['room_code']}")
    opened = client.get(f"/konferans/room/{open_room['room_code']}")

    assert protected.status_code == 200
    assert 'id="accessCodeInput"' in protected.get_data(as_text=True)
    assert ACCESS_CODE not in protected.get_data(as_text=True)
    assert opened.status_code == 200
    assert 'id="accessCodeInput"' not in opened.get_data(as_text=True)
