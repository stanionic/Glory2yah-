"""KONFERANS scheduled conferences: creation, waiting page, and join lifecycle."""

import os
import uuid
from datetime import datetime, timedelta, timezone

# Importing app creates its compatibility entrypoint. Keep tests isolated from
# local development/production databases and Redis-backed Socket.IO managers.
os.environ['FLASK_ENV'] = 'testing'
os.environ['REDIS_URL'] = 'redis://localhost:6379/0'

import flask_socketio
import pytest
from werkzeug.security import generate_password_hash

from app import create_app, db, socketio
from app.models import KonferansRoom, User
from konferans import routes as konferans_routes


ACCESS_CODE = 'scheduled-class-42'
ROOM_PAGE_MARKER = 'id="videoContainer"'
SCHEDULED_PAGE_MARKER = 'id="scheduledCountdown"'


@pytest.fixture(scope='module')
def app():
    application = create_app('testing')
    yield application
    with application.app_context():
        db.session.remove()
        db.drop_all()


@pytest.fixture(autouse=True)
def clean_runtime_state(app):
    yield
    with app.app_context():
        rooms = KonferansRoom.query.filter(
            KonferansRoom.room_name.like('Schedule Test%')
        ).all()
        for room in rooms:
            for state in (
                konferans_routes.active_rooms,
                konferans_routes.room_participants,
                konferans_routes.room_socket_users,
                konferans_routes.room_waiting,
                konferans_routes.room_admitted,
                konferans_routes.room_banned,
            ):
                state.pop(room.room_id, None)


def _user(app):
    with app.app_context():
        user = User(
            whatsapp='+5095' + str(uuid.uuid4().int)[:7],
            pseudo='s' + uuid.uuid4().hex[:10],
            name='Schedule Test User',
            auth_provider='whatsapp',
            is_active=True,
            is_admin=False,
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


def _room(
    app,
    owner_id=None,
    scheduled_at=None,
    started_at=None,
    access_mode='open',
    access_code=None,
):
    room_id = 'schedule-test-' + uuid.uuid4().hex[:12]
    password = generate_password_hash(access_code) if access_code else None
    with app.app_context():
        room = KonferansRoom(
            room_id=room_id,
            room_code=uuid.uuid4().hex[:8].upper(),
            room_name='Schedule Test Room ' + uuid.uuid4().hex[:8],
            creator_name='Schedule Test User',
            user_id=owner_id,
            access_mode=access_mode,
            password=password,
            is_active=True,
            scheduled_at=scheduled_at,
            started_at=started_at,
        )
        db.session.add(room)
        db.session.commit()
        return {'room_id': room.room_id, 'room_code': room.room_code}


def _create_room(client, **extra):
    payload = {
        'room_name': 'Schedule Test Create ' + uuid.uuid4().hex[:8],
        'access_mode': 'open',
    }
    payload.update(extra)
    return client.post('/konferans/create_room', json=payload)


def _socket_sid(client):
    return socketio.server.manager.sid_from_eio_sid(client.eio_sid, '/')


def _record_socket_emits(monkeypatch):
    sent = []

    def fake_emit(event, *args, **kwargs):
        sent.append((event, args, kwargs))

    monkeypatch.setattr(flask_socketio, 'emit', fake_emit)
    return sent


def test_create_room_without_schedule_starts_immediately(app):
    client = _login(app, _user(app))
    response = _create_room(client)

    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    assert data['scheduled_at'] is None
    assert data['schedule_status'] == 'live'
    with app.app_context():
        room = KonferansRoom.query.filter_by(room_id=data['room_id']).one()
        assert room.scheduled_at is None
        assert room.started_at is not None


def test_create_scheduled_room_stores_utc_and_does_not_start(app):
    client = _login(app, _user(app))
    future = datetime.utcnow() + timedelta(days=2)
    response = _create_room(client, scheduled_at=future.isoformat() + 'Z')

    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    assert data['schedule_status'] == 'scheduled'
    assert data['scheduled_at'] == future.isoformat() + 'Z'
    with app.app_context():
        room = KonferansRoom.query.filter_by(room_id=data['room_id']).one()
        assert room.scheduled_at == future
        assert room.started_at is None


def test_create_scheduled_room_normalizes_timezone_offset(app):
    client = _login(app, _user(app))
    future_utc = datetime.now(timezone.utc) + timedelta(days=2)
    local_input = future_utc.astimezone(timezone(timedelta(hours=-5))).isoformat()
    response = _create_room(client, scheduled_at=local_input)

    assert response.status_code == 200, response.get_json()
    data = response.get_json()
    expected = future_utc.replace(tzinfo=None)
    assert datetime.fromisoformat(data['scheduled_at'].replace('Z', '+00:00')).replace(tzinfo=None) == expected
    with app.app_context():
        room = KonferansRoom.query.filter_by(room_id=data['room_id']).one()
        assert room.scheduled_at == expected
        assert room.started_at is None


@pytest.mark.parametrize('scheduled_at', [
    'not-a-date',
    (datetime.utcnow() - timedelta(minutes=1)).isoformat() + 'Z',
])
def test_create_room_rejects_invalid_or_past_schedule(app, scheduled_at):
    client = _login(app, _user(app))
    response = _create_room(client, scheduled_at=scheduled_at)

    assert response.status_code == 400
    assert response.get_json()['success'] is False


def test_scheduled_room_shows_waiting_page_instead_of_live_room(app):
    room = _room(app, scheduled_at=datetime.utcnow() + timedelta(hours=2))
    client = app.test_client()
    response = client.get(f"/konferans/room/{room['room_code']}?user_name=Guest")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Sal Pwograme' in body
    assert SCHEDULED_PAGE_MARKER in body
    assert ROOM_PAGE_MARKER not in body


def test_scheduled_owner_page_offers_start_now(app):
    owner_id = _user(app)
    room = _room(
        app,
        owner_id=owner_id,
        scheduled_at=datetime.utcnow() + timedelta(hours=2),
    )
    client = _login(app, owner_id)
    response = client.get(f"/konferans/room/{room['room_code']}")

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Kòmanse kounye a' in body
    assert f"/konferans/start_room/{room['room_id']}" in body
    assert 'id="scheduledInviteLink"' in body
    assert 'id="scheduledWhatsAppShare"' in body


def test_creation_page_exposes_optional_schedule_field(app):
    client = _login(app, _user(app))
    response = client.get('/konferans/')

    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'id="create_scheduled_at"' in body
    assert 'scheduled_at: scheduledAt' in body


def test_protected_scheduled_owner_page_exposes_access_code_share_field(app):
    owner_id = _user(app)
    room = _room(
        app,
        owner_id=owner_id,
        scheduled_at=datetime.utcnow() + timedelta(hours=2),
        access_mode='code',
        access_code=ACCESS_CODE,
    )
    client = _login(app, owner_id)
    response = client.get(f"/konferans/room/{room['room_code']}")

    assert response.status_code == 200
    assert 'id="scheduledAccessCode"' in response.get_data(as_text=True)


def test_scheduled_invite_includes_date_and_share_link(app):
    owner_id = _user(app)
    room = _room(
        app,
        owner_id=owner_id,
        scheduled_at=datetime.utcnow() + timedelta(hours=2),
    )
    client = _login(app, owner_id)
    response = client.get(f"/konferans/api/invite/{room['room_id']}")

    assert response.status_code == 200
    data = response.get_json()
    assert data['schedule_status'] == 'scheduled'
    assert data['scheduled_at'].endswith('Z')
    assert 'Dat:' in data['share_text']
    assert room['room_code'] in data['share_text']
    assert data['room_link'] in data['share_text']


def test_join_room_rejects_future_schedule_and_reports_time(app):
    room = _room(app, scheduled_at=datetime.utcnow() + timedelta(hours=2))
    client = app.test_client()
    response = client.post('/konferans/join_room', json={
        'room_code': room['room_code'],
        'user_name': 'Guest',
    })

    assert response.status_code == 403
    data = response.get_json()
    assert data['schedule_status'] == 'scheduled'
    assert data['scheduled_at'].endswith('Z')
    assert 'poko louvri' in data['message']


def test_check_room_reports_scheduled_status(app):
    room = _room(app, scheduled_at=datetime.utcnow() + timedelta(hours=2))
    data = app.test_client().get(
        f"/konferans/check_room/{room['room_code']}"
    ).get_json()

    assert data['schedule_status'] == 'scheduled'
    assert data['scheduled_at'].endswith('Z')


def test_non_owner_cannot_start_scheduled_room(app):
    owner_id = _user(app)
    room = _room(
        app,
        owner_id=owner_id,
        scheduled_at=datetime.utcnow() + timedelta(hours=2),
    )
    client = _login(app, _user(app))
    response = client.post(f"/konferans/start_room/{room['room_id']}")

    assert response.status_code == 403
    with app.app_context():
        assert KonferansRoom.query.filter_by(room_id=room['room_id']).one().started_at is None


def test_owner_can_start_scheduled_room_early(app):
    owner_id = _user(app)
    room = _room(
        app,
        owner_id=owner_id,
        scheduled_at=datetime.utcnow() + timedelta(hours=2),
    )
    client = _login(app, owner_id)
    response = client.post(
        f"/konferans/start_room/{room['room_id']}",
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert ROOM_PAGE_MARKER in response.get_data(as_text=True)
    with app.app_context():
        saved = KonferansRoom.query.filter_by(room_id=room['room_id']).one()
        assert saved.started_at is not None
        assert saved.started_at < saved.scheduled_at

    guest = app.test_client()
    joined = guest.post('/konferans/join_room', json={
        'room_code': room['room_code'],
        'user_name': 'Guest',
    })
    assert joined.status_code == 200


def test_due_room_opens_on_direct_link_and_anchors_start_time(app):
    scheduled_at = datetime.utcnow() - timedelta(minutes=5)
    room = _room(app, scheduled_at=scheduled_at)
    client = app.test_client()
    response = client.get(f"/konferans/room/{room['room_code']}?user_name=Guest")

    assert response.status_code == 200
    assert ROOM_PAGE_MARKER in response.get_data(as_text=True)
    with app.app_context():
        saved = KonferansRoom.query.filter_by(room_id=room['room_id']).one()
        assert saved.started_at == scheduled_at


def test_due_room_opens_on_join_endpoint(app):
    scheduled_at = datetime.utcnow() - timedelta(minutes=5)
    room = _room(app, scheduled_at=scheduled_at)
    client = app.test_client()
    response = client.post('/konferans/join_room', json={
        'room_code': room['room_code'],
        'user_name': 'Guest',
    })

    assert response.status_code == 200
    with app.app_context():
        saved = KonferansRoom.query.filter_by(room_id=room['room_id']).one()
        assert saved.started_at == scheduled_at


def test_protected_scheduled_room_keeps_code_gate_before_schedule(app):
    room = _room(
        app,
        scheduled_at=datetime.utcnow() + timedelta(hours=2),
        access_mode='code',
        access_code=ACCESS_CODE,
    )
    client = app.test_client()
    url = f"/konferans/room/{room['room_code']}?user_name=Guest"

    gated = client.get(url)
    assert 'name="password"' in gated.get_data(as_text=True)
    assert SCHEDULED_PAGE_MARKER not in gated.get_data(as_text=True)

    accepted = client.post(url, data={'password': ACCESS_CODE, 'user_name': 'Guest'})
    assert accepted.status_code == 200
    assert SCHEDULED_PAGE_MARKER in accepted.get_data(as_text=True)
    assert ROOM_PAGE_MARKER not in accepted.get_data(as_text=True)


def test_socket_join_rejects_future_schedule(app, monkeypatch):
    room = _room(app, scheduled_at=datetime.utcnow() + timedelta(hours=2))
    sent = _record_socket_emits(monkeypatch)
    socket_client = socketio.test_client(app, flask_test_client=app.test_client())
    try:
        socket_client.emit('join', {'room_id': room['room_id'], 'user_name': 'Guest'})
        sid = _socket_sid(socket_client)
        errors = [
            args[0] for event, args, kwargs in sent
            if event == 'join_error' and kwargs.get('room') == sid
        ]
        assert errors
        assert errors[0]['schedule_status'] == 'scheduled'
        assert errors[0]['scheduled_at'].endswith('Z')
    finally:
        socket_client.disconnect()


def test_socket_join_accepts_due_room_and_starts_it(app, monkeypatch):
    scheduled_at = datetime.utcnow() - timedelta(minutes=5)
    room = _room(app, scheduled_at=scheduled_at)
    _record_socket_emits(monkeypatch)
    socket_client = socketio.test_client(app, flask_test_client=app.test_client())
    try:
        socket_client.emit('join', {'room_id': room['room_id'], 'user_name': 'Guest'})
        sid = _socket_sid(socket_client)
        assert sid in konferans_routes.room_participants[room['room_id']]
        with app.app_context():
            saved = KonferansRoom.query.filter_by(room_id=room['room_id']).one()
            assert saved.started_at == scheduled_at
    finally:
        socket_client.disconnect()
